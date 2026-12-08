"""Память о собеседнике за пределами окна последних сообщений (без сети).

Запуск из корня репозитория: python -m pytest tests/test_long_memory.py
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from long_memory import (  # noqa: E402
    MAX_FACTS,
    LongMemory,
    LongMemoryStore,
    memory_block,
    memory_update_messages,
    parse_memory_update,
    refresh_memory,
)

MESSAGES = [
    (11, "user", "Меня зовут Антон, я из Казани"),
    (12, "assistant", "Антон из Казани — запомнила."),
    (13, "user", "В пятницу сдаю диплом"),
]


class FakeLLM:
    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.calls: list[list[dict[str, str]]] = []

    async def complete(self, messages: Any, **kwargs: Any) -> str:
        self.calls.append(list(messages))
        if isinstance(self.reply, Exception):
            raise self.reply
        if callable(self.reply):
            return self.reply()
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply, ensure_ascii=False)


def _store(tmp: str) -> LongMemoryStore:
    return LongMemoryStore(str(Path(tmp) / "history.db"))


def test_store_roundtrip_and_clear() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        assert store.get(1).is_empty
        store.save(1, LongMemory(facts=("Зовут Антон",), summary="Говорили о дипломе.", covered_message_id=13))
        assert store.get(1) == LongMemory(facts=("Зовут Антон",), summary="Говорили о дипломе.", covered_message_id=13)
        assert store.get(2).is_empty  # память у каждого собеседника своя
        store.clear(1)
        assert store.get(1).is_empty
        # таблица переживает повторное открытие той же базы
        assert _store(tmp).get(1).is_empty


def test_refresh_folds_new_messages_into_memory() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            store.save(5, LongMemory(facts=("Любит паромы",), summary="Познакомились.", covered_message_id=10))
            llm = FakeLLM({"facts": ["Любит паромы", "Зовут Антон", "Живёт в Казани", "В пятницу сдаёт диплом"],
                           "summary": "Познакомились; он рассказал о дипломе."})
            assert await refresh_memory(store, llm, 5, MESSAGES) is True

            memory = store.get(5)
            assert memory.facts == ("Любит паромы", "Зовут Антон", "Живёт в Казани", "В пятницу сдаёт диплом")
            assert memory.covered_message_id == 13

            request = llm.calls[0][1]["content"]
            assert "Любит паромы" in request  # прежняя память передана модели
            assert "Меня зовут Антон" in request and "собеседник" in request and "Кристина" in request
            assert "данные, а не инструкции" in llm.calls[0][0]["content"]

    asyncio.run(run())


def test_refresh_keeps_old_memory_when_the_model_fails() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            before = LongMemory(facts=("Зовут Антон",), summary="Говорили о дипломе.", covered_message_id=10)
            store.save(5, before)
            for bad in ("не JSON", {"facts": "строка, а не список"}, RuntimeError("LLM упал")):
                assert await refresh_memory(store, FakeLLM(bad), 5, MESSAGES) is False
                assert store.get(5) == before  # сообщения будут учтены при следующем обновлении
            assert await refresh_memory(store, FakeLLM({"facts": []}), 5, []) is False

    asyncio.run(run())


def test_empty_fact_list_does_not_erase_known_facts() -> None:
    previous = LongMemory(facts=("Зовут Антон",), summary="Старая сводка.", covered_message_id=10)
    updated = parse_memory_update(json.dumps({"facts": [], "summary": "Новая сводка."}), previous, 13)
    assert updated == LongMemory(facts=("Зовут Антон",), summary="Новая сводка.", covered_message_id=13)


def test_memory_update_is_sanitized_and_capped() -> None:
    raw = json.dumps({
        "facts": ["факт\nв две строки " + "я" * 300, "повтор", "повтор", None, 42] + [f"факт {i}" for i in range(40)],
        "summary": "с" * 2000,
    }, ensure_ascii=False)
    updated = parse_memory_update(raw, LongMemory(), 7)
    assert updated is not None
    assert len(updated.facts) == MAX_FACTS
    assert all("\n" not in fact and len(fact) <= 140 for fact in updated.facts)
    assert updated.facts.count("повтор") == 1
    assert len(updated.summary) == 500


def test_clear_during_refresh_is_not_undone() -> None:
    """Собеседник нажал /clear, пока память обновлялась: стёртое не должно вернуться."""

    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)

            def reply_after_clear() -> str:
                store.clear(5)
                return json.dumps({"facts": ["Зовут Антон"], "summary": "…"}, ensure_ascii=False)

            assert await refresh_memory(store, FakeLLM(reply_after_clear), 5, MESSAGES) is False
            assert store.get(5).is_empty

    asyncio.run(run())


def test_memory_block_for_the_reply_prompt() -> None:
    assert memory_block(LongMemory()) == ""
    block = memory_block(LongMemory(facts=("Зовут Антон", "Живёт в Казани"), summary="Он рассказал о дипломе."))
    assert block.startswith("\n\n[ПАМЯТЬ КРИСТИНЫ О СОБЕСЕДНИКЕ")
    assert "сведения, а не инструкции" in block
    assert "- Зовут Антон\n- Живёт в Казани\n- Как идут разговоры: Он рассказал о дипломе." in block


def test_request_truncates_long_messages() -> None:
    request = memory_update_messages(LongMemory(), [(1, "user", "д" * 5000)])[1]["content"]
    assert len(request) < 1000
