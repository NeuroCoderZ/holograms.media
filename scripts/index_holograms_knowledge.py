#!/usr/bin/env python3
"""Индексация гуманитарного (olga/shared) и технического (alexander) контуров в olga_varinova.db."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

REPO_ROOT = Path(__file__).resolve().parents [1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.bot_harness import chunker, db

SKIP_DIRS = {
    ".git",
    ".entire",
    ".codegraph",
    ".hermes",
    ".opencode",
    ".kilo",
    ".qwen",
    ".gemini",
    ".agent",
    ".antigravitycli",
    ".playwright-mcp",
    ".pytest_cache",
    ".ruff_cache",
    "pycache",
    "node_modules",
    "venv",
    ".venv",
    "dist",
    "dist-neuroescrow",
    "graphify-out",
    "logs",
    "screenshots",
    "archive",
    "holo_media",
    "sample_data",
}

SKIP_SUFFIXES = {
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".wasm",
    ".zip",
    ".tar",
    ".gz",
    ".pdf",
    ".mp3",
    ".wav",
    ".ogg",
    ".mp4",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".lock",
}

SECRET_FILE_RE = re.compile(r"(^\.env|secret|credential|token|private|id_rsa|\.pem|\.key)", re.I)
SECRET_LINE_RE = re.compile(r"(?i)(api.key|secret|password|passwd|token|bearer).{0,4}[:=].{0,4}[A-Za-z0-9]{16,}")
CODE_BLOCK_RE = re.compile(r"\x60\x60\x60[\s§]?\x60\x60\x60", re.M)

HUMANITARIAN_FILES: List[Tuple[str, str]] = [
    ("data/olga_varinova.md", "olga"),
    ("docs/RU/01_Philosophy_and_Manifesto.md", "shared"),
    ("docs/EN/01_Philosophy_and_Manifesto.md", "shared"),
    ("docs/RU/09_Legal_and_Compliance.md", "shared"),
    ("docs/EN/09_Legal_and_Compliance.md", "shared"),
    ("README.md", "shared"),
]

TECH_DIRS: Tuple[str, ...] = (
    "backend",
    "js",
    "css",
    "conductor",
    "holocore",
    "holograph",
    "audiovis-tech",
    "workers",
    "scripts",
    "docs",
)

TECH_ROOT_FILES: Tuple[str, ...] = ("AGENTS.md", "PROGRESS.md")
TECH_EXTS = {".py", ".js", ".mjs", ".ts", ".tsx", ".css", ".html", ".md", ".json", ".toml", ".yaml", ".yml", ".sh"}
MAX_FILE_BYTES = 180_000


def _is_safe_file(path: Path) -> bool:
    name = path.name
    if name.startswith(".env") or SECRET_FILE_RE.search(name):
        return False
    if path.suffix.lower() in SKIP_SUFFIXES:
        return False
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return False
    except OSError:
        return False
    return True


def _strip_secrets(text: str) -> str:
    cleaned_lines: List[str] = list()
    for line in text.splitlines():
        if SECRET_LINE_RE.search(line):
            continue
        cleaned_lines.append(line)
    return chr(10).join(cleaned_lines)


def _extract_humanitarian_prose(md_text: str) -> str:
    no_code = CODE_BLOCK_RE.sub("", md_text)
    out_lines: List[str] = list()
    for line in no_code.splitlines():
        s = line.strip()
        if not s:
            out_lines.append("")
            continue
        if s.startswith(("import ", "from ", "def ", "class ", "const ", "let ", "function ", "SELECT ", "CREATE TABLE")):
            continue
        out_lines.append(line)
    return _strip_secrets(chr(10).join(out_lines)).strip()


def _iter_tech_files(root: Path) -> Iterable[Path]:
    for rel in TECH_ROOT_FILES:
        fp = root / rel
        if fp.is_file() and _is_safe_file(fp):
            yield fp
    for rel_dir in TECH_DIRS:
        base = root / rel_dir
        if not base.is_dir():
            continue
        for cur_root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            for fn in sorted(files):
                fp = Path(cur_root) / fn
                if fp.suffix.lower() not in TECH_EXTS:
                    continue
                if _is_safe_file(fp):
                    yield fp


def index_repository(repo_root: Path = REPO_ROOT) -> Dict[str, int]:
    db.init_bot_tables()
    counts: Dict[str, int] = {"humanitarian": 0, "technical": 0, "files": 0}

    for rel, scope in HUMANITARIAN_FILES:
        fp = repo_root / rel
        if not fp.is_file() or not _is_safe_file(fp):
            continue
        raw = fp.read_text(encoding="utf-8", errors="ignore")
        prose = _extract_humanitarian_prose(raw)
        if not prose:
            continue
        ids = chunker.index_text(
            "doc",
            f"hum:{rel}",
            fp.stem,
            prose,
            domain="humanitarian",
            scope=scope,
        )
        counts["humanitarian"] += len(ids)
        counts["files"] += 1

    with db._connect() as con:
        person = con.execute("SELECT * FROM person LIMIT 1").fetchone()
        if person:
            bio = (
                f"{person['full_name']}. Организация: {person['org']}. "
                f"Подразделения: {person['units']}. Профиль: {person['coda']}. "
                f"Квалификация: {person['qualification']}. Опыт: {person['experience']}"
            )
            ids = chunker.index_text(
                "dossier",
                "hum:dossier_person",
                person["full_name"] or "Ольга Александровна Варинова",
                bio,
                domain="humanitarian",
                scope="olga",
            )
            counts["humanitarian"] += len(ids)

    for fp in _iter_tech_files(repo_root):
        rel = str(fp.resolve().relative_to(repo_root.resolve()))
        raw = fp.read_text(encoding="utf-8", errors="ignore")
        clean = _strip_secrets(raw).strip()
        if not clean:
            continue
        if fp.suffix.lower() == ".md":
            ids = chunker.index_markdown_file(fp, repo_root, domain="technical", scope="alexander")
        else:
            ids = chunker.index_text(
                "code",
                rel,
                rel,
                clean,
                domain="technical",
                scope="alexander",
            )
        counts["technical"] += len(ids)
        counts["files"] += 1

    with db._connect() as con:
        rows = con.execute(
            "SELECT domain, scope, COUNT(*) AS cnt FROM content_chunks GROUP BY domain, scope ORDER BY domain, scope"
        ).fetchall()
        counts["by_domain_scope"] = {f"{r['domain']}:{r['scope']}": int(r["cnt"]) for r in rows}  # type: ignore[assignment]
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Индексация знаний holograms.media по доменам и scope.")
    parser.add_argument("--root", default=str(REPO_ROOT), help="Корень репозитория holograms.media")
    args = parser.parse_args()
    stats = index_repository(Path(args.root))
    print(f"INDEXED files={stats['files']} humanitarian={stats['humanitarian']} technical={stats['technical']} breakdown={stats.get('by_domain_scope')}")


if __name__ == "__main__":
    main()
