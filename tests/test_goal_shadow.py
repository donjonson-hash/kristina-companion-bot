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

from goal_shadow import BrainEngine, inspect_history, read_summary

NOW = datetime(2026, 1, 15, 10, tzinfo=UTC)


@unittest.skipUnless(hasattr(BrainEngine, "consider_goals"), "requires the separate shadow environment")
class GoalShadowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "history.db"
        self.state = Path(tmp.name) / "observer"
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
        baseline = await inspect_history(self.path, self.state)
        consider = BrainEngine.consider_goals

        async def concurrent_clear(brain, *args, **kwargs):
            result = await consider(brain, *args, **kwargs)
            with self.db:
                self.db.execute("DELETE FROM messages")
            return result

        with patch.object(BrainEngine, "consider_goals", concurrent_clear):
            self.assertEqual(await inspect_history(self.path, self.state), {"status": "source_changed"})
        self.assertEqual(read_summary(self.state), baseline)
        self.assertEqual((await inspect_history(self.path))["relationships"], 0)

    async def test_totals_count_new_choices_across_restarts_not_repeated_or_reordered_rows(self):
        self.history(123456789, 30)
        self.history(987654321, 30, 20)
        first = await inspect_history(self.path, self.state)
        self.assertEqual(first["last"]["recap_proposals"], 1)
        self.assertEqual(first["last"]["baselines"], 2)
        self.assertEqual(first["total_new_recaps"], 0)
        self.history(123456789, 20)  # Switches order, the other relationship keeps its proposal.
        changed = await inspect_history(self.path, self.state)
        self.assertEqual(changed["last"]["new_recaps"], 1)
        again = await inspect_history(self.path, self.state)
        self.assertEqual(again["last"]["new_recaps"], 0)
        self.assertEqual(again["total_new_recaps"], 1)
        self.history(123456789, 19)  # Tied odds, wait.
        self.assertEqual((await inspect_history(self.path, self.state))["last"]["waiting"], 1)
        self.history(123456789, 9)
        result = await inspect_history(self.path, self.state)
        self.assertEqual(result["total_new_recaps"], 2)
        self.assertEqual(result["passes"], 5)
        self.assertEqual(read_summary(self.state), result)
        for state_file in self.state.iterdir():
            for raw in (b"123456789", b"987654321", b"private text", b"2026-01-15T"):
                self.assertNotIn(raw, state_file.read_bytes())

    async def test_clear_and_reappearance_start_a_new_baseline(self):
        self.history(11, 0)
        await inspect_history(self.path, self.state)
        with self.db:
            self.db.execute("DELETE FROM messages")
        self.history(11, 24, 0)
        result = await inspect_history(self.path, self.state)
        self.assertEqual(result["last"]["baselines"], 1)
        self.assertEqual(result["total_new_recaps"], 0)
        self.assertEqual(result["last"]["recap_proposals"], 1)

    async def test_control_failure_does_not_advance_totals(self):
        self.history(11, 12, 0)
        first = await inspect_history(self.path, self.state)
        original = BrainEngine.consider_goals

        async def broken_control(brain, scope, **kwargs):
            if scope.endswith(":control"):
                return await original(brain, scope.removesuffix(":control"), **kwargs)
            return await original(brain, scope, **kwargs)

        with patch.object(BrainEngine, "consider_goals", broken_control):
            self.assertEqual(await inspect_history(self.path, self.state), {"status": "control_failed"})
        self.assertEqual(read_summary(self.state), first)

    async def test_state_cannot_write_into_history_via_hard_link(self):
        self.state.mkdir()
        (self.state / "goal-counts.sqlite3").hardlink_to(self.path)
        with self.assertRaises(ValueError):
            await inspect_history(self.path, self.state)
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_checkpoint'").fetchone())

    def test_two_processes_share_one_checkpoint_and_summary_requires_no_history(self):
        self.history(11, 10)
        args = [sys.executable, "-B", "-m", "goal_shadow", "--state-dir", str(self.state)]
        options = {"cwd": Path(__file__).resolve().parents[1], "text": True}
        observe = [*args, "--history-db", str(self.path)]
        subprocess.check_output(observe, **options)
        self.history(11, 0)
        with (
            subprocess.Popen(observe, stdout=subprocess.PIPE, **options) as a,
            subprocess.Popen(observe, stdout=subprocess.PIPE, **options) as b,
        ):
            results = [json.loads(p.communicate(timeout=30)[0]) for p in (a, b)]
        self.assertEqual(sorted(r["last"]["new_recaps"] for r in results), [0, 1])
        self.db.close()
        self.path.unlink()
        report = json.loads(subprocess.check_output([*args, "--summary"], **options))
        self.assertEqual(report["total_new_recaps"], 1)
        self.assertEqual(report["passes"], 3)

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
