"""Regression tests for Phase 14.8A.5 — Concurrency Safety."""
import isolated_test_env  # noqa: F401
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from queue import Empty
import subprocess
from threading import Barrier, Event, Thread, current_thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx
from privacy_test_fixtures import MODELS, ROOT, synthetic_evidence

import start
from start import CheckIns, listen
from test_voice import Audio
from test_core import Isolated
from ultron_next import ollama_privacy as privacy
from ultron_next import ollama_transport as transport
from ultron_next import screen_vision as vision
from ultron_next import speech as speech_module
from ultron_next import voice_screen
from ultron_next.desktop_session import Session
from ultron_next.gateway import Gateway, ProviderError
from ultron_next.interaction import Dialogue
from ultron_next.orchestration import Coordinator
from ultron_next.personality import ConversationError, Conversations, Thread as ChatThread
from ultron_next.speech import Speech, SpeechError, VoiceExit
from ultron_next.voice import run_voice


class Reply:
    def __init__(self, data, status_code=200):
        self.data = data
        self.status_code = status_code

    @property
    def is_success(self):
        return 200 <= self.status_code < 300

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"status {self.status_code}")
        return self

    def json(self):
        return self.data


class FakeClient:
    """Small synchronous stand-in for the private local API."""

    def __init__(self, *, chatbot=None, health=True, initiative=None):
        self.chatbot = chatbot
        self.health = health
        self.initiative = initiative or {"enabled": True, "daily": False, "period": "anytime", "paused": False}
        self.chat_calls = []

    def get(self, path, **kwargs):
        if path == "/v1/initiative":
            return Reply(self.initiative)
        if path == "/v1/continuity":
            return Reply({"enabled": True})
        if path == "/health":
            return Reply({"providers_configured": {"ollama": self.health}})
        if path == "/v1/identity":
            return Reply({"owner": "Example", "paused": False})
        if path == "/v1/preferences":
            return Reply({})
        if path == "/v1/inbox":
            return Reply([])
        return Reply({})

    def post(self, path, **kwargs):
        if path == "/v1/chat":
            self.chat_calls.append(kwargs.get("json"))
            if self.chatbot is not None:
                return self.chatbot(kwargs.get("json"))
            return Reply({"conversation_id": "a" * 32, "reply": "Fresh answer"})
        if path == "/v1/initiative/check":
            return Reply(None)
        return Reply({})

    def put(self, path, **kwargs):
        return Reply({})


def drain(session, predicate, timeout=3):
    seen = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            item = session.events.get(timeout=0.05)
        except Empty:
            continue
        seen.append(item)
        if predicate(item):
            return seen
    return seen


class InferenceLockTests(unittest.TestCase):
    def test_typed_chat_lock_available_while_model_blocks(self):
        started, release = Event(), Event()
        seen = []

        class Capture(CheckIns):
            def __init__(self):
                super().__init__()
                seen.append(self)

        def blocked_chat(body):
            started.set()
            self.assertTrue(release.wait(4))
            return Reply({"conversation_id": "a" * 32, "reply": "Typed answer"})

        client = FakeClient(chatbot=blocked_chat)

        def inputs():
            yield "Hello there"
            yield "quit"

        with patch.object(start, "CheckIns", Capture), \
             patch("builtins.input", side_effect=inputs()), \
             patch("builtins.print"):
            worker = Thread(target=start.run, args=(client,), daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                self.assertTrue(seen[0].lock.acquire(timeout=1))
                seen[0].lock.release()
                release.set()
                worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()

    def test_typed_screen_lock_available_while_model_blocks(self):
        started, release = Event(), Event()

        async def blocked(preview, transport=None, *, dispatch_check=None):
            if dispatch_check:
                dispatch_check()
            started.set()
            await asyncio.to_thread(release.wait, 4)
            return "Fresh screen answer"

        session, checks = Session(), CheckIns()
        dialogue, coordinator = Dialogue(), Coordinator()
        preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
        self.assertTrue(preview.approve())
        session.inputs.put(("screen", preview))
        client = FakeClient()
        with patch.object(vision, "analyze", side_effect=blocked), patch("builtins.print"):
            worker = Thread(target=session.read, args=(client, checks, dialogue, coordinator,
                                                        "ollama", "english", "balanced", "Example"),
                            daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                self.assertTrue(checks.lock.acquire(timeout=1))
                checks.lock.release()
                release.set()
                seen = drain(session, lambda item: item[0] == "screen_reply")
                self.assertIn(("screen_reply", "Fresh screen answer"), seen)
                session.close()
                worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()

    def test_spoken_lock_available_while_model_blocks(self):
        started, release = Event(), Event()

        def blocked_chat(body):
            started.set()
            self.assertTrue(release.wait(4))
            return Reply({"conversation_id": "b" * 32, "reply": "Spoken answer"})

        checks, sessions = CheckIns(), {}
        audio = Audio("hey ultron", "Hello there", "stop listening")
        client = FakeClient(chatbot=blocked_chat)
        with patch("builtins.print"):
            worker = Thread(target=run_voice, args=(client, checks, sessions, "english", "balanced", audio),
                            daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                self.assertTrue(checks.lock.acquire(timeout=1))
                checks.lock.release()
                release.set()
                worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()
        self.assertIn("Spoken answer", audio.output)
        self.assertTrue(audio.closed)


class RevalidationTests(unittest.TestCase):
    def test_scope_change_during_typed_screen_rejects_answer(self):
        started, release = Event(), Event()

        async def blocked(preview, transport=None, *, dispatch_check=None):
            started.set()
            await asyncio.to_thread(release.wait, 4)
            return "Stale typed answer"

        session, checks = Session(), CheckIns()
        checks.next_poll = 12345.0
        dialogue, coordinator = Dialogue(), Coordinator()
        preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
        self.assertTrue(preview.approve())
        session.inputs.put(("screen", preview))
        with patch.object(vision, "analyze", side_effect=blocked), patch("builtins.print"):
            worker = Thread(target=session.read, args=(FakeClient(), checks, dialogue, coordinator,
                                                        "ollama", "english", "balanced", "Example"),
                            daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                checks.scope = "project/other"
                release.set()
                seen = drain(session, lambda item: item[0] == "screen_end")
                self.assertTrue(any(item[0] == "message" and "permission changed" in item[1]
                                    for item in seen))
                self.assertFalse(any(item[0] == "screen_reply" for item in seen))
                self.assertEqual(checks.next_poll, 12345.0)
                session.close()
                worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()

    def test_provider_change_during_spoken_inference_discards_answer(self):
        started, release = Event(), Event()

        def blocked_chat(body):
            started.set()
            self.assertTrue(release.wait(4))
            return Reply({"conversation_id": "c" * 32, "reply": "Stale spoken answer"})

        checks, sessions = CheckIns(), {}
        checks.next_poll = 54321.0
        audio = Audio("hey ultron", "Hello there", "stop listening")
        client = FakeClient(chatbot=blocked_chat)
        with patch("builtins.print"):
            worker = Thread(target=run_voice, args=(client, checks, sessions, "english", "balanced", audio),
                            daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                checks.local = False
                release.set()
                worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()
        self.assertNotIn("Stale spoken answer", audio.output)
        self.assertNotIn("c" * 32, sessions.values())
        self.assertEqual(sessions, {})
        self.assertEqual(checks.next_poll, 54321.0)

    def test_cancellation_during_spoken_inference_discards_answer(self):
        started, release = Event(), Event()

        def blocked_chat(body):
            started.set()
            self.assertTrue(release.wait(4))
            return Reply({"conversation_id": "d" * 32, "reply": "Cancelled spoken answer"})

        checks, sessions = CheckIns(), {}
        checks.next_poll = 7777.0
        desktop = Session()
        audio = Audio("hey ultron", "Hello there", "stop listening")
        client = FakeClient(chatbot=blocked_chat)
        with patch("builtins.print"):
            worker = Thread(target=run_voice, args=(client, checks, sessions, "english", "balanced",
                                                   audio, desktop), daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                desktop.stop_voice.set()
                release.set()
                worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()
        self.assertNotIn("Cancelled spoken answer", audio.output)
        self.assertEqual(sessions, {})
        self.assertEqual(checks.next_poll, 7777.0)
        self.assertTrue(audio.closed)

    def test_scope_change_during_spoken_screen_rejects_answer(self):
        started, release = Event(), Event()

        async def blocked(preview, transport=None, *, dispatch_check=None):
            started.set()
            await asyncio.to_thread(release.wait, 4)
            return "Stale screen answer"

        checks = CheckIns()
        session = Session()
        events = []
        preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
        self.assertTrue(preview.approve())

        def post(event, data):
            events.append((event, data))
            if event == "voice_screen":
                data.resolve(preview)

        session.post = post
        with patch.object(vision, "analyze", side_effect=blocked), patch("builtins.print"):
            result = {}
            def run():
                result["value"] = session.spoken_screen(FakeClient(), checks, "region", "Explain this error")
            worker = Thread(target=run, daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                checks.scope = "project/other"
                release.set()
                worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()
        reply, success = result["value"]
        self.assertFalse(success)
        self.assertIn("permission changed", reply)
        self.assertFalse(any(event == "screen_reply" for event, _ in events))
        self.assertIsNone(preview.image)

    def test_prepare_learning_discard_race(self):
        started, release = Event(), Event()

        class SlowClient:
            def post(self, *args, **kwargs):
                started.set()
                release.wait(4)
                return Reply([{"kind": "preference", "scope": "personal", "source": "owner",
                               "text": "I prefer simple examples"}])

        preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
        self.assertTrue(preview.approve("Auto", scope="personal"))
        outcome = {}

        def run():
            try:
                preview.prepare_learning(SlowClient(), "personal")
            except vision.ScreenError as exc:
                outcome["error"] = exc

        worker = Thread(target=run, daemon=True)
        worker.start()
        try:
            self.assertTrue(started.wait(3))
            preview.discard()
            release.set()
            worker.join(timeout=4)
            self.assertFalse(worker.is_alive())
        finally:
            release.set()
        self.assertIn("error", outcome)
        self.assertEqual(preview.hints, ())


class SpeechCleanupTests(unittest.TestCase):
    class Pipe:
        def __init__(self, fail=False):
            self.fail = fail
            self.closed = False
            self.attempts = 0

        def close(self):
            self.attempts += 1
            if self.fail:
                raise OSError("pipe failed")
            self.closed = True

    class Process:
        def __init__(self):
            self.alive = True
            self.terminated = False
            self.killed = False
            self.waits = []
            self.stdin = SpeechCleanupTests.Pipe(fail=True)
            self.stdout = SpeechCleanupTests.Pipe()
            self.stderr = None

        def poll(self):
            return None if self.alive else 0

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            self.waits.append(timeout)
            raise subprocess.TimeoutExpired("synthetic speech helper", timeout)

    def test_hung_process_and_reader_retry_until_clean(self):
        proc = self.Process()
        release, entered = Event(), Event()

        def reader_run():
            entered.set()
            release.wait(5)

        reader = Thread(target=reader_run, daemon=True)
        reader.start()
        self.assertTrue(entered.wait(2))
        speech = Speech()
        speech.process, speech.reader = proc, reader
        with patch.object(speech_module, "TERMINATE_WAIT", 0.01), \
             patch.object(speech_module, "KILL_WAIT", 0.02), \
             patch.object(speech_module, "READER_JOIN_WAIT", 0.05):
            self.assertFalse(speech.close())
            self.assertTrue(proc.terminated)
            self.assertTrue(proc.killed)
            self.assertEqual(len(proc.waits), 2)
            self.assertEqual(proc.stdin.attempts, 1)
            self.assertEqual(proc.stdout.attempts, 1)
            self.assertTrue(proc.stdout.closed)
            self.assertIs(speech.process, proc)
            self.assertIs(speech.reader, reader)
            self.assertFalse(speech.cleanup_ok)
            # Repeated shutdown retries the still-live process/reader and failed pipe.
            proc.alive = False
            proc.stdin.fail = False
            release.set()
            reader.join(timeout=2)
            self.assertTrue(speech.close())
            self.assertIsNone(speech.process)
            self.assertIsNone(speech.reader)
            self.assertTrue(proc.stdin.closed)
            self.assertTrue(speech.cleanup_ok)
            self.assertTrue(speech.close())
            self.assertIsNone(speech.process)
            self.assertIsNone(speech.reader)

    def test_pipe_failure_is_independent_and_repeatable(self):
        class DeadProcess:
            alive = False
            stdin = SpeechCleanupTests.Pipe(fail=True)
            stdout = SpeechCleanupTests.Pipe()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        speech = Speech()
        speech.process = DeadProcess()
        self.assertFalse(speech.close())
        self.assertEqual(DeadProcess.stdin.attempts, 1)
        self.assertEqual(DeadProcess.stdout.attempts, 1)
        self.assertTrue(DeadProcess.stdout.closed)
        self.assertIsNone(speech.process)
        DeadProcess.stdin.fail = False
        self.assertTrue(speech.close())
        self.assertTrue(DeadProcess.stdin.closed)
        self.assertEqual(DeadProcess.stdin.attempts, 2)

    def test_reader_join_bounded_for_real_blocked_thread(self):
        release = Event()
        reader = Thread(target=lambda: release.wait(5), daemon=True)
        reader.start()

        class Exited:
            stdin = stdout = stderr = None

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        speech = Speech()
        speech.process, speech.reader = Exited(), reader
        with patch.object(speech_module, "READER_JOIN_WAIT", 0.05):
            started = time.monotonic()
            self.assertFalse(speech.close())
            self.assertLess(time.monotonic() - started, 1)
            self.assertIs(speech.reader, reader)
            release.set()
            reader.join(timeout=2)
            self.assertTrue(speech.close())
            self.assertIsNone(speech.reader)

    def test_speech_error_if_close_cannot_restart(self):
        speech = Speech(key=lambda: " ")
        with patch.object(speech, "close", return_value=False), \
             patch.object(speech, "open") as reopen:
            with self.assertRaises(SpeechError):
                speech.wait(1, speaking=True)
            reopen.assert_not_called()


class ReminderDeliveryTests(Isolated):
    def test_concurrent_tick_delivers_reminder_once(self):
        db = self.db()
        db.clock = lambda: 1000.0
        db.schedule("one", "Stretch", 1000.0)
        barrier = Barrier(4, timeout=5)

        def worker():
            barrier.wait()
            return db.tick()

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: worker(), range(4)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(len(db.history(0, inbox=True)), 1)

    def test_listener_reminder_delivery_while_session_is_busy(self):
        checks = CheckIns()
        checks.processing.set()
        stop = Event()
        calls = []

        class Inbox:
            def get(self, path, params=None):
                calls.append((path, params))
                if len(calls) == 1:
                    return Reply([{"id": 7, "message": "Stretch"}])
                stop.wait(0.05)
                return Reply([])

        worker = Thread(target=listen, args=(Inbox(), stop, 0, checks), daemon=True)
        with patch("builtins.print"):
            worker.start()
            try:
                self.assertTrue(checks.due.wait(2))
                self.assertTrue(checks.lock.acquire(timeout=1))
                checks.lock.release()
                stop.set()
                worker.join(timeout=4)
                self.assertFalse(worker.is_alive())
            finally:
                stop.set()
        self.assertTrue(checks.due.is_set())


class ConversationOverlapTests(unittest.IsolatedAsyncioTestCase):
    class WaitModel:
        def __init__(self, entered, release):
            self.entered, self.release = entered, release

        async def ask(self, provider, prompt, **kwargs):
            self.entered.set()
            await self.release.wait()
            return "answer"

    async def test_overlapping_turn_rejected_while_first_in_flight(self):
        entered, release = asyncio.Event(), asyncio.Event()
        chats = Conversations()
        key = "a" * 32
        chats.threads[key] = ChatThread("ollama")
        from ultron_next.api import Chat
        item = Chat(provider="ollama", prompt="one", conversation_id=key)
        model = self.WaitModel(entered, release)
        pending = asyncio.create_task(chats.respond(model, item))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with self.assertRaises(ConversationError):
                await chats.respond(model, Chat(provider="ollama", prompt="two", conversation_id=key))
            with self.assertRaises(ConversationError):
                chats.clear(key)
            release.set()
            result = await pending
        finally:
            release.set()
        self.assertEqual(result["reply"], "answer")
        self.assertEqual([turn[0] for turn in chats.threads[key].turns], ["one"])
        second = await chats.respond(model, Chat(provider="ollama", prompt="two", conversation_id=key))
        self.assertEqual(second["conversation_id"], key)
        self.assertEqual([turn[0] for turn in chats.threads[key].turns], ["one", "two"])

    async def test_stale_result_cannot_update_cleared_thread(self):
        entered, release = asyncio.Event(), asyncio.Event()
        chats = Conversations()
        key = "b" * 32
        chats.threads[key] = ChatThread("ollama")
        from ultron_next.api import Chat
        item = Chat(provider="ollama", prompt="one", conversation_id=key)
        pending = asyncio.create_task(chats.respond(self.WaitModel(entered, release), item))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            chats.threads.clear()
            release.set()
            with self.assertRaises(ConversationError):
                await pending
        finally:
            release.set()
        self.assertNotIn(key, chats.threads)


class PrivacyConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(synthetic_evidence())
        self.calls = []
        self.chat_calls = 0
        self.cloud = [True]
        self.show = {"capabilities": ["completion", "vision"],
                     "modelfile": f"FROM {ROOT / 'blobs' / ('sha256-' + 'd' * 64)}"}

        def handle(req):
            self.calls.append(req)
            if req.url.path == "/api/status":
                value = self.cloud.pop(0) if len(self.cloud) > 1 else self.cloud[0]
                return httpx.Response(200, json={"cloud": {"disabled": value}})
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [
                    {"name": item.name, "digest": item.digest} for item in MODELS]})
            if req.url.path == "/api/show":
                return httpx.Response(200, json=self.show)
            if req.url.path == "/api/chat":
                self.chat_calls += 1
                return httpx.Response(200, json={"done": True, "message": {"content": "Local answer"}})
            raise AssertionError("Unexpected provider request")

        cfg = SimpleNamespace(ollama_model="qwen3.5:9b", owner="Example",
                              cloud=True, gemini_model="demo", gemini_key="synthetic")
        self.http = httpx.MockTransport(handle)
        self.gateway = Gateway(cfg, self.http)

    async def test_concurrent_denial_invalidates_in_progress_authorization(self):
        started, release = Event(), Event()

        def verify(_root, model, _references, _cached, _stop):
            started.set()
            self.assertTrue(release.wait(3))
            return model.digest, (privacy.monotonic_ns() + privacy.CACHE_LIFETIME_NS, {})

        with patch.object(privacy, "_artifacts", side_effect=verify):
            task = asyncio.create_task(self.gateway.ask("ollama", "First prompt"))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.cloud = [False]
                with self.assertRaises(ProviderError):
                    await self.gateway.ask("ollama", "Second prompt")
                self.cloud = [True]
            finally:
                release.set()
            with self.assertRaises(ProviderError):
                await task
        self.assertEqual(self.chat_calls, 0)
        self.assertFalse(transport.GATE._cache)

    async def test_invalidation_after_authorize_blocks_dispatch(self):
        async with transport.session(timeout=5, transport=self.http) as local:
            generation = await transport.GATE.authorize(
                local, model="qwen3.5:9b", operation="conversation")
            self.assertIsInstance(generation, int)
            transport.GATE._invalidate()
            with self.assertRaises(privacy.PrivacyDenied):
                transport.GATE.recheck(generation)
            with self.assertRaises(privacy.PrivacyDenied):
                await local.chat({"model": "qwen3.5:9b"}, operation="conversation",
                                 before_send=lambda: transport.GATE._invalidate())
        self.assertEqual(self.chat_calls, 0)


if __name__ == "__main__":
    unittest.main()
