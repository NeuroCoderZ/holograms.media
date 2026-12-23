"""Доступ к data/olga_varinova.db и служебным таблицам бота."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import struct
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = ROOT / "data" / "olga_varinova.db"
TOKEN_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]{2,}")
VALID_DOMAINS = ("humanitarian", "technical")
VALID_SCOPES = ("alexander", "olga", "shared")


def get_db_path() -> Path:
    raw = (os.getenv("HOLOGRAMS_BOT_DB") or "").strip()
    return Path(raw) if raw else DEFAULT_DB


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("PRAGMA cache_size=-4000")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r["name"]) for r in rows}


def init_bot_tables() -> None:
    with _connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        cols = _table_columns(con, "bot_chat_history")
        if "meta_json" not in cols:
            con.execute("ALTER TABLE bot_chat_history ADD COLUMN meta_json TEXT NOT NULL DEFAULT ''")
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
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS content_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_type TEXT NOT NULL,
                source_key TEXT NOT NULL,
                chunk_index INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                domain TEXT NOT NULL DEFAULT 'humanitarian' CHECK(domain IN ('humanitarian','technical')),
                scope TEXT NOT NULL DEFAULT 'shared' CHECK(scope IN ('alexander','olga','shared')),
                content_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
            """
        )
        chunk_cols = _table_columns(con, "content_chunks")
        if "domain" not in chunk_cols:
            con.execute("ALTER TABLE content_chunks ADD COLUMN domain TEXT NOT NULL DEFAULT 'humanitarian' CHECK(domain IN ('humanitarian','technical'))")
        if "scope" not in chunk_cols:
            con.execute("ALTER TABLE content_chunks ADD COLUMN scope TEXT NOT NULL DEFAULT 'shared' CHECK(scope IN ('alexander','olga','shared'))")
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_source ON content_chunks(source_type, source_key)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_domain_scope ON content_chunks(domain, scope)"
        )
        con.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                title,
                content,
                content='content_chunks',
                content_rowid='id'
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS embeddings_768 (
                chunk_id INTEGER PRIMARY KEY,
                model TEXT NOT NULL DEFAULT '',
                dim INTEGER NOT NULL DEFAULT 768,
                vector_json TEXT NOT NULL DEFAULT '[]',
                vector_blob BLOB,
                embed_status TEXT NOT NULL DEFAULT 'pending',
                updated_at TEXT NOT NULL
            )
            """
        )
        emb_cols = _table_columns(con, "embeddings_768")
        if "vector_blob" not in emb_cols:
            con.execute("ALTER TABLE embeddings_768 ADD COLUMN vector_blob BLOB")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS dossier_cells (
                cell_uid TEXT PRIMARY KEY,
                scope TEXT NOT NULL DEFAULT 'shared',
                dirty INTEGER NOT NULL DEFAULT 0,
                dossier_json TEXT NOT NULL DEFAULT '{}',
                dossier_summary TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS dialog_memory (
                chat_id INTEGER PRIMARY KEY,
                summary TEXT NOT NULL DEFAULT '',
                last_message_id INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS in_flight_turns (
                turn_id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                attempts INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS turn_traces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                turn_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                steps INTEGER NOT NULL DEFAULT 0,
                tools_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'ok',
                created_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS outbound_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                turn_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER,
                chunks_count INTEGER NOT NULL DEFAULT 1,
                text_preview TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )


def fts_query(text: str) -> str:
    tokens = TOKEN_RE.findall((text or "").lower())[:12]
    return " OR ".join('"' + t.replace('"', "") + '"' for t in tokens)


def search_dossier(query: str, limit: int = 3) -> List[Dict[str, str]]:
    """Поиск по разделам досье через FTS5."""
    match = fts_query(query)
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


def add_history(
    chat_id: int,
    role: str,
    content: str,
    meta: Optional[Dict[str, Any]] = None,
) -> None:
    init_bot_tables()
    meta_json = json.dumps(meta, ensure_ascii=False) if meta else ""
    with _connect() as con:
        con.execute(
            "INSERT INTO bot_chat_history(chat_id, role, content, meta_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (int(chat_id), role, content, meta_json, _now()),
        )

def get_history(chat_id: int, limit: int = 16) -> List[Dict[str, Any]]:
    init_bot_tables()
    with _connect() as con:
        rows = con.execute(
            """
            SELECT role, content, meta_json FROM bot_chat_history
            WHERE chat_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (int(chat_id), int(limit)),
        ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in reversed(rows):
        item: Dict[str, Any] = {"role": r["role"], "content": r["content"]}
        if r["meta_json"]:
            try:
                extra = json.loads(r["meta_json"])
                if isinstance(extra, dict):
                    item.update(extra)
            except json.JSONDecodeError:
                pass
        out.append(item)
    return out


def clear_history(chat_id: int) -> int:
    init_bot_tables()
    with _connect() as con:
        cur = con.execute("DELETE FROM bot_chat_history WHERE chat_id = ?", (int(chat_id),))
        return int(cur.rowcount or 0)


def mark_update_seen(update_id: int) -> bool:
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


def pack_vector_blob(vector: Sequence[float]) -> bytes:
    if not vector:
        return b""
    return struct.pack(f"<{len(vector)}f", *(float(v) for v in vector))


def unpack_vector_blob(blob: Optional[bytes], dim: Optional[int] = None) -> List[float]:
    if not blob:
        return []
    count = len(blob) // 4
    if dim and dim > 0:
        count = min(count, int(dim))
    if count <= 0:
        return []
    return list(struct.unpack(f"<{count}f", blob[: count * 4]))


def upsert_chunk(
    source_type: str,
    source_key: str,
    chunk_index: int,
    title: str,
    content: str,
    domain: str = "humanitarian",
    scope: str = "shared",
) -> int:
    init_bot_tables()
    dom = domain if domain in VALID_DOMAINS else "humanitarian"
    scp = scope if scope in VALID_SCOPES else "shared"
    clean = (content or "").strip()
    digest = hashlib.sha256(f"{source_type}:{source_key}:{chunk_index}:{clean}".encode("utf-8")).hexdigest()
    now = _now()
    with _connect() as con:
        existing = con.execute(
            "SELECT id, domain, scope FROM content_chunks WHERE content_hash = ?", (digest,)
        ).fetchone()
        if existing:
            if existing["domain"] != dom or existing["scope"] != scp:
                con.execute(
                    "UPDATE content_chunks SET domain = ?, scope = ? WHERE id = ?",
                    (dom, scp, int(existing["id"])),
                )
            return int(existing["id"])
        cur = con.execute(
            """
            INSERT INTO content_chunks(source_type, source_key, chunk_index, title, content, domain, scope, content_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (source_type, source_key, int(chunk_index), title.strip(), clean, dom, scp, digest, now),
        )
        chunk_id = int(cur.lastrowid)
        con.execute(
            "INSERT INTO chunks_fts(rowid, title, content) VALUES (?, ?, ?)",
            (chunk_id, title.strip(), clean),
        )
        con.execute(
            "INSERT OR IGNORE INTO embeddings_768(chunk_id, embed_status, updated_at) VALUES (?, 'pending', ?)",
            (chunk_id, now),
        )
        return chunk_id


def save_embedding(chunk_id: int, vector: List[float], model: str = "embeddinggemma-768") -> None:
    init_bot_tables()
    blob = pack_vector_blob(vector)
    with _connect() as con:
        con.execute(
            """
            INSERT INTO embeddings_768(chunk_id, model, dim, vector_json, vector_blob, embed_status, updated_at)
            VALUES (?, ?, ?, '', ?, 'ready', ?)
            ON CONFLICT(chunk_id) DO UPDATE SET
                model=excluded.model,
                dim=excluded.dim,
                vector_json='',
                vector_blob=excluded.vector_blob,
                embed_status='ready',
                updated_at=excluded.updated_at
            """,
            (int(chunk_id), model, len(vector), blob, _now()),
        )


def record_turn_trace(
    turn_id: str,
    chat_id: int,
    steps: int,
    tools: List[str],
    status: str = "ok",
) -> int:
    init_bot_tables()
    with _connect() as con:
        cur = con.execute(
            "INSERT INTO turn_traces(turn_id, chat_id, steps, tools_json, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (turn_id, int(chat_id), int(steps), json.dumps(tools, ensure_ascii=False), status, _now()),
        )
        return int(cur.lastrowid)


def record_outbound_log(
    turn_id: str,
    chat_id: int,
    message_id: Optional[int],
    chunks_count: int,
    text_preview: str,
) -> int:
    init_bot_tables()
    with _connect() as con:
        cur = con.execute(
            """
            INSERT INTO outbound_log(turn_id, chat_id, message_id, chunks_count, text_preview, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (turn_id, int(chat_id), message_id, int(chunks_count), (text_preview or "")[:240], _now()),
        )
        return int(cur.lastrowid)
