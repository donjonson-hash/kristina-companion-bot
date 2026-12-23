"""Облачный мозг (ADR-0005): тот же сценарий разговора, мыслей, жизни и тишины через облако BrainEngine.

Облако поднимается в процессе (ASGI, без сети) из установленного kristina-brain-core; бот
обращается к нему через SDK `brainengine`, как на сервере по 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from brainengine import AsyncBrainEngine  # noqa: E402
from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore  # noqa: E402
from kristina_brain.control_plane import create_control_plane_app  # noqa: E402

from brain_backend import CloudBrain, create_brain  # noqa: E402
from brain_context import axis_baseline, claim_proactive_slot, describe_state, format_brain_context, silence_reason  # noqa: E402
from brain_context import mode_deviations, snapshot_for_prompt  # noqa: E402
from companion_appraisal import CompanionAppraiser  # noqa: E402
from kristina_life import (  # noqa: E402
    OUTCOME_MODE_DELTAS,
    current_draft_line,
    ensure_seed_draft,
    feel_draft_day,
    intention_line,
    think_over_intention,
)

SCOPE = "companion:cloudtest"
PROFILE = replace(AI_COMPANION_PACK, persona_id="kristina_affection", display_name="Кристина", language="ru",
                  enable_slow_modes_in_decisions=True)
LISBON = {
    "reaction": "curiosity",
    "intensity": 0.8,
    "reflection": "Интересно, что его держит дома.",
    "user_affect": "мечтательный",
    "user_need": "talk",
    "topic": "переезд в Лиссабон",
    "source_quote": "хочу в Лиссабон",
    "interest_action": "open",
    "aimed_at_kristina": None,
    "detected_timezone": "Europe/Lisbon",
}


class FakeLLM:
    def __init__(self, reply: Any) -> None:
        self.reply = reply

    async def complete(self, messages: Any, **kwargs: Any) -> str:
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply, ensure_ascii=False)


@asynccontextmanager
async def cloud_brain(appraisal: Any = LISBON, profile: Any = PROFILE) -> AsyncIterator[CloudBrain]:
    for key in ("BRAIN_CONTROL_NO_AUTH", "BRAIN_CONTROL_API_KEY"):
        os.environ.pop(key, None)
    with tempfile.TemporaryDirectory() as tmp:
        app = create_control_plane_app(store=AsyncSQLiteStateStore(str(Path(tmp) / "cloud.db")), api_key="master")
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://cloud") as admin:
                r = await admin.post("/v1/admin/tenants", headers={"X-API-Key": "master"},
                                     json={"tenant_id": "kristina_affection"})
                key = r.json()["api_key"]
            client = AsyncBrainEngine(api_key=key, base_url="http://cloud", transport=transport)
            from kristina_brain import SystemClock

            brain = CloudBrain(
                client,
                profile=profile,
                appraiser=CompanionAppraiser(FakeLLM(appraisal), profile=profile, clock=SystemClock(profile.timezone)),
                life_store=AsyncSQLiteStateStore(str(Path(tmp) / "life.db")),
            )
            await brain.start()
            try:
                yield brain
            finally:
                await brain.shutdown()


def test_a_conversation_turn_reaches_the_cloud_brain_with_her_own_appraisal() -> None:
    async def run() -> None:
        from unittest.mock import AsyncMock

        async with cloud_brain({**LISBON, "source_quote": "переехать в Лиссабон"}) as brain:
            llm = brain.appraiser.llm
            llm.complete = AsyncMock(wraps=llm.complete)
            summary = "Вместе выбирали район у воды."
            res, counterpart = await brain.ingest_turn(SCOPE, "tg:1", "Хочу переехать в Лиссабон",
                                                       state_lines=["в хорошем настроении"], summary=summary,
                                                       episodes=[{"Тогда собеседник": "дом у причала"}])
            assert summary in llm.complete.await_args.args[0][1]["content"]
            assert "дом у причала" in llm.complete.await_args.args[0][1]["content"]
            assert counterpart is not None and counterpart.source_quote == "переехать в Лиссабон"
            assert res["appraisal"]["interest_action"] == "open"
            assert res["event_applied"] is True and res["scheduled_intention_id"]
            assert counterpart is not None and counterpart.affect == "мечтательный"
            assert (await brain.get_world_context(scope_id=SCOPE))["counterparty_timezone"] == "Europe/Lisbon"

            snapshot = await snapshot_for_prompt(brain, SCOPE)
            assert snapshot["fast_state"]["for_llm"].startswith("Локальное время")  # language="ru" в персонаже
            assert snapshot["fatigue"]["level"] in ("rested", "steady") and res["fatigue"]["level"]
            assert len(snapshot["dominant_modes"]) == 3
            block = format_brain_context(res, None, baseline=axis_baseline(brain))
            assert block and isinstance(describe_state(snapshot, axis_baseline(brain)), list)

            first = await brain.record_assistant_reply(scope_id=SCOPE, reply_id="r1", reply_text="А что тебя держит?")
            again = await brain.record_assistant_reply(scope_id=SCOPE, reply_id="p1", reply_text="А что тебя держит?",
                                                       is_proactive=True)
            assert first["accepted"] is True and again["accepted"] is False

    asyncio.run(run())


def test_she_thinks_the_topic_over_between_conversations() -> None:
    async def run() -> None:
        async with cloud_brain() as brain:
            await brain.ingest_turn(SCOPE, "tg:1", "Хочу переехать в Лиссабон")
            thought = await think_over_intention(
                brain, SCOPE, lambda messages, tokens: _async({"summary": "Спрошу, что его держит."}), "", []
            )
            assert thought == "Спрошу, что его держит."
            items = await brain.list_intentions(SCOPE, limit=3)
            assert items[0].status == "completed" and items[0].result == {"summary": "Спрошу, что его держит."}
            assert "Спрошу" in intention_line(items, brain.now())
            assert await brain.claim_intention(SCOPE) is None

    asyncio.run(run())


def test_her_own_day_moves_her_mood_and_modes_and_the_draft_lives_in_the_bot() -> None:
    async def run() -> None:
        async with cloud_brain() as brain:
            await brain.ingest_turn(SCOPE, "tg:1", "привет")
            before = (await brain.snapshot(SCOPE))["fast_state"]["state"]
            modes_before = await mode_deviations(brain, SCOPE)
            assert await feel_draft_day(brain, SCOPE, {"outcome": "finished", "feeling": "Дописала!"}) is True
            after = (await brain.snapshot(SCOPE))["fast_state"]["state"]
            modes_after = await mode_deviations(brain, SCOPE)
            assert after["happiness"] > before["happiness"]
            for mode, delta in OUTCOME_MODE_DELTAS["finished"].items():
                assert (modes_after[mode] - modes_before[mode]) * delta > 0, mode

            assert await ensure_seed_draft(brain) is True
            assert await ensure_seed_draft(brain) is False
            assert "«" in await current_draft_line(brain)

    asyncio.run(run())


def test_silence_and_slots_come_from_the_cloud() -> None:
    async def run() -> None:
        async with cloud_brain() as brain:
            await brain.ingest_turn(SCOPE, "tg:1", "привет")
            assert await silence_reason(brain, SCOPE) in ("", "wants_space", "quiet_hours", "counterparty_quiet_hours")
            # они только что говорили: слот занят кулдауном, тик без отправки
            assert await claim_proactive_slot(brain, SCOPE, silence_hours=0.1, min_silence_hours=3.0) is None
            assert (await brain.claim_proactive_slot(SCOPE))["claimed"] is False
            report = await brain.run_sleep_consolidation(scope_id=SCOPE)
            assert isinstance(report, dict)

    asyncio.run(run())


def test_with_learning_the_cloud_puts_her_to_sleep_and_hands_the_report_over() -> None:
    from datetime import datetime, timezone

    hour = datetime.now(timezone.utc).hour
    night_now = replace(PROFILE, adaptive_learning=True, timezone="UTC", night_hours=(hour, (hour + 2) % 24))

    async def run() -> None:
        async with cloud_brain(profile=night_now) as brain:
            saved: list[str] = []
            brain.on_auto_sleep = lambda scope, report: saved.append(scope) if report.get("dream_seed") else None
            await brain.ingest_turn(SCOPE, "tg:1", "привет")
            tick = await brain.heartbeat_tick(scope_id=SCOPE)
            assert tick["learning"]["enabled"] is True and tick["learning"]["auto_sleep"]["ran"] is True
            assert saved == [SCOPE]
            await brain.heartbeat_tick(scope_id=SCOPE)
            assert saved == [SCOPE]  # один сон за ночь

    asyncio.run(run())


def test_failed_appraisal_still_records_a_neutral_event() -> None:
    async def run() -> None:
        async with cloud_brain(appraisal="не JSON") as brain:
            res, counterpart = await brain.ingest_turn(SCOPE, "tg:1", "привет")
            assert res["event_applied"] is True and counterpart is None

    asyncio.run(run())


def test_backend_is_chosen_by_env() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        local = create_brain(profile=PROFILE, appraisal_llm=None, local_db=str(Path(tmp) / "b.db"), env={})
        assert local.kind == "local"
        with pytest.raises(ValueError, match="BRAINENGINE_API_KEY"):
            create_brain(profile=PROFILE, appraisal_llm=None, local_db="x", env={"COMPANION_BRAIN_BACKEND": "cloud"})
        with pytest.raises(ValueError, match="local' or 'cloud"):
            create_brain(profile=PROFILE, appraisal_llm=None, local_db="x", env={"COMPANION_BRAIN_BACKEND": "remote"})
        cloud = create_brain(profile=PROFILE, appraisal_llm=None, local_db="x", env={
            "COMPANION_BRAIN_BACKEND": "cloud", "BRAINENGINE_API_KEY": "be_live_x",
            "COMPANION_LIFE_DB": str(Path(tmp) / "life.db")})
        assert cloud.kind == "cloud"
        asyncio.run(cloud.client.aclose())


async def _async(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
