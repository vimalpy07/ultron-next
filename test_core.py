"""Tests always supply their own temporary database and token."""
import isolated_test_env  # Install test guards before application imports.
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time
import unittest

from fastapi.testclient import TestClient
import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence
from sqlalchemy.exc import OperationalError

from ultron_next.api import create_app
from ultron_next.config import Settings
from ultron_next.gateway import Gateway, ProviderError
from ultron_next.policy import Actor, require
from ultron_next.store import Store, Conflict


class Isolated(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "test.sqlite3")
        self.cfg = Settings("sqlite:///" + self.path.as_posix(), secrets.token_hex(32), tick=0.1)
        self.headers = {"Authorization": "Bearer " + self.cfg.token}

    def db(self):
        db = Store(self.cfg, lambda: 1000.0)
        self.addCleanup(db.close)
        db.initialize()
        return db

    def client(self):
        return self.enterContext(TestClient(create_app(self.cfg), headers=self.headers))


class RuntimeTests(Isolated):
    def test_identity_and_reminder_survive_restart(self):
        db = self.db()
        identity = db.profile()
        db.schedule("one", "hello", 999)
        db.close()
        other = self.db()
        self.assertEqual(identity, other.profile())
        self.assertEqual(other.tick(), 1)
        self.assertEqual(other.tick(), 0)

    def test_mismatched_owner_refused(self):
        self.db().close()
        self.cfg = replace(self.cfg, owner="other")
        with self.assertRaises(ValueError):
            self.db()

    def test_unrelated_database_refused(self):
        conn = sqlite3.connect(self.path)
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.close()
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.db()
        self.assertEqual(before, self.path.read_bytes())

    def test_bad_config(self):
        for kwargs in ({"token": ""}, {"database": "sqlite:///memory.db"}, {"cloud": True}, {"tick": 0}):
            with self.assertRaises(ValueError):
                replace(self.cfg, **kwargs)
        self.assertNotIn(self.cfg.token, repr(self.cfg))

    def test_concurrent_requests_and_workers(self):
        db = self.db()
        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(lambda _: db.schedule("one", "hello", 1)["id"], range(8)))
            self.assertEqual(len(set(ids)), 1)
            self.assertEqual(sum(pool.map(lambda _: db.tick(), range(8))), 1)
        self.assertEqual(len(db.history(0, inbox=True)), 1)
        with self.assertRaises(Conflict):
            db.schedule("one", "other", 1)
        with self.assertRaises(Conflict):
            db.cancel(ids[0])

    def test_pause_survives_restart(self):
        db = self.db()
        db.schedule("one", "hello", 1)
        db.pause(True)
        db.close()
        db = self.db()
        self.assertEqual(db.tick(), 0)
        db.pause(False)
        self.assertEqual(db.tick(), 1)

    def test_not_due_and_cancel(self):
        db = self.db()
        job = db.schedule("a", "hello", 1001)
        self.assertEqual(db.tick(), 0)
        db.cancel(job["id"])
        db.clock = lambda: 1002
        self.assertEqual(db.tick(), 0)
        self.assertEqual(db.history(0)[-1]["kind"], "reminder.cancelled")

    def test_atomic_delivery(self):
        db = self.db()
        db.schedule("a", "hello", 1000)
        log = db._log
        def broken(*args):
            raise OperationalError("test", (), Exception())
        db._log = broken
        with self.assertRaises(OperationalError):
            db.tick()
        db._log = log
        self.assertEqual(db.tick(), 1)
        self.assertEqual(len(db.history(0, inbox=True)), 1)

    def test_event_cursor_and_privacy(self):
        db = self.db()
        for i in range(2):
            db.schedule(str(i), "private message", 10)
            db.tick()
        self.assertNotIn("private message", str(db.history(0)))
        first, second = db.history(0, inbox=True)
        self.assertEqual(db.history(first["id"], inbox=True), [second])

    def test_scheduler_restricted(self):
        require(Actor.SCHEDULER, "deliver")
        for capability in ("schedule", "cloud_text", "local_text", "cancel", "unknown"):
            with self.assertRaises(PermissionError):
                require(Actor.SCHEDULER, capability)


class ApiTests(Isolated):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())

    def test_owner_boundary(self):
        client = self.client()
        for path in ("/health", "/v1/events", "/v1/inbox/stream", "/v1/identity"):
            self.assertEqual(client.get(path, headers={"Authorization": ""}).status_code, 401)
        self.assertEqual(client.put("/v1/scheduler", json={"paused": True},
                                    headers={"Origin": "https://example.org"}).status_code, 403)

    def test_invalid_fields_not_echoed(self):
        client = self.client()
        response = client.post("/v1/reminders", json={"request_id": "a", "message": "private",
                                                     "due_at": "2026-01-01T00:00:00"})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("private", response.text)

    def test_background_delivery_without_polling(self):
        client = self.client()
        payload = {"request_id": "a", "message": "hello", "due_at": "2020-01-01T00:00:00Z"}
        self.assertEqual(client.post("/v1/reminders", json=payload).status_code, 200)
        deadline = time.monotonic() + 4
        while not client.app.state.store.history(0, inbox=True) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(client.get("/v1/inbox").json()[0]["message"], "hello")
        self.assertTrue(client.get("/health").json()["ready"])
        self.assertEqual(client.post("/v1/reminders", json=dict(payload, message="other")).status_code, 409)

    def test_invalid_cursor(self):
        self.assertEqual(self.client().get("/v1/inbox/stream", headers={"Last-Event-ID": "bad"}).status_code, 400)

    def test_disabled_model(self):
        response = self.client().post("/v1/ask", json={"provider": "gemini", "prompt": "hello"})
        self.assertEqual(response.status_code, 503)

    def test_provider_contracts(self):
        seen = []
        def fake(req):
            seen.append(req.url.host)
            if req.url.host == "127.0.0.1":
                return httpx.Response(200, json={"done": True, "message": {"content": "local"}})
            self.assertNotIn("test-key", str(req.url))
            return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "cloud"}]}}]})
        cfg = replace(self.cfg, cloud=True, gemini_key="test-key", gemini_model="test", ollama_model="test:local")
        model = Gateway(cfg, mock_ollama(fake))
        self.assertEqual(asyncio.run(model.ask("ollama", "test")), "local")
        self.assertEqual(asyncio.run(model.ask("gemini", "test")), "cloud")
        self.assertEqual(seen, ["127.0.0.1", "generativelanguage.googleapis.com"])

    def test_no_cloud_fallback(self):
        seen = []
        def fail(req):
            seen.append(req.url.host)
            return httpx.Response(500, text="private error")
        gateway = Gateway(replace(self.cfg, ollama_model="test:local"), mock_ollama(fail))
        with self.assertRaises(ProviderError) as err:
            asyncio.run(gateway.ask("ollama", "test"))
        self.assertNotIn("private", str(err.exception))
        self.assertEqual(seen, ["127.0.0.1"])


if __name__ == "__main__":
    unittest.main()
