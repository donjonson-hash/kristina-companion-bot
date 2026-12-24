"""/delete_my_data: после удаления ни в одной базе не остаётся следов человека, кроме явно разрешённых."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from kristina_brain import AsyncSQLiteStateStore, BrainEngine  # noqa: E402
from kristina_brain.appraisal import Appraisal  # noqa: E402

import data_erasure  # noqa: E402
from brain_backend import LocalBrain  # noqa: E402
from data_erasure import NO, YES, UserGates  # noqa: E402
from long_memory import LongMemory  # noqa: E402
from night_opinions import OpinionStore  # noqa: E402
from test_cloud_brain import cloud_brain  # noqa: E402
from test_companion_appraisal import isolated_bot  # noqa: E402, F401

UID, OTHER = 900_100_200, 900_100_201
SECRET = "маяк-в-Касабланке"
# Что остаётся намеренно: учёт оплат и лимитов. Номер человека — в этих колонках.
KEPT = {
    ("users", "tg_user_id"), ("daily_usage", "tg_user_id"), ("subscriptions", "tg_user_id"),
    ("user_entitlements", "user_id"), ("xtr_transactions", "user_id"), ("paysupport_tickets", "user_id"),
}


def traces(folder: Path, *needles: str) -> set[tuple[str, str]]:
    """Все (таблица, колонка) во всех базах, где встречается хотя бы одна из строк."""
    found = set()
    for path in folder.rglob("*.db"):
        with closing(sqlite3.connect(path)) as conn:
            for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                cursor = conn.execute(f'SELECT * FROM "{table}"')
                columns = [c[0] for c in cursor.description]
                for row in cursor:
                    for column, value in zip(columns, row, strict=True):
                        if any(n in str(value) for n in needles):
                            found.add((table, column))
    return found


@pytest.fixture
def bot(isolated_bot, tmp_path):  # noqa: F811
    bot = isolated_bot
    bot._call_llm = AsyncMock(return_value="Помню.")
    bot.BRAIN_STATE_DB = str(tmp_path / "leftover.db")
    return bot


def scope_of(bot, uid: int) -> str:
    return f"companion:{bot.hash_telegram_user(uid)}"


def ids_of(bot, uid: int) -> tuple[str, ...]:
    """Номер, идентификатор в ядре и хэши, под которыми ядро хранит квитанции событий."""
    scope = scope_of(bot, uid)
    return (str(uid), scope, *(hashlib.sha256(s.encode()).hexdigest()
                               for s in (scope, f"t$kristina_affection${scope}")))


def used(bot, uid: int) -> int:
    with bot.STARS_SERVICE.db._connect() as conn:
        return conn.execute("SELECT daily_msgs_used FROM user_entitlements WHERE user_id=?", (uid,)).fetchone()[0]


async def live(bot, uid: int) -> None:
    """Наполняет каждое место, где бот хранит сведения о человеке."""
    scope = scope_of(bot, uid)
    bot.STORE.set_age_verified(uid)
    bot.STORE.check_and_consume_quota(uid)
    with bot.STORE._connect() as conn:
        conn.execute("INSERT INTO daily_usage VALUES (?, '2026-01-01', 5, 0)", (uid,))
        conn.execute("INSERT INTO subscriptions (tg_user_id, status, expires_at, updated_at) "
                     "VALUES (?, 'active', '2999-01-01', '2026-01-01')", (uid,))
    bot.STARS_SERVICE.db.check_and_consume_message(uid)
    with bot.STARS_SERVICE.db._connect() as conn:
        conn.execute("INSERT OR REPLACE INTO funnel_state VALUES (?, 'ru', 1, 0)", (uid,))
    bot.STARS_SERVICE.record_turn_signals(uid, SECRET, SECRET)
    reply, _, _, receipt = await bot.generate_reply(uid, uid, f"Мой секрет — {SECRET}.")
    await bot._delivered(uid, receipt, reply)
    bot.HISTORY.append(uid, "assistant", f"Помню про {SECRET}")
    bot.HISTORY.set_tts_enabled(uid, True)
    with bot.HISTORY._connect() as conn:
        conn.execute("INSERT INTO reply_experiences (user_id, origin, topic, heard, felt, intensity, own_action, "
                     "intention_id) VALUES (?, 1, ?, ?, ?, 0.9, '', '')", (uid, SECRET, SECRET, SECRET))
    bot.MEMORY.save(uid, LongMemory(facts=(SECRET,), summary=SECRET))
    bot.OPINIONS = OpinionStore(bot.HISTORY.db_path, enabled=True)
    assert bot.OPINIONS.save(uid, bot.HISTORY.latest_id(uid), [{"thesis": SECRET}], [], after=None)
    bot.SOURCES.record(uid, "promo")
    bot.DREAM_STORE.record_delivery(uid, "auto_pro", SECRET)
    bot.MARKS.mark(bot._event_key(uid, bot.date(2026, 12, 1), SECRET), "2026-12-01")
    bot.MARKS.mark(bot.sleep_key(scope), "2026-12-01", {"x": SECRET})
    bot.MARKS.mark(f"draft_felt:{scope}", "2026-12-01")
    await bot.BRAIN.heartbeat_tick(scope_id=scope)
    await bot.BRAIN.run_sleep_consolidation(scope_id=scope)
    # Прежняя локальная база, оставшаяся после перехода на облако.
    engine = BrainEngine(AsyncSQLiteStateStore(bot.BRAIN_STATE_DB))
    await engine.start()
    await engine.ingest_message(scope_id=scope, event_id="old", user_input=SECRET,
                                explicit_appraisal=Appraisal("warmth", 0.9, SECRET, "open", SECRET, SECRET))
    await engine.shutdown()


def test_nothing_about_the_person_is_left_anywhere_in_cloud_mode(bot, tmp_path, monkeypatch) -> None:
    import tempfile

    cloud_dir = tmp_path / "cloud"
    cloud_dir.mkdir()
    real = tempfile.TemporaryDirectory
    monkeypatch.setattr("test_cloud_brain.tempfile.TemporaryDirectory", lambda: real(dir=cloud_dir))

    async def run() -> None:
        async with cloud_brain() as brain:
            bot.BRAIN = brain
            await live(bot, UID)
            await live(bot, OTHER)
            mine = ids_of(bot, UID)
            theirs = ids_of(bot, OTHER)
            before, spent = traces(tmp_path, *theirs), used(bot, UID)
            assert {"messages", "user_memory", "dream_deliveries", "daily_marks", "start_sources", "user_prefs",
                    "reply_experiences", "funnel_state", "brain_tenant_scopes", "brain_emotional_state",
                    "emotional_message_events",
                    } <= {table for table, _ in traces(tmp_path, *mine)}

            await bot._erase_user(UID, UID)

            assert traces(tmp_path, *mine) <= KEPT
            assert traces(tmp_path, *theirs) == before
            assert bot.STORE.is_pro(UID) and not bot.STORE.is_age_verified(UID)
            assert bot.STARS_SERVICE.pop_turn_directive(UID) == ""
            assert used(bot, UID) == spent > 0  # лимит за сегодня не обнулился
            with bot.STORE._connect() as conn:  # прошлые дни удалены
                assert not conn.execute("SELECT 1 FROM daily_usage WHERE tg_user_id=?", (UID,)).fetchall()

            await bot._erase_user(OTHER, OTHER)
            assert traces(tmp_path, SECRET) == set()
            await bot._erase_user(UID, UID)  # повтор безопасен
            assert (await bot.generate_reply(UID, 5, "Привет снова"))[0] == "Помню."

    asyncio.run(run())


def test_local_mode_erases_its_own_engine(bot, tmp_path) -> None:
    async def run() -> None:
        bot.BRAIN = LocalBrain(BrainEngine(AsyncSQLiteStateStore(str(tmp_path / "core.db"))))
        await bot.BRAIN.start()
        try:
            bot.BRAIN_STATE_DB = str(tmp_path / "core.db")
            await live(bot, UID)
            await bot._erase_user(UID, UID)
            assert traces(tmp_path, *ids_of(bot, UID), SECRET) <= KEPT
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_nothing_is_deleted_when_the_core_refuses(bot) -> None:
    async def run() -> None:
        bot.HISTORY.append(UID, "user", SECRET)
        bot.BRAIN = SimpleNamespace(kind="cloud", erase_scope=AsyncMock(side_effect=ConnectionError("cloud down")))
        with pytest.raises(ConnectionError):
            await bot._erase_user(UID, UID)
        assert bot.HISTORY.recent(UID)
        bot.BRAIN = None
        with pytest.raises(RuntimeError):
            await bot._erase_user(UID, UID)
        assert bot.HISTORY.recent(UID)

    asyncio.run(run())


def test_a_reply_and_a_background_pass_in_flight_cannot_bring_data_back(bot) -> None:
    async def run() -> None:
        order: list[str] = []

        async def erase_scope(scope: str) -> dict:
            order.append("erase")
            return {}

        bot.BRAIN = SimpleNamespace(kind="local", erase_scope=erase_scope)
        bot.STORE.set_age_verified(UID)
        bot.HISTORY.append(UID, "user", "привет")

        async def reply() -> None:
            await asyncio.sleep(0.12)
            bot.HISTORY.append(UID, "assistant", SECRET)
            order.append("reply")

        async def background(scope: str) -> None:
            await asyncio.sleep(0.06)
            bot.MARKS.mark(f"draft_felt:{scope}", "2026-12-01")
            order.append("background")

        bot._consolidate_once_today = background
        bot._feel_draft_day_once = AsyncMock(side_effect=RuntimeError("дальше не нужно"))

        async def one_pass() -> None:
            async with bot.USER_GATES.hold(UID):
                await bot._proactive_pass(None, UID)

        bot.DELIVERY.submit(UID, reply)
        running = asyncio.create_task(one_pass())
        await asyncio.sleep(0)
        await bot._erase_user(UID, UID)
        await running
        assert order == ["background", "reply", "erase"]
        assert not bot.HISTORY.recent(UID) and not bot.MARKS.done(f"draft_felt:{scope_of(bot, UID)}", "2026-12-01")
        await one_pass()  # следующий проход этого человека уже не трогает
        assert order[-1] == "erase" and not bot.USER_GATES._gates

    asyncio.run(run())


def test_waiting_is_bounded_and_deletes_nothing(bot, monkeypatch) -> None:
    async def run() -> None:
        monkeypatch.setattr(bot, "ERASE_WAIT_SECONDS", 0.02)
        bot.BRAIN = SimpleNamespace(kind="local", erase_scope=AsyncMock())
        bot.HISTORY.append(UID, "user", "привет")
        async with bot.USER_GATES.hold(UID):
            with pytest.raises(TimeoutError):
                await bot._erase_user(UID, UID)
        bot.BRAIN.erase_scope.assert_not_awaited()
        assert bot.HISTORY.recent(UID) and not bot.USER_GATES._gates

        async def slow(scope: str) -> dict:  # начатое удаление по времени не обрывается
            await asyncio.sleep(0.06)
            return {}

        bot.BRAIN.erase_scope = slow
        await bot._erase_user(UID, UID)
        assert not bot.HISTORY.recent(UID)

    asyncio.run(run())


class App:
    def __init__(self) -> None:
        self.handlers: list = []

    def add_handler(self, handler, *a, **k) -> None:
        self.handlers.append(handler)


def press(data: str, lang: str = "ru") -> SimpleNamespace:
    user = SimpleNamespace(id=UID, language_code=lang)
    return SimpleNamespace(callback_query=SimpleNamespace(
        data=data, from_user=user, message=SimpleNamespace(chat=SimpleNamespace(id=UID)),
        answer=AsyncMock(), edit_message_text=AsyncMock()))


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_dialog_needs_confirmation_and_reports_the_truth(lang) -> None:
    async def run() -> None:
        app, erase, t = App(), AsyncMock(), data_erasure.TEXTS[lang]
        data_erasure.register_erasure_handlers(app, erase)
        ask, decide = (h.callback for h in app.handlers)
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))

        msg = SimpleNamespace(reply_text=AsyncMock())
        await ask(SimpleNamespace(effective_user=SimpleNamespace(id=UID, language_code=lang), effective_message=msg), context)
        assert msg.reply_text.await_args.args[0] == t["ask"]
        erase.assert_not_awaited()

        update = press(NO, lang)
        await decide(update, context)
        erase.assert_not_awaited()
        assert update.callback_query.edit_message_text.await_args.args[0] == t["kept"]

        update = press(YES, lang)
        await decide(update, context)
        erase.assert_awaited_once_with(UID, UID)
        assert [c.args[0] for c in update.callback_query.edit_message_text.await_args_list] == [t["working"], t["done"]]

        erase.side_effect = ConnectionError("cloud down")
        update = press(YES, lang)
        update.callback_query.edit_message_text.side_effect = RuntimeError("message is too old")
        await decide(update, context)
        assert context.bot.send_message.await_args.kwargs["text"] == t["failed"]

    asyncio.run(run())


def test_gate_serialises_one_person_and_not_others() -> None:
    async def run() -> None:
        gates, log = UserGates(), []

        async def work(uid: int, name: str) -> None:
            async with gates.hold(uid):
                log.append(f"+{name}")
                await asyncio.sleep(0.01)
                log.append(f"-{name}")

        await asyncio.gather(work(1, "a"), work(1, "b"), work(2, "c"))
        assert log.index("-a") < log.index("+b") and log.index("+c") < log.index("-a")
        assert not gates._gates

    asyncio.run(run())
