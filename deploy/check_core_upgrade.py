"""Проверка нового Brain Core на копии рабочей базы. Рабочую базу только читает.

    python deploy/check_core_upgrade.py data/companion_brain_state.db

Запускать интерпретатором из окружения с НОВЫМ ядром; бот при этом может работать.
Снимает согласованную копию, запускает на ней ядро и убеждается, что прежние строки на месте,
состояние каждого собеседника читается, а слот, квитанция и новое событие записываются.
Содержимое переписки не выводит. Код возврата 0 — можно обновлять.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import kristina_brain
from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore, BrainEngine

PROBE = "companion:upgrade-check"


def snapshot(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)


def fingerprint(path: Path) -> dict[str, tuple[int, str]]:
    """Число строк и хэш содержимого каждой таблицы, независимо от порядка строк."""
    result = {}
    with closing(sqlite3.connect(path)) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for table in tables:
            columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
            names = ", ".join(f'"{c}"' for c in sorted(columns))
            rows = sorted(repr(row) for row in conn.execute(f'SELECT {names} FROM "{table}"'))
            result[table] = (len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest())
    return result


def scopes(path: Path) -> list[str]:
    found: set[str] = set()
    with closing(sqlite3.connect(path)) as conn:
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            if any(r[1] == "scope_id" for r in conn.execute(f'PRAGMA table_info("{table}")')):
                found.update(r[0] for r in conn.execute(f'SELECT DISTINCT scope_id FROM "{table}"') if r[0])
    return sorted(found)


async def exercise(path: Path, known: list[str]) -> None:
    engine = BrainEngine(AsyncSQLiteStateStore(str(path)), profile=AI_COMPANION_PACK)
    await engine.start()
    try:
        for scope in known:
            await engine.get_world_context(scope_id=scope)
            await engine.emotions.get_emotional_state(scope)
            await engine.scene_memory(scope)
            await engine.expectations(scope)
            await engine.heartbeat_tick(scope_id=scope, commit_proactive_send=False)
        # Полный путь записи — на выдуманном собеседнике.
        slot = await engine.claim_proactive_slot(PROBE)
        done = await engine.confirm_proactive_delivery(
            PROBE, reservation_id=slot["reservation_id"], delivery_id="tg:check:1")
        event = await engine.ingest_message(scope_id=PROBE, event_id="check-1", user_input="проверка")
        if not done["applied"] or not event["event_applied"]:
            raise RuntimeError("probe writes were not applied")
    finally:
        await engine.shutdown()


async def migrate_only(path: Path) -> None:
    engine = BrainEngine(AsyncSQLiteStateStore(str(path)), profile=AI_COMPANION_PACK)
    await engine.start()
    await engine.shutdown()


def main() -> int:
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        print("usage: check_core_upgrade.py <companion_brain_state.db>", file=sys.stderr)
        return 2
    source = Path(sys.argv[1])
    print(f"Brain Core {kristina_brain.__version__}")
    # Рядом с базой, а не в /tmp: там может не хватить места.
    with tempfile.TemporaryDirectory(prefix="core-check-", dir=source.resolve().parent) as tmp:
        copy = Path(tmp) / "copy.db"
        snapshot(source, copy)
        before, known = fingerprint(copy), scopes(copy)
        print(f"копия: {len(before)} таблиц, {sum(n for n, _ in before.values())} строк, собеседников и областей: {len(known)}")

        asyncio.run(migrate_only(copy))
        after = fingerprint(copy)
        changed = [t for t in before if after.get(t) != before[t]]
        print("новые таблицы:", ", ".join(sorted(set(after) - set(before))) or "нет")
        if changed:
            print("ОШИБКА: запуск изменил прежние данные в таблицах:", ", ".join(changed))
            return 1

        asyncio.run(exercise(copy, known))
        with closing(sqlite3.connect(copy)) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            print("ОШИБКА: integrity_check:", integrity)
            return 1
    print("ГОТОВО: прежние данные целы, ядро читает и пишет. Можно обновлять.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
