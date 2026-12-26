"""Opt-in, local, half-duplex voice. Speech never enters the console command parser."""
from . import voice_screen, screen_vision
from .presentation import write as print, signal
from contextlib import nullcontext
import subprocess
import time
from datetime import datetime, timezone

import httpx

from .orchestration import Coordinator, CONTROL, describe, delay
from .planning import Plan, Step
from .personal import intent
from .speech import Speech, SpeechError, VoiceExit
from .contracts import Correction


def clean(text):
    return " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())


def _lock(checks):
    lock = getattr(checks, "lock", None)
    if lock is not None and hasattr(lock, "__enter__"):
        return lock
    return nullcontext()


def _working(checks):
    method = getattr(checks, "working", None)
    if method is not None:
        try:
            context = method()
        except Exception:
            context = None
        if hasattr(context, "__enter__") and hasattr(context, "__exit__"):
            return context
    return nullcontext()


def _state(checks):
    with _lock(checks):
        return checks.local, checks.scope


def _authorized(checks, scope, local):
    with _lock(checks):
        return checks.local == local and checks.scope == scope


def heard(audio, mode, language="english"):
    result = audio.listen(mode, language)
    text = clean(result["text"])
    key = text.casefold().strip(".!? ")
    if mode == "talk" and result.get("filtered") is True:
        if key in {"stop listening", "voice off"}:
            raise VoiceExit()
        return text if len(text) <= 500 else ""
    score = float(result["confidence"])
    if key in {"stop listening", "voice off"} and score >= .35:
        raise VoiceExit()
    if not .0 <= score <= 1.0:
        return ""
    if mode == "wake":
        return key if key == "hey ultron" and score >= .75 else ""
    if mode == "approve":
        return key if key == "confirm step" and score >= .85 else ""
    return text if score >= .40 and len(text) <= 500 else ""


def chat(client, sessions, scope, prompt, language, style, selection=None, *, authorize=None):
    key = ("ollama", scope)
    if authorize is not None and not authorize():
        return "Cancelled. Scope, provider or session changed."
    response = client.post("/v1/chat", timeout=95, json={
        "provider": "ollama", "scope": scope, "prompt": prompt,
        "conversation_id": sessions.get(key), "language": language, "style": style,
        "selection": selection})
    if response.status_code == 409:
        sessions.pop(key, None)
        return "That conversation or suggestion changed. Please try again."
    data = response.raise_for_status().json()
    if authorize is not None and not authorize():
        return "Cancelled. Scope, provider or session changed."
    sessions[key] = data["conversation_id"]
    return clean(data["reply"])


def prepare(audio, steps):
    """Resolve missing delays before reading any approval prompts."""
    if any(s.action not in {"focus", "reminder", "advice"} for s in steps):
        return None
    resolved = []
    for step in steps:
        if step.action == "reminder":
            if not step.value:
                return None
            if not step.seconds:
                if not audio.say(f"How long until I remind you to {step.value}? Say a number and unit."):
                    return None
                reply = heard(audio, "talk").casefold().rstrip(".")
                seconds = delay(reply)
                if not 0 < seconds <= 99999999:
                    return None
                step = step.model_copy(update={"seconds": seconds})
        resolved.append(step)
    return Plan(steps=resolved).steps


def turn(client, checks, sessions, audio, text, language, style, clock=time.monotonic, *, cancelled=None):
    local, scope = _state(checks)

    def authorized():
        if cancelled is not None and cancelled():
            return False
        return _authorized(checks, scope, local)

    if not local or not authorized():
        raise VoiceExit()
    feedback = checks.interpret_reply(text)
    if feedback in {"tomorrow", "skip", "done", "pause"}:
        request = {"tomorrow": "Postpone this for 24 hours", "done": "Mark this follow-up finished",
                   "skip": "Skip this follow-up", "pause": "Pause check-ins for one hour"}[feedback]
        if not audio.say(request + "? Say confirm step or cancel plan."):
            return "Cancelled."
        if (heard(audio, "approve") != "confirm step" or checks.interpret_reply(text) != feedback
                or not authorized()):
            return "Cancelled."
        return checks.respond(client, feedback)
    if feedback in {"continue", "discuss"}:
        with _lock(checks):
            selection = checks.selection
        prompt = text if feedback == "discuss" else "Suggest one next step for this note."
        return chat(client, sessions, scope, prompt, language, style, selection, authorize=authorized)
    with _lock(checks):
        if checks.scope == scope and checks.local == local:
            checks.clear_context()
    if not authorized():
        raise VoiceExit()
    if intent(text) or not CONTROL.search(text):
        return chat(client, sessions, scope, text, language, style, authorize=authorized)
    if text.casefold().strip(".!? ") == "set a reminder":
        if not audio.say("What should I remind you about?"):
            return "Cancelled."
        if not authorized():
            return "Cancelled."
        message = heard(audio, "talk", language)
        if not message or message.casefold() in {"cancel", "cancel plan"}:
            return "Cancelled."
        Correction(scope=scope, text=message)
        plan = Plan(steps=[Step(action="reminder", value=message, seconds=0)])
    else:
        if not authorized():
            return "Cancelled."
        data = client.post("/v1/interpret", json={"prompt": text}, timeout=70).raise_for_status().json()
        if not authorized():
            return "Cancelled. Scope or provider changed."
        plan = Plan.model_validate(data)
    if not plan.steps or all(s.action == "advice" for s in plan.steps):
        return chat(client, sessions, scope, text, language, style, authorize=authorized)
    steps = prepare(audio, plan.steps)
    if not steps:
        return "No steps ran. Please use the keyboard for that request."
    deadline = clock() + 90
    for index, step in enumerate(steps, 1):
        prompt = f"Step {index} of {len(steps)}. {describe(step)}. Say confirm step, or cancel plan."
        print(prompt)
        if (not authorized() or not audio.say(prompt) or heard(audio, "approve") != "confirm step"
                or clock() >= deadline or scope != checks.scope or not checks.local):
            return "Cancelled. No steps ran."
    # Keep the same bounded, typed action implementations as the console.
    runner = Coordinator()
    runner.scope = scope
    anchor = datetime.now(timezone.utc)
    receipts = []
    for step in steps:
        if step.action == "advice":
            continue
        if not authorized():
            return "Cancelled. No steps ran."
        try:
            receipt = runner.execute(step, client, checks, anchor)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return " ".join(receipts + ["Last action unconfirmed. Remaining steps stopped. Check before retrying."])
        print(receipt)
        receipts.append("Reminder scheduled." if step.action == "reminder" else "Focus updated.")
    for step in steps:
        if step.action == "advice":
            try:
                receipts.append(chat(client, sessions, scope, step.value, language, style, authorize=authorized))
            except httpx.HTTPError:
                receipts.append("Local chat unavailable.")
    return " ".join(receipts)


def run_voice(client, checks, sessions, language, style, audio=None, desktop=None):
    local, _ = _state(checks)
    if not local:
        print("Voice requires local Ollama. Microphone off.")
        return
    audio = audio or Speech()
    active = False
    discussing = False
    try:
        audio.open()
        audio.configure(language)
        print("Voice enabled. Say Hey Ultron, wait for the reply, then speak. Esc exits. Space stops playback.")
        while True:
            with _lock(checks):
                due = checks.due.is_set()
                if due:
                    checks.due.clear()
            if due:
                audio.say("You have a reminder. Details are on your screen.")
            if not active:
                with _lock(checks):
                    notice = checks.notice.is_set()
                    if notice:
                        checks.notice.clear()
                    allowed = checks.context.allows() if notice else False
                if notice and allowed:
                    audio.say("I have a suggestion. Say Hey Ultron, then continue, to discuss it.")
                if not heard(audio, "wake"):
                    continue
                audio.say("I'm listening.")
            text = heard(audio, "talk", language)
            if not text:
                active = False
                print("Waiting for Hey Ultron.")
                continue
            if desktop and desktop.discussion_synced:
                with _lock(checks):
                    current_scope = checks.scope
                discussing = desktop.has_discussion(current_scope)
            kind = voice_screen.route(text, discussing) if desktop else None
            if kind:
                try:
                    screen_vision.validate_question(text)
                except screen_vision.ScreenError as exc:
                    audio.say(str(exc))
                    continue
                print("Heard:", text)
                with _working(checks):
                    local_before, scope_before = _state(checks)
                    with _lock(checks):
                        if checks.local == local_before and checks.scope == scope_before:
                            checks.clear_context()
                    reply, success = desktop.spoken_screen(client, checks, kind, text)
                    if desktop.stop_voice.is_set() or desktop.closing.is_set():
                        raise VoiceExit()
                    still = _authorized(checks, scope_before, local_before)
                    if not still:
                        discussing = False
                        print("Notebook or provider changed. Screen answer discarded.")
                        continue
                    discussing = success or (discussing and kind != "region")
                    if not success:
                        print("ULTRON:", reply)
                    audio.say(reply)
                    with _lock(checks):
                        if checks.local == local_before and checks.scope == scope_before:
                            checks.next_poll = time.monotonic() + 60
                active = True
                continue
            discussing = False
            print("Heard:", text)
            # No capture while the local model thinks or the assistant speaks.
            with _working(checks):
                local_before, scope_before = _state(checks)

                def stop_requested():
                    return desktop is not None and (desktop.stop_voice.is_set() or desktop.closing.is_set())

                try:
                    reply = turn(client, checks, sessions, audio, text, language, style,
                                 cancelled=stop_requested)
                except (httpx.HTTPError, ValueError, TypeError, KeyError):
                    reply = "Local request failed. Check the console before retrying."
                if stop_requested():
                    raise VoiceExit()
                if not _authorized(checks, scope_before, local_before):
                    print("Notebook or provider changed. Request cancelled.")
                    active = True
                    continue
                print("ULTRON:", reply)
                if len(reply) > 1000:
                    print("Reading the first 1000 characters aloud.")
                audio.say(reply)
                with _lock(checks):
                    if checks.local == local_before and checks.scope == scope_before:
                        checks.next_poll = time.monotonic() + 60
            active = True
    except VoiceExit:
        pass
    except SpeechError as exc:
        print(str(exc))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        print("Local speech failed. Check the installed Windows speech components.")
    finally:
        closed = audio.close()
        if closed is False:
            print("Local speech cleanup incomplete. Close any microphone helper that is still running.")
        signal("Off")
        print("Voice off. Microphone released.")
