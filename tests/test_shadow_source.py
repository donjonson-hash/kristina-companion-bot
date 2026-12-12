"""Affection observations on disposable SQLite histories only."""

from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shadow_source import Case, snapshot  # noqa: E402
from stars_billing import SCENE_OPENERS  # noqa: E402

START = datetime(2026, 12, 12, 10, tzinfo=timezone(timedelta(hours=5, minutes=30)))


class ShadowSourceTests(TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "history #1?.sqlite"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute(
            "CREATE TABLE messages(id INTEGER PRIMARY KEY, tg_user_id INTEGER, role TEXT, content TEXT, created_at TEXT)"
        )

    def message(self, user: int, minute: int, content: str = "private", role: str = "user") -> None:
        at = START + timedelta(minutes=minute)
        self.db.execute("INSERT INTO messages VALUES (NULL,?,?,?,?)", (user, role, content, at.isoformat()))

    def episodes(self) -> None:
        self.db.execute(
            """CREATE TABLE reply_experiences(
                user_id INTEGER, origin INTEGER, closed_by INTEGER, outcome TEXT, evidence TEXT,
                heard TEXT DEFAULT 'private', considered_at INTEGER, own_action TEXT DEFAULT '',
                PRIMARY KEY(user_id, origin))"""
        )

    def test_main_excludes_assistant_and_scene_buttons_without_exposing_content_or_ids(self) -> None:
        with self.db:
            self.message(12345678, 0)
            self.message(12345678, 1, role="assistant")
            for scene in SCENE_OPENERS.values():
                for text in scene.values():
                    self.message(12345678, 2, text)
                    self.message(98765432, 3, text)
            self.message(12345678, 4)
        with snapshot(self.path) as view:
            self.assertFalse(view.has_episodes)
            self.assertEqual(view.cases, (Case((START, START + timedelta(minutes=4)), (), False),))
            for value in ("private", "12345678", "98765432"):
                self.assertNotIn(value, repr(view))

    def test_bounds_follow_latest_real_user_messages_and_keep_each_history_separate(self) -> None:
        with self.db:
            for user in range(65):
                self.message(user, user)
            self.message(0, 99, role="assistant")
            for minute in range(65, 85):
                self.message(64, minute)
        with snapshot(self.path) as view:
            self.assertEqual(len(view.cases), 64)
            self.assertEqual(view.cases[-1].times, (START + timedelta(minutes=1),))
            self.assertEqual(view.cases[0].times, tuple(START + timedelta(minutes=i) for i in range(68, 85)))

    def test_bad_naive_or_reversed_timestamps_never_create_a_fictitious_gap(self) -> None:
        with self.db:
            for user, bad in enumerate(("unknown", "2026-12-12T10:01:00", "2026-12-13T00:00:00+00:00")):
                self.message(user, 0)
                self.db.execute("INSERT INTO messages VALUES (NULL,?,'user','private',?)", (user, bad))
                self.message(user, 2)
                self.message(user, 3)
        with snapshot(self.path) as view:
            self.assertEqual(len(view.cases), 3)
            for case in view.cases:
                self.assertEqual(case.times, (START + timedelta(minutes=2), START + timedelta(minutes=3)))

    def test_episode_confirmation_unique_closures_and_open_interest_are_per_user(self) -> None:
        with self.db:
            self.episodes()
            self.message(1, 1)
            self.message(2, 2)
            self.db.executemany(
                """INSERT INTO reply_experiences(user_id,origin,closed_by,outcome,evidence)
                   VALUES (?,?,?,?,?)""",
                [(1, n, n + 100, "resolve", "private") for n in range(18)]
                + [
                    (1, 20, 120, "ignore", "private"),
                    (1, 21, 120, "ignore", "private"),
                    (1, 22, 121, "ignore", " \t"),
                    (1, 23, 122, "open", "private"),
                    (1, 123, 123, "ignore", "private"),
                    (1, 25, 124, "resolve", "private"),
                    (1, 26, 124, "ignore", "private"),
                    (2, 20, 120, "resolve", "private"),
                ],
            )
            self.db.executemany(
                """INSERT INTO reply_experiences(user_id,origin,heard,considered_at,own_action)
                   VALUES (?,?,?,?,?)""",
                [
                    (1, 30, "private", None, ""),
                    (2, 30, "private", 70, ""),
                    (2, 31, " ", None, ""),
                    (2, 32, "private", None, "prior action"),
                ],
            )
        with snapshot(self.path) as view:
            self.assertTrue(view.has_episodes)
            second, first = view.cases
            self.assertEqual(first.outcomes, ("resolve",) * 15 + ("ignore",))
            self.assertTrue(first.has_open)
            self.assertEqual(second.outcomes, ("resolve",))
            self.assertFalse(second.has_open)
            self.assertNotIn("private", repr(view))

    def test_clear_during_analysis_is_not_blocked_and_invalidates_the_snapshot(self) -> None:
        with self.db:
            self.message(1, 1)
        with snapshot(self.path) as view:
            self.assertTrue(view.unchanged())
            with self.db:
                self.db.execute("DELETE FROM messages")
            self.assertFalse(view.unchanged())
        with snapshot(self.path) as view:
            self.assertEqual(view.cases, ())

    def test_read_only_does_not_create_files_or_modify_the_source(self) -> None:
        missing = self.path.with_name("missing.db")
        with self.assertRaises(sqlite3.OperationalError), snapshot(missing):
            self.fail("Opening a missing source must fail")
        self.assertFalse(missing.exists())
        original = self.path.read_bytes()
        with snapshot(self.path) as view:
            self.assertEqual(view.cases, ())
        self.assertEqual(self.path.read_bytes(), original)
