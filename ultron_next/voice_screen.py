"""Desktop voice requests wait for a manual preview or a text-only follow-up."""
import re
from threading import Event
from time import monotonic

from . import screen_compare, screen_vision as vision
from .screen_discussion import ScreenDiscussion, is_follow_up


def route(text, discussing):
    question = re.sub(r"^(?:hey )?ultron[, ]+", "", text, flags=re.I)
    if screen_compare.requested(question):
        return "compare"
    if vision.requested_mode(question):
        return "region"
    if discussing and is_follow_up(question):
        return "follow"
    return None


class Request:
    def __init__(self, kind, question, scope):
        self.kind = kind
        self.question = question
        self.scope = scope
        self.deadline = monotonic() + 150
        self.ready = Event()
        self.preview = None
        self.failure = "Screen request cancelled."

    def resolve(self, preview=None):
        if self.ready.is_set() or monotonic() >= self.deadline:
            if preview:
                preview.discard()
            return False
        self.preview = preview
        self.ready.set()
        return True


def review(window, request):
    """Main thread only. Never place speech in the typed-command queue."""
    screen = window.screen
    try:
        if (not window.voice or window.finished or screen.waiting or window.session.stop_voice.is_set()
                or window.session.closing.is_set() or window.data.get("pending")
                or window.data.get("provider") != "ollama" or window.data.get("scope") != request.scope
                or request.ready.is_set() or monotonic() >= request.deadline):
            return
        info = window.discussion
        active = (
            info.is_active(request.scope, window.data.get("provider", "ollama"))
            if isinstance(info, ScreenDiscussion)
            else bool(info and info["scope"] == request.scope and monotonic() < info["expires"])
        )
        if request.kind in {"compare", "follow"} and not active:
            request.failure = "Ask me to explain a screen selection first."
            return
        if request.kind == "follow":
            context = info.context() if isinstance(info, ScreenDiscussion) else info["first"] + "\n" + info["last"]
            discussion_id = getattr(info, "discussion_id", None)
            preview = vision.FollowUp(
                info["scope"], info["expires"], context, request.question, discussion_id=discussion_id,
            )
            preview.generation = getattr(window, "discussion_generation", 0)
            if request.resolve(preview):
                screen.preview = preview
                screen.sent = screen.waiting = True
                screen.voice_request = request
                window.phase = "Analyzing screen"
            return
        window.restore()
        screen.voice_request = request
        screen.start("region",compare=request.kind=="compare")
    finally:
        if not screen.waiting or screen.voice_request is not request:
            if screen.voice_request is request:
                screen.voice_request = None
            request.resolve()


def speakable(answer):
    # The desktop keeps the full answer. Never read beyond the speech engine limit.
    text = " ".join(answer.replace("*","").replace(chr(96),"").split())
    if len(text) <= 960:
        return text
    return text[:930].rsplit(" ",1)[0] + ". The rest is in Conversation."
