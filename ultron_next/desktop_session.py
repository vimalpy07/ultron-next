"""The worker owns the live console session. Tk only exchanges data through queues."""
from queue import Queue, Empty
import asyncio
from . import screen_vision, voice_screen
from threading import Event, Lock
from time import monotonic

import httpx

from .presentation import attach


class Session:
    def __init__(self):
        self.inputs = Queue()
        self.events = Queue()
        self.closing = Event()
        self.stop_voice = Event()
        self.interrupt = Event()
        self.started = False
        self.drafting = Event()
        self._discussion_lock = Lock()
        self._discussion = None
        self._discussion_synced = False
        self._discussion_generation = 0

    def sync_discussion(self, discussion, *, provider="ollama", generation=None):
        with self._discussion_lock:
            self._discussion_synced = True
            if isinstance(generation, int):
                self._discussion_generation = generation
            if discussion is None:
                self._discussion = None
            else:
                self._discussion = (
                    getattr(discussion, "discussion_id", None),
                    discussion["scope"],
                    provider,
                    discussion["expires"],
                )

    @property
    def discussion_synced(self):
        with self._discussion_lock:
            return self._discussion_synced

    @property
    def discussion_generation(self):
        with self._discussion_lock:
            return self._discussion_generation

    def has_discussion(self, scope, *, provider="ollama", now=None, generation=None):
        current = monotonic() if now is None else now
        with self._discussion_lock:
            if isinstance(generation, int) and self._discussion_generation != generation:
                return False
            if self._discussion is None:
                return False
            _, active_scope, active_provider, expires = self._discussion
            return active_provider == provider and active_scope == scope and current < expires

    def post(self, event, data):
        self.events.put((event, data))

    def key(self):
        if self.closing.is_set() or self.stop_voice.is_set():
            return "\x1b"
        if self.interrupt.is_set():
            self.interrupt.clear()
            return " "
        return ""

    def close(self):
        self.closing.set()
        self.inputs.put("quit")

    def message(self, *args):
        text = " ".join(map(str, args)).strip().removesuffix("\n>").strip()
        if not self.started:
            if text.startswith("Saved:"):
                self.post("notice", text)
            return
        if text.startswith(("[MIC ", "[Speaking", "Waiting for Hey Ultron")):
            return
        if text.startswith(("New chat on ", "Note forgotten.", "Note updated. Recent local", "Updated. Recent local chat cleared")):
            self.post("clear", None)
        if text.startswith(("ULTRON [daily] ", "ULTRON [unfinished] ", "ULTRON [intention] ", "ULTRON [goal] ")):
            self.post("checkin", text.partition("] ")[2])
            return
        if text.startswith(("ULTRON:", "ULTRON [")) and "\n>" not in str(args[0]):
            self.post("reply", text.partition(":")[2].strip())
        elif text.startswith("Heard:"):
            self.post("heard", text[6:].strip())
        elif text.startswith(("ULTRON:", "ULTRON [")):
            self.post("notice", text.replace("Type /continue.", "Send 'continue' to discuss it."))
        else:
            self.post("message", text)

    def notebook(self, client, checks, job):
        op, scope, *args = job
        with checks.lock:
            if scope != checks.scope:
                raise ValueError()
        path = "/v1/memories"
        if op == "backup":
            action = args[0]
            result = client.post("/v1/backups/"+action,timeout=45).raise_for_status().json()
            self.post("backup_result",result)
            return
        if op == "pin":
            row = args[0]
            client.put(path+"/pin",json=dict(scope=scope,id=row["id"],updated=row["updated"],
                                              pinned=not row["pinned"])).raise_for_status()
        elif op == "add":
            kind, value = args
            client.post(path, json=dict(scope=scope, kind=kind, text=value)).raise_for_status()
        elif op in {"edit", "forget"}:
            note, value = args
            if note["scope"] != scope:
                raise ValueError()
            url = path + "/" + note["id"]
            if op == "edit":
                client.patch(url, params={"expected":note["updated"]},
                             json=dict(scope=scope, text=value)).raise_for_status()
            else:
                client.delete(url, params={"expected":note["updated"], "scope":scope}).raise_for_status()
            with checks.lock:
                unchanged = checks.scope == scope
                if unchanged:
                    checks.clear_context()
            if unchanged:
                self.post("clear", None)
        elif op not in {"list","search","review"}:
            raise ValueError()
        if op in {"add","edit","forget"}:
            with checks.lock:
                unchanged = checks.scope == scope
            if unchanged:
                self.post("message", {"edit":"Note updated.", "add":"Note saved.", "forget":"Note forgotten."}[op])
        query = args[0] if op == "search" else ""
        rows = client.post(path+"/explore",json=dict(scope=scope,query=query),timeout=20).raise_for_status().json()
        if op == "review":
            rows = [row for row in rows if row["review"]]
        self.post("backup_status",client.get("/v1/backups").raise_for_status().json())
        self.post("notes", (scope, rows))

    def screen_block_reason(self, checks, scope, *, voice=False, generation=None):
        if self.closing.is_set() or (voice and self.stop_voice.is_set()):
            return "cancelled"
        with checks.lock:
            if not checks.local or checks.scope != scope:
                return "permission"
        if isinstance(generation, int) and self.discussion_generation != generation:
            return "discussion"
        return None

    @staticmethod
    def _screen_block_message(reason):
        if reason == "permission":
            return "Screen permission changed. Preview again."
        if reason == "discussion":
            return "Screen discussion ended. Ask about the screen again."
        return "Screen analysis cancelled."

    def check_screen_dispatch(self, checks, scope, *, voice=False, generation=None):
        reason = self.screen_block_reason(checks, scope, voice=voice, generation=generation)
        if reason == "cancelled":
            raise screen_vision.ScreenError("Screen analysis cancelled.")
        if reason == "permission":
            raise screen_vision.ScreenError("Screen permission changed. Preview again.")
        if reason == "discussion":
            raise screen_vision.ScreenError("Screen discussion ended. Preview again.")

    def spoken_screen(self, client, checks, kind, text):
        """Wait for Tk without listening, then analyze the owner-approved selection."""
        from .speech import VoiceExit
        with checks.lock:
            local, scope = checks.local, checks.scope
        if not local or self.stop_voice.is_set() or self.closing.is_set():
            raise VoiceExit()
        request = voice_screen.Request(kind,text,scope)
        self.post("voice_screen", request)
        try:
            while not request.ready.wait(.05):
                if self.stop_voice.is_set() or self.closing.is_set():
                    raise VoiceExit()
                if monotonic() >= request.deadline:
                    return "Screen request timed out.", False
            preview = request.preview
            if not preview:
                return request.failure, False
            generation = getattr(preview, "generation", None)
            try:
                reason = self.screen_block_reason(checks, request.scope, voice=True, generation=generation)
                if reason == "cancelled":
                    preview.discard()
                    raise VoiceExit()
                if reason or preview.cancel.is_set():
                    preview.discard()
                    return ("Screen analysis cancelled." if preview.cancel.is_set()
                            else self._screen_block_message(reason)), False
                if not client.get("/health").raise_for_status().json()["providers_configured"]["ollama"]:
                    return "Local Ollama is unavailable.", False
                reason = self.screen_block_reason(checks, request.scope, voice=True, generation=generation)
                if reason == "cancelled":
                    preview.discard()
                    raise VoiceExit()
                if reason or preview.cancel.is_set():
                    preview.discard()
                    return ("Screen analysis cancelled." if preview.cancel.is_set()
                            else self._screen_block_message(reason)), False
                preview.prepare_learning(client, request.scope)
                reason = self.screen_block_reason(checks, request.scope, voice=True, generation=generation)
                if reason == "cancelled":
                    preview.discard()
                    raise VoiceExit()
                if reason or preview.cancel.is_set():
                    preview.discard()
                    return ("Screen analysis cancelled." if preview.cancel.is_set()
                            else self._screen_block_message(reason)), False
                answer = asyncio.run(screen_vision.analyze(
                    preview, dispatch_check=lambda: self.check_screen_dispatch(
                        checks, request.scope, voice=True, generation=generation)))
                reason = self.screen_block_reason(checks, request.scope, voice=True, generation=generation)
                if reason == "cancelled":
                    raise VoiceExit()
                if preview.cancel.is_set():
                    return "Screen analysis cancelled.", False
                if reason:
                    preview.discard()
                    return self._screen_block_message(reason), False
                self.post("screen_reply",answer)
                return voice_screen.speakable(answer), True
            except screen_vision.ScreenError as exc:
                return str(exc), False
            except (httpx.HTTPError,KeyError,ValueError,TypeError):
                return "Local screen analysis failed.", False
            finally:
                preview.image = None
                self.post("screen_end",None)
        finally:
            if not request.ready.is_set() or request.preview:
                self.post("voice_screen_stop",request)

    def read(self, client, checks, dialogue, coordinator, provider, language, style, owner):
        self.started = True
        while not self.closing.is_set():
            if dialogue.pending and monotonic() >= dialogue.pending[1]:
                dialogue.pending = None
            if coordinator.steps and monotonic() >= coordinator.deadline:
                coordinator.steps.clear()
            deadline = 0
            if dialogue.pending:
                deadline = dialogue.pending[1]
            if coordinator.steps and not coordinator.missing():
                deadline = coordinator.deadline
            settings = client.get("/v1/initiative").raise_for_status().json()
            history = client.get("/v1/continuity", params={"scope":checks.scope}).raise_for_status().json()
            self.post("ready", dict(continuity=history["enabled"], scope=checks.scope, provider=provider, language=language,
                style=style, owner=owner, observing=checks.context.enabled, focus=checks.context.focus,
                initiative=settings["enabled"], daily=settings["daily"], period=settings["period"], paused=settings["paused"], deadline=deadline,
                pending=bool(dialogue.pending or coordinator.steps)))
            expires = coordinator.deadline if coordinator.steps else deadline
            try:
                item = self.inputs.get(timeout=max(.01, expires - monotonic()) if expires else None)
            except Empty:
                self.post("message", "Request expired. No pending steps ran.")
                continue
            if self.closing.is_set():
                break
            if isinstance(item, tuple):
                if item[0] == "screen":
                    preview = item[1]
                    try:
                        with checks.lock:
                            scope = checks.scope
                            allowed = checks.local
                        generation = getattr(preview, "generation", None)
                        if (not allowed or provider != "ollama" or dialogue.pending or coordinator.steps
                                or preview.cancel.is_set()
                                or not client.get("/health").raise_for_status().json()["providers_configured"]["ollama"]):
                            raise screen_vision.ScreenError("Screen analysis needs an idle local Ollama session.")
                        reason = self.screen_block_reason(checks, scope, generation=generation)
                        if reason:
                            raise screen_vision.ScreenError(self._screen_block_message(reason))
                        preview.prepare_learning(client, scope)
                        reason = self.screen_block_reason(checks, scope, generation=generation)
                        if reason:
                            raise screen_vision.ScreenError(self._screen_block_message(reason))
                        answer = asyncio.run(screen_vision.analyze(
                            preview, dispatch_check=lambda: self.check_screen_dispatch(
                                checks, scope, generation=generation)))
                        reason = self.screen_block_reason(checks, scope, generation=generation)
                        if reason:
                            raise screen_vision.ScreenError(self._screen_block_message(reason))
                        if preview.cancel.is_set():
                            self.post("message","Screen analysis cancelled.")
                        else:
                            with checks.lock:
                                if checks.scope == scope and checks.local:
                                    checks.next_poll = monotonic() + 60
                            self.post("screen_reply",answer)
                    except screen_vision.ScreenError as exc:
                        self.post("message",str(exc))
                    except Exception:
                        self.post("message","Local screen analysis failed. No cloud fallback.")
                    finally:
                        preview.image = None
                        self.post("screen_end",None)
                    continue
                if item[0] == "decision":
                    if item[1] != deadline or monotonic() >= deadline:
                        self.post("message", "That approval expired. Send a fresh request.")
                        continue
                    return "yes" if item[2] else "no"
                if item[0] != "list" and (dialogue.pending or coordinator.steps):
                    self.post("message", "Finish or cancel the pending request before editing notes.")
                    continue
                try:
                    self.notebook(client, checks, item)
                except (httpx.HTTPError, ValueError, KeyError):
                    self.post("message", "Note operation unconfirmed. Refresh and check the current note.")
                continue
            return item.strip()
        return "quit"

    def serve(self, client):
        import start
        attach(self)
        try:
            start.run(client, desktop=self)
        finally:
            attach(None)

    def worker(self):
        import start
        try:
            start.main(self.serve)
        except (Exception, SystemExit) as exc:
            self.post("error", "Local session stopped (" + type(exc).__name__ + "). Check settings and restart.")
        finally:
            self.post("closed", None)
