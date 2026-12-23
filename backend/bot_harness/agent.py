"""Логика ассистента: SOUL/RULES/skills, tool-loop, dossier, history and notes."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from backend.bot_harness import db, loop, statuses, tools

ALEXANDER_ID = 6702819653
OLGA_ID = 439890851
ALLOWED_IDS = frozenset({ALEXANDER_ID, OLGA_ID})
WEBAPP_URL = "https://holograms.media"
ROOT = Path(__file__).resolve().parents[2]
HARNESS_DIR = Path(__file__).resolve().parent

def _read_md(rel: str) -> str:
    p = HARNESS_DIR / rel
    if p.is_file():
        try:
            return p.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return ""
    return ""


def _build_system_prompt(chat_id: int) -> str:
    parts: List[str] = [
        "Ты — автономный AI-ассистент проекта holograms.media. Отвечай строго по делу, по-русски, "
        "не упоминай сторонние проекты и не выдумывай факты."
    ]
    for rel in ("SOUL.md", "RULES.md", "skills/dossier_and_notes.md"):
        txt = _read_md(rel)
        if txt:
            parts.append(txt)
    if int(chat_id) == ALEXANDER_ID:
        txt = _read_md("skills/repo_engineering.md")
        if txt:
            parts.append(txt)
        parts.append(
            "Собеседник — Александр (6702819653). Стиль: инженерный, сухой, конкретный (сначала факт, "
            "затем 2-3 ключевых детали). Используй доступные инструменты вместо догадок."
        )
    else:
        parts.append(
            "Собеседник — Ольга Александровна Варинова (439890851). Обращайся строго «Ольга Александровна» и на «вы». "
            "Она слышащая, CODA (бимодальный билингв), переводчик русского жестового языка, преподаватель НГТУ. "
            "Говори простым человеческим языком, без технического и машинного жаргона. "
            "Тебе доступен исключительно гуманитарный контур знаний (domain='humanitarian', scopes=('olga','shared')). "
            "Никогда не обсуждай внутренний код, файлы репозитория или серверную архитектуру. "
            "Если сообщение содержит осмысленное пожелание, вопрос или идею для Александра, вызови save_note "
            "и тепло подтверди передачу Александру."
        )
    return (chr(10) * 2).join(parts)


def _welcome_payload(chat_id: int) -> Dict[str, Any]:
    return {
        "text": (
            "Здравствуйте! Это ассистент Holograms.media — пространственного "
            "XR-синтезатора и визуализации звука." + chr(10) * 2 +
            "Нажмите кнопку ниже, чтобы открыть Mini App."
        ),
        "reply_markup": {
            "inline_keyboard": [[{"text": "Открыть Holograms.media", "web_app": {"url": WEBAPP_URL}}]]
        },
    }


def _project_overview() -> str:
    parts: List[str] = []
    readme = ROOT / "README.md"
    if readme.is_file():
        try:
            head = [ln.strip() for ln in readme.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()][:10]
            if head:
                parts.append("README:" + chr(10) + chr(10).join(head)[:800])
        except OSError:
            pass
    progress = ROOT / "PROGRESS.md"
    if progress.is_file():
        try:
            lines = progress.read_text(encoding="utf-8", errors="ignore").splitlines()
            entries = [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")][:3]
            if entries:
                parts.append("Свежие записи PROGRESS:" + chr(10) + chr(10).join(entries)[:1000])
        except OSError:
            pass
    return (chr(10) * 2).join(parts)


def _dossier_context(query: str, for_olga: bool) -> str:
    parts: List[str] = []
    if for_olga:
        person = db.get_person()
        if person:
            parts.append(
                "Досье: {full_name}; {org}; {coda}".format(
                    full_name=person.get("full_name", ""),
                    org=person.get("org", ""),
                    coda=person.get("coda", ""),
                )
            )
    hits = db.search_dossier(query, limit=3)
    for hit in hits:
        parts.append(f"[{hit['title']}]" + chr(10) + hit['snippet'])
    return (chr(10) * 2).join(parts)[:2500]


def handle_command(chat_id: int, text: str) -> Optional[Dict[str, Any]]:
    raw = (text or "").strip()
    cmd = raw.split()[0].lower() if raw.startswith("/") else ""
    if cmd == "/start":
        return _welcome_payload(chat_id)
    if cmd == "/reset":
        db.clear_history(chat_id)
        return {"text": "История этого чата очищена."}
    if cmd == "/notes":
        if int(chat_id) != ALEXANDER_ID:
            return {"text": "Эта команда доступна только Александру."}
        notes = db.list_notes(limit=20)
        if not notes:
            return {"text": "Заметок от Ольги Александровны пока нет."}
        lines = [f"#{n['id']} {n['created_at']}: {n['text']}" for n in reversed(notes)]
        return {"text": "Пожелания и вопросы Ольги Александровны:" + chr(10) + chr(10).join(lines)}
    return None


async def answer_with_trace(
    chat_id: int,
    text: str,
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
    status_tree: Optional[statuses.StatusTree] = None,
) -> tuple[str, loop.StepMemory, Optional[Dict[str, Any]]]:
    cid = int(chat_id)
    system = _build_system_prompt(cid)
    context_parts: List[str] = []
    created_note: Optional[Dict[str, Any]] = None
    if cid == OLGA_ID and tools.is_meaningful_note(text):
        note_res = tools.execute_tool(cid, "save_note", {"text": text})
        if note_res.get("saved"):
            created_note = note_res
    dossier = _dossier_context(text, for_olga=cid == OLGA_ID)
    if dossier:
        context_parts.append("Контекст досье:" + chr(10) + dossier)
    if cid == ALEXANDER_ID:
        overview = _project_overview()
        if overview:
            context_parts.append("Обзор проекта:" + chr(10) + overview)
    if context_parts:
        system += (chr(10) * 2) + (chr(10) * 2).join(context_parts)

    history = db.get_history(cid, limit=12)
    messages: List[Dict[str, Any]] = [{"role": "system", "content": system}, *history, {"role": "user", "content": text}]
    db.add_history(cid, "user", text)
    try:
        reply, mem = await loop.run_agent_loop(cid, messages, on_progress=on_progress, status_tree=status_tree)
    except Exception:
        db.add_history(cid, "assistant", "Не удалось получить ответ. Попробуйте позже.")
        raise
    db.add_history(cid, "assistant", reply, meta={"tools": mem.executed_tools} if mem.executed_tools else None)
    return reply, mem, created_note


async def answer(chat_id: int, text: str) -> str:
    reply, _, _ = await answer_with_trace(chat_id, text)
    return reply
