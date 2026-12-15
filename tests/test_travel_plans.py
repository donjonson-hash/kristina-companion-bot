"""Обещание относится к календарю места, где оно прозвучало."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime

from kristina_brain import (
    AI_COMPANION_PACK,
    AsyncSQLiteStateStore,
    BrainEngine,
    FixedClock,
)

from brain_backend import LocalBrain
from companion_memory import MemoryBridge
from scene_continuity import SceneContinuity
from sqlite_util import managed_connection

SCOPE = "companion:travel"
PLAN = "Завтра я допишу рассказ."


@asynccontextmanager
async def journey(tmp_path, start):
    db = str(tmp_path / "history.db")
    with managed_connection(db) as conn:
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, tg_user_id INTEGER, role TEXT, content TEXT)")
        conn.execute("INSERT INTO messages VALUES (1, 17, 'assistant', ?)", (PLAN,))
    clock = FixedClock(start)
    brain = LocalBrain(BrainEngine(
        AsyncSQLiteStateStore(str(tmp_path / "brain.db")), clock=clock,
        profile=replace(AI_COMPANION_PACK, scene_clock=True, memory_neurons=True),
    ))
    await brain.start()
    try:
        await brain.ingest_turn(SCOPE, "arrive", "Мы в Нью-Йорке.")
        await brain.observe_scene(SCOPE, event_id="arrive", source="confirmed", agent_timezone="America/New_York",
                                  facts=[{"subject": "pair", "relation": "place", "value": "nyc"}])
        reply = await brain.record_assistant_reply(scope_id=SCOPE, reply_id="r1", reply_text=PLAN)
        assert reply["accepted"]
        yield db, brain, clock
    finally:
        await brain.shutdown()


def test_new_york_tomorrow_survives_a_flight_and_a_short_dst_day(tmp_path):
    async def run():
        # В Нью-Йорке ещё 7 марта. В Стокгольме уже 8 марта.
        async with journey(tmp_path, datetime(2026, 3, 8, 4, 59, tzinfo=UTC)) as (db, brain, clock):
            await MemoryBridge(db).plan(brain, SCOPE, 17, 1, "r1", PLAN)
            memory = MemoryBridge(db)

            async def visible():
                return PLAN in (await memory.context(brain, SCOPE, 17, SceneContinuity(), labels=[])).values()

            assert not await visible()
            clock.advance(minutes=1)
            assert await visible()
            # В Токио и дома уже 9 марта, но в Нью-Йорке ещё 23:59 восьмого.
            clock.advance(hours=22, minutes=59)
            await brain.ingest_turn(SCOPE, "flight", "Мы в Токио.")
            await brain.observe_scene(SCOPE, event_id="flight", source="confirmed", agent_timezone="Asia/Tokyo",
                                      facts=[{"subject": "pair", "relation": "place", "value": "tokyo",
                                              "replaces": "arrive"}])
            await memory.retire(brain, SCOPE, 17, "flight")
            assert await visible()
            clock.advance(minutes=1)
            assert not await visible()
            await brain.ingest_turn(SCOPE, "later", "Идём дальше.")
            await memory.retire(brain, SCOPE, 17, "later")
            assert all(row["source"] != "intention" for row in (await brain.recall_memory(SCOPE))["working"])

    asyncio.run(run())


def test_old_plan_without_a_zone_still_expires_at_home_midnight(tmp_path):
    async def run():
        async with journey(tmp_path, datetime(2026, 12, 15, 22, 59, tzinfo=UTC)) as (db, brain, clock):
            with managed_connection(db) as conn:
                conn.execute("""CREATE TABLE memory_refs (
                    message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, event_id TEXT NOT NULL,
                    kind TEXT NOT NULL, start INTEGER NOT NULL, size INTEGER NOT NULL, due TEXT,
                    UNIQUE (user_id, event_id))""")
                conn.execute("INSERT INTO memory_refs VALUES (1, 17, 'r1', 'plan', 1, ?, '2026-12-15')", (len(PLAN),))
            await brain.remember_intention(
                SCOPE, reply_id="r1", intention_id="plan:r1", topic="writing",
                target={"subject": "story", "relation": "status", "value": "done"},
                not_before=datetime(2026, 12, 14, 23, tzinfo=UTC),
            )
            memory = MemoryBridge(db)
            assert PLAN in (await memory.context(brain, SCOPE, 17, SceneContinuity(), labels=[])).values()
            clock.advance(minutes=1)
            assert not await memory.context(brain, SCOPE, 17, SceneContinuity(), labels=[])
            await brain.ingest_turn(SCOPE, "next", "Что нового?")
            await memory.retire(brain, SCOPE, 17, "next")
            assert all(row["source"] != "intention" for row in (await brain.recall_memory(SCOPE))["working"])

    asyncio.run(run())
