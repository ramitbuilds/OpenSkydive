"""Tier-0 (<1 ms, 0 tokens, 0 network) deterministic local command compiler.

Compiles unambiguous short voice/text phrases directly into OpenSkydive DSL AST
nodes while routing them through the exact same host `SafetyGate`, mode rules,
and `HumanPriorityMonitor` as model-generated commands.
"""

from __future__ import annotations

import re
import sys

from openskydive.dsl import (
    ClearAnnotationsCommand,
    ClickCommand,
    DSLCommand,
    DSLParseError,
    HotkeyCommand,
    OpenCommand,
    ReleaseCommand,
    ScrollCommand,
    TextCommand,
    WaitCommand,
    parse_dsl_line,
)
from openskydive.types import MouseButton


class InstantCommandCompiler:
    """Stateful Tier-0 local compiler supporting contextual repeats ('again', 'more')."""

    def __init__(self, *, is_macos: bool | None = None) -> None:
        self._primary_mod = (
            "meta" if (sys.platform == "darwin" if is_macos is None else is_macos) else "ctrl"
        )
        self._last_scroll: ScrollCommand | None = None

    def compile(self, raw_prompt: str) -> list[DSLCommand] | None:
        """Return a deterministic command list if `raw_prompt` is an exact Tier-0 phrase, else None."""
        cleaned = raw_prompt.strip()
        if not cleaned:
            return None

        # Check literal "type <text>" before lowercasing so case is preserved
        m_type = re.match(r"^type\s+(.+)$", cleaned, flags=re.I)
        if m_type:
            payload = m_type.group(1)
            if payload:
                return [TextCommand(text=payload)]

        norm = re.sub(r"[.!?]+$", "", cleaned.lower()).strip()
        norm = re.sub(r"\s+", " ", norm)

        # Contextual scroll repeats
        if norm in ("again", "more") and self._last_scroll is not None:
            return [self._last_scroll]
        if norm in ("a little more", "slightly more") and self._last_scroll is not None:
            half_dy = int(self._last_scroll.dy / 2) or self._last_scroll.dy
            half_dx = int(self._last_scroll.dx / 2)
            return [ScrollCommand(dy=half_dy, dx=half_dx)]

        # Scrolls (Win32/Skydive convention: negative dy scrolls down, positive dy scrolls up)
        scroll_table: dict[str, tuple[int, int]] = {
            "scroll down": (-480, 0),
            "scroll down a little": (-180, 0),
            "scroll down a lot": (-1080, 0),
            "scroll up": (480, 0),
            "scroll up a little": (180, 0),
            "scroll up a lot": (1080, 0),
            "scroll left": (0, -360),
            "scroll right": (0, 360),
        }
        if norm in scroll_table:
            dy, dx = scroll_table[norm]
            cmd = ScrollCommand(dy=dy, dx=dx)
            self._last_scroll = cmd
            return [cmd]

        # Direct pointer actions at current cursor
        if norm in ("click", "left click"):
            return [ClickCommand(button=MouseButton.LEFT, count=1)]
        if norm == "double click":
            return [ClickCommand(button=MouseButton.LEFT, count=2)]
        if norm == "triple click":
            return [ClickCommand(button=MouseButton.LEFT, count=3)]
        if norm == "right click":
            return [ClickCommand(button=MouseButton.RIGHT, count=1)]
        if norm == "middle click":
            return [ClickCommand(button=MouseButton.MIDDLE, count=1)]

        # Overlay & hold cleanup
        if norm in ("clear", "clear annotations", "clear drawings", "clear screen"):
            return [ClearAnnotationsCommand()]
        if norm in ("release", "release all", "release keys"):
            return [ReleaseCommand()]

        # Common universal navigation shortcuts
        pm = self._primary_mod
        shortcut_table: dict[str, HotkeyCommand] = {
            "next tab": HotkeyCommand(modifiers=("ctrl",), key="tab"),
            "previous tab": HotkeyCommand(modifiers=("ctrl", "shift"), key="tab"),
            "prev tab": HotkeyCommand(modifiers=("ctrl", "shift"), key="tab"),
            "new tab": HotkeyCommand(modifiers=(pm,), key="t"),
            "open new tab": HotkeyCommand(modifiers=(pm,), key="t"),
            "open a new tab": HotkeyCommand(modifiers=(pm,), key="t"),
            "close tab": HotkeyCommand(modifiers=(pm,), key="w"),
            "reopen tab": HotkeyCommand(modifiers=(pm, "shift"), key="t"),
            "focus address bar": HotkeyCommand(modifiers=(pm,), key="l"),
            "refresh": HotkeyCommand(modifiers=(pm,), key="r"),
            "reload": HotkeyCommand(modifiers=(pm,), key="r"),
            "zoom in": HotkeyCommand(modifiers=(pm,), key="="),
            "zoom out": HotkeyCommand(modifiers=(pm,), key="-"),
            "reset zoom": HotkeyCommand(modifiers=(pm,), key="0"),
            "copy": HotkeyCommand(modifiers=(pm,), key="c"),
            "paste": HotkeyCommand(modifiers=(pm,), key="v"),
            "undo": HotkeyCommand(modifiers=(pm,), key="z"),
            "select all": HotkeyCommand(modifiers=(pm,), key="a"),
            "page down": HotkeyCommand(modifiers=(), key="pagedown"),
            "page up": HotkeyCommand(modifiers=(), key="pageup"),
            "go back": HotkeyCommand(
                modifiers=("meta" if pm == "meta" else "alt",), key="[" if pm == "meta" else "left"
            ),
            "go forward": HotkeyCommand(
                modifiers=("meta" if pm == "meta" else "alt",), key="]" if pm == "meta" else "right"
            ),
        }
        if norm in shortcut_table:
            return [shortcut_table[norm]]

        # Explicit app / browser / folder launch commands (Tier-0)
        if norm in ("open chrome new tab", "open a new tab in chrome", "new chrome tab"):
            return [OpenCommand(target="chrome"), WaitCommand(seconds=0.45), HotkeyCommand(modifiers=(pm,), key="t")]

        known_open_targets = {
            "chrome", "google chrome", "edge", "microsoft edge", "calculator", "calc",
            "notepad", "settings", "explorer", "files", "terminal", "cmd",
            "vscode", "vs code", "code", "spotify",
            "downloads", "desktop", "documents", "pictures", "videos",
        }
        m_open = re.match(r"^(?:open|launch|start)\s+(?:the\s+|my\s+)?(.+)$", norm)
        if m_open:
            raw_target = m_open.group(1).strip()
            if raw_target in known_open_targets or re.match(r"^https?://\S+$", raw_target):
                return [OpenCommand(target=raw_target)]

        # Explicit "press ctrl+shift+p"
        m_press = re.match(r"^(?:press|hotkey)\s+([a-z0-9_+=-]+)$", norm)
        if m_press:
            try:
                parsed = parse_dsl_line(f"hotkey {m_press.group(1)}")
                if parsed is not None:
                    return [parsed]
            except DSLParseError:
                return None

        return None
