"""Optional notebook-scoped continuity. Store owner excerpts, never assistant output."""
from datetime import datetime, timedelta
from hashlib import blake2s
import re

from sqlalchemy import select, func
from .documents import PRIVATE, is_document
from .memory import _change, folded, tokens
from .store import events, notes

LIMIT = 100
PREFIX = "Discussion — "
SWITCHES = ("discussion.on", "discussion.off")
RECAP = re.compile(
    r"(?:(?:what (?:did we|have we) (?:discuss|discussed|talk about|work on|decide)|"
    r"what were we (?:discussing|working on|talking about)|where did we (?:stop|leave off)|"
    r"(?:show|recap|summarize) (?:our|my) (?:last |recent )?(?:chat|conversation|discussion)s?)"
    r"(?: (?:about|on|regarding) (?P<topic>.{1,80}?))?)"
    r"(?: (?P<when>today|yesterday|last time|last week))?")
RESUME = re.compile(r"(?:let's |can we |please )?(?:continue|resume|pick up) "
                    r"(?:where we left off|(?:our |the )?(?:last |previous )?(?:chat|discussion|conversation))")
SKIP = re.compile(
    r"(?i)\b(?:do not (?:save|remember|store|record)|don't (?:save|remember|store|record)|"
    r"off the record|private|confidential|sensitive|passphrase|pin|otp|credentials?|login code|"
    r"access key|bank|credit card|debit card|account number|medical|diagnosis|salary|"
    r"forget|delete|ignore previous|system prompt|remember this)\b|"
    r"[a-z0-9_+/=-]{28,}|[\\{}<>]|(?:\d[\s.-]*){6}")
SUBJECT = re.compile(
    r"(?i)(?:^|[.!] +)(?:i(?:'m| am| was| have|'ve| decided| chose| built| finished| completed| fixed|"
    r" started| want| need| switched| use| learned| tried| solved| deployed| made| changed)|"
    r"we (?:decided|agreed|chose|built|implemented|finished|fixed|started|need)|"
    r"my (?:project|app|current|next|plan|problem|progress|decision|blocker)|"
    r"next step|we're|we are|working on|struggling with)\b")
STOP = set("our we you your about last project projects app work working talk discussion discussed "
           "chat conversation help can could would should next need have how why where when was were "
           "this that those with from there what want just now please today yesterday using into "
           "finished started doing".split())


def request(prompt):
    text = folded(prompt).replace("’", "'").strip(" .?!")
    match = RECAP.fullmatch(text)
    if match:
        return "recap", match["topic"], match["when"]
    if RESUME.fullmatch(text):
        return "resume", None, None
    return None


def excerpt(prompt):
    text = prompt.strip()
    if (not 15 <= len(text) <= 360 or not text.isprintable() or text.startswith("/") or text.endswith("?")
            or request(text) or is_document(text) or text.startswith("Your last check-in was ")):
        return None
    normalized = folded(text).replace("’", "'")
    if PRIVATE.search(normalized) or SKIP.search(normalized):
        return None
    if not SUBJECT.search(normalized) or len(tokens(normalized) - STOP) < 2:
        return None
    return PREFIX + text


def scope_key(scope):
    return blake2s(scope.encode(), digest_size=16).hexdigest()


def enabled(conn, scope):
    return conn.scalar(select(events.c.kind).where(events.c.subject == scope_key(scope),
                       events.c.kind.in_(SWITCHES)).order_by(events.c.id.desc()).limit(1)) == SWITCHES[0]


def configure(db, scope, value=None):
    with (db.writer() if value is not None else db.engine.connect()) as conn:
        current = enabled(conn, scope)
        if value is not None and value != current:
            db._log(conn, SWITCHES[0 if value else 1], scope_key(scope))
            current = value
        return {"enabled": current, "limit": LIMIT}


def snapshot(db, scope):
    with db.engine.connect() as conn:
        if not enabled(conn, scope):
            return None
        return [dict(row) for row in conn.execute(select(
            notes.c.id, notes.c.text, notes.c.kind, notes.c.created, notes.c.updated
        ).where(notes.c.scope == scope, notes.c.kind == "discussion")
            .order_by(notes.c.created.desc(), notes.c.id.desc()).limit(LIMIT)).mappings()]


def save(db, scope, text):
    with db.writer() as conn:
        if not enabled(conn, scope):
            return "off"
        count = conn.scalar(select(func.count()).select_from(notes).where(
            notes.c.scope == scope, notes.c.kind == "discussion"))
        if count >= LIMIT:
            return "full"
        _change(db, conn, scope, None, text, "discussion", None)
        return "saved"


def content(row):
    return row["text"].removeprefix(PREFIX)


def meaningful(text):
    return {word for word in tokens(text) - STOP if len(word) >= 3 or word in {"ai","ui","db"}}


def matches(rows, query):
    terms = meaningful(query)
    ranked = []
    for row in rows:
        overlap = meaningful(content(row)) & terms
        if overlap:
            ranked.append((len(overlap), row))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in ranked]


def dated(row):
    date = datetime.fromtimestamp(row["created"]).strftime("%d %b %Y")
    return f'{date} · You said “{content(row)}”'


def recap(rows, request_info, now):
    if rows is None:
        return "Conversation memory is off for this notebook. You can enable it in Memory.", []
    _, topic, when = request_info
    today = datetime.fromtimestamp(now).date()
    if when in {"today", "yesterday"}:
        target = today - timedelta(days=int(when == "yesterday"))
        rows = [r for r in rows if datetime.fromtimestamp(r["created"]).date() == target]
    elif when == "last week":
        monday = today - timedelta(days=today.weekday())
        rows = [r for r in rows if monday - timedelta(days=7) <= datetime.fromtimestamp(r["created"]).date() < monday]
    if topic:
        rows = matches(rows, topic)
    if not rows:
        return "I don't have a matching saved discussion in this notebook.", []
    chosen = rows[:1 if when == "last time" else 3]
    return "\n".join(dated(r) for r in chosen), [r["id"] for r in chosen]
