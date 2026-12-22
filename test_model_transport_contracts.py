"""Public model contracts captured before moving Ollama HTTP calls."""
import isolated_test_env
import asyncio
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from privacy_test_fixtures import mock_ollama, synthetic_evidence

from ultron_next.gateway import Gateway, ProviderError
from ultron_next import screen_vision as vision


class ModelContracts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(synthetic_evidence())
        self.calls = []
        self.cfg = SimpleNamespace(owner="Example", ollama_model="qwen3.5:9b",
                                   cloud=True, gemini_model="demo", gemini_key="synthetic")
        self.gateway = Gateway(self.cfg, mock_ollama(self.handle, vision=True))
        self.payload = {"message": {"content": " reply "}, "done": True}
        self.metadata = {"capabilities": ["completion", "vision"]}
        self.failure = None
        self.rows = [{"text": "first"}, {"text": "second"}]

    def handle(self, request):
        self.calls.append(request)
        if self.failure:
            if isinstance(self.failure, Exception):
                raise self.failure
            return self.failure
        return httpx.Response(200, json=self.metadata if request.url.path == "/api/show"
                              else self.payload)

    async def visual(self):
        self.preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
        self.assertTrue(self.preview.approve())
        return await vision.analyze(self.preview, self.gateway.transport)

    def check_wire(self, timeouts, digest):
        self.assertEqual(len(self.calls), len(timeouts))
        for req, seconds in zip(self.calls, timeouts):
            self.assertEqual(req.method, "POST")
            path = "show" if seconds == 5 else "chat"
            self.assertEqual(str(req.url), "http://127.0.0.1:11434/api/" + path)
            self.assertEqual(set(req.extensions["timeout"].values()), {seconds})
            self.assertNotIn("authorization", req.headers)
            self.assertNotIn("x-goog-api-key", req.headers)
        # Compare complete synthetic request bodies without printing prompts.
        bodies = [json.loads(req.content) for req in self.calls]
        encoded = json.dumps(bodies, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(hashlib.sha256(encoded).hexdigest(), digest)

    async def test_chat_wire(self):
        result = await self.gateway.ask("ollama", "example", history=[("one", "two")],
                                        notes=[{"kind": "fact", "text": "demo note"}])
        self.assertEqual(result, "reply")
        self.check_wire([85], "40d2c69756be26ecf8823b4ef238eb39554f001833beb381b95de7d66caba5ae")

    async def test_plan_wire(self):
        self.payload["message"]["content"] = '{"steps":[]}'
        self.assertEqual((await self.gateway.interpret("example")).steps, [])
        self.check_wire([60], "9dd45b6e7b3df2e8ed9226054ce8b872357f768e6e3d0a774e4490f9765787e3")

    async def test_selection_wire(self):
        self.payload["message"]["content"] = '{"matches":[1,0,1]}'
        result = await self.gateway.related("example", self.rows)
        self.assertEqual(result, self.rows[::-1])
        self.check_wire([12], "493f029325bda9dee9cd6348fcc471c46eab1e663c1db9ee36fc6ed980aaef34")

    async def test_vision_wire_without_remote_fields(self):
        self.assertEqual((await self.visual()).strip(), "reply")
        self.assertIsNone(self.preview.image)
        self.check_wire([5, 90], "d1fbbcaf68314e47b7824bd73e4a8e5ac81648b251c75d4bd964c6e711898f4e")

    async def test_non_qwen(self):
        self.cfg.ollama_model = "other:small"
        await self.gateway.ask("ollama", "example")
        self.assertNotIn("think", json.loads(self.calls[0].content))

    async def test_cloud_separate(self):
        self.payload = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"thought": True, "text": "hidden"}, {"text": "reply"}]}}]}
        result = await self.gateway.ask("gemini", "example",
                                        notes=[{"kind": "fact", "text": "demo note"}])
        self.assertEqual(result, "reply")
        req, = self.calls
        self.assertEqual(req.url.host, "generativelanguage.googleapis.com")
        self.assertEqual(req.headers["x-goog-api-key"], "synthetic")
        self.assertNotIn(b"demo note", req.content)

    async def test_memory_deadline(self):
        self.payload["message"]["content"] = '{"matches":[]}'
        with patch.object(asyncio, "wait_for", wraps=asyncio.wait_for) as wait:
            await self.gateway.related("example", self.rows)
            self.assertEqual(wait.await_args.args[1], 12)
            self.assertEqual(wait.await_args.args[0].__qualname__, "_stream_post_json")

    async def test_invalid_indexes(self):
        for ids in ([True], [-1], [2], [0, 1, 0, 1]):
            self.payload["message"]["content"] = json.dumps({"matches": ids})
            self.assertEqual(await self.gateway.related("example", self.rows), [])

    async def test_skip_empty_candidates(self):
        self.assertEqual(await self.gateway.related("example", []), [])
        self.assertFalse(self.calls)

    async def test_incomplete_completion_rejected(self):
        for done in ({}, {"done": False}):
            message = {"content": "reply"}
            self.payload = dict(done, message=message)
            with self.assertRaises(ProviderError):
                await self.gateway.ask("ollama", "example")
            message["content"] = '{"steps":[]}'
            with self.assertRaises(ProviderError):
                await self.gateway.interpret("example")
            message["content"] = '{"matches":[0]}'
            self.assertEqual(await self.gateway.related("example", self.rows), [])
            with self.assertRaises(vision.ScreenError):
                await self.visual()

    async def test_truncated_plan(self):
        self.payload.update(done_reason="length", message={"content": '{"steps":[]}'})
        with self.assertRaises(ProviderError):
            await self.gateway.interpret("example")

    async def test_remote_or_invalid_vision_metadata(self):
        for info in ({"remote_model": "demo"}, {"remote_host": "example.invalid"},
                     {"capabilities": []}, {"capabilities": "vision"}):
            self.metadata = {"capabilities": ["completion", "vision"], **info}
            self.calls.clear()
            with self.assertRaises(vision.ScreenError):
                await self.visual()
            req, = self.calls
            self.assertEqual(json.loads(req.content), {"model": "qwen3.5:4b"})
            self.assertIsNone(self.preview.image)

    async def test_unapproved_preview(self):
        item = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(item, self.gateway.transport)
        self.assertFalse(self.calls)
        self.assertIsNone(item.image)

    async def test_failures_are_sanitized_without_retry_or_fallback(self):
        for failure in (httpx.ConnectError("private-demo"), httpx.ReadTimeout("private-demo"),
                        httpx.Response(503, text="private-demo"), httpx.Response(200, text="{"),
                        httpx.Response(307, headers={"location": "https://example.invalid"})):
            with self.subTest(error=type(failure).__name__):
                self.failure = failure
                self.calls.clear()
                with self.assertRaisesRegex(ProviderError, "^No usable model response[.]$"):
                    await self.gateway.ask("ollama", "example")
                with self.assertRaisesRegex(ProviderError, "^No valid local plan[.]$"):
                    await self.gateway.interpret("example")
                self.assertEqual(await self.gateway.related("example", self.rows), [])
                with self.assertRaises(vision.ScreenError) as error:
                    await self.visual()
                self.assertNotIn("private-demo", str(error.exception))
                self.assertEqual([req.url.host for req in self.calls], ["127.0.0.1"] * 4)
