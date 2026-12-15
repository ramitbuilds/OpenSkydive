"""Bridge to `vercel-labs/agent-desktop` for headless semantic AX/UIA/AT-SPI operations.

Allows OpenSkydive's `background` mode to inspect the OS accessibility tree and
execute ref-qualified semantic actions (`@snapshot:ref`) in 50..200 ms without
moving the physical mouse pointer or stealing window focus.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any


class AgentDesktopError(RuntimeError):
    """Raised when `agent-desktop` is unavailable or returns a fail-closed error envelope."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "UNAVAILABLE",
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details = details or {}


@dataclass(slots=True)
class AgentDesktopBridge:
    """Thin, zero-overhead wrapper around the `agent-desktop` native binary."""

    binary_path: str | None = None
    session_id: str | None = None
    timeout_sec: float = 8.0

    def __post_init__(self) -> None:
        if self.binary_path is None:
            self.binary_path = shutil.which("agent-desktop")

    @property
    def is_available(self) -> bool:
        return self.binary_path is not None

    def _run_json(
        self, args: list[str], *, stdin_text: str | None = None
    ) -> dict[str, Any]:
        if not self.binary_path:
            raise AgentDesktopError(
                "agent-desktop binary not found on PATH. Install via `npm install -g agent-desktop`.",
                code="BINARY_MISSING",
            )
        cmd = [self.binary_path]
        if self.session_id:
            cmd.extend(["--session", self.session_id])
        cmd.extend(args)

        try:
            proc = subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self.timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AgentDesktopError(
                f"agent-desktop timed out after {self.timeout_sec}s",
                code="TIMEOUT",
                retryable=True,
            ) from exc
        except OSError as exc:
            raise AgentDesktopError(f"Failed to invoke agent-desktop: {exc}") from exc

        stdout = (proc.stdout or "").strip()
        if not stdout:
            stderr = (proc.stderr or "").strip()
            raise AgentDesktopError(
                f"agent-desktop produced empty output (exit {proc.returncode}): {stderr}",
                code="EMPTY_OUTPUT",
            )
        try:
            envelope = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise AgentDesktopError(f"Invalid JSON from agent-desktop: {exc}") from exc

        if not isinstance(envelope, dict):
            raise AgentDesktopError("Unexpected non-object envelope from agent-desktop")

        if not envelope.get("ok", False):
            err = envelope.get("error") or {}
            code = str(err.get("code", "COMMAND_FAILED"))
            msg = str(err.get("message", f"agent-desktop {args[0]} failed"))
            disp = err.get("disposition") or {}
            retryable = disp.get("retry") == "safe"
            raise AgentDesktopError(
                msg,
                code=code,
                retryable=retryable,
                details=err.get("details") if isinstance(err.get("details"), dict) else {},
            )
        return envelope

    def status(self) -> dict[str, Any]:
        return self._run_json(["status"])

    def snapshot(
        self,
        *,
        app_name: str | None = None,
        interactive_only: bool = True,
        skeleton: bool = False,
        compact: bool = True,
    ) -> dict[str, Any]:
        args = ["snapshot"]
        if app_name:
            args.extend(["--app", app_name])
        if interactive_only:
            args.append("-i")
        if skeleton:
            args.append("--skeleton")
        if compact:
            args.append("--compact")
        return self._run_json(args)

    def act(
        self,
        action: str,
        ref: str,
        *,
        value: str | None = None,
    ) -> dict[str, Any]:
        """Execute a ref-pinned headless action (`click`, `focus`, `set-value`, `type`)."""
        if action in ("set-value", "type") and value is not None:
            # Pass text via --stdin so secrets/text never leak in argv
            return self._run_json([action, ref, "--stdin"], stdin_text=value)
        return self._run_json([action, ref])
