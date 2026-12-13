"""Тег интонации голосового ответа по реакции и состоянию (реальное ядро, без сети).

Запуск из корня репозитория: python -m pytest tests/test_voice_intonation.py
"""

import asyncio
import re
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
from kristina_brain.appraisal import Appraisal  # noqa: E402
from kristina_brain.clock import FixedClock  # noqa: E402

from brain_context import axis_baseline  # noqa: E402
from voice_intonation import (  # noqa: E402
    VOICE_TAGS,
    build_spoken_text,
    spoken_text,
    supports_audio_tags,
    voice_mood,
    voice_tag,
    voice_tag_for,
)

SCOPE = "companion:test"
DAY = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)


async def _mood(turns: list[tuple[str, float]], *, start: datetime = DAY, need: str = "", gap_hours: float = 0.0) -> str:
    """Настроение голоса после серии реплик с заданными оценками (последняя — текущая)."""
    with tempfile.TemporaryDirectory() as tmp:
        clock = FixedClock(start, default_tz="Europe/Stockholm")
        engine = BrainEngine(AsyncSQLiteStateStore(str(Path(tmp) / "brain.db")), llm=None,
                             profile=AI_COMPANION_PACK, clock=clock)
        await engine.start()
        try:
            res: dict[str, Any] = {}
            for n, (reaction, intensity) in enumerate(turns):
                if n == len(turns) - 1 and gap_hours:
                    clock.advance(hours=gap_hours)
                else:
                    clock.advance(minutes=2)
                res = await engine.ingest_message(
                    scope_id=SCOPE, event_id=f"m{n}", user_input="реплика",
                    explicit_appraisal=Appraisal(reaction=reaction, intensity=intensity, source_quote="",
                                                 interest_action="keep", topic="разговор", reflection="мысль"),
                )
            return voice_mood(res, axis_baseline(LocalBrain(engine)), need)
        finally:
            await engine.shutdown()


def mood(turns: list[tuple[str, float]], **kw: Any) -> str:
    return asyncio.run(_mood(turns, **kw))


def test_voice_follows_her_reaction_to_the_message() -> None:
    assert mood([("neutral", 0.3)]) == "neutral"
    assert mood([("warmth", 0.5)]) == "warm"
    assert mood([("warmth", 0.9)]) == "delighted"
    assert mood([("curiosity", 0.5)]) == "curious"
    assert mood([("curiosity", 0.9)]) == "intrigued"
    assert mood([("concern", 0.5)]) == "supportive"


def test_distance_after_rudeness_wins_over_everything() -> None:
    assert mood([("frustration", 0.8)]) == "distant"
    # через два дня он пишет тепло и игриво, но осадок ещё держится — голос остаётся сдержанным
    assert mood([("frustration", 0.9)] * 3 + [("warmth", 0.9)], gap_hours=48, need="play") == "distant"


def test_night_makes_the_voice_sleepy() -> None:
    assert mood([("warmth", 0.9)], start=NIGHT) == "sleepy"
    assert mood([("neutral", 0.3)], start=NIGHT, need="play") == "sleepy"


def test_users_need_sets_the_voice_before_the_reaction() -> None:
    assert mood([("concern", 0.8)], need="listen") == "listening"
    assert mood([("warmth", 0.9)], need="closeness") == "close"
    assert mood([("neutral", 0.3)], need="support") == "supportive"
    assert mood([("curiosity", 0.5)], need="advice") == "advising"
    assert mood([("warmth", 0.5)], need="play") == "playful"
    assert mood([("warmth", 0.5)], need="talk") == "warm"  # «просто разговор» голос не меняет


def test_background_state_colours_a_neutral_reply() -> None:
    baseline = {"energy": 0.65, "loneliness": 0.33, "happiness": 0.55}

    def neutral_with(**axes: float) -> str:
        res = {"appraisal": {"reaction": "neutral", "intensity": 0.3}, "fast_state": {"state": {**baseline, **axes}}}
        return voice_mood(res, baseline)

    assert neutral_with() == "neutral"
    assert neutral_with(energy=0.45) == "tired"
    assert neutral_with(loneliness=0.60) == "tender"
    assert neutral_with(happiness=0.80) == "warm"
    # без нормы осей фон не угадываем
    assert voice_mood({"appraisal": {"reaction": "neutral"}, "fast_state": {"state": {"energy": 0.1}}}, None) == "neutral"


def test_missing_data_gives_the_neutral_voice() -> None:
    assert voice_mood(None) == "neutral"
    assert voice_mood({}) == "neutral"
    assert voice_tag_for(None) == VOICE_TAGS["neutral"]
    assert voice_tag("нет такого настроения") == VOICE_TAGS["neutral"]


def test_palette_covers_every_mood_with_a_well_formed_tag() -> None:
    reachable = {"neutral", "distant", "sleepy", "supportive", "listening", "close", "advising", "playful",
                 "warm", "delighted", "curious", "intrigued", "tender", "tired"}
    assert reachable <= set(VOICE_TAGS)
    for tag in VOICE_TAGS.values():
        assert re.fullmatch(r"\[[a-z]+(, [a-z]+)*\]", tag), tag
    # сдержанность и восторг должны звучать по-разному
    assert len({VOICE_TAGS["distant"], VOICE_TAGS["delighted"], VOICE_TAGS["sleepy"], VOICE_TAGS["neutral"]}) == 4


def test_tag_is_added_only_for_models_that_read_audio_tags() -> None:
    assert supports_audio_tags("eleven_v3") and supports_audio_tags("eleven_v4") and supports_audio_tags("eleven_v4_turbo")
    assert not supports_audio_tags("eleven_multilingual_v2") and not supports_audio_tags("")
    assert build_spoken_text("Привет.", "[playful]", "eleven_v3") == "[playful] Привет."
    assert build_spoken_text("Привет.", "", "eleven_v3") == "[warmly] Привет."  # запасной ответ без состояния
    assert build_spoken_text("Привет.", "[playful]", "eleven_multilingual_v2") == "Привет."  # тег не читается вслух


# ---------- озвучивается только речь ----------

def test_spoken_text_keeps_dialogue_and_drops_stage_directions() -> None:
    reply = ("«Ну наконец-то, — я устраиваюсь в кресле поудобнее, поджав ноги, и чашка у меня "
             "в руках уже почти пустая. — Я как раз думала об этом все полчаса, пока ты спал. "
             "И, представь, придумала не так уж мало.»")
    spoken = spoken_text(reply)
    assert spoken.startswith("Ну наконец-то,")
    assert "Я как раз думала об этом все полчаса" in spoken
    assert "устраиваюсь в кресле" not in spoken


def test_spoken_text_keeps_em_dash_inside_speech() -> None:
    reply = ("«Кофе — это святое, — соглашаюсь я и киваю на твою чашку. — Только предупреждаю: "
             "это не Юсеф.»")
    spoken = spoken_text(reply)
    assert "Кофе — это святое" in spoken  # тире внутри речи не режет реплику
    assert "соглашаюсь я" not in spoken
    assert "Только предупреждаю" in spoken


def test_spoken_text_passes_prose_through_and_keeps_only_quoted_spans() -> None:
    assert spoken_text("Мне снился лаунж — не тот шумный, а угловой.") == \
        "Мне снился лаунж — не тот шумный, а угловой."  # проза без кавычек — целиком
    mixed = "Я улыбаюсь и жду. «Доброе утро! — киваю я. — Кофе есть.» И снова молчу."
    assert spoken_text(mixed) == "Доброе утро! Кофе есть."  # вне кавычек — не речь
