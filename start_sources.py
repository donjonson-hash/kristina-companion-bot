"""Метки источников из ссылок вида t.me/<bot>?start=<метка>.

Запоминается первая метка, с которой человек пришёл в бота (first touch). Ссылки оплаты
`sub_...` сюда не попадают. По команде /sources админ видит, сколько людей пришло
с каждой метки. Модуль не зависит от Telegram.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone

from sqlite_util import managed_connection

_LABEL_RE = re.compile(r"^[a-z0-9_]{1,32}$")


def normalize_label(arg: str | None) -> str | None:
    """Метка из параметра /start или None, если это не метка (пусто, оплата, мусор)."""
    label = (arg or "").strip().lower()
    if not label or label.startswith("sub_") or not _LABEL_RE.match(label):
        return None
    return label


class SourceLog:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS start_sources (
                    tg_user_id INTEGER PRIMARY KEY,
                    source TEXT NOT NULL,
                    first_seen TEXT NOT NULL
                )
                """
            )

    def _connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return managed_connection(self.db_path, timeout=15.0, row_factory=False, pragmas=("journal_mode=WAL",))

    def record(self, tg_user_id: int, arg: str | None, now: datetime | None = None) -> bool:
        """Сохраняет метку, если у человека её ещё нет. True — записана новая."""
        label = normalize_label(arg)
        if label is None:
            return False
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO start_sources (tg_user_id, source, first_seen) VALUES (?, ?, ?)",
                (tg_user_id, label, moment),
            )
            return cur.rowcount == 1

    def erase(self, tg_user_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM start_sources WHERE tg_user_id = ?", (tg_user_id,))

    def counts(self, days: int | None = None, now: datetime | None = None) -> list[tuple[str, int]]:
        """Сколько людей пришло с каждой метки (за последние days дней или за всё время)."""
        query = "SELECT source, COUNT(*) FROM start_sources"
        params: tuple[str, ...] = ()
        if days is not None:
            since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
            query += " WHERE first_seen >= ?"
            params = (since.astimezone(timezone.utc).isoformat(),)
        query += " GROUP BY source ORDER BY COUNT(*) DESC, source"
        with self._lock, self._connect() as conn:
            return [(str(s), int(n)) for s, n in conn.execute(query, params).fetchall()]


def format_report(week: list[tuple[str, int]], month: list[tuple[str, int]], total: list[tuple[str, int]]) -> str:
    def block(title: str, rows: list[tuple[str, int]]) -> str:
        body = "\n".join(f"  {s}: {n}" for s, n in rows) if rows else "  —"
        return f"{title}\n{body}"

    return "\n\n".join(
        [block("Источники за 7 дней:", week), block("За 30 дней:", month), block("За всё время:", total)]
    )
