"""Zero-dependency Windows live microphone speech recognizer using System.Speech."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import Any

_PS_SPEECH_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine
try {
    $rec.SetInputToDefaultAudioDevice()
} catch {
    @{ type = 'error'; message = 'No default microphone audio device found.' } | ConvertTo-Json -Compress
    exit 1
}
$rec.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
$rec.BabbleTimeout = [TimeSpan]::FromSeconds(1.5)
$rec.InitialSilenceTimeout = [TimeSpan]::FromSeconds(0)
$rec.EndSilenceTimeout = [TimeSpan]::FromSeconds(0.55)

Register-ObjectEvent -InputObject $rec -EventName SpeechRecognized -Action {
    $txt = $Event.SourceEventArgs.Result.Text
    if ($txt) {
        @{ type = 'final'; text = $txt } | ConvertTo-Json -Compress | Write-Output
        [Console]::Out.Flush()
    }
} | Out-Null

Register-ObjectEvent -InputObject $rec -EventName SpeechHypothesized -Action {
    $txt = $Event.SourceEventArgs.Result.Text
    if ($txt) {
        @{ type = 'interim'; text = $txt } | ConvertTo-Json -Compress | Write-Output
        [Console]::Out.Flush()
    }
} | Out-Null

@{ type = 'ready' } | ConvertTo-Json -Compress | Write-Output
[Console]::Out.Flush()
$rec.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)
while ([Console]::In.ReadLine() -ne $null) { }
$rec.RecognizeAsyncStop()
$rec.Dispose()
"""


class WindowsVoiceRecognizer:
    """Streams interim and final speech transcripts from the default Windows microphone."""

    def __init__(
        self,
        *,
        on_final: Callable[[str], None],
        on_interim: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._on_final = on_final
        self._on_interim = on_interim
        self._on_error = on_error
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        if sys.platform != "win32":
            if self._on_error:
                self._on_error("Built-in System.Speech voice input requires Windows.")
            return
        if self._running:
            return
        self._running = True
        self._proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", _PS_SPEECH_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._thread = threading.Thread(
            target=self._read_loop, name="OpenSkydive-Voice", daemon=True
        )
        self._thread.start()

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                if not self._running:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    ev: dict[str, Any] = json.loads(s)
                except json.JSONDecodeError:
                    continue
                kind = ev.get("type")
                if kind == "final" and ev.get("text"):
                    self._on_final(str(ev["text"]))
                elif kind == "interim" and ev.get("text") and self._on_interim:
                    self._on_interim(str(ev["text"]))
                elif kind == "error" and ev.get("message") and self._on_error:
                    self._on_error(str(ev["message"]))
        finally:
            self._running = False

    def stop(self) -> None:
        self._running = False
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:  # noqa: BLE001
                pass
            self._proc = None


class MoonshineVoiceRecognizer:
    """Local streaming speech-to-text using Moonshine SMALL_STREAMING (non-Whisper).

    Runs fully offline on CPU with live partial + final utterance streaming and keyterm biasing.
    """

    _DEFAULT_KEYTERMS: tuple[str, ...] = (
        "Chrome",
        "Google",
        "GitHub",
        "YouTube",
        "OpenSkydive",
        "Edge",
        "VS Code",
        "Spotify",
        "Settings",
        "Terminal",
        "Notepad",
        "Calculator",
        "Explorer",
        "Downloads",
        "Documents",
        "Desktop",
    )

    def __init__(
        self,
        *,
        on_final: Callable[[str], None],
        on_interim: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> None:
        self._on_final = on_final
        self._on_interim = on_interim
        self._on_error = on_error
        self._on_progress = on_progress
        self._mic: Any = None
        self._running = False
        self._lock = threading.Lock()
        self._last_pct = -1

    @staticmethod
    def is_available() -> bool:
        try:
            # Import MicTranscriber + sounddevice + numpy eagerly on the main thread
            # before stdin blocking begins, avoiding the Windows CRT/loader pipe stall.
            import numpy  # noqa: F401
            import sounddevice  # noqa: F401
            from moonshine_voice import MicTranscriber, ModelArch  # noqa: F401
        except ImportError:
            return False
        return True

    @property
    def is_running(self) -> bool:
        return self._running

    def _resolve_arch(self) -> Any:
        import os
        from moonshine_voice import ModelArch

        choice = os.environ.get("OPENSKYDIVE_VOICE_MODEL", "small").strip().lower()
        if choice == "tiny":
            return ModelArch.TINY_STREAMING
        if choice == "medium":
            return ModelArch.MEDIUM_STREAMING
        return ModelArch.SMALL_STREAMING

    def _report_progress(self, fraction: float, filename: str = "") -> None:
        if self._on_progress is None:
            return
        pct = max(0, min(100, int(round(float(fraction) * 100))))
        if pct != self._last_pct and (pct % 5 == 0 or pct in (1, 100)):
            self._last_pct = pct
            label = f" ({filename})" if filename else ""
            self._on_progress(f"Downloading voice model{label}... {pct}%")

    def _build(self) -> Any:
        from moonshine_voice import MicTranscriber

        arch = self._resolve_arch()
        mic = (
            MicTranscriber()
            .language("en")
            .model_arch(arch)
            .update_interval(0.25)
            .on_progress(self._report_progress)
        )
        if self._on_interim is not None:
            interim = self._on_interim
            mic.on_text(lambda text: interim(text) if text else None)
        mic.on_line(self._handle_line)
        mic.on_error(self._handle_error)
        self._last_pct = -1
        mic.load()
        try:
            mic.set_keyterms(list(self._DEFAULT_KEYTERMS))
        except Exception:  # noqa: BLE001
            pass
        return mic

    def _handle_line(self, line: Any) -> None:
        text = str(getattr(line, "text", "") or "").strip()
        if text:
            self._on_final(text)

    def _handle_error(self, exc: BaseException) -> None:
        if self._on_error:
            self._on_error(f"Microphone error: {exc}")

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            try:
                if self._mic is None:
                    self._mic = self._build()
                self._mic.start()
            except Exception as exc:  # noqa: BLE001
                self._mic = None
                if self._on_error:
                    self._on_error(f"Could not start local voice input: {exc}")
                return
            self._running = True

    def stop(self) -> None:
        with self._lock:
            self._running = False
            if self._mic is not None:
                try:
                    self._mic.stop()
                except Exception:  # noqa: BLE001
                    pass


def create_voice_recognizer(
    *,
    on_final: Callable[[str], None],
    on_interim: Callable[[str], None] | None = None,
    on_error: Callable[[str], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> MoonshineVoiceRecognizer | WindowsVoiceRecognizer:
    """Prefer the local Moonshine model; fall back to Windows System.Speech."""
    if MoonshineVoiceRecognizer.is_available():
        return MoonshineVoiceRecognizer(
            on_final=on_final,
            on_interim=on_interim,
            on_error=on_error,
            on_progress=on_progress,
        )
    return WindowsVoiceRecognizer(
        on_final=on_final, on_interim=on_interim, on_error=on_error
    )
