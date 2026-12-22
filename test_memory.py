"""Temporary SQLite, synthetic notes and simulated providers."""
import isolated_test_env  # Install test guards before application imports.
from dataclasses import replace
from unittest.mock import patch
import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence
from fastapi.testclient import TestClient
from test_core import Isolated
from ultron_next.api import create_app
from ultron_next.gateway import Gateway
from ultron_next.store import notes
from ultron_next.memory import change, recall
from start import run


class Storage(Isolated):
    def test_upgrade_and_restart(self):
        db = self.db()
        before = db.profile()
        job = db.schedule("abc", "example", 900)
        notes.drop(db.engine)  # reconstruct previous schema in disposable fixture
        db.initialize()
        item = change(db, "personal", text="Learn piano", kind="goal")
        db.close()
        other = self.db()
        self.assertEqual(before, other.profile())
        self.assertEqual(job, other.schedule("abc", "example", 900))
        self.assertEqual([item], recall(other, "personal"))

    def test_context_bound(self):
        db = self.db()
        for i in range(8):
            change(db, "personal", text=f"Prototype {i}", kind="fact")
        self.assertEqual(4, len(recall(db, "personal", "prototype", chat=True)))
        self.assertFalse(recall(db, "personal", "unrelated", chat=True))


class Memory(Isolated):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())
        self.calls = []
        def fake(req):
            self.calls.append(req.content.decode())
            return httpx.Response(200, json={"done": True, "message": {"content": "reply"},
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "reply"}]}}]})
        cfg = replace(self.cfg, ollama_model="test:local", gemini_model="test", gemini_key="fake", cloud=True)
        self.api = self.enterContext(TestClient(create_app(cfg, Gateway(cfg, mock_ollama(fake))),
                                                headers=self.headers))
        self.path = "/v1/memories"

    def save(self, text="Mango", kind="preference", scope="personal"):
        return self.api.post(self.path, json=dict(text=text, kind=kind, scope=scope)).raise_for_status().json()

    def chat(self, **kwargs):
        return self.api.post("/v1/chat", json={"prompt": "continue", "provider": "ollama", **kwargs})

    def test_duplicate(self):
        self.assertEqual(self.save(), self.save(" mango "))

    def test_scope(self):
        self.save(scope="project/red")
        key = self.chat().json()["conversation_id"]
        self.assertNotIn("Mango", self.calls[-1])
        self.assertEqual(409, self.chat(scope="project/red", conversation_id=key).status_code)
        self.chat(scope="project/red")
        self.assertIn("Mango", self.calls[-1])

    def test_cloud(self):
        self.save()
        self.chat(provider="gemini").raise_for_status()
        self.assertNotIn("Mango", self.calls[-1])

    def test_resume_and_fact(self):
        note = self.save(kind="unfinished")
        self.save("unrelated", "fact")
        self.assertEqual([note["id"]], self.chat().json()["memory_ids"])

    def test_correct_and_forget(self):
        path = self.path + "/" + self.save()["id"]
        key = self.chat(prompt="Mango").json()["conversation_id"]
        self.api.patch(path, json=dict(scope="personal", text="Apple")).raise_for_status()
        self.chat(conversation_id=key).raise_for_status()
        self.assertIn("Apple", self.calls[-1])
        self.assertNotIn("Mango", self.calls[-1])
        self.assertEqual(409, self.api.delete(path, params={"scope":"project/red"}).status_code)
        self.api.delete(path, params={"scope":"personal"}).raise_for_status()
        self.chat(conversation_id=key).raise_for_status()
        self.assertNotIn("Apple", self.calls[-1])
        self.assertNotIn("Apple", self.api.get("/v1/events").text)

    def test_private(self):
        self.assertEqual(401, self.api.post(self.path, headers={"Authorization":"bad"}).status_code)
        res = self.api.post(self.path, json=dict(scope="personal", kind="fact", text="password=example"))
        self.assertEqual(422, res.status_code)
        self.assertNotIn("example", res.text)

    def test_console(self):
        with patch("builtins.input", side_effect=["/project demo", "/remember fact Mango",
                  "/memories", "Mango", "/personal", "Mango", "quit"]), patch("builtins.print"):
            run(self.api)
        self.assertIn("Saved owner notes", self.calls[0])
        self.assertNotIn("Saved owner notes", self.calls[1])
