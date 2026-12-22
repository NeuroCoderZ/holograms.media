"""Доступ к досье data/olga_varinova.db и служебным таблицам бота."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "data" / "olga_varinova.db"
TOKEN_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]{2,}")


def get_db_path() -> Path:
    raw = (os.getenv("HOLOGRAMS_BOT_DB") or "").strip()
    return Path(raw) if raw else DEFAULT_DB


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = get_db_path()
    con = sqlite3.connect(str(path), timeout=10.0)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_bot_tables() -> None:
    with _connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_bot_history_chat ON bot_chat_history(chat_id, id)"
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_seen_updates (
                update_id INTEGER PRIMARY KEY,
                seen_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new'
            )
            """
        )


def _fts_query(text: str) -> str:
    tokens = TOKEN_RE.findall((text or "").lower())[:12]
    return " OR ".join('"' + t.replace('"', "") + '"' for t in tokens)


def search_dossier(query: str, limit: int = 3) -> List[Dict[str, str]]:
    """Поиск по разделам досье через FTS5."""
    match = _fts_query(query)
    if not match:
        return []
    init_bot_tables()
    with _connect() as con:
        try:
            rows = con.execute(
                """
                SELECT s.title AS title,
                       snippet(sections_fts, 1, '', '', ' ... ', 24) AS snippet
                FROM sections_fts
                JOIN sections s ON s.id = sections_fts.rowid
                WHERE sections_fts MATCH ?
                ORDER BY bm25(sections_fts)
                LIMIT ?
                """,
                (match, int(limit)),
            ).fetchall()
        except sqlite3.DatabaseError:
            return []
    return [{"title": r["title"] or "", "snippet": (r["snippet"] or "").strip()} for r in rows]


def get_person() -> Dict[str, str]:
    init_bot_tables()
    with _connect() as con:
        try:
            row = con.execute(
                "SELECT full_name, org, experience, coda, qualification FROM person ORDER BY id LIMIT 1"
            ).fetchone()
        except sqlite3.DatabaseError:
            return {}
    if not row:
        return {}
    return {k: (row[k] or "") for k in row.keys()}


def add_history(chat_id: int, role: str, content: str) -> None:
    init_bot_tables()
    with _connect() as con:
        con.execute(
            "INSERT INTO bot_chat_history(chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (int(chat_id), role, content, _now()),
        )


def get_history(chat_id: int, limit: int = 12) -> List[Dict[str, str]]:
    init_bot_tables()
    with _connect() as con:
        rows = con.execute(
            """
            SELECT role, content FROM bot_chat_history
            WHERE chat_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (int(chat_id), int(limit)),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def clear_history(chat_id: int) -> int:
    init_bot_tables()
    with _connect() as con:
        cur = con.execute("DELETE FROM bot_chat_history WHERE chat_id = ?", (int(chat_id),))
        return int(cur.rowcount or 0)


def mark_update_seen(update_id: int) -> bool:
    """True — update новый; False — уже обработан (дубликат)."""
    init_bot_tables()
    with _connect() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO bot_seen_updates(update_id, seen_at) VALUES (?, ?)",
            (int(update_id), _now()),
        )
        return cur.rowcount == 1


def add_note(chat_id: int, text: str) -> int:
    init_bot_tables()
    with _connect() as con:
        cur = con.execute(
            "INSERT INTO bot_notes(chat_id, text, created_at) VALUES (?, ?, ?)",
            (int(chat_id), text.strip(), _now()),
        )
        return int(cur.lastrowid)


def list_notes(limit: int = 20) -> List[Dict[str, Any]]:
    init_bot_tables()
    with _connect() as con:
        rows = con.execute(
            "SELECT id, chat_id, text, created_at, status FROM bot_notes ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]
