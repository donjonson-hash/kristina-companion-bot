"""Команда /delete_my_data: человек сам удаляет всё, что Кристина о нём хранит.

Здесь тексты, подтверждение и очередь доступа к данным одного человека. Само удаление — в bot.py.
Доступна всем, в том числе до подтверждения возраста и после исчерпания лимита сообщений.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

from kristina_sfw_billing import detect_user_lang

logger = logging.getLogger("kristina_companion.erasure")

COMMAND = "delete_my_data"
YES, NO = "erase_me:yes", "erase_me:no"

TEXTS = {
    "ru": {
        "ask": (
            "Удалить всё, что я о тебе храню?\n\n"
            "Исчезнет насовсем: переписка, моя память о тебе, мнения из наших разговоров, мои чувства и планы, связанные с тобой, "
            "сны, которые я рассказывала, настройка голоса, подтверждение возраста и метка ссылки, "
            "по которой ты здесь.\n\n"
            "Останется: сведения об оплатах и подписке, обращения в поддержку по платежам и счётчики "
            "использованных лимитов. Оплаченная подписка продолжит действовать, автопродление это не отменяет.\n\n"
            "Сообщения в самом Telegram можно удалить только вручную. В резервных копиях сервера старые "
            "данные могут сохраняться, пока копии не удалят по сроку."
        ),
        "yes": "Да, удалить всё",
        "no": "Нет, оставить",
        "kept": "Хорошо, всё остаётся как было.",
        "working": "Удаляю…",
        "done": "Готово. Я больше ничего о тебе не помню. Если захочешь начать заново — /start",
        "failed": f"Не получилось удалить всё до конца. Пожалуйста, повтори /{COMMAND} через несколько минут.",
    },
    "en": {
        "ask": (
            "Delete everything I keep about you?\n\n"
            "Gone for good: our conversation, my memory of you, opinions I formed in our talks, my feelings and plans connected with you, "
            "the dreams I told you, your voice setting, your age confirmation and the label of the link "
            "that brought you here.\n\n"
            "What stays: payment and subscription records, payment support requests and used-quota counters. "
            "A paid subscription keeps working, and this does not cancel auto-renewal.\n\n"
            "Messages in Telegram itself can only be deleted by you. Server backups may still hold old data "
            "until those copies expire."
        ),
        "yes": "Yes, delete everything",
        "no": "No, keep it",
        "kept": "All right, nothing has changed.",
        "working": "Deleting…",
        "done": "Done. I no longer remember anything about you. If you ever want to start over: /start",
        "failed": f"I couldn't delete everything. Please send /{COMMAND} again in a few minutes.",
    },
}


class UserGates:
    """По одному замку на человека: фоновый проход и удаление его данных не идут одновременно."""

    def __init__(self) -> None:
        self._gates: dict[int, tuple[asyncio.Lock, int]] = {}

    @contextlib.asynccontextmanager
    async def hold(self, user_id: int) -> AsyncIterator[None]:
        lock, users = self._gates.get(user_id, (asyncio.Lock(), 0))
        self._gates[user_id] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._gates[user_id]
            if users > 1:
                self._gates[user_id] = (lock, users - 1)
            else:
                del self._gates[user_id]


def _texts(user: Any) -> dict[str, str]:
    return TEXTS["ru" if detect_user_lang(getattr(user, "language_code", None)) == "ru" else "en"]


async def _show(query: Any, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Итог человек должен увидеть, даже если старое сообщение уже нельзя изменить."""
    try:
        await query.edit_message_text(text)
    except Exception:
        await context.bot.send_message(chat_id=query.message.chat.id, text=text)


def register_erasure_handlers(application: Any, erase: Callable[[int, int], Awaitable[None]]) -> None:
    """erase(user_id, chat_id) удаляет данные или бросает исключение; повторный вызов безопасен."""

    async def ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user, msg = update.effective_user, update.effective_message
        if not user or not msg:
            return
        t = _texts(user)
        await msg.reply_text(t["ask"], reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(t["yes"], callback_data=YES)],
            [InlineKeyboardButton(t["no"], callback_data=NO)],
        ]))

    async def decide(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.from_user or not query.message:
            return
        with contextlib.suppress(Exception):
            await query.answer()
        user, t = query.from_user, _texts(query.from_user)
        if query.data != YES:
            await _show(query, context, t["kept"])
            return
        # Повторное нажатие во время удаления невозможно: кнопки исчезают первыми.
        with contextlib.suppress(Exception):
            await query.edit_message_text(t["working"])
        try:
            await erase(user.id, query.message.chat.id)
        except Exception:
            logger.exception("Personal data erasure is incomplete")
            await _show(query, context, t["failed"])
            return
        logger.info("Personal data erased on request")
        await _show(query, context, t["done"])

    application.add_handler(CommandHandler(COMMAND, ask))
    application.add_handler(CallbackQueryHandler(decide, pattern=r"^erase_me:(yes|no)$"))
