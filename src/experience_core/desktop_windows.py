"""Windows 窗口装饰与托盘；只在调用时接入系统，不启动第二个后台。"""

from __future__ import annotations

import ctypes
import os
import tkinter as tk
from collections import deque
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass


@dataclass(frozen=True)
class ScreenWorkArea:
    left: int
    top: int
    right: int
    bottom: int


def screen_work_area(widget: tk.Misc, x: int, y: int) -> ScreenWorkArea:
    """取指针所在显示器的可用区域，排除任务栏并保留负屏幕坐标。"""
    if os.name == "nt":

        class MonitorInfo(ctypes.Structure):
            _fields_ = [
                ("size", wintypes.DWORD),
                ("monitor", wintypes.RECT),
                ("work", wintypes.RECT),
                ("flags", wintypes.DWORD),
            ]

        user = ctypes.WinDLL("user32")
        user.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        user.MonitorFromPoint.restype = wintypes.HANDLE
        user.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
        user.GetMonitorInfoW.restype = wintypes.BOOL
        monitor = user.MonitorFromPoint(wintypes.POINT(x, y), 2)
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        if monitor and user.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return ScreenWorkArea(info.work.left, info.work.top, info.work.right, info.work.bottom)
    return ScreenWorkArea(0, 0, widget.winfo_screenwidth(), widget.winfo_screenheight())


def system_is_dark() -> bool:
    """只读取当前用户的应用主题，不修改 Windows 设置。"""
    if os.name != "nt":
        return True
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return bool(value == 0)
    except OSError:
        return True


def input_method_active(widget: tk.Misc) -> bool:
    """输入法仍有组合文本时，回车留给输入法，不提交对话。"""
    if os.name != "nt":
        return False
    imm = ctypes.WinDLL("imm32")
    imm.ImmGetContext.argtypes = [wintypes.HWND]
    imm.ImmGetContext.restype = wintypes.HANDLE
    imm.ImmGetCompositionStringW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    imm.ImmGetCompositionStringW.restype = ctypes.c_long
    imm.ImmReleaseContext.argtypes = [wintypes.HWND, wintypes.HANDLE]
    imm.ImmReleaseContext.restype = wintypes.BOOL
    handle = widget.winfo_id()
    context = imm.ImmGetContext(handle)
    if not context:
        return False
    try:
        return bool(imm.ImmGetCompositionStringW(context, 8, None, 0) > 0)
    finally:
        imm.ImmReleaseContext(handle, context)


def show_without_focus(root: tk.Toplevel) -> None:
    if os.name != "nt":
        root.deiconify()
        return
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetWindowLongW.restype = ctypes.c_long
    user.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user.SetWindowLongW.restype = ctypes.c_long
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.ShowWindow.restype = wintypes.BOOL
    user.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user.SetWindowPos.restype = wintypes.BOOL
    handle = _window_handle(root)
    # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW，窗口出现和点击都不抢走输入焦点。
    style = user.GetWindowLongW(handle, -20)
    user.SetWindowLongW(handle, -20, style | 0x08000000 | 0x80)
    root.deiconify()
    user.ShowWindow(handle, 4)  # SW_SHOWNOACTIVATE。
    user.SetWindowPos(handle, -1, 0, 0, 0, 0, 0x53)  # 不移动、不改变大小、不激活。


def register_frontend_window(root: tk.Toplevel) -> None:
    """无标题栏前台仍是可发现的普通窗口；不作用于后台根或临时提醒。"""
    if os.name != "nt":
        return
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetWindowLongW.restype = ctypes.c_long
    user.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user.SetWindowLongW.restype = ctypes.c_long
    user.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user.SetWindowPos.restype = wintypes.BOOL
    handle = _window_handle(root)
    style = user.GetWindowLongW(handle, -20)
    user.SetWindowLongW(handle, -20, (style & ~0x80) | 0x40000)  # TOOLWINDOW -> APPWINDOW。
    user.SetWindowPos(handle, None, 0, 0, 0, 0, 0x37)  # 更新框架属性，但不激活或移动。


def play_reminder_sound() -> None:
    if os.name == "nt":
        import winsound

        winsound.MessageBeep(winsound.MB_OK)


def _short_caption(text: str, units: int) -> str:
    result: list[str] = []
    used = 0
    for char in text:
        used += 2 if ord(char) > 0xFFFF else 1
        if used > units:
            break
        result.append(char)
    return "".join(result)


def _window_handle(root: tk.Misc) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    return int(user32.GetAncestor(root.winfo_id(), 2))  # GA_ROOT：Tk 外层原生窗口。


class _NotifyIconData(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class DesktopTray:
    """在 Tk 主线程拥有一个托盘图标，close 必须先于 root.destroy 调用。"""

    def __init__(self, root: tk.Tk, actions: tuple[tuple[str, Callable[[], None]], ...]) -> None:
        if os.name != "nt":
            raise OSError("当前桌面托盘仅支持 Windows")
        self.root, self.actions = root, actions
        self._pending: deque[int] = deque()
        self._timer: str | None = None
        self._closed = False
        self.available = False
        self._notification_click: Callable[[], None] | None = None
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self._bind_functions()
        self._handle = _window_handle(root)
        self._message = 0x8001  # WM_APP + 1。
        self._taskbar_created = int(self._user32.RegisterWindowMessageW("TaskbarCreated"))
        # 使用独立的黑底日历图标，不依赖图片库或磁盘资源。
        pixels = bytearray()
        for y in range(32):
            for x in range(32):
                calendar = (7 <= x <= 24 and y in (7, 12, 24)) or (x in (7, 24) and 7 <= y <= 24)
                marker = 12 <= x <= 17 and 16 <= y <= 20
                shade = 230 if calendar or marker else 24
                pixels.extend((shade, shade, shade, 255))
        mask = (ctypes.c_ubyte * 128)()
        color = (ctypes.c_ubyte * len(pixels)).from_buffer_copy(pixels)
        self._icon = self._user32.CreateIcon(None, 32, 32, 1, 32, mask, color)
        if not self._icon:
            raise ctypes.WinError(ctypes.get_last_error())
        self._data = _NotifyIconData()
        self._data.cbSize = ctypes.sizeof(_NotifyIconData)
        self._data.hWnd = self._handle
        self._data.uID = 1
        self._data.uFlags = 1 | 2 | 4  # NIF_MESSAGE | NIF_ICON | NIF_TIP。
        self._data.uCallbackMessage = self._message
        self._data.hIcon = self._icon
        self._data.szTip = "Experience Core · 后台运行中，点击打开日程"
        self._callback = self._proc_type(self._window_proc)
        ctypes.set_last_error(0)
        self._original_proc = int(self._set_proc(self._handle, -4, self._callback) or 0)
        if not self._original_proc:
            self._user32.DestroyIcon(self._icon)
            raise ctypes.WinError(ctypes.get_last_error())
        if not self._shell32.Shell_NotifyIconW(0, ctypes.byref(self._data)):
            self.close()
            raise OSError("无法创建 Experience Core 托盘入口")
        self.available = True
        self._timer = root.after(100, self._drain)

    def _bind_functions(self) -> None:
        self._proc_type = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        )
        user = self._user32
        self._set_proc = (
            user.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.SetWindowLongW
        )
        self._set_proc.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        self._set_proc.restype = ctypes.c_ssize_t
        user.CallWindowProcW.argtypes = [
            ctypes.c_void_p,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user.CallWindowProcW.restype = ctypes.c_ssize_t
        user.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user.RegisterWindowMessageW.restype = wintypes.UINT
        user.CreateIcon.argtypes = [
            wintypes.HINSTANCE,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_byte,
            ctypes.c_byte,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        user.CreateIcon.restype = wintypes.HICON
        user.DestroyIcon.argtypes = [wintypes.HICON]
        user.DestroyIcon.restype = wintypes.BOOL
        user.CreatePopupMenu.restype = wintypes.HMENU
        user.AppendMenuW.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_size_t,
            wintypes.LPCWSTR,
        ]
        user.AppendMenuW.restype = wintypes.BOOL
        user.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            ctypes.c_void_p,
        ]
        user.TrackPopupMenu.restype = wintypes.UINT
        user.DestroyMenu.argtypes = [wintypes.HMENU]
        user.DestroyMenu.restype = wintypes.BOOL
        user.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user.GetCursorPos.restype = wintypes.BOOL
        user.SetForegroundWindow.argtypes = [wintypes.HWND]
        user.SetForegroundWindow.restype = wintypes.BOOL
        user.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user.PostMessageW.restype = wintypes.BOOL
        self._shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NotifyIconData)]
        self._shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    def _window_proc(self, handle: int, message: int, wparam: int, lparam: int) -> int:
        if message == self._message:
            if lparam in (0x0202, 0x0400, 0x0401):  # 左键、键盘选择。
                self._pending.append(1)
            elif lparam in (0x0205, 0x007B):  # 右键、上下文菜单。
                self._pending.append(0)
            elif lparam == 0x0405:  # NIN_BALLOONUSERCLICK。
                self._pending.append(-1)
            return 0
        if message == self._taskbar_created:
            self.available = bool(self._shell32.Shell_NotifyIconW(0, ctypes.byref(self._data)))
            return 0
        return int(
            self._user32.CallWindowProcW(self._original_proc, handle, message, wparam, lparam)
        )

    def _menu(self) -> int:
        menu = self._user32.CreatePopupMenu()
        if not menu:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            for index, (label, _) in enumerate(self.actions, 1):
                if not self._user32.AppendMenuW(menu, 0, index, label):
                    raise ctypes.WinError(ctypes.get_last_error())
            point = wintypes.POINT()
            if not self._user32.GetCursorPos(ctypes.byref(point)):
                raise ctypes.WinError(ctypes.get_last_error())
            self._user32.SetForegroundWindow(self._handle)
            # TPM_RETURNCMD | TPM_RIGHTBUTTON：由 Tk 主循环稍后执行动作。
            return int(
                self._user32.TrackPopupMenu(menu, 0x0102, point.x, point.y, 0, self._handle, None)
            )
        finally:
            self._user32.DestroyMenu(menu)
            self._user32.PostMessageW(self._handle, 0, 0, 0)

    def _drain(self) -> None:
        self._timer = None
        try:
            while self._pending and not self._closed:
                command = self._pending.popleft()
                if command == -1:
                    if self._notification_click is not None:
                        self._notification_click()
                    continue
                if command == 0:
                    command = self._menu()
                if 1 <= command <= len(self.actions):
                    self.actions[command - 1][1]()
        finally:
            if not self._closed:
                self._timer = self.root.after(100, self._drain)

    def notify(self, title: str, body: str, on_click: Callable[[], None]) -> None:
        """交给 Windows 托盘通知通道；音效由上层统一发出一次。"""
        if self._closed or not self.available:
            raise OSError("系统托盘通知不可用")
        self._data.uFlags = 0x10 | 0x40  # NIF_INFO | NIF_REALTIME。
        self._data.szInfoTitle = _short_caption(title, 63)
        self._data.szInfo = _short_caption(body, 255)
        self._data.dwInfoFlags = 1 | 0x10 | 0x80  # INFO、静音、尊重系统静默期。
        self._notification_click = on_click
        try:
            if not self._shell32.Shell_NotifyIconW(1, ctypes.byref(self._data)):
                raise OSError("Windows 未接受系统通知")
        finally:
            self._data.uFlags = 1 | 2 | 4

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.available = False
        if self._timer is not None:
            self.root.after_cancel(self._timer)
            self._timer = None
        self._shell32.Shell_NotifyIconW(2, ctypes.byref(self._data))
        self._set_proc(self._handle, -4, self._original_proc)
        self._user32.DestroyIcon(self._icon)
