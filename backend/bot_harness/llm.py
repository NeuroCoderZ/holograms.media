"""Единственная модель бота: deepseek/deepseek-v4.1-flash-1214 через Polza.ai (sync и SSE-стриминг)."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from typing import Any, Callable, Dict, List, Optional

import httpx

MODEL = "deepseek/deepseek-v4.1-flash-1214"
POLZA_URL = "https://api.polza.ai/v1/chat/completions"
TIMEOUT_SECONDS = 25.0
MAX_RETRIES = 2

DeltaCallback = Callable[[str], Any]


class LLMError(RuntimeError):
    pass


def _api_key() -> str:
    return (os.getenv("POLZA_API_KEY") or os.getenv("POLZA_AI_API_KEY") or "").strip()


def _polza_url() -> str:
    base = (os.getenv("POLZA_BASE_URL") or "").strip().rstrip("/")
    return f"{base}/chat/completions" if base else POLZA_URL


def build_payload(messages: List[Dict[str, Any]], max_tokens: int = 1200, stream: bool = False) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "model": MODEL,
        "messages": messages,
        "temperature": 0.4,
        "max_tokens": int(max_tokens),
    }
    if stream:
        payload["stream"] = True
    return payload


async def chat(messages: List[Dict[str, str]], max_tokens: int = 1200) -> str:
    key = _api_key()
    if not key:
        raise LLMError("POLZA_API_KEY не задан")
    payload = build_payload(messages, max_tokens=max_tokens, stream=False)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    last_err = "неизвестная ошибка"
    for attempt in range(MAX_RETRIES + 1):
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
                resp = await client.post(_polza_url(), json=payload, headers=headers)
            if resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}"
                if attempt < MAX_RETRIES:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                break
            if resp.status_code >= 400:
                raise LLMError(f"Polza отклонил запрос: HTTP {resp.status_code}")
            data = resp.json()
            content = (
                ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            ).strip()
            if not content:
                raise LLMError("Пустой ответ модели")
            return content
        except LLMError:
            raise
        except (httpx.TimeoutException, httpx.NetworkError, httpx.TransportError) as exc:
            last_err = type(exc).name
            if attempt < MAX_RETRIES:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
        except Exception as exc:
            raise LLMError(f"Сбой ответа Polza: {type(exc).name}") from exc
    raise LLMError(f"Polza недоступен после повторов: {last_err}")


async def stream_completion(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    *,
    on_delta: Optional[DeltaCallback] = None,
    max_tokens: int = 1600,
    temperature: float = 0.4,
    timeout_s: float = 60.0,
) -> Dict[str, Any]:
    """Настоящий SSE-стриминг на deepseek/deepseek-v4.1-flash-1214 (Polza.ai без fallback).

    Отдаёт content-дельты через on_delta(accumulated_text) и собирает tool_calls по индексам.
    """
    key = _api_key()
    if not key:
        raise LLMError("POLZA_API_KEY не задан")
    payload = build_payload(messages, max_tokens=max_tokens, stream=True)
    payload["temperature"] = temperature
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    content_parts: List[str] = []
    tc_by_idx: Dict[int, Dict[str, Any]] = {}
    usage: Dict[str, Any] = {}
    actual_model = MODEL

    async with httpx.AsyncClient(timeout=timeout_s) as client:
        async with client.stream("POST", _polza_url(), json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                raise LLMError(f"Polza отклонил SSE-запрос: HTTP {resp.status_code}")
            async for raw_line in resp.aiter_lines():
                line = (raw_line or "").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except Exception:
                    continue
                if chunk.get("model"):
                    actual_model = chunk["model"]
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    content_parts.append(piece)
                    if on_delta is not None:
                        res = on_delta("".join(content_parts))
                        if inspect.isawaitable(res):
                            await res
                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index", 0))
                    slot = tc_by_idx.setdefault(
                        idx,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    if tc.get("type"):
                        slot["type"] = tc["type"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]

    ordered_tcs = [tc_by_idx[i] for i in sorted(tc_by_idx)]
    return {
        "role": "assistant",
        "content": "".join(content_parts),
        "tool_calls": ordered_tcs,
        "model": actual_model,
        "usage": usage,
    }
