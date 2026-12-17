"""Explicit owner notes. Never store inferred facts or whole conversations."""
import re
from hashlib import sha256
from unicodedata import normalize
from uuid import uuid4

from sqlalchemy import Column, Float, String, Table, Text, UniqueConstraint, select


def declare(meta):
    return Table("next_memories", meta,
        Column("id", String(32), primary_key=True),
        Column("scope", String(48), nullable=False),
        Column("kind", String(16), nullable=False),
        Column("text", Text, nullable=False),
        Column("digest", String(64), nullable=False),
        Column("created", Float, nullable=False),
        Column("updated", Float, nullable=False),
        UniqueConstraint("scope", "digest"))


def folded(text):
    return " ".join(normalize("NFKC", text).casefold().split())


def tokens(text):
    return set(re.findall(r"[\w\u0b80-\u0bff]+", folded(text))) - {
        "the", "my", "what", "is", "a", "an", "do", "i", "and", "to", "in", "of", "for", "me"}


def public(row):
    return dict(source="owner", **{k: v for k, v in row.items() if k != "digest"})


def change(db, scope, key=None, text=None, kind=None, expected=None):
    with db.writer() as conn:
        return _change(db, conn, scope, key, text, kind, expected)


def save_group(db, scope, entries):
    # One confirmed group either commits together or leaves the notebook unchanged.
    with db.writer() as conn:
        return [_change(db, conn, scope, None, text, kind, None) for kind, text in entries]


def _change(db, conn, scope, key, text, kind, expected):
    from .store import notes, Conflict
    editing = bool(key)
    base = select(notes).where(notes.c.scope == scope)
    if key:
        row = conn.execute(base.where(notes.c.id == key)).mappings().first()
        if row is None:
            raise Conflict("Unknown memory in this scope.")
        if expected is not None and row["updated"] != expected:
            raise Conflict("The note changed. Review it again.")
        target = notes.c.id == key
        if text is None:
            conn.execute(notes.delete().where(target))
            db._log(conn, "memory.forgotten", key)
            return {"forgotten": key}
        kind = row["kind"]
    digest = sha256(folded(text).encode()).hexdigest()
    same = conn.execute(base.where(notes.c.digest == digest)).mappings().first()
    if same and same["id"] != key:
        if key or same["kind"] != kind:
            raise Conflict("That note already exists.")
        return public(same)
    now = db.clock()
    if key:
        conn.execute(notes.update().where(target).values(text=text, digest=digest, updated=now))
    else:
        key = uuid4().hex
        conn.execute(notes.insert().values(id=key, scope=scope, kind=kind, text=text,
                                           digest=digest, created=now, updated=now))
    db._log(conn, "memory.corrected" if editing else "memory.saved", key)
    return public(conn.execute(base.where(notes.c.id == key)).mappings().one())


def recall(db, scope, query="", *, chat=False, include_discussions=False):
    from .store import notes
    words = tokens(query)
    resume = words & {"resume", "continue", "unfinished", "next", "intentions", "left", "goals"}
    ranked = []
    with db.engine.connect() as conn:
        for row in conn.execute(select(notes).where(notes.c.scope == scope)).mappings():
            if row["kind"] == "discussion" and not include_discussions:
                continue
            score = 3 * len(words & tokens(row["text"] + " " + row["kind"]))
            if chat:
                score += int(row["kind"] == "preference")
                if resume and row["kind"] in {"unfinished", "intention", "goal"}:
                    score += 4
            if score or not (chat or query) or (query and folded(query) in folded(row["text"])):
                ranked.append((score, public(row)))
    ranked.sort(key=lambda pair: (pair[0], pair[1]["updated"], pair[1]["id"]), reverse=True)
    return [item for _, item in (ranked[:4] if chat else ranked)]
