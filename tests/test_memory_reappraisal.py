"""Before outreach the bot supplies private cues, never its own verdict on the last user turn."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from brainengine import AsyncBrainEngine, BrainTransportError
from kristina_brain import AsyncSQLiteStateStore, MemorySource, SystemClock
from test_cloud_brain import FakeLLM
from test_companion_appraisal import isolated_bot  # noqa: F401
from test_memory_backend import ENABLED, SCOPE, backend

from brain_backend import CloudBrain
from companion_appraisal import CompanionAppraiser
from companion_memory import cues


def test_profile_requires_all_memory_routes(isolated_bot):
    bot = isolated_bot
    flags = ("MEMORY_REAPPRAISAL", "MEMORY_COORDINATOR", "MEMORY_ROUTING", "MEMORY_NEURONS")
    for flag in flags:
        setattr(bot, flag, True)
    assert bot._build_companion_profile().memory_reappraisal
    for flag in flags:
        setattr(bot, flag, False)
        assert not bot._build_companion_profile().memory_reappraisal
        setattr(bot, flag, True)


@pytest.mark.parametrize("kind", ["local", "cloud"])
def test_cued_heartbeat_finds_private_source_in_one_scope(kind, tmp_path):
    async def run():
        profile = replace(ENABLED, memory_routing=True, memory_coordinator=True, memory_reappraisal=True)
        async with backend(kind, tmp_path, profile) as brain:
            llm = FakeLLM({"reaction": "warmth", "intensity": 0.7, "source_quote": "Зимний сад"})
            llm.complete = AsyncMock(wraps=llm.complete)
            owner = brain.engine if kind == "local" else brain
            owner.appraiser = CompanionAppraiser(llm, profile=profile, clock=SystemClock(profile.timezone))
            labels = cues(SCOPE, "Зимний сад")
            await brain.ingest_turn(SCOPE, "e1", "Зимний сад", memory_cues=labels)
            await brain.record_memory_source(SCOPE, source=MemorySource(
                source_id="winter", event_id="e1", observer_id="writer", author_id="guest",
                kind="reported", channel="observation", occurred_at=brain.now(),
            ))
            assert not (await brain.heartbeat_tick(scope_id=SCOPE))["memory"]["working"]
            tick = await brain.heartbeat_tick(scope_id=SCOPE, memory_cues=labels)
            assert "reservation_id" not in tick
            assert tick["memory"]["coordination"]["selected_sources"] == ["winter"]
            detail = tick["memory"]["reappraisal"]
            assert detail["status"] == "ready"
            (event,) = detail["events"]
            assert (event["source_id"], event["valence"]) == ("winter", 0.7)
            assert "Зимний сад" not in str(tick["memory"])
            other = await brain.heartbeat_tick(scope_id=SCOPE + "1", memory_cues=labels)
            assert not other["memory"]["working"]
            assert not other["memory"]["reappraisal"]["events"]
            llm.complete.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize(("elapsed", "decision", "reservation", "sent"), [
    (0, "message", "slot", False),
    (6, "none", "slot", False),
    (6, None, "slot", False),
    (6, "message", "", False),
    (6, "message", "slot", True),
])
def test_private_task_cannot_grant_a_send(isolated_bot, elapsed, decision, reservation, sent):
    bot = isolated_bot
    scope = f"companion:{bot.hash_telegram_user(17)}"
    recent = [{"role": "user", "content": "Старинный замок."},
              {"role": "user", "content": "Зимний сад."},
              {"role": "assistant", "content": "Вижу горы."}]
    tick = {"should_send": True, "memory": {"reappraisal": {"action": "message"}},
            "reservation_id": reservation}
    if decision:
        tick["effective_decision"] = {"action": decision}
    pulse = AsyncMock(return_value=tick)
    bot.BRAIN = SimpleNamespace(heartbeat_tick=pulse, profile=SimpleNamespace(memory_reappraisal=True))
    bot.HISTORY.hours_since_last_user_message = lambda uid: elapsed
    bot.PROACTIVE_MIN_SILENCE_HOURS = 3
    bot._send_reserved = AsyncMock(return_value=True)
    assert asyncio.run(bot._send_proactive_if_due(None, 17, recent)) is sent
    pulse.assert_awaited_once_with(scope_id=scope, commit_proactive_send=(elapsed >= 3),
                                   memory_cues=cues(scope, "Зимний сад."))
    assert bot._send_reserved.await_count == int(sent)


@pytest.mark.parametrize("legacy", [True, False])
def test_cloud_downgrades_only_during_setup_and_never_retries_a_reservation(tmp_path, legacy):
    posts = []
    labels = cues(SCOPE, "Зимний сад")

    def serve(request):
        body = json.loads(request.content)
        if request.method == "PUT":
            if legacy and "memory_reappraisal" in body:
                return httpx.Response(422, json={"detail": "Unknown character fields: ['memory_reappraisal']"})
            assert body["memory_coordinator"]
            return httpx.Response(200, json={"revision": 1})
        assert request.method == "POST" and request.url.path == "/v1/heartbeat/" + SCOPE
        posts.append(body)
        raise httpx.ReadTimeout("No receipt", request=request)

    async def run():
        brain = CloudBrain(
            AsyncBrainEngine(api_key="test", base_url="http://cloud", transport=httpx.MockTransport(serve),
                             max_retries=2),
            profile=replace(ENABLED, memory_routing=True, memory_coordinator=True, memory_reappraisal=True),
            appraiser=None, life_store=AsyncSQLiteStateStore(str(tmp_path / "life.db")),
        )
        try:
            await brain.start()
            assert brain.profile.memory_reappraisal is not legacy
            with pytest.raises(BrainTransportError):
                await brain.heartbeat_tick(scope_id=SCOPE, memory_cues=labels, commit_proactive_send=True)
            assert len(posts) == 1 and posts[0]["commit_proactive_send"] is True
            assert posts[0].get("memory_cues") == (None if legacy else labels)
        finally:
            await brain.shutdown()

    asyncio.run(run())


def test_empty_deliberation_keeps_same_snapshot_and_private_fields_out_of_text(isolated_bot):
    bot = isolated_bot
    bot.MEMORY_COORDINATOR = True
    bot.MEMORY_NEURONS = True
    bot.HISTORY.append(17, "user", "Зимний сад.")
    bot.BRAIN = SimpleNamespace(profile=SimpleNamespace(
        memory_coordinator=True, memory_reappraisal=True, timezone="UTC"
    ), recall_memory=AsyncMock(side_effect=AssertionError("second snapshot")))

    bot.BRAIN.now = lambda: datetime(2026, 12, 1, tzinfo=UTC)
    tick = {"memory": {
        "working": [], "revision": 2, "attention": {"ambiguous": [], "mode": "idle"},
        "coordination": {"selected_sources": [], "index": [], "status": "no_match",
                         "reflection": {"action": "none"}},
        "reappraisal": {"reason": "private-detail"},
    }}
    assert asyncio.run(bot._memory_context(17, tick=tick)) == {}
    assert "private-detail" not in str(tick["memory_trace"])
    bot.BRAIN.recall_memory.assert_not_awaited()
