"""Short-lived SQLite connections that are always closed.

``with sqlite3.connect(...) as conn`` only commits or rolls back; it does not
close the connection. The bot opened a fresh connection on every quota check,
history append and memory read and relied on the garbage collector to close it.
Under load the process held hundreds of open database files (each WAL
connection keeps the db, -wal and -shm open) until it hit the file limit and
every new open failed with ``sqlite3.OperationalError: unable to open database
file`` -- the bot then silently stopped answering.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def managed_connection(
    db_path: str | Path,
    *,
    timeout: float = 15.0,
    row_factory: bool = True,
    pragmas: Sequence[str] = ("journal_mode=WAL",),
) -> Iterator[sqlite3.Connection]:
    """Open, yield, commit (or roll back on error) and always close."""
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    try:
        if row_factory:
            conn.row_factory = sqlite3.Row
        for pragma in pragmas:
            conn.execute(f"PRAGMA {pragma};")
        with conn:
            yield conn
    finally:
        conn.close()
