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
from brain_backend import LocalBrain  # noqa: E402
from kristina_brain.appraisal import Appraisal  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402

from brain_context import format_brain_context  # noqa: E402
from kristina_life import (  # noqa: E402
    LIFE_SCOPE,
    SEED_DRAFT,
    OUTCOME_MODE_DELTAS,
    advance_draft,
    current_draft_line,
    draft_day_line,
    ensure_seed_draft,
    feel_draft_day,
    intention_line,
    PEOPLE_SCOPE,
    life_block,
    load_biography,
    load_people,
    parse_people_story,
    people_day_line,
    recent_people_stories,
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
        self.brain = LocalBrain(self.engine)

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
            assert await current_draft_line(s.brain) == ""
            assert await ensure_seed_draft(s.brain) is True
            assert await ensure_seed_draft(s.brain) is False
            line = await current_draft_line(s.brain)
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
            day = await advance_draft(s.brain, llm, "- Тебе 25.")
            assert day == {"title": SEED_DRAFT["title"], "status_note": "черновик — переписала начало",
                           "outcome": "progress", "feeling": "", "people": None}  # без outcome — обычный рабочий день
            assert "переписала начало" in await current_draft_line(s.brain)
            assert len(await s.engine.get_artifacts(LIFE_SCOPE, limit=5)) == 1  # тот же текст обновлён
            assert SEED_DRAFT["title"] in llm.calls[0][1]["content"]
            assert "- Тебе 25." in llm.calls[0][0]["content"]

            s.clock.advance(hours=24)
            assert await advance_draft(s.brain, _llm("я не JSON"), "") is None
            assert "переписала начало" in await current_draft_line(s.brain)  # текст остался прежним

            s.clock.advance(hours=24)
            new_text = {"title": "Город, где рано темнеет", "excerpt": "В три часа дня здесь уже зажигают окна.",
                        "status_note": "только начала", "outcome": "progress", "feeling": "Новое всегда пугает."}
            day = await advance_draft(s.brain, _llm(new_text), "")
            assert day is not None and day["feeling"] == "Новое всегда пугает."
            assert "Город, где рано темнеет" in await current_draft_line(s.brain)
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
            thought = await think_over_intention(s.brain, SCOPE, llm, "- Тебе 25.", recent)
            assert thought.startswith("Вспомнила паром")
            assert "Фарерские острова" in llm.calls[0][1]["content"]
            assert "Собеседник: хочу весной" in llm.calls[0][1]["content"]

            done = await s.engine.intentions.list_for_scope(SCOPE, limit=3)
            line = intention_line(done, s.clock.now_utc())
            assert line.startswith("Между разговорами она думала о теме «Фарерские острова»: Вспомнила паром")

            # мысль попадает в блок состояния
            block = format_brain_context({"fast_state": {}}, None, extra_lines=(line, ""))
            assert "- Между разговорами она думала о теме «Фарерские острова»" in block

            # второй раз обдумывать нечего
            assert await think_over_intention(s.brain, SCOPE, llm, "", recent) == ""
            assert len(llm.calls) == 1

            # через сутки мысль уже не свежая и в промпт не идёт
            assert intention_line(done, s.clock.now_utc() + timedelta(hours=25)) == ""

    asyncio.run(run())


def test_failed_thinking_closes_the_intention_and_frees_the_slot() -> None:
    async def run() -> None:
        async with Session() as s:
            await s.engine.ingest_message(scope_id=SCOPE, event_id="m1", user_input="тема один",
                                          explicit_appraisal=_open_topic("тема один"))
            assert await think_over_intention(s.brain, SCOPE, _llm(RuntimeError("LLM упал")), "", []) == ""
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


# ---------- день с текстом как событие для состояния ----------


def test_draft_update_carries_the_days_outcome_and_feeling() -> None:
    raw = json.dumps({"title": "Паромы", "excerpt": "Отрывок.", "status_note": "отправила редактору",
                      "outcome": "FINISHED", "feeling": "Дописала!\nНе верю."}, ensure_ascii=False)
    update = parse_draft_update(raw)
    assert update is not None and update["outcome"] == "finished" and update["feeling"] == "Дописала! Не верю."
    odd = parse_draft_update(json.dumps({"title": "Т", "excerpt": "О", "status_note": "С", "outcome": "отлично"}))
    assert odd is not None and odd["outcome"] == "progress"


def test_draft_prompt_asks_for_outcome_and_allows_bad_days() -> None:
    from kristina_life import draft_update_messages

    user = draft_update_messages("", {"title": "Т", "excerpt": "О", "status_note": "С"})[1]["content"]
    assert "outcome" in user and "stuck" in user and "finished" in user and "feeling" in user
    assert "не каждый удачный" in user


def test_draft_day_line_for_the_prompt() -> None:
    line = draft_day_line({"outcome": "stuck", "feeling": "Третий раз переписываю абзац."})
    assert line.startswith("Сегодня текст сегодня не идёт") is False  # без задвоения «сегодня»
    assert line.startswith("Сегодня текст не идёт: «Третий раз переписываю абзац.»")
    assert "к собеседнику не относится" in line
    assert draft_day_line({"outcome": "finished"}).startswith("Сегодня дописала текст и отправила редактору (")
    assert draft_day_line(None) == "" and draft_day_line({"outcome": "unknown"}) == ""
    assert "Сегодня текст движется" in life_block("", "", {"outcome": "progress"})


async def _felt(outcome: str) -> tuple[dict[str, float], dict[str, float], dict[str, Any]]:
    """Состояние до и после события: (быстрые оси до, после, отклонения мод после)."""
    async with Session() as s:
        await s.engine.ingest_message(scope_id=SCOPE, event_id="m1", user_input="привет",
                                      explicit_appraisal=Appraisal(reaction="neutral", intensity=0.3, source_quote="",
                                                                   interest_action="keep", topic="t", reflection=""))
        before = dict((await s.engine.emotions.get_emotional_state(SCOPE))["state"])
        modes_before = {m.name: m.deviation for m in (await s.engine.modes.snapshot(SCOPE)).values()}
        assert await feel_draft_day(s.brain, SCOPE, {"outcome": outcome, "feeling": "так себе день"}) is True
        fast = await s.engine.emotions.get_emotional_state(SCOPE)
        modes_after = {m.name: m.deviation for m in (await s.engine.modes.snapshot(SCOPE)).values()}
        delta = {k: round(modes_after[k] - modes_before[k], 3) for k in modes_after}
        return before, dict(fast["state"]), {"modes": delta, "recent": fast["recent_experiences"]}


def test_finished_text_makes_her_glad_and_confident() -> None:
    before, after, extra = asyncio.run(_felt("finished"))
    assert after["happiness"] > before["happiness"]
    assert extra["modes"]["agency_exec"] > 0.04 and extra["modes"]["self_critique"] < -0.03
    assert extra["recent"][-1]["reflection"] == "Про свой текст: так себе день"


def test_stuck_text_shows_as_self_doubt_not_as_distance_from_the_user() -> None:
    before, after, extra = asyncio.run(_felt("stuck"))
    assert after["anxiety"] > before["anxiety"]
    assert after["irritation"] <= before["irritation"] + 0.001  # не раздражение на собеседника
    assert extra["modes"]["self_critique"] > 0.05
    for relationship_mode in ("withdrawal_147", "abandonment_wound", "social_overload", "invisibility_wound", "empathy_963"):
        assert abs(extra["modes"][relationship_mode]) < 0.001, relationship_mode


def test_stuck_day_changes_hints_but_not_the_form_of_the_reply() -> None:
    from brain_context import axis_baseline, format_brain_context, snapshot_for_prompt

    async def run() -> str:
        async with Session() as s:
            await s.engine.ingest_message(scope_id=SCOPE, event_id="m1", user_input="привет",
                                          explicit_appraisal=Appraisal(reaction="neutral", intensity=0.3, source_quote="",
                                                                       interest_action="keep", topic="t", reflection=""))
            await feel_draft_day(s.brain, SCOPE, {"outcome": "stuck", "feeling": "Не идёт."})
            snap = await snapshot_for_prompt(s.brain, SCOPE)
            snap["response_pacing"] = {"verbosity_hint": "balanced"}
            return format_brain_context(snap, None, baseline=axis_baseline(s.brain))

    block = asyncio.run(run())
    assert "недовольна собой" in block
    assert "сдержаннее и короче обычного" not in block and "держит дистанцию" not in block


def test_unknown_outcome_changes_nothing() -> None:
    async def run() -> None:
        async with Session() as s:
            assert await feel_draft_day(s.brain, SCOPE, {"outcome": "?"}) is False
            assert await feel_draft_day(s.brain, SCOPE, None) is False

    asyncio.run(run())


def test_mode_deltas_never_touch_relationship_modes() -> None:
    relationship = {"withdrawal_147", "abandonment_wound", "social_overload", "invisibility_wound", "empathy_963", "crisis_957"}
    for deltas in OUTCOME_MODE_DELTAS.values():
        assert not relationship & set(deltas)



# ---------- люди в её жизни ----------

PEOPLE_FILE = ROOT / "kristina_people.md"


def test_people_file_gives_names_and_descriptions() -> None:
    text, names = load_people(PEOPLE_FILE)
    assert names == ("Магнус", "Ингрид", "Юсеф")
    assert "редактор" in text and "подруга" in text and "бариста" in text
    assert load_people(ROOT / "нет-такого-файла.md") == ("", ())


def test_people_story_is_validated_against_known_names() -> None:
    names = ("Магнус", "Ингрид", "Юсеф")
    assert parse_people_story({"who": "Ингрид", "what": "Опять переезжает,\nзвала помогать.", "tone": "BAD"}, names) == {
        "who": "Ингрид", "what": "Опять переезжает, звала помогать.", "tone": "bad"}
    assert parse_people_story({"who": "Магнусу", "what": "Позвонил.", "tone": "?"}, names)["who"] == "Магнус"
    assert parse_people_story({"who": "Оскар", "what": "Новый человек."}, names) is None  # выдуманный
    assert parse_people_story({"who": "Ингрид", "what": ""}, names) is None
    assert parse_people_story(None, names) is None
    assert parse_people_story({"who": "Кто угодно", "what": "Без списка имён — принимаем."})["tone"] == "neutral"


def test_daily_prompt_includes_people_and_their_recent_stories() -> None:
    from kristina_life import draft_update_messages

    text, _ = load_people(PEOPLE_FILE)
    history = [{"day": "2026-12-07", "who": "Ингрид", "what": "Решила переехать в Гётеборг.", "tone": "neutral"}]
    system, user = (m["content"] for m in draft_update_messages("- Тебе 25.", {"title": "Т"}, text, history))
    assert "Люди в твоей жизни" in system and "Магнус" in system
    assert "people" in user and "В большинстве дней ничего особенного" in user and "Продолжай их истории" in user
    assert "2026-12-07 Ингрид: Решила переехать в Гётеборг." in user
    plain = draft_update_messages("", {"title": "Т"})[1]["content"]
    assert "people" not in plain  # без файла людей модель о них не спрашивают


def test_advance_draft_stores_the_story_and_continues_it_next_day() -> None:
    async def run() -> None:
        async with Session() as s:
            text, names = load_people(PEOPLE_FILE)
            day1 = {"title": "Паромы", "excerpt": "Отрывок.", "status_note": "черновик", "outcome": "progress",
                    "people": {"who": "Ингрид", "what": "Решила переехать в Гётеборг.", "tone": "neutral"}}
            result = await advance_draft(s.brain, _llm(day1), "", text, names)
            assert result["people"] == {"who": "Ингрид", "what": "Решила переехать в Гётеборг.", "tone": "neutral"}
            s.clock.advance(hours=24)
            llm = _llm({**day1, "people": {"who": "Ингрид", "what": "Передумала, остаётся.", "tone": "good"}})
            await advance_draft(s.brain, llm, "", text, names)
            assert "Решила переехать в Гётеборг." in llm.calls[0][1]["content"]  # вчерашняя история передана
            stories = await recent_people_stories(s.brain)
            assert [st["what"] for st in stories] == ["Передумала, остаётся.", "Решила переехать в Гётеборг."]
            s.clock.advance(hours=24)
            quiet = await advance_draft(s.brain, _llm({**day1, "people": None}), "", text, names)
            assert quiet["people"] is None
            assert len(await s.engine.get_artifacts(PEOPLE_SCOPE, limit=10)) == 2  # тихий день ничего не пишет

    asyncio.run(run())


def test_life_block_shows_people_today_and_recently() -> None:
    text, _ = load_people(PEOPLE_FILE)
    today = {"who": "Магнус", "what": "Вернул текст с пометками красной ручкой.", "tone": "neutral"}
    earlier = [today, {"who": "Ингрид", "what": "Передумала переезжать.", "tone": "good"}]
    block = life_block("- Тебе 25.", "", {"outcome": "progress", "people": today}, text, earlier)
    assert "Люди в твоей жизни:" in block and "- Юсеф — бариста" in block
    assert "- Новость от близких — Магнус: «Вернул текст с пометками красной ручкой.»" in block
    assert "- Недавно у близких: Ингрид: Передумала переезжать." in block
    assert block.count("Вернул текст") == 1  # сегодняшняя история не дублируется в «недавно»
    assert people_day_line(None) == ""


def test_good_and_bad_news_change_only_her_fast_state() -> None:
    async def felt(tone: str) -> tuple[dict, dict, dict]:
        async with Session() as s:
            await s.engine.ingest_message(scope_id=SCOPE, event_id="m1", user_input="привет",
                                          explicit_appraisal=Appraisal(reaction="neutral", intensity=0.3, source_quote="",
                                                                       interest_action="keep", topic="t", reflection=""))
            before = dict((await s.engine.emotions.get_emotional_state(SCOPE))["state"])
            modes_before = {m.name: m.deviation for m in (await s.engine.modes.snapshot(SCOPE)).values()}
            story = {"who": "Ингрид", "what": "Попала в больницу, но всё обошлось.", "tone": tone}
            assert await feel_draft_day(s.brain, SCOPE, {"outcome": "none", "people": story}) is True
            fast = await s.engine.emotions.get_emotional_state(SCOPE)
            modes_after = {m.name: m.deviation for m in (await s.engine.modes.snapshot(SCOPE)).values()}
            return before, dict(fast["state"]), {"modes": {k: modes_after[k] - modes_before[k] for k in modes_after},
                                                 "recent": fast["recent_experiences"]}

    before, after, extra = asyncio.run(felt("bad"))
    assert after["anxiety"] > before["anxiety"]
    assert extra["recent"][-1]["reflection"] == "Ингрид — Попала в больницу, но всё обошлось."
    assert all(abs(v) < 0.001 for v in extra["modes"].values())  # медленные моды не тронуты
    before, after, _ = asyncio.run(felt("good"))
    assert after["happiness"] > before["happiness"]

    async def neutral() -> bool:
        async with Session() as s:
            return await feel_draft_day(s.brain, SCOPE, {"outcome": "none", "people": {"who": "Юсеф", "what": "Новый сорт кофе.", "tone": "neutral"}})

    assert asyncio.run(neutral()) is False  # нейтральная новость состояние не меняет
