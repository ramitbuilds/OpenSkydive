"""Transport-agnostic `openskydive.v1` session protocol handler & WebSocket server."""

from __future__ import annotations

import asyncio
from typing import Any

from openskydive.dsl import DSLParseError, parse_dsl_program
from openskydive.protocol import BinaryMediaFrame, ProtocolError, WireEnvelope
from openskydive.runtime import SkydiveSessionRuntime
from openskydive.types import ExecutionMode, InterruptionScope


class OpenSkydiveProtocolSession:
    """Handles bidirectional `openskydive.v1` text envelopes and binary media frames."""

    def __init__(self, runtime: SkydiveSessionRuntime) -> None:
        self.runtime = runtime
        self.received_media_frames: int = 0
        self.last_media_frame: BinaryMediaFrame | None = None

    def handle_text_frame(self, raw_text: str | bytes) -> list[WireEnvelope]:
        """Process one incoming JSON envelope and return outgoing reply envelopes."""
        outbox: list[WireEnvelope] = []
        prev_sink = self.runtime._event_sink
        self.runtime._event_sink = outbox.append
        try:
            try:
                env = WireEnvelope.from_json(raw_text)
            except ProtocolError as exc:
                return [
                    WireEnvelope.create(
                        "error",
                        {"code": "protocol_error", "message": str(exc)},
                        session_id=self.runtime.run_id,
                    )
                ]

            if env.type == "session.create":
                req_mode = env.data.get("mode")
                if isinstance(req_mode, str):
                    try:
                        self.runtime.safety.set_mode(ExecutionMode(req_mode))
                    except ValueError as exc:
                        return [
                            WireEnvelope.create(
                                "error",
                                {"code": "invalid_mode", "message": str(exc)},
                                session_id=self.runtime.run_id,
                            )
                        ]
                custom_ctx = env.data.get("custom_instructions")
                if isinstance(custom_ctx, str):
                    self.runtime.custom_instructions = custom_ctx
                outbox.append(
                    WireEnvelope.create(
                        "session.created",
                        {
                            "session": self.runtime.run_id,
                            "mode": self.runtime.safety.mode.value,
                            "provider": self.runtime.provider.spec,
                            "displays": [
                                d.to_dict() for d in self.runtime.platform.list_displays()
                            ],
                        },
                        session_id=self.runtime.run_id,
                    )
                )
                return outbox

            if env.type == "input.text.append":
                text = str(env.data["text"])
                self.runtime.execute_prompt(text)
                return outbox

            if env.type == "computer.commands":
                lines = [str(c.get("line", "")) for c in (env.data.get("cmds") or [])]
                try:
                    cmds = parse_dsl_program("\n".join(lines))
                except DSLParseError as exc:
                    return [
                        WireEnvelope.create(
                            "error",
                            {"code": "dsl_parse_error", "message": str(exc)},
                            session_id=self.runtime.run_id,
                        )
                    ]
                self.runtime.execute_dsl_lines(cmds)
                return outbox

            if env.type == "annotations.clear":
                self.runtime.platform.clear_overlays()
                outbox.append(
                    WireEnvelope.create(
                        "annotations.clear", {}, session_id=self.runtime.run_id
                    )
                )
                return outbox

            if env.type == "canvas.list":
                shapes = [s.to_dsl() for s in self.runtime.platform.list_overlays()]
                outbox.append(
                    WireEnvelope.create(
                        "canvas.list", {"shapes": shapes}, session_id=self.runtime.run_id
                    )
                )
                return outbox

            if env.type == "ax.snapshot.request":
                app = env.data.get("app_name")
                snap = self.runtime.platform.ax_snapshot(
                    app_name=str(app) if app else None
                )
                outbox.append(
                    WireEnvelope.create(
                        "ax.snapshot.result", snap, session_id=self.runtime.run_id
                    )
                )
                return outbox

            if env.type in ("confirm.cancel", "task.dismiss"):
                self.runtime.emergency_stop(InterruptionScope.LAUNCHER_STEERING)
                return outbox

            if env.type == "audio.clear":
                outbox.append(
                    WireEnvelope.create(
                        "audio.clear", {"cleared": True}, session_id=self.runtime.run_id
                    )
                )
                return outbox

            return outbox
        finally:
            self.runtime._event_sink = prev_sink

    def handle_binary_frame(self, raw_bytes: bytes) -> WireEnvelope | None:
        """Unpack and validate a 17-byte header binary media frame."""
        try:
            frame = BinaryMediaFrame.unpack(raw_bytes)
        except ProtocolError as exc:
            return WireEnvelope.create(
                "error",
                {"code": "media_frame_error", "message": str(exc)},
                session_id=self.runtime.run_id,
            )
        self.received_media_frames += 1
        self.last_media_frame = frame
        return None


async def serve_websocket(
    runtime_factory: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> None:
    """Run an `openskydive.v1` WebSocket session server (requires optional `websockets` extra)."""
    try:
        import websockets  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "WebSocket server requires the `ws` extra: `pip install openskydive[ws]`"
        ) from exc

    async def _handler(ws: Any) -> None:
        runtime: SkydiveSessionRuntime = runtime_factory()
        session = OpenSkydiveProtocolSession(runtime)
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    err_env = session.handle_binary_frame(message)
                    if err_env is not None:
                        await ws.send(err_env.to_json())
                else:
                    replies = session.handle_text_frame(message)
                    for rep in replies:
                        await ws.send(rep.to_json())
        finally:
            runtime.platform.close()

    async with websockets.serve(_handler, host, port, max_size=8 * 1024 * 1024):
        await asyncio.Future()
