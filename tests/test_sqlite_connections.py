"""Regression: every short-lived SQLite connection must be closed.

Production bot hit "sqlite3.OperationalError: unable to open database file" after
hours of uptime because connections were left for the GC to close and file
descriptors piled up until the process limit.
"""

from __future__ import annotations

import gc
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlite_util import managed_connection  # noqa: E402

FD_DIR = Path("/proc/self/fd")


def _open_fds() -> int:
    return len(os.listdir(FD_DIR))


@pytest.mark.skipif(not FD_DIR.exists(), reason="needs /proc/self/fd")
def test_managed_connection_closes_without_gc(tmp_path: Path) -> None:
    db = tmp_path / "x.sqlite3"
    with managed_connection(db) as conn:
        conn.execute("CREATE TABLE t (v INTEGER)")
    gc.disable()
    try:
        before = _open_fds()
        for i in range(200):
            with managed_connection(db) as conn:
                conn.execute("INSERT INTO t VALUES (?)", (i,))
        assert _open_fds() <= before + 1
    finally:
        gc.enable()
    with managed_connection(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 200


def test_managed_connection_rolls_back_and_closes_on_error(tmp_path: Path) -> None:
    db = tmp_path / "y.sqlite3"
    with managed_connection(db) as conn:
        conn.execute("CREATE TABLE t (v INTEGER)")
    captured: list[sqlite3.Connection] = []
    with pytest.raises(RuntimeError):
        with managed_connection(db) as conn:
            captured.append(conn)
            conn.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")
    with pytest.raises(sqlite3.ProgrammingError):
        captured[0].execute("SELECT 1")
    with managed_connection(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0


@pytest.mark.skipif(not FD_DIR.exists(), reason="needs /proc/self/fd")
def test_quota_checks_do_not_leak_descriptors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stars_billing import StarsLedgerDB

    ledger = StarsLedgerDB(tmp_path / "stars.sqlite3")
    gc.disable()
    try:
        before = _open_fds()
        for n in range(300):
            ledger.check_and_consume_message(1000 + n % 5)
        assert _open_fds() <= before + 1
    finally:
        gc.enable()
