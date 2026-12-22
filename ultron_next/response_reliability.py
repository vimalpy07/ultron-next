"""Bounded HTTP downloads, strict JSON decoding and completion validation."""
import asyncio

from .inference_privacy import strict_json


TRUNCATION_WARNING = "The answer was cut short."

LIMITS = {
    "status": 16 * 1024,
    "tags": 1024 * 1024,
    "show": 2 * 1024 * 1024,
    "planning": 128 * 1024,
    "memory": 64 * 1024,
    "conversation": 256 * 1024,
    "vision": 256 * 1024,
    "gemini": 256 * 1024,
    "chat": 256 * 1024,
}


def _check_headers(response, max_bytes):
    encoding = response.headers.get("content-encoding")
    if encoding is not None and encoding.strip().lower() not in ("", "identity"):
        raise ValueError("Compressed response rejected")
    lengths = response.headers.get_list("content-length")
    if len(lengths) > 1:
        raise ValueError("Invalid Content-Length")
    if lengths:
        raw_len = lengths[0].strip()
        if not raw_len.isdigit():
            raise ValueError("Invalid Content-Length")
        if int(raw_len) > max_bytes:
            raise ValueError("Response too large")


async def read_bounded(response, *, max_bytes):
    """Download an HTTP body up to max_bytes without buffering unbounded data."""
    _check_headers(response, max_bytes)
    chunks = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("Response too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def get_bounded_bytes(client, url, *, timeout=None, max_bytes):
    kwargs = {"headers": {"accept-encoding": "identity"}}
    if timeout is not None:
        kwargs["timeout"] = timeout
    async with client.stream("GET", url, **kwargs) as response:
        response.raise_for_status()
        return await read_bounded(response, max_bytes=max_bytes)


async def _stream_post_json(client, url, *, json_body, headers=None, timeout=None, max_bytes):
    merged_headers = {"accept-encoding": "identity"}
    if headers is not None:
        merged_headers.update(headers)
    merged_headers["accept-encoding"] = "identity"
    kwargs = {"headers": merged_headers}
    if timeout is not None:
        kwargs["timeout"] = timeout
    async with client.stream("POST", url, json=json_body, **kwargs) as response:
        response.raise_for_status()
        raw = await read_bounded(response, max_bytes=max_bytes)
    return strict_json(raw)


async def post_bounded_json(client, url, *, json_body, headers=None, timeout=None,
                            max_bytes, post_timeout=None):
    """POST JSON, enforce a response byte limit, and parse with strict_json."""
    pending = _stream_post_json(
        client, url, json_body=json_body, headers=headers,
        timeout=timeout, max_bytes=max_bytes,
    )
    if post_timeout is None:
        return await pending
    return await asyncio.wait_for(pending, post_timeout)


def validate_ollama_text(data, *, max_chars=12000):
    """Validate an Ollama /api/chat envelope and return (content, truncated)."""
    if type(data) is not dict or data.get("done") is not True:
        raise ValueError("Incomplete Ollama response")
    done_reason = data.get("done_reason")
    if done_reason is not None and (type(done_reason) is not str or done_reason not in ("stop", "length")):
        raise ValueError("Unexpected Ollama completion reason")
    message = data.get("message")
    if type(message) is not dict or message.get("tool_calls"):
        raise ValueError("Invalid Ollama message")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip() or len(content) > max_chars:
        raise ValueError("Invalid Ollama content")
    return content, done_reason == "length"


def validate_ollama_structured(data, *, max_chars=12000):
    """Validate an Ollama /api/chat envelope for structured JSON output."""
    content, truncated = validate_ollama_text(data, max_chars=max_chars)
    if truncated:
        raise ValueError("Truncated structured output")
    return content


def validate_gemini_text(data, *, max_chars=12000):
    """Validate a Gemini generateContent payload and return (text, truncated)."""
    if type(data) is not dict:
        raise ValueError("Invalid Gemini response")
    feedback = data.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        raise ValueError("Blocked Gemini response")
    candidates = data.get("candidates")
    if type(candidates) is not list or not candidates or type(candidates[0]) is not dict:
        raise ValueError("Missing Gemini candidate")
    candidate = candidates[0]
    finish_reason = candidate.get("finishReason")
    if type(finish_reason) is not str or finish_reason not in ("STOP", "MAX_TOKENS"):
        raise ValueError("Incomplete Gemini response")
    content = candidate.get("content")
    if type(content) is not dict:
        raise ValueError("Missing Gemini content")
    parts = content.get("parts")
    if type(parts) is not list or not parts:
        raise ValueError("Missing Gemini parts")
    texts = []
    for part in parts:
        if type(part) is not dict or "functionCall" in part or "executableCode" in part:
            raise ValueError("Unsupported Gemini part")
        if part.get("thought"):
            continue
        if "text" in part:
            if type(part["text"]) is not str:
                raise ValueError("Invalid Gemini text part")
            texts.append(part["text"])
    text = "".join(texts).strip()
    if not text or len(text) > max_chars:
        raise ValueError("Empty or oversized Gemini response")
    return text, finish_reason == "MAX_TOKENS"


def with_truncation_warning(text, truncated):
    if not truncated:
        return text
    return f"{text}\n{TRUNCATION_WARNING}"
