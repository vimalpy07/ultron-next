"""Local, short-lived context for English check-in replies."""
import re
from .memory import folded, tokens


def question(note, owner, focused=False):
    """Keep quoted details separate from generated prose when the subject is unclear."""
    name = owner.split()[0] if owner and not focused else ""
    prefix = f"{name}, " if name else ""
    text = " ".join(note["text"].split()).rstrip(".!")
    text = re.sub(r"\bmy\b", "your", text, flags=re.I)
    task = re.match(r"^(?:I (?:promised to|plan to|will|need to|want to)|my goal is to|your goal is to) (.+)$",
                    text, re.I)
    if task:
        action = task[1]
        project = re.fullmatch(r"(?:finish|complete|work on|continue|build) ((?:your|the|our) .+)", action, re.I)
        if project and not re.search(r"\b(?:and|then|I)\b", project[1], re.I):
            return prefix + ("how" if name else "How") + f" is {project[1]} coming along?"
        if not re.search(r"\b(?:I|me|myself)\b", action, re.I):
            return prefix + ("want" if name else "Want") + f" help finding a way to {action}?"
    return f"Let’s revisit “{note['text']}”. {note['question']}"


def reply(text):
    """Use a full utterance for durable decisions. Never guess from a keyword."""
    q = folded(text).replace("’", "'").strip(" .!?")
    q = re.sub(r"^(?:hey |okay[, ]+|ok[, ]+)?(?:ultron[, ]+)?(?:please |can you |could you |would you )?", "", q)
    q = re.sub(r"[, ]+(?:please|thanks|thank you|ultron)$", "", q)
    if re.fullmatch(r"(?:(?:not (?:now|today)|i'm busy)[, ]+)?(?:(?:ask|check|follow up|come back|try|revisit|bring|let's do|let's discuss|let's try)"
                    r"(?: (?:me|again|back|in|with|on|about|this|it|that|up)){0,5} )?tomorrow(?: instead)?", q):
        return "tomorrow"
    if re.fullmatch(r"(?:i(?:'ve| have)? )?(?:(?:just|already|finally) )?(?:finished|completed|done|wrapped up)"
                    r"(?: (?:this|it|that|the task|the project))?(?: already)?|"
                    r"(?:it|this|that)(?:'s| is) (?:already )?(?:done|finished|complete|completed)|mark this finished|all done", q):
        return "done"
    if re.fullmatch(r"(?:skip|drop|dismiss) (?:it|that|this|this one|this check-in)|"
                    r"(?:stop asking|don't ask me|don't check in) about (?:it|this|that)(?: again)?", q):
        return "skip"
    if q == "not today":
        return "tomorrow"
    if re.fullmatch(r"not (?:now|right now)|maybe later|later|i(?:'m| am) busy (?:now|right now)|give me an hour", q):
        return "pause"
    if re.fullmatch(r"(?:yes[, ]+)?(?:let's |let us )?(?:continue|resume|pick (?:it|this) up|"
                    r"get started|work on (?:it|this)|do (?:it|this)|continue where we left off)", q):
        return "continue"
    if re.match(r"^(?:(?:yes[, ]+)?help me\b|i(?:'m| am) (?:stuck|struggling|blocked)\b|"
                r"(?:how|where) (?:do|should|can) (?:i|we) (?:start|begin|continue|finish)\b|"
                r"what(?:'s| is) (?:my |the )?next step\b|break (?:this|it|that) down\b|"
                r"i (?:haven't|have not) (?:started|finished)\b)", q):
        return "discuss"
    window = re.fullmatch(r"(?:i prefer |i'd prefer )?(morning|afternoon|evening)s? "
                          r"(?:are better(?: for me)?|work better(?: for me)?|for check.ins)", q)
    if window:
        return window[1]
    return None


def related_projects(note, rows):
    """Add only saved projects with a matching title, from the same notebook."""
    words = tokens(note["text"])
    related = []
    for row in rows:
        if row["id"] == note["id"] or not row["text"].startswith("Projects — "):
            continue
        titles = row["text"].removeprefix("Projects — ").split(" · ")
        for title in titles:
            name = re.split(r"\s[–—-]\s", title)[0].strip(" .")
            if name and tokens(name) and tokens(name) <= words and folded(name) in folded(note["text"]):
                related.append({**row, "text": "Project — " + title})
                break
    return related[:2]
