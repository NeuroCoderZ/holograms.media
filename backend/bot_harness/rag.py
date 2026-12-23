"""Гибридный RRF-поиск (FTS5 BM25 + cosine по embeddings_768 с прозрачным fallback на FTS5)."""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any, Dict, List, Optional

from backend.bot_harness import db

RRF_K = 60.0


def _cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def fts_search(query: str, limit: int = 8) -> List[Dict[str, Any]]:
    match = db.fts_query(query)
    if not match:
        return []
    db.init_bot_tables()
    with db._connect() as con:
        try:
            rows = con.execute(
                """
                SELECT c.id AS id, c.source_type AS source_type, c.source_key AS source_key,
                       c.title AS title, c.content AS content, bm25(chunks_fts) AS bm25_score
                FROM chunks_fts
                JOIN content_chunks c ON c.id = chunks_fts.rowid
                WHERE chunks_fts MATCH ?
                ORDER BY bm25(chunks_fts)
                LIMIT ?
                """,
                (match, int(limit)),
            ).fetchall()
        except sqlite3.DatabaseError:
            return []
    return [
        {
            "id": int(r["id"]),
            "source_type": r["source_type"],
            "source_key": r["source_key"],
            "title": r["title"],
            "content": r["content"],
            "bm25": float(r["bm25_score"] or 0.0),
        }
        for r in rows
    ]


def vector_search(query_vector: Optional[List[float]], limit: int = 8) -> List[Dict[str, Any]]:
    if not query_vector:
        return []
    db.init_bot_tables()
    with db._connect() as con:
        try:
            rows = con.execute(
                """
                SELECT c.id AS id, c.source_type AS source_type, c.source_key AS source_key,
                       c.title AS title, c.content AS content, e.vector_json AS vector_json
                FROM embeddings_768 e
                JOIN content_chunks c ON c.id = e.chunk_id
                WHERE e.embed_status = 'ready' AND e.vector_json != ''
                """
            ).fetchall()
        except sqlite3.DatabaseError:
            return []
    scored: List[Dict[str, Any]] = []
    for r in rows:
        try:
            vec = json.loads(r["vector_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(vec, list):
            continue
        sim = _cosine(query_vector, [float(v) for v in vec])
        if sim <= 0.0:
            continue
        scored.append(
            {
                "id": int(r["id"]),
                "source_type": r["source_type"],
                "source_key": r["source_key"],
                "title": r["title"],
                "content": r["content"],
                "cosine": sim,
            }
        )
    scored.sort(key=lambda x: x["cosine"], reverse=True)
    return scored[: int(limit)]


def hybrid_search(
    query: str,
    query_vector: Optional[List[float]] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    fts_hits = fts_search(query, limit=max(8, limit * 2))
    vec_hits = vector_search(query_vector, limit=max(8, limit * 2))
    if not vec_hits:
        return [
            {**h, "rrf_score": round(1.0 / (RRF_K + rank), 6), "mode": "fts5"}
            for rank, h in enumerate(fts_hits[: int(limit)], start=1)
        ]
    merged: Dict[int, Dict[str, Any]] = {}
    for rank, h in enumerate(fts_hits, start=1):
        cid = h["id"]
        entry = merged.setdefault(cid, {**h, "rrf_score": 0.0, "mode": "hybrid"})
        entry["rrf_score"] += 1.0 / (RRF_K + rank)
    for rank, h in enumerate(vec_hits, start=1):
        cid = h["id"]
        entry = merged.setdefault(cid, {**h, "rrf_score": 0.0, "mode": "hybrid"})
        entry["rrf_score"] += 1.0 / (RRF_K + rank)
    ranked = sorted(merged.values(), key=lambda x: x["rrf_score"], reverse=True)
    return ranked[: int(limit)]
