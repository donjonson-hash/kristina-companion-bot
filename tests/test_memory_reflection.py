"""The same pair of incoming messages reaches Core locally and through a private ASGI tenant."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from brainengine import AsyncBrainEngine
from kristina_brain import AsyncSQLiteStateStore, SystemClock
from test_cloud_brain import FakeLLM
from test_companion_appraisal import isolated_bot  # noqa: F401
from test_memory_backend import ENABLED, SCOPE, backend

from brain_backend import CloudBrain
from companion_appraisal import CompanionAppraiser
from companion_memory import cues
from scene_continuity import SceneContinuity

PROFILE = replace(ENABLED, memory_routing=True, memory_coordinator=True, memory_reappraisal=True, memory_reflection=True)


def test_reflection_requires_reappraisal_and_its_routes(isolated_bot):
    bot = isolated_bot
    flags = ("MEMORY_REFLECTION", "MEMORY_REAPPRAISAL", "MEMORY_COORDINATOR", "MEMORY_ROUTING", "MEMORY_NEURONS")
    for name in flags:
        setattr(bot, name, True)
    assert bot._build_companion_profile().memory_reflection
    for name in flags:
        setattr(bot, name, False)
        assert not bot._build_companion_profile().memory_reflection
        setattr(bot, name, True)


@pytest.mark.parametrize("unknown", ["memory_reflection", "memory_reappraisal", "memory_coordinator"])
def test_cloud_keeps_only_supported_memory_layers(tmp_path, unknown):
    sheets = []

    def serve(request):
        assert request.method == "PUT"
        sheets.append(json.loads(request.content))
        if unknown in sheets[-1]:
            return httpx.Response(422, json={"detail": f"Unknown character fields: ['{unknown}']"})
        return httpx.Response(200, json={"revision": 1})

    async def run():
        client = AsyncBrainEngine(api_key="test", base_url="http://cloud", transport=httpx.MockTransport(serve))
        brain = CloudBrain(client, profile=PROFILE, appraiser=None,
                           life_store=AsyncSQLiteStateStore(str(tmp_path / "life.db")))
        try:
            await brain.start()
            assert len(sheets) == 2 and sheets[0]["memory_reflection"]
            assert "memory_reflection" not in sheets[1] and not brain.profile.memory_reflection
            keep_reappraisal = unknown == "memory_reflection"
            keep_coordinator = unknown != "memory_coordinator"
            assert ("memory_reappraisal" in sheets[1]) == brain.profile.memory_reappraisal == keep_reappraisal
            assert ("memory_coordinator" in sheets[1]) == brain.profile.memory_coordinator == keep_coordinator
        finally:
            await brain.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["local", "cloud"])
def test_new_utterance_revises_previous_reading_without_a_target_or_new_rating(kind, tmp_path, isolated_bot):
    history = isolated_bot.PersistentChatHistory(isolated_bot.CHAT_HISTORY_DB)
    first = "Мы отменили вечернее чтение."
    later = "На самом деле мы не отменили вечернее чтение, а перенесли его в другой зал."

    async def run():
        async with backend(kind, tmp_path, PROFILE) as brain:
            model = FakeLLM({})
            model.complete = AsyncMock(wraps=model.complete)
            owner = brain.engine if kind == "local" else brain
            owner.appraiser = CompanionAppraiser(model, profile=PROFILE, clock=SystemClock(PROFILE.timezone))
            register = AsyncMock(wraps=brain.record_memory_source)
            brain.record_memory_source = register
            for event, text, reaction, minutes_ago in (
                ("tg:1", first, "frustration", 10),
                ("tg:2", later, "neutral", 0),
            ):
                when = brain.now() - timedelta(minutes=minutes_ago)
                with patch.object(history, "_timestamp", return_value=when.isoformat()):
                    mid = history.append(17, "user", text)
                model.reply = {"reaction": reaction, "intensity": 0.5, "source_quote": text}
                tick, _ = await brain.ingest_turn(SCOPE, event, text, memory_cues=cues(SCOPE, text))
                assert tick["event_applied"]
                scene = SceneContinuity().observe(mid, "user", text)
                await history.neurons.observe(brain, SCOPE, 17, mid, event, text, scene)
            assert model.complete.await_count == 2
            original, clarification = [call.kwargs["source"] for call in register.await_args_list]
            assert original.occurred_at < clarification.occurred_at
            assert original.kind == clarification.kind == "confirmed"
            assert set(clarification.model_dump(exclude_none=True)) == {
                "observer_id", "author_id", "channel", "source_id", "event_id", "occurred_at", "kind",
            }
            assert original.source_id not in clarification.model_dump_json()
            if kind == "local":
                entry = await brain.engine.memory_source(SCOPE, source_id=original.source_id)
            else:
                entry = await brain._memory_request("POST", "memory/lookup", SCOPE, {"source_id": original.source_id})
            old, new = [note for note in entry["interpretations"] if note["zone"] == "emotional"]
            assert old["valence"] == -0.5 and old["version"] == 1
            assert new["version"] == 2 and new["basis_source_id"] == clarification.source_id
            assert old["valence"] < new["valence"] <= 0
            assert entry["source"]["event_id"] == "tg:1"
            assert not (await brain.scene_memory(SCOPE))["facts"]

    asyncio.run(run())
