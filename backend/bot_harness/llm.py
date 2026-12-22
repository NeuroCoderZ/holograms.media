"""Единственная модель бота: deepseek/deepseek-v4.1-flash-1214 через Polza.ai."""

from __future__ import annotations

import asyncio
import os
from typing import Any, Dict, List

import httpx

MODEL = "deepseek/deepseek-v4.1-flash-1214"
POLZA_URL = "https://api.polza.ai/v1/chat/completions"
TIMEOUT_SECONDS = 25.0
MAX_RETRIES = 2


class LLMError(RuntimeError):
    pass


def _api_key() -> str:
    return (os.getenv("POLZA_API_KEY") or os.getenv("POLZA_AI_API_KEY") or "").strip()


def build_payload(messages: List[Dict[str, str]], max_tokens: int = 1200) -> Dict[str, Any]:
    return {
        "model": MODEL,
        "messages": messages,
        "temperature": 0.4,
        "max_tokens": int(max_tokens),
    }


async def chat(messages: List[Dict[str, str]], max_tokens: int = 1200) -> str:
    key = _api_key()
    if not key:
        raise LLMError("POLZA_API_KEY не задан")
    payload = build_payload(messages, max_tokens=max_tokens)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    last_err = "неизвестная ошибка"
    for attempt in range(MAX_RETRIES + 1):
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
                resp = await client.post(POLZA_URL, json=payload, headers=headers)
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
            last_err = type(exc).__name__
            if attempt < MAX_RETRIES:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
        except Exception as exc:
            raise LLMError(f"Сбой ответа Polza: {type(exc).__name__}") from exc
    raise LLMError(f"Polza недоступен после повторов: {last_err}")
