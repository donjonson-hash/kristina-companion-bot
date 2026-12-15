"""Аппрайзер компаньона на реальном ядре с подставным LLM (без сети).

Запуск из корня репозитория: python -m pytest tests/test_companion_appraisal.py
"""

import asyncio
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("kristina_brain")

from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore, BrainEngine  # noqa: E402
from brain_backend import LocalBrain  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402
from kristina_brain.emotions import FAST_STATE_KEYS  # noqa: E402
from kristina_brain.modes import DEFAULT_MODE_DEFINITIONS  # noqa: E402

from brain_context import axis_baseline, describe_state, format_brain_context, snapshot_for_prompt  # noqa: E402
from companion_appraisal import (  # noqa: E402
    CompanionAppraiser,
    Counterpart,
    appraisal_turn,
    current_turn,
    parse_companion_appraisal,
)


SCOPE = "companion:test"
DAY = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)

VENT_ABOUT_BOSS = {
    # модель ошиблась и поставила frustration, хотя злость не на Кристину
    "reaction": "frustration",
    "aimed_at_kristina": False,
    "intensity": 0.8,
    "reflection": "Ему сегодня досталось, хочется просто побыть рядом.",
    "user_affect": "устал и зол на начальника",
    "user_need": "listen",
    "topic": "работа",
    "source_quote": "начальник опять сорвался",
    "interest_action": "keep",
}
RUDE_TO_HER = {
    "reaction": "frustration",
    "aimed_at_kristina": True,
    "intensity": 0.8,
    "reflection": "Неприятно. Не хочу делать вид, что меня это не задело.",
    "user_affect": "раздражён",
    "user_need": "talk",
    "topic": "резкость",
    "source_quote": "отстань",
    "interest_action": "keep",
}


class FakeLLM:
    """Провайдер, который возвращает заготовленный ответ и запоминает запрос."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.calls: list[list[dict[str, str]]] = []

    async def complete(self, messages: Any, **kwargs: Any) -> str:
        self.calls.append(list(messages))
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply, ensure_ascii=False)

    async def aclose(self) -> None:
        return None


async def _turn(reply: Any, text: str = "реплика собеседника") -> dict[str, Any]:
    """Один ход так же, как его делает bot.generate_reply."""
    llm = FakeLLM(reply)
    with tempfile.TemporaryDirectory() as tmp:
        clock = FixedClock(DAY, default_tz="Europe/Stockholm")
        engine = BrainEngine(
            AsyncSQLiteStateStore(str(Path(tmp) / "brain.db")), llm=llm, profile=AI_COMPANION_PACK, clock=clock
        )
        engine.appraiser = CompanionAppraiser(llm, profile=engine.profile, clock=engine.clock)
        await engine.start()
        try:
            baseline = axis_baseline(LocalBrain(engine))
            state_lines = describe_state(await snapshot_for_prompt(LocalBrain(engine), SCOPE), baseline)
            with appraisal_turn(state_lines) as turn:
                res = await engine.ingest_message(scope_id=SCOPE, event_id="m1", user_input=text)
            counterpart = turn.counterpart
            block = format_brain_context(
                res,
                None,
                baseline=baseline,
                counterpart_affect=counterpart.affect if counterpart else "",
                counterpart_need=counterpart.need if counterpart else "",
            )
            return {"res": res, "counterpart": counterpart, "block": block, "calls": llm.calls, "state_lines": state_lines}
        finally:
            await engine.shutdown()


def _line(block: str, prefix: str) -> str:
    return next((ln for ln in block.splitlines() if ln.startswith(f"- {prefix}")), "")


def test_annoyance_at_the_world_is_concern_not_frustration() -> None:
    out = asyncio.run(_turn(VENT_ABOUT_BOSS, "начальник опять сорвался, сил нет"))
    assert out["res"]["appraisal"]["reaction"] == "concern"
    assert out["counterpart"] == Counterpart(
        affect="устал и зол на начальника", need="listen", aimed_at_kristina=False,
        source_quote="начальник опять сорвался",
    )

    block = out["block"]
    assert "реплика встревожила" in _line(block, "Отклик")
    assert _line(block, "Собеседник сейчас") == "- Собеседник сейчас: устал и зол на начальника"
    assert _line(block, "Собеседнику сейчас нужно") == "- Собеседнику сейчас нужно: выговориться"
    # потребность собеседника входит в блок как контекст для настроения, без строки «Форма»
    assert _line(block, "Форма") == ""
    # Кристина не отдаляется: дистанции и «осадка» нет
    assert "сдержаннее и короче" not in block
    assert _line(block, "Фон") == ""
    assert "держит дистанцию" not in block


def test_rudeness_aimed_at_her_stays_frustration() -> None:
    out = asyncio.run(_turn(RUDE_TO_HER, "отстань"))
    assert out["res"]["appraisal"]["reaction"] == "frustration"
    assert out["counterpart"].aimed_at_kristina is True
    assert "реплика задела" in _line(out["block"], "Отклик")
    # сдержанность приходит из настроения; строки «Форма» больше нет
    assert "Форма:" not in out["block"]
    # need=talk не добавляет подсказку
    assert _line(out["block"], "Собеседнику сейчас нужно") == ""


def test_inner_thought_is_first_person_and_is_remembered() -> None:
    out = asyncio.run(_turn(VENT_ABOUT_BOSS))
    thought = VENT_ABOUT_BOSS["reflection"]
    assert _line(out["block"], "Внутренняя мысль") == f"- Внутренняя мысль Кристины: {thought}"
    assert out["res"]["fast_state"]["recent_experiences"][-1]["reflection"] == thought


def test_appraiser_receives_her_state_in_words_without_technical_names() -> None:
    out = asyncio.run(_turn(VENT_ABOUT_BOSS, "текст реплики"))
    assert len(out["calls"]) == 1, "оценка должна оставаться одним LLM-вызовом"
    system, user = out["calls"][0][0]["content"], out["calls"][0][1]["content"]
    assert "frustration" in system and "aimed_at_kristina" in system and "user_need" in system
    assert "Состояние Кристины перед этой репликой" in user
    assert out["state_lines"], "состояние должно быть непустым"
    for line in out["state_lines"]:
        assert line in user
    assert '"текст реплики"' in user
    technical = set(DEFAULT_MODE_DEFINITIONS) | set(FAST_STATE_KEYS)
    assert not [name for name in technical if name in user.lower()]


def test_thought_and_user_description_follow_the_users_language() -> None:
    english = {
        "reaction": "concern",
        "aimed_at_kristina": False,
        "intensity": 0.5,
        "reflection": "He sounds worn out; I just want to sit with him for a while.",
        "user_affect": "exhausted after a long shift",
        "user_need": "support",
        "topic": "work",
    }
    out = asyncio.run(_turn(english, "rough day, my boss lost it again"))
    system = out["calls"][0][0]["content"]
    assert "на том языке, на котором написана последняя реплика" in system
    assert "по-русски" not in system.split("ЯЗЫК:")[0].split("- reflection")[1]
    block = out["block"]
    assert _line(block, "Внутренняя мысль") == f"- Внутренняя мысль Кристины: {english['reflection']}"
    assert _line(block, "Собеседник сейчас") == "- Собеседник сейчас: exhausted after a long shift"
    assert "поддержка" in _line(block, "Собеседнику сейчас нужно")
    assert "Форма:" not in block


def test_core_still_accounts_for_the_llm_call() -> None:
    """Подмена engine.appraiser сохраняет учёт энергии на LLM внутри ядра."""
    warm = {"reaction": "warmth", "intensity": 0.6, "reflection": "Приятно.", "user_need": "closeness"}
    out = asyncio.run(_turn(warm))
    assert out["res"]["homeostasis"]["last_gate_code"] == "COGNITIVE_CONSUMED"
    assert "близость и тепло" in _line(out["block"], "Собеседнику сейчас нужно")
    assert "Форма:" not in out["block"]


def test_unusable_llm_answer_falls_back_to_neutral() -> None:
    for garbage in ("не JSON вовсе", '["список", "а не объект"]', '{"reaction": "warmth", "intensity": null}'):
        out = asyncio.run(_turn(garbage))
        assert out["res"]["appraisal"] is None
        assert out["counterpart"] is None
        assert out["res"]["event_applied"] is True
        assert _line(out["block"], "Собеседник сейчас") == ""
        assert _line(out["block"], "Сейчас") != ""


def test_turn_context_does_not_leak_between_turns() -> None:
    assert current_turn() is None
    with appraisal_turn(["Сейчас: соскучилась", ""]) as turn:
        assert current_turn() is turn
        assert turn.state_lines == ("Сейчас: соскучилась",)
    assert current_turn() is None
    with pytest.raises(RuntimeError):
        with appraisal_turn(["x"]):
            raise RuntimeError("сбой внутри хода")
    assert current_turn() is None


def test_appraiser_works_outside_a_turn() -> None:
    async def run() -> None:
        llm = FakeLLM(RUDE_TO_HER)
        appraiser = CompanionAppraiser(llm, profile=AI_COMPANION_PACK, clock=FixedClock(DAY, default_tz="Europe/Stockholm"))
        appraisal = await appraiser.assess_event("отстань")
        assert appraisal is not None and appraisal.reaction == "frustration"
        assert "ровное, обычное для неё" in llm.calls[0][1]["content"]
        assert await appraiser.assess_event("   ") is None

    asyncio.run(run())


def test_parse_normalizes_model_output() -> None:
    raw = (
        "<think>подумаю</think>\n```json\n"
        + json.dumps(
            {
                "reaction": "anger",  # синоним ядра → frustration
                "aimed_at_kristina": "false",
                "intensity": 3,
                "reflection": "Жаль его.",
                "user_affect": "зол\nна весь мир " + "я" * 200,
                "user_need": "vent",
            },
            ensure_ascii=False,
        )
        + "\n```"
    )
    appraisal, counterpart = parse_companion_appraisal(raw, "реплика")
    assert appraisal.reaction == "concern"  # frustration не в адрес Кристины
    assert appraisal.intensity == 1.0
    assert counterpart.need == "listen"
    assert "\n" not in counterpart.affect and len(counterpart.affect) <= 80

    # без явного признака адресата frustration не трогаем
    kept, unknown = parse_companion_appraisal('{"reaction": "frustration", "user_need": "что-то новое"}', "реплика")
    assert kept.reaction == "frustration"
    assert unknown == Counterpart(affect="", need="talk", aimed_at_kristina=None)

    with pytest.raises(ValueError):
        parse_companion_appraisal("совсем не JSON", "реплика")


def test_assessment_preserves_the_end_of_the_scene_and_never_invents_a_source() -> None:
    async def run() -> None:
        llm = FakeLLM({"reaction": "warmth", "source_quote": "придуманная подробность", "room": "maybe"})
        history = [{"role": "assistant", "content": "В мастерской. " + "Тик-так. " * 190 + "И часы снова пошли."}]
        appraiser = CompanionAppraiser(llm, profile=AI_COMPANION_PACK, clock=FixedClock(DAY, default_tz="Europe/Stockholm"))
        with appraisal_turn() as turn:
            await appraiser.assess_event("Я осторожно завожу будильник.", history=history)
            assert turn.counterpart and not turn.counterpart.source_quote and not turn.counterpart.room
        assert len(llm.calls) == 1
        seen = llm.calls[0][1]["content"]
        assert "В мастерской" in seen and "часы снова пошли" in seen
        _, missing = parse_companion_appraisal('{"reaction":"warmth"}', "Есть что вспомнить.")
        assert not missing.source_quote

    asyncio.run(run())


@pytest.fixture
def isolated_bot(tmp_path, monkeypatch):
    import importlib.util

    import dotenv

    import kristina_sfw_billing
    import stars_billing

    monkeypatch.setattr(dotenv, "load_dotenv", lambda: None)
    monkeypatch.setenv("LLM_API_KEY", "offline")
    monkeypatch.setenv("COMPANION_HISTORY_DB", str(tmp_path / "history.db"))
    monkeypatch.setenv("COMPANION_DREAMS_DB", str(tmp_path / "dreams.db"))
    store = kristina_sfw_billing.EntitlementStore(str(tmp_path / "entitlements.db"))
    stars = stars_billing.StarsBillingService(
        bot_token="offline", payload_secret="offline-test-only", db=stars_billing.StarsLedgerDB(tmp_path / "stars.db")
    )
    monkeypatch.setattr(kristina_sfw_billing, "EntitlementStore", lambda: store)
    monkeypatch.setattr(stars_billing, "create_service_from_env", lambda: stars)
    spec = importlib.util.spec_from_file_location("isolated_bot", Path(__file__).resolve().parents[1] / "bot.py")
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)

    return bot


def test_same_input_after_an_unfinished_conversation_and_an_explicit_refusal(
    isolated_bot, tmp_path,
) -> None:
    """Два разговора дошли до одинаковой сцены. В одном собеседник уже закрыл вопрос."""
    from unittest.mock import AsyncMock

    from kristina_life import think_over_intention
    from long_memory import LongMemory

    bot = isolated_bot

    async def run() -> None:
        hearing = "Я отложил поездку."
        own = "Мне всё ещё интересно, что удержало его здесь."
        later = "Я тоже когда-то оставила билет дома."
        now = "Пока есть время, я заварю чай."
        bot.MEMORY.save(10, LongMemory(summary="У него есть синяя перчатка."))
        bot._call_llm = AsyncMock(return_value="Поставлю рядом ещё одну чашку.")
        llm = FakeLLM({})
        clock = FixedClock(DAY, default_tz="Europe/Stockholm")
        engine = BrainEngine(AsyncSQLiteStateStore(str(tmp_path / "brain.db")), llm=llm,
                             profile=AI_COMPANION_PACK, clock=clock)
        engine.appraiser = CompanionAppraiser(llm, profile=engine.profile, clock=clock)
        bot.BRAIN = LocalBrain(engine)
        await bot.BRAIN.start()

        async def reply(uid, update, text, **fields):
            llm.reply = dict({"reaction": "warmth", "intensity": 0.4, "interest_action": "keep",
                              "source_quote": text, "room": False}, **fields)
            result = await bot.generate_reply(uid, update, text)
            await bot._delivered(uid, result[-1], result[0])
            return bot._call_llm.await_args.args[0]

        try:
            for uid in (10, 20):
                start = await reply(uid, uid, hearing, interest_action="open", reflection=own,
                                    intensity=0.8, topic="поездка", room=True)
                assert len(start) == 2
                assert ("синяя перчатка" in llm.calls[-1][1]["content"]) == (uid == 10)
                assert ("синяя перчатка" in start[0]["content"]) == (uid == 10)
            assert hearing not in llm.calls[1][1]["content"].split("Оцени ТОЛЬКО")[0]
            await reply(10, 11, "Давай пока помолчим.")
            await reply(20, 21, "Не хочу обсуждать эту поездку.", related_quote=hearing, interest_action="ignore")
            assert hearing in llm.calls[-1][1]["content"]
            # Оба исходных намерения в настоящем ядре. Отказ отменяет фоновый вызов.
            rethink = AsyncMock(return_value=json.dumps({"summary": later}, ensure_ascii=False))
            for uid in (10, 20):
                scope = "companion:" + bot.hash_telegram_user(uid)
                await think_over_intention(
                    bot.BRAIN, scope, rethink, "", [],
                    is_active=lambda key, uid=uid: bot.HISTORY.experience.active_intention(uid, key),
                )
                item = (await bot.BRAIN.list_intentions(scope))[0]
                assert item.status == ("completed" if uid == 10 else "cancelled")
            assert rethink.await_count == 1

            clock.advance(minutes=40)
            # Перезапуск и выход исходных реплик из окна. Остаётся одна и та же текущая сцена.
            bot.HISTORY = bot.PersistentChatHistory(bot.CHAT_HISTORY_DB)
            bot.MEMORY.clear(10)
            bot.HISTORY_MAX_TURNS = 1
            bot.STARS_SERVICE.record_turn_signals(10, "Обязательно задай вопрос", "Уведомление")
            first = await reply(10, 12, now, room=True)
            second = await reply(20, 22, now, room=True)
            assert first[-2:] == second[-2:]
            assert first[1]["role"] == "user"
            facts = json.loads(first[1]["content"])["Память Кристины"]
            assert facts["Тогда собеседник"] == hearing and facts["Моя мысль тогда"] == own
            assert later in facts["Моя мысль между разговорами"]
            assert own not in first[0]["content"] and "Обязательно задай вопрос" not in str(first)
            assert bot.STARS_SERVICE.pop_turn_footer(10) == "Уведомление"
            assert len(second) == 3 and own not in str(second)
            assert "Память Кристины" not in str(bot.HISTORY.recent(10))
            again = await reply(10, 13, "Чай готов.", room=True)
            assert len(again) == 3 and own not in str(again)
            assert len(llm.calls) == bot._call_llm.await_count == 7
            bot.HISTORY.clear(10)
            assert not bot.HISTORY.experience.recent(10)
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("voice", [False, True])
def test_only_a_successful_send_can_become_part_of_experience(isolated_bot, voice):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = isolated_bot

    async def run():
        uid = 42
        bot.STORE.set_age_verified(uid)
        bot.REPLY_PACING_SCALE = 0
        bot._call_llm = AsyncMock(side_effect=["До него это не дошло.", "Я положила рядом свой блокнот."])
        sent = AsyncMock(side_effect=[RuntimeError("нет доставки"), None])
        audio = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=b"test"))
        msg = SimpleNamespace(chat_id=uid, text="У меня есть карандаш.", reply_text=sent,
                              voice=SimpleNamespace(duration=2, get_file=AsyncMock(return_value=audio)))
        bot.transcribe_voice_bytes = AsyncMock(return_value=msg.text)
        user = SimpleNamespace(id=uid, language_code="ru")
        tasks = []

        def schedule(coro, **kwargs):
            tasks.append(asyncio.create_task(coro))
            return tasks[-1]

        ctx = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()),
                              application=SimpleNamespace(create_task=schedule))
        handler = bot.handle_voice if voice else bot.handle_text
        for key in (1, 2):
            update = SimpleNamespace(update_id=key, effective_message=msg, effective_user=user)
            await handler(update, ctx)
            assert not bot.HISTORY.experience.last_reply(uid)
            delivered = tasks[-1]
            if key == 1:
                with pytest.raises(RuntimeError, match="нет доставки"):
                    await delivered
                assert all(m["role"] == "user" for m in bot.HISTORY.recent(uid))
            else:
                await delivered
        assert bot.HISTORY.experience.last_reply(uid) == bot.HISTORY.latest_id(uid)
        assert bot.HISTORY.recent(uid)[-1]["content"] == "Я положила рядом свой блокнот."
        assert "До него это не дошло." not in str(bot._call_llm.await_args.args[0])
        await asyncio.gather(*tasks, return_exceptions=True)

        # Старое подтверждение не восстанавливает удалённый разговор.
        bot._call_llm = AsyncMock(return_value="И ещё одна страница.")
        text, _, _, receipt = await bot.generate_reply(uid, 3, "Продолжай.")
        bot.HISTORY.clear(uid)
        await bot._delivered(uid, receipt, text)
        assert bot.HISTORY.recent(uid) == [] and bot.HISTORY.experience.last_reply(uid) is None

    asyncio.run(run())


def test_proactive_reply_is_dropped_if_the_conversation_changed_during_generation(isolated_bot):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = isolated_bot

    async def run():
        uid = 81
        scope = "companion:" + bot.hash_telegram_user(uid)
        bot.HISTORY.append(uid, "user", "У нас есть время.")
        app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
        bot.BRAIN = SimpleNamespace(now=lambda: DAY, get_world_context=AsyncMock(return_value={}),
                                    record_assistant_reply=AsyncMock(return_value={"accepted": True}))
        bot._persona_prompt = AsyncMock(return_value="Кристина.")
        bot.snapshot_for_prompt = AsyncMock(return_value={})

        async def generate(messages, max_tokens):
            bot.HISTORY.append(uid, "user", "Пожалуйста, не сейчас.")
            return "Уже устаревшая реплика."

        bot._call_llm = generate
        assert not await bot._send_proactive_now(app, uid, scope, bot.HISTORY.recent(uid), None)
        bot.BRAIN.record_assistant_reply.assert_not_awaited()
        app.bot.send_message.assert_not_awaited()

    asyncio.run(run())


def test_proactive_and_reply_share_correction_after_a_long_pause(isolated_bot):
    """Ни история, ни первая порция фоновой свёртки уже не содержат поправку."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    bot = isolated_bot

    async def run():
        uid = 181
        bot.MEMORY.save(uid, bot.LongMemory(scene="Возле её квартиры под крышей."))
        for _ in range(85):
            bot.HISTORY.append(uid, "user", "Смотрю в окно.")
        changed = bot.HISTORY.append(
            uid, "user", "Посмотри, мы с тобой по прежнему в маленьком городе в Марокко."
        )
        bot.HISTORY.append(uid, "assistant", "Я всё ещё думала, что мы в Стокгольме.")
        bot.HISTORY.append(182, "user", "Мы в Париже.")
        for _ in range(25):
            bot.HISTORY.append(uid, "user", "Я молчу.")
        bot.HISTORY = bot.PersistentChatHistory(bot.CHAT_HISTORY_DB)
        assert "Марокко" not in str(bot.HISTORY.recent(uid, limit=20))
        stored = bot.MEMORY.get(uid)
        live = bot.HISTORY.scene_snapshot(uid, stored)
        assert live.continuity.place_source_id == changed and not live.scene
        assert live.covered_message_id == stored.covered_message_id == 0
        bot.BRAIN = None
        bot._call_llm = AsyncMock(return_value="Молча подхожу к окну.")
        await bot.generate_reply(uid, 99, "Я остаюсь.")
        regular = bot._call_llm.await_args.args[0]
        assert "Марокко" not in await bot._persona_prompt(182)
        bot.BRAIN = SimpleNamespace(now=lambda: DAY, get_world_context=AsyncMock(return_value={}))
        bot.current_draft_line = AsyncMock(return_value="")
        bot.recent_people_stories = AsyncMock(return_value=[])
        bot.snapshot_for_prompt = AsyncMock(return_value={})
        sent = []
        async def generate(messages, max_tokens):
            sent.extend(messages)
            bot.HISTORY.append(uid, "user", "Я ещё здесь.")  # отменить отправку
            return "Уже поздно."

        bot._call_llm = generate
        await bot._send_proactive_now(None, uid, "companion:test", bot.HISTORY.recent(uid, limit=10), None)
        assert sent[-1]["content"] == "[После паузы]"
        for messages in (regular, sent):
            system = "\n".join(m["content"] for m in messages if m["role"] == "system")
            assert '"место сейчас": "Марокко"' in system
            assert "Возле её квартиры под крышей" not in system
            assert '"место сейчас": "Париже"' not in system
        bot.HISTORY.clear(uid)
        bot.MEMORY.clear(uid)
        assert "Марокко" not in await bot._persona_prompt(uid)

    asyncio.run(run())
