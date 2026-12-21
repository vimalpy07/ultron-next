"""Operation lifetime, endpoint restrictions and mock-provider failure paths."""
import isolated_test_env
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from privacy_test_fixtures import metadata_handler, synthetic_evidence

from ultron_next import ollama_transport as ollama
from ultron_next import screen_vision as vision


class Recorder(httpx.MockTransport):
    def __init__(self, handler):
        super().__init__(handler)
        self.closed = 0

    async def aclose(self):
        self.closed += 1
        await super().aclose()


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # HTTP client mechanics are tested separately from privacy policy.
        self.enterContext(patch.object(ollama.GATE, "authorize", new_callable=AsyncMock))
        self.requests = []
        self.reply = httpx.Response(200, json={"result": "synthetic"})
        self.mock = Recorder(self.handle)

    def handle(self, request):
        self.requests.append(request)
        return self.reply

    def session(self):
        return ollama.session(timeout=90, transport=self.mock)

    async def test_one_session_two_requests(self):
        async with self.session() as local:
            await local.show("demo")
            await local.chat({"model": "demo"}, operation="conversation")
            self.assertEqual(self.mock.closed, 0)
        self.assertEqual(self.mock.closed, 1)
        self.assertEqual([r.url.path for r in self.requests], ["/api/show", "/api/chat"])

    async def test_closed_session_cannot_send(self):
        async with self.session() as local:
            pass
        with self.assertRaises(RuntimeError):
            await local.chat({}, operation="conversation")
        self.assertFalse(self.requests)

    async def test_timeout_override_does_not_leak(self):
        async with self.session() as local:
            await local.show("demo", timeout=3)
            await local.chat({}, operation="conversation")
        self.assertEqual([r.extensions["timeout"]["read"] for r in self.requests], [3, 90])

    async def test_show_has_only_model(self):
        async with self.session() as local:
            await local.show("demo")
        self.assertEqual(json.loads(self.requests[0].content), {"model": "demo"})

    async def test_model_string_cannot_change_destination(self):
        async with self.session() as local:
            await local.show("https://example.invalid/other")
        self.assertEqual(str(self.requests[0].url), "http://127.0.0.1:11434/api/show")

    async def test_chat_data_cannot_override_headers_or_endpoint(self):
        body = {"url": "https://example.invalid", "headers": {"authorization": "demo"}}
        async with self.session() as local:
            await local.chat(body, operation="conversation")
        req, = self.requests
        self.assertNotIn("authorization", req.headers)
        self.assertEqual(str(req.url), "http://127.0.0.1:11434/api/chat")
        self.assertEqual(json.loads(req.content), body)

    async def test_environment_proxies_disabled(self):
        with patch.dict(os.environ, {"HTTP_PROXY": "http://example.invalid:8000"}):
            with patch.object(httpx, "AsyncClient", wraps=httpx.AsyncClient) as ctor:
                async with self.session() as local:
                    await local.chat({}, operation="conversation")
        self.assertIs(ctor.call_args.kwargs["trust_env"], False)
        self.assertIs(ctor.call_args.kwargs["follow_redirects"], False)

    async def test_redirects_never_followed(self):
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                self.requests.clear()
                self.reply = httpx.Response(code, headers={"Location": "https://example.invalid/"})
                with self.assertRaises(httpx.HTTPStatusError):
                    async with self.session() as local:
                        await local.chat({}, operation="conversation")
                self.assertEqual(len(self.requests), 1)

    async def test_show_status_before_decoding(self):
        self.reply = httpx.Response(404, text="not JSON")
        with self.assertRaises(httpx.HTTPStatusError):
            async with self.session() as local:
                await local.show("demo")
        self.assertEqual(self.mock.closed, 1)

    async def test_chat_server_failure_no_retry(self):
        self.reply = httpx.Response(500, text="not JSON")
        with self.assertRaises(httpx.HTTPStatusError):
            async with self.session() as local:
                await local.chat({}, operation="conversation")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.mock.closed, 1)

    async def test_malformed_json_closes_client(self):
        self.reply = httpx.Response(200, content=b"{")
        with self.assertRaises(ValueError):
            async with self.session() as local:
                await local.chat({}, operation="conversation")
        self.assertEqual(self.mock.closed, 1)

    async def test_non_object_json_left_to_caller(self):
        self.reply = httpx.Response(200, json=["demo"])
        async with self.session() as local:
            self.assertEqual(await local.chat({}, operation="conversation"), ["demo"])

    async def test_response_fields_left_to_caller(self):
        envelope = {"done": False, "message": {"content": "  example  ", "tool_calls": [{}]}}
        self.reply = httpx.Response(200, json=envelope)
        async with self.session() as local:
            self.assertEqual(await local.chat({}, operation="conversation"), envelope)

    async def test_application_exception_closes_client(self):
        with self.assertRaises(ValueError):
            async with self.session() as local:
                await local.show("demo")
                raise ValueError("synthetic")
        self.assertEqual(self.mock.closed, 1)

    async def test_deadline_cancels_pending_post(self):
        stopped = asyncio.Event()

        async def delayed(req):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.mock = Recorder(delayed)
        with self.assertRaises(asyncio.TimeoutError):
            async with self.session() as local:
                await local.chat({}, operation="conversation", post_timeout=0.05)
        self.assertTrue(stopped.is_set())
        self.assertEqual(self.mock.closed, 1)

    async def test_caller_cancellation_propagates(self):
        started = asyncio.Event()

        async def delayed(req):
            started.set()
            await asyncio.Event().wait()

        async def operation():
            async with self.session() as local:
                await local.chat({}, operation="conversation")

        self.mock = Recorder(delayed)
        task = asyncio.create_task(operation())
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.mock.closed, 1)

    async def test_preview_cancelled_during_show(self):
        preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Explain this error")
        self.assertTrue(preview.approve())

        def cancel(req):
            self.requests.append(req)
            preview.cancel.set()
            return httpx.Response(200, json={"capabilities": ["completion", "vision"]})

        mock = Recorder(metadata_handler(cancel, vision=True))
        with synthetic_evidence(), self.assertRaises(vision.ScreenError):
            await vision.analyze(preview, mock)
        self.assertEqual([req.url.path for req in self.requests], ["/api/show"])
        self.assertEqual(mock.closed, 1)
        self.assertIsNone(preview.image)

    async def test_parallel_sessions_are_independent(self):
        async def echo(req):
            await asyncio.sleep(0)
            return httpx.Response(200, json=json.loads(req.content))

        async def run(index):
            mock = Recorder(echo)
            async with ollama.session(timeout=12, transport=mock) as local:
                result = await local.chat({"id": index}, operation="conversation")
            self.assertEqual(mock.closed, 1)
            return result["id"]

        self.assertEqual(await asyncio.gather(*(run(i) for i in range(8))), list(range(8)))


class DesktopLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(ollama.GATE, "authorize", new_callable=AsyncMock))

    @staticmethod
    async def operation():
        mock = Recorder(lambda req: httpx.Response(200, json={"ok": True}))
        async with ollama.session(timeout=85, transport=mock) as local:
            result = await local.chat({}, operation="conversation")
        return asyncio.get_running_loop(), result["ok"], mock.closed

    def test_repeated_desktop_loops(self):
        first, second = [asyncio.run(self.operation()) for _ in range(2)]
        self.assertIsNot(first[0], second[0])
        for loop, ok, closed in (first, second):
            self.assertTrue(loop.is_closed())
            self.assertEqual((ok, closed), (True, 1))

    def test_separate_threads(self):
        barrier = threading.Barrier(2, timeout=5)

        def worker():
            barrier.wait()
            return asyncio.run(self.operation())

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(worker) for _ in range(2)]
            first, second = [f.result() for f in results]
        self.assertIsNot(first[0], second[0])
        self.assertEqual(first[1:], (True, 1))
        self.assertEqual(second[1:], (True, 1))

    def test_endpoint_ownership(self):
        for name in ("gateway.py", "screen_vision.py"):
            code = Path(ollama.__file__).with_name(name).read_text(encoding="utf-8")
            self.assertNotIn("11434", code)
            self.assertIn("ollama_transport.session(", code)
