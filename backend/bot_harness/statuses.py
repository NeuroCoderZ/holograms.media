"""Живое дерево сменяемых статусов с таймерами для @holograms_media_bot (по образу OlgaHerz)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

OWNER_CHAT_ID = 6702819653
OLGA_CHAT_ID = 439890851

STATUS_PARSE_QUERY = "🎛️ Разбираю запрос"
STATUS_SEARCH_KB = "🌌 Ищу в базе знаний"
STATUS_READ_CODE = "🔎 Читаю код"
STATUS_CHECK_ENV = "⚙️ Проверяю окружение"
STATUS_SAVE_NOTE = "📝 Фиксирую заметку"
STATUS_COMPOSE_ANSWER = "✨ Формулирую ответ"

STATUS_OLGA_LISTEN = "🌿 Слушаю Вас"
STATUS_OLGA_SEARCH = "📖 Ищу в материалах"
STATUS_OLGA_NOTE = "📝 Записываю мысль"
STATUS_OLGA_COMPOSE = "✨ Готовлю ответ"

_OWNER_TOOL_LABELS: Dict[str, str] = {
    "search_knowledge": STATUS_SEARCH_KB,
    "search_dossier": STATUS_SEARCH_KB,
    "list_notes": STATUS_SEARCH_KB,
    "read_file": STATUS_READ_CODE,
    "grep_code": STATUS_READ_CODE,
    "patch_file": STATUS_CHECK_ENV,
    "write_file": STATUS_CHECK_ENV,
    "safe_shell": STATUS_CHECK_ENV,
    "save_note": STATUS_SAVE_NOTE,
}

_OLGA_TOOL_LABELS: Dict[str, str] = {
    "search_knowledge": STATUS_OLGA_SEARCH,
    "search_dossier": STATUS_OLGA_SEARCH,
    "list_notes": STATUS_OLGA_SEARCH,
    "save_note": STATUS_OLGA_NOTE,
}


def is_owner(chat_id: int) -> bool:
    return int(chat_id) == OWNER_CHAT_ID


def initial_status(chat_id: int) -> str:
    return STATUS_PARSE_QUERY if is_owner(chat_id) else STATUS_OLGA_LISTEN


def compose_status(chat_id: int) -> str:
    return STATUS_COMPOSE_ANSWER if is_owner(chat_id) else STATUS_OLGA_COMPOSE


def status_for_tool(chat_id: int, tool_name: str) -> str:
    clean = (tool_name or "").strip()
    if is_owner(chat_id):
        return _OWNER_TOOL_LABELS.get(clean, STATUS_CHECK_ENV)
    return _OLGA_TOOL_LABELS.get(clean, STATUS_OLGA_SEARCH)


@dataclass
class StatusTree:
    """Живое дерево шагов с таймерами для одного хода диалога."""

    chat_id: int
    started_at: float = field(default_factory=time.monotonic)
    steps: List[Tuple[str, float]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.steps:
            self.steps.append((initial_status(self.chat_id), self.started_at))

    @property
    def owner_mode(self) -> bool:
        return is_owner(self.chat_id)

    def advance(self, label: str, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        clean = (label or "").strip()
        if not clean:
            return
        if self.steps and self.steps[-1][0] == clean:
            return
        self.steps.append((clean, ts))

    def on_tool(self, tool_name: str, now: Optional[float] = None) -> None:
        self.advance(status_for_tool(self.chat_id, tool_name), now=now)

    def on_composing(self, now: Optional[float] = None) -> None:
        self.advance(compose_status(self.chat_id), now=now)

    def render(self, now: Optional[float] = None, streaming_text: str = "") -> str:
        ts = time.monotonic() if now is None else float(now)
        body = (streaming_text or "").strip()
        if not self.owner_mode:
            if body:
                return body
            current = self.steps[-1][0] if self.steps else STATUS_OLGA_LISTEN
            return f"{current}…"

        lines: List[str] = []
        total = len(self.steps)
        for idx, (label, step_start) in enumerate(self.steps):
            is_last = idx == total - 1
            end_ts = ts if is_last else self.steps[idx + 1][1]
            elapsed = max(0.0, end_ts - step_start)
            branch = "└─" if is_last and not body else "├─"
            if is_last and not body:
                lines.append(f"{branch} {label} ({elapsed:.1f}с)…")
            else:
                lines.append(f"{branch} {label} ({elapsed:.1f}с) ✓")
        if body:
            lines.append("")
            lines.append(body)
        return chr(10).join(lines)
