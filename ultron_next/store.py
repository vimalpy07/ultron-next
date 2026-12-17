"""One transactional writer lane per personal identity, shared by API and scheduler."""
from contextlib import contextmanager
from pathlib import Path
from time import time
from uuid import uuid4

from sqlalchemy import (Column, Float, Integer, String, MetaData, Table, Text,
                        create_engine, inspect, select, update, insert, func)
from sqlalchemy.engine import make_url

from .memory import declare

meta = MetaData()
notes = declare(meta)
identity = Table("next_identity", meta,
    Column("slot", Integer, primary_key=True, autoincrement=False),
    Column("uid", String(32), unique=True, nullable=False),
    Column("owner", String(60), nullable=False),
    Column("version", Integer, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("paused", Integer, nullable=False))
jobs = Table("next_reminders", meta,
    Column("id", String(32), primary_key=True),
    Column("request_id", String(80), nullable=False, unique=True),
    Column("message", Text, nullable=False),
    Column("due", Float, nullable=False, index=True),
    Column("state", String(16), nullable=False, index=True))
events = Table("next_events", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("kind", String(40), nullable=False),
    Column("subject", String(32)),
    Column("created", Float, nullable=False))


class Conflict(Exception):
    pass


class Store:
    def __init__(self, settings, clock=time):
        self.cfg = settings
        self.clock = clock
        url = make_url(settings.database)
        local = url.drivername == "sqlite"
        if local:
            path = Path(url.database)
            if path.is_symlink():
                raise ValueError("Database cannot be a symbolic link.")
            path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url, hide_parameters=True,
                                    connect_args={"timeout": 8} if local else {"connect_timeout": 8})

    def initialize(self):
        with self.engine.begin() as conn:
            names = set(inspect(conn).get_table_names())
            if names and names not in (set(meta.tables), set(meta.tables) - {notes.name}):
                raise ValueError("Use a separate, empty ULTRON NEXT database.")
            if not names:
                meta.create_all(conn)
                conn.execute(insert(identity).values(slot=1, uid=uuid4().hex, owner=self.cfg.owner,
                                                     version=1, revision=0, paused=0))
                self._log(conn, "identity.created")
            row = conn.execute(select(identity)).mappings().one()
            if row["version"] != 1 or row["owner"] != self.cfg.owner or row["slot"] != 1:
                raise ValueError("Database version or identity mismatch.")

            if names and notes.name not in names:
                notes.create(conn)

    @contextmanager
    def writer(self):
        with self.engine.begin() as conn:
            # Acquire the same write lock BEFORE inspecting state on both engines.
            conn.execute(update(identity).where(identity.c.slot == 1)
                         .values(revision=identity.c.revision + 1))
            yield conn

    def _log(self, conn, kind, subject=None):
        conn.execute(insert(events).values(kind=kind, subject=subject, created=self.clock()))

    def preferences(self, changes=None):
        # Only validated language and style codes go into the owner event log.
        result = {}
        with (self.writer() if changes else self.engine.connect()) as conn:
            for key in ("language", "style"):
                kind = "preference." + key
                value = conn.scalar(select(events.c.subject).where(events.c.kind == kind)
                                    .order_by(events.c.id.desc()).limit(1))
                if changes and key in changes and changes[key] != value:
                    value = changes[key]
                    self._log(conn, kind, value)
                if value:
                    result[key] = value
        return result

    def profile(self):
        with self.engine.connect() as conn:
            row = conn.execute(select(identity)).mappings().one()
            return {"id": row["uid"], "assistant": "ULTRON", "owner": row["owner"],
                    "paused": bool(row["paused"])}

    def pause(self, paused):
        with self.writer() as conn:
            changed = conn.execute(update(identity).where(identity.c.paused != int(paused))
                                   .values(paused=int(paused))).rowcount
            if changed:
                self._log(conn, "scheduler.paused" if paused else "scheduler.resumed")
        return {"paused": paused}

    def schedule(self, request_id, message, due):
        with self.writer() as conn:
            existing = conn.execute(select(jobs).where(jobs.c.request_id == request_id)).mappings().first()
            if existing:
                if existing["message"] != message or existing["due"] != due:
                    raise Conflict("Request ID already used for a different reminder.")
                return dict(existing)
            job = dict(id=uuid4().hex, message=message, due=due, state="pending", request_id=request_id)
            conn.execute(insert(jobs).values(**job))
            self._log(conn, "reminder.scheduled", job["id"])
            return job

    def cancel(self, job_id):
        with self.writer() as conn:
            changed = conn.execute(update(jobs).where(jobs.c.id == job_id, jobs.c.state == "pending")
                                   .values(state="cancelled")).rowcount
            if not changed:
                raise Conflict("Reminder is missing or no longer pending.")
            self._log(conn, "reminder.cancelled", job_id)
            return {"id": job_id, "state": "cancelled"}

    def tick(self):
        now = self.clock()
        due = select(jobs.c.id).where(jobs.c.state == "pending", jobs.c.due <= now).order_by(
            jobs.c.due, jobs.c.id).limit(50)
        # Idle polls are read-only. Recheck time and state inside the lock.
        with self.engine.connect() as conn:
            if conn.scalar(select(identity.c.paused)) or conn.scalar(due) is None:
                return 0
        with self.writer() as conn:
            if conn.scalar(select(identity.c.paused)):
                return 0
            ids = list(conn.scalars(due))
            for key in ids:
                conn.execute(update(jobs).where(jobs.c.id == key).values(state="ready"))
                self._log(conn, "inbox.ready", key)
            return len(ids)

    def history(self, after, limit=100, inbox=False):
        stmt = select(events)
        if inbox:
            stmt = select(events, jobs.c.message).join(jobs, events.c.subject == jobs.c.id).where(
                events.c.kind == "inbox.ready")
        with self.engine.connect() as conn:
            rows = conn.execute(stmt.where(events.c.id > after).order_by(events.c.id).limit(limit))
            return [dict(row) for row in rows.mappings()]

    def diagnostics(self):
        with self.engine.connect() as conn:
            pending = conn.scalar(select(func.count()).select_from(jobs).where(jobs.c.state == "pending"))
            return {"storage": self.engine.dialect.name, "pending": pending,
                    "last_event_id": conn.scalar(select(func.max(events.c.id))) or 0}

    def close(self):
        self.engine.dispose()
