"""Тесты лёгкого AI-ассистента @holograms_media_bot."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.bot_harness import agent, db, llm
from backend.routers import telegram_bot

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def bot_db(tmp_path, monkeypatch):
    target = tmp_path / "olga_varinova.db"
    shutil.copy(ROOT / "data" / "olga_varinova.db", target)
    monkeypatch.setenv("HOLOGRAMS_BOT_DB", str(target))
    db.init_bot_tables()
    return target


def test_fts_and_coda(bot_db):
    hits = db.search_dossier("жестовый язык", limit=3)
    assert hits
    assert any("жест" in (h["snippet"] + h["title"]).lower() for h in hits)
    person = db.get_person()
    assert "слышащая, CODA (бимодальный билингв)" in person["coda"]


def test_whitelist_rejects_without_llm(bot_db, monkeypatch):
    calls = []

    async def fake_tg(method, payload):
        calls.append((method, payload))
        return {"ok": True}

    async def forbidden_llm(*args, **kwargs):
        raise AssertionError("LLM не должен вызываться для постороннего")

    monkeypatch.setattr(telegram_bot, "_tg_call", fake_tg)
    monkeypatch.setattr(llm, "chat", forbidden_llm)
    update = {
        "update_id": 1001,
        "message": {
            "chat": {"id": 999},
            "from": {"id": 999},
            "text": "привет",
        },
    }
    asyncio.run(telegram_bot._process_update(update))
    assert [c[0] for c in calls] == ["sendMessage"]
    assert calls[0][1]["text"] == telegram_bot.REJECT_TEXT


def test_strict_single_model(monkeypatch):
    assert llm.MODEL == "deepseek/deepseek-v4.1-flash-1214"
    assert llm.build_payload([{"role": "user", "content": "x"}])["model"] == llm.MODEL
    monkeypatch.setenv("POLZA_API_KEY", "test-key")
    captured = {}

    class FakeResp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "ответ"}}]}

    class FakeClient:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            return FakeResp()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    out = asyncio.run(llm.chat([{"role": "user", "content": "привет"}]))
    assert out == "ответ"
    assert captured["url"] == "https://api.polza.ai/v1/chat/completions"
    assert captured["json"]["model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert captured["json"]["model"] in {"deepseek/deepseek-v4.1-flash-1214"}


def test_update_id_dedup(bot_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "s3cret")
    processed = []

    async def fake_process(update):
        processed.append(update.get("update_id"))

    monkeypatch.setattr(telegram_bot, "_process_update", fake_process)
    app = FastAPI()
    app.include_router(telegram_bot.router)
    client = TestClient(app)
    update = {
        "update_id": 555,
        "message": {"chat": {"id": agent.ALEXANDER_ID}, "from": {"id": agent.ALEXANDER_ID}, "text": "/start"},
    }
    headers = {"X-Telegram-Bot-Api-Secret-Token": "s3cret"}
    assert client.post("/api/v1/telegram/webhook", json=update, headers=headers).status_code == 200
    assert client.post("/api/v1/telegram/webhook", json=update, headers=headers).status_code == 200
    assert processed == [555]
    assert db.mark_update_seen(555) is False


def test_history_isolation(bot_db):
    db.add_history(agent.ALEXANDER_ID, "user", "вопрос Александра")
    db.add_history(agent.OLGA_ID, "user", "вопрос Ольги Александровны")
    alex = db.get_history(agent.ALEXANDER_ID)
    olga = db.get_history(agent.OLGA_ID)
    assert [m["content"] for m in alex] == ["вопрос Александра"]
    assert [m["content"] for m in olga] == ["вопрос Ольги Александровны"]
    db.clear_history(agent.ALEXANDER_ID)
    assert db.get_history(agent.ALEXANDER_ID) == []
    assert len(db.get_history(agent.OLGA_ID)) == 1


def test_notes_persistence_and_olga_prompt(bot_db, monkeypatch):
    captured = {}

    async def fake_chat(messages, max_tokens=1200):
        captured["messages"] = messages
        return "Передам Александру."

    monkeypatch.setattr(llm, "chat", fake_chat)
    reply = asyncio.run(agent.answer(agent.OLGA_ID, "Передайте Александру просьбу показать крупнее шрифт."))
    assert reply == "Передам Александру."
    notes = db.list_notes()
    assert len(notes) == 1
    assert "крупнее шрифт" in notes[0]["text"]
    system = captured["messages"][0]["content"]
    assert "Ольга Александровна" in system
    assert "слышащая, CODA" in system
    for banned in ("WebGPU", "WebXR", "эмбеддинг", "SQLite"):
        assert banned not in system
    notes_cmd = agent.handle_command(agent.ALEXANDER_ID, "/notes")
    assert "крупнее шрифт" in notes_cmd["text"]
    start = agent.handle_command(agent.OLGA_ID, "/start")
    assert start["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"] == "https://holograms.media"
