"""Первое сообщение проходит путь целиком: слот ядра, отправка в Telegram, квитанция или отмена."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, Forbidden, TimedOut

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore, BrainEngine  # noqa: E402
from kristina_brain.appraisal import Appraisal  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402

from brain_backend import LocalBrain  # noqa: E402
from test_cloud_brain import SCOPE as CLOUD_SCOPE  # noqa: E402
from test_cloud_brain import cloud_brain  # noqa: E402
from test_companion_appraisal import isolated_bot  # noqa: E402, F401

UID = 77
PROFILE = replace(AI_COMPANION_PACK, language="ru", adaptive_learning=True, proactive_threshold=0.05,
                  timezone="UTC", night_hours=(23, 7), enable_slow_modes_in_decisions=False)


class Chat:
    """Бот с настоящим ядром; Telegram и модель подменены."""

    def __init__(self, bot, tmp_path) -> None:
        self.bot = bot
        self.clock = FixedClock(datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc), default_tz="UTC")
        self.engine = BrainEngine(AsyncSQLiteStateStore(str(tmp_path / "brain.db")), profile=PROFILE, clock=self.clock)
        self.scope = f"companion:{bot.hash_telegram_user(UID)}"
        self.telegram = AsyncMock(return_value=SimpleNamespace(message_id=501))
        self.app = SimpleNamespace(bot=SimpleNamespace(send_message=self.telegram))

    async def __aenter__(self) -> Chat:
        self.bot.BRAIN = LocalBrain(self.engine)
        await self.bot.BRAIN.start()
        self.bot._call_llm = AsyncMock(return_value="Дописала главу и вспомнила о тебе.")
        self.bot.HISTORY.hours_since_last_user_message = lambda uid: 5.0
        self.bot.HISTORY.append(UID, "user", "До вечера!")
        await self.user("e1", "neutral", 0.0)
        self.clock.advance(hours=5)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.bot.BRAIN.shutdown()

    async def user(self, event_id: str, reaction: str, intensity: float) -> dict:
        return await self.engine.ingest_message(
            scope_id=self.scope, event_id=event_id, user_input="ответ",
            explicit_appraisal=Appraisal(reaction, intensity, "ответ", "keep", "t", ""))

    async def tick(self) -> bool:
        return await self.bot._send_proactive_if_due(self.app, UID, self.bot.HISTORY.recent(UID, limit=10))

    async def contact(self):
        return await self.engine.store.get_proactive_contact(self.scope)

    async def rewards(self) -> int:
        return (await self.engine.get_learning_status(self.scope))["pending_outcomes"]


@pytest.fixture
def chat(isolated_bot, tmp_path):  # noqa: F811
    return Chat(isolated_bot, tmp_path)


def test_a_delivered_message_is_confirmed_and_the_reply_teaches(chat) -> None:
    async def run() -> None:
        async with chat:
            assert await chat.tick() is True
            contact = await chat.contact()
            assert contact.status == "delivered" and contact.delivery_id == f"tg:{UID}:501"
            chat.clock.advance(minutes=20)
            await chat.user("e2", "warmth", 1.0)
            assert await chat.rewards() == 1

    asyncio.run(run())


@pytest.mark.parametrize("error", [Forbidden("bot was blocked by the user"), BadRequest("chat not found")])
def test_a_definite_failure_releases_the_slot_and_teaches_nothing(chat, error) -> None:
    async def run() -> None:
        async with chat:
            chat.telegram.side_effect = error
            with pytest.raises(type(error)):
                await chat.tick()
            assert (await chat.contact()).status == "cancelled"
            chat.clock.advance(minutes=20)
            await chat.user("e2", "warmth", 1.0)
            assert await chat.rewards() == 0

    asyncio.run(run())


def test_a_lost_connection_is_neither_confirmed_nor_cancelled(chat) -> None:
    async def run() -> None:
        async with chat:
            chat.telegram.side_effect = TimedOut()
            with pytest.raises(TimedOut):
                await chat.tick()
            assert (await chat.contact()).status == "pending"

    asyncio.run(run())


def test_a_draft_that_became_stale_or_failed_to_generate_releases_the_slot(chat) -> None:
    async def run() -> None:
        async with chat:
            async def late(messages, max_tokens):
                chat.bot.HISTORY.append(UID, "user", "Я тут!")
                return "Уже неактуально."

            chat.bot._call_llm = late
            assert await chat.tick() is False
            chat.telegram.assert_not_awaited()
            assert (await chat.contact()).status == "cancelled"

            await chat.user("e2", "neutral", 0.0)
            chat.clock.advance(hours=25)
            chat.clock.set_utc(chat.clock.now_utc().replace(hour=14))
            chat.bot._call_llm = AsyncMock(side_effect=RuntimeError("LLM down"))
            with pytest.raises(RuntimeError):
                await chat.tick()
            chat.bot._call_llm.assert_awaited()
            assert (await chat.contact()).status == "cancelled"

    asyncio.run(run())


def test_a_failed_receipt_does_not_lose_the_delivered_message(chat) -> None:
    async def run() -> None:
        async with chat:
            chat.bot.BRAIN.confirm_proactive_delivery = AsyncMock(side_effect=RuntimeError("database is locked"))
            assert await chat.tick() is True
            assert chat.bot.HISTORY.recent(UID, limit=1)[0]["content"] == "Дописала главу и вспомнила о тебе."

    asyncio.run(run())


def test_the_event_reminder_confirms_its_own_slot(chat, monkeypatch) -> None:
    async def run() -> None:
        async with chat:
            event = SimpleNamespace(what="экзамен", label="экзамен")
            monkeypatch.setattr(chat.bot, "_user_now", lambda ctx: chat.clock.now_utc())
            monkeypatch.setattr(chat.bot, "upcoming_events", lambda memory, today: [(today, event)])
            monkeypatch.setattr(chat.bot, "event_phase", lambda day, item, now: "before")
            monkeypatch.setattr(chat.bot, "event_lines", lambda *a: ())
            monkeypatch.setattr(chat.bot, "silence_reason", AsyncMock(return_value=""))
            assert await chat.bot._send_event_reminder_if_due(chat.app, UID, chat.bot.HISTORY.recent(UID)) is True
            assert (await chat.contact()).status == "delivered"

    asyncio.run(run())


def test_the_cloud_accepts_the_same_receipts() -> None:
    from brainengine import BrainHTTPError

    async def run() -> None:
        async with cloud_brain() as brain:
            slot = await brain.claim_proactive_slot(CLOUD_SCOPE)
            assert slot["claimed"] is True
            ids = {"reservation_id": slot["reservation_id"], "delivery_id": "tg:1:2"}
            assert (await brain.confirm_proactive_delivery(CLOUD_SCOPE, **ids))["applied"] is True
            assert (await brain.confirm_proactive_delivery(CLOUD_SCOPE, **ids))["duplicate"] is True
            with pytest.raises(BrainHTTPError):  # доставленное отменить нельзя
                await brain.cancel_proactive_slot(CLOUD_SCOPE, reservation_id=slot["reservation_id"])

            other = await brain.claim_proactive_slot("companion:other")
            done = await brain.cancel_proactive_slot("companion:other", reservation_id=other["reservation_id"])
            assert done["applied"] is True

    asyncio.run(run())


@pytest.mark.parametrize(("hours", "outcome"), [(2, "replied"), (5, "ignored")])
def test_her_profile_takes_only_an_early_message_for_an_answer(chat, hours, outcome) -> None:
    """Сообщение о своём через полдня — не ответ на её первое сообщение."""
    async def run() -> None:
        async with chat:
            window = chat.bot._build_companion_profile().learning_reply_window_hours
            chat.engine.profile = replace(PROFILE, learning_reply_window_hours=window)
            chat.engine._forget_characters()
            assert await chat.tick() is True
            chat.clock.advance(hours=hours)
            result = await chat.user("e2", "warmth", 1.0)
            assert result["learning_outcome"]["outcome"] == outcome

    asyncio.run(run())


def test_the_cloud_gets_her_reply_window(isolated_bot) -> None:  # noqa: F811
    async def run() -> None:
        async with cloud_brain(profile=isolated_bot._build_companion_profile()) as brain:
            character = await brain.client.get_character("__default__")
            assert character["effective"]["learning_reply_window_hours"] == 3.0

    asyncio.run(run())
