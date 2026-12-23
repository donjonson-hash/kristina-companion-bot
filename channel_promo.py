"""Ссылка на Telegram-канал Кристины в боте: кнопка в /start и мягкая подсказка при дневном лимите.

Без KRISTINA_CHANNEL_URL ничего не показывается, поведение бота не меняется.
"""

from __future__ import annotations

import os
import time

CHANNEL_URL = os.getenv("KRISTINA_CHANNEL_URL", "").strip()


def channel_button(lang: str, url: str | None = None) -> dict[str, str] | None:
    """Кнопка-ссылка на канал или None, если канал не настроен."""
    link = CHANNEL_URL if url is None else url.strip()
    if not link:
        return None
    text = "Мой дневник 📓" if lang == "ru" else "My diary 📓"
    return {"text": text, "url": link}


def limit_nudge_text(lang: str) -> str:
    if lang == "ru":
        return "Пока лимит на сегодня закончился, можешь почитать мой дневник: заметки, сны и мысли между разговорами."
    return "While today's limit is used up, you can read my diary: notes, dreams and thoughts between our chats."


class OncePerDay:
    """Помнит, кому уже показали подсказку сегодня (по UTC), чтобы не повторять её на каждое сообщение."""

    def __init__(self) -> None:
        self._shown: dict[int, int] = {}

    def forget(self, user_id: int) -> None:
        self._shown.pop(user_id, None)

    def take(self, user_id: int, now_ts: float | None = None) -> bool:
        day = int((time.time() if now_ts is None else now_ts) // 86400)
        if self._shown.get(user_id) == day:
            return False
        if len(self._shown) > 50_000:
            self._shown = {uid: d for uid, d in self._shown.items() if d == day}
        self._shown[user_id] = day
        return True
