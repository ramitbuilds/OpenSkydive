"""Integration tests for SkydiveSessionRuntime, MCP JSON-RPC 2.0 server, ProtocolSession, and Win32 host."""

from __future__ import annotations

import ctypes
import json
import sys
import unittest
from collections.abc import Iterator

from openskydive.cli import main as cli_main
from openskydive.mcp_server import OpenSkydiveMCPServer
from openskydive.platform.mock import MockDesktopPlatform
from openskydive.protocol import BinaryMediaFrame, MediaKind, WireEnvelope
from openskydive.providers import DemoScriptedProvider, ModelProvider
from openskydive.runtime import SkydiveSessionRuntime
from openskydive.safety import SafetyPolicy
from openskydive.server import OpenSkydiveProtocolSession
from openskydive.store import SkydiveStore
from openskydive.types import ExecutionMode, FrameObservation, InterruptionScope, MouseButton


class _InterruptMidStreamProvider(ModelProvider):
    """Simulates a VLM streaming 3 lines while user double-taps Escape after line 1."""

    def __init__(self, runtime_getter) -> None:
        self._get_rt = runtime_getter

    @property
    def spec(self) -> str:
        return "test:interrupt"

    def stream_plan(
        self,
        *,
        user_prompt: str,
        observation: FrameObservation,
        mode: ExecutionMode,
        custom_instructions: str = "",
        ax_summary: str = "",
        recent_steps: tuple[str, ...] = (),
    ) -> Iterator[str]:
        yield "mouse_button_hold left\n"
        # User hits Esc twice right after line 1 executes!
        rt: SkydiveSessionRuntime = self._get_rt()
        rt.human_monitor.record_physical_key("escape", 100.0)
        rt.human_monitor.record_physical_key("escape", 100.2)
        yield "move 200,200\n"
        yield "click left 1\n"


class TestRuntimeMCPAndWin32(unittest.TestCase):
    def test_tier0_instant_scroll_and_repeat_with_sqlite_telemetry(self) -> None:
        plat = MockDesktopPlatform()
        store = SkydiveStore(":memory:")
        self.addCleanup(store.close)
        rt = SkydiveSessionRuntime(
            platform=plat,
            provider=DemoScriptedProvider(),
            policy=SafetyPolicy(mode=ExecutionMode.DRIVE),
            store=store,
        )
        t1 = rt.execute_prompt("scroll down")
        self.assertEqual(t1.tier, "tier0-instant")
        self.assertTrue(all(r.ok for r in t1.receipts))

        t2 = rt.execute_prompt("a little more")
        self.assertEqual(t2.tier, "tier0-instant")
        self.assertEqual(t2.commands[0].to_dsl(), "scroll -240")

        clocks = store.list_action_clocks(rt.run_id)
        self.assertEqual(len(clocks), 2)
        self.assertEqual(clocks[0]["ok"], 1)

    def test_mid_stream_double_escape_releases_held_buttons_and_emits_nack(self) -> None:
        plat = MockDesktopPlatform()
        emitted: list[WireEnvelope] = []
        rt_holder: list[SkydiveSessionRuntime] = []
        provider = _InterruptMidStreamProvider(lambda: rt_holder[0])
        rt = SkydiveSessionRuntime(
            platform=plat,
            provider=provider,
            policy=SafetyPolicy(mode=ExecutionMode.DRIVE),
            event_sink=emitted.append,
        )
        self.addCleanup(rt.store.close)
        rt_holder.append(rt)

        turn = rt.execute_prompt("drag something across screen")
        self.assertEqual(turn.interrupted_scope, InterruptionScope.ESCAPE_DOUBLE_TAP)
        self.assertIn("mouse:left", turn.released_on_interrupt)
        # Third line ('click left 1') was never even parsed/executed because stream aborted!
        self.assertEqual(len(turn.commands), 2)
        self.assertEqual(plat._held_buttons, set())
        nacks = [e for e in emitted if e.type == "computer.input.nack"]
        self.assertEqual(len(nacks), 1)
        self.assertEqual(nacks[0].data["scope"], "escape")

    def test_background_mode_executes_headless_ax_commands(self) -> None:
        plat = MockDesktopPlatform()
        rt = SkydiveSessionRuntime(
            platform=plat,
            provider=DemoScriptedProvider(),
            policy=SafetyPolicy(mode=ExecutionMode.BACKGROUND),
        )
        self.addCleanup(rt.store.close)
        orig_cursor = plat.get_cursor_position()
        turn = rt.execute_prompt("find Jev in directory")
        self.assertTrue(all(r.ok for r in turn.receipts))
        # Pointer never moved!
        self.assertEqual(plat.get_cursor_position(), orig_cursor)
        self.assertEqual(plat._ax_elements["@s1:e2"]["value"], "find Jev in directory")

    def test_mcp_stdio_jsonrpc_lifecycle(self) -> None:
        plat = MockDesktopPlatform()
        rt = SkydiveSessionRuntime(
            platform=plat,
            provider=DemoScriptedProvider(),
            policy=SafetyPolicy(mode=ExecutionMode.DRY_RUN),
        )
        self.addCleanup(rt.store.close)
        mcp = OpenSkydiveMCPServer(rt)

        init_resp = mcp.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "openskydive")

        tools_resp = mcp.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tools_resp is not None
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("skydive_observe", tool_names)
        self.assertIn("skydive_execute_dsl", tool_names)

        obs_resp = mcp.handle_rpc(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "skydive_observe"}}
        )
        assert obs_resp is not None
        self.assertFalse(obs_resp["result"]["isError"])
        self.assertEqual(obs_resp["result"]["content"][1]["mimeType"], "image/png")

        # Annotate tool rejects mutating click commands
        bad_ann = mcp.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "skydive_annotate", "arguments": {"dsl": "click 10,10"}},
            }
        )
        assert bad_ann is not None
        self.assertTrue(bad_ann["result"]["isError"])

    def test_protocol_session_text_and_binary_frames(self) -> None:
        plat = MockDesktopPlatform()
        rt = SkydiveSessionRuntime(
            platform=plat,
            provider=DemoScriptedProvider(),
            policy=SafetyPolicy(mode=ExecutionMode.GUIDE),
        )
        self.addCleanup(rt.store.close)
        sess = OpenSkydiveProtocolSession(rt)

        replies = sess.handle_text_frame(
            WireEnvelope.create("input.text.append", {"text": "where is export?"}).to_json()
        )
        types = [r.type for r in replies]
        self.assertIn("computer.commands", types)
        self.assertIn("computer.command.results", types)
        self.assertGreaterEqual(len(plat.list_overlays()), 1)

        bframe = BinaryMediaFrame(MediaKind.AUDIO_OPUS, 100.5, 1, 1, b"\xf8\xff\xfe").pack()
        self.assertIsNone(sess.handle_binary_frame(bframe))
        self.assertEqual(sess.received_media_frames, 1)

    @unittest.skipUnless(sys.platform == "win32", "Live Win32 ABI and GDI verification runs on Windows")
    def test_live_win32_abi_capture_and_doctor(self) -> None:
        from openskydive.platform.win32 import INPUT, Win32DesktopPlatform

        # Critical 64-bit Windows ABI invariant: sizeof(INPUT) must be 40 bytes on x64
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(INPUT), 40)

        win_plat = Win32DesktopPlatform(enable_input_hooks=False, enable_live_overlay=False)
        try:
            displays = win_plat.list_displays()
            self.assertGreaterEqual(len(displays), 1)
            diag = win_plat.doctor_diagnostics()
            self.assertEqual(diag["platform"], "win32")
            if win_plat.is_interactive_desktop() and diag["screen_capture"]:
                obs = win_plat.capture_frame(max_width=320)
                self.assertTrue(obs.image_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(obs.picture_width, min(320, displays[0].width))
                self.assertGreater(obs.picture_height, 0)
        finally:
            win_plat.close()

        # Verify CLI doctor --mock exits cleanly (0) even inside isolated sandbox desktops
        exit_code = cli_main(["doctor", "--mock", "--json"])
        self.assertEqual(exit_code, 0)

        # Verify glass app & voice modules import cleanly
        from openskydive.app_ui import OpenSkydiveGlassApp  # noqa: F401
        from openskydive.config import load_dotenv
        from openskydive.voice import WindowsVoiceRecognizer  # noqa: F401

        import os, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            env_f = Path(td) / ".env"
            env_f.write_text('OPENSKYDIVE_TEST_VAR="hello_env"\n# comment\n', encoding="utf-8")
            os.environ.pop("OPENSKYDIVE_TEST_VAR", None)
            loaded = load_dotenv((env_f,))
            self.assertEqual(loaded, [env_f])
            self.assertEqual(os.environ.pop("OPENSKYDIVE_TEST_VAR", None), "hello_env")

    def test_cli_app_falls_back_to_tk_when_webview_fails(self) -> None:
        import io
        from unittest import mock
        from openskydive import cli

        captured: dict[str, object] = {}

        class FakeWebViewApp:
            def __init__(self, **kwargs: object) -> None:
                pass

            def run(self) -> int:
                raise RuntimeError("webview init failed")

        class FakeTkApp:
            def __init__(self, **kwargs: object) -> None:
                captured["init"] = kwargs

            def run(self) -> int:
                captured["ran"] = True
                return 0

        stderr_buf = io.StringIO()
        with mock.patch(
            "openskydive.webview_app.OpenSkydiveWebViewApp",
            FakeWebViewApp,
        ), mock.patch("openskydive.app_ui.OpenSkydiveGlassApp", FakeTkApp), mock.patch(
            "sys.stderr", stderr_buf
        ):
            rc = cli.main(["app", "--mock"])

        self.assertEqual(rc, 0)
        self.assertTrue(captured.get("ran"))
        self.assertIn("falling back to Tk glass overlay", stderr_buf.getvalue())

    def test_stdio_bridge_init_run_and_quit(self) -> None:
        import json
        import os
        import subprocess
        import sys
        import tempfile
        import time
        from pathlib import Path

        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        env = {**os.environ, "PYTHONPATH": repo_src}
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "openskydive",
                    "bridge",
                    "--mock",
                    "--provider",
                    "demo:scripted",
                    "--db",
                    ":memory:",
                ],
                cwd=td,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert proc.stdin is not None
            proc.stdin.write(json.dumps({"type": "init"}) + "\n")
            proc.stdin.write(
                json.dumps({"type": "config.save", "provider": "demo:scripted", "mode": "dry-run"}) + "\n"
            )
            proc.stdin.write(json.dumps({"type": "run", "text": "Draw a circle"}) + "\n")
            proc.stdin.flush()
            time.sleep(0.3)
            proc.stdin.write(json.dumps({"type": "quit"}) + "\n")
            proc.stdin.flush()
            out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, msg=err)
        events = [json.loads(line)["type"] for line in out.splitlines() if line.strip()]
        self.assertIn("state", events)
        self.assertIn("config.saved", events)
        self.assertIn("run.started", events)

    def test_moonshine_recognizer_routes_lines_and_errors(self) -> None:
        from types import SimpleNamespace
        from unittest import mock

        from openskydive.voice import MoonshineVoiceRecognizer

        finals: list[str] = []
        errors: list[str] = []

        class FakeMic:
            started = False
            stopped = False

            def start(self) -> None:
                self.started = True

            def stop(self) -> None:
                self.stopped = True

        fake = FakeMic()
        rec = MoonshineVoiceRecognizer(on_final=finals.append, on_error=errors.append)
        with mock.patch.object(rec, "_build", return_value=fake):
            rec.start()
            self.assertTrue(rec.is_running)
            self.assertTrue(fake.started)
            rec._handle_line(SimpleNamespace(text="  open chrome  "))
            rec._handle_line(SimpleNamespace(text="   "))
            rec._handle_error(RuntimeError("boom"))
            rec.stop()
        self.assertFalse(rec.is_running)
        self.assertTrue(fake.stopped)
        self.assertEqual(finals, ["open chrome"])
        self.assertEqual(errors, ["Microphone error: boom"])

        failing = MoonshineVoiceRecognizer(on_final=finals.append, on_error=errors.append)
        with mock.patch.object(failing, "_build", side_effect=RuntimeError("no mic")):
            failing.start()
        self.assertFalse(failing.is_running)
        self.assertIn("Could not start local voice input: no mic", errors)

    def test_stop_cancels_inflight_goal_immediately_without_late_actions(self) -> None:
        import threading
        import time
        from openskydive.platform.mock import MockDesktopPlatform
        from openskydive.providers import ModelProvider
        from openskydive.runtime import SkydiveSessionRuntime
        from openskydive.safety import SafetyPolicy
        from openskydive.types import ExecutionMode, InterruptionScope

        dispatched_after_cancel: list[str] = []

        class SlowProvider(ModelProvider):
            @property
            def spec(self) -> str:
                return "demo:slow"

            def stream_plan(self, **kwargs: object):  # type: ignore[override]
                yield "wait 5.0\n"
                yield "click 120,120\n"
                yield "done finished\n"

        plat = MockDesktopPlatform()
        rt = SkydiveSessionRuntime(
            platform=plat,
            provider=SlowProvider(),
            policy=SafetyPolicy(mode=ExecutionMode.DRIVE),
        )
        ev = rt.new_cancel_event()
        results: list[object] = []

        def worker() -> None:
            rt.bind_cancel(ev)
            res = rt.execute_goal("slow click", max_steps=3)
            results.append(res)

        t0 = time.perf_counter()
        th = threading.Thread(target=worker)
        th.start()
        time.sleep(0.15)
        rt.request_cancel()
        rt.emergency_stop(InterruptionScope.LAUNCHER_STEERING)
        th.join(timeout=1.5)
        elapsed = time.perf_counter() - t0

        self.assertFalse(th.is_alive(), "Worker should exit immediately on request_cancel()")
        self.assertLess(elapsed, 1.5, "5s wait must be interrupted immediately by cancel event")
        for turn in results[0].turns:  # type: ignore[attr-defined]
            for c, r in zip(turn.commands, turn.receipts):
                if c.to_dsl().startswith("click") and r.ok:
                    dispatched_after_cancel.append(c.to_dsl())
        self.assertEqual(dispatched_after_cancel, [])
        rt.store.close()
        plat.close()

    def test_win32_move_pointer_updates_agent_cursor_without_error(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows only")
        from unittest import mock
        from openskydive.platform.win32 import Win32DesktopPlatform

        plat = Win32DesktopPlatform(enable_live_overlay=False)
        try:
            with mock.patch.object(plat, "_emit_mouse_move_instant") as mock_move, mock.patch.object(
                plat, "get_cursor_position", return_value=(100, 100)
            ), mock.patch.object(plat, "mouse_button") as mock_btn:
                plat.move_pointer(420, 310)
                mock_move.assert_not_called()
                self.assertEqual(plat._agent_cursor, (420, 310))
                plat.click_pointer()
                self.assertEqual(mock_move.call_args_list[0].args, (420, 310))
                self.assertEqual(mock_move.call_args_list[-1].args, (100, 100))
                self.assertEqual(mock_btn.call_count, 2)
        finally:
            plat.close()

    def test_open_command_and_bare_wait_dsl(self) -> None:
        from openskydive.dsl import OpenCommand, WaitCommand, parse_dsl_line
        from openskydive.instant import InstantCommandCompiler

        self.assertEqual(parse_dsl_line("wait"), WaitCommand(seconds=0.5))
        self.assertEqual(parse_dsl_line("wait 500ms"), WaitCommand(seconds=0.5))
        self.assertEqual(parse_dsl_line("open chrome"), OpenCommand(target="chrome"))

        comp = InstantCommandCompiler(is_macos=False)
        cmds = comp.compile("open chrome")
        self.assertIsNotNone(cmds)
        assert cmds is not None
        self.assertEqual(cmds, [OpenCommand(target="chrome")])


if __name__ == "__main__":
    unittest.main()
