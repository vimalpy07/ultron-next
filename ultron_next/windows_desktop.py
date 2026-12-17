"""Windows shell integration. The tray callback never invokes Tk directly."""
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import subprocess
import sys

from .awareness import bind


class IconData(c.Structure):
    _fields_ = [("size", w.DWORD), ("hwnd", w.HWND), ("id", w.UINT), ("flags", w.UINT),
                ("callback", w.UINT), ("icon", w.HICON), ("tip", w.WCHAR * 128),
                ("state", w.DWORD), ("mask", w.DWORD), ("info", w.WCHAR * 256),
                ("timeout", w.UINT), ("title", w.WCHAR * 64), ("info_flags", w.DWORD),
                ("guid", c.c_ubyte * 16), ("balloon", w.HICON)]


class Tray:
    def __init__(self, root, post):
        user = c.WinDLL("user32")
        shell = c.WinDLL("shell32")
        controls = c.WinDLL("comctl32")
        word, result = c.c_size_t, c.c_ssize_t
        args = (w.HWND, w.UINT, word, result)
        callback = c.WINFUNCTYPE(result, *args, word, word)
        install = bind(controls, "SetWindowSubclass", w.BOOL, w.HWND, callback, word, word)
        self.remove = bind(controls, "RemoveWindowSubclass", w.BOOL, w.HWND, callback, word)
        forward = bind(controls, "DefSubclassProc", result, *args)
        self.notify = bind(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD, c.POINTER(IconData))
        restart = bind(user, "RegisterWindowMessageW", w.UINT, w.LPCWSTR)("TaskbarCreated")
        parent = bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        root.update_idletasks()
        hwnd = parent(root.winfo_id(), 2)
        send = bind(user, "SendMessageW", result, *args)
        icon = send(hwnd, 0x7f, 0, 0) or send(hwnd, 0x7f, 1, 0)
        if not icon:
            icon = bind(user, "LoadIconW", w.HICON, w.HINSTANCE, c.c_void_p)(None, 32512)
        self.data = IconData(c.sizeof(IconData), hwnd, 1, 7, 0x8000+83, icon, "ULTRON NEXT")
        def dispatch(window, msg, wp, lp, sid, ref):
            if msg == self.data.callback:
                if lp in (0x202, 0x205):
                    post("restore", None)
                return 0
            if restart and msg == restart:
                if not self.notify(0, c.byref(self.data)):
                    post("restore", None)
            return forward(window, msg, wp, lp)
        self.dispatch = callback(dispatch)
        if not install(hwnd, self.dispatch, 1, 0):
            raise OSError("Tray callback unavailable")
        if not self.notify(0, c.byref(self.data)):
            self.remove(hwnd, self.dispatch, 1)
            raise OSError("Tray unavailable")

    def update(self, status, alert=False):
        self.data.tip = ("ULTRON NEXT | " + status)[:120]
        self.data.flags = 7 | (16 if alert else 0)
        self.data.title = "ULTRON NEXT" if alert else ""
        self.data.info = "Open the app to see a new update." if alert else ""
        result = self.notify(1, c.byref(self.data))
        self.data.flags = 7
        return bool(result)

    def close(self):
        self.notify(2, c.byref(self.data))
        self.remove(self.data.hwnd, self.dispatch, 1)


def startup_path():
    return Path(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs",
                "Startup", "ULTRON NEXT.lnk")


def startup(enable):
    """Only called from the explicit, confirmed sign-in preference."""
    path = startup_path()
    exe = Path(sys.executable).with_name("pythonw.exe")
    script = Path(__file__).resolve().parent.parent / "Desktop.pyw"
    if not exe.is_file() or not script.is_file() or not path.parent.is_dir():
        raise OSError("Launcher unavailable")
    command = """
$ErrorActionPreference = 'Stop'
$link = (New-Object -ComObject WScript.Shell).CreateShortcut($env:NEXT_LINK)
$argsText = '-B "' + $env:NEXT_APP + '" --tray'
if ($env:NEXT_ENABLE -eq 'yes') {
    if (Test-Path -LiteralPath $env:NEXT_LINK) { throw 'Already present' }
    $link.TargetPath = $env:NEXT_EXE
    $link.Arguments = $argsText
    $link.WorkingDirectory = Split-Path -LiteralPath $env:NEXT_APP
    $link.Description = 'ULTRON NEXT desktop'
    $link.Save()
} else {
    if ($link.TargetPath -ne $env:NEXT_EXE -or $link.Arguments -ne $argsText) { throw 'Unknown shortcut' }
    Remove-Item -LiteralPath $env:NEXT_LINK -ErrorAction Stop
}
"""
    binary = Path(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    env = {k:v for k,v in os.environ.items() if k.upper() in
           {"SYSTEMROOT","WINDIR","USERPROFILE","APPDATA","LOCALAPPDATA","TEMP","TMP","PATH","PROGRAMFILES"}}
    env.update(NEXT_LINK=str(path), NEXT_APP=str(script), NEXT_EXE=str(exe), NEXT_ENABLE="yes" if enable else "no")
    subprocess.run([str(binary), "-NoProfile", "-NonInteractive", "-Command", command],
                   env=env, creationflags=subprocess.CREATE_NO_WINDOW, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
    if path.is_file() != enable:
        raise OSError("Sign-in preference could not be verified")
