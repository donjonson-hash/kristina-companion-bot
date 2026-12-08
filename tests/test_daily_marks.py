"""Ежедневные отметки переживают перезапуск бота (без сети).

Запуск из корня репозитория: python -m pytest tests/test_daily_marks.py
"""

import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daily_marks import DRAFT_KEY, DailyMarks, sleep_key, utc_day  # noqa: E402


def test_mark_survives_a_new_instance_on_the_same_database() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "history.db")
        first = DailyMarks(db)
        assert not first.done(DRAFT_KEY, "2026-12-08")
        first.mark(DRAFT_KEY, "2026-12-08")

        restarted = DailyMarks(db)  # «перезапуск»: новый объект, та же база
        assert restarted.done(DRAFT_KEY, "2026-12-08")
        assert not restarted.done(DRAFT_KEY, "2026-12-09")  # новый день — снова можно


def test_payload_is_kept_only_for_its_own_day() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        marks = DailyMarks(str(Path(tmp) / "history.db"))
        report = {"dream_seed": {"dominant_themes": ["empathy_963"], "vividness": 0.3}, "at": datetime(2026, 12, 8, tzinfo=timezone.utc)}
        marks.mark(sleep_key("companion:a"), "2026-12-08", report)

        saved = DailyMarks(marks.db_path).payload(sleep_key("companion:a"), "2026-12-08")
        assert saved is not None and saved["dream_seed"]["dominant_themes"] == ["empathy_963"]
        assert saved["at"].startswith("2026-12-08")  # дата сохраняется строкой
        assert marks.payload(sleep_key("companion:a"), "2026-12-09") is None
        assert marks.payload(sleep_key("companion:b"), "2026-12-08") is None
        assert marks.payload(DRAFT_KEY, "2026-12-08") is None


def test_keys_are_independent_and_a_new_mark_replaces_the_old_one() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        marks = DailyMarks(str(Path(tmp) / "history.db"))
        marks.mark(sleep_key("companion:a"), "2026-12-08", {"n": 1})
        assert not marks.done(sleep_key("companion:b"), "2026-12-08")
        assert not marks.done(DRAFT_KEY, "2026-12-08")
        marks.mark(sleep_key("companion:a"), "2026-12-09", {"n": 2})
        assert marks.payload(sleep_key("companion:a"), "2026-12-09") == {"n": 2}
        assert not marks.done(sleep_key("companion:a"), "2026-12-08")


def test_broken_payload_does_not_crash() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        marks = DailyMarks(str(Path(tmp) / "history.db"))
        marks.mark(DRAFT_KEY, "2026-12-08")
        with sqlite3.connect(marks.db_path) as conn:
            conn.execute("UPDATE daily_marks SET payload = 'не JSON' WHERE key = ?", (DRAFT_KEY,))
        assert marks.payload(DRAFT_KEY, "2026-12-08") is None
        assert marks.done(DRAFT_KEY, "2026-12-08")


def test_table_lives_next_to_the_chat_history() -> None:
    """Таблица создаётся в той же базе, что и история, не мешая её таблицам."""
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "history.db")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)")
            conn.execute("INSERT INTO messages (content) VALUES ('привет')")
        DailyMarks(db).mark(DRAFT_KEY, "2026-12-08")
        with sqlite3.connect(db) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert {"messages", "daily_marks"} <= tables
            assert conn.execute("SELECT content FROM messages").fetchone()[0] == "привет"


def test_utc_day_format() -> None:
    assert utc_day(datetime(2026, 12, 8, 23, 59, tzinfo=timezone.utc)) == "2026-12-08"
    assert utc_day(datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc)) == "2026-12-09"
    assert len(utc_day()) == 10
