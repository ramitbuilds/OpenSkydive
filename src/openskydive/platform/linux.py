"""Native Linux (Wayland / X11 + agent-desktop AT-SPI) platform backend."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from typing import Any

from openskydive.dsl import OverlayShape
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
