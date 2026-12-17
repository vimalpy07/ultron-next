"""Test-process guard. Import before application code in every test module."""
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import unquote, urlsplit

if not sys.flags.dont_write_bytecode:
    sys.dont_write_bytecode = True

_workspace = tempfile.TemporaryDirectory(prefix="next-tests-")
ROOT = Path(_workspace.name).resolve()
tempfile.tempdir = str(ROOT)
for key in tuple(os.environ):
    if key.upper().startswith("NEXT_"):
        del os.environ[key]
os.environ.update(NEXT_DATABASE_URL="sqlite:///" + (ROOT / "test.sqlite3").as_posix(),
                  NEXT_ALLOW_CLOUD="0", NEXT_OWNER="Example")
blocked = []
databases = set()


class IsolationError(RuntimeError):
    pass


def deny(category):
    blocked.append(category)
    raise IsolationError("Test isolation denied " + category)


def database_allowed(value):
    raw = os.fsdecode(value)
    if raw == ":memory:":
        return True
    if not raw or "\x00" in raw:
        return False
    if raw.startswith("file:"):
        # The backup code uses Path.as_uri() with mode=ro.
        parts = urlsplit(raw)
        if parts.netloc or parts.query != "mode=ro" or parts.fragment:
            return False
        raw = unquote(parts.path, errors="strict")
        if os.name == "nt" and raw.startswith("/") and raw[2:3] == ":":
            raw = raw[1:]
    if raw.startswith(("\\", "//")) or not Path(raw).is_absolute():
        return False
    path = Path(raw)
    if not path.is_relative_to(ROOT) or ".." in path.parts:
        return False
    resolved = path.resolve()
    return (resolved != ROOT and resolved.is_relative_to(ROOT)
            and (not resolved.exists() or resolved.stat().st_nlink == 1))


def _audit(event, args):
    if event == "sqlite3.connect":
        if not database_allowed(args[0]):
            deny("SQLite")
        databases.add(os.fsdecode(args[0]))
    elif event == "socket.connect":
        # Windows asyncio uses a loopback socket pair to wake the event loop.
        caller = sys._getframe(1)
        if (caller.f_globals.get("__name__") == "socket"
                and caller.f_code.co_name in ("socketpair", "_fallback_socketpair")
                and isinstance(args[1], tuple) and args[1][0] in ("127.0.0.1", "::1")):
            return
        deny("network")
    elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
                   "socket.getnameinfo", "socket.sendto", "socket.sendmsg"):
        deny("network")


sys.addaudithook(_audit)
