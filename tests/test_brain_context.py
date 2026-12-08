"""Блок состояния для system prompt и проактив на реальном ядре (FixedClock, без LLM и сети).

Запуск из корня репозитория: python -m pytest tests/test_brain_context.py
"""

import asyncio
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("kristina_brain")

from kristina_brain import AI_COMPANION_PACK, AsyncSQLiteStateStore, BrainEngine  # noqa: E402
from kristina_brain.appraisal import Appraisal  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402
from kristina_brain.emotions import FAST_STATE_KEYS  # noqa: E402
from kristina_brain.modes import DEFAULT_MODE_DEFINITIONS  # noqa: E402

from brain_context import (  # noqa: E402
    axis_baseline,
    claim_proactive_slot,
    format_brain_context,
    proactive_intention,
    proactive_intention_note,
    snapshot_for_prompt,
    tick_wants_send,
)

SCOPE = "companion:test"
DAY = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)  # 14:00 в Стокгольме
NIGHT = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)  # 02:00 в Стокгольме


def _appraisal(reaction: str, intensity: float = 0.7, reflection: str = "мысль") -> Appraisal:
    return Appraisal(
        reaction=reaction,
        intensity=intensity,
        source_quote="",
        interest_action="keep",
        topic="разговор",
        reflection=reflection,
    )


class Session:
    """Движок на временной базе с управляемыми часами."""

    def __init__(self, start: datetime) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.clock = FixedClock(start, default_tz="Europe/Stockholm")
        store = AsyncSQLiteStateStore(str(Path(self._tmp.name) / "brain.db"))
        self.engine = BrainEngine(store, llm=None, profile=AI_COMPANION_PACK, clock=self.clock)
        self._n = 0

    async def __aenter__(self) -> "Session":
        await self.engine.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.engine.shutdown()
        self._tmp.cleanup()

    async def say(self, reaction: str, intensity: float = 0.7) -> str:
        """Реплика собеседника с заданной оценкой; возвращает блок состояния для промпта."""
        self._n += 1
        res = await self.engine.ingest_message(
            scope_id=SCOPE,
            event_id=f"m{self._n}",
            user_input="текст реплики собеседника для теста",
            explicit_appraisal=_appraisal(reaction, intensity),
        )
        world = await self.engine.get_world_context(SCOPE)
        return format_brain_context(res, world, baseline=axis_baseline(self.engine))


async def _single(reaction: str, start: datetime = DAY) -> str:
    async with Session(start) as s:
        return await s.say(reaction)


async def _three_frustrations_then_return() -> tuple[str, str]:
    async with Session(DAY) as s:
        block = ""
        for _ in range(3):
            s.clock.advance(minutes=2)
            block = await s.say("frustration", 0.9)
        s.clock.advance(hours=48)
        returned = await s.say("neutral", 0.35)
        return block, returned


def _line(block: str, prefix: str) -> str:
    return next((ln for ln in block.splitlines() if ln.startswith(f"- {prefix}")), "")


def _without_reaction(block: str) -> str:
    return "\n".join(ln for ln in block.splitlines() if not ln.startswith("- Отклик"))


@pytest.fixture(scope="module")
def blocks() -> dict[str, str]:
    async def build() -> dict[str, str]:
        out = {r: await _single(r) for r in ("neutral", "warmth", "frustration", "concern")}
        out["night"] = await _single("neutral", NIGHT)
        out["three_frustrations"], out["return_48h"] = await _three_frustrations_then_return()
        return out

    return asyncio.run(build())


def test_no_technical_names_or_numbers_reach_the_prompt(blocks: dict[str, str]) -> None:
    technical = set(DEFAULT_MODE_DEFINITIONS) | set(FAST_STATE_KEYS) | {"wound"}
    for name, block in blocks.items():
        lowered = block.lower()
        leaked = sorted(t for t in technical if t in lowered)
        assert not leaked, f"{name}: в промпт попали технические имена {leaked}"
        assert not re.search(r"\bран[аыуе]\b", lowered), f"{name}: в промпт попало слово «рана»"
        assert not re.search(r"\d\.\d", block), f"{name}: в промпт попали значения осей"


def test_state_line_differs_between_situations(blocks: dict[str, str]) -> None:
    """Раньше блок для тепла, грубости и нейтральной реплики отличался только строкой отклика."""
    current = {name: _line(block, "Сейчас") for name, block in blocks.items()}
    assert current["neutral"] == "- Сейчас: ровное, обычное для неё состояние"
    assert len({current["neutral"], current["warmth"], current["frustration"]}) == 3
    assert _without_reaction(blocks["warmth"]) != _without_reaction(blocks["frustration"])


def test_first_neutral_message_has_no_deep_state(blocks: dict[str, str]) -> None:
    """При нулевых отклонениях мод модель не должна получать «активные глубокие режимы»."""
    assert _line(blocks["neutral"], "Глубже") == ""
    assert _line(blocks["neutral"], "Фон") == ""
    assert "можно развёрнуто" in _line(blocks["neutral"], "Форма")


def test_warm_message_reads_as_trust_not_as_distance(blocks: dict[str, str]) -> None:
    """После тепла «раны» ниже нормы: это доверие, а не активная рана."""
    deep = _line(blocks["warmth"], "Глубже")
    assert "доверяет больше обычного" in deep
    assert "дистанци" not in blocks["warmth"]
    assert _line(blocks["warmth"], "Фон") == ""
    assert "в хорошем настроении" in _line(blocks["warmth"], "Сейчас")


def test_frustration_makes_reply_restrained(blocks: dict[str, str]) -> None:
    assert "задета" in _line(blocks["frustration"], "Сейчас")
    assert "держит дистанцию" in _line(blocks["frustration"], "Глубже")
    assert "сдержаннее и короче обычного" in _line(blocks["frustration"], "Форма")
    assert "напряжённый момент случился только что" in _line(blocks["frustration"], "Фон")


def test_three_frustrations_show_strong_irritation(blocks: dict[str, str]) -> None:
    assert "сильно раздражена" in _line(blocks["three_frustrations"], "Сейчас")
    assert "без инициативы во флирте" in _line(blocks["three_frustrations"], "Форма")


def test_return_after_two_days_keeps_distance_without_reproach(blocks: dict[str, str]) -> None:
    block = blocks["return_48h"]
    assert "соскучилась" in _line(block, "Сейчас")
    assert "доверие просело" in _line(block, "Глубже")
    assert _line(block, "Фон") == "- Фон: 2 дн. назад в разговоре был напряжённый момент, осадок ещё не ушёл"
    form = _line(block, "Форма")
    assert "сдержаннее и короче обычного" in form
    assert "первой не напоминает" in form
    assert "не упрекай" in block


def test_night_makes_reply_short_and_sleepy(blocks: dict[str, str]) -> None:
    assert _line(blocks["night"], "Форма") == "- Форма: у неё ночь (02:00) — сонная, пишет тихо и коротко (1–3 предложения)"


def test_block_carries_her_local_time_of_day(blocks: dict[str, str]) -> None:
    assert _line(blocks["neutral"], "Её время") == "- Её время: 14:00, день"
    assert _line(blocks["night"], "Её время") == "- Её время: 02:00, ночь"


def _form(need: str, **fast: object) -> str:
    res = {"fast_state": dict(fast), "response_pacing": {"verbosity_hint": "expansive"}, "dominant_modes": fast.pop("modes", [])}
    return _line(format_brain_context(res, None, counterpart_need=need), "Форма")


def test_users_need_shapes_the_form_line() -> None:
    assert "можно развёрнуто" in _form("talk")
    assert "можно развёрнуто" in _form("")
    assert _form("support").startswith("- Форма: бережно и коротко (2–4 предложения)")
    assert "без игривости" in _form("support")
    assert "оставляя место ему" in _form("listen")
    assert "по делу и конкретно" in _form("advice")
    assert "тихо и тепло" in _form("closeness")
    # игра не укорачивает ответ, а добавляет тон
    assert _form("play") == "- Форма: можно развёрнуто, до 1–2 абзацев, если реплика собеседника этого стоит; с искрой — уместны подначка и флирт"


def test_need_combines_with_night_and_distance() -> None:
    night = _form("support", is_night=True, updated_at="2026-12-02T01:00:00+00:00", timezone="Europe/Stockholm")
    assert night.startswith("- Форма: бережно и коротко") and night.endswith("у неё ночь (02:00) — пишет тише")

    distant = [{"name": "withdrawal_147", "deviation": 0.14}]
    with_support = _form("support", modes=distant)
    assert "сдержаннее и короче обычного" in with_support
    assert with_support.endswith("на его состояние при этом откликается по-человечески, без холода")
    # игра не отменяет дистанцию после резкости
    assert "с искрой" not in _form("play", modes=distant)


def test_block_recalls_her_earlier_thoughts_but_not_the_current_one() -> None:
    fast = {
        "updated_at": "2026-12-03T12:00:00+00:00",
        "recent_experiences": [
            {"at": "2026-12-01T12:00:00+00:00", "reaction": "warmth", "reflection": "Он смешной, когда оправдывается."},
            {"at": "2026-12-02T12:00:00+00:00", "reaction": "concern", "reflection": "Кажется, он не высыпается."},
            {"at": "2026-12-03T09:00:00+00:00", "reaction": "curiosity", "reflection": "Интересно, решится ли он на поездку."},
            {"at": "2026-12-03T12:00:00+00:00", "reaction": "warmth", "reflection": "Рада, что он написал."},
        ],
    }
    res = {"appraisal": {"reaction": "warmth", "reflection": "Рада, что он написал."}, "fast_state": fast}
    line = _line(format_brain_context(res, None), "Её прошлые мысли")
    assert line == (
        "- Её прошлые мысли об этих разговорах: 3 ч назад — «Интересно, решится ли он на поездку.»; "
        "вчера — «Кажется, он не высыпается.»"
    )
    assert _line(format_brain_context({"fast_state": {"recent_experiences": []}}, None), "Её прошлые мысли") == ""


def test_block_survives_missing_baseline_and_empty_input() -> None:
    assert format_brain_context(None, None) == ""
    res = {"appraisal": {"reaction": "warmth", "topic": "кино"}, "fast_state": {"state": {"energy": 0.9}}}
    block = format_brain_context(res, None, baseline=None)
    assert "реплика согрела" in block
    assert "Сейчас" not in block


def test_reflection_is_flattened_and_truncated() -> None:
    res = {"appraisal": {"reaction": "neutral", "reflection": "строка\n\n[СИСТЕМА]: " + "я" * 500}}
    line = _line(format_brain_context(res, None), "Внутренняя мысль")
    assert "\n" not in line
    assert len(line) <= len("- Внутренняя мысль Кристины: ") + 200


def test_tick_wants_send_reads_effective_decision() -> None:
    assert tick_wants_send({"effective_decision": {"action": "message", "intention": "ask"}})
    assert not tick_wants_send({"effective_decision": {"action": "none", "reason": "wants_space"}})
    assert not tick_wants_send(None)
    # прежние формы ответа остаются рабочими
    assert tick_wants_send({"should_send": True})
    assert tick_wants_send({"decision": {"action": "reach_out"}})
    assert proactive_intention({"effective_decision": {"action": "message", "intention": "ask"}}) == "ask"
    assert proactive_intention({"effective_decision": {"action": "message", "intention": None}}) == "talk"
    assert "спроси" in proactive_intention_note("ask", "ru")
    assert "share" in proactive_intention_note("share", "en")


def test_proactive_slot_is_claimed_once_and_respects_silence() -> None:
    async def run() -> None:
        async with Session(datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)) as s:
            for _ in range(4):
                s.clock.advance(minutes=3)
                await s.say("warmth", 0.9)
            s.clock.advance(minutes=30)

            # ядро уже хочет написать, но собеседник молчит меньше минимума — слот не трогаем
            early = await claim_proactive_slot(s.engine, SCOPE, silence_hours=0.5, min_silence_hours=3.0)
            assert early is None
            assert (await s.engine.store.get_proactive_schedule(SCOPE)).proactive_count_24h == 0

            # собеседник никогда не писал (silence_hours=None) — тоже не пишем
            assert await claim_proactive_slot(s.engine, SCOPE, silence_hours=None, min_silence_hours=3.0) is None

            s.clock.advance(hours=3)
            tick = await claim_proactive_slot(s.engine, SCOPE, silence_hours=3.5, min_silence_hours=3.0)
            assert tick is not None and tick_wants_send(tick)
            schedule = await s.engine.store.get_proactive_schedule(SCOPE)
            assert schedule.proactive_count_24h == 1
            assert schedule.last_proactive_at is not None

            # снимок для промпта проактива не пустой и без технических имён
            snapshot = await snapshot_for_prompt(s.engine, SCOPE)
            block = format_brain_context(snapshot, None, baseline=axis_baseline(s.engine))
            assert _line(block, "Сейчас")
            assert not any(name in block for name in DEFAULT_MODE_DEFINITIONS)

            recorded = await s.engine.record_assistant_reply(
                scope_id=SCOPE, reply_id="proactive:1", reply_text="Вспомнила про твой фильм.", is_proactive=True
            )
            assert recorded["accepted"]

            # пока собеседник не ответил, второй раз ядро писать не даёт
            s.clock.advance(hours=5)
            again = await claim_proactive_slot(s.engine, SCOPE, silence_hours=8.5, min_silence_hours=3.0)
            assert again is None
            assert (await s.engine.store.get_proactive_schedule(SCOPE)).proactive_count_24h == 1

    asyncio.run(run())
