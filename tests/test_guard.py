"""LofiGuard 状态机测试（使用假音频后端，不触碰真实音频）。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lofi_guard import (
    AudioSessionInfo,
    GuardConfig,
    GuardEngine,
    GuardStatus,
    read_player_state,
)


def player_line(state: str = "playing", muted: bool = False) -> str:
    return f"{state}|1|1|2|1000|4000|0|97|{1 if muted else 0}|Track"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float = 0.02) -> float:
        self.now += seconds
        return self.now


class FakeBackend:
    def __init__(self) -> None:
        self.capture = False
        self.sessions: list[AudioSessionInfo] = []
        self.mute_calls: list[tuple[str, bool]] = []

    def capture_active(self) -> bool:
        return self.capture

    def protected_sessions(self, process_names: tuple[str, ...]) -> list[AudioSessionInfo]:
        wanted = {name.lower() for name in process_names}
        return [s for s in self.sessions if s.process_name.lower() in wanted]

    def set_mute(self, session: AudioSessionInfo, muted: bool) -> None:
        self.mute_calls.append((session.key, muted))
        session.muted = muted


class GuardEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.clock = FakeClock()
        self.backend = FakeBackend()
        self.status = GuardStatus()
        self.engine = GuardEngine(
            self.backend,
            GuardConfig(),
            status=self.status,
            clock=self.clock,
        )
        self.lofi = self.make_session("lofi-1", 101, "LofiPlayer.exe")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_session(
        self,
        key: str,
        pid: int,
        name: str,
        state: int = 1,
        muted: bool = False,
        device_name: str = "",
    ) -> AudioSessionInfo:
        session = AudioSessionInfo(
            key=key,
            pid=pid,
            process_name=name,
            exe=str(self.dir / name),
            state=state,
            muted=muted,
            device_name=device_name,
        )
        self.backend.sessions.append(session)
        return session

    def write_state(self, state: str = "playing", muted: bool = False) -> None:
        (self.dir / "player.state").write_text(player_line(state, muted), encoding="utf-8")

    def tick(self) -> None:
        self.engine.tick(self.clock.advance())

    def test_unmutes_only_protected_session_during_capture(self) -> None:
        self.write_state()
        other = self.make_session("qqmusic-1", 202, "QQMusic.exe", state=1, muted=True)
        self.backend.sessions.remove(self.lofi)
        self.backend.sessions.insert(0, self.lofi)
        self.backend.capture = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [])

        # 微信输入法把两个音频会话都静音。
        self.lofi.muted = True
        self.tick()

        self.assertEqual(self.backend.mute_calls, [("lofi-1", False)])
        self.assertFalse(self.lofi.muted)
        self.assertTrue(other.muted, "其它音乐源必须保持微信输入法设置的静音")
        self.assertTrue(self.status.capture_active)
        self.assertEqual(self.status.total_interventions, 1)
        self.assertIn("轻音乐继续播放", self.status.last_event)

    def test_capture_end_leaves_session_alone(self) -> None:
        self.write_state()
        self.backend.capture = True
        self.tick()
        self.lofi.muted = True
        self.tick()
        self.backend.capture = False
        self.tick()
        self.assertFalse(self.lofi.muted)
        self.assertEqual(self.backend.mute_calls, [("lofi-1", False)])
        self.assertFalse(self.status.capture_active)
        self.assertEqual(self.status.last_event, "等待微信输入法录音")

    def test_unmutes_when_already_muted_before_first_tick_of_capture(self) -> None:
        self.write_state()
        self.lofi.muted = True
        self.tick()  # 尚未录音：绝不能碰用户/其它程序造成的静音
        self.assertEqual(self.backend.mute_calls, [])
        self.backend.capture = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [("lofi-1", False)])

    def test_respects_user_mute_before_recording(self) -> None:
        self.write_state(muted=True)
        self.lofi.muted = True
        self.backend.capture = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [])
        self.assertTrue(self.lofi.muted)
        self.assertTrue(self.status.capture_active)

    def test_respects_user_mute_during_recording(self) -> None:
        self.write_state()
        self.backend.capture = True
        self.tick()
        self.lofi.muted = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [("lofi-1", False)])

        self.write_state(muted=True)
        self.lofi.muted = True
        self.tick()
        self.assertEqual(len(self.backend.mute_calls), 1)
        self.assertTrue(self.lofi.muted)

        self.write_state(muted=False)
        self.lofi.muted = False
        self.tick()
        self.lofi.muted = True
        self.tick()
        self.assertEqual(len(self.backend.mute_calls), 2)

    def test_does_not_unmute_paused_player(self) -> None:
        self.write_state(state="paused")
        self.lofi.muted = True
        self.backend.capture = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [])
        self.assertTrue(self.lofi.muted)

    def test_reverses_repeated_mute_by_wetype(self) -> None:
        self.write_state()
        self.backend.capture = True
        self.tick()
        self.lofi.muted = True
        self.tick()
        self.lofi.muted = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [("lofi-1", False), ("lofi-1", False)])
        self.assertEqual(self.status.total_interventions, 2)

    def test_new_playback_session_during_capture_is_protected(self) -> None:
        self.write_state()
        self.backend.capture = True
        self.tick()
        late = self.make_session("lofi-late", 303, "LofiPlayer.exe", state=1, muted=True)
        self.tick()
        self.assertFalse(late.muted)
        self.assertIn(("lofi-late", False), self.backend.mute_calls)

    def test_unmutes_protected_sessions_on_multiple_devices(self) -> None:
        """耳机与扬声器上同时存在 LofiPlayer 会话时，录音期间都应被保护。"""
        self.write_state()
        self.backend.sessions.remove(self.lofi)
        speaker = self.make_session("speaker-1", 101, "LofiPlayer.exe", device_name="扬声器")
        headphones = self.make_session("headphone-1", 101, "LofiPlayer.exe", device_name="耳机")
        self.backend.capture = True
        self.tick()
        speaker.muted = True
        headphones.muted = True
        self.tick()
        self.assertFalse(speaker.muted)
        self.assertFalse(headphones.muted)
        self.assertEqual(self.backend.mute_calls, [("speaker-1", False), ("headphone-1", False)])
        self.assertEqual(self.status.total_interventions, 2)

    def test_without_state_file_requires_prior_unmuted_observation(self) -> None:
        self.lofi.muted = True
        self.backend.capture = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [], "没有状态文件且一开始就被静音时不应擅自恢复")

        self.lofi.muted = False
        self.tick()
        self.lofi.muted = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [("lofi-1", False)])

    def test_disabled_engine_does_nothing_until_enabled(self) -> None:
        self.write_state()
        self.lofi.muted = True
        self.backend.capture = True
        self.engine.set_enabled(False)
        self.tick()
        self.assertEqual(self.backend.mute_calls, [])
        self.assertEqual(self.status.last_event, "保护已暂停")

        self.engine.set_enabled(True)
        self.tick()
        self.assertEqual(self.backend.mute_calls, [("lofi-1", False)])

    def test_inactive_protected_session_is_ignored(self) -> None:
        self.write_state()
        self.make_session("lofi-inactive", 404, "LofiPlayer.exe", state=0, muted=True)
        self.backend.capture = True
        self.tick()
        self.assertEqual(self.backend.mute_calls, [])

    def test_tick_when_backend_raises_is_safe(self) -> None:
        class BrokenBackend(FakeBackend):
            def capture_active(self) -> bool:
                raise RuntimeError("audio endpoint unavailable")

        engine = GuardEngine(BrokenBackend(), GuardConfig(), clock=self.clock)
        engine.tick(self.clock.advance())
        self.assertFalse(engine.status.capture_active)


class ConfigAndStateTests(unittest.TestCase):
    def test_defaults(self) -> None:
        config = GuardConfig.from_mapping({})
        self.assertEqual(config.protected_processes, ("LofiPlayer.exe",))
        self.assertEqual(config.voice_process, "wetype_update.exe")
        self.assertEqual(config.poll_interval_ms, 20)

    def test_accepts_custom_protected_process(self) -> None:
        config = GuardConfig.from_mapping(
            {
                "protected_processes": ["LofiPlayer.exe", "LocalMusic.exe"],
                "poll_interval_ms": 50,
            }
        )
        self.assertEqual(config.protected_processes, ("LofiPlayer.exe", "LocalMusic.exe"))
        self.assertEqual(config.poll_interval_ms, 50)

    def test_rejects_invalid_values(self) -> None:
        for raw in (
            {"protected_processes": []},
            {"protected_processes": ["not-an-exe"]},
            {"poll_interval_ms": 1},
            {"poll_interval_ms": 5000},
            {"voice_process": ""},
            {"state_file": ""},
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                GuardConfig.from_mapping(raw)

    def test_player_state_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            exe = base / "LofiPlayer.exe"
            (base / "player.state").write_text(player_line("playing", False), encoding="utf-8")
            self.assertEqual(read_player_state(str(exe), "player.state").state, "playing")
            self.assertFalse(read_player_state(str(exe), "player.state").muted)

            (base / "player.state").write_text(player_line("paused", True), encoding="utf-8")
            parsed = read_player_state(str(exe), "player.state")
            self.assertEqual(parsed.state, "paused")
            self.assertTrue(parsed.muted)

            (base / "player.state").write_text("garbage", encoding="utf-8")
            self.assertIsNone(read_player_state(str(exe), "player.state"))
            self.assertIsNone(read_player_state("", "player.state"))


if __name__ == "__main__":
    unittest.main()
