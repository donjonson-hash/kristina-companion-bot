"""Private wishes and their priority cannot authorize or supply content for an outbound message."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from brainengine import AsyncBrainEngine
from kristina_brain import AsyncSQLiteStateStore
from test_companion_appraisal import isolated_bot  # noqa: F401
from test_proactive_receipts import PROFILE, Chat

from brain_backend import CloudBrain

ENABLED = replace(PROFILE, memory_neurons=True, memory_routing=True, memory_coordinator=True,
                  memory_reappraisal=True, memory_reflection=True, memory_revisit=True, memory_desire=True)
PRIORITIZED = replace(ENABLED, memory_priority=True)
WITH_CRITERIA = replace(PRIORITIZED, memory_criteria=True)
WITH_PAUSE = replace(WITH_CRITERIA, memory_pause=True)
WITH_TIMING = replace(WITH_PAUSE, memory_timing=True)
WITH_HABIT = replace(WITH_TIMING, memory_habit=True)
WITH_PREFERENCE = replace(WITH_HABIT, memory_preference=True)
WITH_VALUES = replace(WITH_PREFERENCE, memory_values=True)
PRIVATE_ID = "hidden-desire-0717"
PRIVATE_PRIORITY = "hidden-priority-0808"
PRIVATE_CRITERIA = "hidden-criteria-0909"
PRIVATE_PAUSE = "hidden-pause-1010"
PRIVATE_TIMING = "hidden-timing-1111"
PRIVATE_HABIT = "hidden-habit-1212"
PRIVATE_PREFERENCE = "hidden-preference-1313"
PRIVATE_VALUES = "hidden-values-1414"


@pytest.mark.parametrize("use_pack", [True, False])
def test_private_desire_requires_the_whole_memory_route(isolated_bot, use_pack):  # noqa: F811
    bot = isolated_bot
    if not use_pack:
        bot.AI_COMPANION_PACK = None
    switches = ("MEMORY_DESIRE", "MEMORY_REVISIT", "MEMORY_REFLECTION", "MEMORY_REAPPRAISAL",
                "MEMORY_COORDINATOR", "MEMORY_ROUTING", "MEMORY_NEURONS")
    for name in switches:
        setattr(bot, name, True)
    bot.MEMORY_VALUES = True
    bot.MEMORY_PREFERENCE = True
    bot.MEMORY_HABIT = True
    bot.MEMORY_TIMING = True
    bot.MEMORY_PAUSE = True
    bot.MEMORY_CRITERIA = True
    bot.MEMORY_PRIORITY = False
    assert bot._build_companion_profile().memory_desire
    assert not bot._build_companion_profile().memory_priority
    assert not bot._build_companion_profile().memory_criteria
    bot.MEMORY_PRIORITY = True
    bot.MEMORY_CRITERIA = False
    assert bot._build_companion_profile().memory_priority
    assert not bot._build_companion_profile().memory_criteria
    assert not bot._build_companion_profile().memory_pause
    bot.MEMORY_CRITERIA = True
    bot.MEMORY_PAUSE = False
    assert bot._build_companion_profile().memory_criteria
    assert not bot._build_companion_profile().memory_pause
    assert not bot._build_companion_profile().memory_timing
    bot.MEMORY_PAUSE = True
    bot.MEMORY_TIMING = False
    without_timing = bot._build_companion_profile()
    assert without_timing.memory_pause and not without_timing.memory_timing
    assert not without_timing.memory_habit and not without_timing.memory_preference
    bot.MEMORY_HABIT = False
    bot.MEMORY_TIMING = True
    timing_only = bot._build_companion_profile()
    assert timing_only == replace(without_timing, memory_timing=True)
    assert not timing_only.memory_preference
    bot.MEMORY_PREFERENCE = False
    bot.MEMORY_HABIT = True
    habit_only = bot._build_companion_profile()
    assert habit_only == replace(timing_only, memory_habit=True)
    assert not habit_only.memory_values
    bot.MEMORY_VALUES = False
    bot.MEMORY_PREFERENCE = True
    preference_only = bot._build_companion_profile()
    assert preference_only == replace(habit_only, memory_preference=True)
    bot.MEMORY_VALUES = True
    assert bot._build_companion_profile() == replace(preference_only, memory_values=True)
    for name in switches:
        setattr(bot, name, False)
        assert not bot._build_companion_profile().memory_desire
        assert not bot._build_companion_profile().memory_priority
        assert not bot._build_companion_profile().memory_criteria
        assert not bot._build_companion_profile().memory_pause
        assert not bot._build_companion_profile().memory_timing
        assert not bot._build_companion_profile().memory_habit
        assert not bot._build_companion_profile().memory_preference
        assert not bot._build_companion_profile().memory_values
        setattr(bot, name, True)


ROUTES = (
    "memory_reflection", "memory_revisit", "memory_desire", "memory_priority",
    "memory_criteria", "memory_pause", "memory_timing", "memory_habit", "memory_preference", "memory_values",
)


@pytest.mark.parametrize("missing", ROUTES)
def test_legacy_cloud_drops_only_unsupported_routes_at_setup(tmp_path, missing):
    sheets = []

    def serve(request):
        assert request.method == "PUT"
        sheet = json.loads(request.content)
        sheets.append(sheet)
        if missing in sheet:
            return httpx.Response(422, json={"detail": f"Unknown character fields: ['{missing}']"})
        return httpx.Response(200, json={"revision": 1})

    async def run():
        client = AsyncBrainEngine(api_key="test", base_url="http://cloud", transport=httpx.MockTransport(serve))
        brain = CloudBrain(client, profile=WITH_VALUES, appraiser=None,
                           life_store=AsyncSQLiteStateStore(str(tmp_path / "life.db")))
        try:
            await brain.start()
            assert len(sheets) == 2 and all(sheets[0][route] is True for route in ROUTES)
            for route in ROUTES:
                supported = ROUTES.index(route) < ROUTES.index(missing)
                assert (route in sheets[1]) == getattr(brain.profile, route) == supported
            assert brain.profile.memory_reappraisal
        finally:
            await brain.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("action, reservation", [("none", "old"), ("message", None)])
def test_private_intent_never_authorizes_an_outbound_action(isolated_bot, tmp_path, action, reservation):  # noqa: F811
    bot = isolated_bot
    chat = Chat(bot, tmp_path)
    chat.engine.apply_profile(WITH_VALUES)

    async def run():
        async with chat:
            bot.BRAIN.heartbeat_tick = AsyncMock(return_value={
                "memory": {
                    "desire": {"intention": PRIVATE_ID},
                    "priority": {
                        "selected": PRIVATE_PRIORITY,
                        "criteria": {"source_id": PRIVATE_CRITERIA},
                        "pause": {"source_id": PRIVATE_PAUSE},
                        "timing": {"source_id": PRIVATE_TIMING, "habit": {"status": PRIVATE_HABIT}},
                        "preference": {"source_id": PRIVATE_PREFERENCE},
                        "values": {"source_id": PRIVATE_VALUES},
                    },
                },
                "effective_decision": {"action": action},
                "reservation_id": reservation,
            })
            assert not await chat.tick()
            bot.BRAIN.heartbeat_tick.assert_awaited_once()
            bot._call_llm.assert_not_awaited()
            chat.telegram.assert_not_awaited()
            assert not await bot.BRAIN.list_intentions(chat.scope)

    asyncio.run(run())


@pytest.mark.parametrize("fields", [
    {"desire": {"intention": PRIVATE_ID}},
    {"priority": {"selected": PRIVATE_PRIORITY}},
    {"priority": {"selected": None, "criteria": {"source_id": PRIVATE_CRITERIA}}},
    {"priority": {"selected": None, "pause": {"source_id": PRIVATE_PAUSE}}},
    {"priority": {"selected": None, "timing": {"source_id": PRIVATE_TIMING}}},
    {"priority": {"selected": None, "timing": {"habit": {"status": PRIVATE_HABIT}}}},
    {"priority": {"selected": None, "preference": {"source_id": PRIVATE_PREFERENCE}}},
    {"priority": {"selected": None, "values": {"source_id": PRIVATE_VALUES}}},
    {"desire": {"intention": PRIVATE_ID}, "priority": {"selected": PRIVATE_PRIORITY}},
])
def test_outbound_message_keeps_private_choices_in_core(isolated_bot, tmp_path, caplog, fields):  # noqa: F811
    bot = isolated_bot
    chat = Chat(bot, tmp_path)
    profile = PRIORITIZED if "priority" in fields else ENABLED
    if "criteria" in fields.get("priority", {}):
        profile = WITH_CRITERIA
    if "pause" in fields.get("priority", {}):
        profile = WITH_PAUSE
    if "timing" in fields.get("priority", {}):
        profile = WITH_HABIT if "habit" in fields["priority"]["timing"] else WITH_TIMING
    if "preference" in fields.get("priority", {}):
        profile = WITH_PREFERENCE
    if "values" in fields.get("priority", {}):
        profile = WITH_VALUES
    chat.engine.apply_profile(profile)
    bot.MEMORY_COORDINATOR = bot.MEMORY_NEURONS = True
    caplog.set_level(logging.INFO)

    async def run():
        async with chat:
            pulse = bot.BRAIN.heartbeat_tick
            context = bot.HISTORY.neurons.context
            ticks = []

            async def heartbeat(**kwargs):
                tick = await pulse(**kwargs)
                # Sentinel belongs only to this observer, independent of the ordinary proposal.
                tick["memory"].update(fields)
                ticks.append(tick)
                return tick

            bot.BRAIN.heartbeat_tick = AsyncMock(side_effect=heartbeat)
            bot.HISTORY.neurons.context = AsyncMock(wraps=context)
            assert await chat.tick()
            assert len(ticks) == 1 and fields.items() <= ticks[0]["memory"].items()
            bot.HISTORY.neurons.context.assert_awaited_once()
            assert fields.keys().isdisjoint(bot.HISTORY.neurons.context.await_args.kwargs["memory"])
            audit = bot.HISTORY.neurons.context.await_args.kwargs["audit"]
            assert audit and audit["status"] != "error"
            bot._call_llm.assert_awaited_once()
            chat.telegram.assert_awaited_once()
            for sentinel in (PRIVATE_ID, PRIVATE_PRIORITY, PRIVATE_CRITERIA, PRIVATE_PAUSE,
                             PRIVATE_TIMING, PRIVATE_HABIT, PRIVATE_PREFERENCE, PRIVATE_VALUES):
                assert sentinel not in str(audit)
                assert sentinel not in str(bot._call_llm.await_args)
                assert sentinel not in str(chat.telegram.await_args)
                assert sentinel not in caplog.text
            assert not await bot.BRAIN.list_intentions(chat.scope)

    asyncio.run(run())
