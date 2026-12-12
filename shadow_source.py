"""Read a bounded projection of Affection history without importing the Telegram bot."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from stars_billing import SCENE_OPENERS

_OPENERS = tuple(text for scene in SCENE_OPENERS.values() for text in scene.values())
# Button-generated scene starters are stored as user messages in both versions of the bot.
_USER = "role='user' AND content NOT IN (" + ",".join("?" for _ in _OPENERS) + ")"


@dataclass(frozen=True)
class Case:
    times: tuple[datetime, ...]
    outcomes: tuple[str, ...]
    has_open: bool


@dataclass(frozen=True)
class View:
    cases: tuple[Case, ...]
    has_episodes: bool
    unchanged: Callable[[], bool] = field(repr=False)
    anchors: tuple[int, ...] = field(repr=False)


def _times(db: sqlite3.Connection, user: int) -> tuple[datetime, ...]:
    rows = db.execute(
        f"SELECT created_at FROM messages WHERE tg_user_id=? AND {_USER} ORDER BY id DESC LIMIT 17",
        (user, *_OPENERS),
    )
    times: list[datetime] = []
    for (timestamp,) in rows:
        try:
            at = datetime.fromisoformat(timestamp)
        except (TypeError, ValueError):
            break
        # Only contiguous intervals are observable. Never bridge a bad clock reading.
        if at.tzinfo is None or (times and at > times[-1]):
            break
        times.append(at)
    return tuple(reversed(times))


def _case(db: sqlite3.Connection, user: int, has_episodes: bool) -> Case:
    times = _times(db, user)
    if not has_episodes:
        return Case(times, (), False)

    # The episode writer verifies quotes against actual incoming turns. Keep only
    # the classification and count a closing event once even if it links two rows.
    rows = db.execute(
        """SELECT min(outcome) FROM reply_experiences
           WHERE user_id=? AND closed_by<>origin AND outcome IN ('resolve','ignore')
             AND trim(evidence, char(9,10,11,12,13,32))<>''
           GROUP BY closed_by HAVING min(outcome)=max(outcome)
           ORDER BY closed_by DESC LIMIT 16""",
        (user,),
    ).fetchall()
    opened = db.execute(
        """SELECT 1 FROM reply_experiences
           WHERE user_id=? AND closed_by IS NULL AND considered_at IS NULL
             AND trim(heard, char(9,10,11,12,13,32))<>'' AND own_action=''
           LIMIT 1""",
        (user,),
    ).fetchone()
    return Case(times, tuple(row[0] for row in reversed(rows)), opened is not None)


def _version(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA data_version").fetchone()[0]


@contextmanager
def snapshot(path: Path) -> Iterator[View]:
    """Release the read transaction before analysis. Discard results after any intervening commit."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.3)) as db:
        db.execute("PRAGMA query_only=ON")
        version = _version(db)
        db.execute("BEGIN")
        has_episodes = (
            db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_experiences'").fetchone()
            is not None
        )
        users = db.execute(
            f"""SELECT tg_user_id FROM messages
                WHERE id >= COALESCE((SELECT id FROM messages ORDER BY id DESC LIMIT 1 OFFSET 4095), 0)
                  AND {_USER}
                GROUP BY tg_user_id ORDER BY max(id) DESC LIMIT 64""",
            _OPENERS,
        )
        cases, anchors = [], []
        for (user,) in users:
            # The oldest row in a conversation survives window shifts. /clear removes
            # it, and messages.id is AUTOINCREMENT. No Telegram ID leaves this reader.
            anchor = db.execute("SELECT min(id) FROM messages WHERE tg_user_id=?", (user,)).fetchone()[0]
            anchors.append(anchor)
            cases.append(_case(db, user, has_episodes))
        db.rollback()
        yield View(tuple(cases), has_episodes, lambda: _version(db) == version, tuple(anchors))
