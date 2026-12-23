"""Инструменты харнесса с жёстким разделением прав (6702819653 vs 439890851) и jail."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List

from backend.bot_harness import chunker, db, rag

ALEXANDER_ID = 6702819653
OLGA_ID = 439890851
DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]

_SENSITIVE_NAME_RE = re.compile(r"(^|/|\.)env(\.|$)|token.\.json$|credentials.\.json$|\.(pem|key|p12|pfx)$", re.IGNORECASE)
_DANGEROUS_SHELL_RE = re.compile(
    r"rm\s+-[a-z]*[rf][a-z]*|\bmkfs\b|\bdd\s+if=|\bshutdown\b|\breboot\b|\bpoweroff\b|\binit\s+[06]"
    r"|systemctl\s+(stop|disable|mask)\s+(xray|cloudflared|ssh|sshd)"
    r"|(cat|head|tail|less|more|grep|rg|sed|awk|python3?|perl|ruby|node|base64|xxd|strings)[^;\n|]*\.env"
    r"|>\s*/dev/sd",
    re.IGNORECASE,
)
_TRIVIAL_NOTE_RE = re.compile(
    r"^(привет|здравствуйте|добрый\s+(день|вечер|утро)|ок|окей|хорошо|понятно|ясно|спасибо|благодарю|ага|угу|да|нет)[!.,?\s]*$",
    re.IGNORECASE,
)


def get_repo_root() -> Path:
    raw = (os.getenv("HOLO_REPO_ROOT") or "").strip()
    return Path(raw).resolve() if raw else DEFAULT_REPO_ROOT


def is_meaningful_note(text: str) -> bool:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) < 15:
        return False
    if _TRIVIAL_NOTE_RE.match(clean):
        return False
    return True


def _resolve_jailed_path(rel_path: str, allow_missing: bool = False) -> Path:
    raw = (rel_path or "").strip()
    if not raw:
        raise PermissionError("Путь не указан")
    root = get_repo_root()
    candidate = Path(raw)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise PermissionError("Доступ за пределами HOLO_REPO_ROOT запрещён")
    rel_str = str(resolved.relative_to(root))
    if _SENSITIVE_NAME_RE.search(rel_str) or ".env" in resolved.parts:
        raise PermissionError("Доступ к файлам окружения и ключам запрещён")
    if not allow_missing and not resolved.exists():
        raise FileNotFoundError(f"Файл не найден: {rel_str}")
    return resolved


def _tool_search_dossier(args: Dict[str, Any]) -> Dict[str, Any]:
    query = str(args.get("query") or "").strip()
    limit = min(8, max(1, int(args.get("limit") or 4)))
    hits = db.search_dossier(query, limit=limit)
    return {"ok": True, "results": hits}


def acl_for_chat(chat_id: int) -> tuple[tuple[str, ...], tuple[str, ...]]:
    cid = int(chat_id)
    if cid == OLGA_ID:
        return ("humanitarian",), ("olga", "shared")
    if cid == ALEXANDER_ID:
        return ("humanitarian", "technical"), ("alexander", "olga", "shared")
    return ("humanitarian",), ("shared",)


def _tool_search_knowledge(chat_id: int, args: Dict[str, Any]) -> Dict[str, Any]:
    query = str(args.get("query") or "").strip()
    limit = min(8, max(1, int(args.get("limit") or 5)))
    allowed_domains, allowed_scopes = acl_for_chat(int(chat_id))
    hits = rag.hybrid_search(
        query,
        limit=limit,
        allowed_domains=allowed_domains,
        allowed_scopes=allowed_scopes,
    )
    return {"ok": True, "results": hits}


def _tool_save_note(chat_id: int, args: Dict[str, Any]) -> Dict[str, Any]:
    text = str(args.get("text") or "").strip()
    if not is_meaningful_note(text):
        return {"ok": False, "saved": False, "reason": "too_short_or_trivial"}
    note_id = db.add_note(chat_id, text)
    note_scope = "olga" if int(chat_id) == OLGA_ID else "alexander"
    chunker.index_text(
        "note",
        f"note:{note_id}",
        f"Заметка #{note_id}",
        text,
        domain="humanitarian",
        scope=note_scope,
    )
    return {"ok": True, "saved": True, "note_id": note_id, "text": text}


def _tool_list_notes(args: Dict[str, Any]) -> Dict[str, Any]:
    limit = min(50, max(1, int(args.get("limit") or 20)))
    return {"ok": True, "notes": db.list_notes(limit=limit)}


def _tool_read_file(args: Dict[str, Any]) -> Dict[str, Any]:
    path = _resolve_jailed_path(str(args.get("path") or ""))
    if not path.is_file():
        raise IsADirectoryError("Указанный путь не является файлом")
    offset = max(1, int(args.get("offset") or 1))
    limit = min(250, max(1, int(args.get("limit") or 120)))
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    slice_lines = lines[offset - 1 : offset - 1 + limit]
    numbered = [f"{i}|{line}" for i, line in enumerate(slice_lines, start=offset)]
    return {
        "ok": True,
        "path": str(path.relative_to(get_repo_root())),
        "total_lines": len(lines),
        "content": "\x0a".join(numbered)[:12000],
    }


def _tool_grep_code(args: Dict[str, Any]) -> Dict[str, Any]:
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        raise ValueError("Пустой шаблон поиска")
    sub = str(args.get("path") or ".").strip()
    target = _resolve_jailed_path(sub)
    rx = re.compile(pattern)
    root = get_repo_root()
    matches: List[str] = []
    files = [target] if target.is_file() else sorted(target.rglob("*"))
    for fp in files:
        if not fp.is_file():
            continue
        if any(p in {".git", "node_modules", "pycache", ".venv", "venv"} for p in fp.parts):
            continue
        rel = str(fp.relative_to(root))
        if _SENSITIVE_NAME_RE.search(rel):
            continue
        if fp.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".png", ".jpg", ".woff2", ".bin", ".gguf"}:
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if rx.search(line):
                matches.append(f"{rel}:{lineno}: {line.strip()[:180]}")
                if len(matches) >= 40:
                    return {"ok": True, "matches": matches, "truncated": True}
    return {"ok": True, "matches": matches, "truncated": False}


def _tool_patch_file(args: Dict[str, Any]) -> Dict[str, Any]:
    path = _resolve_jailed_path(str(args.get("path") or ""))
    old = str(args.get("old_string") or "")
    new = str(args.get("new_string") or "")
    if not old:
        raise ValueError("old_string не должен быть пустым")
    text = path.read_text(encoding="utf-8")
    if old not in text:
        raise ValueError("Фрагмент old_string не найден в файле")
    updated = text.replace(old, new, 1)
    path.write_text(updated, encoding="utf-8")
    return {"ok": True, "path": str(path.relative_to(get_repo_root()))}


def _tool_write_file(args: Dict[str, Any]) -> Dict[str, Any]:
    path = _resolve_jailed_path(str(args.get("path") or ""), allow_missing=True)
    content = str(args.get("content") or "")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {"ok": True, "path": str(path.relative_to(get_repo_root())), "bytes": len(content.encode("utf-8"))}


def _tool_safe_shell(args: Dict[str, Any]) -> Dict[str, Any]:
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        raise ValueError("Пустая команда")
    if _DANGEROUS_SHELL_RE.search(cmd):
        raise PermissionError("Команда заблокирована политикой безопасности")
    root = get_repo_root()
    proc = subprocess.run(
        cmd,
        shell=True,
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": (proc.stdout or "")[-6000:],
        "stderr": (proc.stderr or "")[-2000:],
    }


_READ_ONLY_SPECS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_dossier",
            "description": "Поиск сведений в досье Ольги Александровны Вариновой.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "Гибридный поиск по базе знаний, документам и заметкам проекта holograms.media.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
        },
    },
]

_OLGA_NOTE_SPEC: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "save_note",
        "description": "Сохранить осмысленное пожелание, вопрос или идею Ольги Александровны для Александра.",
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
}

_ADMIN_SPECS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_notes",
            "description": "Показать последние заметки и вопросы Ольги Александровны.",
            "parameters": {
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Прочитать файл репозитория holograms.media с нумерацией строк.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
 "offset": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_code",
            "description": "Поиск по регулярному выражению в файлах репозитория holograms.media.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "patch_file",
            "description": "Точечная замена old_string на new_string в файле репозитория.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Создать или перезаписать файл внутри репозитория holograms.media.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "safe_shell",
            "description": "Выполнить безопасную shell-команду в HOLO_REPO_ROOT (таймаут 30с).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


def allowed_tool_names(chat_id: int) -> frozenset[str]:
    cid = int(chat_id)
    if cid == ALEXANDER_ID:
        return frozenset(
            {"search_dossier", "search_knowledge", "list_notes", "read_file", "grep_code", "patch_file", "write_file", "safe_shell"}
        )
    if cid == OLGA_ID:
        return frozenset({"search_dossier", "search_knowledge", "save_note"})
    return frozenset()


def tool_schemas_for_chat(chat_id: int) -> List[Dict[str, Any]]:
    cid = int(chat_id)
    if cid == ALEXANDER_ID:
        return [*_READ_ONLY_SPECS, *_ADMIN_SPECS]
    if cid == OLGA_ID:
        return [*_READ_ONLY_SPECS, _OLGA_NOTE_SPEC]
    return []


def execute_tool(chat_id: int, name: str, raw_args: Any) -> Dict[str, Any]:
    allowed = allowed_tool_names(chat_id)
    if name not in allowed:
        return {"ok": False, "error": f"Инструмент '{name}' запрещён для данного пользователя"}
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError:
            return {"ok": False, "error": "Некорректный JSON аргументов"}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        args = {}

    dispatch: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
        "search_dossier": _tool_search_dossier,
        "search_knowledge": lambda a: _tool_search_knowledge(int(chat_id), a),
        "save_note": lambda a: _tool_save_note(int(chat_id), a),
        "list_notes": _tool_list_notes,
        "read_file": _tool_read_file,
        "grep_code": _tool_grep_code,
        "patch_file": _tool_patch_file,
        "write_file": _tool_write_file,
        "safe_shell": _tool_safe_shell,
    }
    handler = dispatch.get(name)
    if not handler:
        return {"ok": False, "error": f"Неизвестный инструмент: {name}"}
    try:
        return handler(args)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
