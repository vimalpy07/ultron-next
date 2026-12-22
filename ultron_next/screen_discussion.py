"""Shared in-memory screen discussion state for text and voice assistance."""
from dataclasses import dataclass, field
import re
from time import monotonic
import uuid


FOLLOW_SECONDS = 300
MAX_FIRST_CHARS = 3000
MAX_TURNS = 3
MAX_TURN_QUESTION_CHARS = 250
MAX_TURN_ANSWER_CHARS = 1200
MAX_TOTAL_CONTEXT_CHARS = 4500


def is_follow_up(text):
    """Leave ordinary commands and unrelated conversation on the usual route."""
    line = (text or "").strip()
    if not line:
        return False
    return bool(
        re.match(
            r"^(?:(?:can|could|would) you )?(?:"
            r"(?:give|show) (?:me )?(?:a |an )?(?:simpler |small |another |different |practical )*example|"
            r"(?:explain|simplify|clarify|elaborate on) (?:it|that|this|step \d+|the (?:first|second|last) step)|"
            r"(?:why|how|what|where|does|is|can|which)\b.*\b(?:here|that|it|this|they|those|these|step \d+)|"
            r"(?:why|how so|what next|more detail|simpler please)(?=[?.! ]*$))\b",
            line,
            re.I,
        )
        or re.fullmatch(
            r"(?:please )?(?:explain (?:more|again)|simpler please|say that again|"
            r"what does that mean|give me another example)[?.!]*",
            line,
            re.I,
        )
    )


@dataclass
class ScreenDiscussion:
    """In-memory, session-scoped context for one active screen discussion."""
    scope: str
    expires: float
    first: str
    turns: list[tuple[str, str]] = field(default_factory=list)
    discussion_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def __post_init__(self):
        self.first = (self.first or "")[:MAX_FIRST_CHARS]
        self._trim_turns()

    @classmethod
    def start(cls, scope, answer, *, ttl=FOLLOW_SECONDS, now=None):
        current = monotonic() if now is None else now
        return cls(scope=scope, expires=current + ttl, first=answer)

    @property
    def last(self):
        if not self.turns:
            return ""
        question, answer = self.turns[-1]
        return f"{question}\n{answer}" if question else answer

    def __getitem__(self, key):
        if key in ("scope", "expires", "first", "last", "turns", "discussion_id"):
            return getattr(self, key)
        raise KeyError(key)

    def is_active(self, scope, provider="ollama", *, now=None):
        current = monotonic() if now is None else now
        return (
            provider == "ollama"
            and self.scope == scope
            and current < self.expires
            and bool(self.first)
        )

    def _trim_turns(self):
        if len(self.turns) > MAX_TURNS:
            self.turns = self.turns[-MAX_TURNS:]
        while self.turns and len(self.context()) > MAX_TOTAL_CONTEXT_CHARS:
            if len(self.turns) > 1:
                self.turns.pop(0)
            else:
                question, answer = self.turns[0]
                budget = max(0, MAX_TOTAL_CONTEXT_CHARS - len(self.first) - len(question) - 4)
                if budget == 0:
                    self.turns.clear()
                else:
                    self.turns[0] = (question, answer[:budget])
                break

    def record_comparison(self, current, answer):
        if current:
            self.first = current[:MAX_FIRST_CHARS]
        self.record_followup("Check again", answer)

    def record_followup(self, question, answer):
        q = (question or "").strip()[:MAX_TURN_QUESTION_CHARS]
        a = (answer or "").strip()[:MAX_TURN_ANSWER_CHARS]
        self.turns.append((q, a))
        self._trim_turns()

    def context(self):
        if not self.turns:
            return self.first
        history = "\n".join(f"{q}\n{a}" if q else a for q, a in self.turns)
        return f"{self.first}\n{history}"
