"""LofiGuard：让 LofiPlayer 的轻音乐在微信输入法语音输入时继续播放。

工作原理
--------
微信输入法录音时会枚举默认播放设备上的其它音频会话并调用 ISimpleAudioVolume::SetMute(TRUE)，
录音结束后再恢复。LofiGuard 用低级键盘钩子旁路观察配置的触发键（默认右 Alt）；每次按下触发键后
最多探测一小段时间（默认 1.5 秒），一旦把受保护会话恢复为非静音就立即停止轮询，空闲时只按配置
间隔做低频兜底。其它应用的音频会话完全不会被本工具修改。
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
from ctypes import wintypes
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Protocol

APP_NAME = "LofiGuard"
APP_VERSION = "1.1.0"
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

# 低级键盘钩子旁路观察触发键的匹配表。
# 每项为 (vkCode, 必须置位的 flags, 必须清零的 flags)；最后一项兼容通用 VK_MENU/VK_CONTROL
# 加扩展键位的情况。
_LLKHF_EXTENDED = 0x01
HOTKEY_SPECS: dict[str, tuple[tuple[int, int, int], ...]] = {
    "RALT": ((0xA5, 0, 0), (0x12, _LLKHF_EXTENDED, 0)),
    "LALT": ((0xA4, 0, 0), (0x12, 0, _LLKHF_EXTENDED)),
    "RCTRL": ((0xA3, 0, 0), (0x11, _LLKHF_EXTENDED, 0)),
    "LCTRL": ((0xA2, 0, 0), (0x11, 0, _LLKHF_EXTENDED)),
    "RSHIFT": ((0xA1, 0, 0),),
    "LSHIFT": ((0xA0, 0, 0),),
}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


class ConfigError(ValueError):
    """配置文件缺失、格式错误或字段无效。"""


def _require_mapping_int(raw: dict[str, Any], key: str, minimum: int, maximum: int) -> int:
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{key} 必须是数字")
    value = int(value)
    if not minimum <= value <= maximum:
        raise ConfigError(f"{key} 允许范围是 {minimum}–{maximum}")
    return value


@dataclass(frozen=True)
class GuardConfig:
    """配置全部来自 config.json；这里不保留任何内置默认值。"""

    protected_processes: tuple[str, ...]
    state_file: str
    voice_process: str
    hotkey: str
    hotkey_probe_ms: int
    poll_interval_ms: int
    idle_poll_interval_ms: int

    @classmethod
    def from_mapping(cls, raw: Any) -> GuardConfig:
        if not isinstance(raw, dict):
            raise ConfigError("配置根节点必须是 JSON 对象")
        required = (
            "protected_processes",
            "state_file",
            "voice_process",
            "hotkey",
            "hotkey_probe_ms",
            "poll_interval_ms",
            "idle_poll_interval_ms",
        )
        missing = [key for key in required if key not in raw]
        if missing:
            raise ConfigError("配置缺少字段：" + ", ".join(missing))

        processes = raw["protected_processes"]
        if isinstance(processes, str):
            processes = [processes]
        if not isinstance(processes, (list, tuple)):
            raise ConfigError("protected_processes 必须是字符串列表")
        cleaned: list[str] = []
        for name in processes:
            if not isinstance(name, str) or not name.strip():
                raise ConfigError("protected_processes 不能包含空名称")
            value = name.strip()
            if not value.lower().endswith(".exe"):
                raise ConfigError(f"protected_processes 需要写进程文件名（.exe）：{value}")
            if value.lower() not in (x.lower() for x in cleaned):
                cleaned.append(value)
        if not cleaned:
            raise ConfigError("protected_processes 不能为空")

        state_file = raw["state_file"]
        if not isinstance(state_file, str) or not state_file.strip():
            raise ConfigError("state_file 必须是非空字符串")

        voice_process = raw["voice_process"]
        if not isinstance(voice_process, str) or not voice_process.strip().lower().endswith(".exe"):
            raise ConfigError("voice_process 必须是 .exe 进程名")

        raw_hotkey = raw["hotkey"]
        if raw_hotkey is None:
            hotkey = ""
        elif isinstance(raw_hotkey, str):
            hotkey = raw_hotkey.strip().upper().replace("_", "").replace("-", "")
        else:
            raise ConfigError("hotkey 必须是字符串或 null")
        if hotkey in ("", "NONE", "OFF", "DISABLED"):
            hotkey = ""
        elif hotkey not in HOTKEY_SPECS:
            supported = ", ".join(HOTKEY_SPECS)
            raise ConfigError(
                f"不支持的 hotkey：{raw_hotkey!r}；可选 {supported}，或留空/null 关闭"
            )

        probe_ms = _require_mapping_int(raw, "hotkey_probe_ms", 100, 10000)
        interval = _require_mapping_int(raw, "poll_interval_ms", 10, 1000)
        idle_interval = _require_mapping_int(raw, "idle_poll_interval_ms", 0, 60000)
        if idle_interval != 0 and idle_interval < 100:
            raise ConfigError("idle_poll_interval_ms 允许 0（关闭兜底）或 100–60000")
        if idle_interval != 0 and idle_interval < interval:
            raise ConfigError("idle_poll_interval_ms 为 0 或不能小于 poll_interval_ms")

        return cls(
            protected_processes=tuple(cleaned),
            state_file=state_file.strip(),
            voice_process=voice_process.strip(),
            hotkey=hotkey,
            hotkey_probe_ms=probe_ms,
            poll_interval_ms=interval,
            idle_poll_interval_ms=idle_interval,
        )

    def to_mapping(self) -> dict[str, Any]:
        return {
            "protected_processes": list(self.protected_processes),
            "state_file": self.state_file,
            "voice_process": self.voice_process,
            "hotkey": self.hotkey or None,
            "hotkey_probe_ms": self.hotkey_probe_ms,
            "poll_interval_ms": self.poll_interval_ms,
            "idle_poll_interval_ms": self.idle_poll_interval_ms,
        }


def load_config(path: Path = CONFIG_PATH) -> GuardConfig:
    """读取配置。缺失或无效时抛出 ConfigError，绝不静默回退到内置默认值。"""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise ConfigError(f"找不到配置文件：{path}") from exc
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}：{exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"config.json 不是有效的 JSON（第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}"
        ) from exc
    return GuardConfig.from_mapping(raw)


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
    from comtypes import CLSCTX_ALL, CoCreateInstance
    from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
    from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
    from pycaw.constants import DEVICE_STATE, CLSID_MMDeviceEnumerator, EDataFlow
    from pycaw.utils import AudioSession, AudioUtilities

    _AUDIO_IMPORT_ERROR: Exception | None = None
except Exception as exc:  # pragma: no cover - 仅在依赖缺失时触发
    psutil = None  # type: ignore[assignment]
    _AUDIO_IMPORT_ERROR = exc


class WindowsAudioBackend:
    """对 pycaw/comtypes 的薄封装。所有方法应在同一个已 CoInitialize 的线程里调用。

    枚举时只调用 EnumAudioEndpoints 并直接 Activate 会话管理器，不再用
    AudioUtilities.GetAllDevices()/CreateDevice()：后者会读取整套设备属性，单次就耗时约 80ms。
    设备友好名按端点 id 缓存，只在新设备第一次出现时读取一次。
    """

    def __init__(self, voice_process: str) -> None:
        if _AUDIO_IMPORT_ERROR is not None:
            raise RuntimeError(f"音频依赖未安装或不完整：{_AUDIO_IMPORT_ERROR}")
        self.voice_process = voice_process.lower()
        self._process_cache: dict[int, tuple[str | None, str]] = {}
        self._device_names: dict[str, str] = {}

    @staticmethod
    def _active_endpoints(data_flow: int) -> list[Any]:
        enumerator = CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, CLSCTX_ALL)
        collection = enumerator.EnumAudioEndpoints(data_flow, DEVICE_STATE.ACTIVE.value)
        return [collection.Item(index) for index in range(collection.GetCount())]

    def _device_name(self, device: Any) -> str:
        device_id = str(device.GetId())
        cached = self._device_names.get(device_id)
        if cached is not None:
            return cached
        name = ""
        try:
            name = str(AudioUtilities.CreateDevice(device).FriendlyName or "")
        except Exception:
            name = ""
        if not name:
            name = f"设备 {device_id[-8:]}"
        if len(self._device_names) >= 64:
            self._device_names.clear()
        self._device_names[device_id] = name
        return name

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
            manager = device.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(
                IAudioSessionManager2
            )
            enumerator = manager.GetSessionEnumerator()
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
        for device in self._active_endpoints(EDataFlow.eCapture.value):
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
        for device in self._active_endpoints(EDataFlow.eRender.value):
            device_name = self._device_name(device)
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
        for device in self._active_endpoints(EDataFlow.eRender.value):
            device_name = self._device_name(device)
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
        for device in self._active_endpoints(EDataFlow.eCapture.value):
            device_name = self._device_name(device)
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
# 触发键监听（低级键盘钩子，只旁路观察、不拦截按键）
# ---------------------------------------------------------------------------


_WH_KEYBOARD_LL = 13
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_SYSKEYDOWN = 0x0104
_WM_SYSKEYUP = 0x0105
_WM_QUIT = 0x0012


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class LowLevelHotkey:
    """在独立线程里安装 WH_KEYBOARD_LL，只识别配置的触发键。

    钩子回调只做键码比较和两个轻量回调（设置时间戳/唤醒事件），不进行任何 COM 或日志 IO。
    返回 CallNextHookEx 的值，不拦截按键；其它按键不会记录、也不会传给引擎。
    """

    def __init__(
        self,
        hotkey: str,
        on_down: Callable[[], None],
        on_up: Callable[[], None],
    ) -> None:
        if hotkey not in HOTKEY_SPECS:
            raise ValueError(f"unsupported hotkey: {hotkey}")
        self.hotkey = hotkey
        self._specs = HOTKEY_SPECS[hotkey]
        self._on_down = on_down
        self._on_up = on_up
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._ok = False
        self._error = ""
        self._thread_id = 0
        self._hook: Any = None
        self._hook_proc: Any = None
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_signatures()

    @property
    def error(self) -> str:
        return self._error

    def _configure_signatures(self) -> None:
        user32 = self._user32
        kernel32 = self._kernel32
        self._hook_proc_type = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
        )
        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            self._hook_proc_type,
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        user32.SetWindowsHookExW.restype = wintypes.HANDLE
        user32.CallNextHookEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = ctypes.c_int
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    def start(self, timeout: float = 2.0) -> bool:
        if self._thread is not None:
            return self._ok
        self._thread = threading.Thread(target=self._run, name="LofiGuardHotkey", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self._error = "热键监听线程启动超时"
            return False
        return self._ok

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        if thread.is_alive() and self._thread_id:
            with contextlib.suppress(Exception):
                self._user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
        thread.join(timeout=1.5)

    def _run(self) -> None:
        user32 = self._user32
        self._thread_id = int(self._kernel32.GetCurrentThreadId())
        try:
            self._hook_proc = self._hook_proc_type(self._hook_callback)
            self._hook = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, self._hook_proc, None, 0)
            if not self._hook:
                self._error = f"SetWindowsHookExW 失败，WinError {ctypes.get_last_error()}"
                return
            # 确保本线程有消息队列，这样 stop() 可以用 PostThreadMessageW(WM_QUIT)
            # 唤醒 GetMessageW。
            msg = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            self._ok = True
            self._ready.set()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:  # 线程内异常要带回给 start()，否则引擎无法回退
            self._error = str(exc)
        finally:
            self._ready.set()
            hook = self._hook
            self._hook = None
            if hook:
                with contextlib.suppress(Exception):
                    user32.UnhookWindowsHookEx(hook)

    def _matches(self, kb: _KBDLLHOOKSTRUCT) -> bool:
        flags = int(kb.flags)
        for vk_code, required, forbidden in self._specs:
            if (
                int(kb.vkCode) == vk_code
                and (flags & required) == required
                and (flags & forbidden) == 0
            ):
                return True
        return False

    def _hook_callback(self, code: int, w_param: int, l_param: int) -> int:
        try:
            if code == 0:
                kb = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                if self._matches(kb):
                    if w_param in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
                        self._on_down()
                    elif w_param in (_WM_KEYUP, _WM_SYSKEYUP):
                        self._on_up()
        except Exception:
            # 回调里绝不能把异常抛回 user32；也不做日志，避免在钩子内产生 IO。
            pass
        return int(self._user32.CallNextHookEx(self._hook, code, w_param, l_param))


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
        self._wake_event = threading.Event()
        self._hotkey_listener: LowLevelHotkey | None = None
        self._hotkey_gating = False
        self._episode_active = False
        self._episode_deadline: float | None = None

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
        self._wake_event.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def run_loop(self, run_seconds: float | None = None) -> None:
        """在当前线程运行；调用方负责 CoInitialize（start_thread 已处理）。"""
        deadline = None if run_seconds is None else self.clock() + max(0.0, run_seconds)
        self._hotkey_gating = False
        self._episode_active = False
        self._episode_deadline = None
        listener: LowLevelHotkey | None = None
        if self.config.hotkey:
            candidate = LowLevelHotkey(self.config.hotkey, self._on_hotkey_down, self._on_hotkey_up)
            if candidate.start():
                listener = candidate
                self._hotkey_listener = candidate
                self._hotkey_gating = True
                idle_text = (
                    f"{self.config.idle_poll_interval_ms} ms"
                    if self.config.idle_poll_interval_ms
                    else "关闭"
                )
                log.info(
                    "触发键监听已启用：%s；按下后最多探测 %d ms（每 %d ms），解除成功即停；"
                    "空闲兜底：%s",
                    self.config.hotkey,
                    self.config.hotkey_probe_ms,
                    self.config.poll_interval_ms,
                    idle_text,
                )
            else:
                log.warning(
                    "触发键 %s 监听失败（%s），回退为每 %d ms 持续轮询",
                    self.config.hotkey,
                    candidate.error,
                    self.config.poll_interval_ms,
                )
        else:
            log.info(
                "触发键已关闭：每 %d ms 持续轮询（空闲兜底间隔不生效）",
                self.config.poll_interval_ms,
            )

        try:
            while not self._stop_event.is_set():
                # 先清除唤醒标志再做本轮检查：热键/停止事件若在本轮期间到达，
                # 等待会立即返回，不会丢失。
                self._wake_event.clear()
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
                interval_ms = self.current_poll_interval_ms(self.clock())
                if interval_ms <= 0:
                    wait: float | None = (
                        None if deadline is None else max(0.0, deadline - self.clock())
                    )
                else:
                    wait = max(0.0, interval_ms / 1000.0 - elapsed)
                    if deadline is not None:
                        wait = min(wait, max(0.0, deadline - self.clock()))
                if wait is None:
                    self._wake_event.wait()
                elif wait > 0:
                    self._wake_event.wait(wait)
                elif elapsed <= 0:
                    time.sleep(0.01)
        finally:
            if listener is not None:
                listener.stop()
            self._hotkey_listener = None
            self._hotkey_gating = False
            self._episode_active = False
            self._episode_deadline = None

    def current_poll_interval_ms(self, now: float | None = None) -> int:
        """当前应使用的音频轮询间隔。

        触发键启用时：按下触发键后，在 hotkey_probe_ms 探测窗口内使用 poll_interval_ms，
        直到成功解除一次静音或探测窗口到期；其余空闲时间使用 idle_poll_interval_ms（0 表示关闭）。
        未启用触发键（或监听失败回退）时始终使用 poll_interval_ms，保持对所有触发方式的兼容。
        """
        now = self.clock() if now is None else now
        if not self._hotkey_gating:
            return self.config.poll_interval_ms
        if (
            self._episode_active
            and self._episode_deadline is not None
            and now < self._episode_deadline
        ):
            return self.config.poll_interval_ms
        return self.config.idle_poll_interval_ms

    def _on_hotkey_down(self) -> None:
        # 由低级键盘钩子线程调用：只更新探测窗口，不做音频枚举或日志 IO。
        with self._lock:
            self._episode_active = True
            self._episode_deadline = self.clock() + self.config.hotkey_probe_ms / 1000.0
        self._wake_event.set()

    def _on_hotkey_up(self) -> None:
        # 松开按键不再触发额外轮询：探测窗口会在解除成功或超时后自行结束。
        return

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
                unmuted_any = False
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
                    unmuted_any = True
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
                if unmuted_any:
                    # 本次触发已生效：停止高频探测，等待下一次按键或空闲兜底。
                    self._episode_active = False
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
            f"触发键：{config.hotkey or '未启用'}，按后探测窗 {config.hotkey_probe_ms} ms，"
            f"活动轮询 {config.poll_interval_ms} ms，空闲兜底 "
            f"{config.idle_poll_interval_ms} ms"
        )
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

    try:
        config = load_config()
    except ConfigError as exc:
        log.error("配置错误：%s", exc)
        if sys.stderr is not None:
            print(f"配置错误：{exc}", file=sys.stderr)
        return 2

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
                trigger = f"触发键 {config.hotkey}" if config.hotkey else "触发键未启用"
                log.info(
                    "%s %s 启动（headless）：保护 %s，录音进程 %s，%s，"
                    "按下探测每 %d ms，空闲兜底每 %d ms",
                    APP_NAME,
                    APP_VERSION,
                    ", ".join(config.protected_processes),
                    config.voice_process,
                    trigger,
                    config.poll_interval_ms,
                    config.idle_poll_interval_ms,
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
        trigger = f"触发键 {config.hotkey}" if config.hotkey else "触发键未启用"
        log.info(
            "%s %s 启动（tray）：保护 %s，录音进程 %s，%s，按下探测每 %d ms，空闲兜底每 %d ms",
            APP_NAME,
            APP_VERSION,
            ", ".join(config.protected_processes),
            config.voice_process,
            trigger,
            config.poll_interval_ms,
            config.idle_poll_interval_ms,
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
