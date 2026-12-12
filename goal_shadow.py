"""Read-only, single-pass evaluation of private goals for Kristina Affection."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

from kristina_brain import AsyncSQLiteStateStore, BrainEngine, FixedClock

from shadow_source import Case, snapshot

# These are experimental preferences of this character, not rules for selecting a goal.
LONG_GAP = timedelta(hours=6)


@dataclass
class Counts:
    episodes_available: bool
    relationships: int = 0
    observed_intervals: int = 0
    long_intervals: int = 0
    clarifications: int = 0
    refusals: int = 0
    recap_proposals: int = 0
    reflection_proposals: int = 0
    waiting: int = 0
    waiting_without_observations: int = 0
    proposals_without_memory: int = 0


def _opportunity(metric: str, signal: str, method: str) -> dict[str, Any]:
    # A single hypothetical step. Every pass starts with a fresh, unmodified scene.
    return {
        "metric": metric,
        "keys": [signal],
        "level": 0,
        "value": 2.0,
        "deadline": 1,
        "actions": [{"name": method, "cost": 1.0, "limit": 1}],
    }


async def _event(brain: BrainEngine, scope: str, label: str) -> str:
    # These are local replay anchors. Only a neutral marker reaches the engine.
    event = await brain.ingest_message(scope_id=scope, event_id=label, user_input="Observation")
    if not event["event_applied"]:
        raise RuntimeError("Duplicate observation in a fresh replay")
    return label


async def _learn(brain: BrainEngine, scope: str, signal: str, observed: tuple[bool, ...]) -> set[str]:
    sources: set[str] = set()
    if not observed:
        return sources
    prior = await _event(brain, scope, f"{signal}-0")
    for index, occurred in enumerate(observed, 1):
        label = f"{signal}-{index}"
        await brain.open_expectation(scope, expectation_id=label, key=signal, source_event_id=prior)
        prior = await _event(brain, scope, label)
        await brain.resolve_expectation(
            scope,
            expectation_id=label,
            outcome_event_id=prior,
            outcome="occurred" if occurred else "did_not_occur",
        )
        sources.add(prior)
    return sources


async def _compare(brain: BrainEngine, scope: str, case: Case, counts: Counts) -> None:
    intervals = tuple(end - start >= LONG_GAP for start, end in pairwise(case.times))
    counts.relationships += 1
    counts.observed_intervals += len(intervals)
    counts.long_intervals += sum(intervals)
    counts.clarifications += case.outcomes.count("resolve")
    counts.refusals += case.outcomes.count("ignore")

    # Never classify silence, button presses or a candidate reply as an outcome.
    facts = {"recap_ready": await _learn(brain, scope, "long_gap", intervals)}
    offers = [_opportunity("recap_ready", "long_gap", "outline_recap")]
    if case.has_open:
        observed = tuple(outcome == "resolve" for outcome in case.outcomes)
        facts["private_reflection_ready"] = await _learn(brain, scope, "clarified", observed)
        offers.append(_opportunity("private_reflection_ready", "clarified", "reflect_privately"))

    async def consider(subject: str) -> str | None:
        result = await brain.consider_goals(
            subject, event_id=await _event(brain, subject, "scene"), tick=0, opportunities=offers
        )
        if result["command"] is not None:
            raise RuntimeError("Unexpected command during observation")
        goal = result["active"]
        if goal is None:
            return None
        metric = goal["metric"]
        if not goal["evidence"] or set(goal["evidence"]) != facts.get(metric):
            raise RuntimeError("Missing or mismatched supporting observations")
        return metric

    selected = await consider(scope)
    if selected == "recap_ready":
        counts.recap_proposals += 1
    elif selected == "private_reflection_ready":
        counts.reflection_proposals += 1
    else:
        counts.waiting += 1
        if not any(facts.values()):
            counts.waiting_without_observations += 1
    # Same opportunity set, fresh relationship, no learned outcomes or other context.
    if await consider(scope + ":control") is not None:
        counts.proposals_without_memory += 1


async def inspect_history(path: Path) -> dict[str, Any]:
    """Publish counts only if the input observations still match the source."""
    with snapshot(path) as view:
        counts = Counts(episodes_available=view.has_episodes)
        brain = BrainEngine(AsyncSQLiteStateStore(":memory:"), clock=FixedClock(datetime(2026, 1, 1, tzinfo=UTC)))
        await brain.start()
        try:
            for index, case in enumerate(view.cases):
                await _compare(brain, f"shadow:{index}", case, counts)
        finally:
            await brain.shutdown()
        if not view.unchanged():
            # This database also serves unrelated features, including daily marks.
            # Re-read once on a write. Do not publish old counts across a /clear.
            with snapshot(path) as current:
                if (
                    current.has_episodes != view.has_episodes
                    or current.cases != view.cases
                    or not current.unchanged()
                ):
                    return {"status": "source_changed"}
        return {"status": "ok", **asdict(counts)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-db", required=True, type=Path)
    args = parser.parse_args()
    if not hasattr(BrainEngine, "consider_goals"):
        parser.error("Run the observer with venv-shadow and requirements-shadow.txt")
    try:
        report = asyncio.run(inspect_history(args.history_db))
    except (OSError, sqlite3.Error):
        print(json.dumps({"status": "database_unavailable"}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
