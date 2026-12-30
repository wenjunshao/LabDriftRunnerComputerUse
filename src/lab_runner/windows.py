import ctypes
import math
import os
import struct
import time
import zlib
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .runtime import MAX_WAIT_SECONDS


class FocusLost(RuntimeError):
    def __init__(self, message: str, *, foreground_hwnd: int | None = None):
        super().__init__(message)
        self.foreground_hwnd = foreground_hwnd


@dataclass
class Window:
    hwnd: int
    title: str
    process: str


@dataclass
class Screen:
    width: int
    height: int
    png: bytes
    window: Window
    safe_top: int = 0

class WindowsDriver:
    browsers = {"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "chromium.exe"}

    def __init__(self, redact_top: int = 110):
        if os.name != "nt":
            raise RuntimeError("浏览器驱动只支持 Windows；可在其他系统使用纯协议测试。")
        self.redact_top = redact_top
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        self.dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
        self._signatures()

    def _signatures(self):
        u, k, g = self.user, self.kernel, self.gdi
        for name, args, result in (
            ("EnumWindows", [ctypes.c_void_p, wintypes.LPARAM], wintypes.BOOL),
            ("GetWindowTextW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            ("GetWindow", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            ("IsWindow", [wintypes.HWND], wintypes.BOOL),
            ("IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
            ("IsIconic", [wintypes.HWND], wintypes.BOOL),
            ("GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            ("GetForegroundWindow", [], wintypes.HWND),
            ("SetForegroundWindow", [wintypes.HWND], wintypes.BOOL),
            ("ShowWindow", [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
            ("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
            ("GetDC", [wintypes.HWND], wintypes.HDC),
            ("ReleaseDC", [wintypes.HWND, wintypes.HDC], ctypes.c_int),
            ("GetSystemMetrics", [ctypes.c_int], ctypes.c_int),
            ("SetProcessDPIAware", [], wintypes.BOOL),
            ("SetCursorPos", [ctypes.c_int, ctypes.c_int], wintypes.BOOL),
            ("GetCursorPos", [ctypes.POINTER(wintypes.POINT)], wintypes.BOOL),
            ("mouse_event", [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t], None),
            ("keybd_event", [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t], None),
            ("VkKeyScanW", [wintypes.WCHAR], ctypes.c_short),
            ("MapVirtualKeyW", [wintypes.UINT, wintypes.UINT], wintypes.UINT),
            ("SendInput", [wintypes.UINT, ctypes.c_void_p, ctypes.c_int], wintypes.UINT),
        ):
            getattr(u, name).argtypes, getattr(u, name).restype = args, result
        if hasattr(u, "SetThreadDpiAwarenessContext"):
            u.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            u.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        else:
            u.SetProcessDPIAware()
        self.dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        self.dwm.DwmGetWindowAttribute.restype = ctypes.c_int
        for name, args, result in (
            ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            ("QueryFullProcessImageNameW", [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ):
            getattr(k, name).argtypes, getattr(k, name).restype = args, result
        for name, args, result in (
            ("CreateCompatibleDC", [wintypes.HDC], wintypes.HDC),
            ("CreateCompatibleBitmap", [wintypes.HDC, ctypes.c_int, ctypes.c_int], wintypes.HBITMAP),
            ("SelectObject", [wintypes.HDC, wintypes.HGDIOBJ], wintypes.HGDIOBJ),
            ("BitBlt", [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD], wintypes.BOOL),
            ("GetDIBits", [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT], ctypes.c_int),
            ("DeleteObject", [wintypes.HGDIOBJ], wintypes.BOOL),
            ("DeleteDC", [wintypes.HDC], wintypes.BOOL),
        ):
            getattr(g, name).argtypes, getattr(g, name).restype = args, result

    def process_name(self, pid: int) -> str:
        process = self.kernel.OpenProcess(0x1000, False, pid)
        if not process:
            return ""
        try:
            name = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(name))
            if self.kernel.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(size)):
                return Path(name.value).name.lower()
            return ""
        finally:
            self.kernel.CloseHandle(process)

    def describe_window(self, hwnd: int | None) -> dict:
        if not hwnd or not self.user.IsWindow(hwnd):
            return {}
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        window_class = ctypes.create_unicode_buffer(256)
        self.user.GetClassNameW(hwnd, window_class, len(window_class))
        return {"pid": pid.value, "process": self.process_name(pid.value),
                "class": window_class.value, "owner_hwnd": self.user.GetWindow(hwnd, 4) or 0}  # GW_OWNER

    def windows(self, *, process_id: int | None = None) -> list[Window]:
        result = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def enum(hwnd, _):
            if not self.user.IsWindowVisible(hwnd):
                return True
            title = ctypes.create_unicode_buffer(512)
            self.user.GetWindowTextW(hwnd, title, len(title))
            if not title.value:
                return True
            pid = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if process_id is not None and pid.value != process_id:
                return True
            executable = self.process_name(pid.value)
            if executable in self.browsers:
                result.append(Window(hwnd, title.value, executable))
            return True

        if not self.user.EnumWindows(enum, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    def select(self, title: str | None) -> Window:
        windows = self.windows()
        if title:
            matches = [w for w in windows if title.casefold() in w.title.casefold()]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise RuntimeError("多个浏览器窗口匹配；请用 lab windows 查看后提供更精确的 --window")
            raise RuntimeError(f"未找到浏览器窗口：{title}；请运行 lab windows")
        if len(windows) == 1:
            return windows[0]
        if not windows:
            raise RuntimeError("未找到可见浏览器窗口；请打开实验页面或提供 --url")
        raise RuntimeError("有多个浏览器窗口；请用 lab windows 查看后指定 --window")

    def foreground_browser(self) -> Window | None:
        foreground = self.user.GetForegroundWindow()
        return next((window for window in self.windows() if window.hwnd == foreground), None)

    def maximize(self, window: Window):
        self.user.ShowWindow(window.hwnd, 3)  # SW_MAXIMIZE

    def focus(self, window: Window):
        if self.user.IsIconic(window.hwnd):
            self.user.ShowWindow(window.hwnd, 9)
        if not self.user.SetForegroundWindow(window.hwnd):
            raise RuntimeError("无法聚焦目标浏览器；请先手动将浏览器置于前台")
        time.sleep(0.2)

    def rect(self, window: Window) -> tuple[int, int, int, int]:
        rect = wintypes.RECT()
        if self.dwm.DwmGetWindowAttribute(window.hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
            return rect.left, rect.top, rect.right, rect.bottom
        if not self.user.GetWindowRect(window.hwnd, ctypes.byref(rect)):
            raise RuntimeError("无法读取浏览器窗口边界")
        return rect.left, rect.top, rect.right, rect.bottom

    def require_foreground(self, window: Window):
        foreground = self.user.GetForegroundWindow()
        if foreground != window.hwnd:
            raise FocusLost("目标浏览器已失焦；已停止动作", foreground_hwnd=foreground or 0)

    def capture(self, window: Window) -> Screen:
        self.require_foreground(window)
        left, top, right, bottom = self.rect(window)
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            raise RuntimeError("浏览器窗口尺寸无效")
        screen = self.user.GetDC(0)
        memory = self.gdi.CreateCompatibleDC(screen)
        bitmap = self.gdi.CreateCompatibleBitmap(screen, width, height)
        old = self.gdi.SelectObject(memory, bitmap)
        try:
            if not self.gdi.BitBlt(memory, 0, 0, width, height, screen, left, top, 0xCC0020):
                raise ctypes.WinError(ctypes.get_last_error())
            header = BITMAPINFOHEADER()
            header.biSize = ctypes.sizeof(header)
            header.biWidth, header.biHeight = width, -height
            header.biPlanes, header.biBitCount, header.biCompression = 1, 24, 0
            stride = ((width * 3 + 3) // 4) * 4
            buffer = ctypes.create_string_buffer(stride * height)
            if not self.gdi.GetDIBits(memory, bitmap, 0, height, buffer, ctypes.byref(header), 0):
                raise ctypes.WinError(ctypes.get_last_error())
            self.require_foreground(window)
            pixels = buffer.raw
            safe_top = min(max(0, self.redact_top), height)
            if safe_top:
                pixels = bytes(stride * safe_top) + pixels[stride * safe_top:]
            return Screen(width, height, png(width, height, stride, pixels), window, safe_top)
        finally:
            self.gdi.SelectObject(memory, old)
            self.gdi.DeleteObject(bitmap)
            self.gdi.DeleteDC(memory)
            self.user.ReleaseDC(0, screen)

    def action(self, window: Window, action: dict, screen: Screen):
        kind = action.get("type")
        if kind == "wait":
            duration = action.get("duration", 1)
            if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                    or not math.isfinite(duration) or duration <= 0):
                raise ValueError("等待时间必须是有限正数")
            time.sleep(min(float(duration), MAX_WAIT_SECONDS))
            return
        if kind == "screenshot":
            return
        self.require_foreground(window)
        if kind == "type":
            self.type_text(action.get("text", ""))
            return
        if kind == "keypress":
            keys = action.get("keys", [])
            if isinstance(keys, str):
                keys = [keys]
            codes = key_codes(keys)
            for code, scan, flags in codes:
                self.send_key(code, scan, flags)
            for code, scan, flags in reversed(codes):
                self.send_key(code, scan, flags | 2)
            return
        if kind == "scroll":
            self.move(window, screen, action.get("x"), action.get("y"))
            amount = action.get("scroll_y", action.get("delta_y", 0))
            if amount:
                ticks = max(1, min(3, round(abs(float(amount)) / 100)))
                delta = -ticks * 120 if amount > 0 else ticks * 120
                self.user.mouse_event(0x0800, 0, 0, wintypes.DWORD(delta).value, 0)
            horizontal = action.get("scroll_x", action.get("delta_x", 0))
            if horizontal:
                ticks = max(1, min(3, round(abs(float(horizontal)) / 100)))
                delta = ticks * 120 if horizontal > 0 else -ticks * 120
                self.user.mouse_event(0x1000, 0, 0, wintypes.DWORD(delta).value, 0)
            return
        if kind == "move":
            self.move(window, screen, action.get("x"), action.get("y"))
            return
        if kind in {"click", "double_click"}:
            self.move(window, screen, action.get("x"), action.get("y"))
            down, up = mouse_buttons(action.get("button", "left"))
            for _ in range(2 if kind == "double_click" else 1):
                self.user.mouse_event(down, 0, 0, 0, 0)
                self.user.mouse_event(up, 0, 0, 0, 0)
            return
        if kind == "drag":
            path = action.get("path", [])
            if len(path) < 2:
                raise ValueError("拖拽动作需要至少两个点")
            self.move(window, screen, path[0].get("x"), path[0].get("y"))
            self.user.mouse_event(2, 0, 0, 0, 0)
            try:
                for point in path[1:]:
                    self.move(window, screen, point.get("x"), point.get("y"))
                    time.sleep(0.05)
            finally:
                self.user.mouse_event(4, 0, 0, 0, 0)
            return
        raise ValueError(f"不支持的动作：{kind}")

    def move(self, window: Window, screen: Screen, x, y):
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            raise ValueError("动作缺少有效坐标")
        if not 0 <= x < screen.width or not 0 <= y < screen.height:
            raise ValueError("动作坐标超出浏览器截图")
        left, top, _, _ = self.rect(window)
        target_x, target_y = left + int(x), top + int(y)
        if not self.user.SetCursorPos(target_x, target_y):
            raise ctypes.WinError(ctypes.get_last_error())
        point = wintypes.POINT()
        if not self.user.GetCursorPos(ctypes.byref(point)) or abs(point.x - target_x) > 1 or abs(point.y - target_y) > 1:
            raise RuntimeError("Windows 未将鼠标定位到预期坐标；已停止动作")

    def type_text(self, text: str):
        if not isinstance(text, str):
            raise ValueError("输入动作必须包含文本")
        for character in text:
            if character.isascii() and (character.isprintable() or character in "\n\t"):
                key = {"\n": "ENTER", "\t": "TAB"}.get(character, character)
                codes = key_codes([key])
                if character.isupper():
                    codes.insert(0, (16, 0, 0))
                for code, scan, flags in codes:
                    self.send_key(code, scan, flags)
                for code, scan, flags in reversed(codes):
                    self.send_key(code, scan, flags | 2)
            else:
                encoded = character.encode("utf-16-le", errors="surrogatepass")
                for offset in range(0, len(encoded), 2):
                    unit = int.from_bytes(encoded[offset:offset + 2], "little")
                    for flags in (4, 6):
                        self.send_key(0, unit, flags)

    def send_key(self, code: int, scan: int, flags: int):
        event = INPUT()
        event.type = 1
        event.data.keyboard.wVk = code
        event.data.keyboard.wScan = scan
        event.data.keyboard.dwFlags = flags
        if not self.user.SendInput(1, ctypes.byref(event), ctypes.sizeof(event)):
            raise ctypes.WinError(ctypes.get_last_error())


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class INPUTDATA(ctypes.Union):
    _fields_ = [("mouse", MOUSEINPUT), ("keyboard", KEYBDINPUT), ("hardware", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("data", INPUTDATA)]


def png(width: int, height: int, stride: int, pixels: bytes) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)

    rows = b"".join(b"\0" + pixels[y * stride:y * stride + width * 3] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def mouse_buttons(button: str) -> tuple[int, int]:
    if button not in {"left", "right", "middle"}:
        raise ValueError(f"不支持的鼠标按钮：{button}")
    return {"left": (2, 4), "right": (8, 16), "middle": (32, 64)}[button]


def key_code(key: str) -> int:
    return key_event(key)[0]


def key_codes(keys: list[str]) -> list[tuple[int, int, int]]:
    if not isinstance(keys, list) or not keys:
        raise ValueError("按键动作必须包含至少一个键")
    result = []
    for item in keys:
        if not isinstance(item, str):
            raise ValueError("按键必须是字符串")
        parts = [item]
        if "+" in item and len(item) > 1:
            if item.endswith("++"):
                parts = item[:-2].split("+") + ["+"]
            elif item.endswith("+"):
                parts = item[:-1].split("+") + ["+"]
            else:
                parts = item.split("+")
        for part in parts:
            if part and part in "~!@#$%^&*()_+{}|:\"<>?":
                if (16, 0, 0) not in result:
                    result.append((16, 0, 0))
            event = key_event(part)
            if event not in result:
                result.append(event)
    return result


def key_event(key: str) -> tuple[int, int, int]:
    if not isinstance(key, str):
        raise ValueError("按键必须是字符串")
    if key == " ":
        return (32, 0, 0)
    key = key.strip().upper().replace(" ", "")
    special = {"ENTER": 13, "RETURN": 13, "TAB": 9, "ESC": 27, "ESCAPE": 27, "SPACE": 32,
               "BACKSPACE": 8, "DELETE": 46, "HOME": 36, "END": 35, "LEFT": 37, "UP": 38,
               "RIGHT": 39, "DOWN": 40, "CTRL": 17, "CONTROL": 17, "SHIFT": 16, "ALT": 18,
               "WIN": 91, "META": 91, "SUPER": 91, "PAGEUP": 33, "PAGEDOWN": 34, "INSERT": 45,
               "CAPSLOCK": 20, "NUMLOCK": 144, "SCROLLLOCK": 145, "PRINTSCREEN": 44,
               "SPACEBAR": 32, "ARROWLEFT": 37, "ARROWUP": 38, "ARROWRIGHT": 39, "ARROWDOWN": 40}
    if key in special:
        return (special[key], 0, 0)
    if key.startswith("F") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        return (111 + int(key[1:]), 0, 0)
    if len(key) == 1 and "A" <= key <= "Z":
        return (ord(key), 0, 0)
    if len(key) == 1 and "0" <= key <= "9":
        return (ord(key), 0, 0)
    if key.startswith("KEY"):
        return key_event(key[3:])
    punctuation = {"-": 189, "=": 187, "[": 219, "]": 221, "\\": 220, ";": 186, "'": 222,
                   ",": 188, ".": 190, "/": 191, "`": 192}
    shifted = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8",
               "(": "9", ")": "0", "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";",
               '"': "'", "<": ",", ">": ".", "?": "/", "~": "`"}
    if key in punctuation:
        return (punctuation[key], 0, 0)
    if key in shifted:
        return key_event(shifted[key])
    if len(key) == 1 and ord(key) >= 128:
        return (0, ord(key), 4)
    raise ValueError(f"不支持的键：{key}")
