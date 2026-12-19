"""Linux platform tests that run without a display server."""

from __future__ import annotations

from openskydive.dsl import CircleShape
from openskydive.platform.linux import LinuxDesktopPlatform


def test_overlay_shapes_are_recorded_when_no_display_is_available(monkeypatch) -> None:
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    plat = LinuxDesktopPlatform()
    shape = CircleShape(cx=50, cy=60, radius=10)

    plat.draw_overlay(shape)
    assert plat.list_overlays() == [shape]

    plat.clear_overlays()
    assert plat.list_overlays() == []
