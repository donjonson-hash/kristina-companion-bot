"""A scheduled quiet tick must not turn hints from the last message into spontaneous recall."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from brainengine import AsyncBrainEngine
from kristina_brain import AsyncSQLiteStateStore, FixedClock, SystemClock
from test_cloud_brain import FakeLLM
from test_companion_appraisal import isolated_bot  # noqa: F401
from test_memory_backend import ENABLED, backend

from brain_backend import CloudBrain
from companion_appraisal import CompanionAppraiser
from companion_memory import cues
from scene_continuity import SceneContinuity

PROFILE = replace(ENABLED, memory_routing=True, memory_coordinator=True, memory_reappraisal=True,
                  memory_reflection=True, memory_revisit=True)


def test_revisit_cannot_bypass_the_existing_memory_flags(isolated_bot):
    bot = isolated_bot
    flags = ("MEMORY_REVISIT", "MEMORY_REFLECTION", "MEMORY_REAPPRAISAL", "MEMORY_COORDINATOR",
             "MEMORY_ROUTING", "MEMORY_NEURONS")
    for flag in flags:
        setattr(bot, flag, True)
    assert bot._build_companion_profile().memory_revisit
    for flag in flags:
        setattr(bot, flag, False)
        assert not bot._build_companion_profile().memory_revisit
        setattr(bot, flag, True)


@pytest.mark.parametrize("missing", ["memory_revisit", "memory_reflection"])
def test_legacy_profile_keeps_supported_routes_and_previously_cued_heartbeat(tmp_path, missing, isolated_bot):
    sheets, ticks = [], []

    def serve(request):
        payload = json.loads(request.content)
        if request.method == "PUT":
            sheets.append(payload)
            if missing in payload:
                return httpx.Response(422, json={"detail": f"Unknown character fields: ['{missing}']"})
            return httpx.Response(200, json={"revision": 1})
        assert request.method == "POST" and "/heartbeat/" in request.url.path
        ticks.append(payload)
        return httpx.Response(200, json={"effective_decision": {"action": "none"}})

    async def run():
        client = AsyncBrainEngine(api_key="test", base_url="http://cloud", transport=httpx.MockTransport(serve))
        brain = CloudBrain(client, profile=PROFILE, appraiser=None,
                           life_store=AsyncSQLiteStateStore(str(tmp_path / "life.db")))
        try:
            await brain.start()
            assert len(sheets) == 2 and sheets[0]["memory_revisit"]
            assert "memory_revisit" not in sheets[-1] and not brain.profile.memory_revisit
            assert brain.profile.memory_reflection == (missing == "memory_revisit")
            bot = isolated_bot
            bot.BRAIN = brain
            bot.PROACTIVE_MIN_SILENCE_HOURS = 3
            bot.HISTORY.hours_since_last_user_message = lambda uid: 2
            recent = [{"role": "user", "content": "Зимний сад."}]
            assert not await bot._send_proactive_if_due(None, 17, recent)
            scope = f"companion:{bot.hash_telegram_user(17)}"
            assert ticks == [{"memory_cues": cues(scope, "Зимний сад."), "commit_proactive_send": False}]
        finally:
            await brain.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["local", "cloud"])
def test_one_quiet_tick_revisits_then_regular_outreach_receives_its_cues(kind, tmp_path, isolated_bot):
    bot = isolated_bot
    scope = f"companion:{bot.hash_telegram_user(17)}"
    clock = FixedClock(datetime(2026, 1, 10, 9, tzinfo=UTC))
    bot.PROACTIVE_MIN_SILENCE_HOURS = 3
    bot._send_reserved = AsyncMock(return_value=True)
    old = "Мы отменили вечернее чтение."
    new = "Мы не отменили вечернее чтение."

    async def run():
        async with backend(kind, tmp_path, PROFILE) as brain:
            bot.BRAIN = brain
            model = FakeLLM({})
            model.complete = AsyncMock(wraps=model.complete)
            owner = brain.engine if kind == "local" else brain
            owner.appraiser = CompanionAppraiser(model, profile=PROFILE, clock=clock)
            register = AsyncMock(wraps=brain.record_memory_source)
            brain.record_memory_source = register
            for event, text, feeling in (("tg:1", old, "frustration"), ("tg:2", new, "neutral")):
                clock.advance(minutes=5)
                with patch.object(bot.HISTORY, "_timestamp", return_value=clock.now_utc().isoformat()):
                    mid = bot.HISTORY.append(17, "user", text)
                model.reply = {"reaction": feeling, "intensity": 0.5, "source_quote": text}
                await brain.ingest_turn(scope, event, text, memory_cues=cues(scope, text))
                scene = SceneContinuity().observe(mid, "user", text)
                await bot.HISTORY.neurons.observe(brain, scope, 17, mid, event, text, scene)

            first, later = [c.kwargs["source"] for c in register.await_args_list]

            async def ratings():
                if kind == "local":
                    entry = await brain.engine.memory_source(scope, source_id=first.source_id)
                else:
                    entry = await brain._memory_request("POST", "memory/lookup", scope, {"source_id": first.source_id})
                return [n for n in entry["interpretations"] if n["zone"] == "emotional"]

            assert [n["valence"] for n in await ratings()] == [-0.5]
            recent = bot.HISTORY.recent(17, limit=10)
            pulse = brain.heartbeat_tick
            ticks = []

            async def capture(**kwargs):
                tick = await pulse(**kwargs)
                ticks.append(tick)
                return tick

            brain.heartbeat_tick = AsyncMock(side_effect=capture)
            clock.advance(hours=2)
            bot.HISTORY.hours_since_last_user_message = lambda uid: 2
            assert not await bot._send_proactive_if_due(None, 17, recent)
            brain.heartbeat_tick.assert_awaited_once_with(scope_id=scope, commit_proactive_send=False)
            bot._send_reserved.assert_not_awaited()
            assert "reservation_id" not in ticks[0]
            assert ticks[0]["memory"]["revisit"]["status"] == "revise"
            assert first.source_id not in ticks[0]["fast_state_for_llm"]
            notes = await ratings()
            assert [n["valence"] for n in notes] == [-0.5, -0.25]
            assert notes[-1]["basis_source_id"] == later.source_id

            clock.advance(hours=2)
            bot.HISTORY.hours_since_last_user_message = lambda uid: 4
            await bot._send_proactive_if_due(None, 17, recent)
            assert brain.heartbeat_tick.await_count == 2
            brain.heartbeat_tick.assert_awaited_with(scope_id=scope, commit_proactive_send=True,
                                                    memory_cues=cues(scope, new))
            assert await ratings() == notes
            assert model.complete.await_count == 2

    with patch.object(SystemClock, "now_utc", side_effect=clock.now_utc):
        asyncio.run(run())
