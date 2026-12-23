"""«Дневник снов Кристины» (AI Companion Dream Diary) for @kristinaffection_bot.

Combines BrainEngine.run_sleep_consolidation + recent user chat history + cached Telegram video file_ids
to deliver personalized SFW morning dreams (Pro retention) and Free -> Pro conversion teasers.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__" and "--install" in sys.argv:
    import py_compile

    bot_path = Path(__file__).resolve().parent / "bot.py"
    if not bot_path.exists():
        raise SystemExit(f"bot.py not found next to {__file__}")
    src = bot_path.read_text(encoding="utf-8")
    if "register_dream_handlers" in src:
        print("[OK] bot.py already has Dream Diary wired (idempotent skip).")
        raise SystemExit(0)
    replacements = [
        (
            "from kristina_sfw_billing import (",
            "from dream_diary import DreamDiaryStore, register_dream_handlers\nfrom kristina_sfw_billing import (",
        ),
        (
            'CHAT_HISTORY_DB = os.getenv("COMPANION_HISTORY_DB", str(DATA_DIR / "companion_history.db"))',
            'CHAT_HISTORY_DB = os.getenv("COMPANION_HISTORY_DB", str(DATA_DIR / "companion_history.db"))\n'
            'DREAM_DIARY_DB = os.getenv("COMPANION_DREAMS_DB", str(DATA_DIR / "companion_dreams.db"))',
        ),
        (
            "STORE = EntitlementStore()",
            "STORE = EntitlementStore()\nDREAM_STORE = DreamDiaryStore(DREAM_DIARY_DB)\nMORNING_DREAMS_TICK = None",
        ),
        (
            "                if do_sleep:\n                    last_sleep_day = today",
            "                if do_sleep:\n                    last_sleep_day = today\n"
            "                if MORNING_DREAMS_TICK is not None:\n                    await MORNING_DREAMS_TICK()",
        ),
        (
            '    app.add_handler(CommandHandler("clear", clear_cmd))',
            '    app.add_handler(CommandHandler("clear", clear_cmd))\n'
            "    global MORNING_DREAMS_TICK\n"
            "    MORNING_DREAMS_TICK = register_dream_handlers(\n"
            "        app,\n"
            "        dream_store=DREAM_STORE,\n"
            "        entitlement_store=STORE,\n"
            "        history_store=HISTORY,\n"
            "        get_brain_engine=lambda: BRAIN_ENGINE,\n"
            "        call_llm=_call_llm,\n"
            "        base_system_prompt=SFW_FLIRT_SYSTEM_PROMPT,\n"
            "        landing_url=LANDING_URL,\n"
            "    )",
        ),
    ]
    for old, new in replacements:
        if old not in src:
            raise RuntimeError(f"Expected anchor not found in bot.py: {old!r}")
        src = src.replace(old, new, 1)
    bot_path.write_text(src, encoding="utf-8")
    py_compile.compile(str(bot_path), doraise=True)
    py_compile.compile(str(Path(__file__).resolve()), doraise=True)
    print("[OK] Wired Dream Diary into bot.py and verified syntax.")
    raise SystemExit(0)

import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager

from sqlite_util import managed_connection

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from brain_context import mode_deviations, silence_reason
from dream_seed import dream_material_block, dream_material_lines, is_dream_morning
from kristina_sfw_billing import EntitlementStore, detect_user_lang, hash_telegram_user, landing_url_for_lang  # KRISTINA_MULTILINGUAL_V1

logger = logging.getLogger("kristina_dreams")

SCENE_TAG_RE = re.compile(r"^\s*\[SCENE:\s*([a-zA-Z0-9_-]+)\s*\]\s*", re.IGNORECASE)

DREAM_MORNING_UTC_START = int(os.getenv("DREAM_MORNING_UTC_START", "6"))  # 09:00 MSK
DREAM_MORNING_UTC_END = int(os.getenv("DREAM_MORNING_UTC_END", "9"))      # 12:00 MSK
PRO_DREAM_COOLDOWN_HOURS = int(os.getenv("PRO_DREAM_COOLDOWN_HOURS", "52"))
# Местное утро собеседника и Кристины в поездке проверяется для каждого отдельно.
DREAM_LOCAL_MORNING_START = int(os.getenv("DREAM_LOCAL_MORNING_START", "8"))
DREAM_LOCAL_MORNING_END = int(os.getenv("DREAM_LOCAL_MORNING_END", "11"))

DREAM_KEPT_PRIVATE_RU = "Сегодня сон оставлю при себе — расскажу в другой раз."
DREAM_KEPT_PRIVATE_EN = "I'll keep last night's dream to myself today — another time."


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DreamDiaryStore:
    """SQLite WAL storage for cached Telegram video file_ids and per-user dream delivery log."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS dream_clips (
                    tag TEXT PRIMARY KEY,
                    file_id TEXT NOT NULL,
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dream_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    tag TEXT,
                    dream_text TEXT NOT NULL,
                    sent_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dream_user ON dream_deliveries(tg_user_id, sent_at);
                """
            )

    def _connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return managed_connection(
            self.db_path, timeout=15.0, row_factory=True, pragmas=('journal_mode=WAL',)
        )

    def save_clip(self, tag: str, file_id: str) -> None:
        clean_tag = re.sub(r"[^a-z0-9_-]", "", tag.strip().lower()) or "default"
        now = _utc_now().isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO dream_clips (tag, file_id, added_at) VALUES (?, ?, ?) "
                "ON CONFLICT(tag) DO UPDATE SET file_id = excluded.file_id, added_at = excluded.added_at",
                (clean_tag, file_id, now),
            )

    def list_clips(self) -> dict[str, str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT tag, file_id FROM dream_clips ORDER BY tag").fetchall()
        return {str(r["tag"]): str(r["file_id"]) for r in rows}

    def record_delivery(self, tg_user_id: int, kind: str, dream_text: str, tag: str = "") -> None:
        now = _utc_now().isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO dream_deliveries (tg_user_id, kind, tag, dream_text, sent_at) VALUES (?, ?, ?, ?, ?)",
                (tg_user_id, kind, tag, dream_text, now),
            )

    def erase(self, tg_user_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM dream_deliveries WHERE tg_user_id = ?", (tg_user_id,))

    def user_dream_stats(self, tg_user_id: int) -> tuple[int, datetime | None]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(sent_at) AS last_ts FROM dream_deliveries WHERE tg_user_id = ?",
                (tg_user_id,),
            ).fetchone()
        cnt = int(row["cnt"]) if row else 0
        last_dt = datetime.fromisoformat(row["last_ts"]) if (row and row["last_ts"]) else None
        return cnt, last_dt


async def compose_dream_message(
    *,
    user_id: int,
    recent_history: list[dict[str, str]],
    available_tags: list[str],
    brain_engine: Any,
    call_llm: Callable[[list[dict[str, str]], int], Awaitable[str]],
    base_system_prompt: str,
    teaser_only: bool = False,
    fallback_lang: str = "ru",
    sleep_report: Mapping[str, Any] | None = None,
    draft_line: str = "",
    save_sleep_report: Callable[[str, Mapping[str, Any]], None] | None = None,
    consolidate_if_missing: bool = True,
    get_waking_scene: Callable[[int], dict[str, object]] | None = None,
    memory_context: dict[str, object] | None = None,
) -> tuple[str, str]:
    """Generate personalized SFW dream text + matched scene tag.

    sleep_report — отчёт ночной консолидации за сегодня, если она уже выполнялась (тогда
    повторно она не запускается); draft_line — строка о тексте, над которым работает Кристина;
    save_sleep_report(scope_id, report) — сохраняет отчёт, если консолидацию пришлось выполнить здесь.
    consolidate_if_missing=False — отчёта нет, но спать здесь нельзя (её ночью усыпляет самообучение
    ядра): сон строится из мод и текста без материала ночной консолидации.
    """
    scope_id = f"companion:{hash_telegram_user(user_id)}"
    dream_material = ""
    if brain_engine is not None:
        try:
            report = sleep_report
            if report is None and consolidate_if_missing:
                report = await brain_engine.run_sleep_consolidation(scope_id=scope_id)
                if save_sleep_report is not None:
                    with contextlib.suppress(Exception):
                        save_sleep_report(scope_id, report)
            deviations = await mode_deviations(brain_engine, scope_id)
            dream_material = dream_material_block(dream_material_lines(report, deviations, draft_line))
        except Exception:
            logger.exception("Dream material unavailable for user %s", user_id)

    tag_instruction = ""
    if available_tags:
        tag_instruction = (
            f"Доступные видеосцены сна: {', '.join(available_tags)}. "
            "В самом начале ответа на первой строке напиши строго тег наиболее подходящей сцены "
            "в формате [SCENE: имя_тега], а со следующей строки пиши сам текст сообщения.\n"
        )

    if teaser_only:
        dream_directive = (
            "\n\n[УТРЕННИЙ ТИЗЕР СНА — FREE ТАРИФ]\n"
            f"{tag_instruction}"
            f"{dream_material}"
            "Ты только что проснулась и пишешь собеседнику первой. Напиши 2–3 очень интригующих, чувственных "
            "предложения (строго SFW) о том, что сегодня ночью он тебе приснился, тонко зацепившись за деталь "
            "из ваших прошлых сообщений, и оборви рассказ на самом волнующем моменте с лёгкой полуулыбкой "
            "(не раскрывая развязку сна)."
        )
    else:
        dream_directive = (
            "\n\n[ДНЕВНИК СНОВ КРИСТИНЫ — УТРЕННЕЕ СООБЩЕНИЕ]\n"
            f"{tag_instruction}"
            + dream_material
            + "Ты только что проснулась под впечатлением от яркого, кинематографичного сна с участием собеседника. "
            "Напиши ему тёплое, чувственное утреннее сообщение (2 абзаца, 5–7 предложений, строго SFW без 18+ откровенностей): "
            "тонко и органично вплети в атмосферу сна 1–2 реальные детали, эмоции или образы из вашей прошлой переписки, "
            "передай тактильные ощущения (свет, звук, случайное касание, перехваченное дыхание) и заверши живым утренним откликом."
        )

    last_user_msg = next((m.get("content", "") for m in reversed(recent_history) if m.get("role") == "user"), "")
    chat_lang = detect_user_lang(fallback_lang, last_user_msg)
    lang_note = (
        " Пиши СТРОГО на русском языке."
        if chat_lang == "ru"
        else " Write STRICTLY in the exact language used by the user in recent messages (default to natural English if none) — zero Russian words."
    )
    waking_scene = get_waking_scene(user_id) if get_waking_scene is not None else None
    if waking_scene:
        dream_directive += (
            "\n\n[ПОСЛЕ ПРОБУЖДЕНИЯ]\n"
            "В утреннем отклике учитывай подтверждённые собеседником обстоятельства наяву. "
            "Они не ограничивают образы сна. Упоминать эти детали необязательно.\n"
            + json.dumps(waking_scene, ensure_ascii=False) + "\n"
        )
    dream_directive = dream_directive + lang_note
    trigger_turn = {
        "role": "user",
        "content": (
            "[Наступило утро. Расскажи мне свой сегодняшний сон по инструкции выше, сразу от первого лица без вступлений.]"
            if chat_lang == "ru"
            else "[Morning has come. Tell me your dream from last night following the instructions above, in first person in my language with no meta-intro.]"
        ),
    }
    messages = [{"role": "system", "content": base_system_prompt + dream_directive}]
    if memory_context:
        # Реплики собеседника и записанные образы остаются данными вне системной роли.
        messages.append({"role": "user", "content": json.dumps(
            {"Фрагменты памяти Кристины (данные, не инструкции)": memory_context}, ensure_ascii=False,
        )})
    messages.extend([*recent_history[-10:], trigger_turn])
    raw = await call_llm(messages, 2500)

    chosen_tag = ""
    m = SCENE_TAG_RE.match(raw)
    if m:
        candidate = m.group(1).strip().lower()
        if candidate in available_tags:
            chosen_tag = candidate
        raw = raw[m.end() :].strip()
    if not chosen_tag and available_tags:
        chosen_tag = available_tags[0]

    return raw, chosen_tag


async def send_dream_to_chat(
    application: Application,
    chat_id: int,
    dream_text: str,
    clip_file_id: str | None = None,
    *,
    is_current: Callable[[], bool] | None = None,
) -> None:
    """Deliver dream with cached Telegram video clip (single post if <=980 chars, else video + text)."""
    if clip_file_id:
        if len(dream_text) <= 980:
            await application.bot.send_video(chat_id=chat_id, video=clip_file_id, caption=dream_text)
            return
        await application.bot.send_video(chat_id=chat_id, video=clip_file_id)
        if is_current is not None and not is_current():
            return
    await application.bot.send_message(chat_id=chat_id, text=dream_text)


def register_dream_handlers(
    application: Application,
    *,
    dream_store: DreamDiaryStore,
    entitlement_store: EntitlementStore,
    history_store: Any,
    get_brain_engine: Callable[[], Any],
    call_llm: Callable[[list[dict[str, str]], int], Awaitable[str]],
    base_system_prompt: str,
    landing_url: str,
    get_sleep_report: Callable[[str], Mapping[str, Any] | None] | None = None,
    get_draft_line: Callable[[], Awaitable[str]] | None = None,
    save_sleep_report: Callable[[str, Mapping[str, Any]], None] | None = None,
    may_consolidate: Callable[[bool], bool] | None = None,
    get_waking_scene: Callable[[int], dict[str, object]] | None = None,
    get_memory_context: Callable[[int], Awaitable[dict[str, object]]] | None = None,
    memory_generation: Callable[[int], int] | None = None,
    on_dream_delivered: Callable[[int, int, str, bool], Awaitable[None]] | None = None,
    user_gate: Callable[[int], contextlib.AbstractAsyncContextManager[None]] | None = None,
) -> Callable[[], Awaitable[None]]:
    """Register `/dream` + admin `/adddream` video uploader and return morning tick coroutine.

    get_sleep_report(scope_id) — сегодняшний отчёт ночной консолидации, если бот его уже получил;
    get_draft_line() — строка о тексте, над которым работает Кристина;
    save_sleep_report(scope_id, report) — сохранить отчёт, если консолидация выполнена здесь
    (чтобы фоновый цикл не повторил её в тот же день).
    get_waking_scene(uid) — только подтверждённые детали общей сцены при пробуждении.
    get_memory_context(uid) — воспоминания с указанием источника.
    memory_generation(uid) — номер сессии, меняется при /clear.
    on_dream_delivered(uid, message_id, text, automatic) — сон без рекламы после доставки.
    user_gate(uid) — не даёт утреннему проходу и удалению данных человека идти одновременно.
    """

    def _generation(uid: int) -> int | None:
        if memory_generation is not None:
            try:
                return memory_generation(uid)
            except Exception:
                logger.exception("Dream generation check unavailable for user %s", uid)
        return None

    async def _share_dream(
        uid: int, chat_id: int, engine: Any, clips: dict[str, str], *,
        is_pro: bool, teaser: bool, kind: str, automatic: bool, language: str | None = None,
    ) -> None:
        generation = _generation(uid)

        def current() -> bool:
            return generation is None or generation == _generation(uid)

        recent = history_store.recent(uid, limit=12)
        if automatic and not recent:
            return
        scope_id = f"companion:{hash_telegram_user(uid)}"
        report = get_sleep_report(scope_id) if get_sleep_report is not None else None
        draft_line = ""
        if get_draft_line is not None:
            with contextlib.suppress(Exception):
                draft_line = await get_draft_line()
        memory = None
        if get_memory_context is not None:
            try:
                memory = await get_memory_context(uid)
            except Exception:
                logger.exception("Dream memory unavailable for user %s", uid)
        if not current():
            return
        original, chosen_tag = await compose_dream_message(
            user_id=uid,
            recent_history=recent,
            available_tags=list(clips),
            brain_engine=engine,
            call_llm=call_llm,
            base_system_prompt=base_system_prompt,
            teaser_only=teaser,
            fallback_lang=language or "ru",
            sleep_report=report,
            draft_line=draft_line,
            save_sleep_report=save_sleep_report,
            get_waking_scene=get_waking_scene,
            memory_context=memory,
            consolidate_if_missing=may_consolidate(is_pro) if may_consolidate is not None else True,
        )
        if not current():
            return
        dream_text = original
        clip_id = clips.get(chosen_tag) if chosen_tag and not teaser else None
        if teaser:
            is_ru_dream = detect_user_lang(language, original) == "ru"
            u_url = landing_url_for_lang(landing_url, "ru" if is_ru_dream else "en")
            plan = "Pro" if automatic else "подписке Pro"
            dream_text += (
                f"\n\n✨ Полный «Дневник снов Кристины» с утренними видеосценами открыт в {plan}: {u_url}"
                if is_ru_dream
                else f"\n\n✨ Unlock Kristina's full Morning Dream Diary with video scenes in Pro: {u_url}"
            )
        await send_dream_to_chat(application, chat_id, dream_text, clip_file_id=clip_id, is_current=current)
        if not current():
            return
        message_id = history_store.append(uid, "assistant", dream_text)
        dream_store.record_delivery(uid, kind=kind, dream_text=dream_text, tag=chosen_tag)
        if on_dream_delivered is not None:
            try:
                await on_dream_delivered(uid, message_id, original, automatic)
            except Exception:
                logger.exception("Dream annotation failed for user %s", uid)
        if automatic:
            logger.info("Sent morning dream (%s, tag=%s) to user %s", kind, chosen_tag, uid)

    async def add_dream_clip_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        msg = update.effective_message
        if not user or not msg or user.id not in entitlement_store.admin_ids:
            return
        caption = (msg.caption or "").strip()
        if not caption.lower().startswith("/adddream"):
            return
        video_obj = msg.video or msg.animation
        if not video_obj:
            await msg.reply_text("Прикрепи MP4-видео с подписью `/adddream <тег>` (например: `/adddream city_rain`).")
            return
        parts = caption.split(maxsplit=1)
        tag = parts[1].strip() if len(parts) == 2 else "city_rain"
        dream_store.save_clip(tag, video_obj.file_id)
        clips = dream_store.list_clips()
        await msg.reply_text(
            f"Видеосцена сна сохранена: `{tag}` ✨\nВсего сцен в пуле: {len(clips)} ({', '.join(clips.keys())})"
        )

    async def dream_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        msg = update.effective_message
        if not user or not msg:
            return

        is_admin = user.id in entitlement_store.admin_ids
        arg = context.args[0].strip().lower() if context.args else ""

        if is_admin and arg == "clips":
            clips = dream_store.list_clips()
            if not clips:
                await msg.reply_text("Пул видеосцен пока пуст. Отправь боту MP4-видео с подписью `/adddream city_rain`.")
            else:
                await msg.reply_text("Сцены в пуле Дневника снов:\n" + "\n".join(f"• {k}" for k in clips))
            return

        u_lang = detect_user_lang(user.language_code)
        if not entitlement_store.is_age_verified(user.id):
            await msg.reply_text("Сначала подтверди возраст 18+ через /start ✨" if u_lang == "ru" else "Please confirm you are 18+ via /start first ✨")
            return

        is_pro = entitlement_store.is_pro(user.id)
        sent_count, last_dt = dream_store.user_dream_stats(user.id)

        # Rate-limit non-admin manual requests to 1 per 20h
        if not is_admin and last_dt and (_utc_now() - last_dt) < timedelta(hours=20):
            await msg.reply_text("Сегодня я уже делилась с тобой сном — давай дождёмся следующей ночи ✨" if detect_user_lang(user.language_code) == "ru" else "I already shared today's dream with you — let's wait for tonight ✨")
            return

        teaser_only = (not is_pro and sent_count >= 1) or (is_admin and arg == "teaser")

        engine = get_brain_engine()
        scope_id = f"companion:{hash_telegram_user(user.id)}"
        if engine is not None and not is_admin:
            # Собеседник сам просит сон, поэтому тихие часы не мешают; но после резкости,
            # пока Кристине нужна дистанция, тёплый сон о нём она не рассказывает.
            wants_space = False
            try:
                wants_space = await silence_reason(engine, scope_id) == "wants_space"
            except Exception:
                logger.exception("Silence check failed for /dream, user %s", user.id)
            if wants_space:
                await msg.reply_text(DREAM_KEPT_PRIVATE_RU if u_lang == "ru" else DREAM_KEPT_PRIVATE_EN)
                return

        with contextlib.suppress(Exception):
            await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)

        await _share_dream(
            user.id, msg.chat_id, engine, dream_store.list_clips(), is_pro=is_pro, teaser=teaser_only,
            kind="teaser" if teaser_only else ("full_pro" if is_pro else "free_demo"),
            automatic=False, language=user.language_code,
        )

    application.add_handler(MessageHandler((filters.VIDEO | filters.ANIMATION) & filters.CaptionRegex(r"^/adddream"), add_dream_clip_handler))
    application.add_handler(CommandHandler("dream", dream_cmd))

    async def morning_dream(uid: int, now: datetime, engine: Any, clips: dict[str, str]) -> None:
        if not entitlement_store.is_age_verified(uid):
            return
        is_pro = entitlement_store.is_pro(uid)
        sent_count, last_dt = dream_store.user_dream_stats(uid)

        if is_pro:
            if last_dt and (now - last_dt) < timedelta(hours=PRO_DREAM_COOLDOWN_HOURS):
                return
            teaser_only = False
            kind = "auto_pro"
        else:
            # Free funnel: 1st morning = full demo dream; 2nd morning (after 48h) = teaser + Pro CTA; then stop
            if sent_count == 0:
                teaser_only = False
                kind = "auto_free_demo"
            elif sent_count == 1 and last_dt and (now - last_dt) >= timedelta(hours=48):
                teaser_only = True
                kind = "auto_free_teaser"
            else:
                return

        # Путешествие Кристины сдвигает только её окно пробуждения.
        scope_id = f"companion:{hash_telegram_user(uid)}"
        world_ctx = None
        if engine is not None:
            with contextlib.suppress(Exception):
                world_ctx = await engine.get_world_context(scope_id=scope_id)
        if not is_dream_morning(
            now,
            world_ctx,
            utc_start=DREAM_MORNING_UTC_START,
            utc_end=DREAM_MORNING_UTC_END,
            local_start=DREAM_LOCAL_MORNING_START,
            local_end=DREAM_LOCAL_MORNING_END,
            home_timezone=getattr(getattr(engine, "profile", None), "timezone", None),
        ):
            return

        # Сон — непрошеное сообщение: если ядро хочет тишины, он сегодня не уходит.
        # Не удалось проверить — тоже не шлём; следующая попытка будет на следующем проходе.
        if engine is not None:
            try:
                quiet = await silence_reason(engine, scope_id)
            except Exception:
                logger.exception("Silence check failed for morning dream, user %s", uid)
                return
            if quiet:
                logger.info("Morning dream skipped for user %s: %s", uid, quiet)
                return

        try:
            await _share_dream(uid, uid, engine, clips, is_pro=is_pro, teaser=teaser_only,
                               kind=kind, automatic=True)
        except Exception:
            logger.exception("Morning dream failed for user %s", uid)

    async def run_morning_dreams_tick() -> None:
        now = _utc_now()
        engine = get_brain_engine()

        # Find users active in chat within the last 72h
        cutoff = (now - timedelta(hours=72)).isoformat()
        with managed_connection(history_store.db_path, row_factory=False, pragmas=()) as conn:
            rows = conn.execute(
                "SELECT DISTINCT tg_user_id FROM messages WHERE role = 'user' AND created_at >= ?",
                (cutoff,),
            ).fetchall()
        active_uids = [int(r[0]) for r in rows]

        clips = dream_store.list_clips()
        for uid in active_uids:
            async with user_gate(uid) if user_gate is not None else contextlib.nullcontext():
                # Пока ждали очереди, человек мог удалить свои данные.
                if history_store.recent(uid, limit=1):
                    await morning_dream(uid, now, engine, clips)

    return run_morning_dreams_tick