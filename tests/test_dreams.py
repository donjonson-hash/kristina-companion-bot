"""Сны: материал из dream_seed, утро по времени собеседника и тишина ядра (реальное ядро, без сети).

Запуск из корня репозитория: python -m pytest tests/test_dreams.py
"""

import asyncio
import json
import sqlite3
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("kristina_brain")

from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore, BrainEngine  # noqa: E402
from brain_backend import LocalBrain  # noqa: E402
from kristina_brain.appraisal import Appraisal  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402
from kristina_brain.modes import DEFAULT_MODE_DEFINITIONS  # noqa: E402

from brain_context import mode_deviations, silence_reason  # noqa: E402
from dream_seed import dream_material_block, dream_material_lines, is_dream_morning  # noqa: E402
from kristina_sfw_billing import hash_telegram_user  # noqa: E402

MORNING = datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc)  # 08:00 в Стокгольме, окно снов по UTC
NIGHT = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)  # 02:00 в Стокгольме
SCOPE = "companion:test"


def _ap(reaction: str, intensity: float = 0.7, **extra: Any) -> Appraisal:
    return Appraisal(reaction=reaction, intensity=intensity, source_quote="", interest_action="keep",
                     topic="разговор", reflection="мысль", **extra)


class Session:
    def __init__(self, start: datetime) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.clock = FixedClock(start, default_tz="Europe/Stockholm")
        store = AsyncSQLiteStateStore(str(self.tmp / "brain.db"))
        self.engine = BrainEngine(store, llm=None, profile=AI_COMPANION_PACK, clock=self.clock)
        self.brain = LocalBrain(self.engine)
        self._n = 0

    async def __aenter__(self) -> "Session":
        await self.engine.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.engine.shutdown()
        self._tmp.cleanup()

    async def say(self, reaction: str, intensity: float = 0.7, scope: str = SCOPE, **extra: Any) -> dict[str, Any]:
        self._n += 1
        return await self.engine.ingest_message(
            scope_id=scope, event_id=f"m{self._n}", user_input="реплика", explicit_appraisal=_ap(reaction, intensity, **extra)
        )

    async def quarrel(self, scope: str = SCOPE) -> None:
        for _ in range(3):
            self.clock.advance(minutes=2)
            await self.say("frustration", 0.9, scope)


# ---------- материал сна ----------

REPORT = {
    "scope_id": SCOPE,
    "homeostasis": {"rails": {"v_vital": 1.0}, "regime": "full_agency"},
    "dream_seed": {
        "dominant_themes": ["abandonment_wound", "empathy_963"],
        "sensory_fragments": ["Коломбо", "домик у океана"],
        "creative_draft_bridge": None,
        "vividness": 0.31,
    },
}


def test_dream_material_uses_imagery_with_the_sign_of_the_deviation() -> None:
    healed = dream_material_lines(REPORT, {"abandonment_wound": -0.08, "empathy_963": 0.08})
    assert healed[0] == "Настроение и образы: её ждут и встречают; чувство, что она не одна; близость и понимание без слов"
    hurt = dream_material_lines(REPORT, {"abandonment_wound": 0.09, "empathy_963": 0.0})
    assert hurt[0] == "Настроение и образы: ожидание на перроне: кто-то опаздывает или уходит"
    # без отклонений по одному имени моды образ не строится
    assert not any(line.startswith("Настроение") for line in dream_material_lines(REPORT))


def test_dream_material_carries_world_details_draft_and_vividness_without_technical_names() -> None:
    draft = "Твой активный черновик/проект «Паромы» (черновик): «Паром уходит ровно в семь.»."
    lines = dream_material_lines(REPORT, {"abandonment_wound": -0.08, "empathy_963": 0.08}, draft)
    assert "Место и детали из мира собеседника: Коломбо; домик у океана" in lines
    assert any("«Паромы»" in line for line in lines)
    assert not any(line.startswith("Яркость") for line in lines)  # обычная яркость строки не даёт
    block = dream_material_block(lines)
    assert block.startswith("Материал сна из её ночной памяти")
    for technical in list(DEFAULT_MODE_DEFINITIONS) + ["rails", "v_vital", "full_agency", "0.31"]:
        assert technical not in block

    vivid = dict(REPORT, dream_seed=dict(REPORT["dream_seed"], vividness=0.7))
    assert dream_material_lines(vivid)[-1] == "Яркость: сон особенно яркий, запомнился до мелочей"


def test_no_dream_seed_means_no_material() -> None:
    assert dream_material_lines(None) == []
    assert dream_material_lines({"dream_seed": None}) == []
    assert dream_material_block([]) == ""


def test_real_consolidation_report_becomes_material() -> None:
    async def run() -> None:
        async with Session(MORNING) as s:
            await s.say("warmth", 0.9, detected_location="Коломбо", detected_timezone="Asia/Colombo",
                        environment_cue="домик у океана")
            s.clock.advance(hours=20)
            report = await s.engine.run_sleep_consolidation(SCOPE)
            assert report["dream_seed"] is not None
            lines = dream_material_lines(report, await mode_deviations(s.brain, SCOPE))
            assert any(line.startswith("Настроение и образы") for line in lines)
            assert any("Коломбо" in line and "домик у океана" in line for line in lines)
            assert "перрон" not in " ".join(lines)  # после тепла «раны» ниже нормы — образов потери нет

    asyncio.run(run())


# ---------- утро ----------

WINDOW = dict(utc_start=6, utc_end=9, local_start=8, local_end=11)


def test_morning_follows_the_users_local_time_when_known() -> None:
    at_utc_7 = datetime(2026, 12, 1, 7, 0, tzinfo=timezone.utc)
    # часовой пояс неизвестен — прежнее окно по UTC
    assert is_dream_morning(at_utc_7, None, **WINDOW)
    assert is_dream_morning(at_utc_7, {"counterparty_local_iso": None}, **WINDOW)
    assert not is_dream_morning(at_utc_7.replace(hour=12), {}, **WINDOW)
    # Нью-Йорк: в 07:00 UTC там 02:00 — не время, хотя окно по UTC открыто
    assert not is_dream_morning(at_utc_7, {"counterparty_local_iso": "2026-12-01T02:00:00-05:00"}, **WINDOW)
    # в 14:00 UTC там 09:00 — его утро, хотя окно по UTC закрыто
    assert is_dream_morning(at_utc_7.replace(hour=14), {"counterparty_local_iso": "2026-12-01T09:00:00-05:00"}, **WINDOW)
    # Лос-Анджелес: в 06:00 UTC там 22:00 — поздний вечер, сон ждёт его утра
    assert not is_dream_morning(at_utc_7.replace(hour=6), {"counterparty_local_iso": "2026-11-30T22:00:00-08:00"}, **WINDOW)
    # Коломбо: его утро (03:00 UTC) формально подходит, но это ночь Кристины — её отсечёт проверка тишины;
    # зато в общее окно по UTC у него день (12:30), и сон уходит
    assert is_dream_morning(at_utc_7.replace(hour=3), {"counterparty_local_iso": "2026-12-01T08:30:00+05:30"}, **WINDOW)
    assert is_dream_morning(at_utc_7, {"counterparty_local_iso": "2026-12-01T12:30:00+05:30"}, **WINDOW)
    # вне обоих окон — нет
    assert not is_dream_morning(at_utc_7.replace(hour=10), {"counterparty_local_iso": "2026-12-01T15:30:00+05:30"}, **WINDOW)
    # битое значение — возвращаемся к окну по UTC
    assert is_dream_morning(at_utc_7, {"counterparty_local_iso": "не дата"}, **WINDOW)


def test_trip_preserves_the_recipients_own_morning_and_daytime() -> None:
    window = dict(WINDOW, home_timezone="Europe/Stockholm")
    tokyo = {"agent_timezone": "Asia/Tokyo"}
    # В Токио уже день, но у собеседника ещё утро.
    assert is_dream_morning(MORNING, {**tokyo, "counterparty_local_iso": "2026-12-01T09:00:00+02:00"}, **window)
    assert not is_dream_morning(MORNING, {**tokyo, "counterparty_local_iso": "2026-12-01T12:30:00+05:30"}, **window)
    # У неё наступило утро следующего дня. У человека ещё вчера, в одном случае день, в другом ночь.
    wake = MORNING.replace(hour=23)
    assert is_dream_morning(wake, {**tokyo, "counterparty_local_iso": "2026-12-01T18:00:00-05:00"}, **window)
    assert not is_dream_morning(wake, {**tokyo, "counterparty_local_iso": "2026-12-01T22:00:00-01:00"}, **window)
    assert not is_dream_morning(wake + timedelta(hours=3), tokyo, **window)  # 11:00 в Токио
    assert is_dream_morning(MORNING, {"agent_timezone": "Bad/Zone"}, **window)


def test_automatic_dream_uses_the_trip_clock_only_for_the_pair_that_travelled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with Session(MORNING - timedelta(hours=10)) as s:
            s.engine.apply_profile(replace(AI_COMPANION_PACK, scene_clock=True))
            away, home = 501, 502
            scope = f"companion:{hash_telegram_user(away)}"
            turn = await s.say("warmth", 0.9, scope)
            await s.brain.observe_scene(
                scope, event_id=turn["event_id"], source="confirmed", agent_timezone="Asia/Tokyo",
                facts=[{"subject": "pair", "relation": "place", "value": "tokyo"}],
            )
            await s.say("warmth", 0.9, f"companion:{hash_telegram_user(home)}")
            env = _dream_setup(s, monkeypatch)
            for uid in (away, home):
                env.history.append(uid, "user", "вчерашняя реплика")
            s.clock.advance(hours=9)  # 06:00 UTC, домашнее окно уже открыто, в Токио 15:00.
            await env.tick()
            assert [chat for chat, _ in env.app.sent] == [home]
            s.clock.advance(hours=17)  # 23:00 UTC, в Токио 08:00 следующего дня.
            await env.tick()
            assert [chat for chat, _ in env.app.sent] == [home, away]

    asyncio.run(run())


def test_user_in_asia_gets_the_dream_when_kristina_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Утро в Коломбо — ночь в Стокгольме: сон уходит, когда Кристина проснётся, а у него ещё день."""

    async def run() -> None:
        async with Session(MORNING - timedelta(hours=10)) as s:
            uid = 505
            scope = f"companion:{hash_telegram_user(uid)}"
            await s.say("warmth", 0.9, scope, detected_location="Коломбо", detected_timezone="Asia/Colombo")
            env = _dream_setup(s, monkeypatch)
            env.history.append(uid, "user", "вчерашняя реплика")

            s.clock.advance(hours=6)  # 03:00 UTC: в Коломбо 08:30, в Стокгольме 04:00 — она спит
            await env.tick()
            assert env.app.sent == []

            s.clock.advance(hours=4)  # 07:00 UTC: в Коломбо 12:30, в Стокгольме 08:00
            await env.tick()
            assert [chat for chat, _ in env.app.sent] == [uid]

    asyncio.run(run())


# ---------- тишина ----------


def test_calm_morning_is_not_silence() -> None:
    async def run() -> None:
        async with Session(MORNING) as s:
            await s.say("neutral")
            s.clock.advance(hours=1)
            assert await silence_reason(s.brain, SCOPE) == ""

    asyncio.run(run())


def test_after_a_quarrel_she_wants_space() -> None:
    async def run() -> None:
        async with Session(MORNING) as s:
            await s.quarrel()
            assert await silence_reason(s.brain, SCOPE) == "wants_space"

    asyncio.run(run())


def test_cooldown_does_not_hide_her_need_for_space() -> None:
    """Ядро проверяет кулдаун раньше дистанции: по причине из тика тишину было бы не видно."""

    async def run() -> None:
        async with Session(MORNING) as s:
            for _ in range(4):
                s.clock.advance(minutes=3)
                await s.say("warmth", 0.9)
            s.clock.advance(hours=2, minutes=30)  # ядро само не даёт слот раньше 2 ч после реплики собеседника
            claimed = await s.engine.heartbeat_tick(SCOPE, commit_proactive_send=True)
            assert claimed["effective_decision"]["action"] == "message"
            await s.quarrel()
            masked = await s.engine.heartbeat_tick(SCOPE, commit_proactive_send=False)
            assert masked["effective_decision"]["reason"] == "cooldown"
            assert await silence_reason(s.brain, SCOPE) == "wants_space"

    asyncio.run(run())


def test_night_on_either_side_is_silence() -> None:
    async def run() -> None:
        async with Session(NIGHT) as s:  # ночь у Кристины
            await s.say("neutral")
            assert await silence_reason(s.brain, SCOPE) == "quiet_hours"
        async with Session(MORNING) as s:  # у неё 08:00, у собеседника в Нью-Йорке 02:00
            await s.say("warmth", detected_location="Нью-Йорк", detected_timezone="America/New_York")
            assert await silence_reason(s.brain, SCOPE) == "counterparty_quiet_hours"

    asyncio.run(run())


def test_requested_pause_is_silence() -> None:
    async def run() -> None:
        async with Session(MORNING) as s:
            await s.say("neutral")
            await s.engine.record_assistant_reply(scope_id=SCOPE, reply_id="r1", reply_text="Хорошо, не тревожу.",
                                                  pause_hours=6)
            assert await silence_reason(s.brain, SCOPE) == "user_requested_space"
            s.clock.advance(hours=7)
            assert await silence_reason(s.brain, SCOPE) == ""

    asyncio.run(run())


# ---------- дневник снов целиком (нужен python-telegram-bot) ----------


class _History:
    """Минимальная история с той же таблицей messages, что у бота."""

    def __init__(self, db_path: str, now: datetime) -> None:
        self.db_path = db_path
        self._now = now
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, tg_user_id INTEGER, "
                         "role TEXT, content TEXT, created_at TEXT)")

    def append(self, uid: int, role: str, content: str) -> int:
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute("INSERT INTO messages (tg_user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                                  (uid, role, content, (self._now - timedelta(hours=10)).isoformat()))
            return int(cursor.lastrowid)

    def recent(self, uid: int, limit: int = 20) -> list[dict[str, str]]:
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute("SELECT role, content FROM messages WHERE tg_user_id = ? ORDER BY id DESC LIMIT ?",
                                (uid, limit)).fetchall()
        return [{"role": r[0], "content": r[1]} for r in reversed(rows)]


class _App:
    def __init__(self) -> None:
        self.handlers: list[Any] = []
        self.sent: list[tuple[int, str]] = []
        self.bot = SimpleNamespace(send_message=self._send, send_video=self._video)

    def add_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    async def _send(self, chat_id: int, text: str) -> None:
        self.sent.append((chat_id, text))

    async def _video(self, chat_id: int, video: str, caption: str | None = None) -> None:
        self.sent.append((chat_id, caption or ""))

    def command(self, name: str) -> Any:
        return next(h.callback for h in self.handlers if name in getattr(h, "commands", ()))


def _dream_setup(
    s: Session, monkeypatch: pytest.MonkeyPatch, pro: bool = True, *,
    get_waking_scene: Callable[[int], dict[str, object]] | None = None,
    **callbacks: Any,
) -> SimpleNamespace:
    pytest.importorskip("telegram")
    import dream_diary

    monkeypatch.setattr(dream_diary, "_utc_now", lambda: s.clock.now_utc())
    history = _History(str(s.tmp / "history.db"), s.clock.now_utc())
    prompts: list[str] = []
    requests: list[list[dict[str, str]]] = []
    consolidations: list[str] = []
    original = s.engine.run_sleep_consolidation

    async def counted(scope_id: str = "default", **kw: Any) -> dict[str, Any]:
        consolidations.append(scope_id)
        return await original(scope_id, **kw)

    s.engine.run_sleep_consolidation = counted  # type: ignore[method-assign]

    async def call_llm(messages: list[dict[str, str]], max_tokens: int = 2500) -> str:
        prompts.append(messages[0]["content"])
        requests.append(messages)
        return "Мне приснился твой берег."

    async def draft_line() -> str:
        return "Твой активный черновик/проект «Паромы» (черновик): «Паром уходит ровно в семь.»."

    reports: dict[str, dict[str, Any]] = {}
    saved: list[str] = []

    def save_report(scope_id: str, report: Any) -> None:
        saved.append(scope_id)
        reports[scope_id] = dict(report)

    app = _App()
    diary = dream_diary.DreamDiaryStore(str(s.tmp / "dreams.db"))
    tick = dream_diary.register_dream_handlers(
        app,
        dream_store=diary,
        entitlement_store=SimpleNamespace(is_age_verified=lambda uid: True, is_pro=lambda uid: pro, admin_ids=set()),
        history_store=history,
        get_brain_engine=lambda: s.brain,
        call_llm=callbacks.pop("call_llm", call_llm),
        base_system_prompt="ПЕРСОНА",
        landing_url="https://example.test",
        get_sleep_report=reports.get,
        get_draft_line=draft_line,
        get_waking_scene=get_waking_scene,
        save_sleep_report=save_report,
        **callbacks,
    )
    return SimpleNamespace(tick=tick, app=app, history=history, prompts=prompts, reports=reports,
                           requests=requests, diary=diary,
                           consolidations=consolidations, module=dream_diary, saved=saved)


def test_morning_dream_goes_to_the_calm_user_and_skips_the_one_she_needs_space_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with Session(MORNING - timedelta(hours=10)) as s:
            calm, hurt = 101, 202
            calm_scope, hurt_scope = (f"companion:{hash_telegram_user(u)}" for u in (calm, hurt))
            await s.say("warmth", 0.9, calm_scope, detected_location="Казань")
            await s.quarrel(hurt_scope)
            env = _dream_setup(s, monkeypatch)
            for uid in (calm, hurt):
                env.history.append(uid, "user", "вчерашняя реплика")
            s.clock.advance(hours=10)  # наступило утро
            env.reports[calm_scope] = await s.engine.run_sleep_consolidation(calm_scope)
            env.consolidations.clear()

            await env.tick()

            assert [chat for chat, _ in env.app.sent] == [calm]
            assert len(env.prompts) == 1
            prompt = env.prompts[0]
            assert "Материал сна из её ночной памяти" in prompt
            assert "Казань" in prompt and "«Паромы»" in prompt
            assert "Ночная консолидация памяти" not in prompt
            for technical in list(DEFAULT_MODE_DEFINITIONS) + ["rails", "v_vital", "scope_id"]:
                assert technical not in prompt
            # сегодняшний отчёт взят готовым: повторной консолидации для сна не было
            assert env.consolidations == []

    asyncio.run(run())


def test_morning_dream_waits_for_the_users_own_morning(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with Session(MORNING - timedelta(hours=10)) as s:
            uid = 303
            scope = f"companion:{hash_telegram_user(uid)}"
            await s.say("warmth", 0.9, scope, detected_location="Нью-Йорк", detected_timezone="America/New_York")
            env = _dream_setup(s, monkeypatch)
            env.history.append(uid, "user", "вчерашняя реплика")

            s.clock.advance(hours=10)  # 07:00 UTC: окно по UTC открыто, но в Нью-Йорке 02:00
            await env.tick()
            assert env.app.sent == []

            s.clock.advance(hours=7)  # 14:00 UTC: в Нью-Йорке 09:00
            await env.tick()
            assert [chat for chat, _ in env.app.sent] == [uid]

    asyncio.run(run())


def test_dream_command_is_declined_gently_while_she_needs_space(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with Session(MORNING) as s:
            uid = 404
            await s.quarrel(f"companion:{hash_telegram_user(uid)}")
            env = _dream_setup(s, monkeypatch)
            env.history.append(uid, "user", "вчерашняя реплика")
            replies: list[str] = []

            async def reply_text(text: str, **kw: Any) -> None:
                replies.append(text)

            update = SimpleNamespace(effective_user=SimpleNamespace(id=uid, language_code="ru"),
                                     effective_message=SimpleNamespace(reply_text=reply_text, chat_id=uid))
            context = SimpleNamespace(args=[], bot=SimpleNamespace(send_chat_action=env.app.bot.send_message))
            await env.app.command("dream")(update, context)

            assert replies == [env.module.DREAM_KEPT_PRIVATE_RU]
            assert env.prompts == [] and env.app.sent == []

    asyncio.run(run())


def test_consolidation_done_for_a_dream_is_saved_and_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Если консолидацию пришлось выполнить ради сна, отчёт сохраняется — повторно за день она не идёт."""

    async def run() -> None:
        async with Session(MORNING - timedelta(hours=10)) as s:
            uid = 606
            scope = f"companion:{hash_telegram_user(uid)}"
            await s.say("warmth", 0.9, scope)
            env = _dream_setup(s, monkeypatch, pro=False)
            env.history.append(uid, "user", "вчерашняя реплика")
            s.clock.advance(hours=10)

            await env.tick()
            assert [chat for chat, _ in env.app.sent] == [uid]
            assert env.consolidations == [scope]  # отчёта не было — консолидация выполнена здесь
            assert env.saved == [scope]
            assert env.reports[scope].get("dream_seed") is not None

    asyncio.run(run())


def test_dream_waking_scene_is_private_and_current_for_manual_and_scheduled_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Одна и та же деталь сна, разные места пробуждения, поправки за окном переписки."""
    from long_memory import LongMemory, LongMemoryStore, apply_scene_updates

    async def run() -> None:
        async with Session(MORNING - timedelta(hours=10)) as s:
            manual, auto = 707, 808
            memory = LongMemoryStore(str(s.tmp / "memory.db"))
            env = _dream_setup(s, monkeypatch, pro=False,
                               get_waking_scene=lambda uid: memory.get(uid).continuity.facts())
            for uid, text in ((manual, "Мы в Марокко. Это другая Анна."), (auto, "Мы в Осло.")):
                scope = f"companion:{hash_telegram_user(uid)}"
                await s.say("warmth", 0.9, scope, detected_location="Коломбо")
                memory.save(uid, apply_scene_updates(LongMemory(summary="Личная запись"), [(1, "user", text)]))
                env.history.append(uid, "user", text)
                for _ in range(14):
                    env.history.append(uid, "user", "До завтра.")
            s.clock.advance(hours=10)
            update = SimpleNamespace(effective_user=SimpleNamespace(id=manual, language_code="ru"),
                                     effective_message=SimpleNamespace(chat_id=manual))
            context = SimpleNamespace(args=[], bot=SimpleNamespace(send_chat_action=env.app.bot.send_message))
            await env.app.command("dream")(update, context)
            await env.tick()
            assert [uid for uid, _ in env.app.sent] == [manual, auto]
            for uid, prompt in zip((manual, auto), env.prompts, strict=True):
                dream, waking = prompt.split("[ПОСЛЕ ПРОБУЖДЕНИЯ]")
                assert "Коломбо" in dream and "Личная запись" not in prompt
                assert "Анна" not in dream and "Марокко" not in dream and "Осло" not in dream
                if uid == manual:
                    assert "Марокко" in waking and "Анна" in waking and "Осло" not in waking
                else:
                    assert "Осло" in waking and "Анна" not in waking and "Марокко" not in waking

            # При следующем автоматическом тизере заново читаем место, не кэшируем его на день.
            memory.save(manual, apply_scene_updates(memory.get(manual), [(25, "user", "Мы в Лиссабоне.")]))
            s.clock.advance(hours=48)
            await env.tick()
            teasers = dict(zip((uid for uid, _ in env.app.sent[2:]), env.prompts[2:], strict=True))
            assert "ТИЗЕР" in teasers[manual] and "Лиссабоне" in teasers[manual]
            assert "Марокко" not in teasers[manual]
            assert "Осло" in teasers[auto] and "Лиссабоне" not in teasers[auto]

    asyncio.run(run())


async def _request_dream(env: SimpleNamespace, uid: int) -> None:
    update = SimpleNamespace(effective_user=SimpleNamespace(id=uid, language_code="ru"),
                             effective_message=SimpleNamespace(chat_id=uid))
    context = SimpleNamespace(args=[], bot=SimpleNamespace(send_chat_action=env.app.bot.send_message))
    await env.app.command("dream")(update, context)


def test_dream_recall_and_annotation_are_personal_and_exclude_the_ad(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with Session(MORNING) as s:
            delivered = []

            async def recall(uid: int) -> dict[str, object]:
                return {"Мой замысел": f"Этюд номер {uid}"}

            async def record(uid: int, mid: int, original: str, automatic: bool) -> None:
                delivered.append((uid, mid, original, automatic, env.diary.user_dream_stats(uid)[0]))

            env = _dream_setup(s, monkeypatch, pro=False, get_memory_context=recall, on_dream_delivered=record)
            for uid in (19, 23):
                env.history.append(uid, "user", "Смотрю на море.")
                env.diary.record_delivery(uid, "free_demo", "Сон.")
            s.clock.advance(hours=48)
            await _request_dream(env, 19)
            await env.tick()
            assert delivered == [(19, 3, "Мне приснился твой берег.", False, 2),
                                 (23, 4, "Мне приснился твой берег.", True, 2)]
            assert len(env.consolidations) == len(env.requests) == len(env.app.sent) == 2
            for (uid, sent), messages in zip(env.app.sent, env.requests, strict=True):
                assert "Pro" in sent and "Этюд" not in messages[0]["content"]
                assert messages[1]["role"] == "user"
                assert list(json.loads(messages[1]["content"]).values()) == [await recall(uid)]
                assert messages[2] == {"role": "user", "content": "Смотрю на море."}

    asyncio.run(run())


@pytest.mark.parametrize("during_send", [False, True])
def test_clear_during_a_dream_never_restores_history(monkeypatch: pytest.MonkeyPatch, during_send: bool) -> None:
    from unittest.mock import AsyncMock

    async def run() -> None:
        async with Session(MORNING) as s:
            generation = 0

            async def generate(messages, max_tokens):
                nonlocal generation
                if not during_send:
                    generation += 1
                return "Сон из прежней сессии."

            async def send(chat_id, text):
                nonlocal generation
                generation += 1
                env.app.sent.append((chat_id, text))

            record = AsyncMock()
            env = _dream_setup(s, monkeypatch, memory_generation=lambda uid: generation,
                               on_dream_delivered=record, call_llm=generate)
            env.app.bot.send_message = send
            env.history.append(29, "user", "Последняя реплика.")
            await env.tick()
            assert len(env.app.sent) == int(during_send)
            assert env.history.recent(29) == [{"role": "user", "content": "Последняя реплика."}]
            assert env.diary.user_dream_stats(29) == (0, None)
            record.assert_not_awaited()

    asyncio.run(run())


def test_memory_outage_does_not_retry_a_delivered_dream(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    async def run() -> None:
        async with Session(MORNING) as s:
            env = _dream_setup(s, monkeypatch, get_memory_context=AsyncMock(side_effect=TimeoutError),
                               on_dream_delivered=AsyncMock(side_effect=TimeoutError))
            env.history.append(41, "user", "Давно не виделись.")
            await _request_dream(env, 41)
            await env.tick()
            assert env.app.sent == [(41, "Мне приснился твой берег.")]
            assert env.diary.user_dream_stats(41)[0] == 1

    asyncio.run(run())
