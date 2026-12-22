"""Regression tests for Phase 14.8A.3C — Response Reliability."""
import isolated_test_env  # noqa: F401
import asyncio
import json
from types import SimpleNamespace
import unittest

import httpx
from privacy_test_fixtures import metadata_handler, mock_ollama, synthetic_evidence

from ultron_next import ollama_transport as ollama
from ultron_next import response_reliability as reliability
from ultron_next import screen_compare, screen_help, screen_vision as vision
from ultron_next.gateway import Gateway, ProviderError


class TrackingStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.read_chunks = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read_chunks += 1
            yield chunk

    async def aclose(self):
        self.closed = True


class Recorder(httpx.MockTransport):
    def __init__(self, handler):
        super().__init__(handler)
        self.closed = 0

    async def aclose(self):
        self.closed += 1
        await super().aclose()


class ResponseReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(synthetic_evidence())
        self.calls = []
        self.cfg = SimpleNamespace(
            owner="Example", ollama_model="qwen3.5:9b",
            cloud=True, gemini_model="demo", gemini_key="synthetic",
        )
        self.rows = [{"text": "first"}, {"text": "second"}]

    def gateway(self, handler):
        return Gateway(self.cfg, mock_ollama(handler, vision=True))

    async def test_duplicate_keys_and_non_finite_json_rejected_everywhere(self):
        bad_envelopes = [
            b'{"done":true,"done":false,"message":{"content":"ok"}}',
            b'{"done":true,"message":{"content":"ok","score":NaN}}',
            b'{"done":true,"message":{"content":"ok","score":Infinity}}',
            b"{bad",
        ]
        for raw in bad_envelopes:
            with self.subTest(raw=raw):
                gw = self.gateway(lambda req: httpx.Response(200, content=raw))
                with self.assertRaises(ProviderError):
                    await gw.ask("ollama", "example")

        # Duplicate keys inside nested structured JSON string payloads.
        dup_plan = '{"steps":[],"steps":[]}'
        gw = self.gateway(lambda req: httpx.Response(
            200, json={"done": True, "message": {"content": dup_plan}}
        ))
        with self.assertRaises(ProviderError):
            await gw.interpret("example")

        dup_matches = '{"matches":[0],"matches":[]}'
        gw = self.gateway(lambda req: httpx.Response(
            200, json={"done": True, "message": {"content": dup_matches}}
        ))
        self.assertEqual(await gw.related("example", self.rows), [])

        # Gemini duplicate keys.
        gw = self.gateway(lambda req: httpx.Response(
            200, content=b'{"candidates":[{"finishReason":"STOP","content":{"parts":[{"text":"a","text":"b"}]}}]}'
        ))
        with self.assertRaises(ProviderError):
            await gw.ask("gemini", "example")

        # Screen compare & help renderers reject duplicate keys directly.
        with self.assertRaises(ValueError):
            screen_compare.render(
                '{"current":"a","status":"similar","difference":"b","check":"c","status":"changed"}',
                "prev",
            )
        with self.assertRaises(ValueError):
            screen_help.render(
                '{"readable":true,"topic":"General","visible":"a","explanation":"b","steps":["c"],"check":"d","topic":"Code"}',
                screen_help.AUTO,
            )

    async def test_oversized_content_length_rejected_without_reading_body(self):
        stream = TrackingStream([b'{"done":true,"message":{"content":"ok"}}'])

        def handler(req):
            self.calls.append(req)
            return httpx.Response(
                200,
                headers={"Content-Length": str(reliability.LIMITS["conversation"] + 1)},
                stream=stream,
            )

        gw = self.gateway(handler)
        with self.assertRaises(ProviderError):
            await gw.ask("ollama", "example")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(stream.read_chunks, 0)
        self.assertTrue(stream.closed)

    async def test_oversized_chunked_stream_aborted_early_and_closed(self):
        limit = reliability.LIMITS["memory"]
        chunk = b"x" * (limit // 2 + 1)
        stream = TrackingStream([chunk, chunk, chunk, chunk])
        mock = Recorder(metadata_handler(lambda req: httpx.Response(200, stream=stream)))
        gw = Gateway(self.cfg, mock)
        self.assertEqual(await gw.related("example", self.rows), [])
        self.assertLessEqual(stream.read_chunks, 2)
        self.assertTrue(stream.closed)
        self.assertEqual(mock.closed, 1)

    async def test_endpoint_specific_size_limits_against_fixtures(self):
        # Verify exact boundary for each endpoint limit.
        async with ollama.session(timeout=5, transport=Recorder(lambda req: httpx.Response(
            200, content=b'{"cloud":{"disabled":true,"pad":"' + b"a" * (reliability.LIMITS["status"] - 36) + b'"}}'
        ))) as local:
            raw = await local.metadata("status")
            self.assertEqual(len(raw), reliability.LIMITS["status"])

        async with ollama.session(timeout=5, transport=Recorder(lambda req: httpx.Response(
            200, content=b"a" * (reliability.LIMITS["status"] + 1)
        ))) as local:
            with self.assertRaises(ValueError):
                await local.metadata("status")

        # Planning boundary: at limit passes, limit + 1 fails.
        prefix = b'{"done":true,"message":{"content":"{\\"steps\\":[]}"},"pad":"'
        suffix = b'"}'
        pad_at_limit = b"a" * (reliability.LIMITS["planning"] - len(prefix) - len(suffix))
        gw_ok = self.gateway(lambda req: httpx.Response(200, content=prefix + pad_at_limit + suffix))
        self.assertEqual((await gw_ok.interpret("example")).steps, [])

        gw_over = self.gateway(lambda req: httpx.Response(200, content=prefix + pad_at_limit + b"aa" + suffix))
        with self.assertRaises(ProviderError):
            await gw_over.interpret("example")

        # Gemini boundary: at limit passes, limit + 1 fails.
        g_prefix = b'{"candidates":[{"finishReason":"STOP","content":{"parts":[{"text":"ok"}]}}],"pad":"'
        g_pad = b"a" * (reliability.LIMITS["gemini"] - len(g_prefix) - len(suffix))
        gw_g_ok = self.gateway(lambda req: httpx.Response(200, content=g_prefix + g_pad + suffix))
        self.assertEqual(await gw_g_ok.ask("gemini", "example"), "ok")

        gw_g_over = self.gateway(lambda req: httpx.Response(200, content=g_prefix + g_pad + b"aa" + suffix))
        with self.assertRaises(ProviderError):
            await gw_g_over.ask("gemini", "example")

    async def test_ollama_completion_and_truncation_rules(self):
        # Plain-text truncated response is usable and clearly warned.
        gw = self.gateway(lambda req: httpx.Response(200, json={
            "done": True, "done_reason": "length", "message": {"content": "Partial answer"},
        }))
        reply = await gw.ask("ollama", "example")
        self.assertEqual(reply, f"Partial answer\n{reliability.TRUNCATION_WARNING}")

        # Structured outputs reject done_reason == "length" and unexpected done_reason.
        for reason in ("length", "error", "unload"):
            gw_bad = self.gateway(lambda req: httpx.Response(200, json={
                "done": True, "done_reason": reason, "message": {"content": '{"steps":[]}'},
            }))
            with self.assertRaises(ProviderError):
                await gw_bad.interpret("example")

        # Unexpected done_reason also rejected for plain-text.
        gw_err = self.gateway(lambda req: httpx.Response(200, json={
            "done": True, "done_reason": "error", "message": {"content": "Partial"},
        }))
        with self.assertRaises(ProviderError):
            await gw_err.ask("ollama", "example")

        # Tool calls rejected in gateway plain-text.
        gw_tools = self.gateway(lambda req: httpx.Response(200, json={
            "done": True, "message": {"content": "ok", "tool_calls": [{"name": "x"}]},
        }))
        with self.assertRaises(ProviderError):
            await gw_tools.ask("ollama", "example")

    async def test_gemini_completion_and_truncation_rules(self):
        # MAX_TOKENS returns usable text with clear truncation warning.
        gw_trunc = self.gateway(lambda req: httpx.Response(200, json={
            "candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "Half reply"}]}}],
        }))
        self.assertEqual(
            await gw_trunc.ask("gemini", "example"),
            f"Half reply\n{reliability.TRUNCATION_WARNING}",
        )

        # Missing or non-STOP/non-MAX_TOKENS finishReason, blocked prompt, or functionCall rejected.
        bad_payloads = [
            {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
            {"candidates": [{"finishReason": "SAFETY", "content": {"parts": [{"text": "ok"}]}}]},
            {"candidates": [{"finishReason": "RECITATION", "content": {"parts": [{"text": "ok"}]}}]},
            {"promptFeedback": {"blockReason": "SAFETY"}, "candidates": []},
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"functionCall": {"name": "x"}}]}}]},
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"thought": True, "text": "only"}]}}]},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                self.calls.clear()
                def handler(req):
                    self.calls.append(req)
                    return httpx.Response(200, json=payload)
                gw = self.gateway(handler)
                with self.assertRaises(ProviderError):
                    await gw.ask("gemini", "example")
                self.assertEqual(len(self.calls), 1)  # No automatic retries or fallback.

    async def test_vision_quick_answer_truncation_and_auth_preserved(self):
        # Unapproved preview still never calls model.
        unapproved = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Just read this")
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(unapproved, mock_ollama(lambda req: httpx.Response(200), vision=True))

        # Approved Quick answer warns when truncated.
        preview = vision.Preview(b"\x89PNG\r\n\x1a\nsynthetic", "Just read this")
        self.assertTrue(preview.approve())
        mock = Recorder(metadata_handler(lambda req: httpx.Response(
            200,
            json={"capabilities": ["completion", "vision"]} if req.url.path == "/api/show" else {
                "done": True, "done_reason": "length", "message": {"content": "Visible line"},
            },
        ), vision=True))
        result = await vision.analyze(preview, mock)
        self.assertEqual(result, f"Visible line\n{reliability.TRUNCATION_WARNING}")
        self.assertEqual(mock.closed, 1)
        self.assertIsNone(preview.image)

    async def test_stream_deadline_and_cancellation_cleanup(self):
        class HangingStream(httpx.AsyncByteStream):
            def __init__(self):
                self.closed = False

            async def __aiter__(self):
                yield b'{"done":true'
                await asyncio.Event().wait()

            async def aclose(self):
                self.closed = True

        stream = HangingStream()
        mock = Recorder(metadata_handler(lambda req: httpx.Response(200, stream=stream)))
        with self.assertRaises(asyncio.TimeoutError):
            async with ollama.session(timeout=5, transport=mock) as local:
                await local.chat({"model": "qwen3.5:9b"}, operation="memory", post_timeout=0.05)
        self.assertTrue(stream.closed)
        self.assertEqual(mock.closed, 1)

    async def test_compression_rejected_before_reading_and_identity_requested(self):
        for encoding in ("gzip", "br", "deflate", "zstd"):
            with self.subTest(encoding=encoding):
                stream = TrackingStream([b"\x1f\x8b\x08\x00"])
                seen_headers = []

                def handler(req):
                    seen_headers.append(dict(req.headers))
                    return httpx.Response(200, headers={"Content-Encoding": encoding}, stream=stream)

                gw = self.gateway(handler)
                with self.assertRaises(ProviderError):
                    await gw.ask("ollama", "example")
                self.assertEqual(seen_headers[-1].get("accept-encoding"), "identity")
                self.assertEqual(stream.read_chunks, 0)
                self.assertTrue(stream.closed)

                with self.assertRaises(ProviderError):
                    await gw.ask("gemini", "example")
                self.assertEqual(seen_headers[-1].get("accept-encoding"), "identity")
                self.assertEqual(stream.read_chunks, 0)

        # Explicit identity encoding is allowed.
        gw_ok = self.gateway(lambda req: httpx.Response(
            200, headers={"Content-Encoding": "identity"},
            json={"done": True, "message": {"content": "ok"}},
        ))
        self.assertEqual(await gw_ok.ask("ollama", "example"), "ok")

    async def test_invalid_content_length_rejected_before_reading(self):
        for bad_headers in (
            [("Content-Length", "abc")],
            [("Content-Length", "-1")],
            [("Content-Length", "10"), ("Content-Length", "20")],
        ):
            with self.subTest(headers=bad_headers):
                stream = TrackingStream([b'{"done":true,"message":{"content":"ok"}}'])
                gw = self.gateway(lambda req: httpx.Response(200, headers=bad_headers, stream=stream))
                with self.assertRaises(ProviderError):
                    await gw.ask("ollama", "example")
                self.assertEqual(stream.read_chunks, 0)
                self.assertTrue(stream.closed)

    async def test_slow_trickle_deadline_and_caller_cancellation_cleanup(self):
        class TrickleStream(httpx.AsyncByteStream):
            def __init__(self):
                self.closed = False
                self.started = asyncio.Event()

            async def __aiter__(self):
                yield b'{"done":'
                self.started.set()
                while True:
                    await asyncio.sleep(0.02)
                    yield b" "

            async def aclose(self):
                self.closed = True

        # Slow trickle hits post_timeout even though bytes keep arriving.
        trickle = TrickleStream()
        mock = Recorder(metadata_handler(lambda req: httpx.Response(200, stream=trickle)))
        with self.assertRaises(asyncio.TimeoutError):
            async with ollama.session(timeout=5, transport=mock) as local:
                await local.chat({"model": "qwen3.5:9b"}, operation="memory", post_timeout=0.06)
        self.assertTrue(trickle.closed)
        self.assertEqual(mock.closed, 1)

        # Caller cancellation during streaming closes both stream and client.
        cancel_stream = TrickleStream()
        cancel_mock = Recorder(metadata_handler(lambda req: httpx.Response(200, stream=cancel_stream)))

        async def run_chat():
            async with ollama.session(timeout=5, transport=cancel_mock) as local:
                await local.chat({"model": "qwen3.5:9b"}, operation="conversation")

        task = asyncio.create_task(run_chat())
        await asyncio.wait_for(cancel_stream.started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cancel_stream.closed)
        self.assertEqual(cancel_mock.closed, 1)
