"""Streaming line-oriented Action, Accessibility, and Vector/Ink Overlay DSL.

Faithfully implements the command grammar reverse-engineered from OpenAI Skydive
(`DesktopControl`), extended with optional `agent-desktop` semantic ref commands
for zero-pointer-hijack background execution.

Design guarantees:
  - Every command sits on a single line so `StreamingCommandFeed` can emit and
    execute line N the millisecond its trailing `\\n` arrives from the model.
  - Strict validation of finite numbers, positive dimensions, color formats
    (named, #RRGGBB, #RRGGBBAA), and hold-state invariants.
  - Round-trip `to_dsl()` serialization on every AST node for audit logs & replay.
"""

from __future__ import annotations

import math
import re
import shlex
from dataclasses import dataclass
from typing import TypeAlias

from openskydive.types import MouseButton

NAMED_COLORS: frozenset[str] = frozenset(
    {
        "red",
        "green",
        "blue",
        "yellow",
        "orange",
        "purple",
        "cyan",
        "magenta",
        "white",
        "black",
        "gray",
        "grey",
        "amber",
        "pink",
        "teal",
        "lime",
    }
)

HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
QUALIFIED_REF_RE = re.compile(r"^@[A-Za-z0-9_-]+:[A-Za-z0-9_-]+$")

CANONICAL_MODIFIERS: dict[str, str] = {
    "cmd": "meta",
    "command": "meta",
    "super": "meta",
    "win": "meta",
    "meta": "meta",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "opt": "alt",
    "option": "alt",
    "shift": "shift",
}


class DSLParseError(ValueError):
    """Raised when a DSL line violates syntax or geometric invariants."""

    def __init__(self, message: str, *, line: str = "", line_no: int | None = None) -> None:
        prefix = f"Line {line_no}: " if line_no is not None else ""
        super().__init__(f"{prefix}{message}")
        self.raw_line = line
        self.line_no = line_no


def validate_color(token: str) -> str:
    """Validate color name, #RRGGBB, or #RRGGBBAA."""
    low = token.lower()
    if low in ("none", "transparent", "clear"):
        return "#00000000"
    if low in NAMED_COLORS:
        return low
    if HEX_COLOR_RE.match(token):
        return low
    raise DSLParseError(
        f"Invalid color {token!r}: COLOR must be a color name, #RRGGBB, or #RRGGBBAA"
    )


def _parse_finite_float(raw: str, label: str = "number") -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise DSLParseError(f"Invalid {label}: {raw!r}") from exc
    if not math.isfinite(val):
        raise DSLParseError(f"{label} must be finite, got {raw!r}")
    return val


def _parse_positive_float(raw: str, label: str = "value") -> float:
    val = _parse_finite_float(raw, label)
    if val <= 0:
        raise DSLParseError(f"{label} must be a positive finite number, got {raw!r}")
    return val


def _parse_nonneg_float(raw: str, label: str = "value") -> float:
    val = _parse_finite_float(raw, label)
    if val < 0:
        raise DSLParseError(f"{label} must be nonnegative, got {raw!r}")
    return val


def _parse_int(raw: str, label: str = "integer") -> int:
    if not re.match(r"^[+-]?\d+$", raw.strip()):
        raise DSLParseError(f"Expected integer for {label}, got {raw!r}")
    return int(raw.strip())


def _parse_button(raw: str) -> MouseButton:
    low = raw.lower()
    try:
        return MouseButton(low)
    except ValueError as exc:
        raise DSLParseError(
            f"Choose left, right, or middle for a mouse button (got {raw!r})"
        ) from exc


# ---------------------------------------------------------------------------
# AST Nodes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MoveCommand:
    """`move X,Y [SPEED]` (absolute picture coords or `+dx,-dy` relative offset)."""

    x: float
    y: float
    relative: bool = False
    speed_pts_per_sec: float | None = None

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        if self.relative:
            coords = f"{self.x:+g},{self.y:+g}"
        else:
            coords = f"{self.x:g},{self.y:g}"
        if self.speed_pts_per_sec is not None:
            return f"move {coords} {self.speed_pts_per_sec:g}"
        return f"move {coords}"


@dataclass(frozen=True, slots=True)
class ClickCommand:
    """`click [left|right|middle] [count]` at current pointer or optional `X,Y`."""

    button: MouseButton = MouseButton.LEFT
    count: int = 1
    x: float | None = None
    y: float | None = None

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        parts = ["click"]
        if self.x is not None and self.y is not None:
            parts.append(f"{self.x:g},{self.y:g}")
        if self.button != MouseButton.LEFT or self.count != 1:
            parts.append(self.button.value)
        if self.count != 1:
            parts.append(str(self.count))
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class MouseHoldCommand:
    """`mouse_button_hold [left|right|middle]`."""

    button: MouseButton = MouseButton.LEFT

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"mouse_button_hold {self.button.value}"


@dataclass(frozen=True, slots=True)
class MouseReleaseCommand:
    """`mouse_button_release [left|right|middle]`."""

    button: MouseButton = MouseButton.LEFT

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"mouse_button_release {self.button.value}"


@dataclass(frozen=True, slots=True)
class ScrollCommand:
    """`scroll DY` or `scroll DY,DX` (integer pixels)."""

    dy: int
    dx: int = 0

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"scroll {self.dy},{self.dx}" if self.dx != 0 else f"scroll {self.dy}"


@dataclass(frozen=True, slots=True)
class TextCommand:
    """`text <literal UTF-8 characters>`."""

    text: str

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"text {self.text}"


@dataclass(frozen=True, slots=True)
class HotkeyCommand:
    """`hotkey <mod+key>` (e.g., `hotkey ctrl+l`, `hotkey meta+shift+p`)."""

    modifiers: tuple[str, ...]
    key: str

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        chord = "+".join((*self.modifiers, self.key))
        return f"hotkey {chord}"


@dataclass(frozen=True, slots=True)
class ReleaseCommand:
    """`release` — clears all held keys, modifiers, and mouse buttons."""

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return "release"


@dataclass(frozen=True, slots=True)
class OpenCommand:
    """`open APP_OR_URL` — launch an application, folder, or http/https URL directly."""

    target: str

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"open {self.target}"


@dataclass(frozen=True, slots=True)
class WaitCommand:
    """`wait SECONDS` (duration) or `wait @TIMESTAMP` (monotonic reference clock)."""

    seconds: float
    is_absolute_monotonic: bool = False

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        prefix = "@" if self.is_absolute_monotonic else ""
        return f"wait {prefix}{self.seconds:g}"


@dataclass(frozen=True, slots=True)
class ConfirmCommand:
    """`confirm` or `confirm cancel`."""

    cancel: bool = False

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return "confirm cancel" if self.cancel else "confirm"


@dataclass(frozen=True, slots=True)
class PeekDisplayCommand:
    """`peek DISPLAY_ID` — switch PiP active observation display without moving cursor."""

    display_id: int

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"peek {self.display_id}"


# --- Hybrid Accessibility Semantic Commands (`agent-desktop` integration) ---


@dataclass(frozen=True, slots=True)
class AxClickCommand:
    """`ax_click @snapshot:ref` — headless semantic click without pointer movement."""

    ref: str

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"ax_click {self.ref}"


@dataclass(frozen=True, slots=True)
class AxFocusCommand:
    """`ax_focus @snapshot:ref`."""

    ref: str

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"ax_focus {self.ref}"


@dataclass(frozen=True, slots=True)
class AxSetValueCommand:
    """`ax_set_value @snapshot:ref : VALUE` — headless text insertion."""

    ref: str
    value: str

    @property
    def is_mutating(self) -> bool:
        return True

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"ax_set_value {self.ref} : {self.value}"


# --- Vector & Ink Overlay Commands (Allowed in ALL modes, including Guide) ---


@dataclass(frozen=True, slots=True)
class CircleShape:
    """`circle CX,CY,R [COLOR] [fill COLOR] [stroke COLOR] [width N] [id NAME]`."""

    cx: float
    cy: float
    radius: float
    stroke_color: str = "#3b82f6"
    fill_color: str | None = None
    width: float = 3.0
    shape_id: str | None = None

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return True

    def to_dsl(self) -> str:
        parts = [f"circle {self.cx:g},{self.cy:g},{self.radius:g}"]
        if self.fill_color:
            parts.append(f"fill {self.fill_color}")
        parts.append(f"stroke {self.stroke_color}")
        parts.append(f"width {self.width:g}")
        if self.shape_id:
            parts.append(f"id {self.shape_id}")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class ArcShape:
    """`arc CX,CY,R,START_DEG,END_DEG [COLOR] [stroke COLOR] [width N] [id NAME]`."""

    cx: float
    cy: float
    radius: float
    start_deg: float
    end_deg: float
    stroke_color: str = "#3b82f6"
    width: float = 3.0
    shape_id: str | None = None

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return True

    def to_dsl(self) -> str:
        parts = [
            f"arc {self.cx:g},{self.cy:g},{self.radius:g},{self.start_deg:g},{self.end_deg:g}",
            f"stroke {self.stroke_color}",
            f"width {self.width:g}",
        ]
        if self.shape_id:
            parts.append(f"id {self.shape_id}")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class LineShape:
    """`line X1,Y1,X2,Y2 [COLOR] [stroke COLOR] [width N] [arrow] [id NAME]`."""

    x1: float
    y1: float
    x2: float
    y2: float
    stroke_color: str = "#3b82f6"
    width: float = 3.0
    arrow: bool = False
    shape_id: str | None = None

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return True

    def to_dsl(self) -> str:
        verb = "arrow" if self.arrow else "line"
        parts = [
            f"{verb} {self.x1:g},{self.y1:g},{self.x2:g},{self.y2:g}",
            f"stroke {self.stroke_color}",
            f"width {self.width:g}",
        ]
        if self.shape_id:
            parts.append(f"id {self.shape_id}")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class PolylineShape:
    """`polyline X1,Y1 X2,Y2 ... [COLOR] [stroke COLOR] [width N] [id NAME]`."""

    points: tuple[tuple[float, float], ...]
    stroke_color: str = "#3b82f6"
    width: float = 3.0
    shape_id: str | None = None

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return True

    def to_dsl(self) -> str:
        pts = " ".join(f"{x:g},{y:g}" for x, y in self.points)
        parts = [f"polyline {pts}", f"stroke {self.stroke_color}", f"width {self.width:g}"]
        if self.shape_id:
            parts.append(f"id {self.shape_id}")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class PlatterShape:
    """`platter X1,Y1,X2,Y2 [tint COLOR] [radius N] [id NAME]`."""

    x1: float
    y1: float
    x2: float
    y2: float
    tint_color: str = "#3b82f640"
    radius: float = 8.0
    shape_id: str | None = None

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return True

    def to_dsl(self) -> str:
        parts = [
            f"platter {self.x1:g},{self.y1:g},{self.x2:g},{self.y2:g}",
            f"tint {self.tint_color}",
            f"radius {self.radius:g}",
        ]
        if self.shape_id:
            parts.append(f"id {self.shape_id}")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class LabelShape:
    """`label X,Y [COLOR] [size N] [emphasized] [id NAME] : TEXT`."""

    x: float
    y: float
    text: str
    color: str = "#3b82f6"
    size: float = 15.0
    emphasized: bool = False
    shape_id: str | None = None

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return True

    def to_dsl(self) -> str:
        parts = [f"label {self.x:g},{self.y:g}", self.color, f"size {self.size:g}"]
        if self.emphasized:
            parts.append("emphasized")
        if self.shape_id:
            parts.append(f"id {self.shape_id}")
        return " ".join(parts) + f" : {self.text}"


@dataclass(frozen=True, slots=True)
class ClearAnnotationsCommand:
    """`clear` — removes all desktop shapes, labels, and ink."""

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return True

    def to_dsl(self) -> str:
        return "clear"


@dataclass(frozen=True, slots=True)
class DoneCommand:
    """`done [SUMMARY]` — signals the multi-turn loop that the user's goal is complete."""

    summary: str = ""

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"done {self.summary}".strip()


@dataclass(frozen=True, slots=True)
class FailCommand:
    """`fail [REASON]` — signals the multi-turn loop that the goal cannot be completed."""

    reason: str = ""

    @property
    def is_mutating(self) -> bool:
        return False

    @property
    def is_overlay_only(self) -> bool:
        return False

    def to_dsl(self) -> str:
        return f"fail {self.reason}".strip()


OverlayShape: TypeAlias = (
    CircleShape | ArcShape | LineShape | PolylineShape | PlatterShape | LabelShape
)

DSLCommand: TypeAlias = (
    MoveCommand
    | ClickCommand
    | MouseHoldCommand
    | MouseReleaseCommand
    | ScrollCommand
    | TextCommand
    | HotkeyCommand
    | ReleaseCommand
    | OpenCommand
    | WaitCommand
    | ConfirmCommand
    | PeekDisplayCommand
    | AxClickCommand
    | AxFocusCommand
    | AxSetValueCommand
    | CircleShape
    | ArcShape
    | LineShape
    | PolylineShape
    | PlatterShape
    | LabelShape
    | ClearAnnotationsCommand
    | DoneCommand
    | FailCommand
)


# ---------------------------------------------------------------------------
# Parser Helpers
# ---------------------------------------------------------------------------


def _parse_style_kv(
    tokens: list[str],
    *,
    allow_fill: bool = False,
    allow_tint: bool = False,
    allow_radius: bool = False,
) -> dict[str, str | float | None]:
    out: dict[str, str | float | None] = {
        "stroke": "#3b82f6",
        "fill": None,
        "tint": "#3b82f640",
        "width": 3.0,
        "radius": 8.0,
        "id": None,
    }
    i = 0
    used_positional_color = False
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low == "stroke":
            if i + 1 >= len(tokens):
                raise DSLParseError("Missing COLOR after 'stroke'")
            out["stroke"] = validate_color(tokens[i + 1])
            i += 2
        elif low == "fill" and allow_fill:
            if i + 1 >= len(tokens):
                raise DSLParseError("Missing COLOR after 'fill'")
            out["fill"] = validate_color(tokens[i + 1])
            i += 2
        elif low == "tint" and allow_tint:
            if i + 1 >= len(tokens):
                raise DSLParseError("Missing COLOR after 'tint'")
            out["tint"] = validate_color(tokens[i + 1])
            i += 2
        elif low == "width":
            if i + 1 >= len(tokens):
                raise DSLParseError("Missing number after 'width'")
            out["width"] = _parse_positive_float(tokens[i + 1], "stroke width")
            i += 2
        elif low == "radius" and allow_radius:
            if i + 1 >= len(tokens):
                raise DSLParseError("Missing number after 'radius'")
            out["radius"] = _parse_nonneg_float(tokens[i + 1], "platter radius")
            i += 2
        elif low == "id":
            if i + 1 >= len(tokens):
                raise DSLParseError("Missing identifier after 'id'")
            ident = tokens[i + 1]
            if not re.match(r"^[A-Za-z0-9_.-]{1,64}$", ident):
                raise DSLParseError(f"Invalid shape id {ident!r}")
            out["id"] = ident
            i += 2
        elif not used_positional_color:
            col = validate_color(tok)
            if allow_tint:
                out["tint"] = col
            else:
                out["stroke"] = col
            used_positional_color = True
            i += 1
        else:
            raise DSLParseError(f"Unexpected drawing argument: {tok!r}")
    return out


def _validate_ref(token: str) -> str:
    if not QUALIFIED_REF_RE.match(token):
        raise DSLParseError(
            f"Invalid accessibility ref {token!r}: expected snapshot-qualified '@snapshot:ref'"
        )
    return token


def parse_dsl_line(raw_line: str, *, line_no: int | None = None) -> DSLCommand | None:
    """Parse a single DSL line into an immutable AST node, or None for comments/blanks."""
    if "\r" in raw_line or "\n" in raw_line:
        raise DSLParseError("Invalid line break inside a single command", line=raw_line, line_no=line_no)

    stripped = raw_line.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith("//") or stripped.startswith("```"):
        return None
    if stripped.startswith("```"):
        return None

    try:
        return _dispatch_parse(raw_line, stripped)
    except DSLParseError as exc:
        if exc.line_no is None and line_no is not None:
            raise DSLParseError(str(exc), line=raw_line, line_no=line_no) from exc
        raise


def _dispatch_parse(raw_line: str, stripped: str) -> DSLCommand:
    # Commands with literal free-form payload (`text ...`, `label ... : TEXT`, `ax_set_value ... : VALUE`)
    head_match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\s+(.*))?$", stripped)
    if not head_match:
        raise DSLParseError(f"Invalid Skydive command: {stripped!r}", line=raw_line)

    verb = head_match.group(1).lower()
    rest_stripped = head_match.group(2) or ""

    if verb == "text":
        # Preserve exact literal characters after `text ` in raw_line (after leading indent)
        lstrip_raw = raw_line.lstrip()
        if len(lstrip_raw) <= 5 or lstrip_raw[4] != " ":
            raise DSLParseError("text command requires a space followed by literal text")
        payload = lstrip_raw[5:]
        if not payload:
            raise DSLParseError("text command payload cannot be empty")
        if len(payload.encode("utf-8")) > 8192:
            raise DSLParseError("Oversized text command (> 8192 UTF-8 bytes)")
        return TextCommand(text=payload)

    if verb == "release":
        if rest_stripped:
            raise DSLParseError("release takes no arguments and clears all holds")
        return ReleaseCommand()

    if verb == "clear":
        if rest_stripped:
            raise DSLParseError("clear takes no arguments")
        return ClearAnnotationsCommand()

    if verb == "done":
        return DoneCommand(summary=rest_stripped.strip())

    if verb == "fail":
        return FailCommand(reason=rest_stripped.strip())

    if verb == "label":
        if ":" not in rest_stripped:
            raise DSLParseError("label syntax requires ': TEXT' delimiter")
        left_part, label_text = rest_stripped.split(":", 1)
        label_text = label_text.strip()
        if not label_text:
            raise DSLParseError("Invalid text label: label text cannot be empty")
        tokens = shlex.split(left_part)
        if not tokens or "," not in tokens[0]:
            raise DSLParseError("label requires X,Y coordinates first")
        xy = tokens[0].split(",")
        if len(xy) != 2:
            raise DSLParseError("label requires exact X,Y coordinates")
        lx = _parse_finite_float(xy[0], "label X")
        ly = _parse_finite_float(xy[1], "label Y")
        color = "#3b82f6"
        size = 15.0
        emphasized = False
        shape_id: str | None = None
        used_color = False
        i = 1
        while i < len(tokens):
            t = tokens[i]
            tl = t.lower()
            if tl == "size":
                if i + 1 >= len(tokens):
                    raise DSLParseError("Missing number after 'size'")
                size = _parse_positive_float(tokens[i + 1], "font size")
                i += 2
            elif tl == "emphasized":
                emphasized = True
                i += 1
            elif tl == "id":
                if i + 1 >= len(tokens):
                    raise DSLParseError("Missing identifier after 'id'")
                shape_id = tokens[i + 1]
                i += 2
            elif not used_color:
                color = validate_color(t)
                used_color = True
                i += 1
            else:
                raise DSLParseError(f"Unexpected label option: {t!r}")
        return LabelShape(
            x=lx,
            y=ly,
            text=label_text,
            color=color,
            size=size,
            emphasized=emphasized,
            shape_id=shape_id,
        )

    if verb == "ax_set_value":
        m_ax = re.match(r"^(\S+)\s*:(.*)$", rest_stripped)
        if not m_ax:
            raise DSLParseError("ax_set_value requires '@snapshot:ref : VALUE'")
        ref = _validate_ref(m_ax.group(1).strip())
        val_part = m_ax.group(2)
        val = val_part[1:] if val_part.startswith(" ") else val_part
        return AxSetValueCommand(ref=ref, value=val)

    # Tokenized commands
    try:
        tokens = shlex.split(rest_stripped) if rest_stripped else []
    except ValueError as exc:
        raise DSLParseError(f"Malformed command quoting: {exc}") from exc

    if verb == "move":
        if len(tokens) not in (1, 2):
            raise DSLParseError("Use move X,Y [SPEED]")
        xy = tokens[0].split(",")
        if len(xy) != 2:
            raise DSLParseError("Use move X,Y with two finite coordinates")
        raw_x, raw_y = xy[0].strip(), xy[1].strip()
        rel_x = raw_x.startswith(("+", "-"))
        rel_y = raw_y.startswith(("+", "-"))
        if rel_x != rel_y:
            raise DSLParseError(
                "Both X and Y in move must either be absolute or signed relative (+dx,-dy)"
            )
        mx = _parse_finite_float(raw_x, "X")
        my = _parse_finite_float(raw_y, "Y")
        if not rel_x and (mx < 0 or my < 0):
            raise DSLParseError("Absolute mouse coordinates must be non-negative")
        speed = _parse_positive_float(tokens[1], "SPEED") if len(tokens) == 2 else None
        return MoveCommand(x=mx, y=my, relative=rel_x, speed_pts_per_sec=speed)

    if verb in ("click", "double_click", "triple_click", "right_click"):
        default_btn = MouseButton.RIGHT if verb == "right_click" else MouseButton.LEFT
        default_cnt = 2 if verb == "double_click" else (3 if verb == "triple_click" else 1)
        cx: float | None = None
        cy: float | None = None
        btn = default_btn
        cnt = default_cnt
        idx = 0
        if idx < len(tokens) and "," in tokens[idx]:
            xy = tokens[idx].split(",")
            if len(xy) != 2:
                raise DSLParseError("Click coordinates must be X,Y")
            cx = _parse_nonneg_float(xy[0], "click X")
            cy = _parse_nonneg_float(xy[1], "click Y")
            idx += 1
        if idx < len(tokens) and not tokens[idx].isdigit():
            btn = _parse_button(tokens[idx])
            idx += 1
        if idx < len(tokens):
            cnt = _parse_int(tokens[idx], "click count")
            if not (1 <= cnt <= 3):
                raise DSLParseError("Click count must be between 1 and 3")
            idx += 1
        if idx != len(tokens):
            raise DSLParseError(f"Unexpected arguments to {verb}: {tokens[idx:]}")
        return ClickCommand(button=btn, count=cnt, x=cx, y=cy)

    if verb == "mouse_button_hold":
        if len(tokens) > 1:
            raise DSLParseError("Use mouse_button_hold [left|right|middle]")
        btn = _parse_button(tokens[0]) if tokens else MouseButton.LEFT
        return MouseHoldCommand(button=btn)

    if verb == "mouse_button_release":
        if len(tokens) > 1:
            raise DSLParseError("Use mouse_button_release [left|right|middle]")
        btn = _parse_button(tokens[0]) if tokens else MouseButton.LEFT
        return MouseReleaseCommand(button=btn)

    if verb == "scroll":
        if len(tokens) != 1:
            raise DSLParseError("Use scroll DY or scroll DY,DX with integer pixels")
        parts = tokens[0].split(",")
        if len(parts) not in (1, 2):
            raise DSLParseError("Use scroll DY or scroll DY,DX with integer pixels")
        dy = _parse_int(parts[0], "scroll DY")
        dx = _parse_int(parts[1], "scroll DX") if len(parts) == 2 else 0
        return ScrollCommand(dy=dy, dx=dx)

    if verb in ("hotkey", "press"):
        if len(tokens) != 1:
            raise DSLParseError("Use hotkey MOD+KEY (single chord token)")
        parts = [p.strip().lower() for p in tokens[0].split("+") if p.strip()]
        if not parts:
            raise DSLParseError("Empty hotkey chord")
        mods: list[str] = []
        for mod_tok in parts[:-1]:
            if mod_tok not in CANONICAL_MODIFIERS:
                raise DSLParseError(f"Unsupported hotkey modifier: {mod_tok!r}")
            canon = CANONICAL_MODIFIERS[mod_tok]
            if canon not in mods:
                mods.append(canon)
        key = CANONICAL_MODIFIERS.get(parts[-1], parts[-1])
        return HotkeyCommand(modifiers=tuple(mods), key=key)

    if verb == "open":
        target = " ".join(tokens).strip()
        if not target:
            raise DSLParseError("Use open APP_OR_URL")
        if any(ch in target for ch in ("|", "&", ";", "$", "`", "\n", "\r")):
            raise DSLParseError("Unsafe characters in open target")
        return OpenCommand(target=target)

    if verb == "wait":
        if not tokens:
            return WaitCommand(seconds=0.5, is_absolute_monotonic=False)
        if len(tokens) != 1:
            raise DSLParseError("Use wait SECONDS or wait @TIMESTAMP")
        arg = tokens[0]
        is_abs = arg.startswith("@")
        num_str = arg[1:] if is_abs else arg
        if not is_abs and num_str.lower().endswith("ms"):
            ms_val = _parse_nonneg_float(num_str[:-2], "wait duration ms")
            sec = ms_val / 1000.0
        else:
            sec = _parse_nonneg_float(num_str, "wait timestamp")
        if not is_abs and sec > 60.0:
            raise DSLParseError("The wait duration is too large (max 60s)")
        return WaitCommand(seconds=sec, is_absolute_monotonic=is_abs)

    if verb == "confirm":
        if not tokens:
            return ConfirmCommand(cancel=False)
        if len(tokens) == 1 and tokens[0].lower() == "cancel":
            return ConfirmCommand(cancel=True)
        raise DSLParseError("Use confirm or confirm cancel")

    if verb == "peek":
        if len(tokens) != 1:
            raise DSLParseError("Use peek DISPLAY_ID")
        disp_id = _parse_int(tokens[0], "DISPLAY_ID")
        if disp_id < 0:
            raise DSLParseError("DISPLAY_ID must be non-negative")
        return PeekDisplayCommand(display_id=disp_id)

    if verb == "ax_click":
        if len(tokens) != 1:
            raise DSLParseError("Use ax_click @snapshot:ref")
        return AxClickCommand(ref=_validate_ref(tokens[0]))

    if verb == "ax_focus":
        if len(tokens) != 1:
            raise DSLParseError("Use ax_focus @snapshot:ref")
        return AxFocusCommand(ref=_validate_ref(tokens[0]))

    # Vector / Ink Overlay primitives
    if verb == "circle":
        if not tokens:
            raise DSLParseError("circle requires CX,CY,R")
        geom = tokens[0].split(",")
        if len(geom) != 3:
            raise DSLParseError("circle requires CX,CY,R")
        cx = _parse_nonneg_float(geom[0], "circle CX")
        cy = _parse_nonneg_float(geom[1], "circle CY")
        r = _parse_positive_float(geom[2], "circle radius")
        kv = _parse_style_kv(tokens[1:], allow_fill=True)
        return CircleShape(
            cx=cx,
            cy=cy,
            radius=r,
            stroke_color=str(kv["stroke"]),
            fill_color=str(kv["fill"]) if kv["fill"] is not None else None,
            width=float(kv["width"] or 3.0),
            shape_id=str(kv["id"]) if kv["id"] is not None else None,
        )

    if verb == "arc":
        if not tokens:
            raise DSLParseError("arc requires CX,CY,R,START,END")
        geom = tokens[0].split(",")
        if len(geom) != 5:
            raise DSLParseError("arc requires CX,CY,R,START,END")
        cx = _parse_nonneg_float(geom[0], "arc CX")
        cy = _parse_nonneg_float(geom[1], "arc CY")
        r = _parse_positive_float(geom[2], "arc radius")
        start_d = _parse_finite_float(geom[3], "arc START")
        end_d = _parse_finite_float(geom[4], "arc END")
        kv = _parse_style_kv(tokens[1:])
        return ArcShape(
            cx=cx,
            cy=cy,
            radius=r,
            start_deg=start_d,
            end_deg=end_d,
            stroke_color=str(kv["stroke"]),
            width=float(kv["width"] or 3.0),
            shape_id=str(kv["id"]) if kv["id"] is not None else None,
        )

    if verb in ("line", "arrow"):
        if not tokens:
            raise DSLParseError(f"{verb} requires X1,Y1,X2,Y2")
        geom = tokens[0].split(",")
        if len(geom) != 4:
            raise DSLParseError(f"{verb} requires X1,Y1,X2,Y2")
        x1 = _parse_nonneg_float(geom[0], "X1")
        y1 = _parse_nonneg_float(geom[1], "Y1")
        x2 = _parse_nonneg_float(geom[2], "X2")
        y2 = _parse_nonneg_float(geom[3], "Y2")
        if x1 == x2 and y1 == y2:
            raise DSLParseError(f"{verb} requires two different endpoints")
        kv = _parse_style_kv(tokens[1:])
        return LineShape(
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            stroke_color=str(kv["stroke"]),
            width=float(kv["width"] or 3.0),
            arrow=(verb == "arrow"),
            shape_id=str(kv["id"]) if kv["id"] is not None else None,
        )

    if verb == "polyline":
        pts: list[tuple[float, float]] = []
        idx = 0
        while idx < len(tokens) and "," in tokens[idx]:
            xy = tokens[idx].split(",")
            if len(xy) != 2:
                raise DSLParseError(f"Invalid polyline point: {tokens[idx]!r}")
            pts.append((_parse_nonneg_float(xy[0], "X"), _parse_nonneg_float(xy[1], "Y")))
            idx += 1
        if len(pts) < 2 or len(set(pts)) < 2:
            raise DSLParseError("Invalid Skydive polyline: requires at least two different points")
        kv = _parse_style_kv(tokens[idx:])
        return PolylineShape(
            points=tuple(pts),
            stroke_color=str(kv["stroke"]),
            width=float(kv["width"] or 3.0),
            shape_id=str(kv["id"]) if kv["id"] is not None else None,
        )

    if verb in ("platter", "rect"):
        if not tokens:
            raise DSLParseError(f"{verb} requires X1,Y1,X2,Y2")
        geom = tokens[0].split(",")
        if len(geom) != 4:
            raise DSLParseError(f"{verb} requires X1,Y1,X2,Y2")
        x1 = _parse_nonneg_float(geom[0], "X1")
        y1 = _parse_nonneg_float(geom[1], "Y1")
        x2 = _parse_nonneg_float(geom[2], "X2")
        y2 = _parse_nonneg_float(geom[3], "Y2")
        if x2 <= x1 or y2 <= y1:
            raise DSLParseError(
                "platter requires nonempty top-left to bottom-right bounds (X2 > X1 and Y2 > Y1)"
            )
        kv = _parse_style_kv(tokens[1:], allow_tint=True, allow_radius=True)
        return PlatterShape(
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            tint_color=str(kv["tint"]),
            radius=float(kv["radius"] if kv["radius"] is not None else 8.0),
            shape_id=str(kv["id"]) if kv["id"] is not None else None,
        )

    raise DSLParseError(f"Unsupported Skydive command: {verb!r}")


def parse_dsl_program(source: str) -> list[DSLCommand]:
    """Parse a multi-line DSL program completely, failing closed on any invalid line."""
    commands: list[DSLCommand] = []
    for idx, line in enumerate(source.splitlines(), start=1):
        cmd = parse_dsl_line(line, line_no=idx)
        if cmd is not None:
            commands.append(cmd)
    return commands


class StreamingCommandFeed:
    """Incremental LLM token stream parser.

    Buffers partial UTF-8 text deltas from an SSE/WebSocket model stream and
    emits validated `DSLCommand` instances the instant each newline arrives.
    """

    def __init__(self) -> None:
        self._buffer: str = ""
        self._line_no: int = 0

    def push_delta(self, chunk: str) -> list[DSLCommand]:
        if not chunk:
            return []
        self._buffer += chunk
        emitted: list[DSLCommand] = []
        while "\n" in self._buffer:
            raw_line, self._buffer = self._buffer.split("\n", 1)
            raw_line = raw_line.rstrip("\r")
            self._line_no += 1
            cmd = parse_dsl_line(raw_line, line_no=self._line_no)
            if cmd is not None:
                emitted.append(cmd)
        return emitted

    def finish(self) -> list[DSLCommand]:
        """Flush any trailing unterminated final line when the model stream closes."""
        tail = self._buffer.rstrip("\r")
        self._buffer = ""
        if not tail.strip():
            return []
        self._line_no += 1
        cmd = parse_dsl_line(tail, line_no=self._line_no)
        return [cmd] if cmd is not None else []
