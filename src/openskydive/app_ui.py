"""Floating dark-glass desktop companion launcher (`openskydive app`).

Zero-dependency `tkinter` floating HUD positioned at bottom-center with:
  - `WDA_EXCLUDEFROMCAPTURE` (Windows 10 2004+/11) so the composer bar is
    invisible to screen captures sent to the model (`includeSkydiveUI = false`).
  - Live voice toggle via Windows `System.Speech` (`WindowsVoiceRecognizer`).
  - Mode switcher (`dry-run`, `guide`, `background`, `drive`).
  - Animated on-screen Skydive agent cursor & click-through overlays.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import tkinter as tk
from tkinter import messagebox
from typing import Any

from openskydive.dsl import DSLCommand
from openskydive.platform import create_platform
from openskydive.providers import create_provider
from openskydive.runtime import SkydiveSessionRuntime
from openskydive.safety import HumanPriorityMonitor, SafetyPolicy
from openskydive.store import SkydiveStore
from openskydive.types import ExecutionMode
from openskydive.voice import WindowsVoiceRecognizer

WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _exclude_window_from_capture(root: tk.Tk) -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = int(root.wm_frame(), 16)
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:  # noqa: BLE001
        pass


class OpenSkydiveGlassApp:
    """Floating glass composer + voice + mode bar driving `SkydiveSessionRuntime`."""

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
        self._max_steps = max_steps
        self._busy = False
        self._drag_origin: tuple[int, int] | None = None

        policy = SafetyPolicy(mode=initial_mode)
        self._monitor = HumanPriorityMonitor.from_policy(policy)
        self._platform = create_platform(
            use_mock=use_mock,
            human_monitor=self._monitor,
            enable_input_hooks=not use_mock,
            enable_live_overlay=not use_mock,
        )
        self._provider = create_provider(provider_spec, api_key=api_key)
        self._store = SkydiveStore(db_path)

        self._root = tk.Tk()
        self._root.title("OpenSkydive")
        self._root.overrideredirect(True)
        self._root.attributes("-topmost", True)
        self._root.attributes("-alpha", 0.93)
        self._root.configure(bg="#0F172A")

        self._runtime = SkydiveSessionRuntime(
            platform=self._platform,
            provider=self._provider,
            policy=policy,
            store=self._store,
            confirm_callback=self._confirm_on_ui_thread,
        )
        self._runtime.human_monitor = self._monitor

        self._voice = WindowsVoiceRecognizer(
            on_final=lambda txt: self._root.after(0, self._on_voice_final, txt),
            on_interim=lambda txt: self._root.after(0, self._on_voice_interim, txt),
            on_error=lambda err: self._root.after(0, self._set_status, f"Mic: {err}", "#EF4444"),
        )

        self._build_widgets(initial_mode)
        self._position_bottom_center()
        self._root.update_idletasks()
        _exclude_window_from_capture(self._root)

    def _build_widgets(self, initial_mode: ExecutionMode) -> None:
        outer = tk.Frame(self._root, bg="#0F172A", highlightbackground="#334155", highlightthickness=1)
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        # Top row: drag handle, status dot + text, mode pills, close
        top = tk.Frame(outer, bg="#0F172A")
        top.pack(fill="x", padx=12, pady=(8, 4))
        top.bind("<ButtonPress-1>", self._start_drag)
        top.bind("<B1-Motion>", self._on_drag)

        self._dot = tk.Label(top, text="●", fg="#22C55E", bg="#0F172A", font=("Segoe UI", 10))
        self._dot.pack(side="left")

        self._status_var = tk.StringVar(value=f"OpenSkydive • {self._provider.spec} • Ready")
        status_lbl = tk.Label(
            top,
            textvariable=self._status_var,
            fg="#94A3B8",
            bg="#0F172A",
            font=("Segoe UI", 9),
        )
        status_lbl.pack(side="left", padx=(6, 12))
        status_lbl.bind("<ButtonPress-1>", self._start_drag)
        status_lbl.bind("<B1-Motion>", self._on_drag)

        close_btn = tk.Button(
            top,
            text="✕",
            command=self._quit,
            bg="#0F172A",
            fg="#64748B",
            activebackground="#1E293B",
            activeforeground="#F8FAFC",
            bd=0,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
        )
        close_btn.pack(side="right")

        self._mode_var = tk.StringVar(value=initial_mode.value)
        mode_menu = tk.OptionMenu(
            top,
            self._mode_var,
            *[m.value for m in ExecutionMode],
            command=self._on_mode_change,
        )
        mode_menu.configure(
            bg="#1E293B",
            fg="#E2E8F0",
            activebackground="#334155",
            activeforeground="#FFFFFF",
            highlightthickness=0,
            bd=0,
            font=("Segoe UI", 8, "bold"),
        )
        mode_menu["menu"].configure(bg="#1E293B", fg="#E2E8F0")
        mode_menu.pack(side="right", padx=(0, 8))

        # Main composer row: entry + Mic + Run + Clear + Stop
        row = tk.Frame(outer, bg="#0F172A")
        row.pack(fill="x", padx=12, pady=(2, 10))

        self._entry_var = tk.StringVar()
        self._entry = tk.Entry(
            row,
            textvariable=self._entry_var,
            bg="#1E293B",
            fg="#F8FAFC",
            insertbackground="#38BDF8",
            relief="flat",
            font=("Segoe UI", 11),
            width=46,
        )
        self._entry.pack(side="left", fill="x", expand=True, ipady=7, ipadx=10)
        self._entry.bind("<Return>", lambda _e: self._submit_text())
        self._entry.focus_set()

        self._mic_btn = tk.Button(
            row,
            text="Mic",
            command=self._toggle_mic,
            bg="#1E293B",
            fg="#38BDF8",
            activebackground="#334155",
            activeforeground="#FFFFFF",
            bd=0,
            padx=12,
            pady=6,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        self._mic_btn.pack(side="left", padx=(8, 4))

        run_btn = tk.Button(
            row,
            text="Run",
            command=self._submit_text,
            bg="#2563EB",
            fg="#FFFFFF",
            activebackground="#1D4ED8",
            activeforeground="#FFFFFF",
            bd=0,
            padx=14,
            pady=6,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        run_btn.pack(side="left", padx=4)

        clr_btn = tk.Button(
            row,
            text="Clear",
            command=self._clear_overlays,
            bg="#1E293B",
            fg="#CBD5E1",
            activebackground="#334155",
            bd=0,
            padx=10,
            pady=6,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        clr_btn.pack(side="left", padx=4)

        stop_btn = tk.Button(
            row,
            text="Stop",
            command=self._emergency_stop,
            bg="#7F1D1D",
            fg="#FCA5A5",
            activebackground="#991B1B",
            bd=0,
            padx=10,
            pady=6,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        stop_btn.pack(side="left", padx=(4, 0))

    def _position_bottom_center(self) -> None:
        self._root.update_idletasks()
        sw = self._root.winfo_screenwidth()
        sh = self._root.winfo_screenheight()
        w = max(720, self._root.winfo_reqwidth())
        h = max(86, self._root.winfo_reqheight())
        x = max(0, (sw - w) // 2)
        y = max(0, sh - h - 64)
        self._root.geometry(f"{w}x{h}+{x}+{y}")

    def _start_drag(self, event: tk.Event[Any]) -> None:
        self._drag_origin = (event.x_root - self._root.winfo_x(), event.y_root - self._root.winfo_y())

    def _on_drag(self, event: tk.Event[Any]) -> None:
        if self._drag_origin is None:
            return
        nx = event.x_root - self._drag_origin[0]
        ny = event.y_root - self._drag_origin[1]
        self._root.geometry(f"+{nx}+{ny}")

    def _set_status(self, text: str, dot_color: str = "#22C55E") -> None:
        self._status_var.set(text)
        self._dot.configure(fg=dot_color)

    def _on_mode_change(self, new_mode: str) -> None:
        try:
            self._runtime.safety.set_mode(ExecutionMode(new_mode))
            self._set_status(f"Mode: {new_mode} • Ready", "#22C55E")
        except Exception as exc:  # noqa: BLE001
            self._mode_var.set(self._runtime.safety.mode.value)
            self._set_status(str(exc), "#EF4444")

    def _toggle_mic(self) -> None:
        if self._voice.is_running:
            self._voice.stop()
            self._mic_btn.configure(text="Mic", bg="#1E293B", fg="#38BDF8")
            self._set_status("Mic off • Ready", "#22C55E")
        else:
            self._voice.start()
            self._mic_btn.configure(text="Listening", bg="#0369A1", fg="#FFFFFF")
            self._set_status("Listening to microphone...", "#38BDF8")

    def _on_voice_interim(self, text: str) -> None:
        self._entry_var.set(text)
        self._set_status(f"Hearing: {text[:48]}", "#38BDF8")

    def _on_voice_final(self, text: str) -> None:
        self._entry_var.set(text)
        self._submit_text()

    def _clear_overlays(self) -> None:
        self._platform.clear_overlays()
        self._set_status("Overlays cleared", "#22C55E")

    def _emergency_stop(self) -> None:
        self._monitor.record_physical_key("escape", 0.0)
        self._runtime.emergency_stop()
        self._set_status("Stopped • Released all holds", "#F59E0B")

    def _confirm_on_ui_thread(self, reason: str, cmd: DSLCommand) -> bool:
        ev = threading.Event()
        result = [False]

        def _ask() -> None:
            result[0] = messagebox.askyesno(
                "OpenSkydive Safety Confirmation",
                f"Allow action?\n\n{cmd.to_dsl()}\n\nReason: {reason}",
                parent=self._root,
            )
            ev.set()

        self._root.after(0, _ask)
        ev.wait(timeout=60.0)
        return result[0]

    def _submit_text(self) -> None:
        prompt = self._entry_var.get().strip()
        if not prompt or self._busy:
            return
        self._busy = True
        self._entry_var.set("")
        self._monitor.reset_emergency_stop()
        self._set_status(f"Thinking: {prompt[:46]}...", "#F59E0B")
        threading.Thread(
            target=self._run_worker, args=(prompt,), daemon=True
        ).start()

    def _run_worker(self, prompt: str) -> None:
        try:
            res = self._runtime.execute_goal(prompt, max_steps=self._max_steps)
            color = "#22C55E" if res.completed else "#EF4444"
            self._root.after(
                0,
                self._set_status,
                f"{'Done' if res.completed else 'Stopped'} ({len(res.turns)} step): {res.summary[:60]}",
                color,
            )
        except Exception as exc:  # noqa: BLE001
            self._root.after(0, self._set_status, f"Error: {str(exc)[:64]}", "#EF4444")
        finally:
            self._busy = False

    def _quit(self) -> None:
        self._voice.stop()
        self._store.close()
        self._platform.close()
        self._root.destroy()

    def run(self) -> int:
        try:
            self._root.mainloop()
            return 0
        finally:
            self._voice.stop()
            self._store.close()
            self._platform.close()
