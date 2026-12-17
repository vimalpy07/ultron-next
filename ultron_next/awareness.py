"""Session-only Windows signals. No titles, input contents or activity history."""
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import ntpath
import sys
from time import monotonic


@dataclass(frozen=True)
class Sample:
    category: str
    idle: int
    available: bool


def category(path):
    app = ntpath.basename(path).casefold()
    if app in {"code.exe", "code - insiders.exe"}:
        return "VS Code"
    if app in {"devenv.exe", "pycharm64.exe", "idea64.exe", "studio64.exe", "cursor.exe"}:
        return "editor"
    if app in {"teams.exe", "ms-teams.exe", "zoom.exe", "webex.exe", "ciscocollabhost.exe"}:
        return "possible meeting"
    return "other"


class LastInput(c.Structure):
    _fields_ = [("size", w.UINT), ("tick", w.DWORD)]


def bind(library, name, result, *args):
    fn = getattr(library, name)
    fn.argtypes = args
    fn.restype = result
    return fn


class Windows:
    def __init__(self):
        if sys.platform != "win32":
            raise OSError("Windows required")
        user, kernel, shell = (c.WinDLL(name) for name in ("user32", "kernel32", "shell32"))
        self.last = bind(user, "GetLastInputInfo", w.BOOL, c.POINTER(LastInput))
        self.tick = bind(kernel, "GetTickCount", w.DWORD)
        self.notifications = bind(shell, "SHQueryUserNotificationState", c.c_long, c.POINTER(c.c_int))
        self.foreground = bind(user, "GetForegroundWindow", w.HWND)
        self.pid = bind(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
        self.open = bind(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self.image = bind(kernel, "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD,
                          w.LPWSTR, c.POINTER(w.DWORD))
        self.close = bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)

    def app(self, pid):
        handle = self.open(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            raise OSError()
        try:
            buf = c.create_unicode_buffer(32768)
            length = w.DWORD(len(buf))
            if not self.image(handle, 0, buf, c.byref(length)):
                raise OSError()
            return category(buf.value)
        finally:
            self.close(handle)

    def sample(self):
        state = c.c_int()
        last = LastInput(c.sizeof(LastInput), 0)
        if self.notifications(c.byref(state)) != 0 or not self.last(c.byref(last)):
            raise OSError()
        idle = ((self.tick() - last.tick) & 0xffffffff) // 1000
        if state.value != 5 or idle >= 300:  # QUNS_ACCEPTS_NOTIFICATIONS
            return Sample("skipped", idle, state.value == 5)
        window = self.foreground()
        pid = w.DWORD()
        if not window or not self.pid(window, c.byref(pid)) or not pid.value:
            raise OSError()
        return Sample(self.app(pid.value), idle, True)


def observe():
    return Windows().sample()


class Awareness:
    def __init__(self, reader=observe, clock=monotonic):
        self.clock = clock
        self.reader = reader
        self.focus = "off"
        self.started = None
        self.until = None
        self.enable(False)

    def enable(self, enabled):
        self.enabled = enabled
        self.reset()

    def reset(self):
        self.sample = None
        self.last = None
        self.grace = 0
        self.reason = "waiting for first sample" if self.enabled else "observation off"

    def set_focus(self, mode, duration=None):
        if duration or mode != self.focus:
            self.until = self.clock() + duration if duration else None
            self.focus = mode
            self.started = None if mode == "off" else self.clock()

    def expire(self):
        if self.until is not None and self.clock() >= self.until:
            self.set_focus("off")

    def refresh(self, force=False):
        self.expire()
        if not self.enabled:
            return
        now = self.clock()
        if not force and self.last is not None and now - self.last < 15:
            return
        previous = self.sample
        gap = self.last is not None and now - self.last >= 300
        self.last = now
        try:
            self.sample = self.reader()
        except (OSError, AttributeError, c.ArgumentError):
            self.sample = None
            self.reason = "Windows signals unavailable"
            return
        current = self.sample
        if current.idle >= 300:
            self.reason = "away for at least 5 minutes"
        elif not current.available:
            self.reason = "Windows is holding notifications"
        else:
            if gap or (previous and (previous.idle >= 300 or not previous.available)):
                self.grace = now + 120
            if current.category != "other":
                self.reason = current.category + " in front"
            elif now < self.grace:
                self.reason = "2-minute return buffer"
            elif current.idle < 15:
                self.reason = "recent keyboard or mouse activity"
            else:
                self.reason = "available"

    def allows(self):
        self.expire()
        return self.focus == "off" and (not self.enabled or self.reason == "available")

    def describe(self):
        self.expire()
        elapsed = "" if self.started is None else f" ({int((self.clock()-self.started)//60)} min elapsed)"
        if self.until is not None:
            elapsed += f" ({max(0, int(self.until - self.clock()))} seconds remaining)"
        decision = "eligible for Phase 4 rules" if self.allows() else "automatic check-ins held"
        return f"Focus {self.focus}{elapsed} | {self.reason} | {decision}"
