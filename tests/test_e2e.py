"""End-to-end (E2E) integration tests for OpenSkydive.

Exercises real subprocess boundaries and network transports:
  1. CLI subprocess E2E (`doctor`, `run`, `overlay-demo`) + SQLite WAL disk persistence.
  2. MCP JSON-RPC 2.0 stdio subprocess E2E (`initialize`, `tools/list`, `tools/call`).
  3. Live HTTP SSE streaming VLM -> `OpenAICompatibleProvider` -> `StreamingCommandFeed` E2E.
  4. Live `openskydive.v1` WebSocket server E2E (text JSON envelopes + 17-byte binary frames).
"""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from openskydive.platform.mock import MockDesktopPlatform
from openskydive.protocol import BinaryMediaFrame, MediaKind, WireEnvelope
from openskydive.providers import DemoScriptedProvider, OpenAICompatibleProvider
from openskydive.runtime import SkydiveSessionRuntime
from openskydive.safety import SafetyPolicy
from openskydive.server import OpenSkydiveProtocolSession
from openskydive.types import ExecutionMode

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")


def _subproc_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = SRC_DIR if not existing else f"{SRC_DIR}{os.pathsep}{existing}"
    return env


class _MockSSEServerHandler(http.server.BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible `/v1/chat/completions` SSE streaming test server."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        chunks = [
            "circle 320,240,24 stroke #22c55e width 3 id sse_ring\n",
            "move 320,240 1600\n",
            "click left 1\n",
        ]
        for text_chunk in chunks:
            # Split each line into two SSE token deltas to exercise incremental buffering
            mid = len(text_chunk) // 2
            for part in (text_chunk[:mid], text_chunk[mid:]):
                frame = json.dumps({"choices": [{"delta": {"content": part}}]})
                self.wfile.write(f"data: {frame}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(0.005)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class TestOpenSkydiveE2E(unittest.TestCase):
    def test_cli_subprocess_e2e_and_sqlite_wal_persistence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="openskydive_e2e_") as tmpdir:
            db_path = Path(tmpdir) / "e2e.sqlite3"

            # 1. --version
            ver = subprocess.run(
                [sys.executable, "-m", "openskydive", "--version"],
                env=_subproc_env(),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("openskydive 0.1.0", ver.stdout)

            # 2. doctor --mock --json
            doc = subprocess.run(
                [sys.executable, "-m", "openskydive", "doctor", "--mock", "--json"],
                env=_subproc_env(),
                capture_output=True,
                text=True,
                check=True,
            )
            doc_json = json.loads(doc.stdout)
            self.assertTrue(doc_json["screen_capture"])
            self.assertEqual(len(doc_json["displays"]), 2)

            # 3. run --mock --mode drive --dsl ... --db <file> --json
            dsl = "\n".join(
                [
                    "circle 400,300,30 stroke #3b82f6 width 3 id e2e_ring",
                    "move 400,300 2000",
                    "click left 1",
                    "text hello E2E",
                    "release",
                ]
            )
            run_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "openskydive",
                    "run",
                    "--mock",
                    "--mode",
                    "drive",
                    "--dsl",
                    dsl,
                    "--db",
                    str(db_path),
                    "--json",
                ],
                env=_subproc_env(),
                capture_output=True,
                text=True,
                check=True,
            )
            run_json = json.loads(run_proc.stdout)
            self.assertTrue(run_json["ok"])
            self.assertEqual(len(run_json["receipts"]), 5)
            self.assertTrue(all(r["ok"] for r in run_json["receipts"]))

            # 4. Verify SQLite WAL persisted sessions, tasks, history, and 6-clock rows
            self.assertTrue(db_path.exists())
            conn = sqlite3.connect(str(db_path))
            try:
                sess_cnt = conn.execute("SELECT COUNT(*) FROM history_sessions").fetchone()[0]
                task_state = conn.execute("SELECT state FROM tasks").fetchone()[0]
                clk_cnt = conn.execute("SELECT COUNT(*) FROM action_clocks").fetchone()[0]
                self.assertEqual(sess_cnt, 1)
                self.assertEqual(task_state, "done")
                self.assertEqual(clk_cnt, 5)
            finally:
                conn.close()

            # 5. overlay-demo --mock
            ov = subprocess.run(
                [sys.executable, "-m", "openskydive", "overlay-demo", "--mock", "--duration", "0.05"],
                env=_subproc_env(),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(ov.returncode, 0)

    def test_mcp_stdio_subprocess_e2e(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-m", "openskydive", "mcp", "--mock", "--mode", "dry-run"],
            env=_subproc_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        assert proc.stdin is not None and proc.stdout is not None

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "skydive_observe", "arguments": {"max_width": 320}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "skydive_annotate", "arguments": {"dsl": "circle 100,100,20 #22c55e"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "skydive_execute_dsl", "arguments": {"dsl": "move 100,100\nclick left 1"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "skydive_ax_snapshot", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "skydive_stop", "arguments": {"clear_overlays": True}}},
        ]
        stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
        stdout_data, stderr_data = proc.communicate(input=stdin_payload, timeout=10)
        self.assertEqual(proc.returncode, 0, msg=stderr_data)

        responses = [json.loads(line) for line in stdout_data.splitlines() if line.strip()]
        # 7 requests with ids (notification produces no response)
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4, 5, 6, 7])

        # Verify skydive_observe returned valid PNG bytes
        obs_img_b64 = responses[2]["result"]["content"][1]["data"]
        obs_png = base64.b64decode(obs_img_b64)
        self.assertTrue(obs_png.startswith(b"\x89PNG\r\n\x1a\n"))

        # Verify skydive_execute_dsl succeeded in dry-run
        exec_payload = json.loads(responses[4]["result"]["content"][0]["text"])
        self.assertTrue(exec_payload["ok"])
        self.assertEqual(len(exec_payload["receipts"]), 2)

    def test_streaming_http_sse_vlm_e2e(self) -> None:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockSSEServerHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider = OpenAICompatibleProvider(
                vendor="ollama",
                model="qwen3-vl:4b",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="ollama",
            )
            plat = MockDesktopPlatform()
            rt = SkydiveSessionRuntime(
                platform=plat,
                provider=provider,
                policy=SafetyPolicy(mode=ExecutionMode.DRIVE),
            )
            self.addCleanup(rt.store.close)
            turn = rt.execute_prompt("Click the center of the screen")
            self.assertEqual(turn.tier, "tier2-streaming-vlm")
            self.assertEqual(len(turn.commands), 3)
            self.assertTrue(all(r.ok for r in turn.receipts))
            self.assertEqual(len(plat.list_overlays()), 1)
            self.assertGreater(turn.clocks[0].first_token_ms or 0.0, 0.0)
        finally:
            server.shutdown()
            server.server_close()

    def test_live_websocket_protocol_e2e(self) -> None:
        import websockets  # type: ignore[import-not-found]

        async def _run_ws_e2e() -> None:
            plat = MockDesktopPlatform()
            rt = SkydiveSessionRuntime(
                platform=plat,
                provider=DemoScriptedProvider(),
                policy=SafetyPolicy(mode=ExecutionMode.DRY_RUN),
            )
            session = OpenSkydiveProtocolSession(rt)

            async def _handler(ws: object) -> None:
                async for msg in ws:  # type: ignore[attr-defined]
                    if isinstance(msg, bytes):
                        err = session.handle_binary_frame(msg)
                        if err is not None:
                            await ws.send(err.to_json())  # type: ignore[attr-defined]
                    else:
                        for rep in session.handle_text_frame(msg):
                            await ws.send(rep.to_json())  # type: ignore[attr-defined]

            try:
                async with websockets.serve(_handler, "127.0.0.1", 0) as ws_srv:
                    sock = next(iter(ws_srv.sockets))
                    port = sock.getsockname()[1]
                    async with websockets.connect(f"ws://127.0.0.1:{port}") as client:
                        # 1. Switch mode via session.create
                        await client.send(
                            WireEnvelope.create("session.create", {"mode": "guide"}).to_json()
                        )
                        created = WireEnvelope.from_json(await client.recv())
                        self.assertEqual(created.type, "session.created")
                        self.assertEqual(created.data["mode"], "guide")

                        # 2. Send natural language prompt
                        await client.send(
                            WireEnvelope.create(
                                "input.text.append", {"text": "Point to export"}
                            ).to_json()
                        )
                        # Expect inspect.started, media.frame.meta, then commands/safety/results/telemetry
                        received_types: list[str] = []
                        while True:
                            raw = await asyncio.wait_for(client.recv(), timeout=2.0)
                            env = WireEnvelope.from_json(raw)
                            received_types.append(env.type)
                            if len(received_types) >= 8 and env.type == "telemetry.report":
                                # Drain any remaining queued messages briefly
                                try:
                                    while True:
                                        extra = await asyncio.wait_for(client.recv(), timeout=0.05)
                                        received_types.append(WireEnvelope.from_json(extra).type)
                                except asyncio.TimeoutError:
                                    break
                                break
                        self.assertIn("computer.commands", received_types)
                        self.assertIn("computer.command.results", received_types)

                        # 3. Verify overlays exist via canvas.list
                        await client.send(WireEnvelope.create("canvas.list", {}).to_json())
                        canvas = WireEnvelope.from_json(await client.recv())
                        self.assertEqual(canvas.type, "canvas.list")
                        self.assertGreaterEqual(len(canvas.data["shapes"]), 1)

                        # 4. Send 17-byte binary media frame
                        bframe = BinaryMediaFrame(
                            MediaKind.VIDEO_H264_ANNEXB, 1797340000.5, 9, 1, b"\x00\x00\x00\x01\x65"
                        ).pack()
                        await client.send(bframe)
                        # Confirm server processed binary frame without error by pinging annotations.clear
                        await client.send(WireEnvelope.create("annotations.clear", {}).to_json())
                        cleared = WireEnvelope.from_json(await client.recv())
                        self.assertEqual(cleared.type, "annotations.clear")
                        self.assertEqual(session.received_media_frames, 1)
            finally:
                rt.store.close()

        asyncio.run(_run_ws_e2e())

    def test_multi_turn_execute_goal_and_anti_stall_guard(self) -> None:
        from collections.abc import Iterator
        from openskydive.providers import ModelProvider
        from openskydive.types import FrameObservation

        class _TwoStepProvider(ModelProvider):
            @property
            def spec(self) -> str:
                return "test:two-step"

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
                if not recent_steps:
                    yield "move 300,300 2000\nclick left 1\n"
                else:
                    yield "done Clicked target and verified\n"

        class _LoopingProvider(ModelProvider):
            @property
            def spec(self) -> str:
                return "test:loop"

            def stream_plan(self, **kwargs: object) -> Iterator[str]:
                yield "move 100,100\n"

        plat = MockDesktopPlatform()
        rt = SkydiveSessionRuntime(
            platform=plat,
            provider=_TwoStepProvider(),
            policy=SafetyPolicy(mode=ExecutionMode.DRIVE),
        )
        self.addCleanup(rt.store.close)
        goal_res = rt.execute_goal("Click target", max_steps=5, step_delay_sec=0.0)
        self.assertTrue(goal_res.completed)
        self.assertEqual(len(goal_res.turns), 2)
        self.assertIn("Clicked target", goal_res.summary)

        # Anti-stall guard stops after 3 identical repeats
        rt_loop = SkydiveSessionRuntime(
            platform=MockDesktopPlatform(),
            provider=_LoopingProvider(),
            policy=SafetyPolicy(mode=ExecutionMode.DRIVE),
        )
        self.addCleanup(rt_loop.store.close)
        stall_res = rt_loop.execute_goal("Loop forever", max_steps=10, step_delay_sec=0.0)
        self.assertFalse(stall_res.completed)
        self.assertEqual(len(stall_res.turns), 3)
        self.assertIn("Anti-stall", stall_res.summary)

    def test_cli_loop_and_live_repl_e2e(self) -> None:
        # 1. --loop --json
        loop_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "openskydive",
                "run",
                "--mock",
                "--provider",
                "demo:scripted",
                "--mode",
                "guide",
                "--loop",
                "--max-steps",
                "4",
                "--text",
                "Point to export",
                "--json",
            ],
            env=_subproc_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        loop_json = json.loads(loop_proc.stdout)
        self.assertTrue(loop_json["ok"])
        self.assertEqual(loop_json["steps"], 2)

        # 2. live REPL subprocess
        live_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "openskydive",
                "live",
                "--mock",
                "--provider",
                "demo:scripted",
                "--mode",
                "dry-run",
                "--db",
                ":memory:",
            ],
            env=_subproc_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        out, err = live_proc.communicate(
            input="/mode guide\nWhere is export?\n/clear\n/quit\n",
            timeout=10,
        )
        self.assertEqual(live_proc.returncode, 0, msg=err)
        self.assertIn("Mode switched to: guide", out)
        self.assertIn("DONE", out)
        self.assertIn("Overlays cleared.", out)


if __name__ == "__main__":
    unittest.main()
