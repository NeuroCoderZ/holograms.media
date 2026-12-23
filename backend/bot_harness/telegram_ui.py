"""Стриминг ответа в Telegram одним баблом (sendMessage + throttled editMessageText ~1.0с) и outbound_log."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from backend.bot_harness import db

EDIT_INTERVAL_SECONDS = 1.0
MAX_CHUNK_CHARS = 3900

TgCaller = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]


def split_telegram_text(text: str, limit: int = MAX_CHUNK_CHARS) -> List[str]:
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= limit:
        return [clean]
    chunks: List[str] = []
    rest = clean
    while len(rest) > limit:
        cut = rest.rfind(chr(10), 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        chunks.append(rest)
    return chunks


class SingleBubbleStream:
    """Поддерживает одно сообщение-бабл в Telegram с троттлингом editMessageText (~1.0с), без sendMessageDraft."""

    def __init__(
        self,
        chat_id: int,
        tg_call: TgCaller,
        edit_interval: float = EDIT_INTERVAL_SECONDS,
    ) -> None:
        self.chat_id = int(chat_id)
        self.tg_call = tg_call
        self.edit_interval = max(0.0, float(edit_interval))
        self.message_id: Optional[int] = None
        self.last_text: str = ""
        self.last_edit_ts: float = 0.0
        self._lock = asyncio.Lock()

    async def update(self, text: str, force: bool = False) -> Optional[int]:
        preview = (text or "").strip()
        if not preview:
            return self.message_id
        snippet = preview[:MAX_CHUNK_CHARS]
        async with self._lock:
            now = time.monotonic()
            if self.message_id is None:
                resp = await self.tg_call("sendMessage", {"chat_id": self.chat_id, "text": snippet})
                msg = resp.get("result") if isinstance(resp, dict) else None
                if isinstance(msg, dict) and msg.get("message_id") is not None:
                    self.message_id = int(msg["message_id"])
                self.last_text = snippet
                self.last_edit_ts = now
                return self.message_id
            if snippet == self.last_text:
                return self.message_id
            if not force and (now - self.last_edit_ts) < self.edit_interval:
                return self.message_id
            await self.tg_call(
                "editMessageText",
                {
                    "chat_id": self.chat_id,
                    "message_id": self.message_id,
                    "text": snippet,
                },
            )
            self.last_text = snippet
            self.last_edit_ts = now
            return self.message_id

    async def finalize(
        self,
        turn_id: str,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> List[Optional[int]]:
        final_text = (text or "").strip() or "Готово."
        chunks = split_telegram_text(final_text)
        sent_ids: List[Optional[int]] = []
        first = chunks[0]
        async with self._lock:
            if self.message_id is None:
                payload: Dict[str, Any] = {"chat_id": self.chat_id, "text": first}
                if reply_markup:
                    payload["reply_markup"] = reply_markup
                resp = await self.tg_call("sendMessage", payload)
                msg = resp.get("result") if isinstance(resp, dict) else None
                if isinstance(msg, dict) and msg.get("message_id") is not None:
                    self.message_id = int(msg["message_id"])
                self.last_text = first
                self.last_edit_ts = time.monotonic()
            elif first != self.last_text or reply_markup:
                edit_payload: Dict[str, Any] = {
                    "chat_id": self.chat_id,
                    "message_id": self.message_id,
                    "text": first,
                }
                if reply_markup:
                    edit_payload["reply_markup"] = reply_markup
                await self.tg_call("editMessageText", edit_payload)
                self.last_text = first
                self.last_edit_ts = time.monotonic()
            sent_ids.append(self.message_id)

        for extra in chunks[1:]:
            resp = await self.tg_call("sendMessage", {"chat_id": self.chat_id, "text": extra})
            msg = resp.get("result") if isinstance(resp, dict) else None
            extra_id = int(msg["message_id"]) if isinstance(msg, dict) and msg.get("message_id") is not None else None
            sent_ids.append(extra_id)

        db.record_outbound_log(
            turn_id=turn_id,
            chat_id=self.chat_id,
            message_id=sent_ids[0],
            chunks_count=len(chunks),
            text_preview=final_text,
        )
        return sent_ids
