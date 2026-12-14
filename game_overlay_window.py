"""Draw the active RTSS design when the foreground game needs PresentMon."""
import ctypes as ct
from ctypes import wintypes as wt
from functools import lru_cache
import re
import struct
import time

from PIL import Image, ImageDraw, ImageFont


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
_bind(_user.UpdateLayeredWindow, _I, _H, _H, _H, _H, _H, _H, _I, _H, _I)
_bind(_user.PeekMessageW, _I, _H, _H, _I, _I, _I)
_bind(_user.DispatchMessageW, ct.c_ssize_t, _H)
_bind(_gdi.CreateCompatibleDC, _H, _H)
_bind(_gdi.CreateDIBSection, _H, _H, _H, _I, _H, _H, wt.DWORD)
_bind(_gdi.DeleteDC, _I, _H)
_bind(_gdi.SelectObject, _H, _H, _H)
_bind(_gdi.DeleteObject, _I, _H)

_APIS = ("PM", "OGL", "DD", "D3D8", "D3D9", "D3D9Ex", "D3D10", "D3D11",
         "D3D12", "D3D12AFR", "Vulkan")
_EX2 = 256 + 256 + 4096 + 262144  # RTSS_SHARED_MEMORY_OSD_ENTRY.szOSDEx2
_BUSY = object()
_SENSORS = {
    b"GPU2 temperature": ("GPU", "°C"), b"GPU2 usage": ("GPU", "%"),
    b"GPU2 core clock": ("GPU", "MHz"), b"GPU2 power": ("GPU", "W"),
    b"GPU2 memory usage": ("MEM", "MB"), b"GPU2 memory clock": ("MEM", "MHz"),
    b"CPU temperature": ("CPU", "°C"), b"CPU usage": ("CPU", "%"),
    b"CPU clock": ("CPU", "MHz"), b"CPU power": ("CPU", "W"),
    b"RAM usage": ("RAM", "MB"),
}


def _beijing_clock():
    return time.strftime("%H:%M:%S", time.gmtime(time.time() + 8 * 3600))


def _read_sensors():
    """OverlayEditor owns the text. Read its Afterburner sources using the MAHM v2 SDK."""
    handle = _kernel.OpenFileMappingW(4, False, "MAHMSharedMemory")
    if not handle:
        return None
    view = None
    try:
        view = _kernel.MapViewOfFile(handle, 4, 0, 0, 32)
        if not view:
            return None
        header = ct.string_at(view, 24)
        sig, ver, base, count, stride, stamp = struct.unpack("<6I", header)
        if (sig != 0x4D41484D or ver < 0x20000 or stride < 1324
                or not count or abs(time.time() - stamp) > 4):
            return None
        _kernel.UnmapViewOfFile(view)
        view = _kernel.MapViewOfFile(handle, 4, 0, 0, base + count * stride)
        if not view:
            return None
        values = {}
        for i in range(count):
            entry = view + base + i * stride
            key = _SENSORS.get(ct.string_at(entry, 260).partition(b"\0")[0])
            if not key:
                continue
            value = ct.c_float.from_address(entry + 1300).value
            if not -1e30 < value < 1e30:  # FLT_MAX marks unavailable readings.
                continue
            group, unit = key
            values[group] = ("2" if group in ("GPU", "MEM") else "", None)
            values[key] = (f"{value:.1f}" if unit == "W" else f"{value:.0f}", None)
        if ct.string_at(view, 24) != header:
            return _BUSY
        if values:
            values["clock"] = _beijing_clock(), None
            return values
    finally:
        if view:
            _kernel.UnmapViewOfFile(view)
        _kernel.CloseHandle(handle)


def _read_osd(pid):
    """Follow the native layout's show/hide switch without claiming a second hotkey."""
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
        legacy = None
        for slot in range(slots, slots + n * stride, stride):
            owner = ct.string_at(view + slot + 256, 32).partition(b"\0")[0]
            if owner not in (b"RTSSOverlayEditor", b"MSIAfterburner"):
                continue
            raw = ct.string_at(view + slot + _EX2, 32768).partition(b"\0")[0]
            if header != ct.string_at(view, 40):
                return _BUSY
            if owner == b"RTSSOverlayEditor":
                if b"FPS" not in raw:
                    return None
                values = _read_sensors()
                if values is _BUSY or not values:
                    return values
                return frame, values, api, (settings[0], settings[1], 4, settings[3])
            if raw.strip():
                legacy = frame, raw.decode("latin1"), api, settings
        return legacy
    finally:
        if view:
            _kernel.UnmapViewOfFile(view)
        _kernel.CloseHandle(handle)


_MINT, _BLUE = "#8DFAC7", "#A1B0FF"
_WHITE, _UNIT = "#FAFAFE", "#DFE0EB"
_WIDTH, _HEIGHT = 1310, 540  # Design coordinates, including the bottom RAM bar.
_CAPACITY_MB = {"MEM": 32607, "RAM": 63092}  # Match GameMonitor.ovl on this PC.


def _layout(text, api, fps, rgb):
    """Read the MSI rows by unit. GPU and CPU do not use the same source order."""
    reading = "--" if fps is None else str(fps)
    if isinstance(text, dict):
        return {**text, "api": (api, None), ("api", "FPS"): (reading, None)}
    text = text.replace("<APP>", api).replace("<FR>", reading)
    alerts = {k: "#" + v for k, v in re.findall(r"<(C3|C250)=([0-9A-Fa-f]{6})>", text)}
    result = {}
    alert = None
    for line in text.split("\n"):
        words = []
        for tag, word in re.findall(r"<([^>]*)>|([^\s<]+)", line):
            if tag.startswith("C") and "=" not in tag:
                alert = alerts.get(tag)
            elif word:
                words.append((word, alert))
        if not words:
            continue
        first, color = words.pop(0)
        group = re.fullmatch(r"(GPU|MEM|CPU|RAM)(\d*)", first)
        if group:
            key, index = group.groups()
            if len(words) % 2 and words[0][0].isdigit():
                index = words.pop(0)[0]  # <S0>2<S> is a subscript, not a reading.
            result[key] = index, color
        elif first == api:
            key = "api"
            result[key] = first, color
        elif re.fullmatch(r"\d{1,2}:\d\d:\d\d", first):
            result["clock"] = _beijing_clock(), color
            continue
        else:
            continue
        for (value, tint), (unit, unit_tint) in zip(words[::2], words[1::2]):
            result[key, unit] = reading if (key, unit) == ("api", "FPS") else value, tint or unit_tint
    return result


@lru_cache(maxsize=32)
def _font(bold, size):
    return ImageFont.truetype("segoeuib.ttf" if bold else "tahoma.ttf", size)


@lru_cache(maxsize=192)
def _glyph(text, bold, size, color, weight, outline):
    """Cache antialiased runs at their final scale, with a translucent dark keyline."""
    font = _font(bold, size)
    left, top, right, bottom = font.getbbox(text, anchor="ls")
    pad = weight + outline + 2
    width, height = right - left + 2 * pad, bottom - top + 2 * pad
    patch = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(patch)
    origin = pad - left, pad - top
    draw.text(origin, text, color, font, anchor="ls", stroke_width=weight + outline,
              stroke_fill=(0, 3, 14, 185))
    if weight:
        draw.text(origin, text, color, font, anchor="ls", stroke_width=weight)
    patch = patch.resize(((width + 1) // 2, (height + 1) // 2), Image.Resampling.LANCZOS)
    return patch, (left - pad) / 2, (top - pad) / 2, font.getlength(text) / 2


def _render(layout, zoom=4, bounds=None):
    """Return the transparent RGBA surface used by the desktop overlay."""
    scale = 0.1625 * max(1, zoom)
    if bounds:
        scale = min(scale, bounds[0] / _WIDTH, bounds[1] / _HEIGHT)

    def px(n):
        return round(n * scale)

    image = Image.new("RGBA", (max(1, px(_WIDTH)), max(1, px(_HEIGHT))))
    draw = ImageDraw.Draw(image)
    edge = max(1, px(4))

    def put(text, x, y, size, color, bold=False, weight=0, right=False):
        glyph, dx, dy, advance = _glyph(text, bold, max(1, px(size * 2)), color,
                                         px(weight * 2), edge)
        image.alpha_composite(glyph, (round(px(x) + dx - (advance if right else 0)),
                                      round(px(y) + dy)))
        return advance / scale

    # The header expands for a four-digit frame rate or a longer graphics API.
    if ("api", "FPS") in layout:
        fps, alert = layout["api", "FPS"]
        x = 15 + put(fps, 4, 109, 145, alert or _MINT, bold=True)
        x += put("FPS", x, 90, 79, alert or _MINT, bold=True)
        api, alert = layout["api"]
        x = max(477, x + 62)
        x += put(api, x, 90, 54, alert or _WHITE, weight=0.8)
        x = max(705, x + 55)
        if "clock" in layout:
            draw.line((px(x), px(47), px(x), px(100)), _UNIT, max(1, px(2)))
    else:
        x = -52
    if "clock" in layout:
        clock, alert = layout["clock"]
        put(clock, x + 58, 90, 54, alert or _WHITE, weight=0.8)

    # The rule is solid at the left and fades out beyond the clock.
    width = max(1, px(1297))
    line = Image.new("RGBA", (width, max(1, px(2))), _WHITE)
    fade = Image.frombytes("L", (width, 1), bytes(
        round(232 - 194 * max(0, (i / width - 0.58) / 0.42)) for i in range(width)))
    line.putalpha(fade.resize(line.size))
    image.alpha_composite(line, (px(6), px(154)))

    for row, key in enumerate(("GPU", "MEM", "CPU", "RAM")):
        if key not in layout:
            continue
        index, alert = layout[key]
        color, y = (_MINT if row < 2 else _BLUE), 248 + 88 * row
        end = 4 + put(key, 4, y, 61, alert or color, bold=True)
        if index:
            put(index, end, y + 12, 45, alert or color, bold=True)

        memory = key in ("MEM", "RAM")
        columns = (("MB", 257), ("MHz", 525)) if memory else (
            ("°C", 397), ("%", 646), ("MHz", 917), ("W", 1236))
        for unit, x in columns:
            if (key, unit) not in layout:
                continue
            value, alert = layout[key, unit]
            advance = put(value, x, y, 62, alert or _WHITE, weight=1.4, right=not memory)
            put(unit, x + (advance if memory else 0) + 10, y - 15, 40, alert or _UNIT)
            if unit in ("%", "MB") and re.fullmatch(r"\d+(?:[.,]\d+)?", value):
                total = _CAPACITY_MB[key] if memory else 100
                load = min(1, float(value.replace(",", ".")) / total)
                w, h = max(1, px(418)), max(1, px(30))
                bar = Image.new("RGBA", (w, h))
                brush = ImageDraw.Draw(bar)
                brush.rounded_rectangle((0, 0, w - 1, h - 1), h // 2, (166, 171, 193, 74))
                filled = round(load * w)
                if filled:
                    brush.rounded_rectangle((0, 0, filled - 1, h - 1), h // 2, alert or color)
                bar = bar.resize(((w + 1) // 2, (h + 1) // 2), Image.Resampling.LANCZOS)
                image.alpha_composite(bar, (px(x if memory else 515), px(y + 8)))
    return image


def _paint(hwnd, point, client, layout, zoom):
    image = _render(layout, zoom, (client.right, client.bottom))
    size = wt.SIZE(*image.size)
    # UpdateLayeredWindow expects premultiplied BGRA in a top-down 32-bit DIB.
    pixels = image.convert("RGBa").tobytes("raw", "BGRa")
    header = struct.pack("<IiiHHIIiiII", 40, size.cx, -size.cy, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = _H()
    dc = _gdi.CreateCompatibleDC(None)
    bitmap = _gdi.CreateDIBSection(dc, header, 0, ct.byref(bits), None, 0)
    try:
        if not dc or not bitmap or not _gdi.SelectObject(dc, bitmap):
            raise ct.WinError(ct.get_last_error())
        ct.memmove(bits, pixels, len(pixels))
        blend = bytes((0, 0, 255, 1))  # AC_SRC_OVER, AC_SRC_ALPHA
        if not _user.UpdateLayeredWindow(hwnd, None, ct.byref(point), ct.byref(size), dc,
                                         ct.byref(wt.POINT()), 0, blend, 2):
            raise ct.WinError(ct.get_last_error())
    finally:
        _gdi.DeleteDC(dc)
        _gdi.DeleteObject(bitmap)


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

    def update(self, pid: int, fps: int | None):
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
        current = (game, point.x, point.y, client.right, client.bottom, source, fps)
        if self._last == current:
            return
        layout = _layout(text, api, fps, rgb)
        if not layout:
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
