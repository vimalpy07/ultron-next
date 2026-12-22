"""Opt-in, local, half-duplex voice. Speech never enters the console command parser."""
from . import voice_screen, screen_vision
from .presentation import write as print, signal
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


def chat(client, sessions, scope, prompt, language, style, selection=None):
    key = ("ollama", scope)
    response = client.post("/v1/chat", timeout=95, json={
        "provider":"ollama", "scope":scope, "prompt":prompt,
        "conversation_id":sessions.get(key), "language":language, "style":style,
        "selection":selection})
    if response.status_code == 409:
        sessions.pop(key, None)
        return "That conversation or suggestion changed. Please try again."
    data = response.raise_for_status().json()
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


def turn(client, checks, sessions, audio, text, language, style, clock=time.monotonic):
    scope = checks.scope
    if not checks.local:
        raise VoiceExit()
    feedback = checks.interpret_reply(text)
    if feedback in {"tomorrow", "skip", "done", "pause"}:
        request = {"tomorrow": "Postpone this for 24 hours", "done": "Mark this follow-up finished",
                   "skip": "Skip this follow-up", "pause": "Pause check-ins for one hour"}[feedback]
        if not audio.say(request + "? Say confirm step or cancel plan."):
            return "Cancelled."
        if heard(audio, "approve") != "confirm step" or checks.interpret_reply(text) != feedback:
            return "Cancelled."
        return checks.respond(client, feedback)
    if feedback in {"continue", "discuss"}:
        prompt = text if feedback == "discuss" else "Suggest one next step for this note."
        return chat(client, sessions, scope, prompt, language, style, checks.selection)
    checks.clear_context()
    if intent(text) or not CONTROL.search(text):
        return chat(client, sessions, scope, text, language, style)
    if text.casefold().strip(".!? ") == "set a reminder":
        if not audio.say("What should I remind you about?"):
            return "Cancelled."
        message = heard(audio, "talk", language)
        if not message or message.casefold() in {"cancel", "cancel plan"}:
            return "Cancelled."
        Correction(scope=scope, text=message)
        plan = Plan(steps=[Step(action="reminder", value=message, seconds=0)])
    else:
        data = client.post("/v1/interpret", json={"prompt": text}, timeout=70).raise_for_status().json()
        plan = Plan.model_validate(data)
    if not plan.steps or all(s.action == "advice" for s in plan.steps):
        return chat(client, sessions, scope, text, language, style)
    steps = prepare(audio, plan.steps)
    if not steps:
        return "No steps ran. Please use the keyboard for that request."
    deadline = clock() + 90
    for index, step in enumerate(steps, 1):
        prompt = f"Step {index} of {len(steps)}. {describe(step)}. Say confirm step, or cancel plan."
        print(prompt)
        if (not audio.say(prompt) or heard(audio, "approve") != "confirm step"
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
        try:
            receipt = runner.execute(step, client, checks, anchor)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return " ".join(receipts + ["Last action unconfirmed. Remaining steps stopped. Check before retrying."])
        print(receipt)
        receipts.append("Reminder scheduled." if step.action == "reminder" else "Focus updated.")
    for step in steps:
        if step.action == "advice":
            try:
                receipts.append(chat(client, sessions, scope, step.value, language, style))
            except httpx.HTTPError:
                receipts.append("Local chat unavailable.")
    return " ".join(receipts)


def run_voice(client, checks, sessions, language, style, audio=None, desktop=None):
    if not checks.local:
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
            if checks.due.is_set():
                checks.due.clear()
                audio.say("You have a reminder. Details are on your screen.")
            if not active:
                if checks.notice.is_set():
                    checks.notice.clear()
                    if checks.context.allows():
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
                discussing = desktop.has_discussion(checks.scope)
            kind = voice_screen.route(text, discussing) if desktop else None
            if kind:
                try:
                    screen_vision.validate_question(text)
                except screen_vision.ScreenError as exc:
                    audio.say(str(exc))
                    continue
                print("Heard:", text)
                with checks.lock:
                    checks.clear_context()
                    reply, success = desktop.spoken_screen(client, checks, kind, text)
                    discussing = success or (discussing and kind != "region")
                    if not success:
                        print("ULTRON:",reply)
                    audio.say(reply)
                    checks.next_poll = time.monotonic() + 60
                active = True
                continue
            discussing = False
            print("Heard:", text)
            # No capture while the local model thinks or the assistant speaks.
            with checks.lock:
                try:
                    reply = turn(client, checks, sessions, audio, text, language, style)
                except (httpx.HTTPError, ValueError, TypeError, KeyError):
                    reply = "Local request failed. Check the console before retrying."
                print("ULTRON:", reply)
                if len(reply) > 1000:
                    print("Reading the first 1000 characters aloud.")
                audio.say(reply)
                checks.next_poll = time.monotonic() + 60
            active = True
    except VoiceExit:
        pass
    except SpeechError as exc:
        print(str(exc))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        print("Local speech failed. Check the installed Windows speech components.")
    finally:
        audio.close()
        signal("Off")
        print("Voice off. Microphone released.")
