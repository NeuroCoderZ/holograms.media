"""Гибридный RRF-поиск (FTS5 BM25 + cosine по embeddings_768 с прозрачным fallback на FTS5)."""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from backend.bot_harness import db

RRF_K = 60.0


def _normalize_allowed(
    allowed_domains: Optional[Sequence[str]],
    allowed_scopes: Optional[Sequence[str]],
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    domains = tuple(d for d in (allowed_domains or db.VALID_DOMAINS) if d in db.VALID_DOMAINS)
    scopes = tuple(s for s in (allowed_scopes or db.VALID_SCOPES) if s in db.VALID_SCOPES)
    return domains, scopes


def _scope_clause(domains: Tuple[str, ...], scopes: Tuple[str, ...]) -> Tuple[str, List[Any]]:
    d_ph = ",".join("?" for _ in domains)
    s_ph = ",".join("?" for _ in scopes)
    return f"c.domain IN ({d_ph}) AND c.scope IN ({s_ph})", [*domains, *scopes]


def _cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def fts_search(
    query: str,
    limit: int = 8,
    allowed_domains: Optional[Sequence[str]] = None,
    allowed_scopes: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    domains, scopes = _normalize_allowed(allowed_domains, allowed_scopes)
    if not domains or not scopes:
        return list()
    match = db.fts_query(query)
    if not match:
        return list()
    where_acl, acl_params = _scope_clause(domains, scopes)
    db.init_bot_tables()
    with db._connect() as con:
        try:
            rows = con.execute(
                f"""
                SELECT c.id AS id, c.source_type AS source_type, c.source_key AS source_key,
                       c.title AS title, c.content AS content, c.domain AS domain, c.scope AS scope,
                       bm25(chunks_fts) AS bm25_score
                FROM chunks_fts
                JOIN content_chunks c ON c.id = chunks_fts.rowid
                WHERE chunks_fts MATCH ? AND {where_acl}
                ORDER BY bm25(chunks_fts)
                LIMIT ?
                """,
                (match, *acl_params, int(limit)),
            ).fetchall()
        except sqlite3.DatabaseError:
            return list()
    return [
        {
            "id": int(r["id"]),
            "source_type": r["source_type"],
            "source_key": r["source_key"],
            "title": r["title"],
            "content": r["content"],
            "domain": r["domain"],
            "scope": r["scope"],
            "bm25": float(r["bm25_score"] or 0.0),
        }
        for r in rows
    ]


def _decode_row_vector(row: sqlite3.Row) -> List[float]:
    blob = row["vector_blob"] if "vector_blob" in row.keys() else None
    if blob:
        dim = int(row["dim"] or 0) if "dim" in row.keys() else None
        vec = db.unpack_vector_blob(blob, dim=dim)
        if vec:
            return vec
    raw = row["vector_json"] if "vector_json" in row.keys() else ""
    if not raw:
        return list()
    try:
        vec = json.loads(raw)
    except Exception:
        return list()
    return vec if isinstance(vec, list) else list()


def vector_search(
    query_vector: Optional[List[float]],
    limit: int = 8,
    allowed_domains: Optional[Sequence[str]] = None,
    allowed_scopes: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    if not query_vector:
        return list()
    domains, scopes = _normalize_allowed(allowed_domains, allowed_scopes)
    if not domains or not scopes:
        return list()
    where_acl, acl_params = _scope_clause(domains, scopes)
    db.init_bot_tables()
    with db._connect() as con:
        try:
            rows = con.execute(
                f"""
                SELECT c.id AS id, c.source_type AS source_type, c.source_key AS source_key,
                       c.title AS title, c.content AS content, c.domain AS domain, c.scope AS scope,
                       e.dim AS dim, e.vector_blob AS vector_blob, e.vector_json AS vector_json
                FROM embeddings_768 e
                JOIN content_chunks c ON c.id = e.chunk_id
                WHERE e.embed_status = 'ready' AND {where_acl}
                """,
                (*acl_params,),
            ).fetchall()
        except sqlite3.DatabaseError:
            return list()
    scored: List[Dict[str, Any]] = list()
    for r in rows:
        vec = _decode_row_vector(r)
        if not vec:
            continue
        sim = _cosine(query_vector, vec)
        scored.append(
            {
                "id": int(r["id"]),
                "source_type": r["source_type"],
                "source_key": r["source_key"],
                "title": r["title"],
                "content": r["content"],
                "domain": r["domain"],
                "scope": r["scope"],
                "cosine": sim,
            }
        )
    scored.sort(key=lambda x: x["cosine"], reverse=True)
    return scored[: int(limit)]


def hybrid_search(
    query: str,
    query_vector: Optional[List[float]] = None,
    limit: int = 5,
    allowed_domains: Optional[Sequence[str]] = None,
    allowed_scopes: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    fts_hits = fts_search(
        query,
        limit=max(8, limit * 2),
        allowed_domains=allowed_domains,
        allowed_scopes=allowed_scopes,
    )
    vec_hits = vector_search(
        query_vector,
        limit=max(8, limit * 2),
        allowed_domains=allowed_domains,
        allowed_scopes=allowed_scopes,
    )
    if not vec_hits:
        return [
            {**h, "rrf_score": round(1.0 / (RRF_K + rank), 6), "mode": "fts5"}
            for rank, h in enumerate(fts_hits[: int(limit)], start=1)
        ]
    merged: Dict[int, Dict[str, Any]] = dict()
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
