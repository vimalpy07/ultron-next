"""Synthetic runtime evidence and HTTP metadata for guarded automated tests."""
import isolated_test_env
from contextlib import contextmanager
import hashlib
import inspect
import json
from unittest.mock import patch

import httpx

from ultron_next import inference_privacy as p, ollama_privacy as privacy, ollama_transport
from ultron_next.ollama_runtime import Enrollment


ROOT = isolated_test_env.ROOT / "synthetic-model-store"
NAMES = ("test:local", "qwen3.5:9b", "qwen3.5:4b", "other:small")
MODELS = tuple(p.ModelId(name, hashlib.sha256(name.encode()).hexdigest()) for name in NAMES)
EXECUTABLE = "a" * 64
RUNTIME = p.RuntimeId(100, 1000, EXECUTABLE)
TRUST = p.TrustRecord(EXECUTABLE, MODELS)
ENROLLMENT = Enrollment(RUNTIME, TRUST, "c" * 64, ROOT)


def artifacts(root, model, weight, cached, stop):
    return model.digest, (privacy.monotonic_ns() + privacy.CACHE_LIFETIME_NS, {})


@contextmanager
def synthetic_evidence():
    with (patch.object(privacy, "inspect_enrollment", return_value=ENROLLMENT),
          patch.object(privacy, "_artifacts", side_effect=artifacts),
          patch.object(ollama_transport, "GATE", privacy.PrivacyGate())):
        yield


def metadata_handler(handler, *, vision=False):
    async def respond(req):
        path = req.url.path
        if path == "/api/status":
            return httpx.Response(200, json={"cloud": {"disabled": True}})
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [
                {"name": m.name, "digest": m.digest} for m in MODELS]})
        if path == "/api/show":
            name = json.loads(req.content)["model"]
            data = {"capabilities": ["completion"]}
            if vision and name == "qwen3.5:4b":
                result = handler(req)
                if inspect.isawaitable(result):
                    result = await result
                if result.status_code != 200:
                    return result
                data = json.loads(result.content)
            data.setdefault("modelfile", f"FROM {ROOT / 'blobs' / ('sha256-' + 'd' * 64)}")
            return httpx.Response(200, json=data)
        result = handler(req)
        return await result if inspect.isawaitable(result) else result
    return respond


def mock_ollama(handler, *, vision=False):
    return httpx.MockTransport(metadata_handler(handler, vision=vision))
