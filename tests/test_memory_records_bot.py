"""Память записями внутри бота: включение, повтор после сбоя и цитаты с датой."""

from __future__ import annotations

import asyncio
import json

import pytest

from companion_memory import MemoryBridge, _only_questions
from long_memory import LongMemoryStore
from memory_records import SCENE_PROMPT, RecordMemoryStore
from test_companion_appraisal import isolated_bot  # noqa: F401


def test_old_memory_stays_the_default(isolated_bot):  # noqa: F811
    assert type(isolated_bot.MEMORY) is LongMemoryStore and isolated_bot.HISTORY.neurons.stale_note is None


@pytest.fixture
def bot(isolated_bot, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(isolated_bot, "MEMORY", RecordMemoryStore(str(tmp_path / "records.db")))
    monkeypatch.setattr(isolated_bot, "MEMORY_RECORDS", True)
    return isolated_bot


def test_failed_refresh_waits_and_takes_a_smaller_batch(bot, monkeypatch):
    sizes, clock = [], [1000.0]

    class LLM:
        fail = True

        async def complete(self, messages, **kwargs):
            if messages[0]["content"] == SCENE_PROMPT:
                return json.dumps({f"r{i}": "life" for i in range(1, 61)})
            sizes.append(messages[1]["content"].count('"n": "r'))
            if self.fail:
                raise RuntimeError("offline")
            return json.dumps({"lines": {"r1": [{"about": "собеседник", "text": "Любит чай", "kind": "taste"}]}})

    llm = LLM()
    monkeypatch.setattr(bot, "APPRAISAL_LLM", llm)
    monkeypatch.setattr(bot.time, "monotonic", lambda: clock[0])
    for n in range(60):
        bot.HISTORY.append(1, "user", f"реплика {n}")
    asyncio.run(bot._refresh_long_memory(1))
    asyncio.run(bot._refresh_long_memory(1))
    assert sizes == [20]
    clock[0] += bot.MEMORY_RETRY_SECONDS + 1
    llm.fail = False
    asyncio.run(bot._refresh_long_memory(1))
    assert sizes == [20, 10, 20, 20] and 1 not in bot._MEMORY_FAILED
    assert "Любит чай" in asyncio.run(bot._persona_prompt(1))


def test_question_is_not_a_memory():
    assert _only_questions("Как зовут моего кота?") and _only_questions("Помнишь? А как его зовут?!")
    assert not _only_questions("Моего кота зовут Барсик. Красиво?") and not _only_questions("")


def test_quote_carries_its_day_and_what_replaced_it(tmp_path):
    bridge = MemoryBridge(str(tmp_path / "h.db"))
    bridge.stale_note = lambda mid: "Устарело, теперь: Живёт в Казани" if mid == 7 else ""
    assert bridge._when(7, "2026-11-02T15:00:00+00:00") == "сказано 2026-11-02; Устарело, теперь: Живёт в Казани"
    assert bridge._when(8, "2026-11-02T15:00:00+00:00") == "сказано 2026-11-02"


def test_long_backlog_is_read_in_small_batches(bot, monkeypatch):
    """На 80 репликах сразу модель записывала вдвое-втрое меньше, чем на четырёх пакетах по 20."""
    sizes = []

    class LLM:
        async def complete(self, messages, **kwargs):
            if messages[0]["content"] == SCENE_PROMPT:
                return json.dumps({f"r{i}": "life" for i in range(1, 81)})
            sizes.append(messages[1]["content"].count('"n": "r'))
            return json.dumps({"lines": {"r1": []}})

    monkeypatch.setattr(bot, "APPRAISAL_LLM", LLM())
    for n in range(150):
        bot.HISTORY.append(1, "user", f"реплика {n}")
    asyncio.run(bot._refresh_long_memory(1))
    assert sizes == [20] * 5
    asyncio.run(bot._refresh_long_memory(1))
    assert sizes == [20] * 7 and len(bot.HISTORY.since(1, bot.MEMORY.get(1).covered_message_id)) == 10


def test_reply_with_a_date_is_read_at_once_behind_a_backlog(bot, monkeypatch):
    class LLM:
        async def complete(self, messages, **kwargs):
            if messages[0]["content"] == SCENE_PROMPT:
                return json.dumps({f"r{i}": "life" for i in range(1, 21)})
            return json.dumps({"lines": {"r1": []}})

    monkeypatch.setattr(bot, "APPRAISAL_LLM", LLM())
    for n in range(25):
        bot.HISTORY.append(1, "user", f"реплика {n}")
    asyncio.run(bot._refresh_long_memory(1, mentioned_date=True))
    assert not bot.HISTORY.since(1, bot.MEMORY.get(1).covered_message_id)
