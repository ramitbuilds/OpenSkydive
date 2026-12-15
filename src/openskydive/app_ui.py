"""Floating rounded-pill desktop companion (`openskydive app`).

Zero-dependency `tkinter` UI modeled on the clean Skydive / Opensky composer bar:
  - Windows 11 DWM rounded corners (`DWMWA_WINDOW_CORNER_PREFERENCE = 33`)
  - `WDA_EXCLUDEFROMCAPTURE` so the bar is hidden from screenshots sent to the VLM
  - Windows System Tray icon (`WindowsTrayIcon`) for instant show/hide/stop/quit
  - Live microphone voice input via Windows `System.Speech` (`WindowsVoiceRecognizer`)
  - Animated on-screen Skydive agent cursor & click-through overlays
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
from openskydive.tray_win32 import WindowsTrayIcon
from openskydive.types import ExecutionMode
from openskydive.voice import WindowsVoiceRecognizer

WDA_EXCLUDEFROMCAPTURE = 0x00000011
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2
PLACEHOLDER_TEXT = "Ask OpenSkydive to do something..."


def _apply_win32_window_polish(root: tk.Tk) -> None:
    if sys.platform != "win32":
        return
    try:
        hwnd = int(root.wm_frame(), 16)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        pref = ctypes.c_int(DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref)
        )
    except Exception:  # noqa: BLE001
        pass


class OpenSkydiveGlassApp:
    """Floating rounded-pill composer + voice + tray app driving `SkydiveSessionRuntime`."""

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
        self._has_placeholder = True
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
        self._root.attributes("-alpha", 0.97)
        self._root.configure(bg="#FFFFFF")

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
            on_error=lambda err: self._root.after(0, self._set_status, f"Mic: {err}", "#EF4444", "Mic Error"),
        )

        self._tray = WindowsTrayIcon(
            on_toggle=lambda: self._root.after(0, self._toggle_visibility),
            on_stop=lambda: self._root.after(0, self._emergency_stop),
            on_clear=lambda: self._root.after(0, self._clear_overlays),
            on_quit=lambda: self._root.after(0, self._quit),
            tooltip=f"OpenSkydive ({self._provider.spec})",
        )

        self._build_widgets(initial_mode)
        self._position_bottom_center()
        self._root.update_idletasks()
        _apply_win32_window_polish(self._root)
        if not use_mock:
            self._tray.start()

    def _build_widgets(self, initial_mode: ExecutionMode) -> None:
        card = tk.Frame(
            self._root,
            bg="#FFFFFF",
            highlightbackground="#CBD5E1",
            highlightthickness=1,
        )
        card.pack(fill="both", expand=True)

        # --- Top Composer Row ---
        top = tk.Frame(card, bg="#FFFFFF")
        top.pack(fill="x", padx=14, pady=(12, 8))

        # Left Blue App Icon Badge (draggable)
        badge = tk.Canvas(top, width=36, height=36, bg="#FFFFFF", highlightthickness=0, cursor="fleur")
        badge.pack(side="left")
        badge.create_rectangle(2, 2, 34, 34, fill="#2563EB", outline="#1D4ED8", width=1)
        # White canopy / chevron mark
        badge.create_polygon(18, 9, 28, 25, 18, 20, 8, 25, fill="#FFFFFF", outline="")
        badge.bind("<ButtonPress-1>", self._start_drag)
        badge.bind("<B1-Motion>", self._on_drag)

        # Input Field
        self._entry_var = tk.StringVar(value=PLACEHOLDER_TEXT)
        self._entry = tk.Entry(
            top,
            textvariable=self._entry_var,
            bg="#FFFFFF",
            fg="#64748B",
            insertbackground="#2563EB",
            relief="flat",
            font=("Segoe UI", 11),
            width=38,
        )
        self._entry.pack(side="left", fill="x", expand=True, padx=(12, 8), ipady=4)
        self._entry.bind("<FocusIn>", self._on_entry_focus_in)
        self._entry.bind("<FocusOut>", self._on_entry_focus_out)
        self._entry.bind("<Return>", lambda _e: self._submit_text())

        # Mode / Settings Sliders Button
        self._mode_var = tk.StringVar(value=initial_mode.value)
        mode_btn = tk.Menubutton(
            top,
            text="≡",
            bg="#FFFFFF",
            fg="#475569",
            activebackground="#F1F5F9",
            activeforeground="#0F172A",
            relief="flat",
            font=("Segoe UI", 14),
            cursor="hand2",
            padx=8,
        )
        mode_menu = tk.Menu(mode_btn, tearoff=0, bg="#FFFFFF", fg="#0F172A", font=("Segoe UI", 9))
        for m in ExecutionMode:
            mode_menu.add_radiobutton(
                label=f"Mode: {m.value}",
                variable=self._mode_var,
                value=m.value,
                command=lambda mv=m.value: self._on_mode_change(mv),
            )
        mode_menu.add_separator()
        mode_menu.add_command(label="Clear Screen Overlays", command=self._clear_overlays)
        mode_menu.add_command(label="Hide Bar (Show via Tray)", command=self._toggle_visibility)
        mode_menu.add_command(label="Quit OpenSkydive", command=self._quit)
        mode_btn.configure(menu=mode_menu)
        mode_btn.pack(side="left", padx=(0, 6))

        # Circular Stop Button
        stop_btn = tk.Button(
            top,
            text="■",
            command=self._emergency_stop,
            bg="#F1F5F9",
            fg="#0F172A",
            activebackground="#E2E8F0",
            relief="flat",
            bd=0,
            width=3,
            height=1,
            font=("Segoe UI", 10),
            cursor="hand2",
            pady=6,
        )
        stop_btn.pack(side="left", padx=(0, 6))

        # Circular Blue Voice / Waveform Button
        self._mic_btn = tk.Button(
            top,
            text="🎙",
            command=self._toggle_mic,
            bg="#2563EB",
            fg="#FFFFFF",
            activebackground="#1D4ED8",
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            width=3,
            height=1,
            font=("Segoe UI", 11),
            cursor="hand2",
            pady=5,
        )
        self._mic_btn.pack(side="left")

        # Subtle Divider
        tk.Frame(card, bg="#E2E8F0", height=1).pack(fill="x", padx=14)

        # --- Activity / Transcript Line ---
        mid = tk.Frame(card, bg="#FFFFFF")
        mid.pack(fill="x", padx=16, pady=(6, 2))
        mid.bind("<ButtonPress-1>", self._start_drag)
        mid.bind("<B1-Motion>", self._on_drag)

        self._activity_var = tk.StringVar(value="Type a request or click Mic to speak...")
        act_lbl = tk.Label(
            mid,
            textvariable=self._activity_var,
            fg="#334155",
            bg="#FFFFFF",
            font=("Segoe UI", 9),
            anchor="w",
        )
        act_lbl.pack(side="left", fill="x", expand=True)

        dismiss_btn = tk.Button(
            mid,
            text="×",
            command=self._clear_overlays,
            bg="#FFFFFF",
            fg="#94A3B8",
            activebackground="#FFFFFF",
            activeforeground="#0F172A",
            relief="flat",
            bd=0,
            font=("Segoe UI", 11),
            cursor="hand2",
        )
        dismiss_btn.pack(side="right")

        # --- Bottom Status Bar ---
        bot = tk.Frame(card, bg="#FFFFFF")
        bot.pack(fill="x", padx=16, pady=(0, 10))
        bot.bind("<ButtonPress-1>", self._start_drag)
        bot.bind("<B1-Motion>", self._on_drag)

        self._dot = tk.Label(bot, text="●", fg="#10B981", bg="#FFFFFF", font=("Segoe UI", 9))
        self._dot.pack(side="left")

        model_short = self._provider.spec.split(":", 1)[-1]
        vendor_short = self._provider.spec.split(":", 1)[0].upper()
        tk.Label(
            bot,
            text=f"{vendor_short} · {model_short}",
            fg="#64748B",
            bg="#FFFFFF",
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(5, 0))

        self._state_var = tk.StringVar(value=f"{initial_mode.value} · Ready")
        tk.Label(
            bot,
            textvariable=self._state_var,
            fg="#2563EB",
            bg="#FFFFFF",
            font=("Segoe UI", 8, "bold"),
        ).pack(side="right")

    def _position_bottom_center(self) -> None:
        self._root.update_idletasks()
        sw = self._root.winfo_screenwidth()
        sh = self._root.winfo_screenheight()
        w = max(560, self._root.winfo_reqwidth())
        h = max(112, self._root.winfo_reqheight())
        x = max(0, (sw - w) // 2)
        y = max(0, sh - h - 72)
        self._root.geometry(f"{w}x{h}+{x}+{y}")

    def _start_drag(self, event: tk.Event[Any]) -> None:
        self._drag_origin = (event.x_root - self._root.winfo_x(), event.y_root - self._root.winfo_y())

    def _on_drag(self, event: tk.Event[Any]) -> None:
        if self._drag_origin is None:
            return
        nx = event.x_root - self._drag_origin[0]
        ny = event.y_root - self._drag_origin[1]
        self._root.geometry(f"+{nx}+{ny}")

    def _on_entry_focus_in(self, _event: tk.Event[Any]) -> None:
        if self._has_placeholder:
            self._has_placeholder = False
            self._entry_var.set("")
            self._entry.configure(fg="#0F172A")

    def _on_entry_focus_out(self, _event: tk.Event[Any]) -> None:
        if not self._entry_var.get().strip():
            self._has_placeholder = True
            self._entry_var.set(PLACEHOLDER_TEXT)
            self._entry.configure(fg="#64748B")

    def _toggle_visibility(self) -> None:
        if self._root.state() == "withdrawn":
            self._root.deiconify()
            self._root.lift()
            self._entry.focus_set()
        else:
            self._root.withdraw()

    def _set_status(self, activity: str, dot_color: str = "#10B981", state_label: str = "Ready") -> None:
        self._activity_var.set(activity)
        self._dot.configure(fg=dot_color)
        self._state_var.set(f"{self._runtime.safety.mode.value} · {state_label}")

    def _on_mode_change(self, new_mode: str) -> None:
        try:
            self._runtime.safety.set_mode(ExecutionMode(new_mode))
            self._set_status(f"Switched to {new_mode} mode", "#10B981", "Ready")
        except Exception as exc:  # noqa: BLE001
            self._mode_var.set(self._runtime.safety.mode.value)
            self._set_status(str(exc), "#EF4444", "Blocked")

    def _toggle_mic(self) -> None:
        if self._voice.is_running:
            self._voice.stop()
            self._mic_btn.configure(bg="#2563EB", text="🎙")
            self._set_status("Microphone paused", "#10B981", "Ready")
        else:
            self._voice.start()
            self._mic_btn.configure(bg="#0EA5E9", text="ılı")
            self._set_status("Listening...", "#2563EB", "Listening")

    def _on_voice_interim(self, text: str) -> None:
        self._has_placeholder = False
        self._entry.configure(fg="#0F172A")
        self._entry_var.set(text)
        self._set_status(f"Hearing: {text[:52]}", "#2563EB", "Listening")

    def _on_voice_final(self, text: str) -> None:
        self._has_placeholder = False
        self._entry.configure(fg="#0F172A")
        self._entry_var.set(text)
        self._submit_text()

    def _clear_overlays(self) -> None:
        self._platform.clear_overlays()
        self._set_status("Screen overlays cleared", "#10B981", "Ready")

    def _emergency_stop(self) -> None:
        self._monitor.record_physical_key("escape", 0.0)
        self._runtime.emergency_stop()
        self._set_status("Emergency stop — released all holds", "#F59E0B", "Stopped")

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
        if self._has_placeholder:
            return
        prompt = self._entry_var.get().strip()
        if not prompt or self._busy:
            return
        self._busy = True
        self._entry_var.set("")
        self._monitor.reset_emergency_stop()
        self._set_status(f"Working: {prompt[:52]}...", "#F59E0B", "Thinking")
        threading.Thread(
            target=self._run_worker, args=(prompt,), daemon=True
        ).start()

    def _run_worker(self, prompt: str) -> None:
        try:
            res = self._runtime.execute_goal(prompt, max_steps=self._max_steps)
            color = "#10B981" if res.completed else "#EF4444"
            state = "Done" if res.completed else "Stopped"
            self._root.after(
                0,
                self._set_status,
                f"{state} ({len(res.turns)} step): {res.summary[:56]}",
                color,
                state,
            )
        except Exception as exc:  # noqa: BLE001
            self._root.after(0, self._set_status, f"Error: {str(exc)[:56]}", "#EF4444", "Error")
        finally:
            self._busy = False

    def _quit(self) -> None:
        self._voice.stop()
        self._tray.stop()
        self._store.close()
        self._platform.close()
        self._root.destroy()

    def run(self) -> int:
        try:
            self._root.mainloop()
            return 0
        finally:
            self._voice.stop()
            self._tray.stop()
            self._store.close()
            self._platform.close()
