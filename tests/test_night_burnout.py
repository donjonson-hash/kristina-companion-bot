"""Regression: frequent heartbeats must not burn Kristina's emotions out overnight.

On kristina-brain-core 1.5.2 every heartbeat_tick applied the night energy drop
(-0.06) and creativity rise (+0.03) once per call, so the companion's own call
pattern (proactive loop every 30 min + silence_reason before replies) drove energy
to 0.0 and creativity to 1.0 in production (2026-12-09). Fixed in 1.8.1.
"""

import asyncio
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("kristina_brain")

from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore, BrainEngine  # noqa: E402
from brain_backend import LocalBrain  # noqa: E402
from kristina_brain.appraisal import Appraisal  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402

from brain_context import silence_reason  # noqa: E402

SCOPE = "companion:night"
EVENING = datetime(2026, 12, 1, 21, 0, tzinfo=timezone.utc)  # 22:00 Stockholm, before the night


async def _night(chat_messages: int) -> dict[str, float]:
    with tempfile.TemporaryDirectory() as tmp:
        clock = FixedClock(EVENING, default_tz="Europe/Stockholm")
        engine = BrainEngine(AsyncSQLiteStateStore(str(Path(tmp) / "b.db")), llm=None,
                             profile=AI_COMPANION_PACK, clock=clock)
        await engine.start()
        try:
            # a late chat: every reply first asks silence_reason (a heartbeat)
            for n in range(chat_messages):
                clock.advance(minutes=5)
                await silence_reason(LocalBrain(engine), SCOPE)
                await engine.ingest_message(
                    scope_id=SCOPE, event_id=f"m{n}", user_input="ещё не спишь?",
                    explicit_appraisal=Appraisal(reaction="neutral", intensity=0.0, source_quote="",
                                                 interest_action="keep", topic="", reflection=""),
                )
            # the proactive loop through the rest of the night: every 30 minutes
            for _ in range(16):
                clock.advance(minutes=30)
                await silence_reason(LocalBrain(engine), SCOPE)
            state: dict[str, float] = (await engine.emotions.get_emotional_state(SCOPE))["state"]
            return state
        finally:
            await engine.shutdown()


@pytest.mark.parametrize("chat_messages", [0, 12])
def test_night_does_not_burn_out_energy_or_saturate_creativity(chat_messages):
    state = asyncio.run(_night(chat_messages))
    assert state["energy"] > 0.2, state
    assert state["creativity"] < 0.95, state
