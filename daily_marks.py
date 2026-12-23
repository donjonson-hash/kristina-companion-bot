"""Отметки «уже сделано сегодня», которые переживают перезапуск бота.

Раньше бот помнил выполненные за день задачи в памяти процесса, и после каждого рестарта
считал, что начался новый день: заново продвигал текст Кристины и запускал ночную
консолидацию ядра. Здесь отметки хранятся в SQLite рядом с историей сообщений.

К отметке можно приложить небольшой JSON — так сохраняется отчёт ночной консолидации,
из которого утром собирается материал сна.

Модуль не зависит от Telegram.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from contextlib import AbstractContextManager

from sqlite_util import managed_connection

logger = logging.getLogger("kristina_companion.daily_marks")


def utc_day(moment: datetime | None = None) -> str:
    """День по UTC в формате ГГГГ-ММ-ДД — граница «суток» для ежедневных задач."""
    return (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")


class DailyMarks:
    """SQLite-хранилище отметок: одна строка на ключ, хранится последний день выполнения."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_marks (
                    key TEXT PRIMARY KEY,
                    day TEXT NOT NULL,
                    payload TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def _connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return managed_connection(
            self.db_path, timeout=15.0, row_factory=False, pragmas=('journal_mode=WAL',)
        )

    def done(self, key: str, day: str) -> bool:
        """Выполнялась ли задача key в день day."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT day FROM daily_marks WHERE key = ?", (key,)).fetchone()
        return bool(row) and row[0] == day

    def mark(self, key: str, day: str, payload: Mapping[str, Any] | None = None) -> None:
        """Отмечает задачу выполненной в день day; payload сохраняется как JSON."""
        data = json.dumps(dict(payload), ensure_ascii=False, default=str) if payload is not None else None
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO daily_marks (key, day, payload, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET day = excluded.day, payload = excluded.payload, "
                "updated_at = excluded.updated_at",
                (key, day, data, now),
            )

    def erase(self, user_id: int, scope_id: str) -> None:
        """Удаляет отметки одного человека: напоминания о его событиях, сны и настроение его диалога."""
        events, suffix = f"event:{user_id}:", f":{scope_id}"
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM daily_marks WHERE substr(key, 1, ?) = ? OR substr(key, ?) = ?",
                (len(events), events, -len(suffix), suffix),
            )

    def payload(self, key: str, day: str) -> dict[str, Any] | None:
        """Приложенный JSON, если задача выполнялась именно в день day; иначе None."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT day, payload FROM daily_marks WHERE key = ?", (key,)).fetchone()
        if not row or row[0] != day or row[1] is None:
            return None
        try:
            data = json.loads(row[1])
        except ValueError:
            logger.warning("Broken payload for daily mark %s", key)
            return None
        return data if isinstance(data, dict) else None


def previous_day(day: str) -> str:
    """День перед day (YYYY-MM-DD)."""
    from datetime import date, timedelta

    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def sleep_key(scope_id: str) -> str:
    return f"sleep:{scope_id}"


DRAFT_KEY = "life:draft"
