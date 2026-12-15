"""Zero-dependency Model Context Protocol (MCP) JSON-RPC 2.0 stdio server.

Exposes OpenSkydive's screen observation, streaming DSL executor, visual overlay
canvas, headless `agent-desktop` AX tree, and emergency stop to MCP clients
(Claude Code, Cursor, Codex, Antigravity) behind the same host `SafetyGate`.
"""

from __future__ import annotations

import base64
import json
import sys
from typing import Any, TextIO

from openskydive import __version__
from openskydive.dsl import DSLParseError, parse_dsl_program
from openskydive.runtime import SkydiveSessionRuntime
from openskydive.types import InterruptionScope

MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "skydive_observe",
        "description": "Capture the active display (with multi-display PiP thumbnails and cursor marker) and update the DisplayFrameFence.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "max_width": {
                    "type": "integer",
                    "minimum": 160,
                    "maximum": 3840,
                    "default": 1280,
                }
            },
        },
    },
    {
        "name": "skydive_execute_dsl",
        "description": "Validate and execute a multi-line OpenSkydive DSL program (move, click, scroll, text, hotkey, release, wait, ax_*, or overlay shapes) through the host SafetyGate.",
        "inputSchema": {
            "type": "object",
            "required": ["dsl"],
            "additionalProperties": False,
            "properties": {
                "dsl": {
                    "type": "string",
                    "description": "Newline-delimited OpenSkydive DSL commands.",
                }
            },
        },
    },
    {
        "name": "skydive_prompt",
        "description": "Execute a natural-language desktop request via OpenSkydive's Tier-0 instant compiler or Tier-2 streaming VLM planner.",
        "inputSchema": {
            "type": "object",
            "required": ["prompt"],
            "additionalProperties": False,
            "properties": {
                "prompt": {"type": "string", "minLength": 1, "maxLength": 8192}
            },
        },
    },
    {
        "name": "skydive_annotate",
        "description": "Draw click-through visual annotations on the user's screen (circle, arc, arrow, line, polyline, platter, label, clear). Safe in all modes.",
        "inputSchema": {
            "type": "object",
            "required": ["dsl"],
            "additionalProperties": False,
            "properties": {
                "dsl": {
                    "type": "string",
                    "description": "Overlay-only OpenSkydive DSL lines (circle, arrow, line, platter, label, clear).",
                }
            },
        },
    },
    {
        "name": "skydive_ax_snapshot",
        "description": "Read the OS accessibility tree via vercel-labs/agent-desktop without moving the pointer.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "app_name": {"type": "string"}
            },
        },
    },
    {
        "name": "skydive_stop",
        "description": "Emergency stop: immediately release all held keys and mouse buttons and clear overlays if requested.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "clear_overlays": {"type": "boolean", "default": False}
            },
        },
    },
]


class OpenSkydiveMCPServer:
    """Stateless JSON-RPC 2.0 dispatcher bound to a `SkydiveSessionRuntime`."""

    def __init__(self, runtime: SkydiveSessionRuntime) -> None:
        self.runtime = runtime

    def handle_rpc(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 message. Returns None for notifications."""
        method = request.get("method")
        req_id = request.get("id")
        params = request.get("params") or {}

        # Notifications carry no `id`
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return self._ok(
                    req_id,
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {
                            "name": "openskydive",
                            "version": __version__,
                        },
                    },
                )
            if method == "ping":
                return self._ok(req_id, {})
            if method == "tools/list":
                return self._ok(req_id, {"tools": MCP_TOOLS})
            if method == "tools/call":
                tool_name = str(params.get("name", ""))
                tool_args = params.get("arguments") or {}
                result = self._call_tool(tool_name, tool_args)
                return self._ok(req_id, result)

            return self._err(req_id, -32601, f"Method not found: {method!r}")
        except Exception as exc:  # noqa: BLE001
            return self._err(req_id, -32603, str(exc))

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "skydive_observe":
            max_w = int(args.get("max_width", 1280))
            obs = self.runtime.observe(max_width=max_w)
            meta = {
                "frame_seq": obs.frame_seq,
                "display_generation": self.runtime.fence.display_generation,
                "picture_size": [obs.picture_width, obs.picture_height],
                "active_display": obs.active_display.to_dict(),
                "cursor": [obs.cursor_x, obs.cursor_y],
                "foreground_window": (
                    {
                        "process": obs.foreground_window.process_name,
                        "title": obs.foreground_window.title,
                    }
                    if obs.foreground_window
                    else None
                ),
            }
            b64_img = base64.b64encode(obs.image_bytes).decode("ascii")
            return {
                "content": [
                    {"type": "text", "text": json.dumps(meta, indent=2)},
                    {"type": "image", "data": b64_img, "mimeType": obs.media_type},
                ],
                "isError": False,
            }

        if name == "skydive_execute_dsl":
            raw_dsl = str(args.get("dsl", ""))
            try:
                cmds = parse_dsl_program(raw_dsl)
            except DSLParseError as exc:
                return self._tool_text({"ok": False, "parse_error": str(exc)}, is_error=True)
            turn = self.runtime.execute_dsl_lines(cmds)
            return self._tool_text(
                {
                    "ok": turn.interrupted_scope is None
                    and all(r.ok for r in turn.receipts),
                    "mode": self.runtime.safety.mode.value,
                    "receipts": [r.to_dict() for r in turn.receipts],
                    "clocks": [c.to_dict() for c in turn.clocks],
                    "interrupted_scope": (
                        turn.interrupted_scope.value if turn.interrupted_scope else None
                    ),
                },
                is_error=turn.interrupted_scope is not None,
            )

        if name == "skydive_annotate":
            raw_dsl = str(args.get("dsl", ""))
            try:
                cmds = parse_dsl_program(raw_dsl)
            except DSLParseError as exc:
                return self._tool_text({"ok": False, "parse_error": str(exc)}, is_error=True)
            non_overlay = [c.to_dsl() for c in cmds if not c.is_overlay_only]
            if non_overlay:
                return self._tool_text(
                    {
                        "ok": False,
                        "error": f"skydive_annotate accepts overlay commands only; rejected: {non_overlay}",
                    },
                    is_error=True,
                )
            turn = self.runtime.execute_dsl_lines(cmds)
            return self._tool_text(
                {
                    "ok": all(r.ok for r in turn.receipts),
                    "receipts": [r.to_dict() for r in turn.receipts],
                }
            )

        if name == "skydive_prompt":
            prompt = str(args.get("prompt", ""))
            turn = self.runtime.execute_prompt(prompt)
            return self._tool_text(
                {
                    "ok": turn.interrupted_scope is None
                    and all(r.ok for r in turn.receipts),
                    "tier": turn.tier,
                    "mode": self.runtime.safety.mode.value,
                    "commands": [c.to_dsl() for c in turn.commands],
                    "receipts": [r.to_dict() for r in turn.receipts],
                    "clocks": [c.to_dict() for c in turn.clocks],
                },
                is_error=turn.interrupted_scope is not None,
            )

        if name == "skydive_ax_snapshot":
            app_name = args.get("app_name")
            try:
                snap = self.runtime.platform.ax_snapshot(
                    app_name=str(app_name) if app_name else None
                )
                return self._tool_text(snap)
            except Exception as exc:  # noqa: BLE001
                return self._tool_text({"ok": False, "error": str(exc)}, is_error=True)

        if name == "skydive_stop":
            released = self.runtime.emergency_stop(InterruptionScope.ESCAPE_DOUBLE_TAP)
            if args.get("clear_overlays"):
                self.runtime.platform.clear_overlays()
            return self._tool_text({"ok": True, "released": released})

        raise ValueError(f"Unknown MCP tool: {name!r}")

    @staticmethod
    def _tool_text(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
            "isError": is_error,
        }

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    def serve_stdio(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        """Run blocking line-delimited JSON-RPC 2.0 MCP loop over stdio."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError as exc:
                err_resp = self._err(None, -32700, f"Parse error: {exc}")
                out_stream.write(json.dumps(err_resp) + "\n")
                out_stream.flush()
                continue
            resp = self.handle_rpc(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp, separators=(",", ":")) + "\n")
                out_stream.flush()
