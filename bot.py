"""Kristina Affection — Telegram, Brain Core, дневник снов и доставка ответов."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from dataclasses import is_dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo
from contextlib import AbstractContextManager

import httpx
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, NetworkError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from kristina_brain import (
    AI_COMPANION_PACK,
    HTTPXChatCompletionsProvider,
    PersonaProfile,
)
from brain_backend import CloudBrain, LocalBrain, create_brain, erase_unused_local_state
from brain_context import (
    axis_baseline,
    claim_proactive_slot,
    describe_state,
    format_brain_context,
    proactive_intention,
    proactive_intention_note,
    silence_reason,
    snapshot_for_prompt,
)
from companion_appraisal import Counterpart
from companion_memory import MemoryBridge, cues
from daily_marks import DRAFT_KEY, DailyMarks, previous_day, sleep_key, utc_day
from data_erasure import UserGates, register_erasure_handlers
from dream_diary import DreamDiaryStore, register_dream_handlers
from long_memory import (
    LongMemory,
    LongMemoryStore,
    apply_scene_updates,
    event_lines,
    event_phase,
    has_date_cue,
    upcoming_events,
)
from memory_records import RecordMemoryStore
from sqlite_util import managed_connection
from reply_behavior import Episode, ExperienceLog, Receipt, reply_messages
from reply_pacing import DeliveryQueue, paced_delay_seconds, type_for
from voice_intonation import build_spoken_text, slow_down_audio, spoken_text, voice_tag_for
from kristina_life import (
    advance_draft,
    current_draft_line,
    ensure_seed_draft,
    feel_draft_day,
    intention_line,
    life_block,
    load_people,
    recent_people_stories,
    load_biography,
    think_over_intention,
)
from kristina_sfw_billing import (
    AGE_GATE_TEXT,  # KRISTINA_MULTILINGUAL_V1
    AGE_GATE_TEXT_EN,
    detect_user_lang,
    landing_url_for_lang,
    LANDING_URL,
    SFW_FLIRT_SYSTEM_PROMPT,
    EntitlementStore,
    check_sfw_input,
    hash_telegram_user,
)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("kristina_companion")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

TELEGRAM_TOKEN = os.getenv("COMPANION_TELEGRAM_TOKEN", "")
LLM_API_URL = os.getenv("LLM_API_URL", "https://openrouter.ai/api/v1/chat/completions")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "google/gemini-3.8-flash")
APPRAISAL_LLM_MODEL = os.getenv("APPRAISAL_LLM_MODEL", "openai/gpt-4o-mini")
HISTORY_MAX_TURNS = int(os.getenv("HISTORY_MAX_TURNS", "20"))
BRAIN_STATE_DB = os.getenv("COMPANION_BRAIN_DB", str(DATA_DIR / "companion_brain_state.db"))
# Наблюдения о контакте и ночной сон ядра. Ответ собеседника, его скорость и тон, а также
# молчание наградой или штрафом не являются: ядро их только отмечает. Ночью ядро само усыпляет
# её и готовит сновидения (один сон за ночь; дневник снов берёт его отчёт). 1 — включено.
ADAPTIVE_LEARNING = os.getenv("COMPANION_ADAPTIVE_LEARNING", "0").strip().lower() in ("1", "true", "yes", "on")
MEMORY_NEURONS = os.getenv("COMPANION_MEMORY_NEURONS", "1").strip().lower() in ("1", "true", "yes", "on")
MEMORY_ROUTING = os.getenv("COMPANION_MEMORY_ROUTING", "1").strip().lower() in ("1", "true", "yes", "on")
MEMORY_COORDINATOR = os.getenv("COMPANION_MEMORY_COORDINATOR", "0").strip() == "1"
MEMORY_REAPPRAISAL = os.getenv("COMPANION_MEMORY_REAPPRAISAL", "0").strip() == "1"
MEMORY_REFLECTION = os.getenv("COMPANION_MEMORY_REFLECTION", "0").strip() == "1"
MEMORY_REVISIT = os.getenv("COMPANION_MEMORY_REVISIT", "0").strip() == "1"
MEMORY_DESIRE = os.getenv("COMPANION_MEMORY_DESIRE", "0").strip() == "1"
MEMORY_PRIORITY = os.getenv("COMPANION_MEMORY_PRIORITY", "0").strip() == "1"
MEMORY_CRITERIA = os.getenv("COMPANION_MEMORY_CRITERIA", "0").strip() == "1"
MEMORY_PAUSE = os.getenv("COMPANION_MEMORY_PAUSE", "0").strip() == "1"
MEMORY_TIMING = os.getenv("COMPANION_MEMORY_TIMING", "0").strip() == "1"
MEMORY_HABIT = os.getenv("COMPANION_MEMORY_HABIT", "0").strip() == "1"
MEMORY_PREFERENCE = os.getenv("COMPANION_MEMORY_PREFERENCE", "0").strip() == "1"
MEMORY_VALUES = os.getenv("COMPANION_MEMORY_VALUES", "0").strip() == "1"
OPENING_RECALL = MEMORY_NEURONS and os.getenv("COMPANION_OPENING_RECALL", "0").strip() == "1"
# Ночью Кристина сама решает, меняют ли разговоры её мнения (night_opinions.py).
# Пусто — выключено; номера Telegram через запятую — только для них; all — для всех.
NIGHT_OPINIONS = os.getenv("COMPANION_NIGHT_OPINIONS", "")
OPINION_LLM_MODEL = os.getenv("COMPANION_OPINION_LLM_MODEL", "") or LLM_MODEL
SCENE_CLOCK = os.getenv("COMPANION_SCENE_CLOCK", "1").strip().lower() in ("1", "true", "yes", "on")
CHAT_HISTORY_DB = os.getenv("COMPANION_HISTORY_DB", str(DATA_DIR / "companion_history.db"))
DREAM_DIARY_DB = os.getenv("COMPANION_DREAMS_DB", str(DATA_DIR / "companion_dreams.db"))
TTS_FEATURE_ENABLED = os.getenv("TTS_FEATURE_ENABLED", "0") == "1"
TTS_VOICE = os.getenv("COMPANION_TTS_VOICE", "ru-RU-SvetlanaNeural")
# Темп озвучки: <1.0 — медленнее (ffmpeg atempo, высота голоса не меняется).
try:
    TTS_TEMPO = min(max(float(os.getenv("TTS_TEMPO", "1.0")), 0.5), 2.0)
except ValueError:
    TTS_TEMPO = 1.0
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "EXAVITQu4vr4xnSDxMaL")
ELEVENLABS_MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID", "eleven_v3")
ELEVENLABS_BASE_URL = os.getenv("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io").rstrip("/")
PROACTIVE_INTERVAL_SECONDS = int(os.getenv("PROACTIVE_INTERVAL_SECONDS", "1800"))
# Сколько часов собеседник должен молчать, прежде чем Кристина может написать первой.
PROACTIVE_MIN_SILENCE_HOURS = float(os.getenv("PROACTIVE_MIN_SILENCE_HOURS", "3"))
# Доля паузы перед ответом, которую считает ядро (ResponsePacingEngine): 1.0 — как в ядре, 0 — без паузы.
REPLY_PACING_SCALE = float(os.getenv("REPLY_PACING_SCALE", "0.3"))
# Биография Кристины: текстовый файл, который можно править без изменения кода.
BIOGRAPHY_PATH = os.getenv("KRISTINA_BIOGRAPHY_PATH", str(BASE_DIR / "kristina_biography.md"))
# Люди в её жизни: текстовый файл, строки вида «- Имя — кто это и какой он».
PEOPLE_PATH = os.getenv("KRISTINA_PEOPLE_PATH", str(BASE_DIR / "kristina_people.md"))
# Раз в сутки продвигать её текст «в работе» одним LLM-вызовом (1 — да, 0 — оставить как есть).
LIFE_AUTOUPDATE = os.getenv("KRISTINA_LIFE_AUTOUPDATE", "1") == "1"
# Через сколько новых сообщений обновлять память о собеседнике (0 — выключить долгую память).
MEMORY_REFRESH_EVERY = int(os.getenv("MEMORY_REFRESH_EVERY", "20"))
# Память отдельными записями с датой, источником и статусом (memory_records.py).
MEMORY_RETRY_SECONDS = 300
# Записи памяти: на больших пакетах модель пропускает большую часть сказанного, поэтому читаем понемногу.
MEMORY_RECORD_BATCH, MEMORY_RECORD_BATCHES = 20, 5
MEMORY_RECORDS = os.getenv("COMPANION_MEMORY_RECORDS", "0").strip() == "1"
# Если в реплике прозвучала дата, память обновляется сразу, но не чаще раза в столько минут.
MEMORY_DATE_REFRESH_MINUTES = int(os.getenv("MEMORY_DATE_REFRESH_MINUTES", "15"))
# В день важного события собеседника Кристина может написать первой в эти часы по его времени.
EVENT_REMINDER_FROM_HOUR = int(os.getenv("EVENT_REMINDER_FROM_HOUR", "10"))
EVENT_REMINDER_TO_HOUR = int(os.getenv("EVENT_REMINDER_TO_HOUR", "21"))

from channel_dreams import CHANNEL_PERSONA, ChannelDreamPoster
from channel_promo import OncePerDay, channel_button, limit_nudge_text
from stars_billing import (
    SCENE_OPENERS,
    attach_to_entitlement_store,
    build_welcome_scene_view,
    create_service_from_env,
    register_ptb_handlers,
)
import night_opinions
from start_sources import SourceLog, format_report

STORE = EntitlementStore()
STARS_SERVICE = create_service_from_env()
attach_to_entitlement_store(STORE, STARS_SERVICE)
DREAM_STORE = DreamDiaryStore(DREAM_DIARY_DB)
MORNING_DREAMS_TICK = None
CHANNEL_NUDGE_GATE = OncePerDay()
# Мозг Кристины: встроенный движок или облако BrainEngine (COMPANION_BRAIN_BACKEND, ADR-0005).
BRAIN: LocalBrain | CloudBrain | None = None
PROACTIVE_TASK: asyncio.Task[None] | None = None
DELIVERY = DeliveryQueue()
BIOGRAPHY = load_biography(BIOGRAPHY_PATH)
PEOPLE, PEOPLE_NAMES = load_people(PEOPLE_PATH)
OPINION_LLM: Any = None
APPRAISAL_LLM: Any = None  # провайдер модели оценки; им же обновляется память о собеседнике
USER_GATES = UserGates()
# Сколько команда удаления ждёт ответ в пути и фоновый проход, прежде чем попросить повторить.
ERASE_WAIT_SECONDS = 60.0
_MEMORY_BUSY: set[int] = set()
_MEMORY_DATE_REFRESHED: dict[int, float] = {}
_MEMORY_FAILED: dict[int, tuple[int, float]] = {}  # подряд неудач и когда была последняя


class PersistentChatHistory:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.experience = ExperienceLog(db_path)
        self.neurons = MemoryBridge(
            db_path, opening_recall=OPENING_RECALL,
            coordinated=MEMORY_COORDINATOR and MEMORY_NEURONS and MEMORY_ROUTING,
        )
        self._lock = threading.Lock()
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_msg_user ON messages(tg_user_id, id);
                CREATE TABLE IF NOT EXISTS user_prefs (
                    tg_user_id INTEGER PRIMARY KEY,
                    tts_enabled INTEGER NOT NULL DEFAULT 0
                );
                """
            )

    def _connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return managed_connection(
            self.db_path, timeout=15.0, row_factory=True, pragmas=('journal_mode=WAL',)
        )

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    def append(self, tg_user_id: int, role: str, content: str) -> int:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO messages (tg_user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (tg_user_id, role, content, self._timestamp()),
            )
            return int(cursor.lastrowid)

    def latest_id(self, tg_user_id: int) -> int:
        with self._lock, self._connect() as conn:
            return conn.execute("SELECT MAX(id) FROM messages WHERE tg_user_id=?", (tg_user_id,)).fetchone()[0] or 0

    def delivered(self, user_id: int, content: str, receipt: Receipt) -> int | None:
        # Отложенная доставка после /clear не должна восстановить прошлый разговор.
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO messages (tg_user_id, role, content, created_at)
                   SELECT tg_user_id, 'assistant', ?, ? FROM messages WHERE tg_user_id=? AND id=?""",
                (content, self._timestamp(), user_id, receipt.incoming_id),
            )
            if not cursor.rowcount:
                return None
            message_id = int(cursor.lastrowid)
            self.experience.delivered(conn, user_id, message_id, receipt.focus)
            if self.neurons.opening_recall and receipt.update_id is not None:
                # Only a direct reply actually sent to this user, including a scene starter.
                try:
                    self.neurons.note_opening(conn, user_id, message_id, receipt.incoming_id,
                                              receipt.update_id, receipt.synthetic)
                except sqlite3.Error as exc:
                    logger.warning("Opening reference unavailable (%s)", type(exc).__name__)
            return message_id

    def recent(self, tg_user_id: int, limit: int = HISTORY_MAX_TURNS) -> list[dict[str, str]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """SELECT m.role,
                       CASE WHEN r.kind='dream' THEN '[Сон Кристины] ' || substr(m.content,r.start,r.size)
                            ELSE m.content END AS content
                   FROM messages m LEFT JOIN memory_refs r ON r.message_id=m.id AND r.user_id=m.tg_user_id
                   WHERE m.tg_user_id=? ORDER BY m.id DESC LIMIT ?""",
                (tg_user_id, limit),
            ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def since(self, tg_user_id: int, after_id: int, limit: int = 80) -> list[tuple[int, str, str, str]]:
        """Сообщения с id больше after_id, от старых к новым: (id, role, content, created_at ISO)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """SELECT m.id, CASE WHEN r.kind='dream' THEN 'dream' ELSE m.role END AS role,
                       CASE WHEN r.kind='dream' THEN substr(m.content,r.start,r.size)
                            ELSE m.content END AS content, m.created_at FROM messages m
                   LEFT JOIN memory_refs r ON r.message_id=m.id AND r.user_id=m.tg_user_id
                   WHERE m.tg_user_id=? AND m.id>? ORDER BY m.id ASC LIMIT ?""",
                (tg_user_id, after_id, limit),
            ).fetchall()
        return [(int(r["id"]), str(r["role"]), str(r["content"]), str(r["created_at"])) for r in rows]

    def scene_snapshot(self, tg_user_id: int, memory: LongMemory) -> LongMemory:
        """Применить уточнения после свёртки, даже если она отстала на несколько пакетов."""
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "SELECT id, role, content FROM messages WHERE tg_user_id = ? AND id > ? "
                "AND role = 'user' ORDER BY id",
                (tg_user_id, memory.covered_message_id),
            )
            while rows := cursor.fetchmany(80):
                memory = apply_scene_updates(memory, rows)
        return memory

    def hours_since_last_user_message(self, tg_user_id: int) -> float | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(created_at) AS last_ts FROM messages WHERE tg_user_id = ? AND role = 'user'",
                (tg_user_id,),
            ).fetchone()
        if not row or not row["last_ts"]:
            return None
        last_dt = datetime.fromisoformat(row["last_ts"])
        return max(0.0, (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600.0)

    def clear(self, tg_user_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM messages WHERE tg_user_id = ?", (tg_user_id,))
            self.experience.clear(conn, tg_user_id)
            self.neurons.clear(conn, tg_user_id)

    def erase(self, tg_user_id: int) -> None:
        """clear() плюс настройки человека."""
        self.clear(tg_user_id)
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM user_prefs WHERE tg_user_id = ?", (tg_user_id,))

    def is_tts_enabled(self, tg_user_id: int) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT tts_enabled FROM user_prefs WHERE tg_user_id = ?", (tg_user_id,)).fetchone()
            return bool(row and row["tts_enabled"] == 1)

    def set_tts_enabled(self, tg_user_id: int, enabled: bool) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO user_prefs (tg_user_id, tts_enabled) VALUES (?, ?) "
                "ON CONFLICT(tg_user_id) DO UPDATE SET tts_enabled = excluded.tts_enabled",
                (tg_user_id, 1 if enabled else 0),
            )


HISTORY = PersistentChatHistory(CHAT_HISTORY_DB)
MEMORY = RecordMemoryStore(CHAT_HISTORY_DB) if MEMORY_RECORDS else LongMemoryStore(CHAT_HISTORY_DB)
if isinstance(MEMORY, RecordMemoryStore):
    HISTORY.neurons.stale_note = MEMORY.stale_note
OPINIONS = night_opinions.OpinionStore(CHAT_HISTORY_DB, enabled=bool(NIGHT_OPINIONS.strip()))
# Что уже сделано за сутки (текст Кристины, ночная консолидация) — переживает перезапуск.
MARKS = DailyMarks(CHAT_HISTORY_DB)
SOURCES = SourceLog(CHAT_HISTORY_DB)
CHANNEL_DREAMS = ChannelDreamPoster(MARKS)


def _derive_base_url(completions_url: str) -> str:
    url = completions_url.rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if url.endswith(suffix):
            return url[: -len(suffix)]
    return url


def _build_companion_profile() -> PersonaProfile:
    coordinated = MEMORY_COORDINATOR and MEMORY_NEURONS and MEMORY_ROUTING
    reappraisal = coordinated and MEMORY_REAPPRAISAL
    reflection = reappraisal and MEMORY_REFLECTION
    revisit = reflection and MEMORY_REVISIT
    desire = revisit and MEMORY_DESIRE
    priority = desire and MEMORY_PRIORITY
    criteria = priority and MEMORY_CRITERIA
    pause = criteria and MEMORY_PAUSE
    timing = pause and MEMORY_TIMING
    habit = timing and MEMORY_HABIT
    preference = habit and MEMORY_PREFERENCE
    if isinstance(AI_COMPANION_PACK, PersonaProfile) and is_dataclass(AI_COMPANION_PACK):
        return replace(
            AI_COMPANION_PACK,
            persona_id="kristina_affection",
            display_name="Кристина",
            persona_system_prompt=SFW_FLIRT_SYSTEM_PROMPT,
            proactive_threshold=float(os.getenv("KRISTINA_PROACTIVE_THRESHOLD", "0.48")),
            enable_slow_modes_in_decisions=True,
            language="ru",  # ядро 1.10+: строки состояния для LLM — по-русски
            adaptive_learning=ADAPTIVE_LEARNING,
            memory_neurons=MEMORY_NEURONS,
            memory_routing=MEMORY_NEURONS and MEMORY_ROUTING,
            memory_coordinator=coordinated,
            memory_reappraisal=reappraisal,
            memory_reflection=reflection,
            memory_revisit=revisit,
            memory_desire=desire,
            memory_priority=priority,
            memory_criteria=criteria,
            memory_pause=pause,
            memory_timing=timing,
            memory_habit=habit,
            memory_preference=preference,
            memory_values=preference and MEMORY_VALUES,
            scene_clock=MEMORY_NEURONS and SCENE_CLOCK,
        )
    return PersonaProfile(
        persona_id="kristina_affection",
        display_name="Кристина",
        persona_system_prompt=SFW_FLIRT_SYSTEM_PROMPT,
        enable_slow_modes_in_decisions=True,
        language="ru",
        adaptive_learning=ADAPTIVE_LEARNING,
        memory_neurons=MEMORY_NEURONS,
        memory_routing=MEMORY_NEURONS and MEMORY_ROUTING,
        memory_coordinator=coordinated,
        memory_reappraisal=reappraisal,
        memory_reflection=reflection,
        memory_revisit=revisit,
        memory_desire=desire,
        memory_priority=priority,
        memory_criteria=criteria,
        memory_pause=pause,
        memory_timing=timing,
        memory_habit=habit,
        memory_preference=preference,
        memory_values=preference and MEMORY_VALUES,
        scene_clock=MEMORY_NEURONS and SCENE_CLOCK,
    )


def _format_brain_context(
    ingest_res: dict[str, Any] | None,
    world_ctx: dict[str, Any] | None,
    counterpart: Counterpart | None = None,
    extra_lines: tuple[str, ...] = (),
    *,
    user_id: int,
) -> str:
    """Блок состояния для system prompt; логика и тесты — в brain_context.py."""
    tracked = ()
    with contextlib.suppress(sqlite3.Error):
        tracked = HISTORY.experience.tracked(user_id)
    return format_brain_context(
        ingest_res,
        world_ctx,
        baseline=axis_baseline(BRAIN),
        counterpart_affect=counterpart.affect if counterpart else "",
        counterpart_need=counterpart.need if counterpart else "",
        extra_lines=extra_lines,
        tracked=tracked,
    )


def _user_now(world_ctx: dict[str, Any] | None) -> datetime:
    """Текущее время у собеседника: по его часовому поясу, если ядро его знает, иначе по UTC."""
    local_iso = world_ctx.get("counterparty_local_iso") if isinstance(world_ctx, dict) else None
    if isinstance(local_iso, str) and local_iso:
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(local_iso)
    return BRAIN.now() if BRAIN is not None else datetime.now(timezone.utc)


def _user_today(world_ctx: dict[str, Any] | None) -> date:
    """Сегодняшняя дата у собеседника."""
    return _user_now(world_ctx).date()


async def _kristina_life() -> str:
    """Биография, текст в работе, исход её дня и истории близких: только жизнь Кристины."""
    draft_line = ""
    if BRAIN is not None:
        try:
            draft_line = await current_draft_line(BRAIN)
        except Exception:
            logger.exception("Reading Kristina's current draft failed")
    draft_day = MARKS.payload(DRAFT_KEY, utc_day())
    people_history: list[dict[str, str]] = []
    if BRAIN is not None and PEOPLE:
        with contextlib.suppress(Exception):
            people_history = await recent_people_stories(BRAIN)
    return life_block(BIOGRAPHY, draft_line, draft_day, PEOPLE, people_history)


async def _persona_prompt(
    user_id: int, today: date | None = None, *, memory: LongMemory | None = None, about: str = "",
) -> str:
    """Персона + биография и текст в работе + память о собеседнике (без блока состояния)."""
    life = await _kristina_life()
    stored = memory if memory is not None else MEMORY.get(user_id)
    live = HISTORY.scene_snapshot(user_id, stored)
    return SFW_FLIRT_SYSTEM_PROMPT + life + MEMORY.block(live, today, about) + _opinions_block(user_id)


def _opinions_block(user_id: int) -> str:
    if not night_opinions.enabled_for(NIGHT_OPINIONS, user_id):
        return ""
    try:
        return night_opinions.opinions_block(OPINIONS.get(user_id)[0])
    except (sqlite3.Error, ValueError, KeyError):
        logger.exception("Reading opinions failed")
        return ""


async def _reflect_once_tonight(user_id: int, scope_id: str) -> None:
    """Не чаще раза за ночь Кристины и только когда разговор затих. При сбое — повтор на следующем проходе."""
    if BRAIN is None or OPINION_LLM is None or not night_opinions.enabled_for(NIGHT_OPINIONS, user_id):
        return
    home = BRAIN.now().astimezone(ZoneInfo(BRAIN.profile.timezone))
    key, night = f"opinions:{scope_id}", home.date().isoformat()
    silence = HISTORY.hours_since_last_user_message(user_id)
    if not night_opinions.is_night(home.hour) or silence is None or silence < 1 or MARKS.done(key, night):
        return
    try:
        _, after = OPINIONS.get(user_id)
        # В первую ночь читаем только конец истории, а не всю переписку.
        limit = night_opinions.MAX_MESSAGES if after is not None else -1
        messages = HISTORY.since(user_id, after or 0, limit=limit)[-night_opinions.MAX_MESSAGES:]
        changes = await night_opinions.reflect(OPINIONS, OPINION_LLM, user_id, messages)
    except (sqlite3.Error, ValueError, KeyError):
        logger.exception("Night reflection failed for user %s", user_id)
        return
    if changes is not None:
        MARKS.mark(key, night)
        logger.info("Night reflection for user %s: %d change(s)", user_id, len(changes))


def _todays_sleep_report(scope_id: str) -> dict[str, Any] | None:
    """Отчёт ночной консолидации, если она уже выполнялась сегодня для этого собеседника.

    С самообучением Кристину усыпляет ядро в её тихие часы; по UTC эта ночь может прийтись
    на вчерашний день, поэтому годится и вчерашний отчёт.
    """
    today = utc_day()
    report = MARKS.payload(sleep_key(scope_id), today)
    if report is None and ADAPTIVE_LEARNING:
        report = MARKS.payload(sleep_key(scope_id), previous_day(today))
    return report


def _save_sleep_report(scope_id: str, report: dict[str, Any]) -> None:
    """Отмечает ночную консолидацию собеседника выполненной сегодня и сохраняет её отчёт."""
    MARKS.mark(sleep_key(scope_id), utc_day(), report)


async def _consolidate_once_today(scope_id: str) -> None:
    """Ночная консолидация — не чаще раза в сутки, даже если бот перезапускали.

    С адаптивным режимом её проводит ядро само в тихие часы; второй сон за ночь здесь не
    запускается, отчёт приходит в _save_sleep_report.
    """
    if BRAIN is None or ADAPTIVE_LEARNING or MARKS.done(sleep_key(scope_id), utc_day()):
        return
    try:
        report = await BRAIN.run_sleep_consolidation(scope_id=scope_id)
    except Exception:
        logger.exception("Sleep consolidation failed for scope=%s", scope_id)
        return  # отметки нет — повторим на следующем проходе
    _save_sleep_report(scope_id, report)


async def _advance_draft_once_today() -> None:
    """Текст Кристины продвигается не чаще раза в сутки; при сбое — повтор на следующем проходе."""
    if BRAIN is None or not LIFE_AUTOUPDATE:
        return
    today = utc_day()
    if MARKS.done(DRAFT_KEY, today):
        return
    try:
        day = await advance_draft(BRAIN, _call_llm, BIOGRAPHY, PEOPLE, PEOPLE_NAMES)
    except Exception:
        logger.exception("Advancing Kristina's draft failed")
        return
    if day:
        # Исход дня сохраняется вместе с отметкой: из него собеседники «узнают», как у неё день.
        MARKS.mark(DRAFT_KEY, today, day)
        story = day.get("people") or {}
        logger.info(
            "Kristina's draft day: %s (%s); people: %s %s",
            day.get("outcome"), day.get("status_note"), story.get("who", "-"), story.get("tone", ""),
        )


async def _feel_draft_day_once(scope_id: str) -> None:
    """Её день с текстом отражается в состоянии разговора с собеседником — один раз за сутки."""
    if BRAIN is None:
        return
    today = utc_day()
    draft_day = MARKS.payload(DRAFT_KEY, today)
    felt_key = f"draft_felt:{scope_id}"
    if not draft_day or MARKS.done(felt_key, today):
        return
    try:
        await feel_draft_day(BRAIN, scope_id, draft_day)
    except Exception:
        logger.exception("Applying Kristina's draft day failed for scope=%s", scope_id)
        return
    MARKS.mark(felt_key, today)


async def _draft_line_for_dreams() -> str:
    return await current_draft_line(BRAIN) if BRAIN is not None else ""


async def _thought_line(scope_id: str, focus: Episode | None) -> str:
    """Связь по ID намерения сохраняется и в облаке, где нет source_event_id."""
    if BRAIN is None or not focus or not focus.intention_id:
        return ""
    try:
        intentions = await BRAIN.list_intentions(scope_id, limit=10)
        linked = [i for i in intentions if i.kind == "topic_followup" and i.intention_id == focus.intention_id]
        if HISTORY.experience.active_intention(focus.user_id, focus.intention_id):
            return intention_line(linked, BRAIN.now())
    except Exception:
        logger.exception("Reading intentions failed for scope=%s", scope_id)
    return ""


def _last_delivered_reply(user_id: int) -> int | None:
    try:
        return HISTORY.experience.last_reply(user_id)
    except sqlite3.Error:
        logger.exception("Could not establish the last delivery")
        return None


_PRIVATE_MEMORY_FIELDS = frozenset({"desire", "priority"})


async def _memory_context(
    user_id: int, *, tick: dict[str, Any] | None = None, incoming: tuple[int, str, str] | None = None,
) -> dict[str, object]:
    """Один снимок внимания. Утро и проактив не создают входящих событий."""
    if not MEMORY_NEURONS or BRAIN is None:
        return {}
    scope = f"companion:{hash_telegram_user(user_id)}"
    audit: dict[str, Any] | None = None
    if MEMORY_COORDINATOR and getattr(getattr(BRAIN, "profile", None), "memory_coordinator", False):
        audit = {"status": "not_applied"}
        if tick is not None:
            tick["memory_trace"] = audit
    try:
        scene = HISTORY.scene_snapshot(user_id, MEMORY.get(user_id)).continuity
        previous = (tick or {}).get("memory")
        if previous and not _PRIVATE_MEMORY_FIELDS.isdisjoint(previous):
            # Внутреннее решение остаётся в исходном такте. Проектору текста оно недоступно.
            previous = {k: v for k, v in previous.items() if k not in _PRIVATE_MEMORY_FIELDS} or None
        labels: list[str] = []
        exclude = ""
        question = ""
        if incoming is not None:
            mid, event, text = incoming
            if not tick or not tick.get("event_applied"):
                return {}
            labels = cues(scope, text)
            exclude = event
            question = text.strip()
            changed = await HISTORY.neurons.observe(BRAIN, scope, user_id, mid, event, text, scene)
            # Ядро активировало память до регистрации новой сцены.
            if changed:
                previous = None
            await HISTORY.neurons.retire(BRAIN, scope, user_id, event)
        elif previous is None or (previous["attention"]["mode"] == "idle" and "reappraisal" not in previous):
            # При переосмыслении метки уже учтены до выбора. Сохраняем тот же снимок даже при пустой выдаче.
            recent = HISTORY.recent(user_id, limit=10)
            last = next((m["content"] for m in reversed(recent) if m["role"] == "user"), "")
            labels = cues(scope, last)
            if labels:
                previous = None  # Поиск по последним словам после разрешения отправки, без второго тика.
        data = await HISTORY.neurons.context(
            BRAIN, scope, user_id, scene, labels=labels, memory=previous, exclude=exclude, question=question,
            audit=audit, before=incoming[0] if incoming else None, window=HISTORY_MAX_TURNS,
        )
        if audit is None and incoming and getattr(BRAIN.profile, "memory_routing", False) and previous and not data:
            data.update(HISTORY.neurons.routed_quote(
                user_id, scope, previous, question, incoming[0], HISTORY_MAX_TURNS,
            ))
        if HISTORY.neurons.opening_recall and incoming is not None and not data:
            try:
                data.update(HISTORY.neurons.opening(user_id, question, incoming[0], HISTORY_MAX_TURNS))
                if audit is not None and data:
                    audit["status"] = "opening"
            except sqlite3.Error as exc:
                logger.warning("Opening recall unavailable (%s)", type(exc).__name__)
        return data
    except Exception:
        if audit is not None:
            audit["status"] = "error"
        logger.exception("Memory unavailable, keeping local continuity")
        return {}
    finally:
        if audit is not None:
            # Keep exact identifiers only on the caller's turn, never in the log or prompt.
            logger.info("Recall revision=%s index=%s working=%s focus=%s resolution=%s",
                        audit.get("revision"), audit.get("candidates"), audit.get("working"),
                        audit.get("focus"), audit["status"])


async def _dream_delivered(user_id: int, message_id: int, text: str, automatic: bool) -> None:
    scope = f"companion:{hash_telegram_user(user_id)}"
    await HISTORY.neurons.dream(BRAIN if MEMORY_NEURONS else None, scope, user_id, message_id, text, automatic)


async def _delivered(
    user_id: int, receipt: Receipt | None, reply: str, *, accepted_proactive: str | None = None,
) -> None:
    if receipt is None:
        return
    try:
        generation = MEMORY.generation(user_id)
        mid = HISTORY.delivered(user_id, reply, receipt)
        if not mid or BRAIN is None:
            return
        scope = f"companion:{hash_telegram_user(user_id)}"
        reply_id = accepted_proactive
        if receipt.update_id is not None:
            reply_id = f"reply:{receipt.update_id}"
            recorded = await BRAIN.record_assistant_reply(
                scope_id=scope, reply_id=reply_id, reply_text=reply, is_proactive=False,
                **HISTORY.neurons.reply_cues(BRAIN, scope, reply),
            )
            if recorded.get("accepted") is not True:
                return
        if MEMORY_NEURONS and reply_id and MEMORY.generation(user_id) == generation:
            # The history row was committed only after transport success. A scene starter
            # is generated input, but the delivered reply is real authored fiction.
            kind = "fiction" if receipt.synthetic else "statement"
            await HISTORY.neurons.register(BRAIN, scope, user_id, mid, reply_id, kind, own=True)
            if not receipt.synthetic and MEMORY.generation(user_id) == generation:
                await HISTORY.neurons.plan(BRAIN, scope, user_id, mid, reply_id, reply)
    except Exception:
        logger.exception("Could not confirm delivered reply in history or brain")


async def _refresh_long_memory(user_id: int, mentioned_date: bool = False) -> None:
    """Вливает в память сообщения, которые скоро уйдут из окна истории. Запускается в фоне.

    Обычно — когда накопилось MEMORY_REFRESH_EVERY новых сообщений. Если в реплике прозвучала
    дата (mentioned_date), — сразу, иначе «завтра» успело бы пройти; такие внеочередные
    обновления не чаще раза в MEMORY_DATE_REFRESH_MINUTES на собеседника.
    """
    if MEMORY_REFRESH_EVERY <= 0 or APPRAISAL_LLM is None or user_id in _MEMORY_BUSY:
        return
    failures, failed_at = _MEMORY_FAILED.get(user_id, (0, 0.0))
    if failures and time.monotonic() - failed_at < MEMORY_RETRY_SECONDS:
        return
    pending = HISTORY.since(user_id, MEMORY.get(user_id).covered_message_id)
    urgent = mentioned_date and (
        time.monotonic() - _MEMORY_DATE_REFRESHED.get(user_id, -1e9) >= MEMORY_DATE_REFRESH_MINUTES * 60
    )
    if not pending or (len(pending) < MEMORY_REFRESH_EVERY and not urgent):
        return
    if urgent:
        _MEMORY_DATE_REFRESHED[user_id] = time.monotonic()
    _MEMORY_BUSY.add(user_id)
    try:
        # После сбоя: пауза и пакет поменьше, чтобы не платить за тот же запрос на каждой реплике.
        if not MEMORY_RECORDS:
            await MEMORY.refresh(APPRAISAL_LLM, user_id, pending[:80])
            return
        for _ in range(MEMORY_RECORD_BATCHES):
            if not await MEMORY.refresh(APPRAISAL_LLM, user_id, pending[:max(10, MEMORY_RECORD_BATCH >> failures)]):
                _MEMORY_FAILED[user_id] = (failures + 1, time.monotonic())
                return
            _MEMORY_FAILED.pop(user_id, None)
            failures = 0
            pending = HISTORY.since(user_id, MEMORY.get(user_id).covered_message_id)
            if not pending or (len(pending) < MEMORY_REFRESH_EVERY and not urgent):
                return
    finally:
        _MEMORY_BUSY.discard(user_id)


async def _state_for_appraisal(scope_id: str) -> tuple[list[str], str | None]:
    """Состояние и часы берём из одного снимка до входящей реплики."""
    if BRAIN is not None:
        try:
            snapshot = await snapshot_for_prompt(BRAIN, scope_id)
            fast = snapshot.get("fast_state") or {}
            return describe_state(snapshot, axis_baseline(BRAIN)), fast.get("timezone")
        except Exception:
            logger.exception("State snapshot for appraisal failed for scope=%s", scope_id)
    return [], None


async def synthesize_voice_bytes(text: str, voice_tag: str = "") -> bytes | None:
    """Озвучивает ответ. voice_tag — тег интонации из voice_intonation (для моделей с Audio Tags)."""
    clean_text = spoken_text(text).replace("*", "").replace("_", "").replace(" — ", "... ").strip()[:900]
    if not clean_text:
        return None

    if ELEVENLABS_API_KEY:
        try:
            url = f"{ELEVENLABS_BASE_URL}/v1/text-to-speech/{ELEVENLABS_VOICE_ID}?output_format=mp3_44100_128"
            # eleven_v3 uses discrete stability (0.0 Creative, 0.5 Natural, 1.0 Robust) + emotion tags
            is_v3 = "v3" in ELEVENLABS_MODEL_ID.lower()
            tts_text = build_spoken_text(clean_text, voice_tag, ELEVENLABS_MODEL_ID)
            voice_settings = (
                {"stability": 0.0}
                if is_v3
                # Утверждённый вариант D (2026-12-13): v2 + выразительные настройки.
                else {"stability": 0.20, "similarity_boost": 0.80, "style": 0.75, "speed": 0.92, "use_speaker_boost": True}
            )
            payload = {
                "text": tts_text,
                "model_id": ELEVENLABS_MODEL_ID,
                "voice_settings": voice_settings,
                **({"language_code": "ru"} if is_v3 else {}),
            }
            async with httpx.AsyncClient(timeout=40.0, follow_redirects=True) as client:
                resp = await client.post(
                    url,
                    headers={
                        "xi-api-key": ELEVENLABS_API_KEY,
                        "Content-Type": "application/json",
                        "Accept": "audio/ogg, audio/mpeg",
                    },
                    json=payload,
                )
                resp.raise_for_status()
                ct = resp.headers.get("content-type", "").lower()
                if "audio" not in ct and "ogg" not in ct and "octet-stream" not in ct:
                    raise RuntimeError(f"Unexpected ElevenLabs content-type={ct} url={resp.url}")
                logger.info("ElevenLabs OK: %d bytes (%s)", len(resp.content), ct)
                return slow_down_audio(resp.content, TTS_TEMPO)
        except Exception:
            logger.exception("ElevenLabs TTS failed, falling back to edge-tts")

    try:
        import edge_tts  # type: ignore
    except ImportError:
        logger.warning("edge-tts is not installed; skipping voice synthesis")
        return None

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        communicate = edge_tts.Communicate(clean_text, TTS_VOICE)
        await communicate.save(str(tmp_path))
        return slow_down_audio(tmp_path.read_bytes(), TTS_TEMPO)
    except Exception:
        logger.exception("edge-tts synthesis failed")
        return None
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()


# KRISTINA_ANTI_REFUSAL_V2
FALLBACK_LLM_MODELS = tuple(
    m.strip()
    for m in os.getenv("FALLBACK_LLM_MODELS", "deepseek/deepseek-chat,mistralai/mistral-nemo").split(",")
    if m.strip()
)
_CENSOR_REFUSAL_RE = re.compile(
    r"(не участвую в романтических|не отыгрываю персонажей|разобрать этот эпизод как элемент сценария|"
    r"как языковая модель|как ии[-\s]*ассистент|не могу участвовать в ролевых|"
    r"cannot engage in romantic|do not participate in romantic roleplay)",
    re.IGNORECASE,
)


async def _call_llm(messages: list[dict[str, str]], max_tokens: int = 2500) -> str:
    async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
        resp = await client.post(
            LLM_API_URL,
            headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
            json={"model": LLM_MODEL, "messages": messages, "temperature": 0.9, "max_tokens": max(max_tokens, 2500)},
        )
        resp.raise_for_status()
        content = (resp.json()["choices"][0]["message"].get("content") or "").strip()

        if _CENSOR_REFUSAL_RE.search(content):
            for fb_model in FALLBACK_LLM_MODELS:
                if fb_model == LLM_MODEL:
                    continue
                logger.warning("Primary model %s returned censor refusal; retrying via %s", LLM_MODEL, fb_model)
                with contextlib.suppress(Exception):
                    fb_resp = await client.post(
                        LLM_API_URL,
                        headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
                        json={"model": fb_model, "messages": messages, "temperature": 0.88, "max_tokens": 900},
                    )
                    if fb_resp.status_code == 200:
                        fb_txt = (fb_resp.json()["choices"][0]["message"].get("content") or "").strip()
                        if fb_txt and not _CENSOR_REFUSAL_RE.search(fb_txt):
                            return fb_txt
        return content


async def _confirm_slot(scope_id: str, reservation_id: str | None, delivery_id: str) -> None:
    """Сообщает ядру, что Telegram принял сообщение: только такие доставки участвуют в самообучении."""
    if BRAIN is None or not reservation_id:
        return
    try:
        await BRAIN.confirm_proactive_delivery(scope_id, reservation_id=reservation_id, delivery_id=delivery_id)
    except Exception:
        # Сообщение уже у собеседника. Без квитанции ядро не учится на нём, остальное работает.
        logger.exception("Could not confirm proactive delivery for scope=%s", scope_id)


async def _release_slot(scope_id: str, reservation_id: str) -> None:
    """Закрывает резерв, по которому сообщение точно не ушло. Кулдаун и лимит попыток остаются."""
    if BRAIN is None:
        return
    try:
        await BRAIN.cancel_proactive_slot(scope_id, reservation_id=reservation_id)
    except Exception:
        logger.exception("Could not cancel proactive slot for scope=%s", scope_id)


async def _send_reserved(
    app_obj: Application,
    user_id: int,
    scope_id: str,
    recent: list[dict[str, str]],
    tick: dict[str, Any] | None,
    reservation_id: str | None,
    reason_note: str = "",
) -> bool:
    """Отправка по занятому слоту: доставку подтверждаем, отказ и явный сбой отменяют резерв.

    При обрыве связи неизвестно, дошло ли сообщение. Такой резерв остаётся открытым, и ядро
    закроет его при следующем слоте: ложная квитанция или отмена были бы хуже.
    """
    try:
        sent = await _send_proactive_now(
            app_obj, user_id, scope_id, recent, tick, reason_note=reason_note, reservation_id=reservation_id
        )
    except Exception as exc:
        uncertain = isinstance(exc, NetworkError) and not isinstance(exc, BadRequest)
        if reservation_id and not uncertain:
            await _release_slot(scope_id, reservation_id)
        raise
    if reservation_id and not sent:
        await _release_slot(scope_id, reservation_id)
    return sent


async def _send_proactive_now(
    app_obj: Application,
    user_id: int,
    scope_id: str,
    recent: list[dict[str, str]],
    tick: dict[str, Any] | None,
    reason_note: str = "",
    extra_lines: tuple[str, ...] = (),
    reservation_id: str | None = None,
) -> bool:
    """Пишет и отправляет проактивное сообщение. Решение и слот — на вызывающем.

    Сигнатура совместима с /proactive_check из main. reason_note заменяет причину из решения
    ядра (например, «у собеседника сегодня экзамен»), extra_lines добавляются в блок состояния.
    Возвращает False, если ядро отклонило текст как повтор уже заданного вопроса.
    """
    if BRAIN is None:
        return False
    position = HISTORY.latest_id(user_id)
    if not position or DELIVERY.pending(user_id):
        return False
    world_ctx = await BRAIN.get_world_context(scope_id=scope_id)
    state_snapshot = await snapshot_for_prompt(BRAIN, scope_id)
    last_user_txt = next((m["content"] for m in reversed(recent) if m.get("role") == "user"), "")
    p_lang = detect_user_lang(None, last_user_txt)
    why = reason_note or proactive_intention_note(proactive_intention(tick), p_lang)
    init_note = (
        f"\n\n[Ты сама пишешь первой после паузы, на языке собеседника. {why}]"
        if p_lang == "ru"
        else f"\n\n[You are reaching out first after a pause, in the other person's language. {why}]"
    )
    trigger = "[После паузы]" if p_lang == "ru" else "[After a pause]"
    focus = None
    if not reason_note:
        with contextlib.suppress(sqlite3.Error):
            focus = next((e for e in HISTORY.experience.recent(user_id)
                          if e.intention_id and not e.own_action and not e.considered), None)
    thought = await _thought_line(scope_id, focus)
    if not thought:
        focus = None
    today = _user_today(world_ctx)
    lines = (*event_lines(MEMORY.get(user_id), today, _user_now(world_ctx)), *extra_lines)
    sys_prompt = await _persona_prompt(user_id, today) + _format_brain_context(
        state_snapshot, world_ctx, None, lines, user_id=user_id
    ) + init_note
    recollection = await _memory_context(user_id, tick=tick)
    proactive_text = await _call_llm(
        reply_messages(sys_prompt, recent, trigger, focus, thought, recollection=recollection),
        max_tokens=2500,
    )

    def current() -> bool:
        return (HISTORY.latest_id(user_id) == position and not DELIVERY.pending(user_id)
                and (focus is None or HISTORY.experience.active_intention(user_id, focus.intention_id)))

    if not current():
        return False
    # Проверка на повтор уже заданного вопроса — до отправки, а не после.
    proactive_id = f"proactive:{time.time_ns()}"
    recorded = await BRAIN.record_assistant_reply(
        scope_id=scope_id,
        reply_id=proactive_id,
        reply_text=proactive_text,
        is_proactive=True,
        **HISTORY.neurons.reply_cues(BRAIN, scope_id, proactive_text),
    )
    if not recorded.get("accepted", True):
        logger.info("Proactive message skipped for user %s: %s", user_id, recorded.get("reason"))
        return False
    if not current():
        return False
    message = await app_obj.bot.send_message(chat_id=user_id, text=proactive_text)
    # Сразу после отправки: быстрый ответ собеседника не должен обогнать квитанцию.
    await _confirm_slot(scope_id, reservation_id, f"tg:{user_id}:{message.message_id}")
    await _delivered(user_id, Receipt(position, focus), proactive_text,
                     accepted_proactive=proactive_id if recorded.get("accepted") is True else None)
    return True


def _event_reason(label: str, phase: str, lang: str) -> str:
    """Ядро выбрало момент. Передаём сам повод и его время."""
    if lang == "ru":
        timing = {"before": "ещё впереди", "after": "уже позади"}.get(phase, "время неизвестно")
        return f"У собеседника сегодня {label} ({timing})."
    timing = {"before": "still ahead", "after": "already over"}.get(phase, "time unknown")
    return f"The other person has this on their calendar today — {label} ({timing})."


def _event_key(user_id: int, day: date, what: str) -> str:
    digest = hashlib.sha1(what.strip().lower().encode("utf-8")).hexdigest()[:10]
    return f"event:{user_id}:{day.isoformat()}:{digest}"


async def _send_event_reminder_if_due(application: Application, user_id: int, recent: list[dict[str, str]]) -> bool:
    """В день важного события собеседника Кристина пишет первой — один раз на событие.

    Пишет, только если: сейчас день у собеседника (EVENT_REMINDER_FROM/TO_HOUR по его времени),
    ядро не хочет тишины (дистанция, ночь, просьба о паузе), она не ждёт его ответа, он
    не пишет прямо сейчас, и ядро выдаёт слот (суточный лимит и кулдаун общие с обычным проактивом).
    """
    if BRAIN is None:
        return False
    scope_id = f"companion:{hash_telegram_user(user_id)}"
    world_ctx = await BRAIN.get_world_context(scope_id=scope_id)
    local_now = _user_now(world_ctx)
    today = local_now.date()
    # Событие, которое идёт прямо сейчас (в пределах часа от его времени), пропускаем:
    # он занят; напишем до или после.
    pending = [
        (d, e, event_phase(d, e, local_now))
        for d, e in upcoming_events(MEMORY.get(user_id), today)
        if d == today and not MARKS.done(_event_key(user_id, d, e.what), d.isoformat())
    ]
    pending = [item for item in pending if item[2] != "during"]
    if not pending:
        return False

    if not (EVENT_REMINDER_FROM_HOUR <= local_now.hour < EVENT_REMINDER_TO_HOUR):
        return False
    if await silence_reason(BRAIN, scope_id):
        return False
    silence = HISTORY.hours_since_last_user_message(user_id)
    if silence is None or silence < PROACTIVE_MIN_SILENCE_HOURS:
        return False  # они сейчас общаются — о дате она вспомнит в разговоре

    # Слот ядра: не пишет второй раз подряд, пока ждёт ответа, и делит суточный лимит
    # и кулдаун с обычными первыми сообщениями (ядро 1.11.1+).
    slot = await BRAIN.claim_proactive_slot(scope_id, intention="event")
    if not slot.get("claimed"):
        return False

    day, event, phase = pending[0]
    last_user_txt = next((m["content"] for m in reversed(recent) if m.get("role") == "user"), "")
    sent = await _send_reserved(
        application, user_id, scope_id, recent, None, slot.get("reservation_id"),
        reason_note=_event_reason(event.label, phase, detect_user_lang(None, last_user_txt)),
    )
    # отметка ставится и при отказе ядра (повтор вопроса), чтобы не пытаться снова весь день
    MARKS.mark(_event_key(user_id, day, event.what), day.isoformat())
    if sent:
        logger.info("Sent event reminder to user %s for %s", user_id, day.isoformat())
    return sent


async def _send_proactive_if_due(application: Application, user_id: int, recent: list[dict[str, str]]) -> bool:
    """Один шаг проактива для одного пользователя. Возвращает True, если сообщение ушло."""
    if BRAIN is None:
        return False
    scope_id = f"companion:{hash_telegram_user(user_id)}"
    # Одно обращение к ядру. Используем эффективный профиль после согласования с облаком.
    labels = None
    if getattr(getattr(BRAIN, "profile", None), "memory_reappraisal", False):
        last = next((m["content"] for m in reversed(recent) if m.get("role") == "user"), "")
        labels = cues(scope_id, last)
    # Слот (суточный лимит и кулдаун) занимается до генерации: см. claim_proactive_slot.
    tick = await claim_proactive_slot(
        BRAIN,
        scope_id,
        silence_hours=HISTORY.hours_since_last_user_message(user_id),
        min_silence_hours=PROACTIVE_MIN_SILENCE_HOURS,
        memory_cues=labels,
    )
    if tick is None:
        return False
    eff = tick.get("effective_decision", {})
    logger.info("Heartbeat uid=%s action=%s intent=%s score=%s", user_id, eff.get("action"), eff.get("intention"), eff.get("score"))
    sent = await _send_reserved(application, user_id, scope_id, recent, tick, tick.get("reservation_id"))
    if sent:
        logger.info("Sent proactive message to user %s", user_id)
    return sent


async def _proactive_pass(application: Application, user_id: int) -> None:
    """Фоновый проход для одного человека. Проверки — уже под замком: данные могли удалить."""
    if not STORE.is_age_verified(user_id):
        return
    recent = HISTORY.recent(user_id, limit=10)
    if not recent:
        return
    scope_id = f"companion:{hash_telegram_user(user_id)}"
    try:
        await _consolidate_once_today(scope_id)
        await _feel_draft_day_once(scope_id)
        await _reflect_once_tonight(user_id, scope_id)
        # Кристина обдумывает тему, которая зацепила её в прошлом разговоре.
        await think_over_intention(
            BRAIN, scope_id, _call_llm, BIOGRAPHY, recent,
            is_active=lambda key: HISTORY.experience.active_intention(user_id, key),
        )
        if not await _send_event_reminder_if_due(application, user_id, recent):
            await _send_proactive_if_due(application, user_id, recent)
    except Exception:
        logger.exception("Proactive tick failed for user %s", user_id)


async def _proactive_heartbeat_loop(application: Application) -> None:
    await asyncio.sleep(45)
    while True:
        try:
            if BRAIN is not None and LLM_API_KEY:
                await _advance_draft_once_today()
                for user_id in STORE.get_active_pro_user_ids():
                    async with USER_GATES.hold(user_id):
                        await _proactive_pass(application, user_id)
                if MORNING_DREAMS_TICK is not None:
                    await MORNING_DREAMS_TICK()
                # Сон дня в публичном канале строится только из жизни Кристины, без переписки собеседников.
                await CHANNEL_DREAMS.tick(
                    persona_prompt=CHANNEL_PERSONA,
                    get_life=_kristina_life,
                    call_llm=_call_llm,
                    send=lambda chat_id, text: application.bot.send_message(chat_id=chat_id, text=text),
                )
                with contextlib.suppress(Exception):
                    await STARS_SERVICE.run_due_funnel_followups()
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Proactive loop error")
        await asyncio.sleep(PROACTIVE_INTERVAL_SECONDS)


async def proactive_check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    in_pool = user.id in STORE.get_active_pro_user_ids()
    if user.id not in STORE.admin_ids and not STORE.is_pro(user.id):
        await msg.reply_text(
            f"Твой Telegram ID: {user.id}\n"
            "Этот ID пока не входит ни в KRISTINA_ADMIN_IDS в .env, ни в активные Pro-подписки, "
            "поэтому фоновый цикл проактивности тебя пропускает."
        )
        return
    if BRAIN is None:
        await msg.reply_text("Мозг ещё запускается, подожди 5 секунд.")
        return
    scope_id = f"companion:{hash_telegram_user(user.id)}"
    tick = await BRAIN.heartbeat_tick(scope_id=scope_id, commit_proactive_send=False)
    eff = tick.get("effective_decision", {}) if isinstance(tick, dict) else {}
    recent = HISTORY.recent(user.id, limit=10)
    await msg.reply_text(
        f"Диагностика проактивности (ID {user.id}):\n"
        f"• В пуле рассылки: {'да' if in_pool else 'НЕТ'}\n"
        f"• Реплик в памяти: {len(recent)}\n"
        f"• action: {eff.get('action')}\n"
        f"• intention: {eff.get('intention')}\n"
        f"• score: {eff.get('score')}\n"
        f"• reason: {eff.get('reason')}\n"
        f"• тишина: {tick.get('silence_reason') or '—'}\n"
        f"• мозг: {BRAIN.kind}\n"
        f"• самообучение: {_learning_line(tick)}"
    )
    if context.args and context.args[0].strip().lower() == "send":
        if not recent:
            await msg.reply_text("Сначала напиши мне хотя бы одну фразу в чат, чтобы появилась история.")
            return
        await _send_proactive_now(context.application, user.id, scope_id, recent, tick)


def _learning_line(tick: Mapping[str, Any]) -> str:
    """Состояние обучения в тике: включено ли и что ядро наблюдает.

    Ответ собеседника, его скорость и тон, а также молчание — наблюдение о расписании, а не
    оценка человека. Награда за ответ не начисляется, поэтому здесь нет числа: раньше строка
    показывала `reward` со знаком, и это читалось как оценка собеседника.
    """
    learning = tick.get("learning") if isinstance(tick, Mapping) else None
    if not isinstance(learning, Mapping) or not learning.get("enabled"):
        return "выкл"
    parts = ["наблюдения о контакте"]
    outcome = learning.get("outcome")
    if isinstance(outcome, Mapping) and outcome.get("outcome"):
        parts.append(f"последнее: {outcome.get('outcome')} (не оценка)")
    return ", ".join(parts)


async def post_init(application: Application) -> None:
    global BRAIN, PROACTIVE_TASK, APPRAISAL_LLM, OPINION_LLM
    appraisal_provider = (
        HTTPXChatCompletionsProvider(
            api_key=LLM_API_KEY,
            base_url=_derive_base_url(LLM_API_URL),
            model=APPRAISAL_LLM_MODEL,
        )
        if LLM_API_KEY
        else None
    )
    APPRAISAL_LLM = appraisal_provider
    if LLM_API_KEY and NIGHT_OPINIONS.strip():
        OPINION_LLM = HTTPXChatCompletionsProvider(
            api_key=LLM_API_KEY, base_url=_derive_base_url(LLM_API_URL), model=OPINION_LLM_MODEL,
        )
    # Тот же один LLM-вызов оценки, но с состоянием Кристины и чувствами собеседника
    # (CompanionAppraiser): во встроенном движке он подменяет штатный, в облачном режиме бот
    # вызывает его сам и отправляет оценку в облако.
    brain = create_brain(
        profile=_build_companion_profile(),
        appraisal_llm=appraisal_provider,
        local_db=BRAIN_STATE_DB,
        life_db=str(DATA_DIR / "companion_life.db"),
    )
    # Сон, который ядро провело само (самообучение), идёт в дневник снов вместо второго сна.
    brain.on_auto_sleep = _save_sleep_report
    await brain.start()
    HISTORY.neurons.coordinated = bool(getattr(brain.profile, "memory_coordinator", False))
    BRAIN = brain
    try:
        await ensure_seed_draft(BRAIN)
    except Exception:
        logger.exception("Seeding Kristina's draft failed")
    PROACTIVE_TASK = asyncio.create_task(_proactive_heartbeat_loop(application))
    logger.info(
        "Brain (%s) + Proactive Heartbeat started (local_db=%s, chat_model=%s, appraisal_model=%s, slow_modes=True)",
        BRAIN.kind,
        BRAIN_STATE_DB,
        LLM_MODEL,
        APPRAISAL_LLM_MODEL,
    )


async def post_shutdown(application: Application) -> None:
    if PROACTIVE_TASK is not None:
        PROACTIVE_TASK.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await PROACTIVE_TASK
    if BRAIN is not None:
        await BRAIN.shutdown()
        logger.info("Brain (%s) shut down cleanly", BRAIN.kind)
    if OPINION_LLM is not None:
        with contextlib.suppress(Exception):
            await OPINION_LLM.aclose()


async def generate_reply(
    user_id: int, update_id: int, text: str, *, chat_id: int | None = None, synthetic: bool = False,
    seen_reply: int | None = None, transcript: str | None = None,
) -> tuple[str, str, float, Receipt | None]:
    """Готовит текст, озвучку, паузу и сведения для подтверждения доставки."""
    # Тариф определяет лимиты и отдельный футер, но не поступок героини.
    STARS_SERVICE.pop_turn_directive(user_id)
    if not LLM_API_KEY:
        return "Я на связи ✨ Осталось добавить LLM_API_KEY в .env, чтобы я могла отвечать по-настоящему.", "", 0.0, None

    scope_id = f"companion:{hash_telegram_user(user_id)}"
    recent_history = HISTORY.recent(user_id, limit=HISTORY_MAX_TURNS)
    spoken = transcript if transcript is not None else text
    incoming_id = HISTORY.append(user_id, "user", spoken)
    memory = MEMORY.get(user_id)
    episodes: list[Episode] = []
    pending = DELIVERY.pending(chat_id if chat_id is not None else user_id)
    if not synthetic and BRAIN is not None:
        with contextlib.suppress(sqlite3.Error):
            episodes = HISTORY.experience.recent(user_id)

    ingest_res: dict[str, Any] | None = None
    world_ctx: dict[str, Any] | None = None
    counterpart: Counterpart | None = None
    if BRAIN is not None:
        try:
            await _feel_draft_day_once(scope_id)
            state_lines, agent_timezone = await _state_for_appraisal(scope_id)
            ingest_res, counterpart = await BRAIN.ingest_turn(
                scope_id, f"tg:{update_id}", text, history=recent_history, state_lines=state_lines,
                summary=memory.summary, episodes=[e.facts() for e in episodes], agent_timezone=agent_timezone,
                memory_cues=cues(scope_id, spoken) if MEMORY_NEURONS and not synthetic else None,
            )
        except Exception:
            logger.exception("BrainEngine ingest failed for scope=%s", scope_id)

    focus = None
    recollection = {}
    if not synthetic:
        recollection = await _memory_context(
            user_id, tick=ingest_res, incoming=(incoming_id, f"tg:{update_id}", spoken),
        )
        try:
            focus = HISTORY.experience.observe(
                user_id, update_id, spoken, episodes,
                counterpart, ingest_res, pending=pending, seen_reply=seen_reply,
            )
        except (sqlite3.Error, TypeError, ValueError):
            logger.exception("Could not link reply to experience")
    if BRAIN is not None and ingest_res is not None:
        try:
            # Место подтверждается после ingest. При переезде обновляем только снимок,
            # без повторной оценки, записи события или фонового тика.
            world_ctx = await BRAIN.get_world_context(scope_id=scope_id)
            zone = world_ctx.get("agent_timezone")
            if zone and zone != (ingest_res.get("fast_state") or {}).get("timezone"):
                after = await snapshot_for_prompt(BRAIN, scope_id)
                ingest_res = {**ingest_res, "fast_state": after["fast_state"]}
        except Exception:
            logger.exception("BrainEngine world context failed for scope=%s", scope_id)
    thought = await _thought_line(scope_id, focus)
    today = _user_today(world_ctx)
    if isinstance(MEMORY, RecordMemoryStore):
        recollection = {**recollection, **MEMORY.quotes(memory, spoken)}
    brain_block = _format_brain_context(
        ingest_res, world_ctx, counterpart, tuple(event_lines(memory, today, _user_now(world_ctx))), user_id=user_id,
    )
    messages = reply_messages(
        await _persona_prompt(user_id, today, memory=memory, about=spoken) + brain_block,
        recent_history, text, focus, thought, recollection=recollection,
    )
    reply = await _call_llm(messages, max_tokens=2500)

    voice_tag = voice_tag_for(ingest_res, axis_baseline(BRAIN), counterpart.need if counterpart else "")
    return reply, voice_tag, paced_delay_seconds(ingest_res, REPLY_PACING_SCALE), Receipt(incoming_id, focus, update_id, synthetic=synthetic)


def _deliver_paced(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, started: float, target_delay: float, send: Any) -> None:
    """Ставит ответ в очередь чата: индикатор набора до конца паузы, затем отправка.

    Пауза отсчитывается от момента получения реплики, поэтому время работы LLM в неё уже входит.
    Обработчик не ждёт доставку: иначе пауза одного собеседника задерживала бы всех остальных.
    """

    async def job() -> None:
        remaining = target_delay - (time.monotonic() - started)
        await type_for(lambda: context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING), remaining)
        await send()

    DELIVERY.submit(chat_id, job, create_task=lambda coro: context.application.create_task(coro, update=update))


def _channel_markup(lang: str) -> InlineKeyboardMarkup | None:
    btn = channel_button(lang)
    return InlineKeyboardMarkup([[InlineKeyboardButton(btn["text"], url=btn["url"])]]) if btn else None


async def _send_channel_nudge(bot, chat_id: int, user_id: int, lang: str) -> None:
    """После пейволла раз в сутки предлагает канал, если он настроен."""
    markup = _channel_markup(lang)
    if markup is None or not CHANNEL_NUDGE_GATE.take(user_id):
        return
    with contextlib.suppress(Exception):
        await bot.send_message(chat_id=chat_id, text=limit_nudge_text(lang), reply_markup=markup)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    lang = detect_user_lang(user.language_code)

    if context.args and context.args[0].startswith("sub_"):
        _, activation_msg = STORE.redeem_activation_token(user.id, context.args[0], lang=lang)
        await msg.reply_text(activation_msg)
    elif context.args:
        # Метка источника из ссылки t.me/<бот>?start=<метка>; запоминается только первая.
        with contextlib.suppress(Exception):
            SOURCES.record(user.id, context.args[0])

    if not STORE.is_age_verified(user.id):
        btn_lbl = "Мне уже есть 18 лет" if lang == "ru" else "I am 18 or older"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(btn_lbl, callback_data="age_confirm_18")]])
        await msg.reply_text(AGE_GATE_TEXT if lang == "ru" else AGE_GATE_TEXT_EN, reply_markup=kb)
        return

    if lang != "ru":
        tier_en = "Pro ✨ (Unlimited rhythm & Morning Dream Diary)" if STORE.is_pro(user.id) else "Free (15 messages/day)"
        await msg.reply_text(
            f"Hey! Glad you're here. Your plan: {tier_en}.\nTell me how your day is going — I'll remember every detail.",
            reply_markup=_channel_markup(lang),
        )
        return

    tier = "Pro ✨ (безлимит и проактивность)" if STORE.is_pro(user.id) else "Free (15 сообщений/день)"
    await msg.reply_text(
        f"Привет! Рада тебя видеть. Твой тариф: {tier}.\n"
        "Напиши, как проходит твой день — я всё запомню.",
        reply_markup=_channel_markup(lang),
    )


async def sources_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Только для админов: сколько людей пришло по каждой метке ?start=."""
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or user.id not in STORE.admin_ids:
        return
    await msg.reply_text(format_report(SOURCES.counts(days=7), SOURCES.counts(days=30), SOURCES.counts()))


async def age_confirm_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    welcome_txt, welcome_kb = build_welcome_scene_view(lang)
    await query.edit_message_text(
        welcome_txt,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(b["text"], callback_data=b["callback_data"]) for b in row] for row in welcome_kb["inline_keyboard"]]
        ),
    )


async def scene_pick_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.from_user or not query.message:
        return
    user = query.from_user
    await query.answer()
    with contextlib.suppress(Exception):
        await query.edit_message_reply_markup(reply_markup=None)
    lang = detect_user_lang(user.language_code, "")
    if not STORE.is_age_verified(user.id):
        STORE.set_age_verified(user.id)
    scene_key = (query.data or "").split(":", 1)[1] if ":" in (query.data or "") else "jazz_bar"
    opener_map = SCENE_OPENERS.get(scene_key) or SCENE_OPENERS["jazz_bar"]
    opener_text = opener_map["en" if lang == "en" else "ru"]
    quota = STORE.check_and_consume_quota(user.id, action="chat", lang=lang)
    if not quota.allowed:
        await STARS_SERVICE.send_paywall_prompt(chat_id=query.message.chat_id, user_id=user.id, lang=lang)
        await _send_channel_nudge(context.bot, query.message.chat_id, user.id, lang)
        return
    with contextlib.suppress(Exception):
        await context.bot.send_chat_action(chat_id=query.message.chat_id, action=ChatAction.TYPING)
    try:
        reply, _, _, receipt = await generate_reply(user.id, update.update_id, opener_text, synthetic=True)
    except Exception:
        logger.exception("Scene opener LLM failed for user %s", user.id)
        return
    await query.message.reply_text(reply + STARS_SERVICE.pop_turn_footer(user.id))
    await _delivered(user.id, receipt, reply)


async def tts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return

    if not TTS_FEATURE_ENABLED:
        await msg.reply_text("Голосовые ответы скоро появятся — сейчас настраиваем идеальный голос Кристины ✨")
        return
    arg = (context.args[0].strip().lower() if context.args else "")
    if arg == "off":
        HISTORY.set_tts_enabled(user.id, False)
        await msg.reply_text("Голосовые ответы выключены.")
        return

    if arg == "on" or not HISTORY.is_tts_enabled(user.id):
        if not STORE.is_pro(user.id):
            HISTORY.set_tts_enabled(user.id, True)
            await msg.reply_text("Голосовой режим включён (на Free доступно 1 демо-голосовое, далее — в Pro).")
            return
        HISTORY.set_tts_enabled(user.id, True)
        await msg.reply_text("Голосовые ответы Кристины включены 🎙️ (выключить: /tts off)")
    else:
        HISTORY.set_tts_enabled(user.id, False)
        await msg.reply_text("Голосовые ответы выключены.")


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg:
        return
    brain_state = (
        f"Brain Kristina Core: активен 🧠 ({BRAIN.kind}; chat: {LLM_MODEL}, appraisal: {APPRAISAL_LLM_MODEL})"
        if BRAIN is not None
        else "Brain Kristina Core: выключен"
    )
    tts_state = (f"вкл 🎙️ ({ELEVENLABS_MODEL_ID})" if HISTORY.is_tts_enabled(user.id) else "выкл (/tts on)") if TTS_FEATURE_ENABLED else "скоро ✨"
    lang = detect_user_lang(user.language_code)
    if lang != "ru":
        url_en = landing_url_for_lang(LANDING_URL, "en")
        if STORE.is_pro(user.id):
            await msg.reply_text(f"Your Kristina Pro plan is active ✨\nBrain Kristina Core: active 🧠 ({LLM_MODEL})\nMorning Dream Diary & Proactive mode: ON")
        else:
            await msg.reply_text(f"Current plan: Free (15 msgs/day).\nBrain Kristina Core: active 🧠\nUpgrade to Pro: {url_en}")
        return
    if STORE.is_pro(user.id):
        await msg.reply_text(f"Твоя Pro-подписка активна ✨\n{brain_state}\nГолос: {tts_state}\nПроактивность + 12 режимов: вкл")
    else:
        await msg.reply_text(
            f"Сейчас активен бесплатный тариф (15 сообщений/день).\n{brain_state}\nГолос: {tts_state}\nОформить Pro: {LANDING_URL}"
        )


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if user and msg:
        lang = detect_user_lang(user.language_code)
        HISTORY.clear(user.id)
        MEMORY.clear(user.id)
        OPINIONS.clear(user.id)
        if BRAIN is not None:
            try:
                await BRAIN.clear_expectations(f"companion:{hash_telegram_user(user.id)}")
            except Exception:
                logger.exception("Could not clear Brain Core memory")
                await msg.reply_text(
                    "История чата очищена. Очистку памяти ядра подтвердить не удалось."
                    if lang == "ru" else "Chat history cleared. Could not confirm the Brain Core reset."
                )
                return
        await msg.reply_text("Контекст текущей сессии очищен." if lang == "ru" else "Current session context cleared.")


async def _erase_user(user_id: int, chat_id: int) -> None:
    """Удаляет всё о человеке по его запросу. При любой ошибке бросает исключение; повтор безопасен.

    Обработчики сообщений идут по одному, поэтому новая реплика не вклинится. Сначала ждём уже
    подготовленный ответ и фоновый проход этого человека: иначе они записали бы данные заново.
    Ядро — первым: если облако недоступно, ещё ничего не удалено.
    """
    if BRAIN is None:
        raise RuntimeError("Brain is not ready")
    scope_id = f"companion:{hash_telegram_user(user_id)}"
    async with asyncio.timeout(ERASE_WAIT_SECONDS) as waiting:
        await DELIVERY.drain(chat_id)
        async with USER_GATES.hold(user_id):
            waiting.reschedule(None)  # начатое удаление по времени не обрываем
            await BRAIN.erase_scope(scope_id)
            if BRAIN.kind != "local":
                await erase_unused_local_state(BRAIN_STATE_DB, scope_id)
            MEMORY.clear(user_id)  # заодно отменяет начатую свёртку памяти
            OPINIONS.clear(user_id)
            HISTORY.erase(user_id)
            MARKS.erase(user_id, scope_id)
            SOURCES.erase(user_id)
            DREAM_STORE.erase(user_id)
            STORE.erase_profile(user_id)
            STARS_SERVICE.db.erase_profile(user_id)
            STARS_SERVICE.pop_turn_directive(user_id)
            STARS_SERVICE.pop_turn_footer(user_id)
            CHANNEL_NUDGE_GATE.forget(user_id)
            _MEMORY_DATE_REFRESHED.pop(user_id, None)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not msg.text:
        return

    lang = detect_user_lang(user.language_code, msg.text)
    if not STORE.is_age_verified(user.id):
        btn_lbl = "Мне уже есть 18 лет" if lang == "ru" else "I am 18 or older"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(btn_lbl, callback_data="age_confirm_18")]])
        await msg.reply_text(AGE_GATE_TEXT if lang == "ru" else AGE_GATE_TEXT_EN, reply_markup=kb)
        return

    safe_reply = check_sfw_input(msg.text, lang=lang)
    if safe_reply:
        await msg.reply_text(safe_reply)
        return

    quota = STORE.check_and_consume_quota(user.id, action="chat", lang=lang)
    if not quota.allowed:
        await STARS_SERVICE.send_paywall_prompt(chat_id=msg.chat_id, user_id=user.id, lang=lang)
        await _send_channel_nudge(context.bot, msg.chat_id, user.id, lang)
        return

    started = time.monotonic()
    seen_reply = _last_delivered_reply(user.id)
    with contextlib.suppress(Exception):
        await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)

    voice_tag = ""
    target_delay = 0.0
    receipt = None
    try:
        reply, voice_tag, target_delay, receipt = await generate_reply(
            user.id, update.update_id, msg.text, chat_id=msg.chat_id, seen_reply=seen_reply,
        )
    except Exception:
        logger.exception("LLM generation failed for user %s", user.id)
        reply = ("Чуть задумалась и потеряла нить — повтори, пожалуйста, ещё раз?" if detect_user_lang(user.language_code, getattr(msg, "text", "") or "") == "ru" else "Lost my train of thought for a second — say that again? ✨")

    footer = STARS_SERVICE.pop_turn_footer(user.id)

    async def send() -> None:
        await msg.reply_text(reply + footer)
        await _delivered(user.id, receipt, reply)
        context.application.create_task(_refresh_long_memory(user.id, has_date_cue(msg.text)), update=update)

        if TTS_FEATURE_ENABLED and HISTORY.is_tts_enabled(user.id):
            tts_q = STORE.check_and_consume_quota(user.id, action="tts")
            if tts_q.allowed:
                with contextlib.suppress(Exception):
                    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.RECORD_VOICE)
                audio = await synthesize_voice_bytes(reply, voice_tag=voice_tag)
                if audio:
                    buf = io.BytesIO(audio)
                    buf.name = "kristina_voice.mp3"
                    await msg.reply_voice(voice=buf, filename="kristina_voice.mp3")
            else:
                HISTORY.set_tts_enabled(user.id, False)
                await msg.reply_text(tts_q.reason)

    _deliver_paced(update, context, msg.chat_id, started, target_delay, send)




async def transcribe_voice_bytes(ogg_bytes: bytes) -> str:
    """Transcribe Telegram OGG voice message via ElevenLabs Scribe v2."""
    if not ELEVENLABS_API_KEY:
        raise RuntimeError("ELEVENLABS_API_KEY is not configured for STT")
    url = f"{ELEVENLABS_BASE_URL}/v1/speech-to-text"
    files = {"file": ("voice.ogg", ogg_bytes, "audio/ogg")}
    data = {"model_id": "scribe_v2"}
    async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
        resp = await client.post(
            url,
            headers={"xi-api-key": ELEVENLABS_API_KEY, "Accept": "application/json"},
            data=data,
            files=files,
        )
        resp.raise_for_status()
        return str(resp.json().get("text") or "").strip()


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    msg = update.effective_message
    if not user or not msg or not msg.voice:
        return

    if not STORE.is_age_verified(user.id):
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Мне уже есть 18 лет", callback_data="age_confirm_18")]]
        )
        await msg.reply_text(AGE_GATE_TEXT, reply_markup=kb)
        return

    if msg.voice.duration and msg.voice.duration > 180:
        await msg.reply_text("Голосовое чуть длинновато — расскажи покороче (до 3 минут), я внимательно слушаю ✨")
        return

    v_lang = detect_user_lang(user.language_code, "")
    quota = STORE.check_and_consume_quota(user.id, action="chat", lang=v_lang)
    if not quota.allowed:
        await STARS_SERVICE.send_paywall_prompt(chat_id=msg.chat_id, user_id=user.id, lang=v_lang)
        await _send_channel_nudge(context.bot, msg.chat_id, user.id, v_lang)
        return

    started = time.monotonic()
    seen_reply = _last_delivered_reply(user.id)
    with contextlib.suppress(Exception):
        await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)

    try:
        tg_file = await msg.voice.get_file()
        ogg_bytes = bytes(await tg_file.download_as_bytearray())
        transcript = await transcribe_voice_bytes(ogg_bytes)
    except Exception:
        logger.exception("Voice transcription failed for user %s", user.id)
        await msg.reply_text("Не совсем расслышала голосовое — повтори, пожалуйста, ещё раз или напиши текстом?")
        return

    if not transcript:
        await msg.reply_text("Кажется, в голосовом была тишина — скажи ещё раз ✨")
        return

    lang = detect_user_lang(user.language_code, transcript)
    safe_reply = check_sfw_input(transcript, lang=lang)
    if safe_reply:
        await msg.reply_text(safe_reply)
        return

    target_delay = 0.0
    receipt = None
    try:
        label = "Голосовое сообщение пользователя" if lang == "ru" else "User voice message"
        reply, _, target_delay, receipt = await generate_reply(
            user.id, update.update_id, f"[{label}]: {transcript}", chat_id=msg.chat_id,
            seen_reply=seen_reply, transcript=transcript,
        )
    except Exception:
        logger.exception("LLM generation failed for voice user %s", user.id)
        reply = ("Чуть задумалась и потеряла нить — повтори, пожалуйста, ещё раз?" if detect_user_lang(user.language_code, getattr(msg, "text", "") or "") == "ru" else "Lost my train of thought for a second — say that again? ✨")

    footer = STARS_SERVICE.pop_turn_footer(user.id)

    async def send() -> None:
        await msg.reply_text(reply + footer)
        await _delivered(user.id, receipt, reply)
        context.application.create_task(_refresh_long_memory(user.id, has_date_cue(transcript)), update=update)

    _deliver_paced(update, context, msg.chat_id, started, target_delay, send)


ERROR_FALLBACK_RU = "Ой, у меня что-то сбилось — напиши, пожалуйста, ещё раз через минутку?"
ERROR_FALLBACK_EN = "Oops, something glitched on my side — could you send that again in a minute?"


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log any handler crash and never leave the user without an answer.

    Without this, an exception before the reply (e.g. the quota DB failing to open)
    was logged as "No error handlers are registered" and the user got silence.
    """
    logger.error("Unhandled error while processing update", exc_info=context.error)
    if not isinstance(update, Update):
        return
    msg = update.effective_message
    if msg is None:
        return
    user = update.effective_user
    lang = detect_user_lang(getattr(user, "language_code", None), getattr(msg, "text", "") or "")
    with contextlib.suppress(Exception):
        await msg.reply_text(ERROR_FALLBACK_RU if lang == "ru" else ERROR_FALLBACK_EN)


def main() -> None:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Set COMPANION_TELEGRAM_TOKEN in .env")
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_error_handler(on_error)
    register_ptb_handlers(app, STARS_SERVICE)
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("proactive_check", proactive_check_cmd))
    app.add_handler(CommandHandler("tts", tts_cmd))
    app.add_handler(CommandHandler("clear", clear_cmd))
    register_erasure_handlers(app, _erase_user)
    app.add_handler(CommandHandler("sources", sources_cmd))
    global MORNING_DREAMS_TICK
    MORNING_DREAMS_TICK = register_dream_handlers(
        app,
        dream_store=DREAM_STORE,
        entitlement_store=STORE,
        history_store=HISTORY,
        get_brain_engine=lambda: BRAIN,
        call_llm=_call_llm,
        base_system_prompt=SFW_FLIRT_SYSTEM_PROMPT,
        landing_url=LANDING_URL,
        get_sleep_report=_todays_sleep_report,
        save_sleep_report=_save_sleep_report,
        get_draft_line=_draft_line_for_dreams,
        get_memory_context=_memory_context,
        on_dream_delivered=_dream_delivered,
        memory_generation=MEMORY.generation,
        user_gate=USER_GATES.hold,
        get_waking_scene=lambda uid: HISTORY.scene_snapshot(uid, MEMORY.get(uid)).continuity.facts(),
        # С самообучением Pro-собеседников усыпляет ядро; бесплатным оно сердцебиение не ведёт,
        # и их сон по-прежнему консолидируется в момент рассказа.
        may_consolidate=lambda is_pro: not (ADAPTIVE_LEARNING and is_pro),
    )
    app.add_handler(CallbackQueryHandler(age_confirm_cb, pattern=r"^age_confirm_18$"))
    app.add_handler(CallbackQueryHandler(scene_pick_cb, pattern=r"^scene_pick:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    logger.info("Starting Kristina SFW Companion (18+) with full BrainEngine v1.5.2...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
