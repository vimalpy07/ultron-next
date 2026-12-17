"""Owner console check-ins. Store decisions as IDs in the existing event log."""
from datetime import datetime
from sqlalchemy import select, case, func
from .store import events, notes, identity, Conflict

DAY = 86400
WAIT = 3600
QUESTIONS = {
    "unfinished": "Want to pick up where you left off?",
    "intention": "Is this still something you want to do?",
    "goal": "Want help choosing one small step toward this goal?",
}


def latest(conn, *kinds):
    return conn.execute(select(events).where(events.c.kind.in_(kinds))
                        .order_by(events.c.id.desc()).limit(1)).mappings().first()


WINDOWS = {"anytime": (8, 21), "morning": (8, 12), "afternoon": (12, 17), "evening": (17, 21)}
DECISIONS = ("initiative.done", "initiative.skip", "initiative.tomorrow")
CHANGES = ("memory.saved", "memory.corrected")
TRACKED = ("initiative.offered", *DECISIONS, *CHANGES)


def status(conn, now):
    switch = latest(conn, "initiative.on", "initiative.off")
    enabled = bool(switch and switch["kind"] == "initiative.on")
    daily = latest(conn, "initiative.daily", "initiative.notes")
    window = latest(conn, "initiative.window")
    period = window["subject"] if window else "anytime"
    start, end = WINDOWS[period]
    last = latest(conn, "initiative.offered")
    snooze = latest(conn, "initiative.snooze")
    # Two consecutive explicit skips buy an extra quiet day. Silence isn't feedback.
    recent = conn.execute(select(events.c.kind, events.c.created).where(
        events.c.kind.in_(DECISIONS)).order_by(events.c.id.desc()).limit(2)).all()
    rest = (recent[0].created + 2 * DAY if len(recent) == 2 and
            all(r.kind == "initiative.skip" for r in recent) else 0)
    # A manual preview has no "offered" event. Its reply still buys quiet time.
    postponed = latest(conn, "initiative.tomorrow")
    until = max(postponed["created"] + DAY if postponed else 0,
                recent[0].created + WAIT if recent else 0,
                last["created"] + DAY if last else 0, snooze["created"] + WAIT if snooze else 0, rest)
    return dict(enabled=enabled, paused=bool(conn.scalar(select(identity.c.paused))),
                daily=bool(daily and daily["kind"] == "initiative.daily"), period=period,
                quiet=not start <= datetime.fromtimestamp(now).hour < end,
                resting=rest > now, blocked_until=until if until > now else None)


def configure(db, action):
    with db.writer() as conn:
        info = status(conn, db.clock())
        if action in WINDOWS:
            if action != info["period"]:
                db._log(conn, "initiative.window", action)
        elif action in {"daily", "notes"}:
            if info["daily"] != (action == "daily"):
                db._log(conn, "initiative." + action)
        elif action == "snooze" or (action in {"on", "off"} and info["enabled"] != (action == "on")):
            db._log(conn, "initiative." + action)
        return status(conn, db.clock())


def last_event(conn, key, updated):
    return conn.execute(select(events).where(events.c.subject == key, events.c.created >= updated,
                        events.c.kind.in_(TRACKED)).order_by(events.c.id.desc()).limit(1)).mappings().first()


def feedback(db, scope, key, updated, revision, action):
    if action not in {"tomorrow", "done", "skip"}:
        raise ValueError("Unknown feedback")
    with db.writer() as conn:
        row = conn.execute(select(notes).where(notes.c.scope == scope, notes.c.id == key,
                           notes.c.kind.in_(QUESTIONS), notes.c.updated == updated)).first()
        event = last_event(conn, key, updated)
        if (not row or (event["id"] if event else 0) != revision or
                (event and event["kind"] in DECISIONS)):
            raise Conflict("Check-in changed. Ask for a fresh check-in.")
        db._log(conn, "initiative." + action, key)
        return status(conn, db.clock())


def candidate(conn, scope, now, preview):
    info = status(conn, now)
    if not preview and (not info["enabled"] or info["paused"] or info["quiet"] or info["blocked_until"]):
        return None
    n = notes.c
    # Join only the latest check-in decision for the current version of each note.
    # Event IDs break ties when a correction and a decision have identical timestamps.
    history = select(events.c.subject, func.max(events.c.id).label("revision")).where(
        events.c.kind.in_(TRACKED)).group_by(events.c.subject).subquery()
    stmt = select(notes, events.c.id.label("revision")).select_from(notes).outerjoin(
        history, history.c.subject == n.id).outerjoin(events, events.c.id == history.c.revision).where(
        n.scope == scope, n.kind.in_(QUESTIONS))
    tomorrow = events.c.kind == "initiative.tomorrow"
    fresh = events.c.id.is_(None) | events.c.kind.in_(CHANGES)
    if preview:
        stmt = stmt.where(fresh | (events.c.kind == "initiative.offered"))
    else:
        stmt = stmt.where(n.updated <= now - WAIT, fresh | (tomorrow & (events.c.created <= now - DAY)))
    priority = case((tomorrow, -1), (n.kind == "unfinished", 0), (n.kind == "intention", 1), else_=2)
    row = conn.execute(stmt.order_by(priority, n.updated.desc(), n.id).limit(1)).mappings().first()
    if row:
        return dict(id=row["id"], kind=row["kind"], updated=row["updated"], revision=row["revision"] or 0,
                    text=row["text"], question=QUESTIONS[row["kind"]])
    if info["daily"] and scope == "personal" and not (preview and info["blocked_until"]):
        hour = datetime.fromtimestamp(now).hour
        day = datetime.fromtimestamp(now).toordinal()
        if hour < 12:
            greeting = "Good morning"
            options = ("What would make today a good day?", "What deserves your attention first today?")
        elif hour < 17:
            greeting = "Good afternoon"
            options = ("Is there one thing I can help you finish?", "What's been taking up your attention today?")
        else:
            greeting = "Good evening"
            options = ("What would you like to pick up tomorrow?", "What went well today?")
        question = f"{greeting}, {conn.scalar(select(identity.c.owner)).split()[0]}. {options[day % len(options)]}"
        return dict(id=None, kind="conversation", question=question)
    return None


def check(db, scope, preview=False):
    with db.engine.connect() as conn:
        row = candidate(conn, scope, db.clock(), preview)
    if row and not preview:
        with db.writer() as conn:
            row = candidate(conn, scope, db.clock(), False)
            if row:
                db._log(conn, "initiative.offered", row["id"])
                if row["id"]:
                    row["revision"] = last_event(conn, row["id"], row["updated"])["id"]
    return row


def selected(db, scope, key, updated):
    with db.engine.connect() as conn:
        row = conn.execute(select(notes).where(notes.c.scope == scope, notes.c.id == key,
                           notes.c.kind.in_(QUESTIONS), notes.c.updated == updated)).mappings().first()
        event = last_event(conn, key, updated)
    if not row or (event and event["kind"] in DECISIONS):
        raise Conflict("Note changed or unavailable. Request a fresh check-in.")
    return dict(row)
