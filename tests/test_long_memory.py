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


def test_memory_preserves_story_and_ending_within_shared_budget() -> None:
    story = "Мне приснилась библиотека. " + "По полкам бежал свет. " * 54 + "Там я нашла письмо."
    letter = "Письмо начинается так. " + "в" * 5000 + "Подписано смотрителем маяка."
    messages = [
        (1, "assistant", story), (2, "user", "Чьё письмо?"),
        (3, "assistant", letter), (4, "user", "А в жизни?"), (5, "assistant", "Там пусто."),
    ]
    request = memory_update_messages(LongMemory(), messages)[1]["content"]
    entries = json.loads(request.split("Новые сообщения по порядку: ", 1)[1])
    texts = [entry["text"] for entry in entries]
    assert texts[:2] == [story, "Чьё письмо?"]
    assert texts[2].startswith("Письмо начинается так.") and " […] " in texts[2]
    assert texts[2].endswith("Подписано смотрителем маяка.")
    assert texts[3:] == ["А в жизни?", "Там пусто."]
    assert sum(map(len, texts)) <= 600 * len(messages)


# ---------- важные даты собеседника ----------

from datetime import date  # noqa: E402

from long_memory import MemoryEvent, event_lines, event_phase, has_date_cue, human_day, parse_event_time, upcoming_events  # noqa: E402

TODAY = date(2026, 12, 8)  # вторник


def test_events_are_parsed_validated_and_sorted() -> None:
    raw = json.dumps({
        "facts": ["Зовут Антон"],
        "events": [
            {"date": "2026-12-11", "what": "защита диплома"},
            {"date": "2026-12-09", "what": "собеседование\nв банке"},
            {"date": "2026-12-11", "what": "Защита диплома"},  # повтор с другим регистром
            {"date": "2026-12-01", "what": "прошедшее"},          # уже прошло
            {"date": "2028-01-01", "what": "слишком далеко"},     # дальше года
            {"date": "в пятницу", "what": "без даты"},
            {"what": "без поля даты"},
            "строка вместо объекта",
        ],
    }, ensure_ascii=False)
    updated = parse_memory_update(raw, LongMemory(), 20, today=TODAY)
    assert updated is not None
    assert updated.events == (
        MemoryEvent(day="2026-12-09", what="собеседование в банке"),
        MemoryEvent(day="2026-12-11", what="защита диплома"),
    )


def test_missing_or_empty_events_keep_previous_upcoming_ones() -> None:
    previous = LongMemory(facts=("Зовут Антон",), events=(
        MemoryEvent(day="2026-12-05", what="прошло"), MemoryEvent(day="2026-12-11", what="защита"),
    ))
    for raw in ({"facts": ["Зовут Антон"]}, {"facts": ["Зовут Антон"], "events": []}):
        updated = parse_memory_update(json.dumps(raw, ensure_ascii=False), previous, 30, today=TODAY)
        assert updated is not None and updated.events == (MemoryEvent(day="2026-12-11", what="защита"),)


def test_request_gives_today_and_message_dates_for_relative_dates() -> None:
    messages = [(1, "user", "в пятницу у меня защита", "2026-12-08T10:15:00+00:00"), (2, "assistant", "Удачи!")]
    previous = LongMemory(events=(MemoryEvent(day="2026-12-20", what="день рождения"),))
    system, user = (m["content"] for m in memory_update_messages(previous, messages, TODAY))
    assert "Сегодня: 2026-12-08 (вторник)" in user
    assert '"date": "2026-12-08 (вторник)"' in user
    assert "день рождения" in user and "2026-12-20" in user
    assert "Относительные даты" in system and "events" in system


def test_events_survive_storage_and_old_table_is_migrated() -> None:
    import sqlite3

    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "history.db")
        # таблица прошлой версии — без колонки events, с уже сохранённой памятью
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE user_memory (tg_user_id INTEGER PRIMARY KEY, facts TEXT NOT NULL DEFAULT '[]', "
                         "summary TEXT NOT NULL DEFAULT '', covered_message_id INTEGER NOT NULL DEFAULT 0, "
                         "updated_at TEXT NOT NULL)")
            conn.execute("INSERT INTO user_memory VALUES (5, '[\"Зовут Антон\"]', 'Сводка.', 12, '2026-12-01')")
        store = LongMemoryStore(db)
        assert store.get(5) == LongMemory(facts=("Зовут Антон",), summary="Сводка.", covered_message_id=12)
        with_events = LongMemory(facts=("Зовут Антон",), summary="Сводка.", covered_message_id=13,
                                 events=(MemoryEvent(day="2026-12-11", what="защита"),))
        store.save(5, with_events)
        assert LongMemoryStore(db).get(5) == with_events  # повторная миграция безопасна


def test_today_and_tomorrow_lines_for_the_reply() -> None:
    memory = LongMemory(events=(
        MemoryEvent(day="2026-12-08", what="собеседование в банке"),
        MemoryEvent(day="2026-12-09", what="перелёт в Стамбул"),
        MemoryEvent(day="2026-12-11", what="защита диплома"),
    ))
    lines = event_lines(memory, TODAY)
    assert lines[0] == "Сегодня у собеседника: собеседование в банке"
    assert lines[1] == "Завтра у собеседника: перелёт в Стамбул"
    assert len(lines) == 2  # пятница ещё не близко
    assert [e.what for _, e in upcoming_events(memory, date(2026, 12, 10))] == ["защита диплома"]


def test_memory_block_lists_upcoming_dates_only() -> None:
    memory = LongMemory(facts=("Зовут Антон",), events=(
        MemoryEvent(day="2026-12-01", what="прошло"), MemoryEvent(day="2026-12-11", what="защита диплома"),
    ))
    block = memory_block(memory, TODAY)
    assert "- Важные даты у собеседника: 11 декабря (пт) — защита диплома" in block
    assert "прошло" not in block
    assert memory_block(LongMemory(events=(MemoryEvent(day="2026-12-01", what="прошло"),)), TODAY) == ""
    assert human_day(date(2026, 1, 1)) == "1 января (чт)"


def test_date_cues_trigger_an_immediate_memory_update() -> None:
    for text in ("завтра защита", "в пятницу экзамен", "у меня день рождения 14 декабря", "I have an interview on Monday"):
        assert has_date_cue(text), text
    for text in ("привет, как дела?", "сегодня было хорошо", "среди нас кто-то спит", ""):
        assert not has_date_cue(text), text



# ---------- время события и одно событие на повод ----------

from datetime import datetime  # noqa: E402

TRAIN = MemoryEvent(day="2026-12-08", what="отъезд в Берлин на поезде", time="17:00")


def test_event_time_is_parsed_from_the_model_and_kept_in_storage() -> None:
    assert [parse_event_time(v) for v in ("17-00", "17.00", "9:05", " 17 : 00 ")] == ["17:00", "17:00", "09:05", "17:00"]
    assert [parse_event_time(v) for v in ("25:00", "17", "вечером", None, "")] == ["", "", "", "", ""]
    raw = json.dumps({"facts": ["Зовут Кристиан"], "events": [
        {"date": "2026-12-08", "time": "17-00", "what": "отъезд в Берлин на поезде"},
        {"date": "2026-12-09", "time": None, "what": "встреча с братом"},
    ]}, ensure_ascii=False)
    updated = parse_memory_update(raw, LongMemory(), 40, today=TODAY)
    assert updated is not None and updated.events == (TRAIN, MemoryEvent(day="2026-12-09", what="встреча с братом"))
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        store.save(9, updated)
        assert store.get(9).events == updated.events


def test_memory_prompt_asks_for_one_event_per_occasion_with_time() -> None:
    previous = LongMemory(events=(MemoryEvent(day="2026-12-08", what="Кристиан уезжает в Берлин."),
                                  MemoryEvent(day="2026-12-08", what="Кристиан напомнил о поезде в 17-00.")))
    system, user = (m["content"] for m in memory_update_messages(previous, [(1, "user", "ок")], TODAY))
    assert "Одно событие — один повод" in system and "объедини" in system
    assert "не как пересказ разговора" in system and '"time"' in system
    assert user.count("2026-12-08") >= 3  # обе прежние записи переданы модели для объединения


def test_phase_before_during_after() -> None:
    day = date(2026, 12, 8)
    assert event_phase(day, TRAIN, datetime(2026, 12, 8, 12, 0)) == "before"
    assert event_phase(day, TRAIN, datetime(2026, 12, 8, 16, 30)) == "during"
    assert event_phase(day, TRAIN, datetime(2026, 12, 8, 17, 50)) == "during"
    assert event_phase(day, TRAIN, datetime(2026, 12, 8, 19, 0)) == "after"
    assert event_phase(day, MemoryEvent(day="2026-12-08", what="без времени"), datetime(2026, 12, 8, 19, 0)) == ""
    assert event_phase(day, TRAIN, None) == ""


def test_lines_follow_the_time_of_the_event() -> None:
    memory = LongMemory(events=(TRAIN,))
    morning = event_lines(memory, TODAY, datetime(2026, 12, 8, 11, 0))[0]
    assert morning.startswith("Сегодня у собеседника: отъезд в Берлин на поезде в 17:00 — ещё впереди")
    assert "занят" in event_lines(memory, TODAY, datetime(2026, 12, 8, 17, 10))[0]
    evening = event_lines(memory, TODAY, datetime(2026, 12, 8, 20, 0))[0]
    assert evening.startswith("Сегодня у собеседника было: отъезд в Берлин на поезде в 17:00 — уже позади")
    tomorrow = event_lines(LongMemory(events=(MemoryEvent(day="2026-12-09", what="защита", time="10:00"),)), TODAY)
    assert tomorrow[0].startswith("Завтра у собеседника: защита в 10:00")
    assert "- Важные даты у собеседника: 8 декабря (вт) в 17:00 — отъезд в Берлин на поезде" in memory_block(memory, TODAY)


def test_events_of_one_day_are_ordered_by_time() -> None:
    memory = LongMemory(events=(MemoryEvent(day="2026-12-08", what="ужин", time="20:00"),
                                MemoryEvent(day="2026-12-08", what="без времени"),
                                MemoryEvent(day="2026-12-08", what="поезд", time="09:00")))
    assert [e.what for _, e in upcoming_events(memory, TODAY)] == ["поезд", "ужин", "без времени"]


# ---------- сцена общей истории ----------

def test_scene_survives_refresh_and_moves_only_on_explicit_change() -> None:
    previous = LongMemory(facts=("Зовут Антон",), scene="Шатёр в оазисе посреди пустыни.")
    # модель промолчала про сцену или прислала пустую — прежняя сохраняется дословно
    for raw in ({"facts": ["Зовут Антон"]}, {"facts": ["Зовут Антон"], "scene": ""}):
        updated = parse_memory_update(json.dumps(raw, ensure_ascii=False), previous, 30, today=TODAY)
        assert updated is not None and updated.scene == "Шатёр в оазисе посреди пустыни."
    # явная смена места действия — принимается
    moved = parse_memory_update(
        json.dumps({"facts": ["Зовут Антон"], "scene": "Вокзал, перрон, дождь."}, ensure_ascii=False),
        previous, 30, today=TODAY,
    )
    assert moved is not None and moved.scene == "Вокзал, перрон, дождь."


def test_scene_is_injected_into_reply_prompt_and_refresh_request() -> None:
    memory = LongMemory(facts=("Зовут Антон",), scene="Шатёр в оазисе посреди пустыни.")
    block = memory_block(memory, TODAY)
    assert "- Где они сейчас в их общей истории: Шатёр в оазисе посреди пустыни." in block
    assert block.index("Где они сейчас") < block.index("Зовут Антон")  # сцена — перед фактами
    system, user = (m["content"] for m in memory_update_messages(memory, [(1, "user", "привет")], TODAY))
    assert '"scene": "Шатёр в оазисе посреди пустыни."' in user
    assert "scene" in system and "Сны и фантазии сцену не меняют" in system
    # сцена живёт и без фактов
    assert "Шатёр" in memory_block(LongMemory(scene="Шатёр в оазисе."), TODAY)


def test_scene_survives_storage_and_old_table_is_migrated() -> None:
    import sqlite3

    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "history.db")
        # таблица прошлой версии — без колонки scene, с уже сохранённой памятью
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE user_memory (tg_user_id INTEGER PRIMARY KEY, facts TEXT NOT NULL DEFAULT '[]', "
                         "summary TEXT NOT NULL DEFAULT '', covered_message_id INTEGER NOT NULL DEFAULT 0, "
                         "updated_at TEXT NOT NULL, events TEXT NOT NULL DEFAULT '[]')")
            conn.execute("INSERT INTO user_memory VALUES (5, '[]', 'Сводка.', 12, '2026-12-01', '[]')")
        store = LongMemoryStore(db)
        assert store.get(5).scene == ""  # миграция добавила колонку
        with_scene = LongMemory(facts=("Зовут Антон",), summary="Сводка.", covered_message_id=13,
                                scene="Шатёр в оазисе посреди пустыни.")
        store.save(5, with_scene)
        assert LongMemoryStore(db).get(5) == with_scene  # повторная миграция безопасна


# ---------- ключевые события общей истории (story_events) ----------

from long_memory import StoryEvent  # noqa: E402

SHELTER = StoryEvent(what="Они нашли шатёр посреди пустыни и остались в нём.", keep=True)
PROMISE = StoryEvent(what="Он обещал не уезжать до полнолуния.", keep=True)
TEA = StoryEvent(what="Он сварил чай на костре.", keep=False)


def test_story_events_survive_refresh_when_the_model_silences() -> None:
    previous = LongMemory(facts=("Зовут Антон",), story_events=(SHELTER, PROMISE, TEA))
    # модель промолчала про события или прислала пустой список — прежние сохраняются целиком
    for raw in ({"facts": ["Зовут Антон"]}, {"facts": ["Зовут Антон"], "story_events": []}):
        updated = parse_memory_update(json.dumps(raw, ensure_ascii=False), previous, 30, today=TODAY)
        assert updated is not None and updated.story_events == (SHELTER, PROMISE, TEA)
    # вернула часть списка без опорных — опорные восстанавливаются, неопорные уходят
    partial = parse_memory_update(json.dumps(
        {"facts": ["Зовут Антон"], "story_events": [{"what": "Они увидели верблюдов.", "keep": False}]},
        ensure_ascii=False), previous, 30, today=TODAY)
    assert partial is not None
    assert partial.story_events == (SHELTER, PROMISE, StoryEvent(what="Они увидели верблюдов."))


def test_story_events_merge_old_and_new_in_order() -> None:
    raw = json.dumps({"facts": ["Зовут Антон"], "story_events": [
        {"what": "Они поссорились из-за карты.", "keep": True},
        {"what": "Она принесла воды.", "keep": False},
    ]}, ensure_ascii=False)
    updated = parse_memory_update(raw, LongMemory(story_events=(SHELTER,)), 30, today=TODAY)
    assert updated is not None
    assert updated.story_events == (SHELTER, StoryEvent(what="Они поссорились из-за карты.", keep=True),
                                    StoryEvent(what="Она принесла воды."))
    assert all("\n" not in e.what and len(e.what) <= 120 for e in updated.story_events)
    assert len(parse_memory_update(json.dumps({"facts": [], "story_events": [
        {"what": f"событие {i}", "keep": i % 2 == 0} for i in range(40)]}, ensure_ascii=False),
        LongMemory(), 7).story_events) == 20  # потолок


def test_keep_story_events_survive_overflow_trim() -> None:
    kept = tuple(StoryEvent(what=f"опорное {i}", keep=True) for i in range(18))
    raw = json.dumps({"facts": ["Зовут Антон"], "story_events": [
        {"what": f"мелочь {i}", "keep": False} for i in range(10)]}, ensure_ascii=False)
    updated = parse_memory_update(raw, LongMemory(story_events=kept), 30, today=TODAY)
    assert updated is not None and len(updated.story_events) == 20
    assert updated.story_events[:18] == kept  # опорные целы, мелочь урезана


def test_non_keep_story_events_trim_oldest_first() -> None:
    # модель вернула больше потолка: режутся самые старые неопорные, опорное в начале цело
    items = [{"what": "опорное в начале", "keep": True}] + [
        {"what": f"мелочь {i}", "keep": False} for i in range(21)]
    raw = json.dumps({"facts": ["Зовут Антон"], "story_events": items}, ensure_ascii=False)
    updated = parse_memory_update(raw, LongMemory(), 30, today=TODAY)
    assert updated is not None and len(updated.story_events) == 20
    assert updated.story_events[0] == StoryEvent(what="опорное в начале", keep=True)
    whats = [e.what for e in updated.story_events]
    assert "мелочь 0" not in whats and "мелочь 1" not in whats  # старые ушли первыми
    assert "мелочь 2" in whats and "мелочь 20" in whats
    # прежние неопорные события, пропущенные моделью, курируются ею и не восстанавливаются
    previous = LongMemory(story_events=(StoryEvent(what="старая мелочь"),))
    kept = parse_memory_update(json.dumps({"facts": ["Зовут Антон"], "story_events": [
        {"what": "свежая мелочь", "keep": False}]}, ensure_ascii=False), previous, 30, today=TODAY)
    assert kept is not None and kept.story_events == (StoryEvent(what="свежая мелочь"),)


def test_explicit_drop_replaces_a_story_event() -> None:
    previous = LongMemory(story_events=(SHELTER, PROMISE))
    raw = json.dumps({"facts": ["Зовут Антон"], "story_events": [
        {"what": "Они покинули шатёр и ушли к морю.", "keep": True}],
        "story_dropped": [SHELTER.what]}, ensure_ascii=False)
    updated = parse_memory_update(raw, previous, 30, today=TODAY)
    assert updated is not None
    assert updated.story_events == (PROMISE, StoryEvent(what="Они покинули шатёр и ушли к морю.", keep=True))
    # без story_dropped прежнее опорное событие не исчезает молча
    silent = parse_memory_update(json.dumps({"facts": ["Зовут Антон"], "story_events": [
        {"what": "Они покинули шатёр и ушли к морю.", "keep": True}]}, ensure_ascii=False),
        previous, 30, today=TODAY)
    assert silent is not None and SHELTER in silent.story_events


def test_story_events_are_injected_after_scene_and_before_facts() -> None:
    memory = LongMemory(facts=("Зовут Антон",), scene="Шатёр в оазисе посреди пустыни.",
                        story_events=(SHELTER, PROMISE))
    block = memory_block(memory, TODAY)
    assert "- Что между ними было (ключевые события их общей истории):" in block
    assert "  — " + SHELTER.what in block
    assert block.index("Где они сейчас") < block.index("Что между ними было") < block.index("Зовут Антон")
    assert "Что между ними было" not in memory_block(LongMemory(facts=("Зовут Антон",)), TODAY)
    system, user = (m["content"] for m in memory_update_messages(memory, [(1, "user", "привет")], TODAY))
    assert '"what": "Они нашли шатёр посреди пустыни и остались в нём."' in user
    assert "story_events" in system and "story_dropped" in system


def test_story_events_survive_storage_and_old_table_is_migrated() -> None:
    import sqlite3
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "history.db")
        # таблица прошлой версии — без колонки story_events, с уже сохранённой памятью
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE user_memory (tg_user_id INTEGER PRIMARY KEY, facts TEXT NOT NULL DEFAULT '[]', "
                         "summary TEXT NOT NULL DEFAULT '', covered_message_id INTEGER NOT NULL DEFAULT 0, "
                         "updated_at TEXT NOT NULL, events TEXT NOT NULL DEFAULT '[]', "
                         "scene TEXT NOT NULL DEFAULT '')")
            conn.execute("INSERT INTO user_memory VALUES (5, '[]', 'Сводка.', 12, '2026-12-01', '[]', 'Шатёр.')")
        store = LongMemoryStore(db)
        assert store.get(5).story_events == ()  # миграция добавила колонку
        with_story = LongMemory(summary="Сводка.", covered_message_id=13, scene="Шатёр.",
                                story_events=(SHELTER, PROMISE))
        store.save(5, with_story)
        assert LongMemoryStore(db).get(5) == with_story  # повторная миграция безопасна


# ---------- сводка: конкретика вместо шаблона ----------

def test_summary_prompt_forbids_template_phrases_and_restatement() -> None:
    system = memory_update_messages(LongMemory(), [(1, "user", "привет")], TODAY)[0]["content"]
    # шаблонные фразы названы дефектом и запрещены
    assert "углубляют чувства" in system and "дефект пустой сводки" in system
    # требуется конкретика, а не общие слова
    assert "Пиши конкретикой: имена, места, факты" in system
    # сводка не пересказывает сцену и события — они уже записаны отдельно
    assert "Не пересказывай сцену и story_events" in system
    # конкретика прежней сводки сохраняется, пока не опровергнута
    assert "Сохраняй конкретику прежней сводки" in system
    # сны помечаются как сны, причины событий живут в story_events
    assert "помечай сны и фантазии как сны" in system
    assert "формулируй событие с причиной" in system
