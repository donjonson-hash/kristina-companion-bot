"""Exercise the real core against temporary Affection history. No Telegram credentials."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from goal_shadow import BrainEngine, inspect_history

NOW = datetime(2026, 1, 15, 10, tzinfo=UTC)


@unittest.skipUnless(hasattr(BrainEngine, "consider_goals"), "requires the separate shadow environment")
class GoalShadowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "history.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, tg_user_id INTEGER,
                                  role TEXT, content TEXT, created_at TEXT);
            CREATE INDEX idx_msg_user ON messages(tg_user_id, id);
        """)

    def history(self, user, *hours_ago):
        with self.db:
            self.db.executemany(
                "INSERT INTO messages VALUES (NULL,?,'user','private text',?)",
                [(user, (NOW - timedelta(hours=h)).isoformat()) for h in hours_ago],
            )

    async def test_same_last_turn_different_histories_and_no_outbound_actions(self):
        self.history(701, 14, 7, 0)
        self.history(702, 2, 1, 0)
        self.history(703, 0)  # No next observation. Time since this row cannot teach anything.
        before = self.db.execute("PRAGMA data_version").fetchone()
        with (
            patch.object(BrainEngine, "claim_goal", side_effect=AssertionError("claimed a goal")),
            patch.object(BrainEngine, "record_goal_step", side_effect=AssertionError("executed a step")),
            patch.object(BrainEngine, "record_assistant_reply", side_effect=AssertionError("sent a reply")),
            patch("socket.socket.connect", side_effect=AssertionError("unexpected network call")),
        ):
            report = await inspect_history(self.path)
            self.assertEqual(report, await inspect_history(self.path))
        self.assertFalse(report["episodes_available"])
        self.assertEqual(report["relationships"], 3)
        self.assertEqual(report["observed_intervals"], 4)
        self.assertEqual(report["long_intervals"], 2)
        self.assertEqual(report["recap_proposals"], 1)
        self.assertEqual(report["waiting"], 2)
        self.assertEqual(report["waiting_without_observations"], 1)
        self.assertEqual(report["proposals_without_memory"], 0)
        self.assertEqual(before, self.db.execute("PRAGMA data_version").fetchone())
        with self.db:
            self.db.execute("DELETE FROM messages WHERE tg_user_id = 701")
        cleared = await inspect_history(self.path)
        self.assertEqual(cleared["relationships"], 2)
        self.assertEqual(cleared["recap_proposals"], 0)

    async def test_clarification_and_refusal_only_apply_to_an_available_private_reflection(self):
        self.db.execute("""CREATE TABLE reply_experiences(
            user_id INTEGER, origin INTEGER, closed_by INTEGER, outcome TEXT, evidence TEXT,
            heard TEXT DEFAULT 'source', considered_at INTEGER, own_action TEXT DEFAULT '')""")
        for user, outcome in [(11, "resolve"), (12, "ignore"), (13, "resolve")]:
            self.history(user, 2, 1, 0)
            with self.db:
                self.db.executemany(
                    "INSERT INTO reply_experiences(user_id, origin, closed_by, outcome, evidence) "
                    "VALUES (?, ?, ?, ?, 'private evidence')",
                    [(user, n, n + 1, outcome) for n in (1, 3)],
                )
                if user != 13:
                    self.db.execute("INSERT INTO reply_experiences(user_id, origin) VALUES (?, 5)", (user,))
        report = await inspect_history(self.path)
        self.assertTrue(report["episodes_available"])
        self.assertEqual(report["reflection_proposals"], 1)
        self.assertEqual(report["waiting"], 2)
        self.assertEqual(report["proposals_without_memory"], 0)
        self.assertEqual((report["clarifications"], report["refusals"]), (4, 2))
        with self.db:
            self.db.execute("UPDATE reply_experiences SET considered_at=8 WHERE user_id=11 AND origin=5")
        self.assertEqual((await inspect_history(self.path))["reflection_proposals"], 0)

    async def test_clear_racing_evaluation_discards_even_the_aggregate(self):
        self.history(11, 12, 6, 0)
        consider = BrainEngine.consider_goals

        async def concurrent_clear(brain, *args, **kwargs):
            result = await consider(brain, *args, **kwargs)
            with self.db:
                self.db.execute("DELETE FROM messages")
            return result

        with patch.object(BrainEngine, "consider_goals", concurrent_clear):
            self.assertEqual(await inspect_history(self.path), {"status": "source_changed"})
        self.assertEqual((await inspect_history(self.path))["relationships"], 0)

    async def test_writes_to_unrelated_tables_do_not_starve_observation(self):
        self.history(11, 12, 6, 0)
        self.db.execute("CREATE TABLE marks(day INTEGER)")
        consider = BrainEngine.consider_goals

        async def concurrent_mark(brain, *args, **kwargs):
            with self.db:
                self.db.execute("INSERT INTO marks VALUES (1)")
            return await consider(brain, *args, **kwargs)

        with patch.object(BrainEngine, "consider_goals", concurrent_mark):
            report = await inspect_history(self.path)
        self.assertEqual(report["recap_proposals"], 1)

    def test_standalone_run_needs_no_bot_or_writable_database_file(self):
        self.history(123456789, 12, 6, 0)
        self.db.close()  # SQLite removes WAL side files on last close.
        self.path.chmod(0o444)
        original = self.path.read_bytes()
        result = subprocess.run(
            [sys.executable, "-B", "-m", "goal_shadow", "--history-db", str(self.path)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        self.assertEqual(json.loads(result.stdout)["recap_proposals"], 1)
        self.assertEqual(original, self.path.read_bytes())
        for private in ("123456789", "private text", "2026-01-", str(self.path), "shadow:"):
            self.assertNotIn(private, result.stdout + result.stderr)
