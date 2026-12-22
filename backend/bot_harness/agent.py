"""Логика ассистента: команды, контекст досье, история и заметки."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.bot_harness import db, llm

ALEXANDER_ID = 6702819653
OLGA_ID = 439890851
ALLOWED_IDS = frozenset({ALEXANDER_ID, OLGA_ID})
WEBAPP_URL = "https://holograms.media"
ROOT = Path(__file__).resolve().parents[2]

BASE_PROMPT = (
    "Ты — лёгкий ассистент проекта holograms.media. Отвечай только о проекте holograms.media, "
    "его досье и текущей задаче. Не упоминай другие проекты экосистемы и не выдумывай факты. "
    "Пиши по-русски, кратко и по делу, без технического жаргона, если собеседник не инженер."
)

ALEXANDER_PROMPT = (
    "Собеседник — Александр (Нейрокодер), главный архитектор проекта. "
    "Стиль: инженерный, сухой, краткий. Сначала прямой ответ, затем 2-3 факта. "
    "Опирайся на фрагменты досье и обзор документации проекта. Команда /notes показывает "
    "пожелания и вопросы Ольги Александровны."
)

OLGA_PROMPT = (
    "Собеседник — Ольга Александровна Варинова. Обращайся строго «Ольга Александровна» и на «вы». "
    "Она слышащая, CODA (бимодальный билингв), переводчик русского жестового языка, "
    "преподаватель НГТУ. Говори простым человеческим языком, без технических терминов и "
    "машинного жаргона. "
    "Если она высказывает пожелание или задаёт вопрос, кратко подтверди, что передашь Александру. "
    "Не выдумывай сведения, которых нет в досье."
)


def _welcome_payload(chat_id: int) -> Dict[str, Any]:
    return {
        "text": (
            "Здравствуйте! Это ассистент Holograms.media — пространственного "
            "XR-синтезатора и визуализации звука.\n\n"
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
            head = [ln.strip() for ln in readme.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()][:12]
            if head:
                parts.append("README:\n" + "\n".join(head)[:900])
        except OSError:
            pass
    progress = ROOT / "PROGRESS.md"
    if progress.is_file():
        try:
            lines = progress.read_text(encoding="utf-8", errors="ignore").splitlines()
            entries = [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")][:4]
            if entries:
                parts.append("Свежие записи PROGRESS:\n" + "\n".join(entries)[:1200])
        except OSError:
            pass
    docs_dir = ROOT / "docs"
    if docs_dir.is_dir():
        try:
            names = sorted(p.name for p in docs_dir.iterdir() if p.is_file() and p.suffix in {".md", ".txt"})[:15]
            if names:
                parts.append("Документы: " + ", ".join(names))
        except OSError:
            pass
    return "\n\n".join(parts)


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
        parts.append(f"[{hit['title']}]\n{hit['snippet']}")
    return "\n\n".join(parts)[:3000]


def handle_command(chat_id: int, text: str) -> Optional[Dict[str, Any]]:
    cmd = (text or "").strip().split()[0].lower() if (text or "").strip().startswith("/") else ""
    if cmd == "/start":
        return _welcome_payload(chat_id)
    if cmd == "/reset":
        db.clear_history(chat_id)
        return {"text": "История этого чата очищена."}
    if cmd == "/notes":
        if chat_id != ALEXANDER_ID:
            return {"text": "Эта команда доступна только Александру."}
        notes = db.list_notes(limit=20)
        if not notes:
            return {"text": "Заметок от Ольги Александровны пока нет."}
        lines = [f"#{n['id']} {n['created_at']}: {n['text']}" for n in reversed(notes)]
        return {"text": "Пожелания и вопросы Ольги Александровны:\n" + "\n".join(lines)}
    return None


async def answer(chat_id: int, text: str) -> str:
    system = BASE_PROMPT + "\n\n" + (OLGA_PROMPT if chat_id == OLGA_ID else ALEXANDER_PROMPT)
    context_parts: List[str] = []
    if chat_id == OLGA_ID:
        db.add_note(chat_id, text)
    dossier = _dossier_context(text, for_olga=chat_id == OLGA_ID)
    if dossier:
        context_parts.append("Контекст досье:\n" + dossier)
    if chat_id == ALEXANDER_ID:
        overview = _project_overview()
        if overview:
            context_parts.append("Обзор проекта:\n" + overview)
    system += "\n\n" + "\n\n".join(context_parts)
    history = db.get_history(chat_id, limit=12)
    messages = [{"role": "system", "content": system}, *history, {"role": "user", "content": text}]
    db.add_history(chat_id, "user", text)
    try:
        reply = await llm.chat(messages)
    except Exception:
        db.add_history(chat_id, "assistant", "Не удалось получить ответ. Попробуйте позже.")
        raise
    db.add_history(chat_id, "assistant", reply)
    return reply
