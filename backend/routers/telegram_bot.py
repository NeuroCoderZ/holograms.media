import logging
import os
import secrets
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, Header, HTTPException, Request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/telegram", tags=["Telegram Bot"])

WEBAPP_URL = os.getenv("TELEGRAM_WEBAPP_URL", "https://holograms.media").strip()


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


def _welcome_payload(chat_id: int) -> Dict[str, Any]:
    nl = chr(10)
    return {
        "chat_id": chat_id,
        "text": f"Holograms.media — пространственный XR-синтезатор и визуализация звука.{nl}{nl}Нажмите кнопку ниже, чтобы открыть Mini App:",
        "reply_markup": {
            "inline_keyboard": [
                [
                    {
                        "text": "Открыть Holograms.media",
                        "web_app": {"url": WEBAPP_URL},
                    }
                ]
            ]
        },
    }


@router.post("/webhook")
async def telegram_webhook(
    request: Request,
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

    message = update.get("message") or update.get("edited_message")
    if isinstance(message, dict):
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip()
        if chat_id and text:
            try:
                await _tg_call("sendMessage", _welcome_payload(int(chat_id)))
            except Exception as e:
                logger.warning(f"Telegram sendMessage failed: {e}")

    return {"ok": True}


@router.get("/status")
async def telegram_bot_status():
    token = _get_bot_token()
    return {
        "configured": bool(token and token != "__NONE__"),
        "secret_enabled": bool(_get_webhook_secret()),
        "webapp_url": WEBAPP_URL,
    }
