"""Persistent stdio JSON-lines bridge for the OpenSkydive Electron desktop UI."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

from openskydive.config import load_dotenv, save_dotenv_values
from openskydive.platform import create_platform
from openskydive.providers import create_provider, infer_env_var_for_provider
from openskydive.runtime import SkydiveSessionRuntime
from openskydive.safety import HumanPriorityMonitor, SafetyPolicy
from openskydive.store import SkydiveStore
from openskydive.types import ExecutionMode, InterruptionScope
from openskydive.voice import create_voice_recognizer


class StdioBridge:
    """Bidirectional JSON-lines bridge between Electron (`main.js`) and `SkydiveSessionRuntime`."""

    def __init__(
        self,
        *,
        provider_spec: str,
        api_key: str | None = None,
        initial_mode: ExecutionMode = ExecutionMode.DRY_RUN,
        max_steps: int = 8,
        db_path: str = "runs/openskydive.sqlite3",
        use_mock: bool = False,
    ) -> None:
        self._write_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._active_cancel = threading.Event()
        self._agent_x: int = 640
        self._agent_y: int = 360
        self._provider_spec = provider_spec
        self._api_key = api_key
        self._mode = initial_mode
        self._max_steps = max_steps
        self._db_path = db_path
        self._use_mock = use_mock

        self._policy = SafetyPolicy(mode=initial_mode)
        self._monitor = HumanPriorityMonitor.from_policy(self._policy)
        self._platform = create_platform(
            use_mock=use_mock,
            human_monitor=self._monitor,
            enable_input_hooks=(initial_mode == ExecutionMode.DRIVE) and not use_mock,
            enable_live_overlay=(initial_mode != ExecutionMode.DRY_RUN) and not use_mock,
        )
        self._provider = create_provider(provider_spec, api_key=api_key)
        self._store = SkydiveStore(db_path)
        self._runtime = SkydiveSessionRuntime(
            platform=self._platform,
            provider=self._provider,
            policy=self._policy,
            store=self._store,
            event_sink=self._on_runtime_event,
        )
        self._voice = create_voice_recognizer(
            on_final=self._on_voice_transcript,
            on_interim=self._on_voice_interim,
            on_error=self._on_voice_status,
            on_progress=self._on_voice_progress,
        )
        self._voice_toggle_lock = threading.Lock()
        self._voice_loading = False
        self._busy = False
        self._worker: threading.Thread | None = None

    def emit(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        with self._write_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def _on_runtime_event(self, env: Any) -> None:
        if self._active_cancel.is_set() and env.type in (
            "computer.commands",
            "computer.command.results",
        ):
            return
        if env.type == "computer.command.results":
            for r in env.data.get("results") or []:
                details = r.get("details") or {}
                dsl = str(details.get("dsl") or "")
                target = details.get("desktop_target")
                if isinstance(target, (list, tuple)) and len(target) == 2:
                    self._agent_x = int(target[0])
                    self._agent_y = int(target[1])
                    self.emit(
                        {
                            "type": "agent.cursor",
                            "x": self._agent_x,
                            "y": self._agent_y,
                            "click": dsl.startswith("click"),
                            "visible": True,
                        }
                    )
                elif dsl.startswith("click"):
                    self.emit(
                        {
                            "type": "agent.cursor",
                            "x": self._agent_x,
                            "y": self._agent_y,
                            "click": True,
                            "visible": True,
                        }
                    )
        self.emit({"type": f"runtime.{env.type}", "data": env.data})

    def _on_voice_transcript(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        self.emit({"type": "voice.transcript", "text": cleaned})
        # Push-to-talk: release the mic after one utterance so ambient speech can't trigger tasks.
        # Stop on a separate thread; stopping from inside the recognizer's own callback can deadlock.
        threading.Thread(target=self._stop_voice_after_utterance, daemon=True).start()
        self._start_goal(cleaned)

    def _stop_voice_after_utterance(self) -> None:
        self._voice.stop()
        self.emit({"type": "voice.state", "listening": False, "status": "Idle"})

    def _on_voice_interim(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned:
            self.emit({"type": "voice.interim", "text": cleaned})

    def _on_voice_progress(self, status: str) -> None:
        self.emit({"type": "voice.state", "listening": False, "status": status})

    def _on_voice_status(self, status: str) -> None:
        self.emit({"type": "error", "message": status})
        self.emit(
            {
                "type": "voice.state",
                "listening": self._voice.is_running,
                "status": status,
            }
        )

    def _toggle_voice(self) -> None:
        """Start/stop the mic off the stdin loop without duplicate concurrent loads."""
        if self._voice_loading:
            return
        with self._voice_toggle_lock:
            if self._voice.is_running:
                self._voice.stop()
                self.emit({"type": "voice.state", "listening": False, "status": "Idle"})
                return
            self._voice_loading = True
            try:
                self.emit({"type": "voice.state", "listening": False, "status": "Loading voice model..."})
                self._voice.start()
            finally:
                self._voice_loading = False
            self.emit(
                {
                    "type": "voice.state",
                    "listening": self._voice.is_running,
                    "status": "Listening..." if self._voice.is_running else "Idle",
                }
            )

    def _state_payload(self) -> dict[str, Any]:
        env_var = infer_env_var_for_provider(self._provider_spec)
        has_key = bool(self._api_key or (env_var and os.environ.get(env_var)))
        return {
            "type": "state",
            "provider": self._provider_spec,
            "mode": self._policy.mode.value,
            "max_steps": self._max_steps,
            "api_key_set": has_key,
            "busy": self._busy,
            "listening": self._voice.is_running,
            "displays": [d.to_dict() for d in self._platform.list_displays()],
        }

    def _start_goal(self, text: str) -> None:
        prompt = text.strip()
        if not prompt:
            return
        with self._run_lock:
            if self._busy:
                self.emit({"type": "error", "message": "A task is already running."})
                return
            self._busy = True
            cancel_ev = self._runtime.new_cancel_event()
            self._active_cancel = cancel_ev
        self.emit({"type": "run.started", "text": prompt})

        def _worker() -> None:
            self._runtime.bind_cancel(cancel_ev)
            try:
                result = self._runtime.execute_goal(prompt, max_steps=self._max_steps)
                if not cancel_ev.is_set():
                    self.emit(
                        {
                            "type": "run.finished",
                            "run_id": result.run_id,
                            "completed": result.completed,
                            "message": result.summary or ("Completed." if result.completed else "Stopped."),
                            "turns": len(result.turns),
                        }
                    )
            except Exception as exc:
                if not cancel_ev.is_set():
                    self.emit({"type": "run.error", "message": str(exc)})
            finally:
                with self._run_lock:
                    if self._active_cancel is cancel_ev:
                        self._busy = False
                if not cancel_ev.is_set():
                    self.emit(self._state_payload())

        self._worker = threading.Thread(target=_worker, daemon=True)
        self._worker.start()

    def _save_config(self, msg: dict[str, Any]) -> None:
        provider = str(msg.get("provider") or self._provider_spec).strip()
        mode_raw = str(msg.get("mode") or self._policy.mode.value).strip()
        api_key = str(msg.get("api_key") or "").strip()
        base_url = str(msg.get("base_url") or "").strip()

        mode = ExecutionMode(mode_raw)
        updates: dict[str, str] = {
            "OPENSKYDIVE_PROVIDER": provider,
            "OPENSKYDIVE_MODE": mode.value,
        }
        if api_key:
            env_var = infer_env_var_for_provider(provider)
            if env_var:
                updates[env_var] = api_key
                os.environ[env_var] = api_key
            self._api_key = api_key
        if base_url:
            vendor = provider.split(":", 1)[0].strip().lower()
            base_var = f"{vendor.upper()}_BASE_URL"
            updates[base_var] = base_url
            os.environ[base_var] = base_url

        env_path = Path.cwd() / ".env"
        save_dotenv_values(updates, env_path)
        os.environ["OPENSKYDIVE_PROVIDER"] = provider
        os.environ["OPENSKYDIVE_MODE"] = mode.value

        self._provider_spec = provider
        self._provider = create_provider(provider, api_key=self._api_key)
        self._runtime.provider = self._provider
        self._runtime.safety.set_mode(mode)
        self.emit(self._state_payload())

    def handle_message(self, msg: dict[str, Any]) -> bool:
        mtype = str(msg.get("type", "")).strip()
        if mtype == "quit":
            return False
        if mtype == "init":
            self.emit(self._state_payload())
            return True
        if mtype == "run":
            self._start_goal(str(msg.get("text", "")))
            return True
        if mtype == "stop":
            self._runtime.request_cancel()
            self._runtime.emergency_stop(InterruptionScope.LAUNCHER_STEERING)
            with self._run_lock:
                self._busy = False
            self.emit(
                {
                    "type": "agent.cursor",
                    "x": self._agent_x,
                    "y": self._agent_y,
                    "click": False,
                    "visible": False,
                }
            )
            self.emit({"type": "run.stopped"})
            self.emit(self._state_payload())
            return True
        if mtype == "voice.toggle":
            threading.Thread(target=self._toggle_voice, name="OpenSkydive-VoiceToggle", daemon=True).start()
            return True
        if mtype == "config.save":
            try:
                self._save_config(msg)
                self.emit({"type": "config.saved", "ok": True})
            except Exception as exc:
                self.emit({"type": "error", "message": str(exc)})
            return True
        self.emit({"type": "error", "message": f"Unknown bridge command: {mtype}"})
        return True

    def serve_forever(self) -> int:
        load_dotenv()
        self.emit(self._state_payload())
        try:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    self.emit({"type": "error", "message": f"Invalid JSON: {exc}"})
                    continue
                if not isinstance(msg, dict):
                    self.emit({"type": "error", "message": "Expected JSON object"})
                    continue
                if not self.handle_message(msg):
                    break
            return 0
        finally:
            self._voice.stop()
            if self._worker is not None and self._worker.is_alive():
                try:
                    self._runtime.request_cancel()
                    self._runtime.emergency_stop(InterruptionScope.LAUNCHER_STEERING)
                except Exception:
                    pass
                self._worker.join(timeout=3.0)
            self._store.close()
            self._platform.close()
