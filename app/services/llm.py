# finbot - LLM Service (OpenAI-compatible API: local Ollama qwen behind API-key proxy)

import os
import re
import json
import logging
from collections.abc import AsyncIterator

import httpx

from app.core.config import (
    MODEL_API_KEY,
    PRIMARY_MODEL,
    FALLBACK_MODEL,
    BASE_URL,
    LLM_TEMPERATURE,
)

logger = logging.getLogger(__name__)

BASE = (BASE_URL or "").rstrip("/")
HEADERS = {"Authorization": f"Bearer {MODEL_API_KEY or ''}"}

# Max tokens the model may generate per reply.
MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "2048"))
# Only for thinking models; leave empty for qwen (not sent when empty).
REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "")
# CPU inference: allow slow requests (first call also loads the model).
TIMEOUT = httpx.Timeout(float(os.getenv("LLM_TIMEOUT", "300")), connect=10.0)

_FALLBACK_STATUSES = (404, 429, 502, 503)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def _payload(model: str, prompt: str, stream: bool, system: str | None = None,
             max_tokens: int | None = None, temperature: float | None = None) -> dict:
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens or MAX_TOKENS,
        # Low temperature: answers must stick to the data, not be creative.
        "temperature": LLM_TEMPERATURE if temperature is None else temperature,
        "stream": stream,
    }
    if REASONING_EFFORT:
        body["reasoning_effort"] = REASONING_EFFORT
    return body


def _fallback_for(model: str) -> str | None:
    return FALLBACK_MODEL if FALLBACK_MODEL and FALLBACK_MODEL != model else None


async def check_llm() -> bool:
    if not MODEL_API_KEY:
        return False

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{BASE}/models", headers=HEADERS)
        return response.status_code == 200
    except httpx.HTTPError:
        return False


async def _generate(client: httpx.AsyncClient, model: str, prompt: str, **opts) -> httpx.Response:
    return await client.post(
        f"{BASE}/chat/completions",
        headers=HEADERS,
        json=_payload(model, prompt, stream=False, **opts),
    )


def _extract_text(data: dict) -> str:
    choices = data.get("choices") or []
    if not choices:
        return ""
    choice = choices[0]
    text = (choice.get("message") or {}).get("content") or ""
    text = _THINK_RE.sub("", text).strip()
    if not text and choice.get("finish_reason") == "length":
        raise RuntimeError(
            f"model used all {MAX_TOKENS} tokens before answering; increase LLM_MAX_TOKENS"
        )
    return text


async def ask_llm(prompt: str, system: str | None = None, max_tokens: int | None = None,
                  temperature: float | None = None) -> str:
    model = PRIMARY_MODEL
    opts = {"system": system, "max_tokens": max_tokens, "temperature": temperature}

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await _generate(client, model, prompt, **opts)

            fallback = _fallback_for(model)
            if response.status_code in _FALLBACK_STATUSES and fallback:
                logger.warning(
                    "LLM model '%s' returned HTTP %s, falling back to '%s'",
                    model, response.status_code, fallback,
                )
                model = fallback
                response = await _generate(client, model, prompt, **opts)

            response.raise_for_status()
            return _extract_text(response.json())

    except Exception as exc:
        raise RuntimeError(f"LLM request failed ({model}): {exc}") from exc


async def ask_llm_stream(prompt: str, system: str | None = None, max_tokens: int | None = None,
                         temperature: float | None = None) -> AsyncIterator[str]:
    """Stream text chunks (OpenAI SSE format). Falls back once on availability errors."""
    model = PRIMARY_MODEL
    opts = {"system": system, "max_tokens": max_tokens, "temperature": temperature}

    async def stream_model(client: httpx.AsyncClient, selected_model: str) -> AsyncIterator[str]:
        async with client.stream(
            "POST",
            f"{BASE}/chat/completions",
            headers=HEADERS,
            json=_payload(selected_model, prompt, stream=True, **opts),
        ) as response:
            if response.status_code in _FALLBACK_STATUSES and _fallback_for(selected_model):
                return
            response.raise_for_status()

            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                if not payload:
                    continue
                try:
                    data = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if data.get("error"):
                    raise RuntimeError(data["error"])
                for choice in data.get("choices") or []:
                    # delta.reasoning (thinking) is ignored; only the answer is streamed
                    text = (choice.get("delta") or {}).get("content")
                    if text:
                        yield text

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            emitted = False
            async for chunk in stream_model(client, model):
                emitted = True
                yield chunk

            fallback = _fallback_for(model)
            if not emitted and fallback:
                logger.warning(
                    "LLM streaming model '%s' produced no chunks, falling back to '%s'",
                    model, fallback,
                )
                model = fallback
                async for chunk in stream_model(client, model):
                    yield chunk
    except Exception as exc:
        raise RuntimeError(f"LLM streaming request failed ({model}): {exc}") from exc
