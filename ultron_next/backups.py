"""Opt-in, user-bound Windows backups. No plaintext snapshot is written to disk."""
from contextlib import closing
import ctypes as c
from ctypes import wintypes
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import threading
from time import monotonic
from sqlalchemy import select
from .store import events

MAX_SIZE = 64 * 1024 * 1024
CAP = 20
DAY = 86400
LOCK = threading.Lock()


class Blob(c.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", c.c_void_p)]


def protect(raw, decrypt=False):
    # Windows DPAPI, current user scope. UI prompts and machine-wide access are disabled.
    src = c.create_string_buffer(raw)
    data = Blob(len(raw), c.cast(src, c.c_void_p))
    out = Blob()
    lib = c.WinDLL("crypt32", use_last_error=True)
    call = lib.CryptUnprotectData if decrypt else lib.CryptProtectData
    call.argtypes = [c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p,
                     wintypes.DWORD, c.POINTER(Blob)]
    call.restype = wintypes.BOOL
    if not call(c.byref(data), None, None, None, None, 1, c.byref(out)):
        raise OSError("Windows protection unavailable")
    try:
        return c.string_at(out.data, out.size)
    finally:
        free = c.WinDLL("kernel32").LocalFree
        free.argtypes = [c.c_void_p]
        free.restype = c.c_void_p
        free(out.data)


def available(db):
    return (os.name == "nt" and db.engine.dialect.name == "sqlite" and
            hasattr(sqlite3.Connection,"serialize") and hasattr(sqlite3.Connection,"deserialize"))


def last(conn, *kinds):
    return conn.execute(select(events).where(events.c.kind.in_(kinds))
                        .order_by(events.c.id.desc()).limit(1)).mappings().first()


def enabled(conn):
    row = last(conn, "backup.on", "backup.off")
    return bool(row and row["kind"] == "backup.on")


def status(db):
    with db.engine.connect() as conn:
        done = last(conn, "backup.verified")
        outcome = last(conn, "backup.verified","backup.failed","backup.full")
        return dict(available=available(db), enabled=enabled(conn),
                    last_verified=done["created"] if done else None,
                    outcome=outcome["kind"] if outcome else "none")


def configure(db, value):
    with LOCK, db.writer() as conn:
        if enabled(conn) != value:
            db._log(conn, "backup.on" if value else "backup.off")
    return status(db)


def snapshot(path):
    deadline = monotonic() + 15
    def progress(code, remaining, total):
        if monotonic() > deadline:
            raise TimeoutError()
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=3)) as source, \
            closing(sqlite3.connect(":memory:")) as copy:
        pages = source.execute("PRAGMA page_count").fetchone()[0]
        size = source.execute("PRAGMA page_size").fetchone()[0]
        if pages * size > MAX_SIZE:
            raise ValueError("Snapshot too large")
        source.backup(copy, pages=256, progress=progress)
        raw = copy.serialize()
        if len(raw) > MAX_SIZE:
            raise ValueError("Snapshot too large")
        # Standalone in-memory snapshots have no separate WAL sidecar.
        if raw[18:20] == b"\x02\x02":
            raw = raw[:18] + b"\x01\x01" + raw[20:]
        return raw


def verify(blob, owner_id):
    raw = protect(blob, decrypt=True)
    if len(raw) > MAX_SIZE:
        raise ValueError("Oversize backup")
    with closing(sqlite3.connect(":memory:")) as check:
        check.deserialize(raw)
        check.execute("PRAGMA trusted_schema=OFF")
        check.execute("PRAGMA query_only=ON")
        if (check.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or
                check.execute("PRAGMA foreign_key_check").fetchone() or
                check.execute("SELECT uid FROM next_identity WHERE slot=1").fetchone() != (owner_id,)):
            raise ValueError("Integrity check failed")
    return sha256(raw).digest()


def run(db, automatic=False):
    if not available(db):
        return {"result":"unavailable"}
    with LOCK:
        if automatic:
            with db.engine.connect() as conn:
                previous = last(conn, "backup.verified","backup.failed","backup.full")
                if not enabled(conn) or (previous and previous["created"] > db.clock()-DAY):
                    return {"result":"waiting"}
        path = Path(db.engine.url.database)
        owner = db.profile()["id"]
        result = {"result":"failed"}
        try:
            files = list(path.parent.glob(path.name+".*.dpapi"))
            if len(files) >= CAP:
                result = {"result":"full"}
            else:
                raw = snapshot(path)
                blob = protect(raw)
                digest = sha256(raw).digest()
                if verify(blob,owner) != digest:
                    raise ValueError("Backup mismatch")
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                target = path.with_name(path.name+"."+stamp+".dpapi")
                with target.open("xb") as handle:
                    handle.write(blob)
                    handle.flush()
                    os.fsync(handle.fileno())
                saved = target.read_bytes()
                if saved != blob or verify(saved,owner) != digest:
                    raise ValueError("Verification failed")
                result = dict(result="verified", file=target.name, sha256=sha256(saved).hexdigest())
        except (OSError, sqlite3.Error, ValueError, MemoryError):
            pass
        with db.writer() as conn:
            db._log(conn,"backup."+result["result"])
        return result
