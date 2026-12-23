"""Многошаговый agentic tool-calling цикл (до 25 ходов) со стримингом SSE через Polza DeepSeek V4.1 Flash."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

from backend.bot_harness import llm, statuses, tools

MAX_STEPS = 25
MAX_HISTORY_PAIRS = 14


class LoopLLMError(RuntimeError):
    def __init__(self, message: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class StepMemory:
    seen_calls: Dict[str, int] = field(default_factory=dict)
    executed_tools: List[str] = field(default_factory=list)

    def fingerprint(self, name: str, raw_args: Any) -> str:
        norm = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(f"{name}:{norm}".encode("utf-8")).hexdigest()[:16]

    def register(self, name: str, raw_args: Any) -> int:
        fp = self.fingerprint(name, raw_args)
        count = self.seen_calls.get(fp, 0) + 1
        self.seen_calls[fp] = count
        self.executed_tools.append(name)
        return count


def trim_tool_pairs(messages: List[Dict[str, Any]], max_turns: int = MAX_HISTORY_PAIRS) -> List[Dict[str, Any]]:
    """Sliding-window строго по целым группам (assistant с tool_calls + все его tool-ответы)."""
    if not messages:
        return []
    sys_msgs = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    groups: List[List[Dict[str, Any]]] = []
    i = 0
    while i < len(rest):
        msg = rest[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            grp = [msg]
            i += 1
            while i < len(rest) and rest[i].get("role") == "tool":
                grp.append(rest[i])
                i += 1
            groups.append(grp)
        else:
            groups.append([msg])
            i += 1
    kept = groups[-max(1, int(max_turns)) :]
    flat: List[Dict[str, Any]] = [*sys_msgs]
    for grp in kept:
        flat.extend(grp)
    return flat


async def chat_completion(
    messages: List[Dict[str, Any]],
    tool_schemas: Optional[List[Dict[str, Any]]] = None,
    max_tokens: int = 1600,
    on_delta: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    key = llm._api_key()
    if not key:
        raise LoopLLMError("POLZA_API_KEY не задан", retryable=False)
    trimmed = trim_tool_pairs(messages)
    last_err = "неизвестная ошибка"
    for attempt in range(llm.MAX_RETRIES + 1):
        try:
            msg = await llm.stream_completion(
                trimmed,
                tools=tool_schemas or None,
                on_delta=on_delta,
                max_tokens=int(max_tokens),
                temperature=0.35,
            )
            if not isinstance(msg, dict):
                raise LoopLLMError("Некорректный message от модели", retryable=True)
            return msg
        except LoopLLMError:
            raise
        except llm.LLMError as exc:
            err_txt = str(exc)
            if "HTTP 5" in err_txt or "HTTP 429" in err_txt:
                last_err = err_txt
                if attempt < llm.MAX_RETRIES:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                break
            raise LoopLLMError(err_txt, retryable=False) from exc
        except (httpx.TimeoutException, httpx.NetworkError, httpx.TransportError) as exc:
            last_err = type(exc).__name__
            if attempt < llm.MAX_RETRIES:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
        except Exception as exc:
            raise LoopLLMError(f"Сбой ответа Polza: {type(exc).__name__}", retryable=False) from exc
    raise LoopLLMError(f"Polza недоступен после повторов: {last_err}", retryable=True)


_DEFAULT_CHAT_COMPLETION = chat_completion


def _normalize_tool_calls(raw_calls: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_calls, list):
        return []
    out: List[Dict[str, Any]] = []
    for idx, tc in enumerate(raw_calls):
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = str(fn.get("name") or tc.get("name") or "").strip()
        if not name:
            continue
        args = fn.get("arguments") if "arguments" in fn else tc.get("arguments", "{}")
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        call_id = str(tc.get("id") or f"call_{idx + 1}")
        out.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": args}})
    return out


async def run_agent_loop(
    chat_id: int,
    messages: List[Dict[str, Any]],
    on_progress: Optional[Callable[[str], Awaitable[None]]] = None,
    max_steps: int = MAX_STEPS,
    status_tree: Optional[statuses.StatusTree] = None,
) -> Tuple[str, StepMemory]:
    cid = int(chat_id)
    schemas = tools.tool_schemas_for_chat(cid)
    work: List[Dict[str, Any]] = list(messages)
    mem = StepMemory()
    tree = status_tree if status_tree is not None else statuses.StatusTree(cid)
    steps_limit = min(MAX_STEPS, max(1, int(max_steps)))

    async def _emit(streaming_text: str = "") -> None:
        if on_progress is not None:
            await on_progress(tree.render(streaming_text=streaming_text))

    async def _call_llm(work_msgs: List[Dict[str, Any]], tool_schemas: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
        async def _on_delta(acc: str) -> None:
            if on_progress is not None and acc and acc.strip():
                if len(acc.strip()) >= 8:
                    tree.on_composing()
                await _emit(acc)

        if chat_completion is _DEFAULT_CHAT_COMPLETION:
            return await chat_completion(
                work_msgs,
                tool_schemas=tool_schemas,
                on_delta=_on_delta if on_progress is not None else None,
            )
        return await chat_completion(work_msgs, tool_schemas=tool_schemas)

    await _emit("")

    for _step in range(1, steps_limit + 1):
        assistant_msg = await _call_llm(work, schemas or None)
        content = str(assistant_msg.get("content") or "").strip()
        tool_calls = _normalize_tool_calls(assistant_msg.get("tool_calls"))
        if not tool_calls:
            if content:
                return content, mem
            raise LoopLLMError("Пустой финальный ответ модели", retryable=True)

        work.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
        for tc in tool_calls:
            fn = tc["function"]
            name = fn["name"]
            raw_args = fn["arguments"]
            tree.on_tool(name)
            await _emit("")
            repeat_count = mem.register(name, raw_args)
            if repeat_count >= 3:
                result: Dict[str, Any] = {
                    "ok": False,
                    "error": f"Обнаружен повтор вызова '{name}' ({repeat_count} раз). Выбери другой шаг или дай финальный ответ.",
                }
            else:
                result = await asyncio.to_thread(tools.execute_tool, cid, name, raw_args)
            work.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": name,
                    "content": json.dumps(result, ensure_ascii=False)[:12000],
                }
            )

    final_msg = await _call_llm(work, None)
    final_text = str(final_msg.get("content") or "").strip()
    if not final_text:
        raise LoopLLMError("Модель не сформировала ответ после лимита шагов", retryable=True)
    return final_text, mem
