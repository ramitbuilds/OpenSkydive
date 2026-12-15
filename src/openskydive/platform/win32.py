"""Production-grade native Windows (Win32 / GDI / Low-Level Hooks) platform backend.

Zero third-party Python dependencies (pure `ctypes` against `user32`, `gdi32`,
`kernel32`, and `shcore`). Key systems-engineering invariants:
  - Exact x64/x86 ABI layout for `INPUT` / `MOUSEINPUT` / `KEYBDINPUT` unions.
  - Stamps every synthetic `SendInput` packet with `OPENSKYDIVE_INPUT_MAGIC`
    (`0x534B5944`, "SKYD") in `dwExtraInfo` so `WH_MOUSE_LL` and `WH_KEYBOARD_LL`
    hooks distinguish OpenSkydive's actions from real human interruptions.
  - Enforces the Identity Sandwich around GDI screen capture so mid-capture
    monitor reconfiguration fails closed instead of misattributing pixels.
  - Corroborates `HWND` with Win32 `GetProcessTimes` creation time (`100 ns` ticks)
    so recycled window handles cannot spoof `WindowIdentity`.
  - Renders click-through overlays via a dedicated Win32 GUI thread using
    `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE`.
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time
from ctypes import wintypes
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
from openskydive.platform.base import (
    DesktopPlatform,
    compute_frame_digest,
    downscale_bgra_to_rgb24,
    draw_cursor_marker_rgb24,
    draw_rect_border_rgb24,
    encode_rgb24_to_png,
)
from openskydive.safety import HumanPriorityMonitor
from openskydive.types import (
    DisplayIdentity,
    FrameObservation,
    MouseButton,
    ThumbnailRegion,
    WindowIdentity,
)

OPENSKYDIVE_INPUT_MAGIC = 0x534B5944  # "SKYD"

NAMED_RGB: dict[str, tuple[int, int, int]] = {
    "red": (239, 68, 68),
    "green": (34, 197, 94),
    "blue": (59, 130, 246),
    "yellow": (234, 179, 8),
    "orange": (249, 115, 22),
    "purple": (168, 85, 247),
    "cyan": (6, 182, 212),
    "magenta": (236, 72, 153),
    "white": (255, 255, 255),
    "black": (15, 23, 42),
    "gray": (148, 163, 184),
    "grey": (148, 163, 184),
    "amber": (245, 158, 11),
    "pink": (244, 114, 182),
    "teal": (20, 184, 166),
    "lime": (132, 204, 22),
}


def _color_to_rgb(color: str) -> tuple[int, int, int]:
    low = color.lower()
    if low in NAMED_RGB:
        return NAMED_RGB[low]
    if low.startswith("#") and len(low) in (7, 9):
        r = int(low[1:3], 16)
        g = int(low[3:5], 16)
        b = int(low[5:7], 16)
        return (r, g, b)
    return (59, 130, 246)


def _rgb_to_colorref(rgb: tuple[int, int, int]) -> int:
    r, g, b = rgb
    # Avoid exact chroma key 0x00010101
    if (r, g, b) == (1, 1, 1):
        r = 2
    return r | (g << 8) | (b << 16)


if sys.platform == "win32":
    ULONG_PTR = ctypes.c_size_t
    LRESULT = ctypes.c_ssize_t

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        shcore: ctypes.WinDLL | None = ctypes.WinDLL("shcore", use_last_error=True)
    except OSError:
        shcore = None

    # Set Explicit restype/argtypes on pointer-sized Win32 APIs (critical on 64-bit Windows!)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetForegroundWindow.argtypes = []
    user32.GetDC.restype = wintypes.HDC
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.BitBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.CreatePen.restype = wintypes.HPEN
    gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
    gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    gdi32.GetStockObject.restype = wintypes.HGDIOBJ
    gdi32.GetStockObject.argtypes = [ctypes.c_int]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

    # Constants
    INPUT_MOUSE = 0
    INPUT_KEYBOARD = 1

    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    MOUSEEVENTF_MIDDLEDOWN = 0x0020
    MOUSEEVENTF_MIDDLEUP = 0x0040
    MOUSEEVENTF_WHEEL = 0x0800
    MOUSEEVENTF_HWHEEL = 0x01000
    MOUSEEVENTF_VIRTUALDESK = 0x4000
    MOUSEEVENTF_ABSOLUTE = 0x8000

    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004

    SM_XVIRTUALSCREEN = 76
    SM_YVIRTUALSCREEN = 77
    SM_CXVIRTUALSCREEN = 78
    SM_CYVIRTUALSCREEN = 79

    SRCCOPY = 0x00CC0020
    BI_RGB = 0
    DIB_RGB_COLORS = 0

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    WH_KEYBOARD_LL = 13
    WH_MOUSE_LL = 14
    WM_KEYDOWN = 0x0100
    WM_SYSKEYDOWN = 0x0104
    WM_MOUSEMOVE = 0x0200
    WM_LBUTTONDOWN = 0x0201
    WM_RBUTTONDOWN = 0x0204
    WM_MBUTTONDOWN = 0x0207
    WM_MOUSEWHEEL = 0x020A
    WM_MOUSEHWHEEL = 0x020E
    WM_QUIT = 0x0012
    WM_PAINT = 0x000F
    WM_DESTROY = 0x0002
    WM_USER_REDRAW = 0x0401

    WS_POPUP = 0x80000000
    WS_VISIBLE = 0x10000000
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_LAYERED = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000
    LWA_COLORKEY = 0x00000001
    CHROMA_KEY_COLORREF = 0x00010101  # RGB(1, 1, 1)
    NULL_BRUSH = 5
    TRANSPARENT_BK = 1

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [
            ("type", wintypes.DWORD),
            ("u", _INPUT_UNION),
        ]

    user32.SendInput.restype = wintypes.UINT
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.CallNextHookEx.restype = LRESULT
    user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, wintypes.HINSTANCE, wintypes.DWORD]
    user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    user32.DefWindowProcW.restype = LRESULT
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
    user32.SetLayeredWindowAttributes.argtypes = [
        wintypes.HWND,
        wintypes.COLORREF,
        wintypes.BYTE,
        wintypes.DWORD,
    ]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wintypes.POINT),
            ("mouseData", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wintypes.HDC),
            ("fErase", wintypes.BOOL),
            ("rcPaint", wintypes.RECT),
            ("fRestore", wintypes.BOOL),
            ("fIncUpdate", wintypes.BOOL),
            ("rgbReserved", wintypes.BYTE * 32),
        ]

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


VK_TABLE: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "meta": 0x5B,  # VK_LWIN
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "-": 0xBD,
    "=": 0xBB,
    "+": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
}


def _resolve_vk(key: str) -> int:
    low = key.lower()
    if low in VK_TABLE:
        return VK_TABLE[low]
    if len(low) == 1 and ("a" <= low <= "z" or "0" <= low <= "9"):
        return ord(low.upper())
    raise ValueError(f"Unsupported Win32 virtual key: {key!r}")


class Win32PhysicalInputHook:
    """Dedicated background thread installing WH_MOUSE_LL and WH_KEYBOARD_LL hooks.

    Ignores synthetic events injected by OpenSkydive (`dwExtraInfo == OPENSKYDIVE_INPUT_MAGIC`)
    and feeds genuine physical human input directly into `HumanPriorityMonitor`.
    """

    def __init__(self, monitor: HumanPriorityMonitor) -> None:
        self._monitor = monitor
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._ready = threading.Event()
        self._mouse_hook: Any = None
        self._kb_hook: Any = None
        self._mouse_cb: Any = None
        self._kb_cb: Any = None

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run_loop, name="OpenSkydive-Win32InputHook", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        if sys.platform != "win32" or self._thread is None:
            return
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        self._thread.join(timeout=1.5)
        self._thread = None

    def _run_loop(self) -> None:
        self._thread_id = kernel32.GetCurrentThreadId()

        def _on_mouse(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if info.dwExtraInfo != OPENSKYDIVE_INPUT_MAGIC:
                    now = time.monotonic()
                    if w_param == WM_MOUSEMOVE:
                        self._monitor.record_physical_pointer_move(now)
                    elif w_param in (
                        WM_LBUTTONDOWN,
                        WM_RBUTTONDOWN,
                        WM_MBUTTONDOWN,
                        WM_MOUSEWHEEL,
                        WM_MOUSEHWHEEL,
                    ):
                        self._monitor.record_physical_click_or_scroll(now)
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

        def _on_kb(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param and w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if info.dwExtraInfo != OPENSKYDIVE_INPUT_MAGIC:
                    key_name = "escape" if info.vkCode == 0x1B else f"vk_{info.vkCode}"
                    self._monitor.record_physical_key(key_name, time.monotonic())
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

        self._mouse_cb = HOOKPROC(_on_mouse)
        self._kb_cb = HOOKPROC(_on_kb)
        h_mod = kernel32.GetModuleHandleW(None)
        self._mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_cb, h_mod, 0)
        self._kb_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_cb, h_mod, 0)
        self._ready.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._mouse_hook:
            user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
        if self._kb_hook:
            user32.UnhookWindowsHookEx(self._kb_hook)
            self._kb_hook = None


class Win32OverlayWindow:
    """Click-through topmost layered GDI overlay window (`DesktopDrawingOverlay` equivalent)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shapes: list[tuple[OverlayShape, DisplayIdentity]] = []
        self._agent_cursor: tuple[int, int, str, str] | None = None
        self._hwnd: Any = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._wndproc_ref: Any = None
        self._class_name = f"OpenSkydiveOverlay_{os.getpid()}_{id(self)}"

    def _ensure_started(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._gui_loop, name="OpenSkydive-Win32Overlay", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def add_shape(self, shape: OverlayShape, display: DisplayIdentity) -> None:
        with self._lock:
            sid = getattr(shape, "shape_id", None)
            if sid:
                self._shapes = [
                    (s, d) for s, d in self._shapes if getattr(s, "shape_id", None) != sid
                ]
            self._shapes.append((shape, display))
        self._ensure_started()
        if self._hwnd:
            user32.InvalidateRect(self._hwnd, None, True)

    def clear(self) -> None:
        with self._lock:
            self._shapes.clear()
            self._agent_cursor = None
        if self._hwnd:
            user32.InvalidateRect(self._hwnd, None, True)

    def set_agent_cursor(
        self,
        x: int | None,
        y: int | None,
        state: str = "Working",
        label: str = "",
    ) -> None:
        with self._lock:
            if x is None or y is None:
                self._agent_cursor = None
            else:
                self._agent_cursor = (int(x), int(y), state, label)
        self._ensure_started()
        if self._hwnd:
            user32.InvalidateRect(self._hwnd, None, True)

    def list_shapes(self) -> list[OverlayShape]:
        with self._lock:
            return [s for s, _ in self._shapes]

    def close(self) -> None:
        if sys.platform == "win32" and self._hwnd:
            user32.PostMessageW(self._hwnd, WM_DESTROY, 0, 0)
        if self._thread:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _gui_loop(self) -> None:
        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = max(1, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = max(1, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))

        bg_brush = gdi32.CreateSolidBrush(CHROMA_KEY_COLORREF)

        def _wnd_proc(hwnd: int, msg: int, w_param: int, l_param: int) -> int:
            if msg == WM_PAINT:
                ps = PAINTSTRUCT()
                hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                rect = wintypes.RECT(0, 0, vw, vh)
                user32.FillRect(hdc, ctypes.byref(rect), bg_brush)
                self._paint_shapes(hdc, vx, vy)
                user32.EndPaint(hwnd, ctypes.byref(ps))
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, w_param, l_param))

        self._wndproc_ref = WNDPROC(_wnd_proc)
        h_inst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = h_inst
        wc.hbrBackground = bg_brush
        wc.lpszClassName = self._class_name
        user32.RegisterClassExW(ctypes.byref(wc))

        ex_style = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        self._hwnd = user32.CreateWindowExW(
            ex_style,
            self._class_name,
            "OpenSkydive Overlay",
            WS_POPUP | WS_VISIBLE,
            vx,
            vy,
            vw,
            vh,
            None,
            None,
            h_inst,
            None,
        )
        if self._hwnd:
            user32.SetLayeredWindowAttributes(self._hwnd, CHROMA_KEY_COLORREF, 255, LWA_COLORKEY)
        self._ready.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        gdi32.DeleteObject(bg_brush)

    def _paint_shapes(self, hdc: Any, origin_x: int, origin_y: int) -> None:
        with self._lock:
            snapshot = list(self._shapes)
            cursor_info = self._agent_cursor
        null_brush = gdi32.GetStockObject(NULL_BRUSH)
        gdi32.SetBkMode(hdc, TRANSPARENT_BK)

        if cursor_info is not None:
            cx, cy, c_state, c_label = cursor_info
            px, py = cx - origin_x, cy - origin_y
            ring_col = _rgb_to_colorref((56, 189, 248))  # Sky cyan
            ring_pen = gdi32.CreatePen(0, 3, ring_col)
            old_p = gdi32.SelectObject(hdc, ring_pen)
            old_b = gdi32.SelectObject(hdc, null_brush)
            gdi32.Ellipse(hdc, px - 14, py - 14, px + 14, py + 14)
            # Angled Skydive cursor chevron
            gdi32.MoveToEx(hdc, px, py, None)
            gdi32.LineTo(hdc, px + 4, py + 20)
            gdi32.LineTo(hdc, px + 10, py + 14)
            gdi32.LineTo(hdc, px + 18, py + 12)
            gdi32.LineTo(hdc, px, py)
            gdi32.SelectObject(hdc, old_p)
            gdi32.SelectObject(hdc, old_b)
            gdi32.DeleteObject(ring_pen)
            badge = f"Skydive • {c_state}" + (f": {c_label}" if c_label else "")
            gdi32.SetTextColor(hdc, ring_col)
            gdi32.TextOutW(hdc, px + 18, py - 8, badge, len(badge))

        for shape, disp in snapshot:
            ox = disp.x - origin_x
            oy = disp.y - origin_y
            if isinstance(shape, CircleShape):
                pen = gdi32.CreatePen(
                    0, max(1, round(shape.width)), _rgb_to_colorref(_color_to_rgb(shape.stroke_color))
                )
                brush = (
                    gdi32.CreateSolidBrush(_rgb_to_colorref(_color_to_rgb(shape.fill_color)))
                    if shape.fill_color
                    else null_brush
                )
                old_p = gdi32.SelectObject(hdc, pen)
                old_b = gdi32.SelectObject(hdc, brush)
                gdi32.Ellipse(
                    hdc,
                    round(ox + shape.cx - shape.radius),
                    round(oy + shape.cy - shape.radius),
                    round(ox + shape.cx + shape.radius),
                    round(oy + shape.cy + shape.radius),
                )
                gdi32.SelectObject(hdc, old_p)
                gdi32.SelectObject(hdc, old_b)
                gdi32.DeleteObject(pen)
                if shape.fill_color:
                    gdi32.DeleteObject(brush)

            elif isinstance(shape, ArcShape):
                pen = gdi32.CreatePen(
                    0, max(1, round(shape.width)), _rgb_to_colorref(_color_to_rgb(shape.stroke_color))
                )
                old_p = gdi32.SelectObject(hdc, pen)
                s_rad = math.radians(shape.start_deg)
                e_rad = math.radians(shape.end_deg)
                gdi32.Arc(
                    hdc,
                    round(ox + shape.cx - shape.radius),
                    round(oy + shape.cy - shape.radius),
                    round(ox + shape.cx + shape.radius),
                    round(oy + shape.cy + shape.radius),
                    round(ox + shape.cx + shape.radius * math.cos(s_rad)),
                    round(oy + shape.cy - shape.radius * math.sin(s_rad)),
                    round(ox + shape.cx + shape.radius * math.cos(e_rad)),
                    round(oy + shape.cy - shape.radius * math.sin(e_rad)),
                )
                gdi32.SelectObject(hdc, old_p)
                gdi32.DeleteObject(pen)

            elif isinstance(shape, LineShape):
                pen = gdi32.CreatePen(
                    0, max(1, round(shape.width)), _rgb_to_colorref(_color_to_rgb(shape.stroke_color))
                )
                old_p = gdi32.SelectObject(hdc, pen)
                x1, y1 = round(ox + shape.x1), round(oy + shape.y1)
                x2, y2 = round(ox + shape.x2), round(oy + shape.y2)
                gdi32.MoveToEx(hdc, x1, y1, None)
                gdi32.LineTo(hdc, x2, y2)
                if shape.arrow:
                    angle = math.atan2(y2 - y1, x2 - x1)
                    head_len = max(12.0, shape.width * 4.0)
                    for delta in (2.6, -2.6):
                        hx = round(x2 + head_len * math.cos(angle + delta))
                        hy = round(y2 + head_len * math.sin(angle + delta))
                        gdi32.MoveToEx(hdc, x2, y2, None)
                        gdi32.LineTo(hdc, hx, hy)
                gdi32.SelectObject(hdc, old_p)
                gdi32.DeleteObject(pen)

            elif isinstance(shape, PolylineShape):
                pen = gdi32.CreatePen(
                    0, max(1, round(shape.width)), _rgb_to_colorref(_color_to_rgb(shape.stroke_color))
                )
                old_p = gdi32.SelectObject(hdc, pen)
                p0 = shape.points[0]
                gdi32.MoveToEx(hdc, round(ox + p0[0]), round(oy + p0[1]), None)
                for px, py in shape.points[1:]:
                    gdi32.LineTo(hdc, round(ox + px), round(oy + py))
                gdi32.SelectObject(hdc, old_p)
                gdi32.DeleteObject(pen)

            elif isinstance(shape, PlatterShape):
                col = _rgb_to_colorref(_color_to_rgb(shape.tint_color))
                pen = gdi32.CreatePen(0, 2, col)
                old_p = gdi32.SelectObject(hdc, pen)
                old_b = gdi32.SelectObject(hdc, null_brush)
                rad = max(0, round(shape.radius * 2))
                gdi32.RoundRect(
                    hdc,
                    round(ox + shape.x1),
                    round(oy + shape.y1),
                    round(ox + shape.x2),
                    round(oy + shape.y2),
                    rad,
                    rad,
                )
                gdi32.SelectObject(hdc, old_p)
                gdi32.SelectObject(hdc, old_b)
                gdi32.DeleteObject(pen)

            elif isinstance(shape, LabelShape):
                col = _rgb_to_colorref(_color_to_rgb(shape.color))
                gdi32.SetTextColor(hdc, col)
                gdi32.TextOutW(
                    hdc,
                    round(ox + shape.x),
                    round(oy + shape.y),
                    shape.text,
                    len(shape.text),
                )


class Win32DesktopPlatform(DesktopPlatform):
    """Native Windows desktop observation, hardware input, and layered overlay engine."""

    def __init__(
        self,
        *,
        human_monitor: HumanPriorityMonitor | None = None,
        enable_input_hooks: bool = False,
        enable_live_overlay: bool = True,
        agent_desktop: AgentDesktopBridge | None = None,
    ) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32DesktopPlatform requires Windows")

        self._enable_dpi_awareness()
        self._frame_seq = 0
        self._display_gen = 1
        self._last_displays: tuple[DisplayIdentity, ...] = ()
        self._held_buttons: set[MouseButton] = set()
        self._held_vks: set[int] = set()
        self._enable_live_overlay = enable_live_overlay
        self._overlay = Win32OverlayWindow()
        self._agent_desktop = agent_desktop or AgentDesktopBridge()
        self._hook: Win32PhysicalInputHook | None = None
        if enable_input_hooks and human_monitor is not None:
            self._hook = Win32PhysicalInputHook(human_monitor)
            self._hook.start()

    @staticmethod
    def _enable_dpi_awareness() -> None:
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            if shcore is not None:
                try:
                    shcore.SetProcessDpiAwareness(2)
                except (AttributeError, OSError):
                    pass

    @property
    def platform_name(self) -> str:
        return "win32"

    @staticmethod
    def is_interactive_desktop() -> bool:
        """Return True if the current process has read access to the active interactive input desktop."""
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.CloseDesktop.restype = wintypes.BOOL
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        h_desk = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not h_desk:
            return False
        user32.CloseDesktop(h_desk)
        return True

    def list_displays(self) -> tuple[DisplayIdentity, ...]:
        monitors: list[DisplayIdentity] = []
        idx_counter = 0

        def _cb(
            h_mon: int,
            _hdc: int,
            _lprect: Any,
            _lparam: int,
        ) -> int:
            nonlocal idx_counter
            idx_counter += 1
            mi = MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if not user32.GetMonitorInfoW(wintypes.HMONITOR(h_mon), ctypes.byref(mi)):
                return 1
            rc = mi.rcMonitor
            w = max(1, rc.right - rc.left)
            h = max(1, rc.bottom - rc.top)
            is_primary = bool(mi.dwFlags & 1)
            scale = 1.0
            if shcore is not None:
                dpi_x = wintypes.UINT(96)
                dpi_y = wintypes.UINT(96)
                try:
                    if (
                        shcore.GetDpiForMonitor(
                            wintypes.HMONITOR(h_mon),
                            0,
                            ctypes.byref(dpi_x),
                            ctypes.byref(dpi_y),
                        )
                        == 0
                    ):
                        scale = round(dpi_x.value / 96.0, 4)
                except (AttributeError, OSError):
                    pass
            monitors.append(
                DisplayIdentity(
                    display_id=idx_counter,
                    name=mi.szDevice,
                    x=rc.left,
                    y=rc.top,
                    width=w,
                    height=h,
                    scale=scale,
                    is_primary=is_primary,
                )
            )
            return 1

        proc = MONITORENUMPROC(_cb)
        user32.EnumDisplayMonitors(None, None, proc, 0)
        if not monitors:
            vw = max(1, user32.GetSystemMetrics(0))
            vh = max(1, user32.GetSystemMetrics(1))
            monitors.append(
                DisplayIdentity(
                    display_id=1, name="DISPLAY1", x=0, y=0, width=vw, height=vh, is_primary=True
                )
            )

        result = tuple(monitors)
        if self._last_displays and (
            len(result) != len(self._last_displays)
            or any(not a.matches_geometry(b) for a, b in zip(result, self._last_displays))
        ):
            self._display_gen += 1
        self._last_displays = result
        return result

    def get_cursor_position(self) -> tuple[int, int]:
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return (int(pt.x), int(pt.y))

    def get_foreground_window(self) -> WindowIdentity | None:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None

        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title_buf, 512)
        title = title_buf.value

        exe_path = ""
        start_ns = 0
        is_elevated_or_unreadable = False
        h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if h_proc:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                sz = wintypes.DWORD(1024)
                if kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(sz)):
                    exe_path = buf.value
                c_time = wintypes.FILETIME()
                e_time = wintypes.FILETIME()
                k_time = wintypes.FILETIME()
                u_time = wintypes.FILETIME()
                if kernel32.GetProcessTimes(
                    h_proc,
                    ctypes.byref(c_time),
                    ctypes.byref(e_time),
                    ctypes.byref(k_time),
                    ctypes.byref(u_time),
                ):
                    ticks_100ns = (c_time.dwHighDateTime << 32) | c_time.dwLowDateTime
                    start_ns = ticks_100ns * 100
            finally:
                kernel32.CloseHandle(h_proc)
        else:
            # UIPI / elevated system process (e.g., Consent.exe / admin window)
            is_elevated_or_unreadable = True

        proc_name = os.path.basename(exe_path) if exe_path else f"pid_{pid.value}"
        return WindowIdentity(
            handle=int(hwnd),
            pid=int(pid.value),
            process_start_ns=start_ns,
            process_name=proc_name,
            bundle_or_exe=exe_path or proc_name,
            title=title,
            is_elevated_or_secure=is_elevated_or_unreadable,
        )

    def _capture_monitor_bgra(self, disp: DisplayIdentity) -> bytes:
        hdc_screen = user32.GetDC(None)
        if not hdc_screen:
            raise RuntimeError("GetDC(NULL) failed")
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, disp.width, disp.height)
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = gdi32.BitBlt(
                hdc_mem,
                0,
                0,
                disp.width,
                disp.height,
                hdc_screen,
                disp.x,
                disp.y,
                SRCCOPY,
            )
            if not ok:
                raise RuntimeError("GDI BitBlt screen capture failed (desktop locked or UAC secure desktop active)")
            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = disp.width
            bmi.bmiHeader.biHeight = -disp.height  # Top-down scanlines
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB
            buf_len = disp.width * disp.height * 4
            buf = ctypes.create_string_buffer(buf_len)
            rows = gdi32.GetDIBits(
                hdc_mem, hbmp, 0, disp.height, buf, ctypes.byref(bmi), DIB_RGB_COLORS
            )
            if rows != disp.height:
                raise RuntimeError(f"GetDIBits returned {rows} rows, expected {disp.height}")
            return buf.raw
        finally:
            gdi32.SelectObject(hdc_mem, old_obj)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)

    def capture_frame(
        self,
        *,
        display_id: int | None = None,
        max_width: int = 1280,
        composite_pip: bool = True,
        composite_cursor: bool = True,
    ) -> FrameObservation:
        # 1. Pre-capture Identity Sandwich read
        pre_displays = self.list_displays()
        cx, cy = self.get_cursor_position()

        active = pre_displays[0]
        if display_id is not None:
            matched = [d for d in pre_displays if d.display_id == display_id]
            if not matched:
                raise ValueError(f"Requested display_id={display_id} does not exist")
            active = matched[0]
        else:
            for d in pre_displays:
                if d.contains_point(cx, cy):
                    active = d
                    break

        t_mono = time.monotonic()
        t_ntp = time.time()
        bgra = self._capture_monitor_bgra(active)

        # 2. Post-capture Identity Sandwich verification
        post_displays = self.list_displays()
        post_match = [d for d in post_displays if d.display_id == active.display_id]
        if not post_match or not active.matches_geometry(post_match[0]):
            raise RuntimeError(
                "Display Identity Sandwich failed: monitor geometry changed mid-capture; discarding bytes"
            )

        pic_w = min(max_width, active.width) if max_width > 0 else active.width
        pic_h = max(1, round(active.height * (pic_w / active.width)))
        rgb = downscale_bgra_to_rgb24(bgra, active.width, active.height, pic_w, pic_h)

        # 3. Multi-Display PiP thumbnail compositing (Skydive red-outline mouse display design)
        thumbnails: list[ThumbnailRegion] = []
        if composite_pip and len(pre_displays) > 1:
            thumb_w = max(48, pic_w // 8)
            margin = 8
            x_cursor = pic_w - margin
            for disp in reversed(pre_displays):
                thumb_h = max(28, round(disp.height * (thumb_w / disp.width)))
                tx = x_cursor - thumb_w
                ty = margin
                x_cursor = tx - margin
                if tx < 0 or ty + thumb_h > pic_h:
                    break
                if disp.display_id == active.display_id:
                    t_rgb = downscale_bgra_to_rgb24(bgra, active.width, active.height, thumb_w, thumb_h)
                else:
                    sec_bgra = self._capture_monitor_bgra(disp)
                    t_rgb = downscale_bgra_to_rgb24(sec_bgra, disp.width, disp.height, thumb_w, thumb_h)
                for row in range(thumb_h):
                    dst_off = ((ty + row) * pic_w + tx) * 3
                    src_off = row * thumb_w * 3
                    rgb[dst_off : dst_off + thumb_w * 3] = t_rgb[src_off : src_off + thumb_w * 3]
                border_col = (239, 68, 68) if disp.contains_point(cx, cy) else (203, 213, 225)
                draw_rect_border_rgb24(rgb, pic_w, pic_h, tx, ty, thumb_w, thumb_h, border_col, 2)
                thumbnails.append(
                    ThumbnailRegion(
                        display_id=disp.display_id, x=tx, y=ty, width=thumb_w, height=thumb_h
                    )
                )
            thumbnails.reverse()

        # 4. Composite cursor arrow into model video frame
        if composite_cursor and active.contains_point(cx, cy):
            rel_x = round((cx - active.x) * (pic_w / active.width))
            rel_y = round((cy - active.y) * (pic_h / active.height))
            draw_cursor_marker_rgb24(rgb, pic_w, pic_h, rel_x, rel_y)

        png_bytes = encode_rgb24_to_png(bytes(rgb), pic_w, pic_h)
        self._frame_seq += 1
        fg_win = self.get_foreground_window()

        return FrameObservation(
            frame_seq=self._frame_seq,
            display_generation=self._display_gen,
            capture_monotonic_sec=t_mono,
            capture_ntp_sec=t_ntp,
            active_display=active,
            image_bytes=png_bytes,
            media_type="image/png",
            picture_width=pic_w,
            picture_height=pic_h,
            cursor_x=cx,
            cursor_y=cy,
            foreground_window=fg_win,
            pip_thumbnails=tuple(thumbnails),
            frame_hash=compute_frame_digest(png_bytes),
        )

    def _send_inputs(self, packets: list[INPUT]) -> None:
        if not packets:
            return
        arr_type = INPUT * len(packets)
        arr = arr_type(*packets)
        sent = user32.SendInput(len(packets), arr, ctypes.sizeof(INPUT))
        if sent != len(packets):
            err = ctypes.get_last_error()
            raise RuntimeError(
                f"Win32 SendInput dispatched {sent}/{len(packets)} events (WinError {err}; target window may be elevated via UIPI)"
            )

    def _desktop_to_normalized_virtual(self, desktop_x: int, desktop_y: int) -> tuple[int, int]:
        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = max(2, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = max(2, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        nx = round(((desktop_x - vx) * 65535) / (vw - 1))
        ny = round(((desktop_y - vy) * 65535) / (vh - 1))
        return max(0, min(65535, nx)), max(0, min(65535, ny))

    def _emit_mouse_move_instant(self, desktop_x: int, desktop_y: int) -> None:
        nx, ny = self._desktop_to_normalized_virtual(desktop_x, desktop_y)
        pkt = INPUT(type=INPUT_MOUSE)
        pkt.mi = MOUSEINPUT(
            dx=nx,
            dy=ny,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC,
        )
        self._send_inputs([pkt])

    def move_pointer(
        self,
        desktop_x: int,
        desktop_y: int,
        *,
        speed_pts_per_sec: float | None = None,
    ) -> None:
        if speed_pts_per_sec is None or speed_pts_per_sec >= 8000:
            self._emit_mouse_move_instant(desktop_x, desktop_y)
            return

        start_x, start_y = self.get_cursor_position()
        dist = math.hypot(desktop_x - start_x, desktop_y - start_y)
        if dist < 2.0:
            self._emit_mouse_move_instant(desktop_x, desktop_y)
            return

        duration = min(1.5, dist / max(50.0, speed_pts_per_sec))
        steps = max(2, min(90, round(duration * 120)))
        step_dt = duration / steps
        for step in range(1, steps + 1):
            t = step / steps
            # Cubic smoothstep interpolation for fluid human-like drag kinematics
            ease = t * t * (3.0 - 2.0 * t)
            ix = round(start_x + (desktop_x - start_x) * ease)
            iy = round(start_y + (desktop_y - start_y) * ease)
            self._emit_mouse_move_instant(ix, iy)
            if step < steps and step_dt > 0:
                time.sleep(step_dt)

    def mouse_button(self, button: MouseButton, *, down: bool) -> None:
        flag_map = {
            (MouseButton.LEFT, True): MOUSEEVENTF_LEFTDOWN,
            (MouseButton.LEFT, False): MOUSEEVENTF_LEFTUP,
            (MouseButton.RIGHT, True): MOUSEEVENTF_RIGHTDOWN,
            (MouseButton.RIGHT, False): MOUSEEVENTF_RIGHTUP,
            (MouseButton.MIDDLE, True): MOUSEEVENTF_MIDDLEDOWN,
            (MouseButton.MIDDLE, False): MOUSEEVENTF_MIDDLEUP,
        }
        pkt = INPUT(type=INPUT_MOUSE)
        pkt.mi = MOUSEINPUT(
            dx=0,
            dy=0,
            mouseData=0,
            dwFlags=flag_map[(button, down)],
            time=0,
            dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC,
        )
        self._send_inputs([pkt])
        if down:
            self._held_buttons.add(button)
        else:
            self._held_buttons.discard(button)

    def click_pointer(self, button: MouseButton = MouseButton.LEFT, *, count: int = 1) -> None:
        for i in range(count):
            self.mouse_button(button, down=True)
            time.sleep(0.008)
            self.mouse_button(button, down=False)
            if i + 1 < count:
                time.sleep(0.035)

    def scroll_pointer(self, dy: int, dx: int = 0) -> None:
        packets: list[INPUT] = []
        if dy != 0:
            p = INPUT(type=INPUT_MOUSE)
            p.mi = MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=wintypes.DWORD(dy & 0xFFFFFFFF).value,
                dwFlags=MOUSEEVENTF_WHEEL,
                time=0,
                dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC,
            )
            packets.append(p)
        if dx != 0:
            p = INPUT(type=INPUT_MOUSE)
            p.mi = MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=wintypes.DWORD(dx & 0xFFFFFFFF).value,
                dwFlags=MOUSEEVENTF_HWHEEL,
                time=0,
                dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC,
            )
            packets.append(p)
        self._send_inputs(packets)

    def type_text(self, text: str, *, key_delay_sec: float = 0.00025) -> None:
        """Inject UTF-16 code units via KEYEVENTF_UNICODE with Skydive's 0.25 ms cadence."""
        utf16_bytes = text.encode("utf-16-le")
        code_units = [
            int.from_bytes(utf16_bytes[i : i + 2], "little")
            for i in range(0, len(utf16_bytes), 2)
        ]
        for unit in code_units:
            down = INPUT(type=INPUT_KEYBOARD)
            down.ki = KEYBDINPUT(
                wVk=0,
                wScan=unit,
                dwFlags=KEYEVENTF_UNICODE,
                time=0,
                dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC,
            )
            up = INPUT(type=INPUT_KEYBOARD)
            up.ki = KEYBDINPUT(
                wVk=0,
                wScan=unit,
                dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                time=0,
                dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC,
            )
            self._send_inputs([down, up])
            if key_delay_sec > 0:
                time.sleep(key_delay_sec)

    def press_hotkey(self, modifiers: tuple[str, ...], key: str) -> None:
        mod_vks = [_resolve_vk(m) for m in modifiers]
        key_vk = _resolve_vk(key)

        for vk in mod_vks:
            pkt = INPUT(type=INPUT_KEYBOARD)
            pkt.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC)
            self._send_inputs([pkt])
            self._held_vks.add(vk)

        kd = INPUT(type=INPUT_KEYBOARD)
        kd.ki = KEYBDINPUT(wVk=key_vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC)
        ku = INPUT(type=INPUT_KEYBOARD)
        ku.ki = KEYBDINPUT(
            wVk=key_vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC
        )
        self._send_inputs([kd, ku])

        for vk in reversed(mod_vks):
            pkt = INPUT(type=INPUT_KEYBOARD)
            pkt.ki = KEYBDINPUT(
                wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC
            )
            self._send_inputs([pkt])
            self._held_vks.discard(vk)

    def release_all_inputs(self) -> list[str]:
        released: list[str] = []
        for btn in list(self._held_buttons):
            try:
                self.mouse_button(btn, down=False)
            except RuntimeError:
                self._held_buttons.discard(btn)
            released.append(f"mouse:{btn.value}")
        for vk in list(self._held_vks):
            pkt = INPUT(type=INPUT_KEYBOARD)
            pkt.ki = KEYBDINPUT(
                wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=OPENSKYDIVE_INPUT_MAGIC
            )
            try:
                self._send_inputs([pkt])
            except RuntimeError:
                pass
            self._held_vks.discard(vk)
            released.append(f"vk:{hex(vk)}")
        return released

    def draw_overlay(
        self, shape: OverlayShape, *, display: DisplayIdentity | None = None
    ) -> None:
        if not self._enable_live_overlay:
            return
        disp = display or self.list_displays()[0]
        self._overlay.add_shape(shape, disp)

    def clear_overlays(self) -> None:
        self._overlay.clear()

    def list_overlays(self) -> list[OverlayShape]:
        return self._overlay.list_shapes()

    def set_agent_cursor(
        self,
        desktop_x: int | None,
        desktop_y: int | None,
        *,
        state: str = "Working",
        label: str = "",
    ) -> None:
        if self._enable_live_overlay:
            self._overlay.set_agent_cursor(desktop_x, desktop_y, state=state, label=label)

    def ax_snapshot(self, *, app_name: str | None = None) -> dict[str, Any]:
        return self._agent_desktop.snapshot(app_name=app_name)

    def ax_act(
        self, action: str, ref: str, *, value: str | None = None
    ) -> dict[str, Any]:
        return self._agent_desktop.act(action, ref, value=value)

    def doctor_diagnostics(self) -> dict[str, Any]:
        displays = self.list_displays()
        capture_ok = False
        capture_err = None
        try:
            obs = self.capture_frame(max_width=160, composite_pip=False)
            capture_ok = len(obs.image_bytes) > 64
        except Exception as exc:  # noqa: BLE001
            capture_err = str(exc)

        fg = self.get_foreground_window()
        return {
            "platform": "win32",
            "interactive_desktop": self.is_interactive_desktop(),
            "input_struct_bytes": ctypes.sizeof(INPUT),
            "displays": [d.to_dict() for d in displays],
            "cursor": list(self.get_cursor_position()),
            "foreground_window": (
                {
                    "process": fg.process_name,
                    "pid": fg.pid,
                    "title": fg.title,
                    "elevated_or_secure": fg.is_elevated_or_secure,
                }
                if fg
                else None
            ),
            "screen_capture": capture_ok,
            "screen_capture_error": capture_err,
            "agent_desktop_available": self._agent_desktop.is_available,
            "agent_desktop_path": self._agent_desktop.binary_path,
        }

    def close(self) -> None:
        self.release_all_inputs()
        if self._hook is not None:
            self._hook.stop()
        self._overlay.close()
