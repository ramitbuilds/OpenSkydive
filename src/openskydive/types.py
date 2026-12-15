"""Core immutable domain types for OpenSkydive.

Combines OpenAI Skydive's continuous vision-first streaming primitives (capture NTP
timestamps, monotonic frame sequences, display generations) with vercel-labs/agent-desktop's
fail-closed process-generation-qualified Window and Display Identity guarantees.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ExecutionMode(str, Enum):
    """Four strict execution modes enforced in native host code."""

    DRY_RUN = "dry-run"
    """Plans and visualizes overlays/targets, but injects zero OS input."""

    GUIDE = "guide"
    """Draws vector/ink overlays and explains workflows; refuses all mutating input."""

    BACKGROUND = "background"
    """Executes semantic AX/UIA actions without stealing focus or moving the user's pointer."""

    DRIVE = "drive"
    """Controls real OS mouse and keyboard via SendInput/IOHIDPostEvent with human-priority guards."""


class SafetyOutcome(str, Enum):
    """Transactional safety gate verdict."""

    ALLOW = "allow"
    CONFIRM = "confirm"
    BLOCK = "block"


class MouseButton(str, Enum):
    """Canonical mouse buttons supported by Skydive DSL."""

    LEFT = "left"
    RIGHT = "right"
    MIDDLE = "middle"


class InterruptionScope(str, Enum):
    """Cause of an immediate command-batch cancellation (computer.input.nack)."""

    ESCAPE_DOUBLE_TAP = "escape"
    PHYSICAL_USER_INPUT = "user-input"
    LAUNCHER_STEERING = "steering"
    DISPLAY_GENERATION_CHANGED = "display-change"
    SAFETY_BLOCKED = "safety"
    PERMISSION_DENIED = "permission"


@dataclass(frozen=True, slots=True)
class DisplayIdentity:
    """Durable display identity (agent-desktop Display Identity contract).

    A monitor handle alone is recyclable after hot-plug or resolution change;
    every structural field must match across the Identity Sandwich.
    """

    display_id: int
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    is_primary: bool = False
    name: str = ""

    def contains_point(self, px: float, py: float) -> bool:
        return (
            self.x <= px < (self.x + self.width)
            and self.y <= py < (self.y + self.height)
        )

    def matches_geometry(self, other: DisplayIdentity) -> bool:
        return (
            self.display_id == other.display_id
            and self.x == other.x
            and self.y == other.y
            and self.width == other.width
            and self.height == other.height
            and abs(self.scale - other.scale) < 1e-4
            and self.is_primary == other.is_primary
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "display_id": self.display_id,
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "scale": self.scale,
            "is_primary": self.is_primary,
        }


@dataclass(frozen=True, slots=True)
class WindowIdentity:
    """Process-generation-corroborated window identity.

    Prevents acting on recycled HWNDs / window numbers after window churn.
    """

    handle: int
    pid: int
    process_start_ns: int
    process_name: str
    bundle_or_exe: str
    title: str = ""
    is_elevated_or_secure: bool = False

    def same_occupant(self, other: WindowIdentity) -> bool:
        """Verify window handle still belongs to the exact same process generation."""
        return (
            self.handle == other.handle
            and self.pid == other.pid
            and self.process_start_ns == other.process_start_ns
        )


@dataclass(frozen=True, slots=True)
class ThumbnailRegion:
    """Bounding box of a secondary display thumbnail inside a PiP composite frame."""

    display_id: int
    x: int
    y: int
    width: int
    height: int

    def contains(self, px: float, py: float) -> bool:
        return (
            self.x <= px < (self.x + self.width)
            and self.y <= py < (self.y + self.height)
        )


@dataclass(frozen=True, slots=True)
class FrameObservation:
    """Immutable screen frame observation tied to a monotonic DisplayFrameFence."""

    frame_seq: int
    display_generation: int
    capture_monotonic_sec: float
    capture_ntp_sec: float
    active_display: DisplayIdentity
    image_bytes: bytes
    media_type: str  # e.g., "image/bmp", "image/png", "image/jpeg", "video/h264"
    picture_width: int
    picture_height: int
    cursor_x: int
    cursor_y: int
    foreground_window: WindowIdentity | None = None
    pip_thumbnails: tuple[ThumbnailRegion, ...] = ()
    frame_hash: str = ""

    def picture_to_desktop(self, pic_x: float, pic_y: float) -> tuple[int, int]:
        """Translate picture-pixel coordinates to global desktop coordinates."""
        if self.picture_width <= 0 or self.picture_height <= 0:
            raise ValueError("Invalid picture dimensions")
        # In PiP mode, the main active display occupies [0..active_w, 0..active_h] scaled
        scale_x = self.active_display.width / self.picture_width
        scale_y = self.active_display.height / self.picture_height
        dx = self.active_display.x + round(pic_x * scale_x)
        dy = self.active_display.y + round(pic_y * scale_y)
        return dx, dy


@dataclass(frozen=True, slots=True)
class ActionClockReport:
    """Six-clock latency breakdown for reproducible benchmarking (milliseconds)."""

    cmd_id: str
    observe_ms: float | None = None
    transport_ms: float | None = None
    first_token_ms: float | None = None
    line_ready_ms: float | None = None
    safety_ms: float | None = None
    dispatch_ms: float | None = None

    @property
    def total_ms(self) -> float:
        vals = (
            self.observe_ms,
            self.transport_ms,
            self.first_token_ms,
            self.line_ready_ms,
            self.safety_ms,
            self.dispatch_ms,
        )
        return sum(v for v in vals if v is not None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cmd_id": self.cmd_id,
            "observe_ms": self.observe_ms,
            "transport_ms": self.transport_ms,
            "first_token_ms": self.first_token_ms,
            "line_ready_ms": self.line_ready_ms,
            "safety_ms": self.safety_ms,
            "dispatch_ms": self.dispatch_ms,
            "total_ms": round(self.total_ms, 3),
        }


@dataclass(frozen=True, slots=True)
class CommandReceipt:
    """Execution outcome for a single DSL command."""

    cmd_id: str
    ok: bool
    executed_at_sec: float
    via: str  # "dry-run", "guide-overlay", "win32-sendinput", "agent-desktop-ax", "mock", "blocked"
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "cmd_id": self.cmd_id,
            "ok": self.ok,
            "at": round(self.executed_at_sec, 6),
            "via": self.via,
        }
        if self.error is not None:
            out["error"] = self.error
        if self.details:
            out["details"] = self.details
        return out
