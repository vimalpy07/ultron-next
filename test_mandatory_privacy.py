"""The mandatory transport gate with mock HTTP and explicit runtime evidence."""
import isolated_test_env
import asyncio
from dataclasses import replace
import json
from subprocess import TimeoutExpired
from threading import Event
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

import test_model_integrity as integrity_fixtures
from privacy_test_fixtures import ENROLLMENT, MODELS, ROOT, synthetic_evidence
from ultron_next import ollama_privacy as privacy, ollama_transport as transport
from ultron_next import screen_vision as vision
from ultron_next.gateway import Gateway, ProviderError
from ultron_next.inference_privacy import ModelId


class GateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(synthetic_evidence())
        self.calls = []
        self.cloud = [True, True]
        self.digest = None
        self.show = {"capabilities": ["completion", "vision"],
                     "modelfile": f"FROM {ROOT / 'blobs' / ('sha256-' + 'd' * 64)}"}
        self.on_show = lambda: None
        self.on_status = lambda: None
        self.reply = "Local answer"
        cfg = SimpleNamespace(ollama_model="qwen3.5:9b", owner="Example",
                              cloud=True, gemini_model="demo", gemini_key="synthetic")
        self.http = httpx.MockTransport(self.handle)
        self.gateway = Gateway(cfg, self.http)

    def handle(self, req):
        self.calls.append(req)
        if req.url.path == "/api/status":
            value = self.cloud.pop(0) if len(self.cloud) > 1 else self.cloud[0]
            self.on_status()
            return httpx.Response(200, json={"cloud": {"disabled": value}})
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": item.name, "digest": self.digest or item.digest} for item in MODELS]})
        if req.url.path == "/api/show":
            self.on_show()
            return httpx.Response(200, json=self.show)
        if req.url.path == "/api/chat" and req.url.host == "127.0.0.1":
            return httpx.Response(200, json={"done": True, "message": {"content": self.reply}})
        raise AssertionError("Unexpected provider request")

    def no_payload(self):
        for req in self.calls:
            self.assertEqual(req.url.host, "127.0.0.1")
            self.assertIn(req.url.path, ("/api/tags", "/api/status", "/api/show"))
            if req.method == "POST":
                self.assertEqual(set(json.loads(req.content)), {"model"})
            else:
                self.assertEqual(req.content, b"")

    def preview(self):
        item = vision.Preview(b"\x89PNG\r\n\x1a\nSynthetic", "Explain this error")
        self.assertTrue(item.approve())
        return item

    async def test_cloud_denial_for_all_callers(self):
        self.cloud = [False]
        with self.assertRaises(ProviderError):
            await self.gateway.ask("ollama", "Synthetic prompt")
        with self.assertRaises(ProviderError):
            await self.gateway.interpret("Synthetic plan")
        self.assertEqual(await self.gateway.related("Synthetic question", [{"text": "Synthetic note"}]), [])
        preview = self.preview()
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(preview, self.http)
        comparison = vision.Comparison(b"\x89PNG\r\n\x1a\nSynthetic", "Check again",
                                       {"scope":"personal", "expires":monotonic()+60, "first":"prior"})
        self.assertTrue(comparison.approve())
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(comparison, self.http)
        follow = vision.FollowUp("personal", monotonic()+60, "Prior context", "Why?")
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(follow, self.http)
        self.assertTrue(self.calls)
        self.assertTrue(all(req.url.path == "/api/status" for req in self.calls))
        self.assertIsNone(preview.image)
        self.assertIsNone(comparison.image)
        self.assertEqual(follow.context, "")
        self.no_payload()

    async def test_status_rechecked_after_artifacts(self):
        for value in (False, "true", None):
            self.cloud = [True, value]
            with self.assertRaises(ProviderError):
                await self.gateway.ask("ollama", "Synthetic prompt")
        self.assertIn("/api/show", [req.url.path for req in self.calls])
        self.no_payload()

    async def test_model_changed_after_artifact_check(self):
        self.on_show = lambda: setattr(self, "digest", "f" * 64)
        with self.assertRaises(ProviderError):
            await self.gateway.ask("ollama", "Synthetic prompt")
        self.no_payload()

    async def test_listener_or_trust_changed(self):
        for changed in (replace(ENROLLMENT, runtime=replace(ENROLLMENT.runtime, started_ns=1001)),
                        replace(ENROLLMENT, trust_digest="b" * 64)):
            with patch.object(privacy, "inspect_enrollment", side_effect=[ENROLLMENT, changed]):
                with self.assertRaises(ProviderError):
                    await self.gateway.ask("ollama", "Synthetic prompt")
        self.no_payload()

    async def test_inaccessible_trust_and_unapproved_model(self):
        with patch.object(privacy, "inspect_enrollment", side_effect=PermissionError("private path")):
            with self.assertRaisesRegex(ProviderError, "^No usable model response"):
                await self.gateway.ask("ollama", "Synthetic prompt")
        self.gateway.cfg.ollama_model = "other:cloud"
        with self.assertRaises(ProviderError):
            await self.gateway.ask("ollama", "Synthetic prompt")
        self.assertFalse(self.calls)

    async def test_windows_inspection_timeout_is_sanitized(self):
        with patch.object(privacy, "inspect_enrollment", side_effect=TimeoutExpired("private detail", 8)):
            with self.assertRaisesRegex(ProviderError, "^No usable model response[.]$"):
                await self.gateway.ask("ollama", "Synthetic prompt")
        self.assertFalse(self.calls)

    async def test_ambiguous_or_remote_metadata(self):
        original = self.show.copy()
        for change in ({"remote_host":"example.invalid"}, {"remote_model":"remote"}, {"remote_model":False},
                       {"capabilities":["vision"]}, {"modelfile":"FROM qwen3.5:9b"}):
            self.show = {**original, **change}
            with self.assertRaises(ProviderError):
                await self.gateway.ask("ollama", "Synthetic prompt")
        self.no_payload()

    async def test_screen_expires_during_metadata(self):
        item = self.preview()
        self.on_show = lambda: setattr(item, "expires", monotonic()-1)
        with self.assertRaises(vision.ScreenError):
            await vision.analyze(item, self.http)
        self.no_payload()

    async def test_screen_scope_rechecked_at_dispatch(self):
        change = Event()
        count = 0

        def flip_scope():
            nonlocal count
            count += 1
            if count == 2:
                change.set()

        def check():
            if change.is_set():
                raise vision.ScreenError("Notebook changed.")

        self.on_status = flip_scope
        with self.assertRaisesRegex(vision.ScreenError, "Notebook changed"):
            await vision.analyze(self.preview(), self.http, dispatch_check=check)
        self.assertEqual(count, 2)
        self.no_payload()

    async def test_cancellation_during_hash_discards_result(self):
        started = Event()
        stopped = Event()

        def verify(_root, model, _weight, _cached, stop):
            started.set()
            stop.wait(2)
            stopped.set()
            return model.digest, (privacy.monotonic_ns()+privacy.CACHE_LIFETIME_NS, {})

        with patch.object(privacy, "_artifacts", side_effect=verify):
            async with transport.session(timeout=3, transport=self.http) as client:
                task = asyncio.create_task(client.chat(
                    {"model": "qwen3.5:9b", "messages": ["Synthetic"]}, operation="conversation"))
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(await asyncio.to_thread(stopped.wait, 1))
        self.assertFalse(transport.GATE._cache)
        self.no_payload()

    async def test_concurrent_denial_invalidates_in_progress_evidence(self):
        started = Event()
        release = Event()

        def verify(_root, model, _references, _cached, _stop):
            started.set()
            release.wait(2)
            return model.digest, (privacy.monotonic_ns() + privacy.CACHE_LIFETIME_NS, {})

        with patch.object(privacy, "_artifacts", side_effect=verify):
            task = asyncio.create_task(self.gateway.ask("ollama", "Synthetic prompt"))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                self.cloud = [False]
                with self.assertRaises(ProviderError):
                    await self.gateway.ask("ollama", "Concurrent prompt")
                self.cloud = [True]
            finally:
                release.set()
            with self.assertRaises(ProviderError):
                await task
        self.no_payload()

    async def test_valid_requests_still_check_fresh_status_on_cache_hit(self):
        for _ in range(2):
            self.assertEqual(await self.gateway.ask("ollama", "Synthetic prompt"), "Local answer")
        paths = [req.url.path for req in self.calls]
        self.assertEqual(paths, ["/api/status", "/api/tags", "/api/show",
                                 "/api/tags", "/api/status", "/api/chat"] * 2)
        with patch.object(privacy, "_artifacts", side_effect=AssertionError("Cloud-enabled request reached artifact verification")):
            self.cloud = [False]
            with self.assertRaises(ProviderError):
                await self.gateway.ask("ollama", "Synthetic prompt")
        self.assertFalse(transport.GATE._cache)


class CacheTests(unittest.TestCase):
    def setUp(self):
        fixtures = integrity_fixtures.ArtifactTests()
        fixtures.setUp()
        self.addCleanup(fixtures.doCleanups)
        self.fixtures = fixtures
        self.model = ModelId("example:local", fixtures.selected)
        self.manifest = fixtures.root / "manifests/registry.ollama.ai/library/example/local"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_bytes(integrity_fixtures.encode(fixtures.named))

    def verify(self, previous=None, weight=None):
        return privacy._artifacts(self.fixtures.root, self.model,
                                  (weight or self.fixtures.weight_path,), previous, Event())

    def test_unchanged_weight_hash_is_reused_then_expires(self):
        digest, cached = self.verify()
        self.assertEqual(digest, self.model.digest)
        with patch.object(privacy.hashlib, "sha256", wraps=privacy.hashlib.sha256) as sha:
            self.assertEqual(self.verify(cached)[1], cached)
            self.assertFalse(any(not call.args for call in sha.call_args_list))
            self.verify((0, cached[1]))
            self.assertTrue(any(not call.args for call in sha.call_args_list))

    def test_same_size_weight_change_invalidates_and_rejects(self):
        _, cached = self.verify()
        self.fixtures.weight_path.write_bytes(b"x" * self.fixtures.weight["size"])
        with self.assertRaises(privacy.PrivacyDenied):
            self.verify(cached)

    def test_wrong_serving_weight_rejected(self):
        with self.assertRaises(ValueError):
            self.verify(weight=self.fixtures.root / "blobs" / ("sha256-" + "d" * 64))

    def test_projector_and_weight_bind_to_server_references(self):
        f = self.fixtures
        projector = f.put(privacy.model_integrity.PROJECTOR, b"example projector")
        f.named["layers"].insert(0, projector)
        raw = integrity_fixtures.encode(f.named)
        self.manifest.write_bytes(raw)
        model = ModelId(self.model.name, integrity_fixtures.sha(raw))
        projector_path = f.blobs / projector["digest"].replace(":", "-")
        right = (f.weight_path, projector_path)
        metadata = {"modelfile": "\n".join(f"FROM {path}" for path in right)}
        self.assertEqual(privacy._model_references(metadata, f.root), right)
        digest, _ = privacy._artifacts(f.root, model, right, None, Event())
        self.assertEqual(digest, model.digest)
        for wrong in (right[::-1], right[:1]):
            with self.assertRaises(ValueError):
                privacy._artifacts(f.root, model, wrong, None, Event())
