"""Своя жизнь Кристины: биография, текст в работе, мысли между разговорами (реальное ядро, без сети).

Запуск из корня репозитория: python -m pytest tests/test_kristina_life.py
"""

import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("kristina_brain")

from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore, BrainEngine  # noqa: E402
from kristina_brain.appraisal import Appraisal  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402

from brain_context import format_brain_context  # noqa: E402
from kristina_life import (  # noqa: E402
    LIFE_SCOPE,
    SEED_DRAFT,
    advance_draft,
    current_draft_line,
    ensure_seed_draft,
    intention_line,
    life_block,
    load_biography,
    parse_draft_update,
    think_over_intention,
)

ROOT = Path(__file__).resolve().parents[1]
SCOPE = "companion:test"
DAY = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)


def _llm(reply: Any) -> Any:
    calls: list[list[dict[str, str]]] = []

    async def call(messages: list[dict[str, str]], max_tokens: int = 2500) -> str:
        calls.append(messages)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)

    call.calls = calls  # type: ignore[attr-defined]
    return call


class Session:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.clock = FixedClock(DAY, default_tz="Europe/Stockholm")
        store = AsyncSQLiteStateStore(str(Path(self._tmp.name) / "brain.db"))
        self.engine = BrainEngine(store, llm=None, profile=AI_COMPANION_PACK, clock=self.clock)

    async def __aenter__(self) -> "Session":
        await self.engine.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.engine.shutdown()
        self._tmp.cleanup()


def test_biography_file_carries_the_core_persona_facts() -> None:
    bio = load_biography(ROOT / "kristina_biography.md")
    for fact in ("25", "Стокгольм", "Сёдермальм", "эссе", "тревел-заметки"):
        assert fact in bio
    assert load_biography(ROOT / "нет-такого-файла.md") == ""


def test_life_block_combines_biography_and_current_draft() -> None:
    block = life_block("- Тебе 25.", "Твой активный черновик/проект «Паромы» (черновик): «…».")
    assert block.startswith("\n\n[КТО ТЫ И ЧЕМ ЖИВЁШЬ")
    assert "- Тебе 25." in block and "«Паромы»" in block
    assert life_block("", "") == ""
    assert "«Паромы»" in life_block("", "Твой активный черновик/проект «Паромы» (черновик): «…».")


def test_seed_draft_is_created_once_in_the_shared_scope() -> None:
    async def run() -> None:
        async with Session() as s:
            assert await current_draft_line(s.engine) == ""
            assert await ensure_seed_draft(s.engine) is True
            assert await ensure_seed_draft(s.engine) is False
            line = await current_draft_line(s.engine)
            assert SEED_DRAFT["title"] in line and SEED_DRAFT["status_note"] in line
            assert len(await s.engine.get_artifacts(LIFE_SCOPE, limit=5)) == 1
            # в скоупе собеседника черновика нет: он общий
            assert await s.engine.get_artifacts(SCOPE, limit=5) == []

    asyncio.run(run())


def test_draft_advances_once_a_day_and_survives_a_bad_answer() -> None:
    async def run() -> None:
        async with Session() as s:
            same_text = {"title": SEED_DRAFT["title"], "excerpt": "Паром уходит ровно в семь, даже если ты ещё бежишь.",
                         "status_note": "черновик — переписала начало"}
            llm = _llm(same_text)
            assert await advance_draft(s.engine, llm, "- Тебе 25.") is True
            assert "переписала начало" in await current_draft_line(s.engine)
            assert len(await s.engine.get_artifacts(LIFE_SCOPE, limit=5)) == 1  # тот же текст обновлён
            assert SEED_DRAFT["title"] in llm.calls[0][1]["content"]
            assert "- Тебе 25." in llm.calls[0][0]["content"]

            s.clock.advance(hours=24)
            assert await advance_draft(s.engine, _llm("я не JSON"), "") is False
            assert "переписала начало" in await current_draft_line(s.engine)  # текст остался прежним

            s.clock.advance(hours=24)
            new_text = {"title": "Город, где рано темнеет", "excerpt": "В три часа дня здесь уже зажигают окна.",
                        "status_note": "только начала"}
            assert await advance_draft(s.engine, _llm(new_text), "") is True
            assert "Город, где рано темнеет" in await current_draft_line(s.engine)
            assert len(await s.engine.get_artifacts(LIFE_SCOPE, limit=5)) == 2  # прежний текст сохранён

    asyncio.run(run())


def test_draft_update_is_sanitized() -> None:
    update = parse_draft_update(json.dumps({"title": "Т" * 300, "excerpt": "строка\nвторая " + "я" * 400, "status_note": "ок"}))
    assert update is not None
    assert len(update["title"]) == 80 and len(update["excerpt"]) == 240 and "\n" not in update["excerpt"]
    assert parse_draft_update(json.dumps({"title": "Есть", "excerpt": "", "status_note": "ок"})) is None
    assert parse_draft_update("не JSON") is None


def _open_topic(topic: str) -> Appraisal:
    return Appraisal(reaction="curiosity", intensity=0.8, source_quote="хочу весной на Фарерские острова",
                     interest_action="open", topic=topic, reflection="Мне туда тоже хочется.")


def test_kristina_thinks_over_a_topic_between_conversations() -> None:
    async def run() -> None:
        async with Session() as s:
            res = await s.engine.ingest_message(
                scope_id=SCOPE, event_id="m1", user_input="хочу весной на Фарерские острова",
                explicit_appraisal=_open_topic("Фарерские острова"),
            )
            assert res["scheduled_intention_id"], "ядро должно запланировать намерение по зацепившей теме"
            planned = await s.engine.intentions.list_for_scope(SCOPE, limit=3)
            assert intention_line(planned, s.clock.now_utc()) == "Её зацепила тема «Фарерские острова» — хочет к ней вернуться"

            s.clock.advance(minutes=30)  # следующий проход фонового цикла
            recent = [{"role": "user", "content": "хочу весной на Фарерские острова"}]
            llm = _llm({"summary": "Вспомнила паром до Торсхавна и подумала, что туда надо ехать вне сезона."})
            thought = await think_over_intention(s.engine, SCOPE, llm, "- Тебе 25.", recent)
            assert thought.startswith("Вспомнила паром")
            assert "Фарерские острова" in llm.calls[0][1]["content"]
            assert "Собеседник: хочу весной" in llm.calls[0][1]["content"]

            done = await s.engine.intentions.list_for_scope(SCOPE, limit=3)
            line = intention_line(done, s.clock.now_utc())
            assert line.startswith("Между разговорами она думала о теме «Фарерские острова»: Вспомнила паром")

            # мысль попадает в блок состояния перед строкой «Форма»
            block = format_brain_context({"fast_state": {}}, None, extra_lines=(line, ""))
            assert "- Между разговорами она думала о теме «Фарерские острова»" in block

            # второй раз обдумывать нечего
            assert await think_over_intention(s.engine, SCOPE, llm, "", recent) == ""
            assert len(llm.calls) == 1

            # через сутки мысль уже не свежая и в промпт не идёт
            assert intention_line(done, s.clock.now_utc() + timedelta(hours=25)) == ""

    asyncio.run(run())


def test_failed_thinking_closes_the_intention_and_frees_the_slot() -> None:
    async def run() -> None:
        async with Session() as s:
            await s.engine.ingest_message(scope_id=SCOPE, event_id="m1", user_input="тема один",
                                          explicit_appraisal=_open_topic("тема один"))
            assert await think_over_intention(s.engine, SCOPE, _llm(RuntimeError("LLM упал")), "", []) == ""
            latest = (await s.engine.intentions.list_for_scope(SCOPE, limit=1))[0]
            assert latest.status == "failed"
            assert intention_line([latest], s.clock.now_utc()) == ""

            # слот свободен: следующая зацепившая тема планируется
            s.clock.advance(minutes=5)
            res = await s.engine.ingest_message(scope_id=SCOPE, event_id="m2", user_input="тема два",
                                                explicit_appraisal=_open_topic("тема два"))
            assert res["scheduled_intention_id"]

    asyncio.run(run())


def test_intention_line_ignores_incomplete_records() -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    empty_result = SimpleNamespace(topic="кино", status="completed", result={}, updated_at=now)
    no_topic = SimpleNamespace(topic="", status="planned", result=None, updated_at=now)
    assert intention_line([empty_result, no_topic], now) == ""
    assert intention_line([], now) == ""
