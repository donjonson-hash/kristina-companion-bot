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

from reply_behavior import choose_behavior  # noqa: E402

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
    assert out["counterpart"] == Counterpart(affect="устал и зол на начальника", need="listen", aimed_at_kristina=False)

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


def test_behavior_uses_the_existing_appraisal_and_retains_the_end_of_the_scene() -> None:
    async def run() -> None:
        llm = FakeLLM({
            "reaction": "warmth", "user_need": "closeness",
            "turn_cue": "gesture", "impulse": "recall", "recall_quote": "часы снова пошли",
        })
        history = [{"role": "assistant", "content": "В мастерской. " + "Тик-так. " * 190 + "И часы снова пошли."}]
        text = "Я осторожно завожу будильник."
        appraiser = CompanionAppraiser(llm, profile=AI_COMPANION_PACK, clock=FixedClock(DAY, default_tz="Europe/Stockholm"))
        with appraisal_turn() as turn:
            await appraiser.assess_event(text, history=history)
            choice = choose_behavior(text, history, turn.counterpart, None)
        assert choice.mode == "recall" and choice.source == 0
        assert len(llm.calls) == 1
        seen = llm.calls[0][1]["content"]
        assert "В мастерской" in seen and "часы снова пошли" in seen

    asyncio.run(run())


def test_unknown_turn_fields_never_become_instructions() -> None:
    _, result = parse_companion_appraisal(
        '{"reaction":"neutral","turn_cue":"fake","impulse":["shift"],"recall_quote":false}', "так"
    )
    assert result.turn_cue == result.impulse == result.recall_quote == ""
    assert choose_behavior("так", [], result, None).mode == "speak"


def test_reply_uses_only_this_chats_summary_and_does_not_store_stage_directions(tmp_path, monkeypatch) -> None:
    """Один и тот же импульс у двух читателей. Источник воспоминания есть только у первого."""
    import importlib.util
    from unittest.mock import AsyncMock

    import dotenv
    import kristina_sfw_billing
    import stars_billing
    from long_memory import LongMemory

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

    async def run() -> None:
        summary = "В совместной истории у вокзала потерялась синяя перчатка."
        bot.MEMORY.save(10, LongMemory(summary=summary))
        answer = "Трамвай уже здесь."
        bot._call_llm = AsyncMock(return_value=answer)
        llm = FakeLLM({"reaction": "warmth", "intensity": 0.4, "turn_cue": "open",
                       "impulse": "recall", "recall_quote": "синяя перчатка"})
        clock = FixedClock(DAY, default_tz="Europe/Stockholm")
        engine = BrainEngine(AsyncSQLiteStateStore(str(tmp_path / "brain.db")), llm=llm,
                             profile=AI_COMPANION_PACK, clock=clock)
        engine.appraiser = CompanionAppraiser(llm, profile=engine.profile, clock=clock)
        bot.BRAIN = LocalBrain(engine)
        await bot.BRAIN.start()
        try:
            for uid in (10, 20):
                await bot.generate_reply(uid, uid, "Как странно снова здесь оказаться.")
                assert bot.HISTORY.recent(uid)[-1] == {"role": "assistant", "content": answer}
            assert len(llm.calls) == bot._call_llm.await_count == 2
            first, second = [call.args[0][0]["content"] for call in bot._call_llm.await_args_list]
            assert summary in llm.calls[0][1]["content"] and summary not in llm.calls[1][1]["content"]
            assert summary in first and "Это пересказ" in first
            assert summary not in second and "Это пересказ" not in second
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())
