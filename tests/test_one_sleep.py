"""Самообучение и дневник снов: один сон за ночь (ядро усыпляет, бот рассказывает сон из его отчёта)."""

from __future__ import annotations

import asyncio
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore, BrainEngine  # noqa: E402
from kristina_brain.appraisal import Appraisal  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402

import dream_diary  # noqa: E402
from brain_backend import LocalBrain  # noqa: E402
from daily_marks import DailyMarks, previous_day, sleep_key  # noqa: E402

SCOPE = "companion:onesleep"
NOON = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)  # 03:00 в Стокгольме — её тихие часы
LEARNING = replace(AI_COMPANION_PACK, language="ru", adaptive_learning=True, proactive_threshold=0.05,
                   timezone="UTC", night_hours=(23, 7))


class Session:
    def __init__(self, profile: Any = LEARNING) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.clock = FixedClock(NOON, default_tz="UTC")
        self.engine = BrainEngine(AsyncSQLiteStateStore(str(Path(self._tmp.name) / "b.db")), profile=profile,
                                  clock=self.clock)
        self.brain = LocalBrain(self.engine)
        self.saved: list[tuple[str, dict[str, Any]]] = []
        self.brain.on_auto_sleep = lambda scope, report: self.saved.append((scope, dict(report)))

    async def __aenter__(self) -> Session:
        await self.brain.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.brain.shutdown()
        self._tmp.cleanup()

    async def reply(self, reaction: str, intensity: float) -> None:
        await self.engine.ingest_message(scope_id=SCOPE, event_id=f"e{len(self.saved)}{reaction}", user_input="ответ",
                                         explicit_appraisal=Appraisal(reaction, intensity, "ответ", "keep", "t", ""))


def test_the_core_puts_her_to_sleep_once_a_night_and_hands_the_report_to_the_bot() -> None:
    async def run() -> None:
        async with Session() as s:
            await s.reply("neutral", 0.0)
            s.clock.advance(hours=4)  # кулдаун после разговора прошёл
            tick = await s.brain.heartbeat_tick(scope_id=SCOPE, commit_proactive_send=True)
            assert tick["effective_decision"]["action"] == "message"
            # Ядро 1.22: награда возможна только за подтверждённую доставку.
            await s.brain.confirm_proactive_delivery(SCOPE, reservation_id=tick["reservation_id"], delivery_id="tg:1:1")
            s.clock.advance(minutes=20)
            await s.reply("warmth", 1.0)  # тёплый быстрый ответ на её первое сообщение — награда
            assert s.saved == []  # днём ядро не спит

            s.clock.set_utc(NIGHT)
            night = await s.brain.heartbeat_tick(scope_id=SCOPE)
            assert night["learning"]["auto_sleep"]["ran"] is True
            # Сон идёт, но социальных оценок в нём нет: ответ собеседника не награда, и его
            # тон не определяет, насколько хорошо она выспится. Принцип проекта, а не ослабление.
            assert night["learning"]["auto_sleep"]["reward_signal"] == 0.0
            assert [scope for scope, _ in s.saved] == [SCOPE]
            assert s.saved[0][1]["dream_seed"] is not None  # материал для дневника снов

            s.clock.advance(hours=1)
            await s.brain.heartbeat_tick(scope_id=SCOPE)
            assert len(s.saved) == 1  # второй раз за ночь не спит

    asyncio.run(run())


def test_without_learning_the_core_does_not_sleep_on_its_own() -> None:
    async def run() -> None:
        async with Session(replace(LEARNING, adaptive_learning=False)) as s:
            await s.reply("warmth", 0.8)
            s.clock.set_utc(NIGHT)
            tick = await s.brain.heartbeat_tick(scope_id=SCOPE)
            assert "auto_sleep" not in tick["learning"] and s.saved == []

    asyncio.run(run())


class CountingBrain:
    """Мозг, который считает сны и отдаёт пустые моды."""

    def __init__(self) -> None:
        self.sleeps = 0

    async def run_sleep_consolidation(self, *, scope_id: str) -> dict[str, Any]:
        self.sleeps += 1
        return {"dream_seed": None}

    async def mode_deviations(self, scope_id: str) -> dict[str, float]:
        return {}


def _compose(brain: CountingBrain, **kw: Any) -> None:
    async def llm(messages: Any, max_tokens: int) -> str:
        return "Мне снился Лиссабон."

    asyncio.run(dream_diary.compose_dream_message(
        user_id=1, recent_history=[], available_tags=[], brain_engine=brain, call_llm=llm,
        base_system_prompt="ПЕРСОНА", **kw))


def test_the_dream_diary_does_not_add_a_second_sleep_when_the_core_sleeps() -> None:
    brain = CountingBrain()
    _compose(brain, sleep_report=None, consolidate_if_missing=False)
    assert brain.sleeps == 0  # Pro с самообучением: сна нет — рассказывает без ночного материала
    _compose(brain, sleep_report={"dream_seed": None})
    assert brain.sleeps == 0  # отчёт ночи уже есть
    _compose(brain, sleep_report=None)
    assert brain.sleeps == 1  # без самообучения (или бесплатный собеседник) — как раньше


def test_last_nights_report_counts_for_this_morning() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        marks = DailyMarks(str(Path(tmp) / "m.db"))
        marks.mark(sleep_key(SCOPE), "2026-12-01", {"dream_seed": {"x": 1}})
        assert previous_day("2026-12-02") == "2026-12-01"
        assert marks.payload(sleep_key(SCOPE), "2026-12-02") is None
        assert marks.payload(sleep_key(SCOPE), previous_day("2026-12-02")) == {"dream_seed": {"x": 1}}
