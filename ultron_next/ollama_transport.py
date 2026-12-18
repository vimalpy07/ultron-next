"""Fixed Ollama endpoints. Callers own authorization, payloads and validation."""
import asyncio
from contextlib import asynccontextmanager

import httpx


BASE_URL = "http://127.0.0.1:11434/api/"


@asynccontextmanager
async def session(*, timeout, transport=None):
    """Keep each client on the calling event loop for one operation."""
    async with httpx.AsyncClient(timeout=timeout, trust_env=False,
                                 follow_redirects=False, transport=transport) as client:
        yield OllamaSession(client)


class OllamaSession:
    def __init__(self, client):
        self._client = client

    async def show(self, model, *, timeout=5):
        response = await self._client.post(BASE_URL + "show", json={"model": model}, timeout=timeout)
        response.raise_for_status()
        return response.json()

    async def chat(self, body, *, post_timeout=None):
        pending = self._client.post(BASE_URL + "chat", json=body)
        # Memory selection has an additional wall-clock limit on the POST alone.
        if post_timeout is None:
            response = await pending
        else:
            response = await asyncio.wait_for(pending, post_timeout)
        response.raise_for_status()
        return response.json()
