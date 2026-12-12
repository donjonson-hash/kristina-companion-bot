"""Общий разбор JSON-ответов LLM и приведение текста модели к безопасной одной строке."""

from __future__ import annotations

import json
import re
from typing import Any

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_WS_RE = re.compile(r"\s+")
_EMPTY_MARKERS = frozenset({"", "null", "none", "unknown", "-"})


def extract_json_object(raw: str) -> dict[str, Any]:
    """Достаёт JSON-объект из ответа модели: без <think>, из ```json-блока или по внешним скобкам.

    Бросает ValueError (включая json.JSONDecodeError), если объекта нет.
    """
    cleaned = _THINK_BLOCK_RE.sub("", str(raw)).strip()
    fence_match = _JSON_FENCE_RE.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1)
    elif not cleaned.startswith("{"):
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("LLM JSON must be an object")
    return data


def one_line(value: Any, limit: int) -> str:
    """Строка модели в одну строку ограниченной длины; пустые маркеры («null», «-») дают ''."""
    if not isinstance(value, str):
        return ""
    text = _WS_RE.sub(" ", value).strip()
    if text.lower() in _EMPTY_MARKERS:
        return ""
    return text[:limit]


def excerpt(text: str, limit: int) -> str:
    """Сохранить завязку и концовку длинной реплики в пределах бюджета."""
    if len(text) <= limit:
        return text
    gap = " […] "
    if limit <= len(gap) + 1:
        return text[:max(0, limit)]
    head = (limit - len(gap)) // 2
    tail = limit - len(gap) - head
    return text[:head] + gap + text[-tail:]
