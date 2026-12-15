"""Edge WebView2 (`pywebview`) floating rounded-pill UI for OpenSkydive.

Provides a modern HTML/CSS/SVG rounded-pill composer bar with:
  - Native Windows 11 DWM rounded corners & `WDA_EXCLUDEFROMCAPTURE`
  - Windows System Tray icon (`WindowsTrayIcon`)
  - Animated CSS voice waveform + live `System.Speech` microphone streaming
  - Inline Settings & `.env` API-key drawer (switch mode, provider, and save keys)
  - Animated on-screen Skydive agent cursor & click-through Win32 overlays
"""

from __future__ import annotations

import ctypes
import sys
import threading
from typing import Any

from openskydive.config import save_dotenv_values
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

PILL_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; user-select: none; }
  html, body {
    width: 100%; height: 100%;
    background: #ffffff;
    font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, sans-serif;
    overflow: hidden;
  }
  .shell {
    width: 100%; height: 100%;
    background: #ffffff;
    border: 1px solid #e2e8f0;
    border-radius: 18px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    padding: 12px 16px 10px;
  }
  .top-row {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .brand-btn {
    width: 34px; height: 34px;
    border-radius: 10px;
    background: linear-gradient(135deg, #3b82f6 0%, #1d4ed8 100%);
    display: flex; align-items: center; justify-content: center;
    flex-shrink: 0;
    cursor: grab;
  }
  .prompt-input {
    flex: 1;
    border: none;
    outline: none;
    font-size: 14.5px;
    color: #0f172a;
    background: transparent;
    user-select: text;
  }
  .prompt-input::placeholder { color: #94a3b8; }
  .icon-btn {
    width: 32px; height: 32px;
    border-radius: 50%;
    border: none;
    background: transparent;
    color: #475569;
    cursor: pointer;
    display: flex; align-items: center; justify-content: center;
    transition: background 0.15s ease;
    flex-shrink: 0;
  }
  .icon-btn:hover { background: #f1f5f9; color: #0f172a; }
  .stop-btn {
    width: 34px; height: 34px;
    border-radius: 50%;
    border: none;
    background: #f1f5f9;
    color: #0f172a;
    cursor: pointer;
    display: flex; align-items: center; justify-content: center;
    transition: background 0.15s ease;
    flex-shrink: 0;
  }
  .stop-btn:hover { background: #fee2e2; color: #b91c1c; }
  .mic-btn {
    width: 36px; height: 36px;
    border-radius: 50%;
    border: none;
    background: #2563eb;
    color: #ffffff;
    cursor: pointer;
    display: flex; align-items: center; justify-content: center;
    box-shadow: 0 2px 8px rgba(37, 99, 235, 0.35);
    transition: transform 0.12s ease, background 0.15s ease;
    flex-shrink: 0;
  }
  .mic-btn:hover { background: #1d4ed8; transform: scale(1.04); }
  .mic-btn.listening { background: #0ea5e9; animation: pulse 1.4s infinite; }
  @keyframes pulse {
    0%, 100% { box-shadow: 0 0 0 0 rgba(14, 165, 233, 0.45); }
    50% { box-shadow: 0 0 0 7px rgba(14, 165, 233, 0); }
  }
  .divider { height: 1px; background: #f1f5f9; margin: 6px 0; }
  .activity-row {
    display: flex; align-items: center; justify-content: space-between;
    font-size: 12.5px; color: #334155; min-height: 18px;
  }
  .activity-text {
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 480px;
  }
  .close-x {
    border: none; background: transparent; color: #94a3b8;
    font-size: 15px; cursor: pointer; padding: 0 4px;
  }
  .close-x:hover { color: #0f172a; }
  .status-row {
    display: flex; align-items: center; justify-content: space-between;
    font-size: 11.5px; margin-top: 2px;
  }
  .model-pill { display: flex; align-items: center; gap: 6px; color: #64748b; }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: #10b981; }
  .dot.busy { background: #f59e0b; }
  .dot.err { background: #ef4444; }
  .dot.listen { background: #2563eb; }
  .state-label { color: #2563eb; font-weight: 600; }

  .settings-drawer {
    display: none;
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px solid #e2e8f0;
    gap: 8px;
    flex-direction: column;
  }
  .settings-drawer.open { display: flex; }
  .settings-grid {
    display: grid;
    grid-template-columns: 110px 1fr 1fr;
    gap: 6px;
  }
  .settings-grid select, .settings-grid input {
    border: 1px solid #cbd5e1;
    border-radius: 8px;
    padding: 5px 8px;
    font-size: 12px;
    color: #0f172a;
    background: #f8fafc;
    outline: none;
    user-select: text;
  }
  .save-btn {
    border: none;
    border-radius: 8px;
    background: #0f172a;
    color: #ffffff;
    font-size: 12px;
    font-weight: 600;
    padding: 5px 12px;
    cursor: pointer;
    align-self: flex-end;
  }
  .save-btn:hover { background: #1e293b; }
</style>
</head>
<body>
<div class="shell">
  <div class="top-row">
    <div class="brand-btn pywebview-drag-region" title="Drag OpenSkydive">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none">
        <path d="M12 4L21 19L12 15L3 19L12 4Z" fill="#ffffff"/>
      </svg>
    </div>
    <input id="prompt" class="prompt-input" type="text" placeholder="Ask OpenSkydive to do something..." autofocus />
    <button id="settingsBtn" class="icon-btn" title="Settings & Mode">
      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
        <line x1="4" y1="7" x2="20" y2="7"/><circle cx="9" cy="7" r="2" fill="#fff"/>
        <line x1="4" y1="12" x2="20" y2="12"/><circle cx="15" cy="12" r="2" fill="#fff"/>
        <line x1="4" y1="17" x2="20" y2="17"/><circle cx="11" cy="17" r="2" fill="#fff"/>
      </svg>
    </button>
    <button id="stopBtn" class="stop-btn" title="Emergency Stop (Esc×2)">
      <svg width="11" height="11" viewBox="0 0 12 12"><rect width="12" height="12" rx="2" fill="currentColor"/></svg>
    </button>
    <button id="micBtn" class="mic-btn" title="Talk to OpenSkydive">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round">
        <line x1="6" y1="9" x2="6" y2="15"/>
        <line x1="10" y1="5" x2="10" y2="19"/>
        <line x1="14" y1="7" x2="14" y2="17"/>
        <line x1="18" y1="10" x2="18" y2="14"/>
      </svg>
    </button>
  </div>

  <div class="divider"></div>

  <div class="activity-row">
    <span id="activity" class="activity-text">Ready — type a request or click voice.</span>
    <button id="clearBtn" class="close-x" title="Clear overlays">×</button>
  </div>

  <div class="status-row pywebview-drag-region">
    <div class="model-pill">
      <span id="dot" class="dot"></span>
      <span id="providerLabel">loading...</span>
    </div>
    <span id="stateLabel" class="state-label">dry-run · Ready</span>
  </div>

  <div id="drawer" class="settings-drawer">
    <div class="settings-grid">
      <select id="modeSelect">
        <option value="dry-run">dry-run</option>
        <option value="guide">guide</option>
        <option value="background">background</option>
        <option value="drive">drive</option>
      </select>
      <input id="providerInput" type="text" placeholder="vendor:model (e.g. nvidia:...)" />
      <input id="apiKeyInput" type="password" placeholder="API Key (optional, saved to .env)" />
    </div>
    <div style="display:flex; justify-content:space-between; align-items:center;">
      <button id="hideBtn" class="close-x" style="font-size:12px;">Hide to Tray</button>
      <button id="saveBtn" class="save-btn">Apply &amp; Save .env</button>
    </div>
  </div>
</div>

<script>
  const promptEl = document.getElementById('prompt');
  const activityEl = document.getElementById('activity');
  const dotEl = document.getElementById('dot');
  const providerEl = document.getElementById('providerLabel');
  const stateEl = document.getElementById('stateLabel');
  const micBtn = document.getElementById('micBtn');
  const drawer = document.getElementById('drawer');
  const modeSel = document.getElementById('modeSelect');
  const provIn = document.getElementById('providerInput');
  const keyIn = document.getElementById('apiKeyInput');

  window.updateStatus = (activity, dotClass, stateText, providerText) => {
    activityEl.textContent = activity;
    dotEl.className = 'dot ' + (dotClass || '');
    if (stateText) stateEl.textContent = stateText;
    if (providerText) providerEl.textContent = providerText;
  };
  window.setPromptText = (txt) => { promptEl.value = txt; };
  window.setMicActive = (on) => { micBtn.classList.toggle('listening', !!on); };

  window.addEventListener('pywebviewready', async () => {
    const info = await window.pywebview.api.get_state();
    providerEl.textContent = info.provider_label;
    stateEl.textContent = `${info.mode} · Ready`;
    modeSel.value = info.mode;
    provIn.value = info.provider;
  });

  promptEl.addEventListener('keydown', async (e) => {
    if (e.key === 'Enter' && promptEl.value.trim()) {
      const txt = promptEl.value.trim();
      promptEl.value = '';
      await window.pywebview.api.submit_prompt(txt);
    }
  });
  document.getElementById('micBtn').onclick = () => window.pywebview.api.toggle_mic();
  document.getElementById('stopBtn').onclick = () => window.pywebview.api.emergency_stop();
  document.getElementById('clearBtn').onclick = () => window.pywebview.api.clear_overlays();
  document.getElementById('hideBtn').onclick = () => window.pywebview.api.hide_window();
  document.getElementById('settingsBtn').onclick = async () => {
    const open = drawer.classList.toggle('open');
    await window.pywebview.api.set_drawer_height(open);
  };
  document.getElementById('saveBtn').onclick = async () => {
    const res = await window.pywebview.api.apply_settings(modeSel.value, provIn.value.trim(), keyIn.value.trim());
    keyIn.value = '';
    drawer.classList.remove('open');
    await window.pywebview.api.set_drawer_height(false);
    window.updateStatus(res.message, '', `${res.mode} · Ready`, res.provider_label);
  };
</script>
</body>
</html>
"""


def _apply_win32_polish(hwnd: int) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        pref = ctypes.c_int(DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref)
        )
    except Exception:  # noqa: BLE001
        pass


class _WebViewBridge:
    """JS <-> Python API exposed at `window.pywebview.api`."""

    def __init__(self, app: OpenSkydiveWebViewApp) -> None:
        self._app = app

    def get_state(self) -> dict[str, str]:
        return {
            "mode": self._app._runtime.safety.mode.value,
            "provider": self._app._provider.spec,
            "provider_label": self._app._format_provider_label(self._app._provider.spec),
        }

    def submit_prompt(self, text: str) -> None:
        self._app._submit_text(text)

    def toggle_mic(self) -> None:
        self._app._toggle_mic()

    def emergency_stop(self) -> None:
        self._app._emergency_stop()

    def clear_overlays(self) -> None:
        self._app._clear_overlays()

    def hide_window(self) -> None:
        if self._app._window is not None:
            self._app._window.hide()

    def set_drawer_height(self, is_open: bool) -> None:
        if self._app._window is not None:
            self._app._window.resize(560, 198 if is_open else 118)

    def apply_settings(self, mode: str, provider_spec: str, api_key: str) -> dict[str, str]:
        self._app._runtime.safety.set_mode(ExecutionMode(mode))
        updates = {"OPENSKYDIVE_MODE": mode}
        if provider_spec:
            updates["OPENSKYDIVE_PROVIDER"] = provider_spec
            vendor = provider_spec.split(":", 1)[0].strip().lower()
            if api_key:
                key_map = {
                    "nvidia": "NVIDIA_API_KEY",
                    "openai": "OPENAI_API_KEY",
                    "gemini": "GEMINI_API_KEY",
                    "anthropic": "ANTHROPIC_API_KEY",
                    "openrouter": "OPENROUTER_API_KEY",
                }
                if vendor in key_map:
                    updates[key_map[vendor]] = api_key
            new_prov = create_provider(provider_spec, api_key=api_key or None)
            self._app._provider = new_prov
            self._app._runtime.provider = new_prov
        save_dotenv_values(updates)
        return {
            "mode": self._app._runtime.safety.mode.value,
            "provider_label": self._app._format_provider_label(self._app._provider.spec),
            "message": f"Saved settings ({self._app._runtime.safety.mode.value})",
        }


class OpenSkydiveWebViewApp:
    """Edge WebView2 floating rounded-pill companion + Win32 overlay + System Tray."""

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
        self._visible = True
        self._window: Any = None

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
        self._runtime = SkydiveSessionRuntime(
            platform=self._platform,
            provider=self._provider,
            policy=policy,
            store=self._store,
            confirm_callback=self._confirm_prompt,
        )
        self._runtime.human_monitor = self._monitor

        self._voice = WindowsVoiceRecognizer(
            on_final=self._on_voice_final,
            on_interim=self._on_voice_interim,
            on_error=lambda err: self._push_status(f"Mic: {err}", "err", "Mic Error"),
        )
        self._tray = WindowsTrayIcon(
            on_toggle=self._toggle_visibility,
            on_stop=self._emergency_stop,
            on_clear=self._clear_overlays,
            on_quit=self._quit,
            tooltip=f"OpenSkydive ({self._provider.spec})",
        )

    @staticmethod
    def _format_provider_label(spec: str) -> str:
        if ":" in spec:
            v, m = spec.split(":", 1)
            return f"{v.upper()} · {m}"
        return spec

    def _push_status(self, activity: str, dot_cls: str, state: str) -> None:
        if self._window is None:
            return
        mode = self._runtime.safety.mode.value
        prov = self._format_provider_label(self._provider.spec)
        try:
            self._window.evaluate_js(
                f"window.updateStatus({activity!r}, {dot_cls!r}, {f'{mode} · {state}'!r}, {prov!r})"
            )
        except Exception:  # noqa: BLE001
            pass

    def _toggle_mic(self) -> None:
        if self._voice.is_running:
            self._voice.stop()
            if self._window:
                self._window.evaluate_js("window.setMicActive(false)")
            self._push_status("Microphone paused", "", "Ready")
        else:
            self._voice.start()
            if self._window:
                self._window.evaluate_js("window.setMicActive(true)")
            self._push_status("Listening...", "listen", "Listening")

    def _on_voice_interim(self, text: str) -> None:
        if self._window:
            try:
                self._window.evaluate_js(f"window.setPromptText({text!r})")
            except Exception:  # noqa: BLE001
                pass
        self._push_status(f"Hearing: {text[:56]}", "listen", "Listening")

    def _on_voice_final(self, text: str) -> None:
        if self._window:
            try:
                self._window.evaluate_js(f"window.setPromptText({text!r})")
            except Exception:  # noqa: BLE001
                pass
        self._submit_text(text)

    def _clear_overlays(self) -> None:
        self._platform.clear_overlays()
        self._push_status("Screen overlays cleared", "", "Ready")

    def _emergency_stop(self) -> None:
        self._monitor.record_physical_key("escape", 0.0)
        self._runtime.emergency_stop()
        self._push_status("Emergency stop — released all holds", "busy", "Stopped")

    def _toggle_visibility(self) -> None:
        if self._window is None:
            return
        if self._visible:
            self._window.hide()
            self._visible = False
        else:
            self._window.show()
            self._visible = True

    def _confirm_prompt(self, reason: str, cmd: DSLCommand) -> bool:
        if sys.platform == "win32":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            # MB_YESNO (4) | MB_ICONWARNING (0x30) | MB_TOPMOST (0x40000)
            res = user32.MessageBoxW(
                None,
                f"Allow OpenSkydive action?\n\n{cmd.to_dsl()}\n\nReason: {reason}",
                "OpenSkydive Safety Confirmation",
                0x00040034,
            )
            return res == 6  # IDYES
        return False

    def _submit_text(self, prompt: str) -> None:
        if not prompt.strip() or self._busy:
            return
        self._busy = True
        self._monitor.reset_emergency_stop()
        self._push_status(f"Working: {prompt[:52]}...", "busy", "Thinking")
        threading.Thread(target=self._run_worker, args=(prompt,), daemon=True).start()

    def _run_worker(self, prompt: str) -> None:
        try:
            res = self._runtime.execute_goal(prompt, max_steps=self._max_steps)
            dot = "" if res.completed else "err"
            st = "Done" if res.completed else "Stopped"
            self._push_status(f"{st} ({len(res.turns)} step): {res.summary[:56]}", dot, st)
        except Exception as exc:  # noqa: BLE001
            self._push_status(f"Error: {str(exc)[:56]}", "err", "Error")
        finally:
            self._busy = False

    def _quit(self) -> None:
        self._voice.stop()
        self._tray.stop()
        self._store.close()
        self._platform.close()
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:  # noqa: BLE001
                pass

    def run(self) -> int:
        import webview  # type: ignore[import-not-found]

        displays = self._platform.list_displays()
        primary = displays[0]
        w, h = 560, 118
        x = primary.x + max(0, (primary.width - w) // 2)
        y = primary.y + max(0, primary.height - h - 76)

        bridge = _WebViewBridge(self)
        self._window = webview.create_window(
            "OpenSkydive",
            html=PILL_HTML,
            js_api=bridge,
            width=w,
            height=h,
            x=x,
            y=y,
            frameless=True,
            easy_drag=False,
            on_top=True,
            resizable=False,
        )

        def _on_started() -> None:
            self._tray.start()
            if sys.platform == "win32":
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                hwnd = user32.FindWindowW(None, "OpenSkydive")
                if hwnd:
                    _apply_win32_polish(int(hwnd))

        import os
        import threading

        loaded_event = threading.Event()
        if self._window is not None:
            self._window.events.loaded += lambda: loaded_event.set()

        start_kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            storage_dir = os.path.join(
                os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                "OpenSkydive",
                "WebView2",
            )
            os.makedirs(storage_dir, exist_ok=True)
            start_kwargs["gui"] = "edgechromium"
            start_kwargs["storage_path"] = storage_dir

        try:
            webview.start(_on_started, **start_kwargs)
            if not loaded_event.is_set():
                raise RuntimeError("WebView2 window closed before finishing initialization")
            return 0
        finally:
            self._voice.stop()
            self._tray.stop()
            self._store.close()
            self._platform.close()
