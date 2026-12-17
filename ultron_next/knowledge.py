"""Scoped views of existing notes. Never turn a similarity match into an edit."""
from collections import defaultdict
from datetime import datetime
import re
from sqlalchemy import select
from . import personal, continuity
from .memory import folded, tokens, recall
from .store import notes, events, Conflict

ROLES = r"friend|best friend|colleague|coworker|teammate|mentor|manager|sister|brother|father|mother|partner|wife|husband|client"
PERSON = re.compile(rf"^(?:my (?:{ROLES}) is (.+)|(.+?) is my (?:{ROLES}))$", re.I)
ALIASES = (
    {"job","profession","occupation","career","employer","work","role"},
    {"coworker","colleague","teammate"},
    {"reside","live","home","city","based"},
    {"fitness","exercise","gym","workout"},
    {"instrument","music","musical","violin","guitar","piano"},
    {"coding","programming","developer","software"},
    {"studying","study","learn","learning","education"},
    {"deadline","due","target"},
)
WEIGHT = {"goal":3, "unfinished":3, "intention":2, "preference":2, "experience":1}


def pin(db, scope, key, updated, value):
    with db.writer() as conn:
        row = conn.execute(select(notes.c.id).where(notes.c.id == key, notes.c.scope == scope,
                           notes.c.updated == updated)).first()
        if not row:
            raise Conflict("Note changed. Refresh Memory first.")
        if (key in pinned(conn)) != value:
            db._log(conn, "memory.pin" if value else "memory.unpin", key)
    return {"pinned":value}


def pinned(conn):
    keys = set()
    for kind, key in conn.execute(select(events.c.kind, events.c.subject).where(
            events.c.kind.in_(("memory.pin","memory.unpin"))).order_by(events.c.id)):
        (keys.add if kind == "memory.pin" else keys.discard)(key)
    return keys


def canonical(text):
    text = folded(text).replace("’","'").replace("i'm ", "i am ")
    return re.sub(r"\s+", " ", text.rstrip(" .!?"))


def analyze(rows, pins=()):
    groups, slots = defaultdict(list), defaultdict(list)
    result = []
    for row in rows:
        item = dict(row, pinned=row["id"] in pins, review="")
        result.append(item)
        if row["kind"] == "discussion":
            continue
        key = canonical(row["text"])
        groups[key].append(item)
        slot = personal.field(row["text"])
        if slot:
            slots[slot].append(item)
    for group in groups.values():
        if len(group) > 1:
            for row in group:
                row["review"] = "Possible duplicate"
    for slot, group in slots.items():
        if len({canonical(row["text"]) for row in group}) > 1:
            for row in group:
                row["review"] = "Check " + slot
    return result


def rank(rows, query="", *, chat=False):
    words = tokens(query)
    related = set()
    for group in ALIASES:
        if words & group:
            related.update(group)
    resume = words & {"continue","unfinished","resume","next","intentions","left","goals"}
    ranked = []
    for row in rows:
        text = row["text"]
        terms = tokens(text + " " + row["kind"])
        hits = len(words & terms)
        nearby = 0 if chat else len((related - words) & terms)
        exact = bool(query.strip() and folded(query) in folded(text))
        base = 8 * hits + 12 * exact + 3 * min(nearby,2)
        if chat:
            if row["review"].startswith("Check "):
                continue
            if resume and row["kind"] in {"intention","unfinished","goal"}:
                base += 6
            if row["kind"] == "preference":
                base += 1
        if query.strip() and not base:
            continue
        score = base + 5 * row["pinned"] + WEIGHT.get(row["kind"],0)
        ranked.append((score, row))
    ranked.sort(key=lambda pair: (pair[0], pair[1]["updated"], pair[1]["id"]), reverse=True)
    found, seen = [], set()
    for _, row in ranked:
        key = canonical(row["text"])
        if chat and key in seen:
            continue
        found.append(row)
        seen.add(key)
    return found


def notebook(db, scope, include_discussions=False):
    with db.engine.connect() as conn:
        pins = pinned(conn)
    return analyze(recall(db, scope, include_discussions=include_discussions), pins)


def lookup(prompt):
    q = folded(prompt).strip(" .?!")
    m = re.fullmatch(r"(?:who is|who's) (?:my )?([\w'-]+(?: [\w'-]+){0,3})",q)
    if m and m[1] not in {"ultron","my employer","employer","your creator"}:
        return "person", m[1]
    m = re.fullmatch(r"(?:show (?:me )?(?:the )?(?:history|timeline) (?:of|for)|"
                     r"what (?:do you remember|do you know) about (?:my project|project)) (.{1,70})",q)
    if m:
        return "timeline", m[1]
    if q in {"what happened yesterday","what did i do yesterday","what did i do today"}:
        return "day",q.split()[-1]
    return None


def answer(rows, lookup, now):
    mode, term = lookup
    found = []
    for row in rows:
        text = continuity.content(row)
        if mode == "person":
            if row["kind"] == "discussion" or not PERSON.fullmatch(text.strip(" .!")):
                continue
        elif mode == "day":
            days = (datetime.fromtimestamp(now).date()-datetime.fromtimestamp(row["created"]).date()).days
            if row["kind"] not in {"experience","discussion"} or days != int(term=="yesterday"):
                continue
        if mode != "day" and not re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", folded(text)):
            continue
        found.append(row)
    found.sort(key=lambda r:r["created"], reverse=True)
    if not found:
        return None
    chosen = found[:6]
    lines = []
    for row in chosen:
        date = datetime.fromtimestamp(row["created"]).strftime("%d %b %Y")
        text = continuity.content(row)
        if mode == "person":
            text = re.sub(r"\bmy\b","your",text,flags=re.I)
            lines.append(text[:1].upper()+text[1:])
        else:
            lines.append(f"Saved {date} · {text}")
    return "\n".join(lines), [r["id"] for r in chosen]


async def explore(db, models, scope, query):
    import asyncio
    rows = await asyncio.to_thread(notebook, db, scope, True)
    found = rank(rows, query)
    if not query.strip() or len(found) >= 8:
        return found
    allow = (await asyncio.to_thread(continuity.configure, db, scope))["enabled"]
    seen = {r["id"] for r in found}
    pool = [r for r in rank(rows) if r["id"] not in seen and (allow or r["kind"] != "discussion")][:16]
    if pool and hasattr(models,"related"):
        chosen = await models.related(query, pool)
        found += [row for row in pool if row in chosen]
    return found
