"""Fixed Ollama endpoints. Callers own authorization, payloads and validation."""
import asyncio
from contextlib import asynccontextmanager

import httpx

from .inference_privacy import strict_json
from .ollama_privacy import GATE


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
        response = await self._client.get(BASE_URL + route, timeout=5)
        response.raise_for_status()
        return response.content

    async def show(self, model, *, timeout=5):
        response = await self._client.post(BASE_URL + "show", json={"model": model}, timeout=timeout)
        response.raise_for_status()
        return strict_json(response.content)

    async def chat(self, body, *, operation, post_timeout=None, before_send=None):
        """Gate every inference, including calls made directly through the transport."""
        async with asyncio.timeout(post_timeout if post_timeout is not None else self._timeout):
            await GATE.authorize(self, model=body.get("model"), operation=operation, check=before_send)
            if before_send is not None:
                before_send()
            pending = self._client.post(BASE_URL + "chat", json=body)
            # Memory selection has an additional wall-clock limit on the POST alone.
            if post_timeout is None:
                response = await pending
            else:
                response = await asyncio.wait_for(pending, post_timeout)
            response.raise_for_status()
            return response.json()
