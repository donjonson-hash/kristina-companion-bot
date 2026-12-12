"""Read-only, single-pass evaluation of private goals for Kristina Affection."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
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


async def _compare(brain: BrainEngine, scope: str, case: Case, counts: Counts) -> str | None:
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
    return selected


_DB_NAME = "goal-counts.sqlite3"


@contextmanager
def _locked_state(history: Path, folder: Path) -> Iterator[sqlite3.Connection]:
    """Serialize scans, including the read of history. Never lock the bot's own DB for writing."""
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / _DB_NAME
    if path.is_symlink() or path.resolve() == history.resolve() or (path.exists() and path.samefile(history)):
        raise ValueError("Use a separate observer state directory")
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name!='goal_checkpoint'").fetchone():
            raise ValueError("Unexpected database in observer state directory")
        db.execute("""CREATE TABLE IF NOT EXISTS goal_checkpoint(
                      id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB, choices TEXT, report TEXT)""")
        yield db


def _record_pass(
    db: sqlite3.Connection, path: Path, counts: Counts, choices: dict[int, str | None]
) -> dict[str, Any]:
    # Only compare relationships present in BOTH scans. A first sighting, return
    # after eviction, or fresh conversation after /clear establishes a new baseline.
    row = db.execute("SELECT secret, choices, report FROM goal_checkpoint WHERE id=1").fetchone()
    key, previous, prior = (
        (row[0], json.loads(row[1]), json.loads(row[2])) if row else (secrets.token_bytes(32), {}, {})
    )
    source = path.stat()
    current = {
        hmac.digest(key, f"{source.st_dev}:{source.st_ino}:{anchor}".encode(), "sha256").hex(): metric
        for anchor, metric in choices.items()
    }
    changes = [metric for token, metric in current.items() if token in previous and previous[token] != metric]
    now = datetime.now(UTC).isoformat(timespec="seconds")
    new_recaps = changes.count("recap_ready")
    new_reflections = changes.count("private_reflection_ready")
    report = {
        "status": "ok",
        "started_at": prior.get("started_at", now),
        "updated_at": now,
        "passes": prior.get("passes", 0) + 1,
        "total_new_recaps": prior.get("total_new_recaps", 0) + new_recaps,
        "total_new_reflections": prior.get("total_new_reflections", 0) + new_reflections,
        "last": {
            **asdict(counts),
            "baselines": len(current.keys() - previous.keys()),
            "new_recaps": new_recaps,
            "new_reflections": new_reflections,
        },
    }
    db.execute(
        "INSERT OR REPLACE INTO goal_checkpoint VALUES(1,?,?,?)",
        (key, json.dumps(current), json.dumps(report)),
    )
    return report


def read_summary(folder: Path) -> dict[str, Any]:
    uri = (folder / _DB_NAME).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute("SELECT report FROM goal_checkpoint WHERE id=1").fetchone()
    return json.loads(row[0]) if row else {"status": "no_accepted_pass"}


async def inspect_history(path: Path, state_dir: Path | None = None) -> dict[str, Any]:
    """Publish counts only if the input observations still match the source."""
    tracking = _locked_state(path, state_dir) if state_dir else nullcontext(None)
    with tracking as db, snapshot(path) as view:
        counts = Counts(episodes_available=view.has_episodes)
        choices = {}
        brain = BrainEngine(AsyncSQLiteStateStore(":memory:"), clock=FixedClock(datetime(2026, 1, 1, tzinfo=UTC)))
        await brain.start()
        try:
            for index, case in enumerate(view.cases):
                choices[view.anchors[index]] = await _compare(brain, f"shadow:{index}", case, counts)
        finally:
            await brain.shutdown()
        if not view.unchanged():
            # This database also serves unrelated features, including daily marks.
            # Re-read once on a write. Do not publish old counts across a /clear.
            with snapshot(path) as current:
                if (
                    current.has_episodes != view.has_episodes
                    or current.anchors != view.anchors
                    or current.cases != view.cases
                    or not current.unchanged()
                ):
                    return {"status": "source_changed"}
        if db is not None:
            if counts.proposals_without_memory:
                return {"status": "control_failed"}
            return _record_pass(db, path, counts, choices)
        return {"status": "ok", **asdict(counts)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--history-db", type=Path)
    mode.add_argument(
        "--summary", action="store_true", help="Read the latest accepted report without opening history"
    )
    parser.add_argument("--state-dir", type=Path, help="Private directory for counting changes across passes")
    args = parser.parse_args()
    if args.summary and not args.state_dir:
        parser.error("--summary requires --state-dir")
    if not hasattr(BrainEngine, "consider_goals"):
        parser.error("Run the observer with venv-shadow and requirements-shadow.txt")
    os.umask(0o077)
    try:
        if args.summary:
            report = read_summary(args.state_dir)
        else:
            report = asyncio.run(inspect_history(args.history_db, args.state_dir))
    except ValueError:
        print(json.dumps({"status": "invalid_state"}))
        return 1
    except (OSError, sqlite3.Error):
        print(json.dumps({"status": "database_unavailable"}))
        return 1
    print(json.dumps(report, sort_keys=True))
    if report["status"] == "source_changed":
        return 75
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
