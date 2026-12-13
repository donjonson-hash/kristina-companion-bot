"""Интонация голосового ответа: настроение из реакции и состояния → тег для модели озвучки.

Модели ElevenLabs с Audio Tags (Eleven v3, Eleven v4) читают короткую подсказку в квадратных
скобках как режиссёрскую ремарку. Раньше бот ставил один и тот же тег на любой ответ.
Здесь тег выбирается в два шага:

1. voice_mood() определяет настроение голоса из того же, что видит отвечающая модель:
   дистанция после резкости, ночь у Кристины, потребность собеседника, её реакция на
   реплику и отклонения быстрых осей от нормы.
2. VOICE_TAGS переводит настроение в тег. Палитра собрана в одном месте: когда голос
   Кристины будет выбран, теги стоит подогнать под его характер — логику трогать не нужно.

Здесь же — spoken_text(): из ответа озвучивается только речь героини, ремарки действий
не читаются вслух (они и так видны в текстовом сообщении).

Модуль не зависит от Telegram и от сети.
"""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Mapping
from typing import Any

from brain_context import axis_deviations, distance_active

logger = logging.getLogger("kristina_companion.voice")

# Настроение → тег. Несколько подсказок в одних скобках через запятую модель читает вместе.
# Теги — обычные слова, а не закрытый список: их можно заменять своими.
VOICE_TAGS: dict[str, str] = {
    "neutral": "[warmly]",
    "distant": "[quietly, distant]",
    "sleepy": "[quietly, tired]",
    "supportive": "[softly, thoughtful]",
    "listening": "[softly]",
    "close": "[softly, trusting]",
    "advising": "[thoughtful]",
    "playful": "[playful]",
    "warm": "[content]",
    "delighted": "[excited]",
    "curious": "[curious]",
    "intrigued": "[intrigued]",
    "tender": "[softly]",
    "tired": "[tired]",
}

# Сила реакции, с которой тепло звучит как восторг, а любопытство — как захваченность.
STRONG_REACTION = 0.75
# Отклонение оси от нормы, с которого оно слышно в голосе.
AUDIBLE_DEVIATION = 0.15

_NEED_MOODS = {
    "support": "supportive",
    "listen": "listening",
    "closeness": "close",
    "advice": "advising",
    "play": "playful",
}


def voice_mood(
    ingest_res: Mapping[str, Any] | None,
    baseline: Mapping[str, float] | None = None,
    counterpart_need: str = "",
) -> str:
    """Настроение голоса для ответа — ключ палитры VOICE_TAGS.

    Приоритет: дистанция → ночь →
    потребность собеседника → реакция на реплику → фоновое состояние.
    """
    if not isinstance(ingest_res, Mapping):
        return "neutral"
    fast = ingest_res.get("fast_state")
    fast_map: Mapping[str, Any] = fast if isinstance(fast, Mapping) else {}

    if distance_active(ingest_res):
        return "distant"
    if bool(fast_map.get("is_night")):
        return "sleepy"

    need_mood = _NEED_MOODS.get(str(counterpart_need or ""))
    if need_mood:
        return need_mood

    appraisal = ingest_res.get("appraisal")
    reaction = str(appraisal.get("reaction") or "") if isinstance(appraisal, Mapping) else ""
    raw_intensity = appraisal.get("intensity") if isinstance(appraisal, Mapping) else None
    intensity = float(raw_intensity) if isinstance(raw_intensity, (int, float)) else 0.0

    if reaction == "warmth":
        return "delighted" if intensity >= STRONG_REACTION else "warm"
    if reaction == "curiosity":
        return "intrigued" if intensity >= STRONG_REACTION else "curious"
    if reaction == "concern":
        return "supportive"
    if reaction == "frustration":
        return "distant"

    deviations = axis_deviations(fast_map, baseline)
    if deviations.get("energy", 0.0) <= -AUDIBLE_DEVIATION:
        return "tired"
    if deviations.get("loneliness", 0.0) >= AUDIBLE_DEVIATION:
        return "tender"
    if deviations.get("happiness", 0.0) >= AUDIBLE_DEVIATION:
        return "warm"
    return "neutral"


def voice_tag(mood: str) -> str:
    """Тег для настроения; неизвестное настроение даёт нейтральный тег."""
    return VOICE_TAGS.get(mood, VOICE_TAGS["neutral"])


def voice_tag_for(
    ingest_res: Mapping[str, Any] | None,
    baseline: Mapping[str, float] | None = None,
    counterpart_need: str = "",
) -> str:
    return voice_tag(voice_mood(ingest_res, baseline, counterpart_need))


def supports_audio_tags(model_id: str) -> bool:
    """Понимает ли модель озвучки теги в квадратных скобках (семейства Eleven v3 и v4)."""
    lowered = str(model_id or "").lower()
    return "v3" in lowered or "v4" in lowered


def build_spoken_text(clean_text: str, tag: str, model_id: str) -> str:
    """Текст для озвучки: тег ставится перед репликой и действует на неё целиком.

    Для моделей без Audio Tags текст уходит как есть — иначе тег был бы прочитан вслух.
    """
    if not supports_audio_tags(model_id):
        return clean_text
    return f"{tag or VOICE_TAGS['neutral']} {clean_text}"


_QUOTE_RE = re.compile(r"«([^»]+)»")
# Разделитель — тире только после пунктуации: тире внутри речи («Кофе — это святое»)
# не режет, а отделяет ремарки («реплика, — говорю я. — Реплика»).
_DASH_SPLIT = re.compile(r"(?<=[,.!?…])\s+[—–]\s+")


def spoken_text(text: str) -> str:
    """Только речь героини для озвучки: из «…» убираются ремарки действий.

    Внутри кавычек реплика и ремарка чередуются через тире после пунктуации:
    речь, ремарка, речь… — остаётся речь (нечётные куски). Текст без кавычек
    уходит как есть (проза речи и так принадлежит героине).
    """
    spans = _QUOTE_RE.findall(text)
    parts: list[str] = []
    for span in spans:
        segments = [s.strip() for s in _DASH_SPLIT.split(span) if s.strip()]
        parts.extend(segments[::2])
    return " ".join(parts) if parts else text


def slow_down_audio(audio: bytes, tempo: float) -> bytes:
    """Замедляет аудио без изменения высоты голоса (ffmpeg atempo).

    tempo < 1.0 — медленнее (0.9 = 90% скорости). Без ffmpeg или при сбое
    возвращается оригинал: голос не должен ломаться из-за обработки.
    """
    if not audio or tempo >= 0.999:
        return audio
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
             "-filter:a", f"atempo={tempo:.3f}", "-f", "mp3", "pipe:1"],
            input=audio, capture_output=True, timeout=30, check=True,
        )
    except Exception:
        logger.warning("Tempo slowdown failed; keeping original audio", exc_info=True)
        return audio
    return proc.stdout or audio
