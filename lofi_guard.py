"""LofiGuard：让 LofiPlayer 的轻音乐在微信输入法语音输入时继续播放。

工作原理
--------
微信输入法录音时会枚举默认播放设备上的其它音频会话并调用 ISimpleAudioVolume::SetMute(TRUE)，
录音结束后再恢复。LofiGuard 以 20ms 轮询监听 wetype_update.exe 的麦克风会话和受保护播放器
的会话静音状态；一旦发现受保护会话在录音期间被微信输入法静音，就只把该会话恢复为非静音。
其它应用的音频会话完全不会被本工具修改，仍由微信输入法正常静音和恢复。
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import logging
import os
import sys
import threading
import time
import winreg
from collections.abc import Callable
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Protocol

APP_NAME = "LofiGuard"
APP_VERSION = "1.0.1"
PROJECT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = PROJECT_DIR / "config.json"
LOG_DIR = PROJECT_DIR / "logs"
LOG_PATH = LOG_DIR / "lofi_guard.log"

# 用系统 Python 运行托盘/自启时，复用项目 .venv 里安装好的依赖。
# 本机的安全策略禁止 .venv 自带的 python.exe 写 AppData 和 Run 注册表项，
# 所以托盘与开机自启统一用系统 Python 3.11（pythonw.exe）启动，见 README。
_VENV_SITE_PACKAGES = PROJECT_DIR / ".venv" / "Lib" / "site-packages"
if _VENV_SITE_PACKAGES.is_dir() and str(_VENV_SITE_PACKAGES) not in sys.path:
    sys.path.insert(0, str(_VENV_SITE_PACKAGES))

MUTEX_NAME = "Local\\LofiGuard_SingleInstance"
AUTORUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTORUN_VALUE = "LofiGuard"
SESSION_STATE_ACTIVE = 1

log = logging.getLogger(APP_NAME)

DEFAULT_CONFIG: dict[str, Any] = {
    "protected_processes": ["LofiPlayer.exe"],
    "state_file": "player.state",
    "voice_process": "wetype_update.exe",
    "poll_interval_ms": 20,
}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardConfig:
    protected_processes: tuple[str, ...] = ("LofiPlayer.exe",)
    state_file: str = "player.state"
    voice_process: str = "wetype_update.exe"
    poll_interval_ms: int = 20

    @classmethod
    def from_mapping(cls, raw: Any) -> GuardConfig:
        if not isinstance(raw, dict):
            raise ValueError("配置根节点必须是 JSON 对象")

        processes = raw.get("protected_processes", DEFAULT_CONFIG["protected_processes"])
        if isinstance(processes, str):
            processes = [processes]
        if not isinstance(processes, (list, tuple)):
            raise ValueError("protected_processes 必须是字符串列表")
        cleaned: list[str] = []
        for name in processes:
            if not isinstance(name, str) or not name.strip():
                raise ValueError("protected_processes 不能包含空名称")
            value = name.strip()
            if not value.lower().endswith(".exe"):
                raise ValueError(f"protected_processes 需要写进程文件名（.exe）：{value}")
            if value.lower() not in (x.lower() for x in cleaned):
                cleaned.append(value)
        if not cleaned:
            raise ValueError("protected_processes 不能为空")

        state_file = raw.get("state_file", DEFAULT_CONFIG["state_file"])
        if not isinstance(state_file, str) or not state_file.strip():
            raise ValueError("state_file 必须是非空字符串")

        voice_process = raw.get("voice_process", DEFAULT_CONFIG["voice_process"])
        if not isinstance(voice_process, str) or not voice_process.strip().lower().endswith(".exe"):
            raise ValueError("voice_process 必须是 .exe 进程名")

        interval = raw.get("poll_interval_ms", DEFAULT_CONFIG["poll_interval_ms"])
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise ValueError("poll_interval_ms 必须是数字")
        interval = int(interval)
        if not 10 <= interval <= 1000:
            raise ValueError("poll_interval_ms 允许范围是 10–1000")

        return cls(
            protected_processes=tuple(cleaned),
            state_file=state_file.strip(),
            voice_process=voice_process.strip(),
            poll_interval_ms=interval,
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "protected_processes": list(self.protected_processes),
            "state_file": self.state_file,
            "voice_process": self.voice_process,
            "poll_interval_ms": self.poll_interval_ms,
        }


def load_config(path: Path = CONFIG_PATH) -> GuardConfig:
    if not path.exists():
        try:
            save_config(GuardConfig(), path)
            log.info("未找到配置，已生成默认配置：%s", path)
        except OSError as exc:
            log.warning("无法写入默认配置（使用内置默认值）：%s", exc)
        return GuardConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        return GuardConfig.from_mapping(raw)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        log.error("配置文件无效，改用内置默认值：%s", exc)
        return GuardConfig()


def save_config(config: GuardConfig, path: Path = CONFIG_PATH) -> None:
    path.write_text(
        json.dumps(config.to_mapping(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# LofiPlayer 自己的播放状态（用于区分“用户主动静音/暂停”和“微信输入法静音”）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlayerState:
    state: str
    muted: bool


def read_player_state(exe_path: str, state_file: str) -> PlayerState | None:
    """读取 LofiPlayer 的 player.state。读取失败返回 None，由调用方保守处理。"""
    if not exe_path:
        return None
    try:
        state_path = Path(state_file)
        if not state_path.is_absolute():
            state_path = Path(exe_path).parent / state_path
        fields = state_path.read_text(encoding="utf-8-sig").strip().split("|")
        if len(fields) < 9:
            return None
        return PlayerState(state=fields[0].strip().lower(), muted=fields[8].strip() == "1")
    except (OSError, UnicodeError):
        return None


# ---------------------------------------------------------------------------
# WASAPI 音频会话
# ---------------------------------------------------------------------------


@dataclass
class AudioSessionInfo:
    key: str
    pid: int
    process_name: str
    exe: str
    state: int
    muted: bool
    device_name: str = ""
    volume: Any = field(default=None, repr=False, compare=False)


class AudioBackend(Protocol):
    def capture_active(self) -> bool: ...

    def protected_sessions(self, process_names: tuple[str, ...]) -> list[AudioSessionInfo]: ...

    def set_mute(self, session: AudioSessionInfo, muted: bool) -> None: ...


try:  # 仅在 Windows 上可用；单元测试可以注入假后端，无需导入成功。
    import psutil
    from pycaw.api.audiopolicy import IAudioSessionControl2
    from pycaw.constants import DEVICE_STATE, EDataFlow
    from pycaw.utils import AudioSession, AudioUtilities

    _AUDIO_IMPORT_ERROR: Exception | None = None
except Exception as exc:  # pragma: no cover - 仅在依赖缺失时触发
    psutil = None  # type: ignore[assignment]
    _AUDIO_IMPORT_ERROR = exc


class WindowsAudioBackend:
    """对 pycaw/comtypes 的薄封装。所有方法应在同一个已 CoInitialize 的线程里调用。"""

    def __init__(self, voice_process: str) -> None:
        if _AUDIO_IMPORT_ERROR is not None:
            raise RuntimeError(f"音频依赖未安装或不完整：{_AUDIO_IMPORT_ERROR}")
        self.voice_process = voice_process.lower()
        self._process_cache: dict[int, tuple[str | None, str]] = {}

    def _process_info(self, pid: int) -> tuple[str | None, str]:
        cached = self._process_cache.get(pid)
        if cached is not None:
            return cached
        name: str | None = None
        exe = ""
        try:
            proc = psutil.Process(pid)
            name = proc.name()
            try:
                exe = proc.exe()
            except Exception:
                exe = ""
        except Exception:
            pass
        if len(self._process_cache) >= 1024:
            self._process_cache.clear()
        self._process_cache[pid] = (name, exe)
        return name, exe

    @staticmethod
    def _iter_device_sessions(device: Any):
        """逐个产出一个音频端点上的会话，跳过激活失败或已过期的会话。"""
        try:
            enumerator = device.AudioSessionManager.GetSessionEnumerator()
        except Exception:
            return
        for index in range(enumerator.GetCount()):
            try:
                control = enumerator.GetSession(index)
                yield AudioSession(control.QueryInterface(IAudioSessionControl2))
            except Exception:
                continue

    def capture_active(self) -> bool:
        """所有活动麦克风上是否存在 wetype_update.exe 的 Active 采集会话。

        耳机插入后，系统默认麦克风可能变成耳机自带麦克风，而微信输入法仍从另一个
        麦克风（例如 Realtek 麦克风阵列）采集；只检查默认麦克风会漏掉录音状态。
        """
        devices = AudioUtilities.GetAllDevices(
            data_flow=EDataFlow.eCapture.value,
            device_state=DEVICE_STATE.ACTIVE.value,
        )
        for device in devices:
            for session in self._iter_device_sessions(device):
                try:
                    name, _ = self._process_info(int(session.ProcessId))
                    if (
                        name
                        and name.lower() == self.voice_process
                        and int(session.State) == SESSION_STATE_ACTIVE
                    ):
                        return True
                except Exception:
                    continue
        return False

    def protected_sessions(self, process_names: tuple[str, ...]) -> list[AudioSessionInfo]:
        """所有活动播放设备上属于受保护进程的会话（只读枚举，不修改任何会话）。"""
        wanted = {name.lower() for name in process_names}
        result: list[AudioSessionInfo] = []
        devices = AudioUtilities.GetAllDevices(
            data_flow=EDataFlow.eRender.value,
            device_state=DEVICE_STATE.ACTIVE.value,
        )
        for device in devices:
            device_name = str(getattr(device, "FriendlyName", "") or "")
            for session in self._iter_device_sessions(device):
                try:
                    pid = int(session.ProcessId)
                    name, exe = self._process_info(pid)
                    if not name or name.lower() not in wanted:
                        continue
                    volume = session.SimpleAudioVolume
                    muted = bool(volume.GetMute())
                    result.append(
                        AudioSessionInfo(
                            key=str(session.InstanceIdentifier),
                            pid=pid,
                            process_name=name,
                            exe=exe,
                            state=int(session.State),
                            muted=muted,
                            device_name=device_name,
                            volume=volume,
                        )
                    )
                except Exception:
                    # 进程退出或会话过期时属性访问可能抛异常，直接跳过。
                    continue
        return result

    def set_mute(self, session: AudioSessionInfo, muted: bool) -> None:
        if session.volume is None:
            raise RuntimeError("会话没有可用的音量控制接口")
        session.volume.SetMute(1 if muted else 0, None)

    def describe_playback_sessions(self) -> list[dict[str, Any]]:
        """诊断用：列出所有活动播放设备上的全部会话。"""
        rows: list[dict[str, Any]] = []
        devices = AudioUtilities.GetAllDevices(
            data_flow=EDataFlow.eRender.value,
            device_state=DEVICE_STATE.ACTIVE.value,
        )
        for device in devices:
            device_name = str(getattr(device, "FriendlyName", "") or "")
            for session in self._iter_device_sessions(device):
                try:
                    pid = int(session.ProcessId)
                    name, exe = self._process_info(pid)
                    rows.append(
                        {
                            "device": device_name,
                            "pid": pid,
                            "process_name": name or "?",
                            "state": int(session.State),
                            "muted": bool(session.SimpleAudioVolume.GetMute()),
                            "exe": exe,
                        }
                    )
                except Exception:
                    continue
        return rows

    def describe_voice_capture_sessions(self) -> list[dict[str, Any]]:
        """诊断用：列出所有活动麦克风上录音进程的采集会话。"""
        rows: list[dict[str, Any]] = []
        devices = AudioUtilities.GetAllDevices(
            data_flow=EDataFlow.eCapture.value,
            device_state=DEVICE_STATE.ACTIVE.value,
        )
        for device in devices:
            device_name = str(getattr(device, "FriendlyName", "") or "")
            for session in self._iter_device_sessions(device):
                try:
                    pid = int(session.ProcessId)
                    name, _ = self._process_info(pid)
                    if name and name.lower() == self.voice_process:
                        rows.append(
                            {
                                "device": device_name,
                                "pid": pid,
                                "process_name": name,
                                "state": int(session.State),
                            }
                        )
                except Exception:
                    continue
        return rows


# ---------------------------------------------------------------------------
# 核心状态机
# ---------------------------------------------------------------------------


@dataclass
class GuardStatus:
    enabled: bool = True
    capture_active: bool = False
    protected_sessions: int = 0
    total_interventions: int = 0
    last_event: str = "等待微信输入法录音"


class GuardEngine:
    """轮询并执行“录音期间只解除受保护会话静音”的状态机。"""

    def __init__(
        self,
        backend: AudioBackend,
        config: GuardConfig,
        status: GuardStatus | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.backend = backend
        self.config = config
        self.status = status or GuardStatus()
        self.clock = clock
        self.on_change = on_change
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._in_capture = False
        self._capture_started_at: float | None = None
        self._round_unmuted: set[str] = set()
        self._observed_unmuted: set[str] = set()
        self._total_interventions = 0
        self._consecutive_errors = 0
        self._last_error_log_at = 0.0

    # -- 外部控制 ---------------------------------------------------------

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.status.enabled = bool(enabled)
            self._in_capture = False
            self._capture_started_at = None
            self._round_unmuted.clear()
            self._observed_unmuted.clear()
            self.status.capture_active = False
            self.status.last_event = "等待微信输入法录音" if enabled else "保护已暂停"
            log.info("保护已%s", "开启" if enabled else "暂停")
        self._notify()

    def start_thread(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop_event.clear()

        def target() -> None:
            from comtypes import CoInitialize, CoUninitialize

            CoInitialize()
            try:
                self.run_loop()
            except Exception:
                log.exception("守护线程异常退出")
            finally:
                CoUninitialize()

        self._thread = threading.Thread(target=target, name="LofiGuardEngine", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop_event.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def run_loop(self, run_seconds: float | None = None) -> None:
        """在当前线程运行；调用方负责 CoInitialize（start_thread 已处理）。"""
        deadline = None if run_seconds is None else self.clock() + max(0.0, run_seconds)
        interval = self.config.poll_interval_ms / 1000.0
        while not self._stop_event.is_set():
            now = self.clock()
            if deadline is not None and now >= deadline:
                break
            started = self.clock()
            try:
                self.tick(started)
            except Exception:
                # tick 已尽量吞掉异常；这里兜底，防止轮询线程因意外错误退出。
                log.exception("轮询发生未预期错误")
            elapsed = self.clock() - started
            wait = max(0.0, interval - elapsed)
            if deadline is not None:
                wait = min(wait, max(0.0, deadline - self.clock()))
            if wait > 0:
                self._stop_event.wait(wait)
            elif elapsed <= 0:
                time.sleep(interval)

    # -- 单次轮询 ---------------------------------------------------------

    def tick(self, now: float | None = None) -> None:
        with self._lock:
            now = self.clock() if now is None else now
            if not self.status.enabled:
                return
            try:
                capture = bool(self.backend.capture_active())
                sessions = list(self.backend.protected_sessions(self.config.protected_processes))
            except Exception as exc:
                self._handle_backend_error(now, exc)
                return
            self._consecutive_errors = 0

            changed = False
            capture_started = capture and not self._in_capture
            capture_ended = (not capture) and self._in_capture

            if capture_started:
                self._capture_started_at = now
                self._round_unmuted.clear()
                self._observed_unmuted.clear()
                log.info("检测到微信输入法开始录音")
                changed = True

            # 记录本轮里见到过的“原本就在播放且未静音”的会话，作为状态文件不可用时的保守回退依据。
            for session in sessions:
                if session.state == SESSION_STATE_ACTIVE and not session.muted:
                    self._observed_unmuted.add(session.key)

            if capture:
                self._in_capture = True
                for session in sessions:
                    if session.state != SESSION_STATE_ACTIVE or not session.muted:
                        continue
                    if not self._should_keep_playing(session):
                        continue
                    try:
                        self.backend.set_mute(session, False)
                    except Exception as exc:
                        log.warning("解除 %s 的静音失败：%s", session.process_name, exc)
                        continue
                    session.muted = False
                    self._observed_unmuted.add(session.key)
                    first_in_round = session.key not in self._round_unmuted
                    self._round_unmuted.add(session.key)
                    self._total_interventions += 1
                    elapsed_ms = 0.0
                    if self._capture_started_at is not None:
                        elapsed_ms = max(0.0, (now - self._capture_started_at) * 1000.0)
                    if first_in_round:
                        log.info(
                            "已解除微信输入法对 %s 的静音"
                            "（pid=%s，设备=%s，本轮第 %.0f ms），轻音乐继续播放",
                            session.process_name,
                            session.pid,
                            session.device_name or "未知设备",
                            elapsed_ms,
                        )
                    else:
                        log.debug(
                            "再次解除微信输入法对 %s 的静音（pid=%s，设备=%s）",
                            session.process_name,
                            session.pid,
                            session.device_name or "未知设备",
                        )
                new_event = (
                    "微信输入法正在录音 · 轻音乐继续播放"
                    if self._round_unmuted
                    else "微信输入法正在录音"
                )
                if self.status.last_event != new_event:
                    self.status.last_event = new_event
                    changed = True

            if capture_ended:
                self._in_capture = False
                self._capture_started_at = None
                log.info(
                    "检测到微信输入法结束录音（本轮保持播放 %d 次，涉及 %d 个会话）",
                    len(self._round_unmuted),
                    len(self._round_unmuted),
                )
                self.status.last_event = "等待微信输入法录音"
                changed = True

            self.status.capture_active = capture
            self.status.protected_sessions = len(sessions)
            self.status.total_interventions = self._total_interventions
            if changed:
                self._notify()

    def _should_keep_playing(self, session: AudioSessionInfo) -> bool:
        """判断被静音的会话是否应继续保持播放。

        优先使用 LofiPlayer 自己的 player.state：只有“正在播放/加载”且未被用户静音时才解除静音。
        这样用户事先在 Rainmeter 上点的静音、或录音中主动点的静音/暂停都不会被覆盖。
        """
        player_state = read_player_state(session.exe, self.config.state_file)
        if player_state is not None:
            return player_state.state in ("playing", "loading") and not player_state.muted
        # 没有状态文件时：只恢复本轮里曾经确认处于“播放且未静音”的会话，保守避免覆盖用户静音。
        return session.key in self._observed_unmuted

    def _handle_backend_error(self, now: float, exc: Exception) -> None:
        self._consecutive_errors += 1
        if self._consecutive_errors <= 3 or now - self._last_error_log_at >= 30.0:
            self._last_error_log_at = now
            log.warning("枚举音频会话失败（第 %d 次）：%s", self._consecutive_errors, exc)

    def _notify(self) -> None:
        callback = self.on_change
        if callback is None:
            return
        try:
            callback()
        except Exception:
            log.debug("界面刷新回调异常", exc_info=True)


# ---------------------------------------------------------------------------
# 开机自启、单实例、日志与图标
# ---------------------------------------------------------------------------


def autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --tray'
    # 优先使用基础安装（而不是 .venv）的 pythonw.exe，原因见文件顶部的说明。
    candidates = [
        Path(sys.base_prefix) / "pythonw.exe",
        Path(sys.executable).with_name("pythonw.exe"),
        Path(sys.executable),
    ]
    interpreter = str(next((p for p in candidates if p.exists()), Path(sys.executable)))
    return f'"{interpreter}" "{Path(__file__).resolve()}" --tray'


def is_autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, AUTORUN_KEY, 0, winreg.KEY_QUERY_VALUE
        ) as key:
            value, _ = winreg.QueryValueEx(key, AUTORUN_VALUE)
            return bool(str(value).strip())
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, AUTORUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(key, AUTORUN_VALUE, 0, winreg.REG_SZ, autostart_command())
            else:
                with contextlib.suppress(FileNotFoundError):
                    winreg.DeleteValue(key, AUTORUN_VALUE)
        log.info("开机自启已%s：%s", "开启" if enabled else "关闭", autostart_command())
        return True
    except OSError as exc:
        log.error("设置开机自启失败：%s", exc)
        return False


def acquire_single_instance() -> tuple[bool, int]:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return False, 0
    already_exists = kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    return (not already_exists), int(handle)


def release_single_instance(handle: int) -> None:
    if not handle:
        return
    kernel32 = ctypes.windll.kernel32
    with contextlib.suppress(Exception):
        kernel32.ReleaseMutex(handle)
    kernel32.CloseHandle(handle)


def setup_logging(min_level: int, console: bool) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(min_level)
    # pycaw 底层大量 DEBUG 日志会淹没本程序的事件日志，也让日志文件迅速膨胀。
    logging.getLogger("comtypes").setLevel(logging.WARNING)
    logging.getLogger("PIL").setLevel(logging.WARNING)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        with contextlib.suppress(Exception):
            handler.close()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(
        LOG_PATH, maxBytes=512 * 1024, backupCount=2, encoding="utf-8"
    )
    file_handler.setLevel(min_level)
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    if console:
        stream = logging.StreamHandler()
        stream.setLevel(min_level)
        stream.setFormatter(formatter)
        root.addHandler(stream)


def make_tray_image(enabled: bool = True, active: bool = False):
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    if not enabled:
        background = (100, 116, 139, 255)
    elif active:
        background = (5, 150, 105, 255)
    else:
        background = (37, 99, 235, 255)
    draw.rounded_rectangle((4, 4, 60, 60), radius=16, fill=background)
    ink = (255, 255, 255, 255)
    # 简化音符：两个符头 + 两根符干 + 一条符杠
    draw.ellipse((13, 37, 27, 49), fill=ink)
    draw.ellipse((35, 31, 49, 43), fill=ink)
    draw.rectangle((24, 18, 27, 43), fill=ink)
    draw.rectangle((46, 12, 49, 37), fill=ink)
    draw.polygon([(24, 16), (49, 10), (49, 19), (24, 25)], fill=ink)
    if active:
        draw.ellipse((44, 44, 60, 60), fill=(190, 242, 100, 255), outline=background, width=3)
    return image


class TrayApp:
    def __init__(self, engine: GuardEngine) -> None:
        self.engine = engine
        self.icon: Any = None

    def _refresh(self) -> None:
        icon = self.icon
        if icon is None:
            return
        status = self.engine.status
        try:
            icon.icon = make_tray_image(status.enabled, status.capture_active)
            icon.title = f"{APP_NAME} · {status.last_event}"
        except Exception:
            log.debug("刷新托盘图标失败", exc_info=True)

    def _toggle_enabled(self, icon: Any, item: Any) -> None:
        self.engine.set_enabled(not self.engine.status.enabled)
        self._refresh()
        with contextlib.suppress(Exception):
            icon.update_menu()

    def _toggle_autostart(self, icon: Any, item: Any) -> None:
        set_autostart(not is_autostart_enabled())
        with contextlib.suppress(Exception):
            icon.update_menu()

    def _open_log(self, icon: Any, item: Any) -> None:
        try:
            if not LOG_PATH.exists():
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                LOG_PATH.touch()
            os.startfile(LOG_PATH)  # type: ignore[attr-defined]
        except Exception as exc:
            log.warning("打开日志失败：%s", exc)

    def _open_folder(self, icon: Any, item: Any) -> None:
        try:
            os.startfile(PROJECT_DIR)  # type: ignore[attr-defined]
        except Exception as exc:
            log.warning("打开项目文件夹失败：%s", exc)

    def _quit(self, icon: Any, item: Any) -> None:
        log.info("用户退出托盘程序")
        self.engine.stop()
        icon.stop()

    def run(self) -> None:
        import pystray

        menu = pystray.Menu(
            pystray.MenuItem(
                lambda item: "保护已开启" if self.engine.status.enabled else "保护已暂停",
                self._toggle_enabled,
                checked=lambda item: self.engine.status.enabled,
            ),
            pystray.MenuItem(
                "开机自启",
                self._toggle_autostart,
                checked=lambda item: is_autostart_enabled(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda item: self.engine.status.last_event,
                None,
                enabled=False,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("打开日志", self._open_log),
            pystray.MenuItem("打开项目文件夹", self._open_folder),
            pystray.MenuItem("退出", self._quit),
        )
        icon = pystray.Icon(APP_NAME, make_tray_image(True, False), APP_NAME, menu)
        self.icon = icon
        self.engine.on_change = self._refresh

        def setup(active_icon: Any) -> None:
            self.engine.start_thread()
            self._refresh()

        try:
            icon.run(setup=setup)
        finally:
            self.engine.stop()
            self.engine.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 诊断
# ---------------------------------------------------------------------------


def run_diagnose(config: GuardConfig) -> int:
    from comtypes import CoInitialize, CoUninitialize

    CoInitialize()
    try:
        backend = WindowsAudioBackend(config.voice_process)
        names = {name.lower() for name in config.protected_processes}
        state_names = {0: "Inactive", 1: "Active", 2: "Expired"}
        print(f"配置文件：{CONFIG_PATH}")
        print(f"受保护进程：{', '.join(config.protected_processes)}")
        print(
            f"微信输入法录音中（检查全部活动麦克风）：{'是' if backend.capture_active() else '否'}"
        )
        capture_rows = backend.describe_voice_capture_sessions()
        print("微信输入法采集会话（全部活动麦克风）：")
        if capture_rows:
            for row in capture_rows:
                state = state_names.get(row["state"], row["state"])
                print(f"  [{row['device']}] pid={row['pid']} state={state}")
        else:
            print("  （未发现）")
        rows = backend.describe_playback_sessions()
        print("播放会话（全部活动播放设备）：")
        current_device = None
        for row in rows:
            if row["device"] != current_device:
                current_device = row["device"]
                print(f"[{current_device or '未知设备'}]")
            name = row["process_name"]
            marker = "  <-- 受保护" if name.lower() in names else ""
            state_name = state_names.get(row["state"], row["state"])
            print(
                f"  pid={row['pid']:<6} {name:<28} state={state_name:<8} "
                f"mute={int(row['muted'])}{marker}"
            )
        seen_targets: set[tuple[str, str, int]] = set()
        for row in rows:
            if row["process_name"].lower() in names:
                key = (row["device"], row["process_name"], row["pid"])
                if key in seen_targets:
                    continue
                seen_targets.add(key)
                player = read_player_state(row["exe"], config.state_file)
                if player is None:
                    print(
                        f"  [{row['device']}] {row['process_name']} (pid={row['pid']})："
                        f"未读到 {config.state_file}"
                    )
                else:
                    prefix = f"  [{row['device']}] {row['process_name']} (pid={row['pid']})"
                    print(f"{prefix}：player.state={player.state}，用户静音={player.muted}")
        return 0
    finally:
        CoUninitialize()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lofi_guard.py",
        description="微信输入法语音输入时，保持 LofiPlayer 轻音乐继续播放的外部守护工具。",
    )
    parser.add_argument("--tray", action="store_true", help="显示系统托盘图标并常驻（默认行为）")
    parser.add_argument("--no-tray", action="store_true", help="不显示托盘，在当前终端运行")
    parser.add_argument(
        "--run-seconds",
        type=float,
        default=None,
        help="运行指定秒数后自动退出（配合 --no-tray 用于测试/排障）",
    )
    parser.add_argument(
        "--diagnose", action="store_true", help="打印当前音频会话后退出，不做任何修改"
    )
    parser.add_argument(
        "--install-autostart", action="store_true", help="写入 HKCU Run 实现开机自启"
    )
    parser.add_argument("--uninstall-autostart", action="store_true", help="移除开机自启")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="日志级别（默认 INFO）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    # 诊断输出统一用 UTF-8，避免重定向到文件或管道时中文变成乱码。
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            with contextlib.suppress(AttributeError, ValueError, OSError):
                stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    no_tray = args.no_tray or args.diagnose or args.install_autostart or args.uninstall_autostart
    setup_logging(getattr(logging, args.log_level), console=no_tray)

    if args.install_autostart or args.uninstall_autostart:
        ok = set_autostart(bool(args.install_autostart))
        print(
            ("已开启开机自启：" if args.install_autostart else "已关闭开机自启")
            if ok
            else "设置开机自启失败，详见日志"
        )
        return 0 if ok else 1

    config = load_config()

    if args.diagnose:
        try:
            return run_diagnose(config)
        except Exception as exc:
            log.error("诊断失败：%s", exc)
            return 1

    acquired, mutex = acquire_single_instance()
    if not acquired:
        log.info("已有 LofiGuard 实例在运行，本次启动忽略")
        print("LofiGuard 已经在运行。")
        return 0

    try:
        if args.no_tray:
            from comtypes import CoInitialize, CoUninitialize

            CoInitialize()
            try:
                backend = WindowsAudioBackend(config.voice_process)
                engine = GuardEngine(backend, config)
                log.info(
                    "%s %s 启动（headless）：保护 %s，录音进程 %s，轮询 %d ms",
                    APP_NAME,
                    APP_VERSION,
                    ", ".join(config.protected_processes),
                    config.voice_process,
                    config.poll_interval_ms,
                )
                protected = ", ".join(config.protected_processes)
                print(f"{APP_NAME} {APP_VERSION} 正在运行：保护 {protected}（Ctrl+C 退出）")
                try:
                    engine.run_loop(args.run_seconds)
                except KeyboardInterrupt:
                    print("\n已退出。")
                finally:
                    engine.stop()
                return 0
            finally:
                CoUninitialize()

        backend = WindowsAudioBackend(config.voice_process)
        engine = GuardEngine(backend, config)
        log.info(
            "%s %s 启动（tray）：保护 %s，录音进程 %s，轮询 %d ms",
            APP_NAME,
            APP_VERSION,
            ", ".join(config.protected_processes),
            config.voice_process,
            config.poll_interval_ms,
        )
        TrayApp(engine).run()
        return 0
    except Exception:
        log.exception("启动失败")
        return 1
    finally:
        release_single_instance(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
