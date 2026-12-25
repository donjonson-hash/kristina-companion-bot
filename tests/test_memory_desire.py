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
PRIVATE_ID = "hidden-desire-0717"
PRIVATE_PRIORITY = "hidden-priority-0808"


@pytest.mark.parametrize("use_pack", [True, False])
def test_private_desire_requires_the_whole_memory_route(isolated_bot, use_pack):  # noqa: F811
    bot = isolated_bot
    if not use_pack:
        bot.AI_COMPANION_PACK = None
    switches = ("MEMORY_DESIRE", "MEMORY_REVISIT", "MEMORY_REFLECTION", "MEMORY_REAPPRAISAL",
                "MEMORY_COORDINATOR", "MEMORY_ROUTING", "MEMORY_NEURONS")
    for name in switches:
        setattr(bot, name, True)
    bot.MEMORY_PRIORITY = False
    assert bot._build_companion_profile().memory_desire
    assert not bot._build_companion_profile().memory_priority
    bot.MEMORY_PRIORITY = True
    assert bot._build_companion_profile().memory_priority
    for name in switches:
        setattr(bot, name, False)
        assert not bot._build_companion_profile().memory_desire
        assert not bot._build_companion_profile().memory_priority
        setattr(bot, name, True)


@pytest.mark.parametrize("missing", ["memory_priority", "memory_desire", "memory_revisit", "memory_reflection"])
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
        brain = CloudBrain(client, profile=PRIORITIZED, appraiser=None,
                           life_store=AsyncSQLiteStateStore(str(tmp_path / "life.db")))
        try:
            await brain.start()
            assert len(sheets) == 2 and sheets[0]["memory_priority"] is True
            assert "memory_priority" not in sheets[1] and not brain.profile.memory_priority
            assert ("memory_desire" in sheets[1]) == brain.profile.memory_desire == (missing == "memory_priority")
            keep_revisit = missing in {"memory_priority", "memory_desire"}
            assert ("memory_revisit" in sheets[1]) == brain.profile.memory_revisit == keep_revisit
            assert brain.profile.memory_reflection == (missing != "memory_reflection")
            assert brain.profile.memory_reappraisal
        finally:
            await brain.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("action, reservation", [("none", "old"), ("message", None)])
def test_private_intent_never_authorizes_an_outbound_action(isolated_bot, tmp_path, action, reservation):  # noqa: F811
    bot = isolated_bot
    chat = Chat(bot, tmp_path)
    chat.engine.apply_profile(PRIORITIZED)

    async def run():
        async with chat:
            bot.BRAIN.heartbeat_tick = AsyncMock(return_value={
                "memory": {"desire": {"intention": PRIVATE_ID}, "priority": {"selected": PRIVATE_PRIORITY}},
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
    {"desire": {"intention": PRIVATE_ID}, "priority": {"selected": PRIVATE_PRIORITY}},
])
def test_outbound_message_keeps_private_choices_in_core(isolated_bot, tmp_path, caplog, fields):  # noqa: F811
    bot = isolated_bot
    chat = Chat(bot, tmp_path)
    chat.engine.apply_profile(PRIORITIZED if "priority" in fields else ENABLED)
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
            for sentinel in (PRIVATE_ID, PRIVATE_PRIORITY):
                assert sentinel not in str(audit)
                assert sentinel not in str(bot._call_llm.await_args)
                assert sentinel not in str(chat.telegram.await_args)
                assert sentinel not in caplog.text
            assert not await bot.BRAIN.list_intentions(chat.scope)

    asyncio.run(run())
