import logging
import os
import secrets
import uuid
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request

from backend.bot_harness import agent, db, statuses, telegram_ui

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/telegram", tags=["Telegram Bot"])

WEBAPP_URL = os.getenv("TELEGRAM_WEBAPP_URL", "https://holograms.media").strip()
REJECT_TEXT = "Извините, этот бот сейчас доступен только приглашённым пользователям."
ERROR_TEXT = "Не удалось получить ответ. Попробуйте позже."


def _get_bot_token() -> str:
    return (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()


def _get_webhook_secret() -> str:
    return (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip()


async def _tg_call(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    token = _get_bot_token()
    if not token or token == "__NONE__":
        raise HTTPException(status_code=503, detail="TELEGRAM_BOT_TOKEN not configured")
    url = f"https://api.telegram.org/bot{token}/{method}"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(url, json=payload)
        return resp.json()


def _split_text(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        chunks.append(rest)
    return chunks


async def _send_message(chat_id: int, text: str, reply_markup: Optional[Dict[str, Any]] = None) -> None:
    for index, chunk in enumerate(_split_text(text)):
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": chunk}
        if index == 0 and reply_markup:
            payload["reply_markup"] = reply_markup
        await _tg_call("sendMessage", payload)


async def _process_update(update: Dict[str, Any]) -> None:
    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        return
    chat_id = (message.get("chat") or {}).get("id")
    user_id = (message.get("from") or {}).get("id") or chat_id
    text = (message.get("text") or "").strip()
    if not chat_id or not text:
        return
    chat_id = int(chat_id)
    user_id = int(user_id)
    if user_id not in agent.ALLOWED_IDS or chat_id != user_id:
        try:
            await _send_message(chat_id, REJECT_TEXT)
        except Exception as exc:
            logger.warning("Telegram reject send failed: %s", exc)
        return
    try:
        await _tg_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    except Exception as exc:
        logger.warning("Telegram sendChatAction failed: %s", exc)
    turn_id = uuid.uuid4().hex[:16]
    stream = telegram_ui.SingleBubbleStream(chat_id, _tg_call)
    try:
        command = agent.handle_command(chat_id, text)
        if command is not None:
            await stream.finalize(turn_id, command["text"], reply_markup=command.get("reply_markup"))
            db.record_turn_trace(turn_id, chat_id, steps=0, tools=[], status="command")
            return
        tree = statuses.StatusTree(chat_id)
        reply, mem, created_note = await agent.answer_with_trace(chat_id, text, on_progress=stream.update, status_tree=tree)
        final_display = tree.render(streaming_text=reply) if tree.owner_mode else reply
        await stream.finalize(turn_id, final_display)
        db.record_turn_trace(turn_id, chat_id, steps=len(mem.executed_tools), tools=mem.executed_tools, status="ok")
        if created_note and chat_id == agent.OLGA_ID:
            preview = str(created_note.get("text") or text).strip()[:280]
            try:
                await _send_message(
                    agent.ALEXANDER_ID,
                    f"Новая заметка #{created_note.get('note_id')} от Ольги Александровны:" + chr(10) + preview,
                )
            except Exception as notify_exc:
                logger.warning("Admin note notify failed: %s", notify_exc)
    except Exception as exc:
        logger.warning("Bot processing failed: %s", exc)
        db.record_turn_trace(turn_id, chat_id, steps=0, tools=[], status="error")
        try:
            await stream.finalize(turn_id, ERROR_TEXT)
        except Exception as send_exc:
            logger.warning("Telegram error send failed: %s", send_exc)


@router.post("/webhook")
async def telegram_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    expected_secret = _get_webhook_secret()
    if expected_secret:
        if not x_telegram_bot_api_secret_token or not secrets.compare_digest(
            x_telegram_bot_api_secret_token, expected_secret
        ):
            raise HTTPException(status_code=403, detail="Invalid webhook secret")

    try:
        update = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(update, dict):
        raise HTTPException(status_code=400, detail="Invalid update")

    update_id = update.get("update_id")
    if isinstance(update_id, int):
        if not db.mark_update_seen(update_id):
            return {"ok": True}

    background_tasks.add_task(_process_update, update)
    return {"ok": True}


@router.get("/status")
async def telegram_bot_status():
    token = _get_bot_token()
    return {
        "configured": bool(token and token != "__NONE__"),
        "secret_enabled": bool(_get_webhook_secret()),
        "webapp_url": WEBAPP_URL,
    }
