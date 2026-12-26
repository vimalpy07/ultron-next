"""Run a local owner console with a private ephemeral API token. Cloud chat requires explicit selection."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
import re
import secrets
import socket
import threading
import time
from uuid import uuid4

import httpx
import uvicorn

from ultron_next.api import create_app
from ultron_next.presentation import attach, write as print
from ultron_next.speech import Speech
from ultron_next.awareness import Awareness
from ultron_next import checkin_context, continuity
from ultron_next.personal import intent
from ultron_next.documents import is_document
from ultron_next.config import Settings
from ultron_next.voice import run_voice
from ultron_next.interaction import Dialogue
from ultron_next.orchestration import Coordinator
from ultron_next.personality import LANGUAGES, STYLES


class CheckIns:
    def __init__(self):
        self.lock = threading.RLock()
        self._poll_lock = threading.Lock()
        self._working = 0
        self.processing = threading.Event()
        self.context = Awareness()
        self.scope = "personal"
        self.local = True
        self.selection = None
        self.revision = 0
        self.owner = ""
        self.style = "balanced"
        self.reply_until = 0
        self.daily_question = ""
        self.drafting = threading.Event()
        self.notice = threading.Event()
        self.due = threading.Event()
        self._context_version = 0
        self.next_poll = time.monotonic() + 10

    @contextmanager
    def working(self):
        """Mark shared state busy without holding the lock across slow I/O."""
        with self.lock:
            self._working += 1
            self.processing.set()
        try:
            yield
        finally:
            with self.lock:
                self._working -= 1
                if self._working == 0:
                    self.processing.clear()

    def clear_context(self):
        with self.lock:
            self._context_version += 1
            self.selection = None
            self.reply_until = 0
            self.daily_question = ""
            self.notice.clear()

    def interpret_reply(self, line):
        with self.lock:
            if not self.local or time.monotonic() >= self.reply_until:
                return None
            action = checkin_context.reply(line)
            if self.selection:
                return action
            if self.daily_question and action in {"pause","morning","afternoon","evening"}:
                return action
            return None

    def poll(self, client, preview=False):
        if not self._poll_lock.acquire(blocking=preview):
            return
        try:
            with self.lock:
                if not self.local:
                    return
                now = time.monotonic()
                if not preview:
                    if self.processing.is_set():
                        return
                    due = now >= self.next_poll
                    self.context.refresh(force=due)
                    if not due:
                        return
                    if now < self.reply_until or self.drafting.is_set() or not self.context.allows():
                        self.next_poll = now + 15
                        return
                scope, owner, style = self.scope, self.owner, self.style
                version = self._context_version
            note = client.post("/v1/initiative/check", json=dict(scope=scope, preview=preview)
                               ).raise_for_status().json()
            message = end = None
            with self.lock:
                if not self.local or self.scope != scope or self._context_version != version:
                    return
                self.next_poll = now + 60
                if note or preview:
                    self.clear_context()
                if note:
                    self.reply_until = time.monotonic() + 600
                if note and note["kind"] == "conversation":
                    self.daily_question = note["question"]
                    self.selection = None
                    self.notice.clear()
                    message = "\nULTRON [daily] " + note["question"]
                    end = "\n" if preview else "\n> "
                elif note:
                    self.selection = {k: note[k] for k in ("id", "updated")}
                    self.revision = note["revision"]
                    if not preview:
                        self.notice.set()
                    question = checkin_context.question(note, owner, style == "focused")
                    message = f"\nULTRON [{note['kind']}] {question}"
                    end = "\n" if preview else "\n> "
                elif preview:
                    self.clear_context()
                    message = "No available follow-ups here. Try 'My goal is to build a small app'."
            if message is not None:
                if end is None:
                    print(message)
                else:
                    print(message, end=end, flush=True)
        finally:
            self._poll_lock.release()

    def respond(self, client, action):
        with self.lock:
            local, scope = self.local, self.scope
            selection = dict(self.selection) if self.selection else None
            revision = self.revision
            version = self._context_version
        if local and action == "pause":
            client.put("/v1/initiative", json={"action":"snooze"}).raise_for_status()
            with self.lock:
                if self.local == local and self.scope == scope:
                    self.clear_context()
            return "Sure, I'll hold automatic check-ins for at least an hour."
        if not local or not selection:
            return "Choose a local check-in first."
        result = client.post("/v1/initiative/feedback", json=dict(
            scope=scope, **selection, revision=revision, action=action))
        if result.status_code == 409:
            message = "That check-in changed. Choose Check in again."
        else:
            state = result.raise_for_status().json()
            message = {"done": "Marked this follow-up finished. Your original note is still in Memory.",
                   "skip": "I'll skip this follow-up. Your note is unchanged.",
                   "tomorrow": "Sure. I'll give you 24 hours before checking in again."}[action]
            if state["resting"]:
                message += " You've skipped two suggestions. I'll give you two quiet days."
            if action == "tomorrow" and not state["enabled"]:
                message += " Automatic check-ins are off. Say 'enable check-ins' to receive it."
        with self.lock:
            current = dict(self.selection) if self.selection else None
            if (self.local == local and self.scope == scope
                    and current == selection and self.revision == revision
                    and self._context_version == version):
                self.clear_context()
            else:
                return "The notebook or check-in changed. Nothing was updated."
        return message


def context_command(checks, command, value):
    context = checks.context
    if command == "/focus":
        if value in {"work", "meeting", "study", "off"}:
            context.set_focus(value)
        elif value not in {"", "status"}:
            print("Use /focus work, study, meeting, off or status.")
            return
    elif value == "on":
        if not checks.local:
            print("Switch to local Ollama first.")
            return
        context.enable(True)
        context.refresh(force=True)
    elif value == "off":
        context.enable(False)
    elif value not in {"", "status"}:
        print("Use /context on, off or status.")
        return
    print(context.describe())
    if context.enabled and context.sample:
        print("Last sample:", context.sample.category, "| seconds since input:", context.sample.idle)
    if not checks.local:
        print("Cloud chat active. Automatic check-ins disabled.")


def listen(client, stop, after, checks, desktop=None):
    attach(desktop)
    while not stop.wait(0.35):
        try:
            response = client.get("/v1/inbox", params={"after": after})
            response.raise_for_status()
            for event in response.json():
                text = "".join(ch if ch.isprintable() else " " for ch in event["message"])
                print(f"\nULTRON: {text}\n> ", end="", flush=True)
                after = event["id"]
                with checks.lock:
                    checks.due.set()
            checks.poll(client)
        except httpx.HTTPError:
            stop.wait(2)


def memory_command(client, scope, command, rest, desktop=None):
    path = "/v1/memories"
    first, _, text = rest.partition(" ")
    if command == "/remember":
        result = client.post(path, json=dict(scope=scope, kind=first, text=text))
    elif command in {"/memories", "/recall"}:
        result = client.post(path + "/search", json=dict(scope=scope, query=rest))
    elif not re.fullmatch("[a-f0-9]{32}", first) or (command == "/forget" and text):
        print("Copy a full note ID from /memories.")
        return
    elif command == "/correct":
        result = client.patch(path + "/" + first, json=dict(scope=scope, text=text))
    else:
        result = client.delete(path + "/" + first, params={"scope": scope})
    if not result.is_success:
        print(result.json()["detail"], "Check the kind and avoid credentials.")
        return
    if command in {"/correct", "/forget"}:
        print("Updated. Recent local chat context cleared for", scope)
    if command != "/forget":
        rows = result.json()
        if not rows:
            print("No matching notes in", scope)
        for row in rows if isinstance(rows, list) else [rows]:
            if command == "/remember":
                print("Saved in your current notebook.")
            elif desktop:
                print(row["kind"].capitalize(), "-", row["text"])
            else:
                print(row["id"], row["kind"], repr(row["text"]))


def show_commands():
    print("Voice: voice on | voice english | voice tamil | voice tanglish | voice status")
    print("Commands: remind SECONDS MESSAGE  /  cancel ID  /  pause  /  resume  /  inbox  /  health  /  quit")
    print("Type naturally to chat locally. /new clears context. /language auto|english|tamil|tanglish")
    print("/style balanced|focused|playful   /provider ollama|gemini   /status")
    print("/project NAME   /personal   /memories   /recall WORDS   /correct ID TEXT   /forget ID")
    print("/remember KIND TEXT   Kinds: preference experience fact goal procedure intention unfinished")
    print("/context on|off|status   /focus work|study|meeting|off|status   (session only)")
    print("/initiative on|off|snooze|status   /checkin   /continue")


def run(client, desktop=None):
    info = client.get("/v1/identity").raise_for_status().json()
    print("ULTRON NEXT  |  Local owner console  | ", info["owner"])
    print("Try saying 'I am studying', 'I like simple examples', or 'Remind me in 10 minutes to stretch'.")
    print("You can also ask 'What do you remember about me?' or 'Show my settings'.")
    dialogue = Dialogue()
    coordinator = Coordinator()
    print("Local plans: try 'Focus for 20 minutes and remind me to stretch afterwards.'")
    preferences = client.get("/v1/preferences").raise_for_status().json()
    provider = "ollama"
    sessions = {}
    scope = "personal"
    print("Say 'show commands' for advanced controls. Type quit to close.")
    print("Microphone OFF. Type voice on to listen locally for Hey Ultron and speak replies aloud.")
    print("Anyone nearby can speak. Esc exits voice. Space interrupts playback.")
    print("Saved notes are for local chat. Avoid sensitive information.")
    language = os.getenv("NEXT_LANGUAGE", preferences.get("language", "auto")).lower()
    style = os.getenv("NEXT_STYLE", preferences.get("style", "balanced")).lower()
    if language not in LANGUAGES or style not in STYLES:
        raise SystemExit("Invalid NEXT_LANGUAGE or NEXT_STYLE.")
    if info["paused"]:
        print("Reminders are paused. Type resume to enable delivery.")
    stop = threading.Event()
    # Show the most recent saved messages once, then only new arrivals.
    cursor = 0
    recent = []
    while True:
        page = client.get("/v1/inbox", params={"after": cursor}).raise_for_status().json()
        if not page:
            break
        recent = (recent + page)[-5:]
        cursor = page[-1]["id"]
        if len(page) < 100:
            break
    for row in recent:
        print("Saved:", repr(row["message"]))
    checks = CheckIns()
    checks.owner = info["owner"]
    checks.style = style
    if desktop is not None:
        checks.drafting = desktop.drafting
    print("Observation OFF. Say 'enable observation' to review what it checks.")
    print("Focus holds automatic suggestions only. Scheduled reminders still appear.")
    print("Automatic check-ins apply to the active local notebook, 8am to 9pm, once per 24h.")
    print("Check-ins enabled:", client.get("/v1/initiative").raise_for_status().json()["enabled"])
    listener = threading.Thread(target=listen, args=(client, stop, cursor, checks, desktop), daemon=True)
    listener.start()
    try:
        while True:
            if desktop is None:
                line = input("> ").strip()
            else:
                line = desktop.read(client, checks, dialogue, coordinator, provider, language, style, info["owner"])
            if line.casefold() in {"voice status", "/voice status"}:
                print("Voice off. Microphone off. Voice sessions always start manually.")
                continue
            if line.casefold() in {"voice on", "start voice", "/voice on", "voice english",
                                   "voice tamil", "voice tanglish"}:
                dialogue.pending = None
                coordinator.steps.clear()
                chosen = line.casefold().split()[-1]
                if chosen not in {"english", "tamil", "tanglish"}:
                    chosen = language
                with checks.lock:
                    checks.notice.clear()
                    checks.due.clear()
                if desktop is None:
                    run_voice(client, checks, sessions, chosen, style)
                else:
                    run_voice(client, checks, sessions, chosen, style, Speech(key=desktop.key), desktop=desktop)
                continue
            # Suppress automatic prompts while handling a command or waiting for a reply.
            # The processing guard replaces the old lock span so model and screen I/O
            # never runs while shared state is locked.
            with checks.working():
                with checks.lock:
                    checks.next_poll = time.monotonic() + 60
                if not line:
                    continue
                original = line
                daily = checks.daily_question if checks.local and time.monotonic() < checks.reply_until else ""
                followup = None
                reference = None
                if (not dialogue.pending and not coordinator.steps and not line.startswith("/")
                        and not is_document(line) and not intent(line) and not continuity.request(line)):
                    if checks.local and time.monotonic() < checks.reply_until:
                        reference = checks.selection
                    followup = checks.interpret_reply(line)
                if followup in {"morning", "afternoon", "evening"}:
                    checks.clear_context()
                    dialogue.propose(scope, "/initiative " + followup,
                                     f"Use {followup}s for future automatic check-ins across restarts?")
                    checks.next_poll = dialogue.pending[1]
                    continue
                if followup in {"tomorrow", "skip", "done", "pause"}:
                    print("ULTRON:", checks.respond(client, followup))
                    continue
                if followup in {"continue", "discuss"}:
                    line = "/continue" if followup == "continue" else "/continue " + line
                elif not line.startswith("/") and (checks.selection or checks.daily_question):
                    checks.clear_context()
                line = coordinator.route(line, client, checks, dialogue)
                checks.next_poll = max(time.monotonic() + 60,
                                       coordinator.deadline if coordinator.steps else 0,
                                       dialogue.pending[1] if dialogue.pending else 0)
                language = coordinator.settings.pop("language", language)
                style = coordinator.settings.pop("style", style)
                selection = None
                if coordinator.advice is not None:
                    # Advice is always sent as chat text, never parsed as a console command.
                    line, command, rest = coordinator.advice, "chat", ""
                elif line is None:
                    continue
                else:
                    command, _, rest = line.partition(" ")
                if command == "/help":
                    show_commands()
                    continue
                if command in {"/context", "/focus"}:
                    context_command(checks, command, rest.strip().lower())
                    continue
                if command == "/followup" and rest in {"done", "tomorrow", "skip"}:
                    print("ULTRON:", checks.respond(client, rest))
                    continue
                if command == "/continuity":
                    if not checks.local:
                        print("Switch to local Ollama to manage conversation memory.")
                        continue
                    if rest in {"on", "off"}:
                        result = client.put("/v1/continuity", json={"scope":scope, "enabled":rest == "on"})
                    else:
                        result = client.get("/v1/continuity", params={"scope":scope})
                    if not result.is_success:
                        print("Could not confirm the setting. Check Memory again.")
                        continue
                    if result.json()["enabled"]:
                        print("Conversation memory is on for", scope, "· Review saved excerpts in Memory.")
                    else:
                        checks.clear_context()
                        print("Conversation memory is off for", scope, "· Existing excerpts remain in Memory.")
                    continue
                if command == "/initiative":
                    if rest in {"on", "off", "snooze", "daily", "notes", "morning", "afternoon", "evening", "anytime"}:
                        state = client.put("/v1/initiative", json={"action": rest}).raise_for_status().json()
                        if rest == "off":
                            checks.clear_context()
                            checks.notice.clear()
                    elif rest in {"", "status"}:
                        state = client.get("/v1/initiative").raise_for_status().json()
                    else:
                        print("Use /initiative on, off, snooze or status.")
                        continue
                    print("Enabled:", state["enabled"], "Paused:", state["paused"], "Quiet hours:", state["quiet"])
                    print("Preferred time", state["period"], "| Daily conversation starter", "on" if state["daily"] else "off")
                    if state["daily"] and not state["enabled"]:
                        print("Say 'enable check-ins' to allow automatic conversation starters.")
                    if state["blocked_until"]:
                        print("Cooldown ends", datetime.fromtimestamp(state["blocked_until"]))
                    continue
                if command in {"/checkin", "/continue"}:
                    if provider != "ollama":
                        print("Switch to /provider ollama for private check-ins.")
                        continue
                    if command == "/checkin":
                        checks.poll(client, preview=True)
                        continue
                    selection = checks.selection
                    checks.notice.clear()
                    if not selection:
                        print("Use /checkin to choose a note first.")
                        continue
                    line = rest.strip() or "Help me with the selected note. Suggest one practical next step."
                    command = "chat"
                if command in {"/project", "/personal"}:
                    if command == "/project" and not re.fullmatch("[a-z0-9_-]{1,40}", rest.lower()):
                        print("Use a short project name with letters, numbers, - or _")
                        continue
                    scope = "personal" if command == "/personal" else "project/" + rest.lower()
                    with checks.lock:
                        checks.scope = scope
                        checks.clear_context()
                    print("Current notebook:", scope)
                    continue
                if command in {"/remember", "/memories", "/recall", "/correct", "/forget"}:
                    memory_command(client, scope, command, rest, desktop)
                    if command in {"/correct", "/forget"}:
                        checks.clear_context()
                    continue
                if command == "/status":
                    print("Chat:", provider, language, style, "|", scope, "| recent chat expires after 30 minutes idle")
                    context_command(checks, "/context", "status")
                    continue
                if command in {"/language", "/style", "/provider"}:
                    value = rest.strip().lower()
                    if ((command == "/language" and value in LANGUAGES) or
                            (command == "/style" and value in STYLES)):
                        setting = command[1:]
                        saved = client.patch("/v1/preferences", json={setting: value})
                        if not saved.is_success or saved.json().get(setting) != value:
                            print("Could not save that preference.")
                            continue
                        if setting == "language":
                            language = value
                        else:
                            style = value
                            with checks.lock:
                                checks.style = style
                        print("Saved for future sessions. Environment settings take priority at startup.")
                    elif command == "/provider" and value in {"ollama", "gemini"}:
                        if not client.get("/health").json()["providers_configured"][value]:
                            print("Provider disabled. Chat remains on", provider)
                            continue
                        provider = value
                        with checks.lock:
                            checks.local = provider == "ollama"
                            checks.clear_context()
                        if provider == "gemini":
                            checks.context.enable(False)
                            print("Windows observation off. Re-enable manually after returning to local chat.")
                            print("Cloud chat active. New chat text goes to Gemini. Local history stays local.")
                    else:
                        print("Unknown option. Use the options shown above.")
                        continue
                    print("Chat:", provider, language, style)
                    continue
                if command == "/new":
                    checks.clear_context()
                    key = sessions.get((provider, scope))
                    if key:
                        result = client.delete("/v1/chat/" + key)
                        if result.status_code != 200 and result.json().get("detail") != "Conversation ended. Start a new chat.":
                            print("Could not clear this chat yet.")
                            continue
                        sessions.pop((provider, scope), None)
                    print("New chat on", provider)
                    continue
                if command.startswith("/"):
                    print("Unknown command. Use /status to check chat settings.")
                    continue
                if command == "quit":
                    break
                if command == "remind" and rest.split(" ", 1)[0].isdecimal():
                    delay, _, text = rest.partition(" ")
                    if not delay.isdecimal() or len(delay) > 8 or not text.strip():
                        print("Example: remind 10 Take a stretch break")
                        continue
                    due = datetime.now(timezone.utc) + timedelta(seconds=int(delay))
                    result = client.post("/v1/reminders", json={"request_id": uuid4().hex,
                                         "message": text, "due_at": due.isoformat()})
                elif command == "cancel" and len(rest) == 32 and rest.isalnum():
                    result = client.post(f"/v1/reminders/{rest}/cancel")
                elif command in ("pause", "resume"):
                    result = client.put("/v1/scheduler", json={"paused": command == "pause"})
                elif command in ("health", "inbox"):
                    result = client.get("/health" if command == "health" else "/v1/inbox")
                else:
                    infer = bool(reference and not selection and provider == "ollama" and not coordinator.advice)
                    if infer:
                        selection = reference
                    if daily and provider == "ollama" and not selection and not line.startswith("/"):
                        contextual = f"Your last check-in was {daily!r}. My reply is {line}"
                        if len(contextual) <= 4000:
                            line = contextual
                    payload = {
                        "remember_turn": provider == "ollama" and original == line and not selection and not coordinator.advice,
                        "infer_context": infer,
                        "provider": provider, "scope": scope, "prompt": line, "selection": selection, "conversation_id": sessions.get((provider, scope)),
                        "style": style, "language": language,
                    }
                    def stale():
                        with checks.lock:
                            changed = checks.scope != scope or checks.local != (provider == "ollama")
                        closing = desktop is not None and desktop.closing.is_set()
                        return changed, closing
                    changed, closing = stale()
                    if changed or closing:
                        if not closing:
                            print("Notebook or provider changed. That reply was discarded.")
                        if closing:
                            break
                        continue
                    result = client.post("/v1/chat", timeout=95, json=payload)
                    changed, closing = stale()
                    if changed or closing:
                        if not closing:
                            print("Notebook or provider changed. That reply was discarded.")
                        if closing:
                            break
                        continue
                    # This specific lookup failure happens before generation or persistence.
                    if (provider == "ollama" and payload["conversation_id"] and result.status_code == 409
                            and result.json().get("detail") == "Conversation ended. Start a new chat."):
                        sessions.pop((provider, scope), None)
                        payload["conversation_id"] = None
                        result = client.post("/v1/chat", timeout=95, json=payload)
                        changed, closing = stale()
                        if changed or closing:
                            if not closing:
                                print("Notebook or provider changed. That reply was discarded.")
                            if closing:
                                break
                            continue
                    with checks.lock:
                        if checks.scope == scope and checks.local == (provider == "ollama"):
                            checks.next_poll = time.monotonic() + 60
                    data = result.json()
                    if result.is_success:
                        sessions[provider, scope] = data["conversation_id"]
                        safe = "".join(c for c in data["reply"] if c.isprintable() or c in "\n\t")
                        print(f"ULTRON [{provider}]: {safe}")
                        if data.get("discussion") == "full":
                            print("Conversation memory is full. Forget an excerpt in Memory to make space.")
                        elif data.get("discussion") == "unconfirmed":
                            print("I couldn't confirm saving this excerpt. Check Memory.")
                        elif data.get("discussion") == "saved":
                            print("Discussion saved in Memory.")
                    elif result.status_code == 503 and provider == "ollama":
                        print("Local model unavailable. Check ollama list and NEXT_OLLAMA_MODEL. No cloud request made.")
                    else:
                        print(data["detail"])
                        if result.status_code == 409 and data["detail"].startswith("Conversation ended"):
                            sessions.pop((provider, scope), None)
                    continue
                if command == "remind" and result.is_success:
                    print("Reminder scheduled for", due.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                          "| ID", result.json()["id"])
                else:
                    print(result.json())
    finally:
        stop.set()
        listener.join(timeout=6)


def main(session=run):
    os.environ["NEXT_TOKEN"] = secrets.token_hex(32)
    os.environ.setdefault("NEXT_OLLAMA_MODEL", "qwen3.5:9b")
    cfg = Settings.load()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(create_app(cfg), log_level="warning",
                                                proxy_headers=False, access_log=False, use_colors=False))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if time.monotonic() >= deadline or not worker.is_alive():
                    raise SystemExit("Could not start local core. Check database configuration.")
                time.sleep(0.05)
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            with httpx.Client(base_url=url, headers={"Authorization": "Bearer " + cfg.token},
                              trust_env=False, timeout=5) as client:
                session(client)
        finally:
            server.should_exit = True
            worker.join(timeout=10)


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError:
        raise SystemExit("Local connection interrupted. Restart the console to reconnect.") from None
    except (KeyboardInterrupt, EOFError):
        pass
