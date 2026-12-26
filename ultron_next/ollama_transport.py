"""Fixed Ollama endpoints. Callers own authorization, payloads and validation."""
import asyncio
from contextlib import asynccontextmanager

import httpx

from .ollama_privacy import GATE
from .response_reliability import LIMITS, get_bounded_bytes, post_bounded_json


BASE_URL = "http://127.0.0.1:11434/api/"


@asynccontextmanager
async def session(*, timeout, transport=None):
    """Keep each client on the calling event loop for one operation."""
    async with httpx.AsyncClient(timeout=timeout, trust_env=False,
                                 follow_redirects=False, transport=transport) as client:
        yield OllamaSession(client, timeout)


class OllamaSession:
    def __init__(self, client, timeout):
        self._client = client
        self._timeout = timeout

    async def metadata(self, route):
        if route not in ("status", "tags"):
            raise ValueError("Unknown Ollama metadata route")
        return await get_bounded_bytes(
            self._client, BASE_URL + route, timeout=5, max_bytes=LIMITS[route],
        )

    async def show(self, model, *, timeout=5):
        return await post_bounded_json(
            self._client, BASE_URL + "show", json_body={"model": model},
            timeout=timeout, max_bytes=LIMITS["show"],
        )

    async def chat(self, body, *, operation, post_timeout=None, before_send=None):
        """Gate every inference, including calls made directly through the transport."""
        async with asyncio.timeout(post_timeout if post_timeout is not None else self._timeout):
            generation = await GATE.authorize(
                self, model=body.get("model"), operation=operation, check=before_send)
            if before_send is not None:
                before_send()
            # Recheck right before dispatch so a concurrent invalidation wins.
            recheck = getattr(GATE, "recheck", None)
            if type(generation) is int and callable(recheck):
                recheck(generation)
            # Memory selection has an additional wall-clock limit on the POST alone.
            return await post_bounded_json(
                self._client, BASE_URL + "chat", json_body=body,
                max_bytes=LIMITS.get(operation, LIMITS["chat"]),
                post_timeout=post_timeout,
            )
