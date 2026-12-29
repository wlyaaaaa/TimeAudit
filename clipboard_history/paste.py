"""Return to the window that invoked Ctrl+Alt+V and issue one standard paste."""
import ctypes as c
from ctypes import wintypes as w

from . import win32_clipboard as clip


class Keyboard(c.Structure):
    _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


class InputData(c.Union):
    # The native union must also hold MOUSEINPUT, including its pointer-sized tail.
    _fields_ = [("keyboard", Keyboard), ("mouse", c.c_byte * (32 if c.sizeof(c.c_void_p) == 8 else 24))]


class Input(c.Structure):
    _fields_ = [("type", w.DWORD), ("data", InputData)]


clip.user32.GetForegroundWindow.restype = w.HWND
clip.user32.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
clip.user32.SetForegroundWindow.argtypes = [w.HWND]
clip.user32.SendInput.argtypes = [w.UINT, c.POINTER(Input), c.c_int]


class PasteTarget:
    def __init__(self, hwnd=None):
        self.hwnd = clip.user32.GetForegroundWindow() if hwnd is None else hwnd
        self.thread = clip.user32.GetWindowThreadProcessId(self.hwnd, None) if self.hwnd else None

    def valid(self):
        return bool(self.thread and clip.user32.GetWindowThreadProcessId(self.hwnd, None) == self.thread)

    def activate(self):
        if self.valid() and clip.user32.GetForegroundWindow() != self.hwnd:
            clip.user32.SetForegroundWindow(self.hwnd)

    def send(self, sequence):
        user = clip.user32
        if not self.valid() or clip.sequence_number() != sequence:
            return False
        if any(user.GetAsyncKeyState(vk) & 0x8000 for vk in (16, 17, 18, 91, 92)):
            return False
        keys = (Input * 4)()
        for item, key, flags in zip(keys, (17, 86, 86, 17), (0, 0, 2, 2)):
            item.type = 1
            item.data.keyboard = Keyboard(vk=key, flags=flags)
        return user.GetForegroundWindow() == self.hwnd and user.SendInput(4, keys, c.sizeof(Input)) == 4
