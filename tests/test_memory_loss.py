"""Долгая память не теряет сведения молча и не застывает после негодного ответа модели."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from unittest.mock import AsyncMock

from test_companion_appraisal import isolated_bot  # noqa: F401

from long_memory import (
    MAX_FACTS,
    LongMemory,
    MemoryEvent,
    StoryEvent,
    memory_update_messages,
    parse_memory_update,
)

TODAY = date(2026, 12, 25)
EXAM = MemoryEvent("2026-12-28", "экзамен", "10:00")
WEDDING = MemoryEvent("2027-01-05", "свадьба сестры")


def update(previous: LongMemory, **answer) -> LongMemory:
    raw = json.dumps({"facts": [], **answer}, ensure_ascii=False)
    result = parse_memory_update(raw, previous, 30, today=TODAY)
    assert result is not None
    return result


def test_partial_answer_keeps_every_known_fact_and_date():
    known = tuple(f"Факт номер {i}" for i in range(12))
    after = update(LongMemory(facts=known, events=(EXAM, WEDDING)), facts=["Любит джаз"],
                   events=[{"date": "2026-12-30", "what": "поезд в Казань"}])
    assert after.facts == (*known, "Любит джаз")
    assert after.events == (EXAM, MemoryEvent("2026-12-30", "поезд в Казань"), WEDDING)


def test_only_an_explicit_drop_replaces_a_fact():
    before = LongMemory(facts=("Зовут Антон", "Сестра Лена живёт в Праге"))
    moved = "Сестра Лена живёт в Берлине"
    assert update(before, facts=[moved]).facts == (*before.facts, moved)
    after = update(before, facts=[moved], facts_dropped=["сестра Лена живёт в Праге."])
    assert after.facts == ("Зовут Антон", moved)
    # Отмена без замены и ссылка на неизвестный факт.
    assert update(before, facts_dropped=[before.facts[1], "Чего не было"]).facts == ("Зовут Антон",)
    assert update(before, facts_dropped="Зовут Антон").facts == before.facts


def test_moved_and_cancelled_dates_need_an_explicit_drop():
    before = LongMemory(events=(EXAM, WEDDING))
    after = update(before, events=[{"date": "2026-12-29", "time": "12:00", "what": "экзамен"}],
                   events_dropped=[{"date": "2026-12-28", "what": "Экзамен"}])
    assert after.events == (MemoryEvent("2026-12-29", "экзамен", "12:00"), WEDDING)
    assert update(before, events_dropped=[{"date": "2027-01-05", "what": "свадьба сестры"}]).events == (EXAM,)
    # Повтор без времени не стирает известное время.
    assert update(before, events=[{"date": "2026-12-28", "what": "экзамен"}]).events == before.events


def test_a_more_detailed_wording_replaces_the_short_one():
    before = LongMemory(facts=("Работает инженером", "Любит кофе", "Живёт в Праге"))
    after = update(before, facts=["Работает инженером на заводе", "Не любит кофе", "Сестра живёт в Праге"])
    assert after.facts == ("Работает инженером на заводе", "Любит кофе", "Живёт в Праге",
                           "Не любит кофе", "Сестра живёт в Праге")
    # Краткий пересказ не вытесняет подробность, а новое отрицание не считается повтором.
    detailed = LongMemory(facts=("Любит чай, а кофе не любит",))
    assert update(detailed, facts=["Любит чай"]).facts == (*detailed.facts, "Любит чай")
    assert update(LongMemory(facts=("Работает инженером на заводе",)), facts=["Работает инженером"]).facts == (
        "Работает инженером на заводе",)


def test_overflow_keeps_the_basics_and_the_newest():
    known = tuple(f"Факт номер {i}" for i in range(MAX_FACTS))
    after = update(LongMemory(facts=known), facts=["Свежий факт"]).facts
    assert len(after) == MAX_FACTS
    assert after[0] == known[0] and after[-1] == "Свежий факт"


def test_story_event_can_be_dropped_or_refined_without_a_duplicate():
    quarrel = StoryEvent("Они поссорились", True)
    before = LongMemory(story_events=(quarrel, StoryEvent("Они встретились на вокзале", True)))
    after = update(before, story_events=[{"what": "Они поссорились из-за карты", "keep": True}])
    assert [e.what for e in after.story_events] == ["Они встретились на вокзале", "Они поссорились из-за карты"]
    # Отмена действует и тогда, когда новых событий нет.
    assert update(before, story_events=[], story_dropped=["Они поссорились."]).story_events == before.story_events[1:]


def test_request_asks_for_changes_not_for_a_full_copy():
    system = memory_update_messages(LongMemory(), [(1, "user", "привет")], TODAY)[0]["content"]
    assert "facts_dropped" in system and "events_dropped" in system and "только новые или изменившиеся" in system


def test_refresh_recovers_from_a_cut_answer(isolated_bot, monkeypatch):  # noqa: F811
    """Обрезанный ответ: без запроса на каждую реплику, меньшим пакетом и без пропуска сообщений."""
    bot, uid = isolated_bot, 7
    now = [1000.0]
    monkeypatch.setattr(bot.time, "monotonic", lambda: now[0])
    good = json.dumps({"facts": ["Любит джаз"], "summary": "Говорили о музыке."}, ensure_ascii=False)
    llm = bot.APPRAISAL_LLM = AsyncMock()
    llm.complete.return_value = good[:-9]
    bot.MEMORY.save(uid, LongMemory(facts=("Зовут Антон",)))
    ids = [bot.HISTORY.append(uid, "user", f"реплика {i}") for i in range(60)]

    async def run():
        for _ in range(5):
            await bot._refresh_long_memory(uid)
        assert llm.complete.await_count == 1
        now[0] += bot.MEMORY_RETRY_SECONDS + 1
        llm.complete.return_value = good
        await bot._refresh_long_memory(uid)
        assert llm.complete.await_count == 2
        assert bot.MEMORY.get(uid).covered_message_id == ids[39]
        assert bot.MEMORY.get(uid).facts == ("Зовут Антон", "Любит джаз")
        await bot._refresh_long_memory(uid)
        assert bot.MEMORY.get(uid).covered_message_id == ids[-1]

    asyncio.run(run())
    assert llm.complete.await_args.kwargs["max_tokens"] >= 2500


def test_a_date_is_retried_after_a_failure_without_another_cue(isolated_bot, monkeypatch):  # noqa: F811
    bot, uid = isolated_bot, 8
    now = [1000.0]
    monkeypatch.setattr(bot.time, "monotonic", lambda: now[0])
    llm = bot.APPRAISAL_LLM = AsyncMock()
    llm.complete.side_effect = RuntimeError("offline")
    bot.HISTORY.append(uid, "user", "Завтра экзамен")

    async def run():
        await bot._refresh_long_memory(uid, True)
        llm.complete.side_effect = None
        llm.complete.return_value = '{"facts": ["Сдаёт экзамен"]}'
        now[0] += bot.MEMORY_RETRY_SECONDS + 1
        last = bot.HISTORY.append(uid, "user", "Пойду спать")
        await bot._refresh_long_memory(uid, False)
        assert bot.MEMORY.get(uid).covered_message_id == last

    asyncio.run(run())


def test_refined_anchor_stays_an_anchor():
    before = LongMemory(story_events=(StoryEvent("Они поссорились", True),))
    after = update(before, story_events=[{"what": "Они поссорились из-за карты", "keep": False}])
    assert after.story_events == (StoryEvent("Они поссорились из-за карты", True),)


def test_refined_date_replaces_the_old_wording_on_the_same_day_only():
    after = update(LongMemory(events=(EXAM,)), events=[{"date": "2026-12-28", "what": "экзамен по физике"}])
    assert after.events == (MemoryEvent("2026-12-28", "экзамен по физике", "10:00"),)
    other = update(LongMemory(events=(EXAM,)), events=[{"date": "2026-12-30", "what": "экзамен по физике"}])
    assert len(other.events) == 2


def test_valid_answer_with_nothing_to_remember_moves_the_cursor():
    after = update(LongMemory(), summary="")
    assert after.is_empty and after.covered_message_id == 30
