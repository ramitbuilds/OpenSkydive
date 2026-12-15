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
