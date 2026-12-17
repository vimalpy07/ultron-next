import asyncio
import re
from . import memory, initiative, planning, documents, continuity, knowledge, backups
from pydantic import field_validator
from contextlib import asynccontextmanager
import json
from secrets import compare_digest
from time import time
from typing import Literal, Annotated

from fastapi import FastAPI, Request, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, AwareDatetime, StrictBool
from sqlalchemy.exc import SQLAlchemyError

from .config import Settings
from .gateway import Gateway, ProviderError
from .personality import Conversations, ConversationError, LanguageMismatch
from .policy import Actor, require
from .store import Conflict, Store


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Reminder(Payload):
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    message: str = Field(min_length=1, max_length=1000)
    due_at: AwareDatetime


class Pause(Payload):
    paused: StrictBool


class Ask(Payload):
    provider: Literal["ollama", "gemini"]
    prompt: str = Field(min_length=1, max_length=4000)


Scope = Annotated[str, Field(pattern=r"^(personal|project/[a-z0-9_-]{1,40})$")]


class CheckIn(Payload):
    scope: Scope
    preview: StrictBool = False


class InitiativeSetting(Payload):
    action: Literal["on", "off", "snooze", "daily", "notes", "morning", "afternoon", "evening", "anytime"]


class Selection(Payload):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    updated: float = Field(allow_inf_nan=False)


class Pin(Selection):
    scope: Scope
    pinned: StrictBool


class CheckInFeedback(Selection):
    scope: Scope
    revision: int = Field(ge=0, strict=True)
    action: Literal["tomorrow", "done", "skip"]


class Search(Payload):
    scope: Scope
    query: str = Field(default="", max_length=500)


class Correction(Payload):
    scope: Scope
    text: str = Field(min_length=1, max_length=500)

    @field_validator("text")
    @classmethod
    def validate_text(cls, value):
        if any(not c.isprintable() for c in value) or re.search(
            r"(?i)password|passcode|private key|api[ _-]?key|bearer\s|secret|token\b|sk-[a-z0-9]{12,}",
            memory.folded(value)
        ):
            raise ValueError("Unsafe text")
        return value


class Note(Correction):
    kind: Literal["preference", "experience", "fact", "procedure", "goal", "intention", "unfinished"]


class NoteGroup(Payload):
    entries: list[Note] = Field(min_length=1, max_length=8)


class Preferences(Payload):
    language: Literal["auto", "english", "tamil", "tanglish"] | None = None
    style: Literal["balanced", "focused", "playful"] | None = None


class ContinuitySetting(Payload):
    scope: Scope
    enabled: StrictBool


class Chat(Ask):
    remember_turn: StrictBool = False
    infer_context: StrictBool = False
    selection: Selection | None = None
    scope: Scope = "personal"
    conversation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    language: Literal["auto", "english", "tamil", "tanglish"] = "auto"
    style: Literal["balanced", "focused", "playful"] = "balanced"


class Runtime:
    def __init__(self, store, interval, chats):
        self.chats = chats
        self.store, self.interval = store, interval
        self.stop = asyncio.Event()
        self.last_tick = None
        self.degraded = False

    async def run(self):
        require(Actor.SCHEDULER, "deliver")
        while not self.stop.is_set():
            try:
                self.chats.prune()
                await asyncio.to_thread(self.store.tick)
                self.last_tick = time()
                self.degraded = False
            except SQLAlchemyError:
                self.degraded = True
            try:
                await asyncio.wait_for(self.stop.wait(), self.interval)
            except asyncio.TimeoutError:
                pass


async def automatic_backups(store, stop):
    # Keep slow snapshots out of the reminder delivery loop.
    while not stop.is_set():
        try:
            await asyncio.to_thread(backups.run, store, True)
        except SQLAlchemyError:
            pass
        try:
            await asyncio.wait_for(stop.wait(), 900)
        except asyncio.TimeoutError:
            pass


def error(status, detail):
    return JSONResponse({"detail": detail}, status_code=status, headers={"Cache-Control": "no-store"})


def create_app(settings=None, gateway=None):
    cfg = settings or Settings.load()
    models = gateway or Gateway(cfg)

    @asynccontextmanager
    async def lifespan(app):
        db = Store(cfg)
        try:
            await asyncio.to_thread(db.initialize)
            app.state.store = db
            app.state.chats = Conversations(db)
            runtime = Runtime(db, cfg.tick, app.state.chats)
            app.state.runtime = runtime
            worker = asyncio.create_task(runtime.run())
            snapshots = asyncio.create_task(automatic_backups(db, runtime.stop))
            try:
                yield
            finally:
                app.state.chats.threads.clear()
                runtime.stop.set()
                await asyncio.gather(worker, snapshots)
        finally:
            db.close()

    app = FastAPI(title="ULTRON NEXT", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def authorize(request: Request, call_next):
        header = request.headers.get("authorization", "").encode()
        if not compare_digest(header, ("Bearer " + cfg.token).encode()):
            return error(401, "Owner token required.")
        if request.headers.get("origin"):
            return error(403, "Browser origins disabled in the local prototype.")
        require(Actor.OWNER, "read")
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def malformed(request, exc):
        return error(422, "Invalid request fields.")

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return error(409, str(exc))

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request, exc):
        return error(503, "Storage unavailable.")

    @app.exception_handler(PermissionError)
    async def denied(request, exc):
        return error(403, "Capability denied.")

    @app.get("/health")
    def health():
        rt = app.state.runtime
        ok = not rt.degraded and rt.last_tick is not None and time() - rt.last_tick < 10 + 3 * cfg.tick
        return JSONResponse({"ready": ok, "last_tick": rt.last_tick,
                             "providers_configured": models.available(), **rt.store.diagnostics()},
                            status_code=200 if ok else 503)

    @app.get("/v1/identity")
    def profile():
        return app.state.store.profile()

    @app.post("/v1/reminders")
    def schedule(item: Reminder):
        require(Actor.OWNER, "schedule")
        return app.state.store.schedule(item.request_id, item.message, item.due_at.timestamp())

    @app.post("/v1/reminders/{job_id}/cancel")
    def cancel(job_id: str):
        require(Actor.OWNER, "cancel")
        return app.state.store.cancel(job_id)

    @app.put("/v1/scheduler")
    def pause(item: Pause):
        require(Actor.OWNER, "pause")
        return app.state.store.pause(item.paused)

    @app.get("/v1/events")
    def events(after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
        return app.state.store.history(after, limit)

    @app.get("/v1/inbox")
    def inbox(after: int = Query(0, ge=0)):
        return app.state.store.history(after, inbox=True)

    @app.get("/v1/inbox/stream")
    async def stream(request: Request, after: int = Query(0, ge=0)):
        try:
            cursor = int(request.headers.get("last-event-id", str(after)))
            if not 0 <= cursor < 2**63:
                raise ValueError()
        except ValueError:
            return error(400, "Invalid inbox cursor.")

        async def follow(last):
            while not await request.is_disconnected():
                rows = await asyncio.to_thread(app.state.store.history, last, inbox=True)
                for row in rows:
                    last = row["id"]
                    yield f"id: {last}\nevent: inbox.ready\ndata: {json.dumps(row)}\n\n"
                if not rows:
                    yield ": keepalive\n\n"
                    await asyncio.sleep(max(0.5, cfg.tick))

        return StreamingResponse(follow(cursor), media_type="text/event-stream")

    @app.exception_handler(ConversationError)
    async def chat_conflict(request, exc):
        return error(409, str(exc))

    async def modify(scope, **values):
        require(Actor.OWNER, "memory")
        chats = app.state.chats
        if scope in chats.editing or any(t.busy and t.scope == scope and t.provider == "ollama"
                                         for t in chats.threads.values()):
            return error(409, "Wait for the current operation to finish.")
        chats.editing.add(scope)
        try:
            if "entries" in values:
                result = await asyncio.to_thread(memory.save_group, app.state.store, scope, values["entries"])
            else:
                result = await asyncio.to_thread(memory.change, app.state.store, scope, **values)
            if values.get("key"):
                for thread in chats.threads.values():
                    if thread.scope == scope and thread.provider == "ollama":
                        thread.turns.clear()
            return result
        finally:
            chats.editing.remove(scope)

    @app.get("/v1/backups")
    def backup_status():
        require(Actor.OWNER, "memory")
        return backups.status(app.state.store)

    @app.post("/v1/backups/{operation}")
    def backup_action(operation: Literal["enable","disable","create"]):
        require(Actor.OWNER, "memory")
        store = app.state.store
        if not backups.available(store):
            return error(409, "Windows SQLite backup support unavailable.")
        if operation == "create":
            return backups.run(store)
        return backups.configure(store, operation == "enable")

    @app.get("/v1/continuity")
    def continuity_status(scope: Scope):
        require(Actor.OWNER, "memory")
        return continuity.configure(app.state.store, scope)

    @app.put("/v1/continuity")
    async def set_continuity(item: ContinuitySetting):
        require(Actor.OWNER, "memory")
        chats = app.state.chats
        if item.scope in chats.editing or any(t.busy and t.scope == item.scope and t.provider == "ollama"
                                             for t in chats.threads.values()):
            return error(409, "Wait for the current operation to finish.")
        chats.editing.add(item.scope)
        try:
            result = await asyncio.to_thread(continuity.configure, app.state.store, item.scope, item.enabled)
            if not item.enabled:
                for thread in chats.threads.values():
                    if thread.scope == item.scope and thread.provider == "ollama":
                        thread.turns.clear()
            return result
        finally:
            chats.editing.remove(item.scope)

    @app.post("/v1/memories")
    async def remember(item: Note):
        return await modify(item.scope, text=item.text, kind=item.kind)

    @app.post("/v1/memories/group")
    async def save_group(item: NoteGroup):
        scope = item.entries[0].scope
        if any(n.scope != scope for n in item.entries):
            return error(422, "Choose one notebook.")
        return await modify(scope, entries=[(n.kind, n.text) for n in item.entries])

    @app.post("/v1/memories/explore")
    async def explore(item: Search):
        require(Actor.OWNER, "memory")
        return await knowledge.explore(app.state.store, models, item.scope, item.query)

    @app.put("/v1/memories/pin")
    def set_pin(item: Pin):
        require(Actor.OWNER, "memory")
        return knowledge.pin(app.state.store,item.scope,item.id,item.updated,item.pinned)

    @app.post("/v1/memories/search")
    def search(item: Search):
        require(Actor.OWNER, "memory")
        return memory.recall(app.state.store, item.scope, item.query, include_discussions=True)

    @app.patch("/v1/memories/{key}")
    async def correct(key: str, item: Correction, expected: float | None = None):
        return await modify(item.scope, key=key, text=item.text, expected=expected)

    @app.delete("/v1/memories/{key}")
    async def forget(key: str, scope: Scope, expected: float | None = None):
        return await modify(scope, key=key, expected=expected)

    @app.get("/v1/preferences")
    def preferences():
        return app.state.store.preferences()

    @app.patch("/v1/preferences")
    def update_preferences(item: Preferences):
        require(Actor.OWNER, "preferences")
        return app.state.store.preferences(item.model_dump(exclude_none=True))

    @app.get("/v1/initiative")
    def initiative_status():
        db = app.state.store
        with db.engine.connect() as conn:
            return initiative.status(conn, db.clock())

    @app.put("/v1/initiative")
    def configure_initiative(item: InitiativeSetting):
        require(Actor.OWNER, "initiative")
        return initiative.configure(app.state.store, item.action)

    @app.post("/v1/initiative/feedback")
    def check_in_feedback(item: CheckInFeedback):
        require(Actor.OWNER, "initiative")
        return initiative.feedback(app.state.store, item.scope, item.id, item.updated, item.revision, item.action)

    @app.post("/v1/initiative/check")
    def check_in(item: CheckIn):
        require(Actor.OWNER, "initiative")
        return initiative.check(app.state.store, item.scope, item.preview)

    @app.post("/v1/interpret")
    async def interpret(item: planning.Request):
        require(Actor.OWNER, "local_text")
        if documents.is_document(item.prompt):
            return error(422, "Review profile documents in the local desktop conversation.")
        if not cfg.ollama_model:
            return error(503, "Local planning disabled.")
        try:
            Correction(scope="personal", text=item.prompt)
        except ValueError:
            return error(422, "Use a short request without sensitive information.")
        try:
            plan = await asyncio.wait_for(models.interpret(item.prompt), 65)
            for step in plan.steps:
                if step.action in {"remember", "reminder", "advice"} and step.value:
                    Correction(scope="personal", text=step.value)
            return plan
        except (ProviderError, ValueError, asyncio.TimeoutError):
            return error(502, "Could not validate the local plan.")

    @app.post("/v1/chat")
    async def chat(item: Chat):
        if item.provider != "ollama" and (item.remember_turn or continuity.request(item.prompt)):
            return error(403, "Switch to local Ollama for conversation memory.")
        if item.selection and item.provider != "ollama":
            return error(403, "Check-ins require local chat.")
        require(Actor.OWNER, "cloud_text" if item.provider == "gemini" else "local_text")
        if documents.is_document(item.prompt):
            return error(422, "Review profile documents in the local desktop conversation.")
        try:
            return await asyncio.wait_for(app.state.chats.respond(models, item), 90)
        except (ProviderError, asyncio.TimeoutError):
            return error(503, "Provider unavailable. No fallback attempted.")

        except LanguageMismatch:
            return error(502, "The model missed the requested script. Try again or use /language auto.")

    @app.delete("/v1/chat/{conversation_id}")
    async def clear_chat(conversation_id: str):
        require(Actor.OWNER, "clear_chat")
        app.state.chats.clear(conversation_id)
        return {"cleared": True}

    @app.post("/v1/ask")
    async def ask(item: Ask):
        require(Actor.OWNER, "cloud_text" if item.provider == "gemini" else "local_text")
        if documents.is_document(item.prompt):
            return error(422, "Review profile documents in the local desktop conversation.")
        try:
            reply = await asyncio.wait_for(models.ask(item.provider, item.prompt), 45)
            return {"provider": item.provider, "reply": reply}
        except (ProviderError, asyncio.TimeoutError):
            return error(503, "Provider unavailable. No fallback attempted.")

    return app
