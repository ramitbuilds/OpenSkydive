"""Platform factory for OpenSkydive."""

from __future__ import annotations

import sys

from openskydive.platform.agent_desktop import AgentDesktopBridge, AgentDesktopError
from openskydive.platform.base import DesktopPlatform, encode_rgb24_to_png
from openskydive.platform.mock import MockDesktopPlatform
from openskydive.safety import HumanPriorityMonitor


def create_platform(
    *,
    use_mock: bool = False,
    human_monitor: HumanPriorityMonitor | None = None,
    enable_input_hooks: bool = False,
    enable_live_overlay: bool = True,
) -> DesktopPlatform:
    """Instantiate the native DesktopPlatform for the current OS (or MockDesktopPlatform)."""
    if use_mock:
        return MockDesktopPlatform()
    if sys.platform == "win32":
        from openskydive.platform.win32 import Win32DesktopPlatform

        return Win32DesktopPlatform(
            human_monitor=human_monitor,
            enable_input_hooks=enable_input_hooks,
            enable_live_overlay=enable_live_overlay,
        )
    if sys.platform == "darwin":
        from openskydive.platform.macos import MacOSDesktopPlatform

        return MacOSDesktopPlatform()
    if sys.platform.startswith("linux"):
        from openskydive.platform.linux import LinuxDesktopPlatform

        return LinuxDesktopPlatform()
    return MockDesktopPlatform()


__all__ = [
    "AgentDesktopBridge",
    "AgentDesktopError",
    "DesktopPlatform",
    "MockDesktopPlatform",
    "create_platform",
    "encode_rgb24_to_png",
]
