"""Native macOS (CoreGraphics / Quartz + screencapture + agent-desktop AX) backend."""

from __future__ import annotations

import ctypes
import ctypes.util
import math
import os
import subprocess
import sys
import tempfile
import time
from typing import Any

from openskydive.dsl import OverlayShape
from openskydive.platform.agent_desktop import AgentDesktopBridge
from openskydive.platform.base import DesktopPlatform, compute_frame_digest
from openskydive.types import DisplayIdentity, FrameObservation, MouseButton, WindowIdentity

if sys.platform == "darwin":
    _cg_path = (
        ctypes.util.find_library("CoreGraphics")
        or "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    )
    cg = ctypes.CDLL(_cg_path)

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class CGSize(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    class CGRect(ctypes.Structure):
        _fields_ = [("origin", CGPoint), ("size", CGSize)]

    cg.CGMainDisplayID.restype = ctypes.c_uint32
    cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    cg.CGDisplayBounds.restype = CGRect
    cg.CGEventCreate.argtypes = [ctypes.c_void_p]
    cg.CGEventCreate.restype = ctypes.c_void_p
    cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
    cg.CGEventGetLocation.restype = CGPoint
    cg.CGEventCreateMouseEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        CGPoint,
        ctypes.c_uint32,
    ]
    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventCreateKeyboardEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_bool,
    ]
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    cg.CGEventKeyboardSetUnicodeString.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_uint16),
    ]
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]

    _cf_path = (
        ctypes.util.find_library("CoreFoundation")
        or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
    )
    cf = ctypes.CDLL(_cf_path)
    cf.CFRelease.argtypes = [ctypes.c_void_p]


KCG_HID_EVENT_TAP = 0
KCG_EVENT_LEFT_MOUSE_DOWN = 1
KCG_EVENT_LEFT_MOUSE_UP = 2
KCG_EVENT_RIGHT_MOUSE_DOWN = 3
KCG_EVENT_RIGHT_MOUSE_UP = 4
KCG_EVENT_MOUSE_MOVED = 5
KCG_EVENT_OTHER_MOUSE_DOWN = 25
KCG_EVENT_OTHER_MOUSE_UP = 26

MAC_KEYCODES: dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
    "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "return": 36,
    "enter": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43,
    "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50,
    "backspace": 51, "escape": 53, "esc": 53, "meta": 55, "shift": 56, "alt": 58,
    "ctrl": 59, "pageup": 116, "delete": 117, "pagedown": 121, "left": 123,
    "right": 124, "down": 125, "up": 126,
}


class MacOSDesktopPlatform(DesktopPlatform):
    """Native macOS Quartz / CoreGraphics + `screencapture` + `agent-desktop` host."""

    def __init__(self, *, agent_desktop: AgentDesktopBridge | None = None) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("MacOSDesktopPlatform requires macOS")
        self._frame_seq = 0
        self._display_gen = 1
        self._held_buttons: set[MouseButton] = set()
        self._held_keys: set[int] = set()
        self._overlays: list[OverlayShape] = []
        self._agent_desktop = agent_desktop or AgentDesktopBridge()

    @property
    def platform_name(self) -> str:
        return "macos"

    def list_displays(self) -> tuple[DisplayIdentity, ...]:
        max_disps = 16
        arr = (ctypes.c_uint32 * max_disps)()
        cnt = ctypes.c_uint32(0)
        cg.CGGetActiveDisplayList(max_disps, arr, ctypes.byref(cnt))
        main_id = int(cg.CGMainDisplayID())
        out: list[DisplayIdentity] = []
        for i in range(cnt.value):
            did = int(arr[i])
            rect = cg.CGDisplayBounds(did)
            out.append(
                DisplayIdentity(
                    display_id=i + 1,
                    name=f"CGDisplay_{did}",
                    x=round(rect.origin.x),
                    y=round(rect.origin.y),
                    width=max(1, round(rect.size.width)),
                    height=max(1, round(rect.size.height)),
                    scale=2.0,
                    is_primary=(did == main_id),
                )
            )
        return tuple(out) or (
            DisplayIdentity(1, 0, 0, 1440, 900, 2.0, True, "MainDisplay"),
        )

    def get_cursor_position(self) -> tuple[int, int]:
        ev = cg.CGEventCreate(None)
        if not ev:
            return (0, 0)
        try:
            pt = cg.CGEventGetLocation(ev)
            return (round(pt.x), round(pt.y))
        finally:
            cf.CFRelease(ev)

    def get_foreground_window(self) -> WindowIdentity | None:
        return None

    def capture_frame(
        self,
        *,
        display_id: int | None = None,
        max_width: int = 1280,
        composite_pip: bool = True,
        composite_cursor: bool = True,
    ) -> FrameObservation:
        displays = self.list_displays()
        cx, cy = self.get_cursor_position()
        active = displays[0]
        if display_id is not None:
            for d in displays:
                if d.display_id == display_id:
                    active = d
                    break

        fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="openskydive_")
        os.close(fd)
        try:
            cmd = ["/usr/sbin/screencapture", "-x", "-t", "png"]
            if composite_cursor:
                cmd.append("-C")
            cmd.extend(["-D", str(active.display_id), tmp_path])
            t_mono = time.monotonic()
            t_ntp = time.time()
            subprocess.run(cmd, check=True, timeout=5.0)
            png_bytes = open(tmp_path, "rb").read()
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

        self._frame_seq += 1
        return FrameObservation(
            frame_seq=self._frame_seq,
            display_generation=self._display_gen,
            capture_monotonic_sec=t_mono,
            capture_ntp_sec=t_ntp,
            active_display=active,
            image_bytes=png_bytes,
            media_type="image/png",
            picture_width=active.width,
            picture_height=active.height,
            cursor_x=cx,
            cursor_y=cy,
            frame_hash=compute_frame_digest(png_bytes),
        )

    def _post_mouse(self, ev_type: int, x: float, y: float, btn: int = 0) -> None:
        ev = cg.CGEventCreateMouseEvent(None, ev_type, CGPoint(x, y), btn)
        if ev:
            try:
                cg.CGEventPost(KCG_HID_EVENT_TAP, ev)
            finally:
                cf.CFRelease(ev)

    def move_pointer(
        self,
        desktop_x: int,
        desktop_y: int,
        *,
        speed_pts_per_sec: float | None = None,
    ) -> None:
        if speed_pts_per_sec is None or speed_pts_per_sec >= 8000:
            self._post_mouse(KCG_EVENT_MOUSE_MOVED, desktop_x, desktop_y)
            return
        sx, sy = self.get_cursor_position()
        dist = math.hypot(desktop_x - sx, desktop_y - sy)
        steps = max(2, min(60, round((dist / max(50.0, speed_pts_per_sec)) * 90)))
        dt = min(1.5, dist / max(50.0, speed_pts_per_sec)) / steps
        for i in range(1, steps + 1):
            t = i / steps
            ease = t * t * (3.0 - 2.0 * t)
            self._post_mouse(
                KCG_EVENT_MOUSE_MOVED,
                sx + (desktop_x - sx) * ease,
                sy + (desktop_y - sy) * ease,
            )
            if i < steps and dt > 0:
                time.sleep(dt)

    def mouse_button(self, button: MouseButton, *, down: bool) -> None:
        cx, cy = self.get_cursor_position()
        table = {
            (MouseButton.LEFT, True): (KCG_EVENT_LEFT_MOUSE_DOWN, 0),
            (MouseButton.LEFT, False): (KCG_EVENT_LEFT_MOUSE_UP, 0),
            (MouseButton.RIGHT, True): (KCG_EVENT_RIGHT_MOUSE_DOWN, 1),
            (MouseButton.RIGHT, False): (KCG_EVENT_RIGHT_MOUSE_UP, 1),
            (MouseButton.MIDDLE, True): (KCG_EVENT_OTHER_MOUSE_DOWN, 2),
            (MouseButton.MIDDLE, False): (KCG_EVENT_OTHER_MOUSE_UP, 2),
        }
        ev_type, btn_num = table[(button, down)]
        self._post_mouse(ev_type, cx, cy, btn_num)
        if down:
            self._held_buttons.add(button)
        else:
            self._held_buttons.discard(button)

    def click_pointer(self, button: MouseButton = MouseButton.LEFT, *, count: int = 1) -> None:
        for _ in range(count):
            self.mouse_button(button, down=True)
            time.sleep(0.008)
            self.mouse_button(button, down=False)

    def scroll_pointer(self, dy: int, dx: int = 0) -> None:
        cg.CGEventCreateScrollWheelEvent2.restype = ctypes.c_void_p
        ev = cg.CGEventCreateScrollWheelEvent2(None, 0, 2, ctypes.c_int32(dy), ctypes.c_int32(dx), 0)
        if ev:
            try:
                cg.CGEventPost(KCG_HID_EVENT_TAP, ev)
            finally:
                cf.CFRelease(ev)

    def type_text(self, text: str, *, key_delay_sec: float = 0.00025) -> None:
        utf16 = text.encode("utf-16-le")
        units = [int.from_bytes(utf16[i : i + 2], "little") for i in range(0, len(utf16), 2)]
        arr_t = ctypes.c_uint16 * 1
        for u in units:
            buf = arr_t(u)
            for is_down in (True, False):
                ev = cg.CGEventCreateKeyboardEvent(None, 0, is_down)
                if ev:
                    try:
                        cg.CGEventKeyboardSetUnicodeString(ev, 1, buf)
                        cg.CGEventPost(KCG_HID_EVENT_TAP, ev)
                    finally:
                        cf.CFRelease(ev)
            if key_delay_sec > 0:
                time.sleep(key_delay_sec)

    def press_hotkey(self, modifiers: tuple[str, ...], key: str) -> None:
        mod_codes = [MAC_KEYCODES[m] for m in modifiers if m in MAC_KEYCODES]
        if key.lower() not in MAC_KEYCODES:
            raise ValueError(f"Unsupported macOS key: {key!r}")
        kcode = MAC_KEYCODES[key.lower()]
        for mc in mod_codes:
            ev = cg.CGEventCreateKeyboardEvent(None, mc, True)
            if ev:
                cg.CGEventPost(KCG_HID_EVENT_TAP, ev)
                cf.CFRelease(ev)
            self._held_keys.add(mc)
        for is_down in (True, False):
            ev = cg.CGEventCreateKeyboardEvent(None, kcode, is_down)
            if ev:
                cg.CGEventPost(KCG_HID_EVENT_TAP, ev)
                cf.CFRelease(ev)
        for mc in reversed(mod_codes):
            ev = cg.CGEventCreateKeyboardEvent(None, mc, False)
            if ev:
                cg.CGEventPost(KCG_HID_EVENT_TAP, ev)
                cf.CFRelease(ev)
            self._held_keys.discard(mc)

    def release_all_inputs(self) -> list[str]:
        released: list[str] = []
        for b in list(self._held_buttons):
            self.mouse_button(b, down=False)
            released.append(f"mouse:{b.value}")
        for kc in list(self._held_keys):
            ev = cg.CGEventCreateKeyboardEvent(None, kc, False)
            if ev:
                cg.CGEventPost(KCG_HID_EVENT_TAP, ev)
                cf.CFRelease(ev)
            self._held_keys.discard(kc)
            released.append(f"keycode:{kc}")
        return released

    def draw_overlay(
        self, shape: OverlayShape, *, display: DisplayIdentity | None = None
    ) -> None:
        self._overlays.append(shape)

    def clear_overlays(self) -> None:
        self._overlays.clear()

    def list_overlays(self) -> list[OverlayShape]:
        return list(self._overlays)

    def ax_snapshot(self, *, app_name: str | None = None) -> dict[str, Any]:
        return self._agent_desktop.snapshot(app_name=app_name)

    def ax_act(self, action: str, ref: str, *, value: str | None = None) -> dict[str, Any]:
        return self._agent_desktop.act(action, ref, value=value)

    def doctor_diagnostics(self) -> dict[str, Any]:
        return {
            "platform": "macos",
            "displays": [d.to_dict() for d in self.list_displays()],
            "screen_capture": os.path.exists("/usr/sbin/screencapture"),
            "agent_desktop_available": self._agent_desktop.is_available,
        }
