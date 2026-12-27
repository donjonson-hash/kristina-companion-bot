"""Контракт памяти Кристины в SQLite и в приватном тенанте настоящего ASGI-приложения."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from brainengine import AsyncBrainEngine, BrainHTTPError
from kristina_brain import AsyncSQLiteStateStore, MemorySource, PersonaProfile
from test_cloud_brain import PROFILE, cloud_brain

from brain_backend import CloudBrain, create_brain

ENABLED = replace(PROFILE, memory_neurons=True)
SCOPE = "companion:17/story:3"
VISIT = {"subject": "pair", "relation": "place", "value": "studio"}
TARGET = {"subject": "draft", "relation": "status", "value": "published"}


@asynccontextmanager
async def backend(kind: str, tmp_path: Path, profile: PersonaProfile = ENABLED):
    if kind == "cloud":
        async with cloud_brain(profile=profile) as brain:
            yield brain
        return
    brain = create_brain(profile=profile, appraisal_llm=None, local_db=str(tmp_path / "local.db"), env={})
    await brain.start()
    try:
        yield brain
    finally:
        await brain.shutdown()


@pytest.mark.parametrize("kind", ["local", "cloud"])
def test_routed_reply_needs_a_delivery_and_retains_its_author(kind: str, tmp_path: Path) -> None:
    async def run() -> None:
        async with backend(kind, tmp_path, replace(ENABLED, memory_routing=True)) as brain:
            await brain.ingest_turn(SCOPE, "tg:7", "Мы в Марселе.")
            accepted = await brain.record_assistant_reply(
                scope_id=SCOPE, reply_id="reply:7", reply_text="Наконец-то.", memory_cues=["harbor"],
            )
            assert accepted["accepted"]
            assert not (await brain.recall_memory(SCOPE, cues=["harbor"]))["working"]
            source = MemorySource(
                source_id="msg:17", event_id="reply:7", channel="reply", delivery_id="sent:17",
                observer_id="writer", author_id="writer", kind="statement", occurred_at=brain.now(),
            )
            assert (await brain.record_memory_source(SCOPE, source=source))["applied"]
            assert not (await brain.record_memory_source(SCOPE, source=source))["applied"]
            (linked,) = (await brain.recall_memory(SCOPE, cues=["harbor"]))["working"]
            assert linked["source_id"] == source.source_id
            assert "autobiographical" in linked["zones"]
            turn, _ = await brain.ingest_turn(SCOPE, "tg:8", "Каким было твоё первое слово?")
            (opening,) = turn["memory"]["working"]
            assert opening["origin"] == linked["origin"]
            assert opening["origin"]["author_id"] == "writer"
            assert opening["origin"]["kind"] == "statement"
            assert not (await brain.recall_memory(SCOPE + "0", cues=["harbor"]))["working"]
            await brain.clear_expectations(SCOPE)
            assert not (await brain.recall_memory(SCOPE, cues=["harbor"]))["working"]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["local", "cloud"])
def test_only_evidence_can_resolve_a_plan_even_after_a_dream(kind: str, tmp_path: Path) -> None:
    async def run() -> None:
        async with backend(kind, tmp_path) as brain:
            await brain.ingest_turn(SCOPE, "first", "Заходили в мастерскую.")
            await brain.observe_scene(
                SCOPE, event_id="first", source="confirmed", episode_id="visit", facts=[VISIT], cues=["paint"],
            )
            turn, _ = await brain.ingest_turn(SCOPE, "next", "Краски?", memory_cues=["paint"])
            assert turn["memory"]["working"][0]["episode_id"] == "visit"
            assert (await brain.recall_memory(SCOPE, cues=["paint"]))["working"][0]["episode_id"] == "visit"
            assert (await brain.scene_memory(SCOPE))["facts"] == []

            reply = await brain.record_assistant_reply(scope_id=SCOPE, reply_id="plan", reply_text="Опубликую.")
            assert reply["accepted"]
            await brain.remember_intention(
                SCOPE, reply_id="plan", intention_id="post", topic="art", target=TARGET,
                not_before=brain.now() - timedelta(minutes=1),
            )
            dream = await brain.record_assistant_reply(
                scope_id=SCOPE, reply_id="wake", reply_text="Мне снилась публикация.", is_proactive=True,
            )
            assert dream["accepted"]
            await brain.record_dream(SCOPE, reply_id="wake", facts=[TARGET], cues=["art"])
            memory = await brain.recall_memory(SCOPE, cues=["art"], probe=[TARGET])
            assert memory["probe"]["status"] == "unknown"
            assert {row["source"] for row in memory["working"]} == {"dream", "intention"}
            assert (await brain.recall_memory(SCOPE + "0"))["working"] == []

            update, _ = await brain.ingest_turn(SCOPE, "done", "Прочёл опубликованное.")
            assert any(row.get("intention_id") == "post" for row in update["memory"]["working"])
            await brain.observe_scene(SCOPE, event_id="done", source="observed", facts=[TARGET])
            await brain.resolve_intention_memory(SCOPE, intention_id="post", event_id="done", outcome="completed")
            after = await brain.recall_memory(SCOPE, cues=["art"], probe=[TARGET])
            assert after["probe"]["status"] == "verified"
            assert all(row["source"] != "intention" for row in after["working"])
            assert (await brain.clear_expectations(SCOPE))["applied"]
            assert (await brain.recall_memory(SCOPE))["working"] == []

    asyncio.run(run())


def test_legacy_cloud_starts_without_claiming_to_have_erased_anything(tmp_path: Path) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == "test-tenant"
        if request.method == "PUT":
            sheet = json.loads(request.content)
            assert sheet["persona_id"] == ENABLED.persona_id
            unknown = sorted(set(sheet) & {"memory_neurons", "governor_in_decisions", "governor_axes"})
            if unknown:
                return httpx.Response(422, json={"detail": f"Unknown character fields: {unknown}"})
            return httpx.Response(200, json={"revision": 1})
        if request.method == "DELETE":
            return httpx.Response(403, json={"detail": "forbidden"})
        return httpx.Response(404, json={"detail": "Not Found"})

    async def run() -> None:
        brain = CloudBrain(
            AsyncBrainEngine(api_key="test-tenant", base_url="http://cloud", transport=httpx.MockTransport(serve)),
            profile=ENABLED, appraiser=None, life_store=AsyncSQLiteStateStore(str(tmp_path / "life.db")),
        )
        try:
            await brain.start()
            with pytest.raises(NotImplementedError):
                await brain.recall_memory(SCOPE)
            with pytest.raises(BrainHTTPError, match="403"):
                await brain.clear_expectations(SCOPE)
        finally:
            await brain.shutdown()

    asyncio.run(run())


def test_cloud_118_keeps_memory_and_home_time_when_scene_clock_is_unsupported(tmp_path: Path) -> None:
    calls = []

    def serve(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if request.method == "PUT" and "scene_clock" in body:
            return httpx.Response(422, json={"detail": "Unknown character fields: ['scene_clock']"})
        if request.method == "PUT":
            assert body["memory_neurons"] and body["timezone"] == ENABLED.timezone
            return httpx.Response(200, json={"revision": 1})
        assert request.url.path == "/v1/ingest" and body["memory_cues"] == ["city"]
        return httpx.Response(200, json={"event_applied": True})

    async def run() -> None:
        brain = CloudBrain(
            AsyncBrainEngine(api_key="test-tenant", base_url="http://cloud", transport=httpx.MockTransport(serve)),
            profile=replace(ENABLED, scene_clock=True), appraiser=None,
            life_store=AsyncSQLiteStateStore(str(tmp_path / "old_cloud.db")),
        )
        await brain.start()
        try:
            assert not brain.profile.scene_clock
            await brain.ingest_turn(SCOPE, "first", "Мы в Токио.", memory_cues=["city"])
            assert len(calls) == 3
        finally:
            await brain.shutdown()

    asyncio.run(run())


def test_cloud_119_preserves_scene_clock_when_routing_is_unsupported(tmp_path: Path) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.method == "PUT":
            if "memory_routing" in body:
                return httpx.Response(422, json={"detail": "Unknown character fields: ['memory_routing']"})
            assert body["scene_clock"] and body["memory_neurons"]
            return httpx.Response(200, json={"revision": 1})
        assert request.url.path == "/v1/ingest" and body["memory_cues"] == ["city"]
        return httpx.Response(200, json={"event_applied": True})

    async def run() -> None:
        brain = CloudBrain(
            AsyncBrainEngine(api_key="test-tenant", base_url="http://cloud", transport=httpx.MockTransport(serve)),
            profile=replace(ENABLED, scene_clock=True, memory_routing=True), appraiser=None,
            life_store=AsyncSQLiteStateStore(str(tmp_path / "old_cloud.db")),
        )
        try:
            await brain.start()
            assert brain.profile.scene_clock and brain.profile.memory_neurons and not brain.profile.memory_routing
            await brain.ingest_turn(SCOPE, "first", "Мы в Токио.", memory_cues=["city"])
        finally:
            await brain.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["local", "cloud"])
def test_coordinator_delivers_private_focus_via_heartbeat(kind, tmp_path):
    async def run():
        profile = replace(ENABLED, memory_routing=True, memory_coordinator=True)
        async with backend(kind, tmp_path, profile) as brain:
            await brain.record_assistant_reply(scope_id=SCOPE, reply_id="r1", reply_text="I will write.", is_proactive=False)
            await brain.record_memory_source(SCOPE, source=MemorySource(
                source_id="note", observer_id="author", author_id="author", kind="statement",
                channel="reply", event_id="r1", delivery_id="ok", occurred_at=brain.now(),
            ))
            await brain.remember_intention(SCOPE, intention_id="write", reply_id="r1", topic="book",
                                          target=TARGET, not_before=brain.now() - timedelta(minutes=1))
            tick = await brain.heartbeat_tick(scope_id=SCOPE)
            assert "reservation_id" not in tick
            assert tick["memory"]["coordination"]["reflection"] == {
                "action": "revisit_intention", "grounds": ["r1"], "intention_id": "write", "source_id": "note",
            }
            other = await brain.recall_memory(SCOPE + "0", cues=["book"])
            assert other["coordination"]["status"] == "no_match" and "note" not in str(other)

    asyncio.run(run())
