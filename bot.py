"""Standalone SFW Soft-Flirt (18+) AI Companion Bot powered by kristina-brain-core + Lava.top."""

from __future__ import annotations

import logging
import os
from collections import deque

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from kristina_sfw_billing import (
    AGE_GATE_TEXT,
    LANDING_URL,
    SFW_FLIRT_SYSTEM_PROMPT,
    EntitlementStore,
    check_sfw_input,
    hash_telegram_user,
)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("kristina_companion")

TELEGRAM_TOKEN = os.getenv("COMPANION_TELEGRAM_TOKEN", "")
LLM_API_URL = os.getenv("LLM_API_URL", "https://api.openai.com/v1/chat/completions")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")
HISTORY_MAX_TURNS = int(os.getenv("HISTORY_MAX_TURNS", "16"))

STORE = EntitlementStore()
USER_HISTORY: dict[int, deque[dict[str, str]]] = {}

# Optional Brain Kristina Core hook (graceful fallback if running locally without brain-core)
try:
    from kristina_brain.packs import get_pack  # type: ignore

    COMPANION_PACK = get_pack("ai_companion")
    logger.info("Loaded kristina-brain-core pack: ai_companion")
except Exception as exc:
    COMPANION_PACK = None
    logger.info("Running without kristina-brain-core pack (%s)", exc)


async def generate_reply(user_id: int, text: str) -> str:
    if not LLM_API_KEY:
        return "Я на связи ✨ Осталось добавить LLM_API_KEY в .env, чтобы я могла отвечать по-настоящему."

    history = USER_HISTORY.setdefault(user_id, deque(maxlen=HISTORY_MAX_TURNS))
    history.append({"role": "user", "content": text})

    system_prompt = SFW_FLIRT_SYSTEM_PROMPT
    if COMPANION_PACK is not None:
        system_prompt += f"\n\n[Brain Core Scope: {hash_telegram_user(user_id)}]"

    messages = [{"role": "system", "content": system_prompt}, *list(history)]
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            LLM_API_URL,
            headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
            json={"model": LLM_MODEL, "messages": messages, "temperature": 0.85, "max_tokens": 350},
        )
        resp.raise_for_status()
        reply = resp.json()["choices"][0]["message"]["content"].strip()

    history.append({"role": "assistant", "content": reply})
    return reply


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return

    if context.args and context.args[0].startswith("sub_"):
        _, activation_msg = STORE.redeem_activation_token(user.id, context.args[0])
        await msg.reply_text(activation_msg)

    if not STORE.is_age_verified(user.id):
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Мне уже есть 18 лет", callback_data="age_confirm_18")]]
        )
        await msg.reply_text(AGE_GATE_TEXT, reply_markup=kb)
        return

    tier = "Pro ✨" if STORE.is_pro(user.id) else "Free (15 сообщений/день)"
    await msg.reply_text(
        f"Привет! Рада тебя видеть. Твой тариф: {tier}.\n"
        "Напиши, как проходит твой день — я всё запомню."
    )


async def age_confirm_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    await query.answer()
    STORE.set_age_verified(query.from_user.id)
    await query.edit_message_text(
        "Отлично, добро пожаловать ✨ Напиши мне, как проходит твой день — я всё запомню."
    )


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    if STORE.is_pro(user.id):
        await msg.reply_text("Твоя Pro-подписка активна ✨ Доступны безлимитный чат и проактивные сообщения.")
    else:
        await msg.reply_text(
            f"Сейчас активен бесплатный тариф (15 сообщений/день).\nОформить Pro: {LANDING_URL}"
        )


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if user and msg:
        USER_HISTORY.pop(user.id, None)
        await msg.reply_text("Контекст текущей сессии очищен.")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not msg.text:
        return

    if not STORE.is_age_verified(user.id):
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Мне уже есть 18 лет", callback_data="age_confirm_18")]]
        )
        await msg.reply_text(AGE_GATE_TEXT, reply_markup=kb)
        return

    safe_reply = check_sfw_input(msg.text)
    if safe_reply:
        await msg.reply_text(safe_reply)
        return

    quota = STORE.check_and_consume_quota(user.id, action="chat")
    if not quota.allowed:
        await msg.reply_text(quota.reason)
        return

    try:
        reply = await generate_reply(user.id, msg.text)
    except Exception:
        logger.exception("LLM generation failed for user %s", user.id)
        reply = "Чуть задумалась и потеряла нить — повтори, пожалуйста, ещё раз?"
    await msg.reply_text(reply)


def main() -> None:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Set COMPANION_TELEGRAM_TOKEN in .env")
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("clear", clear_cmd))
    app.add_handler(CallbackQueryHandler(age_confirm_cb, pattern=r"^age_confirm_18$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    logger.info("Starting Kristina SFW Companion (18+) bot...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
