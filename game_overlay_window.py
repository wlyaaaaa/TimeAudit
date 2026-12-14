"""Mirror Afterburner's active RTSS text on the fallback FPS thread only."""
import ctypes as ct
from ctypes import wintypes as wt
import re
import struct
import time


_kernel = ct.WinDLL("kernel32", use_last_error=True)
_user = ct.WinDLL("user32", use_last_error=True)
_gdi = ct.WinDLL("gdi32", use_last_error=True)
_H, _I, _S = ct.c_void_p, ct.c_int, wt.LPCWSTR


def _bind(func, result, *args):
    func.restype, func.argtypes = result, args


_bind(_kernel.OpenFileMappingW, _H, _I, _I, _S)
_bind(_kernel.MapViewOfFile, _H, _H, _I, _I, _I, ct.c_size_t)
_bind(_kernel.UnmapViewOfFile, _I, _H)
_bind(_kernel.CloseHandle, _I, _H)
_bind(_user.SetThreadDpiAwarenessContext, _H, _H)
_bind(_user.GetForegroundWindow, _H)
_bind(_user.GetWindowThreadProcessId, wt.DWORD, _H, _H)
_bind(_user.GetClientRect, _I, _H, _H)
_bind(_user.ClientToScreen, _I, _H, _H)
_bind(_user.CreateWindowExW, _H, _I, _S, _S, _I, _I, _I, _I, _I, _H, _H, _H, _H)
_bind(_user.DestroyWindow, _I, _H)
_bind(_user.ShowWindow, _I, _H, _I)
_bind(_user.GetDC, _H, _H)
_bind(_user.ReleaseDC, _I, _H, _H)
_bind(_user.UpdateLayeredWindow, _I, _H, _H, _H, _H, _H, _H, _I, _H, _I)
_bind(_user.PeekMessageW, _I, _H, _H, _I, _I, _I)
_bind(_user.DispatchMessageW, ct.c_ssize_t, _H)
_bind(_gdi.CreateCompatibleDC, _H, _H)
_bind(_gdi.CreateCompatibleBitmap, _H, _H, _I, _I)
_bind(_gdi.CreateFontW, _H, *([_I] * 13), _S)
_bind(_gdi.DeleteDC, _I, _H)
_bind(_gdi.SelectObject, _H, _H, _H)
_bind(_gdi.DeleteObject, _I, _H)
_bind(_gdi.SetBkMode, _I, _H, _I)
_bind(_gdi.SetTextColor, _I, _H, _I)
_bind(_gdi.SetBkColor, _I, _H, _I)
_bind(_gdi.ExtTextOutW, _I, _H, _I, _I, _I, _H, _S, _I, _H)
_bind(_gdi.TextOutW, _I, _H, _I, _I, _S, _I)

_APIS = ("PM", "OGL", "DD", "D3D8", "D3D9", "D3D9Ex", "D3D10", "D3D11",
         "D3D12", "D3D12AFR", "Vulkan")
_EX2 = 256 + 256 + 4096 + 262144  # RTSS_SHARED_MEMORY_OSD_ENTRY.szOSDEx2
_BUSY = object()


def _read_osd(pid):
    """Only open the existing section. A missing or cleared MSI slot means OSD off."""
    handle = _kernel.OpenFileMappingW(4, False, "RTSSSharedMemoryV2")
    if not handle:
        return None
    view = None
    try:
        view = _kernel.MapViewOfFile(handle, 4, 0, 0, 40)
        if not view:
            return None
        header = ct.string_at(view, 40)
        sig, ver, step, apps, count, stride, slots, n, frame, busy = struct.unpack("<10I", header)
        if sig != 0x52545353 or ver < 0x20014 or step < 336 or stride < _EX2 + 32768:
            return None
        if busy & 1:
            return _BUSY
        _kernel.UnmapViewOfFile(view)
        size = max(apps + step * count, slots + stride * n)
        view = _kernel.MapViewOfFile(handle, 4, 0, 0, size)
        if not view or size < 40:
            return None
        data = (ct.c_ubyte * size).from_address(view)
        api, settings = "PM", (1, 1, 4, 0x80FF80)
        for entry in range(apps, apps + count * step, step):
            if struct.unpack_from("<I", data, entry)[0] != pid:
                continue
            code = struct.unpack_from("<H", data, entry + 264)[0]
            if code < len(_APIS):
                api = _APIS[code]
            x, y, zoom, rgb, drawn = struct.unpack_from("<iiIII", data, entry + 316)
            if drawn and ((frame - drawn) & 0xFFFFFFFF) <= 1:
                return None  # This process is already consuming the native overlay.
            settings = x, y, zoom or 4, rgb & 0xFFFFFF
            break
        for slot in range(slots, slots + n * stride, stride):
            if ct.string_at(view + slot + 256, 15) != b"MSIAfterburner\0":
                continue
            raw = ct.string_at(view + slot + _EX2, 32768).partition(b"\0")[0]
            if header != ct.string_at(view, 40):
                return _BUSY
            if raw.strip():
                return frame, raw.decode("latin1"), api, settings
    finally:
        if view:
            _kernel.UnmapViewOfFile(view)
        _kernel.CloseHandle(handle)


_GPU = ("67E4D3", "DEF8F3", "8BF7E6")  # label, reading, high load
_CPU = ("B7ADFF", "EDEAFF", "C8BFFF")


def _blend(start, end, t):
    t = min(1, max(0, t))
    return bytes(round(a + (b - a) * t) for a, b in zip(bytes.fromhex(start), bytes.fromhex(end))).hex()


def _reading(group, value, unit):
    if unit not in ("%", "°C") or not re.fullmatch(r"-?\d+(?:[.,]\d+)?", value):
        return group[1]
    n = float(value.replace(",", "."))
    if unit == "%":
        return _blend(group[1], group[2], n / 100)
    # Temperature color stops are visual only. Afterburner's own alerts take priority.
    if n <= 70:
        return _blend(group[1], group[2], (n - 30) / 40)
    if n <= 84:
        return _blend(group[2], "FFC478", (n - 70) / 14)
    return _blend("FFC478", "FF897F", (n - 84) / 12)


def _palette(runs, styles):
    for i, (x, y, scale, tag, text) in enumerate(runs):
        if not i or runs[i - 1][1] != y:
            group = None
        value = text.strip()
        label = re.fullmatch(r"(GPU|MEM|CPU|RAM)\d*", value)
        if label:
            group = _GPU if label[1] in ("GPU", "MEM") else _CPU
        following = runs[i + 1] if i + 1 < len(runs) else None
        unit = following[4].strip() if following and following[1] == y else ""
        if tag in ("C3", "C250"):
            color = styles[tag]
        elif value in _APIS or value == "FPS" or unit == "FPS":
            color = "FFDA94"
        elif re.fullmatch(r"\d{1,2}:\d\d:\d\d", value):
            color = "C2CCDF"
        elif group:
            if label or scale < 0:
                color = group[0]
            else:
                color = "A3B4CC" if scale == 50 else _reading(group, value, unit)
        else:
            color = styles[tag]
        yield x, y, scale, int.from_bytes(bytes.fromhex(color[-6:]), "little"), text


def _layout(text, api, fps, rgb):
    """Afterburner text layout in half-character units, including the subscript GPU index."""
    text = text.replace("<APP>", api).replace("<FR>", f"{fps:.0f}").replace("\r", "")
    styles = {"C": f"{rgb:06X}", "S": "100", "A": "0"}
    tag, scale, align = "C", 100, 0
    x = y = end = width = 0
    runs = []
    for token in re.findall(r"<[^>]*>|[\n\t]|[^<\n\t]+", text):
        if token == "\n":
            x, y, end, align = 0, y + 1, 0, 0
        elif token == "\t":
            x = (x // 16 + 1) * 16
        elif token.startswith("<"):
            key, _, value = token[1:-1].partition("=")
            if value:
                styles[key] = value
            elif key in styles:
                if key.startswith("C"):
                    tag = key
                elif key.startswith("S"):
                    scale = int(styles[key])
                elif key.startswith("A"):
                    x = max(x, end)
                    align = int(styles[key])
        else:
            step = 1 if abs(scale) == 50 else 2
            cells = len(token) * step
            end = x + abs(align) * step
            if align < 0:
                x = max(x, end - cells)
            if token.strip():
                runs.append((x, y, scale, tag, token))
            x += cells
            width = max(width, x)
    return list(_palette(runs, styles)), width, y + 1


def _paint(hwnd, point, client, layout, zoom):
    runs, columns, rows = layout
    unit = max(1, min(zoom, (client.right - 6) // (3 * columns), (client.bottom - 6) // (11 * rows)))
    size = wt.SIZE(columns * 3 * unit + 6, rows * 11 * unit + 6)
    screen = _user.GetDC(None)
    dc = _gdi.CreateCompatibleDC(screen)
    bitmap = _gdi.CreateCompatibleBitmap(screen, size.cx, size.cy)
    _user.ReleaseDC(None, screen)
    fonts = {}
    try:
        if not bitmap or not dc or not _gdi.SelectObject(dc, bitmap):
            raise ct.WinError(ct.get_last_error())
        key = 0x010101  # Leave the game visible around the glyphs and their black outline.
        rect = wt.RECT(0, 0, size.cx, size.cy)
        _gdi.SetBkColor(dc, key)
        _gdi.ExtTextOutW(dc, 0, 0, 2, ct.byref(rect), None, 0, None)
        _gdi.SetBkMode(dc, 1)
        for col, row, scale, color, text in runs:
            small = abs(scale) == 50
            if small not in fonts:
                width = (3 if small else 6) * unit
                fonts[small] = _gdi.CreateFontW(-width * 3 // 2, width, 0, 0, 700, 0, 0, 0,
                                                0, 0, 0, 4, 1, "Unispace")
            _gdi.SelectObject(dc, fonts[small])
            x, y = 3 + col * 3 * unit, 3 + (11 * row + (5 if scale < 0 else 0)) * unit
            _gdi.SetTextColor(dc, 0)
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                _gdi.TextOutW(dc, x + dx, y + dy, text, len(text))
            _gdi.SetTextColor(dc, color)
            _gdi.TextOutW(dc, x, y, text, len(text))
        if not _user.UpdateLayeredWindow(hwnd, None, ct.byref(point), ct.byref(size), dc,
                                         ct.byref(wt.POINT()), key, None, 1):
            raise ct.WinError(ct.get_last_error())
    finally:
        _gdi.DeleteDC(dc)
        for obj in [bitmap, *fonts.values()]:
            _gdi.DeleteObject(obj)


class GameOverlayWindow:
    """All calls belong on the same display thread. No keyboard or game hooks."""

    def __init__(self):
        self._dpi = _user.SetThreadDpiAwarenessContext(-4)
        self._hwnd = self._last = self._source = None
        self._changed = time.monotonic()

    def _pump(self):
        msg = wt.MSG()
        while self._hwnd and _user.PeekMessageW(ct.byref(msg), self._hwnd, 0, 0, 1):
            _user.DispatchMessageW(ct.byref(msg))

    def update(self, pid: int, fps: float):
        self._pump()
        game = _user.GetForegroundWindow()
        actual, client, point = wt.DWORD(), wt.RECT(), wt.POINT()
        if (not game or not _user.GetWindowThreadProcessId(game, ct.byref(actual))
                or actual.value != pid or not _user.GetClientRect(game, ct.byref(client))
                or not client.right or not client.bottom or not _user.ClientToScreen(game, ct.byref(point))):
            return self.hide()

        source = _read_osd(pid)
        now = time.monotonic()
        if source is not _BUSY and source != self._source:
            self._source, self._changed = source, now
        if source is None or now - self._changed > 3:
            return self.hide()
        if source is _BUSY:
            return
        _, text, api, (dx, dy, zoom, rgb) = source
        point.x += max(0, dx)
        point.y += max(0, dy)
        current = (game, point.x, point.y, client.right, client.bottom, source, round(fps))
        if self._last == current:
            return
        layout = _layout(text, api, fps, rgb)
        if not layout[0]:
            return self.hide()
        if not self._hwnd:
            # WS_EX_NOACTIVATE | LAYERED | TOOLWINDOW | TRANSPARENT | TOPMOST, WS_POPUP
            self._hwnd = _user.CreateWindowExW(0x080800A8, "STATIC", None, 0x80000000,
                                               0, 0, 0, 0, None, None, None, None)
            if not self._hwnd:
                raise ct.WinError(ct.get_last_error())
        _paint(self._hwnd, point, client, layout, zoom)
        if _user.GetForegroundWindow() != game:
            return self.hide()
        if self._last is None:
            _user.ShowWindow(self._hwnd, 4)  # SW_SHOWNOACTIVATE
        self._last = current

    def hide(self):
        if self._last is not None:
            _user.ShowWindow(self._hwnd, 0)
            self._last = None
        self._pump()

    def close(self):
        if self._hwnd:
            _user.DestroyWindow(self._hwnd)
            self._hwnd = self._last = None
        if self._dpi:
            _user.SetThreadDpiAwarenessContext(self._dpi)
            self._dpi = None
