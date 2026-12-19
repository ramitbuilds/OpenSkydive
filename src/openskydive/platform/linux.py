"""Native Linux (Wayland / X11 + agent-desktop AT-SPI) platform backend."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from typing import Any

from openskydive.dsl import (
    ArcShape,
    CircleShape,
    LabelShape,
    LineShape,
    OverlayShape,
    PlatterShape,
    PolylineShape,
)
from openskydive.platform.agent_desktop import AgentDesktopBridge
from openskydive.platform.base import DesktopPlatform, compute_frame_digest
from openskydive.types import DisplayIdentity, FrameObservation, MouseButton, WindowIdentity


class LinuxDesktopPlatform(DesktopPlatform):
    """Wayland (`grim`/`ydotool`/`wtype`) and X11 (`import`/`xdotool`) + AT-SPI backend."""

    def __init__(self, *, agent_desktop: AgentDesktopBridge | None = None) -> None:
        self._is_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
        self._is_x11 = bool(os.environ.get("DISPLAY"))
        self._frame_seq = 0
        self._display_gen = 1
        self._overlays: list[OverlayShape] = []
        self._overlay_root = None
        self._overlay_canvas = None
        self._overlay_failed = False
        self._agent_desktop = agent_desktop or AgentDesktopBridge()

    @property
    def platform_name(self) -> str:
        return "linux-wayland" if self._is_wayland else "linux-x11"

    def list_displays(self) -> tuple[DisplayIdentity, ...]:
        return (
            DisplayIdentity(
                display_id=1,
                name=os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY") or "DISPLAY1",
                x=0,
                y=0,
                width=1920,
                height=1080,
                scale=1.0,
                is_primary=True,
            ),
        )

    def get_cursor_position(self) -> tuple[int, int]:
        if self._is_x11 and shutil.which("xdotool"):
            proc = subprocess.run(
                ["xdotool", "getmouselocation", "--shell"],
                capture_output=True,
                text=True,
                check=False,
            )
            vals: dict[str, int] = {}
            for line in proc.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    if v.strip().lstrip("-").isdigit():
                        vals[k.strip()] = int(v.strip())
            return (vals.get("X", 0), vals.get("Y", 0))
        return (0, 0)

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
        active = self.list_displays()[0]
        fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="openskydive_")
        os.close(fd)
        try:
            t_mono = time.monotonic()
            t_ntp = time.time()
            if self._is_wayland and shutil.which("grim"):
                cmd = ["grim"] + (["-c"] if composite_cursor else []) + [tmp_path]
                subprocess.run(cmd, check=True, timeout=5.0)
            elif shutil.which("scrot"):
                subprocess.run(["scrot", "-o", tmp_path], check=True, timeout=5.0)
            elif shutil.which("import"):
                subprocess.run(["import", "-window", "root", tmp_path], check=True, timeout=5.0)
            else:
                raise RuntimeError(
                    "No Linux screenshot utility found (install `grim` on Wayland or `scrot` on X11)"
                )
            png_bytes = open(tmp_path, "rb").read()
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

        self._frame_seq += 1
        cx, cy = self.get_cursor_position()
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

    def move_pointer(
        self,
        desktop_x: int,
        desktop_y: int,
        *,
        speed_pts_per_sec: float | None = None,
    ) -> None:
        if shutil.which("xdotool") and self._is_x11:
            subprocess.run(
                ["xdotool", "mousemove", str(desktop_x), str(desktop_y)], check=True
            )
        elif shutil.which("ydotool"):
            subprocess.run(
                ["ydotool", "mousemove", "--absolute", "-x", str(desktop_x), "-y", str(desktop_y)],
                check=True,
            )
        else:
            raise RuntimeError("Install `xdotool` (X11) or `ydotool` (Wayland) for pointer movement")

    def mouse_button(self, button: MouseButton, *, down: bool) -> None:
        btn_code = {MouseButton.LEFT: "1", MouseButton.MIDDLE: "2", MouseButton.RIGHT: "3"}[button]
        if shutil.which("xdotool") and self._is_x11:
            op = "mousedown" if down else "mouseup"
            subprocess.run(["xdotool", op, btn_code], check=True)
        else:
            raise RuntimeError("Mouse button hold/release requires `xdotool` on Linux")

    def click_pointer(self, button: MouseButton = MouseButton.LEFT, *, count: int = 1) -> None:
        btn_code = {MouseButton.LEFT: "1", MouseButton.MIDDLE: "2", MouseButton.RIGHT: "3"}[button]
        if shutil.which("xdotool") and self._is_x11:
            subprocess.run(
                ["xdotool", "click", "--repeat", str(count), btn_code], check=True
            )
        elif shutil.which("ydotool"):
            for _ in range(count):
                subprocess.run(["ydotool", "click", "0xC0"], check=True)
        else:
            raise RuntimeError("Install `xdotool` or `ydotool` for clicks")

    def scroll_pointer(self, dy: int, dx: int = 0) -> None:
        if shutil.which("xdotool") and self._is_x11 and dy != 0:
            btn = "4" if dy > 0 else "5"
            ticks = max(1, min(20, abs(dy) // 120 or 1))
            subprocess.run(["xdotool", "click", "--repeat", str(ticks), btn], check=True)

    def type_text(self, text: str, *, key_delay_sec: float = 0.00025) -> None:
        if self._is_wayland and shutil.which("wtype"):
            subprocess.run(["wtype", "--", text], check=True)
        elif shutil.which("xdotool") and self._is_x11:
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--", text], check=True)
        else:
            raise RuntimeError("Install `wtype` (Wayland) or `xdotool` (X11) for text typing")

    def press_hotkey(self, modifiers: tuple[str, ...], key: str) -> None:
        if shutil.which("xdotool") and self._is_x11:
            mod_map = {"meta": "super", "ctrl": "ctrl", "alt": "alt", "shift": "shift"}
            chord = "+".join([*(mod_map.get(m, m) for m in modifiers), key])
            subprocess.run(["xdotool", "key", chord], check=True)
        else:
            raise RuntimeError("Hotkey injection requires `xdotool` on Linux")

    def release_all_inputs(self) -> list[str]:
        return []

    # --- on-screen overlay (X11, libX11 via ctypes) --------------------
    # shortcut: shapes were only recorded, never painted on Linux (the
    # companion app/server rendered them instead; macOS does the same).
    # We paint them on our own X connection: a fullscreen window
    # XShape-cut to the shape rects (transparent elsewhere, empty
    # input shape = click-through). Tkinter was tried first and
    # abandoned: its window cannot be shaped from a second X
    # connection (BadWindow), and uv-built Pythons lack _tkinter.
    # Limits: assumes a TrueColor root visual (direct RGB pixels),
    # core-font text.

    def _xlib(self):
        if getattr(self, "_xlib_cache", None) is None:
            import ctypes

            x11 = ctypes.CDLL("libX11.so.6")
            xext = ctypes.CDLL("libXext.so.6")
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            errs = self.__dict__.setdefault("_x_errors", [])

            def _handler(d, e):
                try:
                    b = ctypes.cast(e, ctypes.POINTER(ctypes.c_ubyte))
                    rid = ctypes.cast(e + 16, ctypes.POINTER(ctypes.c_ulong))[0]
                    errs.append((b[32], b[33], b[34], hex(rid)))  # error, request, minor, resource
                except Exception:
                    errs.append(("?",))
                return 0

            handler = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(_handler)
            self._x_err_handler = handler  # keep alive
            x11.XSetErrorHandler.argtypes = [ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)]
            x11.XSetErrorHandler(handler)
            disp = x11.XOpenDisplay(None)
            self._xlib_cache = (x11, xext, disp) if disp else None
        return self._xlib_cache

    def _ensure_overlay_window(self) -> bool:
        if self._overlay_failed or not self._is_x11:
            return False
        if self._overlay_root is not None:
            return True
        lib = self._xlib()
        if lib is None:
            self._overlay_failed = True
            return False
        x11, _xext, disp = lib
        try:
            import ctypes

            x11.XRootWindow.restype = ctypes.c_ulong
            x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XCreateSimpleWindow.restype = ctypes.c_ulong
            root_win = x11.XRootWindow(ctypes.c_void_p(disp), 0)
            w, h = ctypes.c_uint(), ctypes.c_uint()
            rw, dx, dy, bw, dep = ctypes.c_ulong(), ctypes.c_int(), ctypes.c_int(), ctypes.c_uint(), ctypes.c_uint()
            x11.XGetGeometry(
                ctypes.c_void_p(disp), root_win, ctypes.byref(rw), ctypes.byref(dx),
                ctypes.byref(dy), ctypes.byref(w), ctypes.byref(h), ctypes.byref(bw), ctypes.byref(dep),
            )
            win = x11.XCreateSimpleWindow(
                ctypes.c_void_p(disp), root_win, 0, 0, w.value, h.value, 0, 0, 0xFF00FF
            )
            self._overlay_root = int(win)
            return True
        except Exception:
            self._overlay_failed = True
            return False

    def _x_gc(self, color_hex: str, width: float = 1):
        x11, _xext, disp = self._xlib()
        import ctypes

        key = (color_hex, int(width))
        cache = self.__dict__.setdefault("_x_gcs", {})
        if key not in cache:
            c = color_hex.lstrip("#")
            pixel = (int(c[0:2], 16) << 16) | (int(c[2:4], 16) << 8) | int(c[4:6], 16)
            x11.XCreateGC.restype = ctypes.c_void_p
            gc = x11.XCreateGC(ctypes.c_void_p(disp), ctypes.c_ulong(self._overlay_root), 0, None)
            x11.XSetForeground(ctypes.c_void_p(disp), gc, pixel)
            if int(width) != 1:
                x11.XSetLineAttributes(ctypes.c_void_p(disp), gc, int(width), 0, 2, 0)
            cache[key] = gc
        return cache[key]

    def _x_font_fid(self, size: int) -> int:
        x11, _xext, disp = self._xlib()
        import ctypes

        cache = self.__dict__.setdefault("_x_fonts", {})
        if size not in cache:
            x11.XLoadQueryFont.restype = ctypes.c_void_p
            x11.XLoadQueryFont.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            fs = None
            for pat in (
                f"-misc-fixed-bold-r-normal--{size}-0-0-0-m-0-iso8859-1",
                "-misc-fixed-medium-r-normal--0-0-0-0-m-0-iso8859-1",
                "fixed",
            ):
                fs = x11.XLoadQueryFont(ctypes.c_void_p(disp), pat.encode())
                if fs:
                    break
            cache[size] = ctypes.c_ulong.from_address(fs).value if fs else 0
        return cache[size]

    def _apply_xshape(self, rects) -> bool:
        """Cut the overlay window down to just the shape rects (XShape).

        Transparent everywhere else + empty input shape (click-through).
        """
        if not rects:
            return False
        try:
            import ctypes

            x11, xext, disp = self._xlib()

            class XRect(ctypes.Structure):
                _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short),
                            ("width", ctypes.c_ushort), ("height", ctypes.c_ushort)]

            xext.XShapeCombineRectangles.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.POINTER(XRect), ctypes.c_uint, ctypes.c_int, ctypes.c_int,
            ]
            ev_base, err_base = ctypes.c_int(), ctypes.c_int()
            xext.XShapeQueryExtension.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)
            ]
            xext.XShapeQueryExtension(ctypes.c_void_p(disp), ctypes.byref(ev_base), ctypes.byref(err_base))
            arr = (XRect * len(rects))()
            for i, (x, y, w, h) in enumerate(rects):
                arr[i] = XRect(int(x), int(y), int(w), int(h))
            win = ctypes.c_ulong(self._overlay_root)
            before = len(self.__dict__.get("_x_errors", []))
            xext.XShapeCombineRectangles(ctypes.c_void_p(disp), win, 0, 0, 0, arr, len(rects), 0, 0)
            xext.XShapeCombineRectangles(ctypes.c_void_p(disp), win, 2, 0, 0, None, 0, 0, 0)
            x11.XSync(ctypes.c_void_p(disp), 0)
            return len(self.__dict__.get("_x_errors", [])) == before
        except Exception:
            return False

    def _redraw_overlays(self) -> None:
        import sys

        if not self._overlays:
            if self._overlay_root is not None and self._xlib():
                import ctypes

                x11, _xext, disp = self._xlib()
                x11.XUnmapWindow(ctypes.c_void_p(disp), ctypes.c_ulong(self._overlay_root))
                x11.XFlush(ctypes.c_void_p(disp))
            return
        if not self._ensure_overlay_window():
            return
        import ctypes
        import math

        x11, _xext, disp = self._xlib()
        D = ctypes.c_void_p(disp)
        W = ctypes.c_ulong(self._overlay_root)

        def shape_bbox(s):
            if isinstance(s, (CircleShape, ArcShape)):
                r = int(s.radius)
                return (int(s.cx) - r, int(s.cy) - r, int(s.cx) + r, int(s.cy) + r)
            if isinstance(s, LineShape):
                return (min(s.x1, s.x2), min(s.y1, s.y2), max(s.x1, s.x2), max(s.y1, s.y2))
            if isinstance(s, PolylineShape):
                if not s.points:
                    return None
                return (min(p[0] for p in s.points), min(p[1] for p in s.points),
                        max(p[0] for p in s.points), max(p[1] for p in s.points))
            if isinstance(s, PlatterShape):
                return (s.x1, s.y1, s.x2, s.y2)
            if isinstance(s, LabelShape):
                return (s.x, s.y - int(s.size) - 4,
                        s.x + len(s.text) * (int(s.size) * 0.62 + 4), s.y + 6)
            return None

        boxes = [b for b in (shape_bbox(s) for s in self._overlays) if b]
        if not boxes:
            return
        pad = 6
        ux0 = uy0 = 0
        rects = [(max(0, int(b[0]) - pad), max(0, int(b[1]) - pad),
                  max(1, int(b[2] - b[0]) + 2 * pad), max(1, int(b[3] - b[1]) + 2 * pad)) for b in boxes]
        x11.XMapRaised(D, W)
        x11.XClearWindow(D, W)

        def X(v):
            return int(v) - ux0

        def Y(v):
            return int(v) - uy0

        for s in self._overlays:
            if isinstance(s, CircleShape):
                r = int(s.radius)
                x11.XDrawArc(D, W, self._x_gc(s.stroke_color, s.width),
                             X(s.cx) - r, Y(s.cy) - r, 2 * r, 2 * r, 0, 360 * 64)
            elif isinstance(s, ArcShape):
                r = int(s.radius)
                x11.XDrawArc(D, W, self._x_gc(s.stroke_color, s.width),
                             X(s.cx) - r, Y(s.cy) - r, 2 * r, 2 * r,
                             int(s.start_deg * 64), int((s.end_deg - s.start_deg) * 64))
            elif isinstance(s, LineShape):
                gc = self._x_gc(s.stroke_color, s.width)
                x11.XDrawLine(D, W, gc, X(s.x1), Y(s.y1), X(s.x2), Y(s.y2))
                if s.arrow:
                    ang = math.atan2(s.y2 - s.y1, s.x2 - s.x1)
                    for da in (2.6, -2.6):
                        x11.XDrawLine(D, W, gc, X(s.x2), Y(s.y2),
                                      X(s.x2 + 14 * math.cos(ang + da)), Y(s.y2 + 14 * math.sin(ang + da)))
            elif isinstance(s, PolylineShape):
                gc = self._x_gc(s.stroke_color, s.width)
                pts = list(s.points)
                for i in range(len(pts) - 1):
                    x11.XDrawLine(D, W, gc, X(pts[i][0]), Y(pts[i][1]), X(pts[i + 1][0]), Y(pts[i + 1][1]))
            elif isinstance(s, PlatterShape):
                x11.XFillRectangle(D, W, self._x_gc(s.tint_color[:7], 1),
                                   X(s.x1), Y(s.y1), int(s.x2 - s.x1), int(s.y2 - s.y1))
            elif isinstance(s, LabelShape):
                fid = self._x_font_fid(int(s.size))
                data = s.text.encode("utf-8", "replace")
                if s.emphasized:
                    bgc = self._x_gc("#000000", 1)
                    if fid:
                        x11.XSetFont(D, bgc, fid)
                    for ddx, ddy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        x11.XDrawString(D, W, bgc, X(s.x + ddx), Y(s.y + ddy), data, len(data))
                gc = self._x_gc(s.color, 1)
                if fid:
                    x11.XSetFont(D, gc, fid)
                x11.XDrawString(D, W, gc, X(s.x), Y(s.y), data, len(data))
        if not self._apply_xshape(rects):
            self._overlay_failed = True
            print("openskydive: XShape failed, overlay disabled", file=sys.stderr)
            x11.XUnmapWindow(D, W)
            x11.XFlush(D)
            return
        x11.XFlush(D)

    def draw_overlay(
        self, shape: OverlayShape, *, display: DisplayIdentity | None = None
    ) -> None:
        self._overlays.append(shape)
        self._redraw_overlays()

    def clear_overlays(self) -> None:
        self._overlays.clear()
        self._redraw_overlays()

    def list_overlays(self) -> list[OverlayShape]:
        return list(self._overlays)

    def ax_snapshot(self, *, app_name: str | None = None) -> dict[str, Any]:
        return self._agent_desktop.snapshot(app_name=app_name)

    def ax_act(self, action: str, ref: str, *, value: str | None = None) -> dict[str, Any]:
        return self._agent_desktop.act(action, ref, value=value)

    def doctor_diagnostics(self) -> dict[str, Any]:
        return {
            "platform": self.platform_name,
            "wayland": self._is_wayland,
            "x11": self._is_x11,
            "screen_capture": bool(
                shutil.which("grim") or shutil.which("scrot") or shutil.which("import")
            ),
            "input_tools": {
                "xdotool": bool(shutil.which("xdotool")),
                "ydotool": bool(shutil.which("ydotool")),
                "wtype": bool(shutil.which("wtype")),
            },
            "agent_desktop_available": self._agent_desktop.is_available,
        }
