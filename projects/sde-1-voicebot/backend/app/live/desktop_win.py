"""See and control the Windows desktop: the Windows counterpart of ``desktop_portal.py``.

Same surface as the Linux helper, so ``screen.computer_task`` doesn't care which OS it is on:
    desk = WinDesktop()            # desk.sw, desk.sh = primary screen size in physical pixels
    png, w, h = desk.shot(1280)    # silent capture, downscaled to at most 1280 px wide
    desk.cmd(op="click", x=.., y=.., button="left", double=False)
    desk.cmd(op="move" | "scroll" | "type" | "key", ...)
    desk.close()

Standard library only (ctypes + zlib): GDI StretchBlt for capture, SendInput for mouse and
keys. No permission dialog exists on Windows, so nothing here runs unless a task calls it.
Windows blocks synthetic input into apps running as administrator (UIPI); those clicks are
silently dropped.
"""

from __future__ import annotations

import struct
import sys
import time
import zlib

# --------------------------------------------------------------------------- pure helpers
# (no Windows calls: unit-tested on every OS)


def bgra_to_rgb(bgra: bytes | bytearray, width: int, height: int) -> bytes:
    """Top-down 32-bit BGRA (GDI's DIB layout) -> packed 24-bit RGB."""
    n = width * height
    if len(bgra) < n * 4:
        raise ValueError("buffer too small")
    rgb = bytearray(n * 3)
    rgb[0::3] = bgra[2 : n * 4 : 4]
    rgb[1::3] = bgra[1 : n * 4 : 4]
    rgb[2::3] = bgra[0 : n * 4 : 4]
    return bytes(rgb)


def encode_png(rgb: bytes, width: int, height: int) -> bytes:
    """Packed 8-bit RGB -> PNG bytes (filter 0, zlib level 6)."""
    stride = width * 3
    if len(rgb) != stride * height:
        raise ValueError("size mismatch")
    raw = b"".join(b"\x00" + rgb[y * stride : (y + 1) * stride] for y in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data))
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def scaled_size(sw: int, sh: int, max_w: int, align: int = 1) -> tuple[int, int]:
    """Fit ``sw`` x ``sh`` into ``max_w`` wide; ``align`` rounds both sides to the vision model's
    patch grid (e.g. 32 for Qwen3.x) so its own preprocessing doesn't stretch the image."""
    w, h = (sw, sh) if sw <= max_w else (max_w, max(1, round(sh * max_w / sw)))
    if align > 1:
        w, h = (
            max(align, round(w / align) * align),
            max(align, round(h / align) * align),
        )
    return w, h


VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "space": 0x20,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "ctrl": 0x11, "control": 0x11, "shift": 0x10,
    "alt": 0x12, "super": 0x5B, "meta": 0x5B, "win": 0x5B, "windows": 0x5B, "cmd": 0x5B,
    "capslock": 0x14, "printscreen": 0x2C,
    **{f"f{i}": 0x70 + i - 1 for i in range(1, 13)},
}  # fmt: skip
# Keys that need KEYEVENTF_EXTENDEDKEY so they aren't read as numpad keys.
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}


def vk_for(name: str) -> int:
    """Key name from the model ('ctrl', 'l', 'f5', 'enter') -> Windows virtual-key code."""
    n = name.strip().lower()
    if n in VK:
        return VK[n]
    if len(n) == 1 and ("a" <= n <= "z" or "0" <= n <= "9"):
        return ord(n.upper())
    raise ValueError(f"unknown key {name!r}")


PASTE_OVER = 40  # characters: longer text is pasted instead of typed key by key


def utf16_units(text: str) -> list[int]:
    """Characters -> UTF-16 code units (emoji become surrogate pairs), as KEYEVENTF_UNICODE wants."""
    data = text.encode("utf-16-le")
    return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]


# --------------------------------------------------------------------------- Windows calls
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    ULONG_PTR = ctypes.c_size_t

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    class _BITMAPINFOHEADER(ctypes.Structure):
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

    # 64-bit handles: declare types so ctypes doesn't truncate them to int.
    _user32.GetDC.restype = wintypes.HDC
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.GetClipboardData.restype = wintypes.HANDLE
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002

    def _open_clipboard() -> None:
        for _ in range(20):  # another app may hold it for a moment
            if _user32.OpenClipboard(None):
                return
            time.sleep(0.02)
        raise OSError(ctypes.get_last_error(), "clipboard is busy")

    def get_clipboard_text() -> str | None:
        _open_clipboard()
        try:
            h = _user32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return None
            ptr = _kernel32.GlobalLock(h)
            try:
                return ctypes.wstring_at(ptr) if ptr else None
            finally:
                _kernel32.GlobalUnlock(h)
        finally:
            _user32.CloseClipboard()

    def set_clipboard_text(text: str) -> None:
        data = text.encode("utf-16-le") + b"\x00\x00"
        h = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        ptr = _kernel32.GlobalLock(h)
        ctypes.memmove(ptr, data, len(data))
        _kernel32.GlobalUnlock(h)
        _open_clipboard()
        try:
            _user32.EmptyClipboard()
            if not _user32.SetClipboardData(CF_UNICODETEXT, h):
                raise OSError(ctypes.get_last_error(), "SetClipboardData failed")
        finally:
            _user32.CloseClipboard()

    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    _gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
    _gdi32.SetBrushOrgEx.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
    ]
    _gdi32.StretchBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    _gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]

    INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
    KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x1, 0x2, 0x4
    MOUSE_FLAGS = {"left": (0x2, 0x4), "right": (0x8, 0x10), "middle": (0x20, 0x40)}
    MOUSEEVENTF_WHEEL = 0x800
    SRCCOPY, CAPTUREBLT, HALFTONE = 0x00CC0020, 0x40000000, 4

    def _dpi_aware() -> None:
        """Work in physical pixels, so screenshots and clicks line up at 125%/150% scaling."""
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)  # per-monitor
        except (OSError, AttributeError):
            _user32.SetProcessDPIAware()

    def _send(*inputs: "_INPUT") -> None:
        arr = (_INPUT * len(inputs))(*inputs)
        if _user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)) != len(inputs):
            raise OSError(ctypes.get_last_error(), "SendInput was blocked")

    def _key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> "_INPUT":
        i = _INPUT(type=INPUT_KEYBOARD)
        i.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
        return i

    def _mouse_input(flags: int, data: int = 0) -> "_INPUT":
        i = _INPUT(type=INPUT_MOUSE)
        i.mi = _MOUSEINPUT(
            dx=0,
            dy=0,
            mouseData=ctypes.c_ulong(data & 0xFFFFFFFF).value,
            dwFlags=flags,
            time=0,
            dwExtraInfo=0,
        )
        return i


class WinDesktop:
    """Capture and input on the primary monitor, for one screen task."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("WinDesktop only works on Windows")
        _dpi_aware()
        self.sw = _user32.GetSystemMetrics(0)
        self.sh = _user32.GetSystemMetrics(1)
        if not (self.sw and self.sh):
            raise OSError("no screen")

    # ---------------------------------------------------------------- see
    def shot(self, max_w: int = 1280, align: int = 1) -> tuple[bytes, int, int]:
        w, h = scaled_size(self.sw, self.sh, max_w, align)
        screen_dc = _user32.GetDC(None)
        mem_dc = _gdi32.CreateCompatibleDC(screen_dc)
        bmp = _gdi32.CreateCompatibleBitmap(screen_dc, w, h)
        old = _gdi32.SelectObject(mem_dc, bmp)
        try:
            _gdi32.SetStretchBltMode(mem_dc, HALFTONE)
            _gdi32.SetBrushOrgEx(mem_dc, 0, 0, None)
            if not _gdi32.StretchBlt(
                mem_dc,
                0,
                0,
                w,
                h,
                screen_dc,
                0,
                0,
                self.sw,
                self.sh,
                SRCCOPY | CAPTUREBLT,
            ):
                raise OSError("capture failed")
            hdr = _BITMAPINFOHEADER(
                biSize=ctypes.sizeof(_BITMAPINFOHEADER),
                biWidth=w,
                biHeight=-h,
                biPlanes=1,
                biBitCount=32,
                biCompression=0,
            )
            buf = ctypes.create_string_buffer(w * h * 4)
            if _gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(hdr), 0) != h:
                raise OSError("capture failed")
            return encode_png(bgra_to_rgb(buf.raw, w, h), w, h), w, h
        finally:
            _gdi32.SelectObject(mem_dc, old)
            _gdi32.DeleteObject(bmp)
            _gdi32.DeleteDC(mem_dc)
            _user32.ReleaseDC(None, screen_dc)

    # ---------------------------------------------------------------- act
    def move(self, x: float, y: float) -> None:
        _user32.SetCursorPos(int(round(x)), int(round(y)))

    def click(
        self, x: float, y: float, button: str = "left", double: bool = False
    ) -> None:
        self.move(x, y)
        time.sleep(0.05)
        down, up = MOUSE_FLAGS.get(button, MOUSE_FLAGS["left"])
        for _ in range(2 if double else 1):
            _send(_mouse_input(down))
            time.sleep(0.04)
            _send(_mouse_input(up))
            time.sleep(0.08)

    def scroll(self, x: float, y: float, steps: int) -> None:
        self.move(x, y)
        _send(_mouse_input(MOUSEEVENTF_WHEEL, -120 * int(steps)))  # + steps = down

    def key(self, keys: list[str]) -> None:
        vks = [vk_for(k) for k in keys]
        for vk in vks:
            _send(_key_input(vk, flags=KEYEVENTF_EXTENDEDKEY if vk in EXTENDED else 0))
            time.sleep(0.02)
        for vk in reversed(vks):
            _send(
                _key_input(
                    vk,
                    flags=KEYEVENTF_KEYUP
                    | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED else 0),
                )
            )
            time.sleep(0.02)

    def type(self, text: str) -> None:
        """Short text is typed key by key; longer text is pasted, because some apps (Windows 11
        Notepad) drop and repeat keys sent quickly. The user's clipboard text is put back after."""
        if len(text.rstrip("\n")) > PASTE_OVER:
            body = text.rstrip("\n")
            self._paste(body.replace("\n", "\r\n"))
            for _ in range(len(text) - len(body)):
                self.key(["enter"])
            return
        for ch in text:
            if ch in "\r\n\t":
                if ch == "\r":
                    continue
                self.key(["enter" if ch == "\n" else "tab"])
                continue
            for unit in utf16_units(ch):
                _send(_key_input(scan=unit, flags=KEYEVENTF_UNICODE))
                time.sleep(0.004)
                _send(_key_input(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
            time.sleep(0.018)

    def _paste(self, text: str) -> None:
        try:
            saved = get_clipboard_text()
        except OSError:
            saved = None
        set_clipboard_text(text)
        time.sleep(0.05)
        self.key(["ctrl", "v"])
        time.sleep(0.25)  # let the app read the clipboard before it is restored
        if saved is not None:
            try:
                set_clipboard_text(saved)
            except OSError:
                pass

    # ---------------------------------------------------------------- same JSON-ish API as the portal
    def cmd(self, **kw) -> dict:
        op = kw.get("op")
        try:
            if op == "click":
                self.click(
                    kw["x"], kw["y"], kw.get("button", "left"), bool(kw.get("double"))
                )
            elif op == "move":
                self.move(kw["x"], kw["y"])
            elif op == "scroll":
                self.scroll(kw["x"], kw["y"], int(kw.get("steps", 3)))
            elif op == "type":
                self.type(str(kw.get("text", "")))
            elif op == "key":
                self.key([str(k) for k in kw.get("keys", [])])
            else:
                return {"ok": False, "error": f"unknown op {op}"}
        except (OSError, ValueError, KeyError) as exc:
            return {"ok": False, "error": str(exc)[:300]}
        return {"ok": True}

    def close(self) -> None:
        pass
