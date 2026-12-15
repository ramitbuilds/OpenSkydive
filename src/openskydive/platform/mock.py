"""Deterministic in-memory virtual desktop for fast headless tests and CI benchmarks."""

from __future__ import annotations

import time
from typing import Any

from openskydive.dsl import OverlayShape
from openskydive.platform.base import (
    DesktopPlatform,
    compute_frame_digest,
    draw_cursor_marker_rgb24,
    draw_rect_border_rgb24,
    encode_rgb24_to_png,
)
from openskydive.types import (
    DisplayIdentity,
    FrameObservation,
    MouseButton,
    ThumbnailRegion,
    WindowIdentity,
)


class MockDesktopPlatform(DesktopPlatform):
    """Virtual multi-monitor desktop recording every synthetic event and overlay."""

    def __init__(
        self,
        displays: tuple[DisplayIdentity, ...] | None = None,
        foreground_window: WindowIdentity | None = None,
    ) -> None:
        self._displays = displays or (
            DisplayIdentity(
                display_id=1,
                name="MockPrimary",
                x=0,
                y=0,
                width=1280,
                height=800,
                scale=2.0,
                is_primary=True,
            ),
            DisplayIdentity(
                display_id=2,
                name="MockSecondary",
                x=1280,
                y=0,
                width=1280,
                height=800,
                scale=1.0,
                is_primary=False,
            ),
        )
        self._foreground_window = foreground_window or WindowIdentity(
            handle=1001,
            pid=4242,
            process_start_ns=1_700_000_000_000_000_000,
            process_name="BrowserApp",
            bundle_or_exe="com.example.browser",
            title="OpenSkydive Workspace",
            is_elevated_or_secure=False,
        )
        self._cursor_x = 640
        self._cursor_y = 400
        self._frame_seq = 0
        self._display_gen = 1
        self._held_buttons: set[MouseButton] = set()
        self._held_keys: set[str] = set()
        self._overlays: list[OverlayShape] = []
        self._ax_elements: dict[str, dict[str, Any]] = {
            "@s1:e1": {"role": "button", "name": "Search", "value": ""},
            "@s1:e2": {"role": "textfield", "name": "Query", "value": ""},
        }
        self.events: list[tuple[str, dict[str, Any]]] = []

    @property
    def platform_name(self) -> str:
        return "mock"

    def set_foreground_window(self, win: WindowIdentity | None) -> None:
        self._foreground_window = win

    def set_displays(self, displays: tuple[DisplayIdentity, ...]) -> None:
        self._displays = displays
        self._display_gen += 1

    def list_displays(self) -> tuple[DisplayIdentity, ...]:
        return self._displays

    def get_cursor_position(self) -> tuple[int, int]:
        return (self._cursor_x, self._cursor_y)

    def get_foreground_window(self) -> WindowIdentity | None:
        return self._foreground_window

    def capture_frame(
        self,
        *,
        display_id: int | None = None,
        max_width: int = 320,
        composite_pip: bool = True,
        composite_cursor: bool = True,
    ) -> FrameObservation:
        self._frame_seq += 1
        active = self._displays[0]
        if display_id is not None:
            for d in self._displays:
                if d.display_id == display_id:
                    active = d
                    break
        else:
            for d in self._displays:
                if d.contains_point(self._cursor_x, self._cursor_y):
                    active = d
                    break

        pic_w = min(max_width, active.width)
        pic_h = max(1, round(active.height * (pic_w / active.width)))
        rgb = bytearray(b"\x1e\x29\x3b" * (pic_w * pic_h))

        thumbnails: list[ThumbnailRegion] = []
        if composite_pip and len(self._displays) > 1:
            thumb_w = max(24, pic_w // 8)
            thumb_h = max(16, pic_h // 8)
            margin = 6
            for idx, disp in enumerate(self._displays):
                tx = pic_w - (len(self._displays) - idx) * (thumb_w + margin)
                ty = margin
                if tx >= 0 and ty + thumb_h <= pic_h:
                    is_mouse_disp = disp.contains_point(self._cursor_x, self._cursor_y)
                    border = (239, 68, 68) if is_mouse_disp else (148, 163, 184)
                    draw_rect_border_rgb24(rgb, pic_w, pic_h, tx, ty, thumb_w, thumb_h, border, 2)
                    thumbnails.append(
                        ThumbnailRegion(
                            display_id=disp.display_id,
                            x=tx,
                            y=ty,
                            width=thumb_w,
                            height=thumb_h,
                        )
                    )

        if composite_cursor and active.contains_point(self._cursor_x, self._cursor_y):
            rel_x = round((self._cursor_x - active.x) * (pic_w / active.width))
            rel_y = round((self._cursor_y - active.y) * (pic_h / active.height))
            draw_cursor_marker_rgb24(rgb, pic_w, pic_h, rel_x, rel_y)

        png_bytes = encode_rgb24_to_png(bytes(rgb), pic_w, pic_h)
        return FrameObservation(
            frame_seq=self._frame_seq,
            display_generation=self._display_gen,
            capture_monotonic_sec=time.monotonic(),
            capture_ntp_sec=time.time(),
            active_display=active,
            image_bytes=png_bytes,
            media_type="image/png",
            picture_width=pic_w,
            picture_height=pic_h,
            cursor_x=self._cursor_x,
            cursor_y=self._cursor_y,
            foreground_window=self._foreground_window,
            pip_thumbnails=tuple(thumbnails),
            frame_hash=compute_frame_digest(png_bytes),
        )

    def move_pointer(
        self,
        desktop_x: int,
        desktop_y: int,
        *,
        speed_pts_per_sec: float | None = None,
    ) -> None:
        self._cursor_x = desktop_x
        self._cursor_y = desktop_y
        self.events.append(
            ("move_pointer", {"x": desktop_x, "y": desktop_y, "speed": speed_pts_per_sec})
        )

    def mouse_button(self, button: MouseButton, *, down: bool) -> None:
        if down:
            self._held_buttons.add(button)
        else:
            self._held_buttons.discard(button)
        self.events.append(("mouse_button", {"button": button.value, "down": down}))

    def click_pointer(self, button: MouseButton = MouseButton.LEFT, *, count: int = 1) -> None:
        self.events.append(
            (
                "click_pointer",
                {"button": button.value, "count": count, "x": self._cursor_x, "y": self._cursor_y},
            )
        )

    def scroll_pointer(self, dy: int, dx: int = 0) -> None:
        self.events.append(("scroll_pointer", {"dy": dy, "dx": dx}))

    def type_text(self, text: str, *, key_delay_sec: float = 0.00025) -> None:
        self.events.append(("type_text", {"text": text, "delay": key_delay_sec}))

    def press_hotkey(self, modifiers: tuple[str, ...], key: str) -> None:
        self.events.append(("press_hotkey", {"modifiers": modifiers, "key": key}))

    def release_all_inputs(self) -> list[str]:
        released = [f"mouse:{b.value}" for b in sorted(self._held_buttons, key=lambda x: x.value)]
        released.extend(f"key:{k}" for k in sorted(self._held_keys))
        self._held_buttons.clear()
        self._held_keys.clear()
        self.events.append(("release_all_inputs", {"released": released}))
        return released

    def draw_overlay(
        self, shape: OverlayShape, *, display: DisplayIdentity | None = None
    ) -> None:
        shape_id = getattr(shape, "shape_id", None)
        if shape_id:
            self._overlays = [s for s in self._overlays if getattr(s, "shape_id", None) != shape_id]
        self._overlays.append(shape)
        self.events.append(("draw_overlay", {"dsl": shape.to_dsl()}))

    def clear_overlays(self) -> None:
        self._overlays.clear()
        self.events.append(("clear_overlays", {}))

    def list_overlays(self) -> list[OverlayShape]:
        return list(self._overlays)

    def ax_snapshot(self, *, app_name: str | None = None) -> dict[str, Any]:
        return {
            "ok": True,
            "snapshot_id": "s1",
            "app": app_name or "BrowserApp",
            "elements": [
                {"ref_id": ref, **meta} for ref, meta in sorted(self._ax_elements.items())
            ],
        }

    def ax_act(
        self, action: str, ref: str, *, value: str | None = None
    ) -> dict[str, Any]:
        if ref not in self._ax_elements:
            raise RuntimeError(f"STALE_REF: {ref} not found in virtual snapshot")
        if action in ("set-value", "type") and value is not None:
            self._ax_elements[ref]["value"] = value
        self.events.append(("ax_act", {"action": action, "ref": ref, "value": value}))
        return {"ok": True, "action": action, "ref": ref, "value": value}

    def doctor_diagnostics(self) -> dict[str, Any]:
        return {
            "platform": "mock",
            "displays": [d.to_dict() for d in self._displays],
            "screen_capture": True,
            "input_injection": True,
            "agent_desktop_available": True,
        }
