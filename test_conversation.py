"""Phase 2 tests use disposable storage and simulated model endpoints."""
import isolated_test_env  # Install test guards before application imports.
import asyncio
from dataclasses import replace
import json
import unittest

import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence
from fastapi.testclient import TestClient

from test_core import Isolated
from ultron_next.api import Chat, create_app
from ultron_next.gateway import Gateway
from ultron_next.personality import Conversations, ConversationError, Thread, instruction
from ultron_next.policy import Actor, require


class ConversationTests(Isolated):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())
        self.calls = []
        self.response = "hello"

        def fake(req):
            self.calls.append(json.loads(req.content))
            if self.response is None:
                return httpx.Response(500)
            if req.url.host == "127.0.0.1":
                return httpx.Response(200, json={"done": True, "message": {"content": self.response}})
            parts = [{"text": "internal", "thought": True}, {"text": self.response}]
            return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": parts}}]})

        cfg = replace(self.cfg, ollama_model="qwen3.5:9b", gemini_model="test",
                      gemini_key="test-only", cloud=True)
        app = create_app(cfg, Gateway(cfg, mock_ollama(fake)))
        self.api = self.enterContext(TestClient(app, headers=self.headers))

    def ask(self, prompt, key=None, provider="ollama", **options):
        return self.api.post("/v1/chat", json=dict(provider=provider, prompt=prompt,
                                                   conversation_id=key, **options))

    def test_follow_up_roles(self):
        key = self.ask("question").json()["conversation_id"]
        self.assertEqual(self.ask("follow up", key).json()["conversation_id"], key)
        messages = self.calls[-1]["messages"]
        self.assertEqual([x["role"] for x in messages], ["system", "user", "assistant", "user"])
        self.assertEqual(messages[1]["content"], "question")
        self.assertIn("ULTRON", messages[0]["content"])
        self.assertFalse(self.calls[-1]["think"])

    def test_provider_boundary(self):
        key = self.ask("private question").json()["conversation_id"]
        self.assertEqual(self.ask("hello", key, "gemini").status_code, 409)
        self.assertEqual(len(self.calls), 1)
        cloud = self.ask("new topic", provider="gemini").json()
        self.assertEqual(cloud["reply"], "hello")
        self.ask("follow up", cloud["conversation_id"], "gemini")
        body = self.calls[-1]
        self.assertNotIn("private question", str(body))
        self.assertNotIn(self.cfg.owner, str(body))
        self.assertNotIn("internal", str(body))
        self.assertEqual([x["role"] for x in body["contents"]], ["user", "model", "user"])
        self.assertIn("ULTRON", body["system_instruction"]["parts"][0]["text"])

    def test_language_and_style(self):
        for lang, answer in [("english", "Good morning"), ("tamil", "காலை வணக்கம்"),
                             ("tanglish", "Nalla irukkiya?"), ("auto", "hello")]:
            self.response = answer
            reply = self.ask("hello", language=lang, style="focused")
            self.assertEqual(reply.json()["reply"], answer)
            self.assertIn(instruction(lang, "focused"), self.calls[-1]["messages"][0]["content"])

    def test_invalid_options(self):
        for options in ({"style": "admin"}, {"language": "?"}, {"system": "override"}):
            self.assertEqual(self.ask("private", **options).status_code, 422)
        self.assertFalse(self.calls)

    def test_owner_required(self):
        r = self.api.post("/v1/chat", json={}, headers={"Authorization": ""})
        self.assertEqual(r.status_code, 401)
        with self.assertRaises(PermissionError):
            require(Actor.SCHEDULER, "clear_chat")

    def test_new_chat_and_no_transcript_storage(self):
        key = self.ask("private sentence").json()["conversation_id"]
        self.assertNotIn("private sentence", self.api.get("/v1/events").text)
        self.assertEqual(self.api.delete("/v1/chat/" + key).status_code, 200)
        self.assertEqual(self.ask("next", key).status_code, 409)
        self.ask("new")
        self.assertNotIn("private sentence", str(self.calls[-1]))

    def test_failure_is_not_remembered(self):
        key = self.ask("first").json()["conversation_id"]
        self.response = None
        self.assertEqual(self.ask("failed turn", key).status_code, 503)
        self.response = "ok"
        self.ask("retry", key)
        self.assertNotIn("failed turn", str(self.calls[-1]))
        self.assertEqual(len(self.calls), 3)

    def test_expiry(self):
        key = self.ask("hello").json()["conversation_id"]
        self.api.app.state.chats.threads[key].updated -= 1801
        self.assertEqual(self.ask("anyone?", key).status_code, 409)

    def test_history_bounds(self):
        chat = Thread("ollama")
        for i in range(9):
            chat.turns.append((str(i), "yes"))
        self.assertEqual(len(chat.history()), 6)
        chat.turns.append(("a" * 4000, "b" * 4000))
        self.assertEqual(len(chat.history()), 1)

    def test_legacy_ask_stays_stateless(self):
        self.ask("not shared")
        result = self.api.post("/v1/ask", json={"provider": "ollama", "prompt": "one-off"})
        self.assertEqual(result.json(), {"provider": "ollama", "reply": "hello"})
        self.assertNotIn("not shared", str(self.calls[-1]))


class SerializationTests(unittest.IsolatedAsyncioTestCase):
    async def test_overlapping_turn_rejected_and_cancel_releases_lock(self):
        entered = asyncio.Event()
        class Wait:
            async def ask(self, *args, **kwargs):
                entered.set()
                await asyncio.Event().wait()
        chats = Conversations()
        key = "a" * 32
        chats.threads[key] = Thread("ollama")
        item = Chat(provider="ollama", prompt="test", conversation_id=key)
        pending = asyncio.create_task(chats.respond(Wait(), item))
        await asyncio.wait_for(entered.wait(), 1)
        with self.assertRaises(ConversationError):
            await chats.respond(Wait(), item)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertNotIn(key, chats.threads)

class LanguageChecks(Isolated):
    def setUp(self):
        super().setUp()
        self.enterContext(synthetic_evidence())

    def test_wrong_script_declined(self):
        model = Gateway(replace(self.cfg, ollama_model="test:local"), mock_ollama(
            lambda req: httpx.Response(200, json={"done": True, "message": {"content": "தமிழ்"}})))
        with TestClient(create_app(self.cfg, model), headers=self.headers) as api:
            result = api.post("/v1/chat", json={"provider":"ollama","prompt":"hello","language":"tanglish"})
            self.assertEqual(result.status_code, 502)
            self.assertFalse(api.app.state.chats.threads)

    def test_auto_language_hint(self):
        from ultron_next.personality import reply_language
        self.assertEqual(reply_language("auto","Enakku konjam help venum"), "tanglish")
        self.assertEqual(reply_language("auto","எப்படி இருக்கீங்க?"), "tamil")
        self.assertEqual(reply_language("auto","Hello"), "auto")
        self.assertEqual(reply_language("english","எப்படி இருக்கீங்க?"), "english")
