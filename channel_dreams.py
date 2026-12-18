"""Ежедневный сон Кристины в публичном Telegram-канале.

Личные утренние сны собеседникам строятся из их переписки, поэтому в канал они не попадают.
Для канала Кристина раз в день видит отдельный сон только из своей жизни: биография, текст,
над которым она работает, как прошёл её день и истории её близких. Реплики и память
собеседников в этот промпт не передаются.

Без KRISTINA_CHANNEL_ID ничего не публикуется. Модуль не зависит от Telegram: отправка
передаётся функцией send(chat_id, text).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from daily_marks import DailyMarks, utc_day

logger = logging.getLogger("kristina_companion.channel_dreams")

CHANNEL_ID = os.getenv("KRISTINA_CHANNEL_ID", "").strip()
CHANNEL_DREAM_LANG = os.getenv("KRISTINA_CHANNEL_DREAM_LANG", "en").strip().lower() or "en"
# Час по UTC, с которого можно публиковать сон дня (по умолчанию 07 UTC: утро в Стокгольме).
CHANNEL_DREAM_UTC_HOUR = int(os.getenv("KRISTINA_CHANNEL_DREAM_UTC_HOUR", "7"))

DONE_KEY = "channel_dream"
TRY_KEY = "channel_dream_try"
MAX_TRIES_PER_DAY = 3
MAX_CHARS = 1500

# Короткая персона для канала: без флирта с конкретным собеседником, только героиня и её жизнь.
CHANNEL_PERSONA = (
    "Ты — Кристина, ИИ-персонаж с собственной жизнью. Ты ведёшь личный Telegram-канал-дневник: "
    "заметки, сны, мысли между разговорами. Пишешь от первого лица, живо, с самоиронией и конкретными деталями."
)

HEADER = {"en": "🌙 Dream Diary", "ru": "🌙 Дневник снов"}

_DIRECTIVE = {
    "en": (
        "\n\n[DREAM DIARY FOR YOUR PUBLIC CHANNEL]\n"
        "You just woke up and are writing a short post for your public Telegram channel, read by many people. "
        "Describe the dream you had last night, in first person, 4–6 sentences: vivid, cinematic, a little strange, "
        "with concrete details of light, sound and texture. Weave it only from your own life above: your city, "
        "your text and deadline, the people close to you. Never mention anyone you chat with privately, any reader, "
        "or anything a reader told you. Strictly SFW. End with one short line about what the dream might mean to you "
        "and one simple question to readers. No hashtags, no links, no title. Write in natural English."
    ),
    "ru": (
        "\n\n[ДНЕВНИК СНОВ ДЛЯ ТВОЕГО ПУБЛИЧНОГО КАНАЛА]\n"
        "Ты только что проснулась и пишешь короткий пост в свой публичный Telegram-канал, его читают многие. "
        "Опиши сон этой ночи от первого лица, 4–6 предложений: ярко, кинематографично, немного странно, "
        "с конкретными деталями света, звука и фактуры. Строй его только из своей жизни выше: город, текст и дедлайн, "
        "близкие люди. Никогда не упоминай тех, с кем переписываешься лично, читателей и то, что они тебе рассказывали. "
        "Строго SFW. В конце одна короткая фраза о том, что сон мог значить для тебя, и один простой вопрос читателям. "
        "Без хэштегов, ссылок и заголовка. Пиши по-русски."
    ),
}

_TRIGGER = {
    "en": "[Morning. Write today's Dream Diary post for the channel.]",
    "ru": "[Утро. Напиши сегодняшний пост «Дневник снов» для канала.]",
}


def build_messages(persona_prompt: str, life: str, lang: str) -> list[dict[str, str]]:
    """Промпт сна для канала: персона и её жизнь, без памяти и реплик собеседников."""
    lang = lang if lang in _DIRECTIVE else "en"
    return [
        {"role": "system", "content": persona_prompt + life + _DIRECTIVE[lang]},
        {"role": "user", "content": _TRIGGER[lang]},
    ]


def format_post(raw: str, lang: str) -> str:
    """Чистит ответ модели и добавляет заголовок рубрики. Пустой или слишком длинный ответ — ''."""
    text = (raw or "").strip().strip('"').strip()
    if not text or len(text) > MAX_CHARS:
        return ""
    header = HEADER.get(lang, HEADER["en"])
    if not text.startswith("🌙"):
        text = f"{header}\n\n{text}"
    return text


class ChannelDreamPoster:
    """Раз в сутки (по UTC) публикует сон Кристины в канал; переживает перезапуск через DailyMarks."""

    def __init__(
        self,
        marks: DailyMarks,
        *,
        channel_id: str = CHANNEL_ID,
        lang: str = CHANNEL_DREAM_LANG,
        utc_hour: int = CHANNEL_DREAM_UTC_HOUR,
    ) -> None:
        self.marks = marks
        self.channel_id = channel_id
        self.lang = lang
        self.utc_hour = utc_hour

    async def tick(
        self,
        *,
        persona_prompt: str,
        get_life: Callable[[], Awaitable[str]],
        call_llm: Callable[[list[dict[str, str]], int], Awaitable[str]],
        send: Callable[[str, str], Awaitable[object]],
        now: datetime | None = None,
    ) -> bool:
        """Публикует сон дня, если пора и сегодня ещё не публиковали. Возвращает True при публикации."""
        if not self.channel_id:
            return False
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        day = utc_day(moment)
        if moment.hour < self.utc_hour or self.marks.done(DONE_KEY, day):
            return False
        tries = int((self.marks.payload(TRY_KEY, day) or {}).get("n", 0))
        if tries >= MAX_TRIES_PER_DAY:
            return False
        self.marks.mark(TRY_KEY, day, {"n": tries + 1})
        try:
            life = await get_life()
            raw = await call_llm(build_messages(persona_prompt, life, self.lang), 900)
            post = format_post(raw, self.lang)
            if not post:
                logger.warning("Channel dream: empty or too long model output, skipped")
                return False
            await send(self.channel_id, post)
        except Exception:
            logger.exception("Channel dream post failed")
            return False
        self.marks.mark(DONE_KEY, day)
        logger.info("Channel dream posted to %s", self.channel_id)
        return True
