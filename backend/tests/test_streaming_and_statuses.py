"""Тесты SSE stream_completion, StatusTree (6702819653 vs 439890851) и SingleBubbleStream."""

from __future__ import annotations

import asyncio
import json
import httpx
import pytest

from backend.bot_harness import chunker, db, llm, statuses, telegram_ui, tools


@pytest.fixture()
def bot_db(tmp_path, monkeypatch):
    target = tmp_path / "test_isolation.db"
    monkeypatch.setenv("HOLOGRAMS_BOT_DB", str(target))
    db.init_bot_tables()
    return target


def test_status_tree_owner_vs_olga():
    owner = statuses.StatusTree(6702819653, started_at=10.0)
    owner.on_tool("read_file", now=11.0)
    owner.on_composing(now=12.5)
    waiting = owner.render(now=13.0)
    assert "Разбираю запрос" in waiting
    assert "Читаю код" in waiting
    assert "Формулирую ответ" in waiting
    assert "├─" in waiting or "└─" in waiting

    final_owner = owner.render(now=13.5, streaming_text="Готово.")
    assert "Читаю код" in final_owner
    assert "✓" in final_owner
    assert final_owner.endswith("Готово.")

    olga = statuses.StatusTree(439890851, started_at=10.0)
    olga.on_tool("read_file", now=11.0)
    olga_wait = olga.render(now=12.0)
    assert "Ищу в материалах" in olga_wait
    assert "код" not in olga_wait.lower()
    assert "├─" not in olga_wait and "└─" not in olga_wait
    assert olga.render(now=12.5, streaming_text="Рада помочь.") == "Рада помочь."


def test_sse_stream_completion_deltas_and_tool_calls(monkeypatch):
    monkeypatch.setenv("POLZA_API_KEY", "test-key")
    sse_lines = [
        'data: {"model":"deepseek/deepseek-v4.1-flash-1214","choices":[{"delta":{"content":"При"}}]}',
        'data: {"choices":[{"delta":{"content":"вет!"}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"search_","arguments":"{\\"q\\":"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"РЖЯ\\"}"}}]}}]}',
        'data: [DONE]',
    ]
    raw_body = ("\n".join(sse_lines) + "\n").encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        assert body["model"] == llm.MODEL
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=raw_body)

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    class FakeClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    deltas = []

    res = asyncio.run(
        llm.stream_completion(
            [{"role": "user", "content": "тест"}],
            on_delta=lambda acc: deltas.append(acc),
        )
    )
    assert deltas == ["При", "Привет!"]
    assert res["content"] == "Привет!"
    assert res["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "search_", "arguments": '{"q":"РЖЯ"}'}}
    ]


def test_single_bubble_stream_throttled_and_no_draft(monkeypatch):
    calls = []
    logged = []
    next_id = {"v": 100}

    async def fake_tg(method, payload):
        calls.append((method, dict(payload)))
        if method == "sendMessage":
            next_id["v"] += 1
            return {"ok": True, "result": {"message_id": next_id["v"]}}
        return {"ok": True, "result": {"message_id": payload.get("message_id")}}

    monkeypatch.setattr(db, "record_outbound_log", lambda **kw: logged.append(kw))

    async def scenario():
        s = telegram_ui.SingleBubbleStream(6702819653, fake_tg, edit_interval=10.0)
        await s.update("шаг 1")
        await s.update("шаг 2")  # троттлится
        await s.update("шаг 3", force=True)
        ids = await s.finalize("turn_1", "А" * 4100)
        return ids

    ids = asyncio.run(scenario())
    methods = [m for m, _ in calls]
    assert "sendMessageDraft" not in methods
    assert methods == ["sendMessage", "editMessageText", "editMessageText", "sendMessage"]
    assert len(ids) == 2
    assert len(logged) == 1 and logged [0]["chunks_count"] == 2


def test_domain_sql_isolation_olga_vs_owner(bot_db):
    chunker.index_text(
        "doc",
        "docs/secret_ops.md",
        "Серверный секрет",
        "УникальныйТокенТехническийКонтур991",
        domain="technical",
        scope="owner",
    )
    chunker.index_text(
        "doc",
        "docs/olga_notes.md",
        "Заметка Ольги",
        "УникальныйТокенГуманитарныйКонтур772",
        domain="humanitarian",
        scope="olga",
    )
    olga_res = tools.execute_tool(439890851, "search_knowledge", {"query": "УникальныйТокенТехническийКонтур991", "limit": 5})
    assert olga_res["ok"] is True and not olga_res["results"]
    olga_allowed = tools.execute_tool(439890851, "search_knowledge", {"query": "УникальныйТокенГуманитарныйКонтур772", "limit": 5})
    assert olga_allowed["ok"] is True and len(olga_allowed["results"]) >= 1
    assert all(h["domain"] == "humanitarian" and h["scope"] in {"olga", "shared"} for h in olga_allowed["results"])

    owner_tech = tools.execute_tool(6702819653, "search_knowledge", {"query": "УникальныйТокенТехническийКонтур991", "limit": 5})
    owner_hum = tools.execute_tool(6702819653, "search_knowledge", {"query": "УникальныйТокенГуманитарныйКонтур772", "limit": 5})
    assert owner_tech["ok"] is True and len(owner_tech["results"]) >= 1
    assert owner_hum["ok"] is True and len(owner_hum["results"]) >= 1
