"""Нарезка текста и markdown-документов на чанки с индексацией FTS5 и очередью embeddings_768."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List

from backend.bot_harness import db

MAX_CHUNK_CHARS = 750
OVERLAP_CHARS = 120
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+)$", re.MULTILINE)
_TRIPLE_NL = re.compile(r"\x0a{3,}")


def split_text(text: str, max_chars: int = MAX_CHUNK_CHARS, overlap: int = OVERLAP_CHARS) -> List[str]:
    clean = _TRIPLE_NL.sub("\x0a\x0a", (text or "").strip())
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]
    chunks: List[str] = []
    start = 0
    step_min = max(1, max_chars - max(0, overlap))
    while start < len(clean):
        end = min(len(clean), start + max_chars)
        if end < len(clean):
            cut = clean.rfind("\x0a\x0a", start + step_min // 2, end)
            if cut == -1:
                cut = clean.rfind("\x0a", start + step_min // 2, end)
            if cut == -1:
                cut = clean.rfind(" ", start + step_min // 2, end)
            if cut != -1 and cut > start:
                end = cut
        piece = clean[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(clean):
            break
        start = max(start + 1, end - max(0, overlap))
    return chunks


def index_text(
    source_type: str,
    source_key: str,
    title: str,
    text: str,
    max_chars: int = MAX_CHUNK_CHARS,
    overlap: int = OVERLAP_CHARS,
    domain: str = "humanitarian",
    scope: str = "shared",
) -> List[int]:
    ids: List[int] = []
    for idx, piece in enumerate(split_text(text, max_chars=max_chars, overlap=overlap)):
        cid = db.upsert_chunk(
            source_type,
            source_key,
            idx,
            title,
            piece,
            domain=domain,
            scope=scope,
        )
        ids.append(cid)
    return ids


def index_markdown_file(
    path: Path,
    repo_root: Path,
    domain: str = "humanitarian",
    scope: str = "shared",
) -> List[int]:
    raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    if not raw:
        return []
    rel = str(path.resolve().relative_to(repo_root.resolve()))
    matches = list(_HEADING_RE.finditer(raw))
    if not matches:
        return index_text("doc", rel, path.stem, raw, domain=domain, scope=scope)
    created: List[int] = []
    prefix = raw[: matches [0].start()].strip()
    if prefix:
        created.extend(index_text("doc", f"{rel}#intro", path.stem, prefix, domain=domain, scope=scope))
    for i, m in enumerate(matches):
        sec_title = f"{path.stem}: {m.group(2).strip()}"
        body_start = m.end()
        body_end = matches[i + 1].start() if i + 1 < len(matches) else len(raw)
        body = raw[body_start:body_end].strip()
        if body:
            created.extend(index_text("doc", f"{rel}#{i}", sec_title, body, domain=domain, scope=scope))
    return created


def index_docs_dir(
    docs_dir: Path,
    repo_root: Path,
    patterns: Iterable[str] = ("*.md",),
    domain: str = "humanitarian",
    scope: str = "shared",
) -> int:
    if not docs_dir.is_dir():
        return 0
    total = 0
    for pat in patterns:
        for fp in sorted(docs_dir.rglob(pat)):
            if fp.is_file():
                total += len(index_markdown_file(fp, repo_root, domain=domain, scope=scope))
    return total
