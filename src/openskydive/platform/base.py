"""Cross-platform DesktopPlatform contract and zero-dependency PNG + PiP compositor."""

from __future__ import annotations

import hashlib
import struct
import zlib
from abc import ABC, abstractmethod
from typing import Any

from openskydive.dsl import OverlayShape
from openskydive.types import DisplayIdentity, FrameObservation, MouseButton, WindowIdentity


def encode_rgb24_to_png(rgb_bytes: bytes, width: int, height: int) -> bytes:
    """Encode a packed RGB24 buffer (`width * height * 3` bytes) into a valid RFC 2083 PNG.

    Uses Python's C-accelerated `zlib` and `bytearray` slicing for fast, zero-dependency
    image encoding accepted natively by OpenAI, Anthropic, Gemini, and Ollama vision APIs.
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid PNG dimensions: {width}x{height}")
    stride = width * 3
    if len(rgb_bytes) != stride * height:
        raise ValueError(f"RGB buffer size {len(rgb_bytes)} != {stride * height}")

    # Build scanlines with filter byte 0 (None) prepended to each row
    raw_scanlines = bytearray((stride + 1) * height)
    src_mv = memoryview(rgb_bytes)
    out_pos = 0
    for row in range(height):
        raw_scanlines[out_pos] = 0  # Filter type 0
        row_start = row * stride
        raw_scanlines[out_pos + 1 : out_pos + 1 + stride] = src_mv[row_start : row_start + stride]
        out_pos += stride + 1

    compressed = zlib.compress(bytes(raw_scanlines), level=3)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(data, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit Truecolor RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


def downscale_bgra_to_rgb24(
    bgra: bytes,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> bytearray:
    """Fast nearest-neighbor BGRA32 -> RGB24 resampler."""
    out = bytearray(dst_w * dst_h * 3)
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        return out
    x_map = [(x * src_w) // dst_w for x in range(dst_w)]
    out_idx = 0
    for dy in range(dst_h):
        sy = (dy * src_h) // dst_h
        row_base = sy * src_w * 4
        for sx in x_map:
            px = row_base + sx * 4
            out[out_idx] = bgra[px + 2]      # R
            out[out_idx + 1] = bgra[px + 1]  # G
            out[out_idx + 2] = bgra[px]      # B
            out_idx += 3
    return out


def draw_cursor_marker_rgb24(
    rgb: bytearray,
    width: int,
    height: int,
    cx: int,
    cy: int,
    color: tuple[int, int, int] = (239, 68, 68),
) -> None:
    """Composite a high-contrast pointer crosshair/triangle onto an RGB24 frame.

    Matches OpenAI Skydive's `skydive.compositeVideoCursor` ("Draw an arrow at
    the Mac pointer position in the video sent to the model").
    """
    if not (0 <= cx < width and 0 <= cy < height):
        return
    r, g, b = color
    for dy in range(14):
        for dx in range(dy + 1):
            if dx > 9:
                break
            px, py = cx + dx, cy + dy
            if 0 <= px < width and 0 <= py < height:
                idx = (py * width + px) * 3
                is_edge = dx == 0 or dx == dy or dy == 13 or dx == 9
                if is_edge:
                    rgb[idx], rgb[idx + 1], rgb[idx + 2] = 255, 255, 255
                else:
                    rgb[idx], rgb[idx + 1], rgb[idx + 2] = r, g, b


def draw_rect_border_rgb24(
    rgb: bytearray,
    width: int,
    height: int,
    rx: int,
    ry: int,
    rw: int,
    rh: int,
    color: tuple[int, int, int],
    thickness: int = 2,
) -> None:
    """Draw a solid border rectangle onto an RGB24 canvas (for PiP display thumbnails)."""
    r, g, b = color
    x0, y0 = max(0, rx), max(0, ry)
    x1, y1 = min(width, rx + rw), min(height, ry + rh)
    for t in range(thickness):
        for x in range(x0, x1):
            for y in (y0 + t, y1 - 1 - t):
                if 0 <= y < height:
                    idx = (y * width + x) * 3
                    rgb[idx], rgb[idx + 1], rgb[idx + 2] = r, g, b
        for y in range(y0, y1):
            for x in (x0 + t, x1 - 1 - t):
                if 0 <= x < width:
                    idx = (y * width + x) * 3
                    rgb[idx], rgb[idx + 1], rgb[idx + 2] = r, g, b


def compute_frame_digest(payload: bytes) -> str:
    return hashlib.blake2b(payload, digest_size=16).hexdigest()


class DesktopPlatform(ABC):
    """Strict platform abstraction implemented by Win32, macOS, Linux, and Mock hosts."""

    @property
    @abstractmethod
    def platform_name(self) -> str: ...

    @abstractmethod
    def list_displays(self) -> tuple[DisplayIdentity, ...]: ...

    @abstractmethod
    def get_cursor_position(self) -> tuple[int, int]: ...

    @abstractmethod
    def get_foreground_window(self) -> WindowIdentity | None: ...

    @abstractmethod
    def capture_frame(
        self,
        *,
        display_id: int | None = None,
        max_width: int = 1280,
        composite_pip: bool = True,
        composite_cursor: bool = True,
    ) -> FrameObservation: ...

    @abstractmethod
    def move_pointer(
        self,
        desktop_x: int,
        desktop_y: int,
        *,
        speed_pts_per_sec: float | None = None,
    ) -> None: ...

    @abstractmethod
    def mouse_button(self, button: MouseButton, *, down: bool) -> None: ...

    @abstractmethod
    def click_pointer(self, button: MouseButton = MouseButton.LEFT, *, count: int = 1) -> None: ...

    @abstractmethod
    def scroll_pointer(self, dy: int, dx: int = 0) -> None: ...

    @abstractmethod
    def type_text(self, text: str, *, key_delay_sec: float = 0.00025) -> None: ...

    @abstractmethod
    def press_hotkey(self, modifiers: tuple[str, ...], key: str) -> None: ...

    @abstractmethod
    def release_all_inputs(self) -> list[str]: ...

    @abstractmethod
    def draw_overlay(
        self, shape: OverlayShape, *, display: DisplayIdentity | None = None
    ) -> None: ...

    @abstractmethod
    def clear_overlays(self) -> None: ...

    @abstractmethod
    def list_overlays(self) -> list[OverlayShape]: ...

    def set_agent_cursor(
        self,
        desktop_x: int | None,
        desktop_y: int | None,
        *,
        state: str = "Working",
        label: str = "",
    ) -> None:
        """Render or hide the visual Skydive agent cursor on the overlay."""
        return None

    @abstractmethod
    def ax_snapshot(self, *, app_name: str | None = None) -> dict[str, Any]: ...

    @abstractmethod
    def ax_act(
        self, action: str, ref: str, *, value: str | None = None
    ) -> dict[str, Any]: ...

    @abstractmethod
    def doctor_diagnostics(self) -> dict[str, Any]: ...

    def close(self) -> None:
        """Release any OS hooks, overlay threads, or native handles."""
