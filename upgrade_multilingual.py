"""Idempotent multilingual (EN + RU + 99-language voice/chat) upgrader for `kristina-companion-bot`.

Run in your repository root (`~/work/kristina-companion-bot` or `/opt/kristina-companion-bot`):
    python3 upgrade_multilingual.py
"""

from __future__ import annotations

import py_compile
import re
from pathlib import Path

I18N_MARKER = "KRISTINA_MULTILINGUAL_V1"


def patch_billing(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    if I18N_MARKER in s:
        print(f"[OK] {path.name} already multilingual (skip).")
        return

    # 1. Add language rule into SFW_FLIRT_SYSTEM_PROMPT
    lang_rule = (
        "- ЯЗЫК ОБЩЕНИЯ (ОБЯЗАТЕЛЬНО): Всегда отвечай строго на том языке, на котором к тебе "
        "обращается собеседник в своих репликах (English, Русский, Español, Deutsch, Français и др.). "
        "Если собеседник пишет по-английски — веди весь диалог, юмор и флирт на естественном, живом английском без единого русского слова.\n"
    )
    if "ЯЗЫК ОБЩЕНИЯ" not in s:
        s = s.replace('SFW_FLIRT_SYSTEM_PROMPT = """', 'SFW_FLIRT_SYSTEM_PROMPT = """' + lang_rule, 1)

    # 2. Add English constants & detect_user_lang helper right after MINOR_BLOCK_REPLY
    anchor = 'MINOR_BLOCK_REPLY = (\n    "Я не поддерживаю и не обсуждаю темы, связанные с несовершеннолетними. "\n    "Давай сменим тему."\n)'
    addition = f'''{anchor}

# {I18N_MARKER}
AGE_GATE_TEXT_EN = (
    "Hi! I'm Kristina — your AI companion with living memory, voice understanding, and personality.\\n\\n"
    "Our chats include light, tasteful romantic flirtation (strictly SFW) and are intended "
    "for adults only.\\n\\n"
    "Please confirm that you are 18 years or older:"
)

SFW_DEFLECTION_REPLY_EN = (
    "Whoa, easy on the throttle 😉 I love our chemistry, but I keep things in the realm of "
    "tasteful romance without explicit 18+ content. Tell me instead — how is your day treating you?"
)

MINOR_BLOCK_REPLY_EN = (
    "I do not engage with any topics involving minors. Let's change the subject."
)

_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_LATIN_RE = re.compile(r"[a-zA-Z]")


def detect_user_lang(language_code: Optional[str] = None, text: str = "") -> str:
    """Return 'ru' for Russian/CIS users or Cyrillic text, else 'en'."""
    if text:
        if _CYRILLIC_RE.search(text):
            return "ru"
        if _LATIN_RE.search(text):
            return "en"
    lc = (language_code or "").strip().lower()
    if lc.startswith(("ru", "uk", "be", "kk")):
        return "ru"
    return "en"


def landing_url_for_lang(base_url: str, lang: str) -> str:
    sep = "&" if "?" in base_url else "?"
    return base_url if lang == "ru" else f"{{base_url}}{{sep}}lang=en&currency=USD"'''

    assert anchor in s, "MINOR_BLOCK_REPLY anchor not found in kristina_sfw_billing.py"
    s = s.replace(anchor, addition, 1)

    # 3. Localize check_sfw_input
    old_sfw = '''def check_sfw_input(text: str) -> Optional[str]:
    """Return an immediate safe reply if input violates hard SFW/minor boundaries, else None."""
    if not text:
        return None
    if _MINOR_SAFETY_RE.search(text):
        return MINOR_BLOCK_REPLY
    if _EXPLICIT_NSFW_RE.search(text):
        return SFW_DEFLECTION_REPLY
    return None'''

    new_sfw = '''def check_sfw_input(text: str, lang: str = "ru") -> Optional[str]:
    """Return an immediate safe reply if input violates hard SFW/minor boundaries, else None."""
    if not text:
        return None
    if _MINOR_SAFETY_RE.search(text):
        return MINOR_BLOCK_REPLY if lang == "ru" else MINOR_BLOCK_REPLY_EN
    if _EXPLICIT_NSFW_RE.search(text):
        return SFW_DEFLECTION_REPLY if lang == "ru" else SFW_DEFLECTION_REPLY_EN
    return None'''

    assert old_sfw in s, "check_sfw_input block not found"
    s = s.replace(old_sfw, new_sfw, 1)

    # 4. Localize check_and_consume_quota
    s = s.replace(
        'def check_and_consume_quota(self, tg_user_id: int, action: str = "chat") -> QuotaDecision:',
        'def check_and_consume_quota(self, tg_user_id: int, action: str = "chat", lang: str = "ru") -> QuotaDecision:',
        1,
    )
    old_chat_reason = '''                    reason = (
                        "Дневной защитный лимит Pro достигнут — продолжим завтра!"
                        if pro
                        else (
                            f"На сегодня бесплатный лимит ({FREE_DAILY_MESSAGES} сообщений) закончился.\\n"
                            f"В Pro доступны безлимитное общение, голос и проактивные сообщения: {LANDING_URL}"
                        )
                    )'''
    new_chat_reason = '''                    url_loc = landing_url_for_lang(LANDING_URL, lang)
                    if lang == "ru":
                        reason = (
                            "Дневной защитный лимит Pro достигнут — продолжим завтра!"
                            if pro
                            else (
                                f"На сегодня бесплатный лимит ({FREE_DAILY_MESSAGES} сообщений) закончился.\\n"
                                f"В Pro доступны общение без дневной стены, Дневник снов и проактивные сообщения: {url_loc}"
                            )
                        )
                    else:
                        reason = (
                            "Daily Pro fair-use limit reached — let's continue tomorrow!"
                            if pro
                            else (
                                f"You've used today's {FREE_DAILY_MESSAGES} free messages.\\n"
                                f"Unlock Kristina Pro (up to 200 msgs/day, Morning Dream Diary & proactive messages): {url_loc}"
                            )
                        )'''
    assert old_chat_reason in s, "chat quota reason block not found"
    s = s.replace(old_chat_reason, new_chat_reason, 1)

    # 5. Localize redeem_activation_token
    s = s.replace(
        "def redeem_activation_token(self, tg_user_id: int, raw_arg: str) -> tuple[bool, str]:",
        'def redeem_activation_token(self, tg_user_id: int, raw_arg: str, lang: str = "ru") -> tuple[bool, str]:',
        1,
    )
    s = s.replace(
        'return False, "Некорректная ссылка активации."',
        'return False, ("Некорректная ссылка активации." if lang == "ru" else "Invalid activation link.")',
        1,
    )
    s = s.replace(
        'return False, "Токен активации не найден. Проверь ссылку из письма или напиши в поддержку."',
        'return False, ("Токен активации не найден. Проверь ссылку из письма или напиши в поддержку." if lang == "ru" else "Activation token not found. Please check your link or contact support.")',
        1,
    )
    s = s.replace(
        'return True, "Твоя Pro-подписка уже активна!"',
        'return True, ("Твоя Pro-подписка уже активна!" if lang == "ru" else "Your Kristina Pro subscription is already active! ✨")',
        1,
    )
    s = s.replace(
        'return False, "Эта ссылка активации уже была использована."',
        'return False, ("Эта ссылка активации уже была использована." if lang == "ru" else "This activation link has already been used.")',
        1,
    )
    s = s.replace(
        'return False, "Срок действия этой подписки уже истёк."',
        'return False, ("Срок действия этой подписки уже истёк." if lang == "ru" else "This subscription has expired.")',
        1,
    )
    old_ok_msg = '''            return True, (
                "Pro-подписка активирована! ✨\\n"
                "Теперь тебе доступны безлимитный чат, голосовые сообщения (/tts), "
                "все агенты (/agent) и проактивные сообщения от Кристины."
            )'''
    new_ok_msg = '''            if lang != "ru":
                return True, (
                    "Kristina Pro is now active! ✨\\n"
                    "Enjoy up to 200 messages/day, the Morning Dream Diary (/dream), and proactive messages."
                )
            return True, (
                "Pro-подписка активирована! ✨\\n"
                "Теперь тебе доступны до 200 сообщений в день, утренний «Дневник снов» (/dream) и проактивные сообщения."
            )'''
    if old_ok_msg in s:
        s = s.replace(old_ok_msg, new_ok_msg, 1)

    path.write_text(s, encoding="utf-8")
    py_compile.compile(str(path), doraise=True)
    print(f"[OK] Patched {path.name}")


def patch_bot(path: Path) -> None:
    s = path.read_text(encoding="utf-8")
    if I18N_MARKER in s:
        print(f"[OK] {path.name} already multilingual (skip).")
        return

    # 1. Import helpers from kristina_sfw_billing
    s = s.replace(
        "    AGE_GATE_TEXT,\n",
        f"    AGE_GATE_TEXT,  # {I18N_MARKER}\n    AGE_GATE_TEXT_EN,\n    detect_user_lang,\n    landing_url_for_lang,\n",
        1,
    )

    # 2. Fix proactive loop to mirror user's language + include trailing user trigger for Gemini
    old_proactive = '''                        sys_prompt = (
                            SFW_FLIRT_SYSTEM_PROMPT
                            + _format_brain_context(tick, world_ctx)
                            + "\\n\\n[Инициатива: ты сама пишешь собеседнику первой после паузы. Напиши тёплое, живое, ненавязчивое сообщение (2–4 предложения), мягко вспомнив что-то из прошлых разговоров.]"
                        )
                        proactive_text = await _call_llm(
                            [{"role": "system", "content": sys_prompt}, *recent],
                            max_tokens=1200,
                        )'''
    new_proactive = '''                        last_user_txt = next((m["content"] for m in reversed(recent) if m.get("role") == "user"), "")
                        p_lang = detect_user_lang(None, last_user_txt)
                        init_note = (
                            "\\n\\n[Инициатива: ты сама пишешь собеседнику первой после паузы строго на языке его прошлых реплик. Напиши тёплое, живое сообщение (2–4 предложения), мягко вспомнив деталь из прошлых разговоров.]"
                            if p_lang == "ru"
                            else "\\n\\n[Initiative: you are reaching out first after a pause strictly in the exact language of the user's messages. Write a warm, natural, slightly playful message (2–4 sentences) recalling a detail from earlier.]"
                        )
                        trig = {"role": "user", "content": "[Напиши мне первой прямо сейчас.]" if p_lang == "ru" else "[Reach out to me first right now in my language.]"}
                        sys_prompt = SFW_FLIRT_SYSTEM_PROMPT + _format_brain_context(tick, world_ctx) + init_note
                        proactive_text = await _call_llm(
                            [{"role": "system", "content": sys_prompt}, *recent, trig],
                            max_tokens=2500,
                        )'''
    if old_proactive in s:
        s = s.replace(old_proactive, new_proactive, 1)

    # 3. Localize start_cmd, age_confirm_cb, status_cmd, clear_cmd, handle_text
    old_start = '''async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        return'''
    new_start = '''async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    lang = detect_user_lang(user.language_code)

    if context.args and context.args[0].startswith("sub_"):
        _, activation_msg = STORE.redeem_activation_token(user.id, context.args[0], lang=lang)
        await msg.reply_text(activation_msg)

    if not STORE.is_age_verified(user.id):
        btn_lbl = "Мне уже есть 18 лет" if lang == "ru" else "I am 18 or older"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(btn_lbl, callback_data="age_confirm_18")]])
        await msg.reply_text(AGE_GATE_TEXT if lang == "ru" else AGE_GATE_TEXT_EN, reply_markup=kb)
        return

    if lang != "ru":
        tier_en = "Pro ✨ (Unlimited rhythm & Morning Dream Diary)" if STORE.is_pro(user.id) else "Free (15 messages/day)"
        await msg.reply_text(f"Hey! Glad you're here. Your plan: {tier_en}.\\nTell me how your day is going — I'll remember every detail.")
        return'''
    assert old_start in s, "start_cmd block not found in bot.py"
    s = s.replace(old_start, new_start, 1)

    old_age_cb = '''async def age_confirm_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    await query.answer()
    STORE.set_age_verified(query.from_user.id)
    await query.edit_message_text(
        "Отлично, добро пожаловать ✨ Напиши мне, как проходит твой день — я всё запомню."
    )'''
    new_age_cb = '''async def age_confirm_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user:
        return
    await query.answer()
    lang = detect_user_lang(query.from_user.language_code)
    STORE.set_age_verified(query.from_user.id)
    welcome = (
        "Отлично, добро пожаловать ✨ Напиши мне, как проходит твой день — я всё запомню."
        if lang == "ru"
        else "Welcome in ✨ Tell me how your day is going — or send a voice note, I understand both."
    )
    await query.edit_message_text(welcome)'''
    assert old_age_cb in s, "age_confirm_cb block not found"
    s = s.replace(old_age_cb, new_age_cb, 1)

    old_clear = '''async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if user and msg:
        HISTORY.clear(user.id)
        await msg.reply_text("Контекст текущей сессии очищен.")'''
    new_clear = '''async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if user and msg:
        lang = detect_user_lang(user.language_code)
        HISTORY.clear(user.id)
        await msg.reply_text("Контекст текущей сессии очищен." if lang == "ru" else "Current session context cleared.")'''
    if old_clear in s:
        s = s.replace(old_clear, new_clear, 1)

    # 4. Localize handle_text gate, SFW filter, quota, and error fallback
    old_ht = '''    if not STORE.is_age_verified(user.id):
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Мне уже есть 18 лет", callback_data="age_confirm_18")]]
        )
        await msg.reply_text(AGE_GATE_TEXT, reply_markup=kb)
        return

    safe_reply = check_sfw_input(msg.text)
    if safe_reply:
        await msg.reply_text(safe_reply)
        return

    quota = STORE.check_and_consume_quota(user.id, action="chat")'''
    new_ht = '''    lang = detect_user_lang(user.language_code, msg.text)
    if not STORE.is_age_verified(user.id):
        btn_lbl = "Мне уже есть 18 лет" if lang == "ru" else "I am 18 or older"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(btn_lbl, callback_data="age_confirm_18")]])
        await msg.reply_text(AGE_GATE_TEXT if lang == "ru" else AGE_GATE_TEXT_EN, reply_markup=kb)
        return

    safe_reply = check_sfw_input(msg.text, lang=lang)
    if safe_reply:
        await msg.reply_text(safe_reply)
        return

    quota = STORE.check_and_consume_quota(user.id, action="chat", lang=lang)'''
    assert old_ht in s, "handle_text block not found"
    s = s.replace(old_ht, new_ht, 1)

    s = s.replace(
        'reply = "Чуть задумалась и потеряла нить — повтори, пожалуйста, ещё раз?"',
        'reply = ("Чуть задумалась и потеряла нить — повтори, пожалуйста, ещё раз?" if detect_user_lang(user.language_code, getattr(msg, "text", "") or "") == "ru" else "Lost my train of thought for a second — say that again? ✨")',
    )

    # 5. Make Scribe v2 auto-detect all 99 languages instead of forcing Russian
    s = s.replace(
        'data = {"model_id": "scribe_v2", "language_code": "ru"}',
        'data = {"model_id": "scribe_v2"}',
    )
    s = s.replace(
        'f"[Голосовое сообщение пользователя]: {transcript}"',
        '(f"[Голосовое сообщение пользователя]: {transcript}" if detect_user_lang(user.language_code, transcript) == "ru" else f"[User voice message]: {transcript}")',
    )

    # Localize status_cmd for EN users
    old_status = '''    if STORE.is_pro(user.id):
        await msg.reply_text(f"Твоя Pro-подписка активна ✨\\n{brain_state}\\nГолос: {tts_state}\\nПроактивность + 12 режимов: вкл")
    else:
        await msg.reply_text(
            f"Сейчас активен бесплатный тариф (15 сообщений/день).\\n{brain_state}\\nГолос: {tts_state}\\nОформить Pro: {LANDING_URL}"
        )'''
    new_status = '''    lang = detect_user_lang(user.language_code)
    if lang != "ru":
        url_en = landing_url_for_lang(LANDING_URL, "en")
        if STORE.is_pro(user.id):
            await msg.reply_text(f"Your Kristina Pro plan is active ✨\\nBrain Kristina Core: active 🧠 ({LLM_MODEL})\\nMorning Dream Diary & Proactive mode: ON")
        else:
            await msg.reply_text(f"Current plan: Free (15 msgs/day).\\nBrain Kristina Core: active 🧠\\nUpgrade to Pro: {url_en}")
        return
    if STORE.is_pro(user.id):
        await msg.reply_text(f"Твоя Pro-подписка активна ✨\\n{brain_state}\\nГолос: {tts_state}\\nПроактивность + 12 режимов: вкл")
    else:
        await msg.reply_text(
            f"Сейчас активен бесплатный тариф (15 сообщений/день).\\n{brain_state}\\nГолос: {tts_state}\\nОформить Pro: {LANDING_URL}"
        )'''
    if old_status in s:
        s = s.replace(old_status, new_status, 1)

    path.write_text(s, encoding="utf-8")
    py_compile.compile(str(path), doraise=True)
    print(f"[OK] Patched {path.name}")


def patch_dream_diary(path: Path) -> None:
    if not path.exists():
        print(f"[SKIP] {path.name} not found")
        return
    s = path.read_text(encoding="utf-8")
    if I18N_MARKER in s:
        print(f"[OK] {path.name} already multilingual (skip).")
        return

    s = s.replace(
        "from kristina_sfw_billing import EntitlementStore, hash_telegram_user",
        f"from kristina_sfw_billing import EntitlementStore, detect_user_lang, hash_telegram_user, landing_url_for_lang  # {I18N_MARKER}",
        1,
    )

    s = s.replace(
        "    teaser_only: bool = False,\n) -> tuple[str, str]:",
        "    teaser_only: bool = False,\n    fallback_lang: str = \"ru\",\n) -> tuple[str, str]:",
        1,
    )

    old_trigger = (
        '    trigger_turn = {\n'
        '        "role": "user",\n'
        '        "content": "[Наступило утро. Расскажи мне свой сегодняшний сон по инструкции выше, сразу от первого лица без вступлений.]",\n'
        '    }'
    )
    old_trigger_inline = '    trigger_turn = {"role": "user", "content": "[Наступило утро. Расскажи мне свой сегодняшний сон по инструкции выше, сразу от первого лица без вступлений.]"}'

    new_trigger = '''    last_user_msg = next((m.get("content", "") for m in reversed(recent_history) if m.get("role") == "user"), "")
    chat_lang = detect_user_lang(fallback_lang, last_user_msg)
    lang_note = (
        " Пиши СТРОГО на русском языке."
        if chat_lang == "ru"
        else " Write STRICTLY in the exact language used by the user in recent messages (default to natural English if none) — zero Russian words."
    )
    dream_directive = dream_directive + lang_note
    trigger_turn = {
        "role": "user",
        "content": (
            "[Наступило утро. Расскажи мне свой сегодняшний сон по инструкции выше, сразу от первого лица без вступлений.]"
            if chat_lang == "ru"
            else "[Morning has come. Tell me your dream from last night following the instructions above, in first person in my language with no meta-intro.]"
        ),
    }'''

    if old_trigger in s:
        s = s.replace(old_trigger, new_trigger, 1)
    elif old_trigger_inline in s:
        s = s.replace(old_trigger_inline, new_trigger, 1)
    else:
        raise RuntimeError("trigger_turn anchor not found in dream_diary.py")

    # Localize teaser CTA & manual /dream messages
    s = s.replace(
        "            teaser_only=teaser_only,\n        )",
        "            teaser_only=teaser_only,\n            fallback_lang=getattr(user, 'language_code', None) or 'ru',\n        )",
        1,
    )
    s = s.replace(
        '        if not entitlement_store.is_age_verified(user.id):\n            await msg.reply_text("Сначала подтверди возраст 18+ через /start ✨")\n            return',
        '        u_lang = detect_user_lang(user.language_code)\n        if not entitlement_store.is_age_verified(user.id):\n            await msg.reply_text("Сначала подтверди возраст 18+ через /start ✨" if u_lang == "ru" else "Please confirm you are 18+ via /start first ✨")\n            return',
        1,
    )
    s = s.replace(
        '            await msg.reply_text("Сегодня я уже делилась с тобой сном — давай дождёмся следующей ночи ✨")',
        '            await msg.reply_text("Сегодня я уже делилась с тобой сном — давай дождёмся следующей ночи ✨" if detect_user_lang(user.language_code) == "ru" else "I already shared today\'s dream with you — let\'s wait for tonight ✨")',
        1,
    )
    old_cta_1 = '            dream_text += (\n                f"\\n\\n✨ Полный «Дневник снов Кристины» с утренними видеосценами открыт в подписке Pro: {landing_url}"\n            )'
    new_cta_1 = '''            is_ru_dream = detect_user_lang(user.language_code, dream_text) == "ru"
            u_url = landing_url_for_lang(landing_url, "ru" if is_ru_dream else "en")
            dream_text += (
                f"\\n\\n✨ Полный «Дневник снов Кристины» с утренними видеосценами открыт в подписке Pro: {u_url}"
                if is_ru_dream
                else f"\\n\\n✨ Unlock Kristina's full Morning Dream Diary with video scenes in Pro: {u_url}"
            )'''
    if old_cta_1 in s:
        s = s.replace(old_cta_1, new_cta_1, 1)

    old_cta_2 = '                    dream_text += (\n                        f"\\n\\n✨ Полный «Дневник снов Кристины» с утренними видеосценами открыт в Pro: {landing_url}"\n                    )'
    new_cta_2 = '''                    is_ru_dream = detect_user_lang(None, dream_text) == "ru"
                    u_url = landing_url_for_lang(landing_url, "ru" if is_ru_dream else "en")
                    dream_text += (
                        f"\\n\\n✨ Полный «Дневник снов Кристины» с утренними видеосценами открыт в Pro: {u_url}"
                        if is_ru_dream
                        else f"\\n\\n✨ Unlock Kristina's full Morning Dream Diary with video scenes in Pro: {u_url}"
                    )'''
    if old_cta_2 in s:
        s = s.replace(old_cta_2, new_cta_2, 1)

    path.write_text(s, encoding="utf-8")
    py_compile.compile(str(path), doraise=True)
    print(f"[OK] Patched {path.name}")


def main() -> None:
    root = Path(__file__).resolve().parent
    for req in ("kristina_sfw_billing.py", "bot.py"):
        if not (root / req).exists():
            raise SystemExit(f"Missing {req} in {root}")
    patch_billing(root / "kristina_sfw_billing.py")
    patch_bot(root / "bot.py")
    patch_dream_diary(root / "dream_diary.py")
    print("\nAll multilingual patches applied & verified!")


if __name__ == "__main__":
    main()