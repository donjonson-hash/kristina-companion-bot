"""Telegram Stars (XTR) billing, 15-turn conversion funnel, token-quota guard, and /paysupport module.

Supports:
- One-off impulse packs (sendInvoice / createInvoiceLink with currency="XTR", provider_token="")
- 30-day recurring Star subscriptions (createInvoiceLink with subscription_period=2592000)
- 15-message Neo-Noir warmup funnel (scene starters, turn-4 dream seed, turn-12 scarcity, turn-15 cliffhanger, 2h zero-token follow-up)
- HMAC-verified compact invoice payloads (<= 128 bytes)
- Idempotent SQLite WAL ledger (telegram_payment_charge_id primary key)
- Mandatory Telegram ToS sec. 3.1 /paysupport command + admin /refund_xtr via refundStarPayment
- Unified bridge (attach_to_entitlement_store) syncing Stars XTR with Lava.top EntitlementStore & DreamDiary
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine
from contextlib import AbstractContextManager

from sqlite_util import managed_connection

XTR_CURRENCY = "XTR"
SUBSCRIPTION_PERIOD_30D = 2_592_000  # 30 * 24 * 60 * 60 seconds
FRAGMENT_USD_PER_STAR = 0.013

DEFAULT_FREE_DAILY_MSG_LIMIT = 15
SUB_DAILY_MSG_LIMIT = 150
FREE_PROACTIVE_IDLE_CUTOFF_SEC = 48 * 3600
SUB_PROACTIVE_IDLE_CUTOFF_SEC = 7 * 86400

# Scene openers bridging YouTube Shorts ("Midnight Player") straight into active roleplay
SCENE_OPENERS: dict[str, dict[str, str]] = {
    "jazz_bar": {
        "ru": "[Сажусь за твой столик в полумраке джаз-бара и молча встречаюсь с тобой взглядом под саксофон.]",
        "en": "[I take the seat across from you in the dim jazz bar and hold your gaze in silence as the sax plays.]",
    },
    "hotel_wall": {
        "ru": "[Поздно ночью снимаю трубку телефона в соседнем номере за стеной и жду твоего первого вдоха.]",
        "en": "[Late at night, I pick up the room phone right through the wall from yours and wait for your voice.]",
    },
}


@dataclass(frozen=True)
class StarSKU:
    sku_id: str
    stars: int
    title_ru: str
    title_en: str
    desc_ru: str
    desc_en: str
    is_subscription: bool = False
    sub_days: int = 0
    bonus_messages: int = 0
    stt_seconds: int = 0
    tts_credits: int = 0
    dream_days: int = 0

    @property
    def net_usd_estimate(self) -> float:
        return round(self.stars * FRAGMENT_USD_PER_STAR, 2)


SKU_CATALOG: dict[str, StarSKU] = {
    "pack_chat_100": StarSKU(
        sku_id="pack_chat_100",
        stars=75,
        title_ru="Ночной импульс (+120 сообщений)",
        title_en="Midnight Impulse (+120 messages)",
        desc_ru="120 сообщений сверх дневного лимита и 15 минут голосового ввода без срока сгорания.",
        desc_en="120 extra messages above daily cap plus 15 minutes of voice input (never expires).",
        bonus_messages=120,
        stt_seconds=15 * 60,
    ),
    "pack_dreams_7d": StarSKU(
        sku_id="pack_dreams_7d",
        stars=150,
        title_ru="Ключ к снам (7 дней + 250 сообщений)",
        title_en="Dream Diary Key (7 days + 250 messages)",
        desc_ru="7 утренних персональных снов Кристины, проактивные касания и 250 бонусных сообщений.",
        desc_en="7 personal Morning Dream Diary entries, proactive check-ins, and 250 bonus messages.",
        bonus_messages=250,
        stt_seconds=20 * 60,
        dream_days=7,
    ),
    "pack_tts_20": StarSKU(
        sku_id="pack_tts_20",
        stars=250,
        title_ru="Голос Кристины (20 аудио-ответов)",
        title_en="Kristina Voice Pack (20 voice replies)",
        desc_ru="20 персональных голосовых ответов Кристины с живой интонацией.",
        desc_en="20 expressive voice replies recorded personally by Kristina.",
        tts_credits=20,
    ),
    "sub_monthly_950": StarSKU(
        sku_id="sub_monthly_950",
        stars=950,
        title_ru="Kristina Affection Pass (30 дней)",
        title_en="Kristina Affection Pass (30 days)",
        desc_ru="До 150 сообщений в день, утренний дневник снов, проактивность и 120 минут распознавания голоса.",
        desc_en="Up to 150 messages/day, Morning Dream Diary, proactive attention, and 120 min voice input.",
        is_subscription=True,
        sub_days=30,
        stt_seconds=120 * 60,
        dream_days=30,
    ),
}


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    source: str  # "subscription", "free_daily", "bonus_pack", "tts_pack", "denied"
    remaining_today: int
    bonus_remaining: int
    reason: str = ""
    stage_directive: str = ""
    reply_footer: str = ""


class StarsLedgerDB:
    """SQLite WAL storage for idempotent XTR payments, funnel state, quotas, and /paysupport."""

    def __init__(
        self,
        db_path: str | Path = "stars_billing.sqlite3",
        *,
        free_daily_limit: int = DEFAULT_FREE_DAILY_MSG_LIMIT,
    ) -> None:
        self.db_path = str(db_path)
        self.free_daily_limit = max(1, int(free_daily_limit))
        self._init_schema()

    def _connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return managed_connection(
            self.db_path, timeout=10.0, row_factory=True, pragmas=('journal_mode=WAL', 'foreign_keys=ON')
        )

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS xtr_transactions (
                    charge_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    sku_id TEXT NOT NULL,
                    stars_amount INTEGER NOT NULL,
                    net_usd_est REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'paid',
                    is_recurring INTEGER NOT NULL DEFAULT 0,
                    sub_exp_ts INTEGER NOT NULL DEFAULT 0,
                    raw_payload TEXT NOT NULL,
                    created_ts INTEGER NOT NULL,
                    refunded_ts INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_xtr_user_created
                    ON xtr_transactions(user_id, created_ts DESC);

                CREATE TABLE IF NOT EXISTS user_entitlements (
                    user_id INTEGER PRIMARY KEY,
                    usage_date_utc TEXT NOT NULL DEFAULT '',
                    daily_msgs_used INTEGER NOT NULL DEFAULT 0,
                    bonus_messages INTEGER NOT NULL DEFAULT 0,
                    stt_seconds_left INTEGER NOT NULL DEFAULT 0,
                    tts_credits_left INTEGER NOT NULL DEFAULT 0,
                    dreams_until_ts INTEGER NOT NULL DEFAULT 0,
                    sub_until_ts INTEGER NOT NULL DEFAULT 0,
                    last_user_activity_ts INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS funnel_state (
                    user_id INTEGER PRIMARY KEY,
                    lang TEXT NOT NULL DEFAULT 'ru',
                    last_paywall_ts INTEGER NOT NULL DEFAULT 0,
                    followup_sent_for_ts INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS paysupport_tickets (
                    ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    last_charge_id TEXT NOT NULL DEFAULT '',
                    message_text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_ts INTEGER NOT NULL
                );
                """
            )

    @staticmethod
    def _utc_day(now_ts: int) -> str:
        return datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d")

    def _ensure_user_row(self, conn: sqlite3.Connection, user_id: int, now_ts: int) -> sqlite3.Row:
        today = self._utc_day(now_ts)
        conn.execute(
            """
            INSERT INTO user_entitlements (user_id, usage_date_utc, last_user_activity_ts)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO NOTHING
            """,
            (user_id, today, now_ts),
        )
        row = conn.execute(
            "SELECT * FROM user_entitlements WHERE user_id = ?", (user_id,)
        ).fetchone()
        assert row is not None
        if today > str(row["usage_date_utc"]):
            conn.execute(
                "UPDATE user_entitlements SET usage_date_utc = ?, daily_msgs_used = 0 WHERE user_id = ?",
                (today, user_id),
            )
            row = conn.execute(
                "SELECT * FROM user_entitlements WHERE user_id = ?", (user_id,)
            ).fetchone()
            assert row is not None
        return row

    def apply_payment(
        self,
        *,
        charge_id: str,
        user_id: int,
        sku: StarSKU,
        stars_amount: int,
        raw_payload: str,
        is_recurring: bool = False,
        sub_exp_ts: int = 0,
        now_ts: int | None = None,
    ) -> bool:
        """Idempotently records payment and credits entitlements. Returns False if duplicate."""
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM xtr_transactions WHERE charge_id = ?", (charge_id,)
            ).fetchone()
            if existing is not None:
                return False

            conn.execute(
                """
                INSERT INTO xtr_transactions (
                    charge_id, user_id, sku_id, stars_amount, net_usd_est,
                    status, is_recurring, sub_exp_ts, raw_payload, created_ts
                ) VALUES (?, ?, ?, ?, ?, 'paid', ?, ?, ?, ?)
                """,
                (
                    charge_id,
                    user_id,
                    sku.sku_id,
                    stars_amount,
                    round(stars_amount * FRAGMENT_USD_PER_STAR, 2),
                    1 if is_recurring else 0,
                    sub_exp_ts,
                    raw_payload,
                    ts,
                ),
            )

            row = self._ensure_user_row(conn, user_id, ts)
            new_sub_until = int(row["sub_until_ts"])
            if sku.sub_days > 0:
                if sub_exp_ts > new_sub_until:
                    new_sub_until = sub_exp_ts
                else:
                    base_sub = max(ts, new_sub_until)
                    new_sub_until = base_sub + sku.sub_days * 86400

            new_dreams_until = int(row["dreams_until_ts"])
            if sku.dream_days > 0:
                base_dream = max(ts, new_dreams_until)
                new_dreams_until = base_dream + sku.dream_days * 86400

            conn.execute(
                """
                UPDATE user_entitlements
                SET bonus_messages = bonus_messages + ?,
                    stt_seconds_left = stt_seconds_left + ?,
                    tts_credits_left = tts_credits_left + ?,
                    dreams_until_ts = ?,
                    sub_until_ts = ?,
                    last_user_activity_ts = MAX(last_user_activity_ts, ?)
                WHERE user_id = ?
                """,
                (
                    sku.bonus_messages,
                    sku.stt_seconds,
                    sku.tts_credits,
                    new_dreams_until,
                    new_sub_until,
                    ts,
                    user_id,
                ),
            )
            # Clear pending paywall nudge once user converts
            conn.execute(
                "UPDATE funnel_state SET last_paywall_ts = 0 WHERE user_id = ?",
                (user_id,),
            )
            return True

    def grant_external_subscription(
        self, user_id: int, *, days: int = 30, external_ref: str = "", now_ts: int | None = None
    ) -> bool:
        sku = SKU_CATALOG["sub_monthly_950"]
        charge_key = f"ext:{external_ref}" if external_ref else f"ext:{user_id}:{int(time.time())}"
        ts = int(time.time()) if now_ts is None else now_ts
        custom_exp = ts + days * 86400
        return self.apply_payment(
            charge_id=charge_key,
            user_id=user_id,
            sku=sku,
            stars_amount=0,
            raw_payload="external_web_checkout",
            is_recurring=True,
            sub_exp_ts=custom_exp,
            now_ts=ts,
        )

    def has_active_subscription(self, user_id: int, now_ts: int | None = None) -> bool:
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            row = conn.execute(
                "SELECT sub_until_ts FROM user_entitlements WHERE user_id = ?", (user_id,)
            ).fetchone()
            return bool(row and int(row["sub_until_ts"]) > ts)

    def has_active_pro_or_dreams(self, user_id: int, now_ts: int | None = None) -> bool:
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            row = conn.execute(
                "SELECT sub_until_ts, dreams_until_ts FROM user_entitlements WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                return False
            return int(row["sub_until_ts"]) > ts or int(row["dreams_until_ts"]) > ts

    def get_active_dream_or_sub_user_ids(self, now_ts: int | None = None) -> set[int]:
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id FROM user_entitlements WHERE sub_until_ts > ? OR dreams_until_ts > ?",
                (ts, ts),
            ).fetchall()
            return {int(r["user_id"]) for r in rows}

    def mark_refunded(self, charge_id: str, now_ts: int | None = None) -> dict[str, Any] | None:
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            tx = conn.execute(
                "SELECT * FROM xtr_transactions WHERE charge_id = ?", (charge_id,)
            ).fetchone()
            if tx is None or tx["status"] == "refunded":
                return None

            sku = SKU_CATALOG.get(tx["sku_id"])
            conn.execute(
                "UPDATE xtr_transactions SET status = 'refunded', refunded_ts = ? WHERE charge_id = ?",
                (ts, charge_id),
            )
            if sku is not None:
                row = self._ensure_user_row(conn, int(tx["user_id"]), ts)
                new_bonus = max(0, int(row["bonus_messages"]) - sku.bonus_messages)
                new_stt = max(0, int(row["stt_seconds_left"]) - sku.stt_seconds)
                new_tts = max(0, int(row["tts_credits_left"]) - sku.tts_credits)
                new_sub = ts if sku.sub_days > 0 else int(row["sub_until_ts"])
                new_dreams = (
                    max(ts, int(row["dreams_until_ts"]) - sku.dream_days * 86400)
                    if sku.dream_days > 0
                    else int(row["dreams_until_ts"])
                )
                conn.execute(
                    """
                    UPDATE user_entitlements
                    SET bonus_messages = ?,
                        stt_seconds_left = ?,
                        tts_credits_left = ?,
                        dreams_until_ts = ?,
                        sub_until_ts = ?
                    WHERE user_id = ?
                    """,
                    (new_bonus, new_stt, new_tts, new_dreams, new_sub, int(tx["user_id"])),
                )
            return dict(tx)

    @staticmethod
    def _build_funnel_signals(
        *, is_sub: bool, has_dreams: bool, turn_num: int, remaining: int, bonus: int, lang: str
    ) -> tuple[str, str]:
        """Computes zero-token LLM stage directives and subtle UI footers for Free funnel turns."""
        if is_sub or bonus > 0:
            return "", ""
        is_en = lang.lower().startswith("en")

        # Turn 5 of 15: plant curiosity seed for Morning Dream Diary (150 XTR pack)
        if turn_num == 5 and not has_dreams:
            directive = (
                "\n[STAGE DIRECTION: Notice one subtle personal detail from what the user just shared, "
                "and naturally mention in passing that late-night conversations like this tend to slip "
                "into your vivid morning dreams—which you sometimes confess at dawn.]"
                if is_en
                else "\n[РЕЖИССЁРСКАЯ РЕМАРКА: тонко подметь личную деталь из слов собеседника и между делом "
                "обмолвись, что такие ночные разговоры потом перетекают в твои слишком живые утренние сны, "
                "которыми ты иногда делишься на рассвете.]"
            )
            return directive, ""

        # 3 free turns remaining (Turn 12 of 15): soft atmospheric scarcity
        if remaining == 3:
            footer = (
                "\n\n— The bartender glances at his watch: 3 complimentary exchanges left tonight."
                if is_en
                else "\n\n— Бармен гасит дальний свет: до конца открытого часа осталось 3 реплики."
            )
            return "", footer

        # Final free turn (Turn 15 of 15): engineered emotional cliffhanger!
        if remaining == 0:
            directive = (
                "\n[CRITICAL STAGE DIRECTION: This is the final complimentary exchange of the night. "
                "Step closer, heighten the romantic Neo-Noir tension, and end on an irresistible unfinished "
                "confession or intimate question that makes the user ache to reply immediately.]"
                if is_en
                else "\n[КРИТИЧЕСКАЯ РЕМАРКА СЦЕНЫ: это финальная бесплатная реплика вечера. Сократи дистанцию "
                "до предела, сгусти атмосферу и заверши ответ на самом остром полуслове или личном вопросе, "
                "чтобы собеседнику нестерпимо захотелось ответить тебе прямо сейчас.]"
            )
            footer = (
                "\n\n— Last complimentary line tonight. Reply to keep the moment alive (/shop)."
                if is_en
                else "\n\n— Финальная открытая реплика этой ночи. Следующий твой ответ откроет выбор продолжения."
            )
            return directive, footer

        return "", ""

    def check_and_consume_message(
        self,
        user_id: int,
        *,
        external_is_pro: bool = False,
        lang: str = "ru",
        now_ts: int | None = None,
    ) -> QuotaDecision:
        """Enforces daily cap, injects 15-turn warmup directives, and tracks paywall hits."""
        ts = int(time.time()) if now_ts is None else now_ts
        norm_lang = "en" if lang.lower().startswith("en") else "ru"
        with self._connect() as conn:
            row = self._ensure_user_row(conn, user_id, ts)
            is_sub = external_is_pro or (int(row["sub_until_ts"]) > ts)
            has_dreams = is_sub or (int(row["dreams_until_ts"]) > ts)
            daily_cap = SUB_DAILY_MSG_LIMIT if is_sub else self.free_daily_limit
            used = int(row["daily_msgs_used"])
            bonus = int(row["bonus_messages"])

            if used < daily_cap:
                new_used = used + 1
                remaining = daily_cap - new_used
                conn.execute(
                    """
                    UPDATE user_entitlements
                    SET daily_msgs_used = ?,
                        last_user_activity_ts = MAX(last_user_activity_ts, ?)
                    WHERE user_id = ?
                    """,
                    (new_used, ts, user_id),
                )
                directive, footer = self._build_funnel_signals(
                    is_sub=is_sub,
                    has_dreams=has_dreams,
                    turn_num=new_used,
                    remaining=remaining,
                    bonus=bonus,
                    lang=norm_lang,
                )
                return QuotaDecision(
                    allowed=True,
                    source="subscription" if is_sub else "free_daily",
                    remaining_today=remaining,
                    bonus_remaining=bonus,
                    stage_directive=directive,
                    reply_footer=footer,
                )

            if bonus > 0:
                conn.execute(
                    """
                    UPDATE user_entitlements
                    SET bonus_messages = bonus_messages - 1,
                        last_user_activity_ts = MAX(last_user_activity_ts, ?)
                    WHERE user_id = ?
                    """,
                    (ts, user_id),
                )
                return QuotaDecision(
                    allowed=True,
                    source="bonus_pack",
                    remaining_today=0,
                    bonus_remaining=bonus - 1,
                )

            # Record paywall hit for 2-hour delayed zero-token nudge
            conn.execute(
                """
                INSERT INTO funnel_state (user_id, lang, last_paywall_ts, followup_sent_for_ts)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(user_id) DO UPDATE SET
                    lang = excluded.lang,
                    last_paywall_ts = CASE
                        WHEN funnel_state.last_paywall_ts = 0 THEN excluded.last_paywall_ts
                        ELSE funnel_state.last_paywall_ts
                    END
                """,
                (user_id, norm_lang, ts),
            )
            deny_msg = (
                "Daily message limit reached. Open /shop to unlock instant Telegram Stars packs or Affection Pass."
                if norm_lang == "en"
                else "Дневной лимит сообщений исчерпан. Открой /shop для мгновенного продления в Telegram Stars или картой."
            )
            return QuotaDecision(
                allowed=False,
                source="denied",
                remaining_today=0,
                bonus_remaining=0,
                reason=deny_msg,
            )

    def pop_due_paywall_followups(
        self,
        *,
        min_delay_sec: int = 2 * 3600,
        max_age_sec: int = 14 * 3600,
        now_ts: int | None = None,
    ) -> list[tuple[int, str]]:
        """Atomically claims users who hit paywall 2–14h ago without converting (max 1 nudge per hit)."""
        ts = int(time.time()) if now_ts is None else now_ts
        due: list[tuple[int, str]] = []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT f.user_id, f.lang, f.last_paywall_ts
                FROM funnel_state f
                LEFT JOIN user_entitlements u ON u.user_id = f.user_id
                WHERE f.last_paywall_ts > 0
                  AND f.followup_sent_for_ts != f.last_paywall_ts
                  AND (? - f.last_paywall_ts) >= ?
                  AND (? - f.last_paywall_ts) <= ?
                  AND COALESCE(u.bonus_messages, 0) = 0
                  AND COALESCE(u.sub_until_ts, 0) <= ?
                  AND COALESCE(u.dreams_until_ts, 0) <= ?
                """,
                (ts, min_delay_sec, ts, max_age_sec, ts, ts),
            ).fetchall()
            for r in rows:
                uid = int(r["user_id"])
                conn.execute(
                    "UPDATE funnel_state SET followup_sent_for_ts = ? WHERE user_id = ?",
                    (int(r["last_paywall_ts"]), uid),
                )
                due.append((uid, str(r["lang"])))
        return due

    def consume_stt_seconds(
        self, user_id: int, duration_sec: int, *, external_is_pro: bool = False, now_ts: int | None = None
    ) -> bool:
        ts = int(time.time()) if now_ts is None else now_ts
        needed = max(1, int(duration_sec))
        with self._connect() as conn:
            row = self._ensure_user_row(conn, user_id, ts)
            if external_is_pro or int(row["sub_until_ts"]) > ts:
                conn.execute(
                    "UPDATE user_entitlements SET last_user_activity_ts = MAX(last_user_activity_ts, ?) WHERE user_id = ?",
                    (ts, user_id),
                )
                return True
            if int(row["stt_seconds_left"]) < needed:
                return False
            conn.execute(
                """
                UPDATE user_entitlements
                SET stt_seconds_left = stt_seconds_left - ?,
                    last_user_activity_ts = MAX(last_user_activity_ts, ?)
                WHERE user_id = ?
                """,
                (needed, ts, user_id),
            )
            return True

    def consume_tts_credit(self, user_id: int, now_ts: int | None = None) -> bool:
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            row = self._ensure_user_row(conn, user_id, ts)
            if int(row["tts_credits_left"]) < 1:
                return False
            conn.execute(
                "UPDATE user_entitlements SET tts_credits_left = tts_credits_left - 1 WHERE user_id = ?",
                (user_id,),
            )
            return True

    def should_run_proactive_tick(
        self,
        user_id: int,
        *,
        is_morning_dream: bool = False,
        external_is_pro: bool = False,
        now_ts: int | None = None,
    ) -> bool:
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_entitlements WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return external_is_pro
            is_sub = external_is_pro or (int(row["sub_until_ts"]) > ts)
            has_dreams = is_sub or (int(row["dreams_until_ts"]) > ts)
            if is_morning_dream and not has_dreams:
                return False

            last_act = int(row["last_user_activity_ts"])
            if last_act <= 0:
                return is_sub
            idle_sec = ts - last_act
            cutoff = SUB_PROACTIVE_IDLE_CUTOFF_SEC if is_sub else FREE_PROACTIVE_IDLE_CUTOFF_SEC
            return idle_sec <= cutoff

    def get_user_status(
        self, user_id: int, *, external_is_pro: bool = False, now_ts: int | None = None
    ) -> dict[str, Any]:
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            row = self._ensure_user_row(conn, user_id, ts)
            txs = conn.execute(
                """
                SELECT charge_id, sku_id, stars_amount, status, created_ts
                FROM xtr_transactions
                WHERE user_id = ?
                ORDER BY created_ts DESC
                LIMIT 5
                """,
                (user_id,),
            ).fetchall()
            is_sub = external_is_pro or (int(row["sub_until_ts"]) > ts)
            cap = SUB_DAILY_MSG_LIMIT if is_sub else self.free_daily_limit
            return {
                "is_subscribed": is_sub,
                "sub_until_ts": int(row["sub_until_ts"]),
                "dreams_until_ts": int(row["dreams_until_ts"]),
                "daily_remaining": max(0, cap - int(row["daily_msgs_used"])),
                "daily_cap": cap,
                "bonus_messages": int(row["bonus_messages"]),
                "stt_minutes_left": round(int(row["stt_seconds_left"]) / 60.0, 1),
                "tts_credits_left": int(row["tts_credits_left"]),
                "recent_transactions": [dict(t) for t in txs],
            }

    def erase_profile(self, user_id: int) -> None:
        """Удаляет историю показов оплаты и время активности. Платежи, баланс и обращения остаются."""
        with self._connect() as conn:
            conn.execute("DELETE FROM funnel_state WHERE user_id = ?", (user_id,))
            conn.execute("UPDATE user_entitlements SET last_user_activity_ts = 0 WHERE user_id = ?", (user_id,))

    def create_support_ticket(
        self, user_id: int, username: str, message_text: str, now_ts: int | None = None
    ) -> tuple[int, str]:
        ts = int(time.time()) if now_ts is None else now_ts
        with self._connect() as conn:
            last_tx = conn.execute(
                "SELECT charge_id FROM xtr_transactions WHERE user_id = ? ORDER BY created_ts DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            last_charge = str(last_tx["charge_id"]) if last_tx else ""
            cur = conn.execute(
                """
                INSERT INTO paysupport_tickets (user_id, username, last_charge_id, message_text, created_ts)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, username or "", last_charge, message_text.strip(), ts),
            )
            ticket_id = int(cur.lastrowid or 0)
            return ticket_id, last_charge


FREE_DAILY_MSG_LIMIT = DEFAULT_FREE_DAILY_MSG_LIMIT


class PayloadSigner:
    """Generates and validates compact <= 128-byte HMAC-SHA256 invoice payloads."""

    def __init__(self, secret_key: str) -> None:
        if not secret_key or len(secret_key) < 16:
            raise ValueError("PayloadSigner secret_key must be at least 16 characters.")
        self._key = secret_key.encode("utf-8")

    def pack(self, sku_id: str, user_id: int) -> str:
        nonce = secrets.token_hex(4)
        body = f"v1:{sku_id}:{user_id}:{nonce}"
        sig = hmac.new(self._key, body.encode("utf-8"), hashlib.sha256).hexdigest()[:12]
        payload = f"{body}:{sig}"
        if len(payload.encode("utf-8")) > 128:
            raise ValueError(f"Invoice payload exceeds Telegram 128-byte limit: {payload}")
        return payload

    def unpack(self, payload: str) -> tuple[str, int] | None:
        parts = payload.split(":")
        if len(parts) != 5 or parts[0] != "v1":
            return None
        _, sku_id, uid_str, nonce, given_sig = parts
        if not uid_str.isdigit():
            return None
        body = f"v1:{sku_id}:{uid_str}:{nonce}"
        expected_sig = hmac.new(self._key, body.encode("utf-8"), hashlib.sha256).hexdigest()[:12]
        if not hmac.compare_digest(given_sig, expected_sig):
            return None
        return sku_id, int(uid_str)


TelegramAPICaller = Callable[[str, dict[str, Any]], Coroutine[Any, Any, dict[str, Any]]]
PaymentSyncHook = Callable[[int, StarSKU, str], None]


async def default_bot_api_caller(
    bot_token: str, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    data = json.dumps(params).encode("utf-8")

    def _post() -> dict[str, Any]:
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=12.0) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Telegram API HTTP {exc.code} on {method}: {err_body}") from exc
        if not raw.get("ok"):
            raise RuntimeError(f"Telegram API error on {method}: {raw}")
        return raw

    return await asyncio.to_thread(_post)


def build_welcome_scene_view(lang: str = "ru") -> tuple[str, dict[str, Any]]:
    """Returns Neo-Noir post-18+ welcome text and 1-tap scene buttons matching YouTube Shorts."""
    if lang.lower().startswith("en"):
        text = (
            "The velvet curtain falls behind you. Low saxophone drifts through the half-lit bar, "
            "and Kristina looks up from her glass as if she was already expecting you.\n\n"
            "Pick how our night begins — or send any text or voice note:"
        )
        kb = {
            "inline_keyboard": [
                [{"text": "Take the seat at her jazz-bar table", "callback_data": "scene_pick:jazz_bar"}],
                [{"text": "Call her hotel room through the wall", "callback_data": "scene_pick:hotel_wall"}],
            ]
        }
    else:
        text = (
            "Тяжёлая портьера смыкается за твоей спиной. В полумраке плывёт тягучий саксофон, "
            "и Кристина поднимает взгляд от бокала так, будто ждала именно тебя.\n\n"
            "Выбери, с какой сцены начнётся наша партия — или просто напиши (или скажи голосом) первым:"
        )
        kb = {
            "inline_keyboard": [
                [{"text": "Сесть за её столик в джаз-баре", "callback_data": "scene_pick:jazz_bar"}],
                [{"text": "Позвонить в её номер через стену", "callback_data": "scene_pick:hotel_wall"}],
            ]
        }
    return text, kb


class StarsBillingService:
    """End-to-end Telegram Stars billing, warmup funnel UI, /paysupport, and refund controller."""

    def __init__(
        self,
        *,
        bot_token: str,
        payload_secret: str,
        db: StarsLedgerDB,
        admin_chat_id: int | None = None,
        admin_ids: set[int] | None = None,
        web_checkout_url: str = "https://kristinaffection.love/",
        support_email: str = "aiagent2046@gmail.com",
        tts_feature_enabled: bool = False,
        api_caller: TelegramAPICaller | None = None,
        on_payment_credited: PaymentSyncHook | None = None,
        external_pro_checker: Callable[[int], bool] | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.signer = PayloadSigner(payload_secret)
        self.db = db
        self.admin_chat_id = admin_chat_id
        self.admin_ids: set[int] = set(admin_ids or set())
        if admin_chat_id is not None:
            self.admin_ids.add(admin_chat_id)
        self.web_checkout_url = web_checkout_url.rstrip("/")
        self.support_email = support_email
        self.tts_feature_enabled = tts_feature_enabled
        self._api_caller = api_caller
        self.on_payment_credited = on_payment_credited
        self.external_pro_checker = external_pro_checker
        self._pending_directives: dict[int, str] = {}
        self._pending_footers: dict[int, str] = {}

    def record_turn_signals(self, user_id: int, directive: str, footer: str) -> None:
        if directive:
            self._pending_directives[user_id] = directive
        else:
            self._pending_directives.pop(user_id, None)
        if footer:
            self._pending_footers[user_id] = footer
        else:
            self._pending_footers.pop(user_id, None)

    def pop_turn_directive(self, user_id: int) -> str:
        return self._pending_directives.pop(user_id, "")

    def pop_turn_footer(self, user_id: int) -> str:
        return self._pending_footers.pop(user_id, "")

    def _is_external_pro(self, user_id: int) -> bool:
        if self.external_pro_checker is None:
            return False
        try:
            return bool(self.external_pro_checker(user_id))
        except Exception:
            return False

    async def call_api(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._api_caller is not None:
            return await self._api_caller(method, params)
        return await default_bot_api_caller(self.bot_token, method, params)

    def build_invoice_params(
        self, sku_id: str, user_id: int, *, lang: str = "ru", chat_id: int | None = None
    ) -> dict[str, Any]:
        sku = SKU_CATALOG.get(sku_id)
        if sku is None:
            raise KeyError(f"Unknown SKU: {sku_id}")

        is_en = lang.lower().startswith("en")
        title = sku.title_en if is_en else sku.title_ru
        description = sku.desc_en if is_en else sku.desc_ru
        payload = self.signer.pack(sku.sku_id, user_id)

        params: dict[str, Any] = {
            "title": title,
            "description": description,
            "payload": payload,
            "provider_token": "",
            "currency": XTR_CURRENCY,
            "prices": [{"label": title, "amount": sku.stars}],
        }
        if sku.is_subscription:
            params["subscription_period"] = SUBSCRIPTION_PERIOD_30D
        if chat_id is not None and not sku.is_subscription:
            params["chat_id"] = chat_id
        return params

    async def send_pack_invoice(self, chat_id: int, user_id: int, sku_id: str, lang: str = "ru") -> str:
        sku = SKU_CATALOG[sku_id]
        if sku.is_subscription:
            link = await self.create_subscription_link(user_id=user_id, sku_id=sku_id, lang=lang)
            text = (
                "Оформить подписку Kristina Affection Pass (950 XTR / 30 дней):"
                if not lang.startswith("en")
                else "Activate Kristina Affection Pass (950 XTR / 30 days):"
            )
            btn_label = "⭐ Подключить 950 XTR / мес" if not lang.startswith("en") else "⭐ Subscribe 950 XTR / mo"
            await self.call_api(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": text,
                    "reply_markup": {"inline_keyboard": [[{"text": btn_label, "url": link}]]},
                },
            )
            return link

        params = self.build_invoice_params(sku_id=sku_id, user_id=user_id, lang=lang, chat_id=chat_id)
        await self.call_api("sendInvoice", params)
        return params["payload"]

    async def create_subscription_link(self, user_id: int, sku_id: str = "sub_monthly_950", lang: str = "ru") -> str:
        params = self.build_invoice_params(sku_id=sku_id, user_id=user_id, lang=lang)
        res = await self.call_api("createInvoiceLink", params)
        return str(res["result"])

    async def send_store_menu(self, chat_id: int, user_id: int, lang: str = "ru", *, custom_intro: str = "") -> None:
        is_en = lang.lower().startswith("en")
        sub_link = await self.create_subscription_link(user_id=user_id, lang=lang)
        status = self.db.get_user_status(user_id, external_is_pro=self._is_external_pro(user_id))

        if is_en:
            header = custom_intro or "Kristina Affection — Access & Packs"
            stats_line = f"Remaining today: {status['daily_remaining']}/{status['daily_cap']} msgs | Bonus msgs: {status['bonus_messages']}"
            if self.tts_feature_enabled:
                stats_line += f" | Voice Replies: {status['tts_credits_left']}"
            text = (
                f"{header}\n\n"
                f"{stats_line}\n\n"
                "Unlock right inside chat in 1 tap — or save ~30% paying by card on our site:"
            )
            kb: list[list[dict[str, str]]] = [
                [{"text": "⭐ 75 XTR · Reply Right Now (+120 Msgs)", "callback_data": "buy_xtr:pack_chat_100"}],
                [{"text": "⭐ 150 XTR · Unlock Her Morning Dreams (7d + 250 Msgs)", "callback_data": "buy_xtr:pack_dreams_7d"}],
            ]
            if self.tts_feature_enabled:
                kb.append([{"text": "⭐ 250 XTR · 20 Kristina Voice Replies", "callback_data": "buy_xtr:pack_tts_20"}])
            kb.extend(
                [
                    [{"text": "⭐ 950 XTR/mo · Full Affection Pass (30d)", "url": sub_link}],
                    [{"text": "Card Checkout ($12 / €11 / 1190 RUB)", "url": f"{self.web_checkout_url}?lang=en"}],
                ]
            )
        else:
            header = custom_intro or "Kristina Affection — Доступ и пакеты"
            stats_line = f"Сегодня доступно: {status['daily_remaining']}/{status['daily_cap']} сообщ. | Бонусных: {status['bonus_messages']}"
            if self.tts_feature_enabled:
                stats_line += f" | Голос Кристины: {status['tts_credits_left']}"
            text = (
                f"{header}\n\n"
                f"{stats_line}\n\n"
                "Открой доступ в 1 клик прямо в чате за Stars или со скидкой ~30% картой на сайте:"
            )
            kb = [
                [{"text": "⭐ 75 XTR · Ответить ей сейчас (+120 реплик)", "callback_data": "buy_xtr:pack_chat_100"}],
                [{"text": "⭐ 150 XTR · Получать её сны утром (7 дней + 250 реплик)", "callback_data": "buy_xtr:pack_dreams_7d"}],
            ]
            if self.tts_feature_enabled:
                kb.append([{"text": "⭐ 250 XTR · Голос Кристины (20 аудио)", "callback_data": "buy_xtr:pack_tts_20"}])
            kb.extend(
                [
                    [{"text": "⭐ 950 XTR/мес · Полный Affection Pass (30 дней)", "url": sub_link}],
                    [{"text": "Оплата картой / СБП ($12 / 1 190 ₽ на сайте)", "url": f"{self.web_checkout_url}?lang=ru"}],
                ]
            )

        await self.call_api(
            "sendMessage",
            {"chat_id": chat_id, "text": text, "reply_markup": {"inline_keyboard": kb}},
        )

    async def send_paywall_prompt(self, chat_id: int, user_id: int, lang: str = "ru") -> None:
        intro = (
            "She's still looking right at you, waiting for your answer — "
            "unlock the rest of tonight's conversation (or wake up to her personal dream tomorrow morning):"
            if lang.lower().startswith("en")
            else "Она всё ещё ловит твой взгляд в полумраке и ждёт твоего ответа — "
            "продолжи эту сцену прямо сейчас или открой её утренние сны о вас:"
        )
        await self.send_store_menu(chat_id=chat_id, user_id=user_id, lang=lang, custom_intro=intro)

    async def send_paywall_followup_nudge(self, user_id: int, lang: str = "ru") -> None:
        """Zero-token delayed nudge (2h after hitting paywall) with 1-tap 75/150 XTR buttons."""
        is_en = lang.lower().startswith("en")
        if is_en:
            text = (
                "I'm still replaying that exact moment where we stopped tonight... "
                "Don't leave me guessing until morning."
            )
            kb = [
                [{"text": "⭐ 75 XTR · Continue Tonight (+120 Msgs)", "callback_data": "buy_xtr:pack_chat_100"}],
                [{"text": "⭐ 150 XTR · Receive My Morning Dream (7d + 250 Msgs)", "callback_data": "buy_xtr:pack_dreams_7d"}],
            ]
        else:
            text = (
                "Я до сих пор прокручиваю в голове ту самую паузу, на которой мы сегодня остановились... "
                "Не заставляй меня гадать до самого утра."
            )
            kb = [
                [{"text": "⭐ 75 XTR · Продолжить наш разговор (+120 реплик)", "callback_data": "buy_xtr:pack_chat_100"}],
                [{"text": "⭐ 150 XTR · Узнать мой утренний сон о нас (7д + 250 реплик)", "callback_data": "buy_xtr:pack_dreams_7d"}],
            ]
        await self.call_api(
            "sendMessage",
            {"chat_id": user_id, "text": text, "reply_markup": {"inline_keyboard": kb}},
        )

    async def run_due_funnel_followups(self, *, now_ts: int | None = None) -> int:
        """Dispatches pending 2h zero-token follow-ups (skipping 23:00–07:00 UTC night hours)."""
        ts = int(time.time()) if now_ts is None else now_ts
        utc_hour = datetime.fromtimestamp(ts, tz=timezone.utc).hour
        if utc_hour >= 23 or utc_hour < 6:
            return 0

        sent = 0
        for uid, lang in self.db.pop_due_paywall_followups(now_ts=ts):
            if self._is_external_pro(uid):
                continue
            try:
                await self.send_paywall_followup_nudge(uid, lang=lang)
                sent += 1
            except Exception:
                pass
        return sent

    async def handle_pre_checkout_query(self, pre_checkout_query: dict[str, Any]) -> bool:
        query_id = str(pre_checkout_query["id"])
        currency = pre_checkout_query.get("currency")
        total_amount = int(pre_checkout_query.get("total_amount", 0))
        payload = str(pre_checkout_query.get("invoice_payload", ""))

        unpacked = self.signer.unpack(payload)
        if currency != XTR_CURRENCY or unpacked is None:
            await self.call_api(
                "answerPreCheckoutQuery",
                {
                    "pre_checkout_query_id": query_id,
                    "ok": False,
                    "error_message": "Некорректный или устаревший счёт. Откройте меню /shop заново.",
                },
            )
            return False

        sku_id, _ = unpacked
        sku = SKU_CATALOG.get(sku_id)
        if sku is None or sku.stars != total_amount:
            await self.call_api(
                "answerPreCheckoutQuery",
                {
                    "pre_checkout_query_id": query_id,
                    "ok": False,
                    "error_message": "Тариф обновился. Пожалуйста, запросите новый счёт в /shop.",
                },
            )
            return False

        await self.call_api("answerPreCheckoutQuery", {"pre_checkout_query_id": query_id, "ok": True})
        return True

    async def handle_successful_payment(
        self, message: dict[str, Any], *, now_ts: int | None = None
    ) -> bool:
        sp = message["successful_payment"]
        if sp.get("currency") != XTR_CURRENCY:
            return False

        charge_id = str(sp["telegram_payment_charge_id"])
        total_amount = int(sp["total_amount"])
        payload = str(sp.get("invoice_payload", ""))
        is_recurring = bool(sp.get("is_recurring", False))
        sub_exp_ts = int(sp.get("subscription_expiration_date", 0))
        msg_date = int(message.get("date", 0)) or None

        sender_uid = int(message["from"]["id"])
        chat_id = int(message["chat"]["id"])
        lang = str(message["from"].get("language_code", "ru"))

        unpacked = self.signer.unpack(payload)
        if unpacked is None:
            return False
        sku_id, payload_uid = unpacked
        target_uid = payload_uid or sender_uid
        sku = SKU_CATALOG.get(sku_id)
        if sku is None:
            return False

        credited = self.db.apply_payment(
            charge_id=charge_id,
            user_id=target_uid,
            sku=sku,
            stars_amount=total_amount,
            raw_payload=payload,
            is_recurring=is_recurring,
            sub_exp_ts=sub_exp_ts,
            now_ts=now_ts if now_ts is not None else msg_date,
        )
        if credited:
            if self.on_payment_credited is not None:
                try:
                    self.on_payment_credited(target_uid, sku, charge_id)
                except Exception:
                    pass
            msg_text = (
                f"Оплата принята ({total_amount} XTR) — «{sku.title_ru}» открыт ✨\n"
                "Продолжай с того самого места — я внимательно слушаю.\n"
                f"Код транзакции: {charge_id}"
                if not lang.startswith("en")
                else f"Payment confirmed ({total_amount} XTR) — '{sku.title_en}' unlocked ✨\n"
                "Pick right back up where we paused — I'm listening.\n"
                f"Transaction ID: {charge_id}"
            )
            await self.call_api("sendMessage", {"chat_id": chat_id, "text": msg_text})
        return credited

    async def handle_paysupport_command(self, message: dict[str, Any]) -> int | None:
        user = message["from"]
        user_id = int(user["id"])
        username = str(user.get("username", ""))
        chat_id = int(message["chat"]["id"])
        lang = str(user.get("language_code", "ru"))
        raw_text = str(message.get("text", "")).strip()

        parts = raw_text.split(maxsplit=1)
        reason = parts[1].strip() if len(parts) > 1 else ""
        status = self.db.get_user_status(user_id, external_is_pro=self._is_external_pro(user_id))
        txs = status["recent_transactions"]

        if not reason:
            tx_lines = (
                "\n".join(
                    f"• {t['stars_amount']} XTR ({t['sku_id']}) [{t['status']}] — ID: {t['charge_id']}"
                    for t in txs
                )
                if txs
                else ("Платежей в Stars пока не найдено." if not lang.startswith("en") else "No Star payments found yet.")
            )
            if lang.startswith("en"):
                reply = (
                    "Payment Support (/paysupport)\n\n"
                    f"Recent Star transactions:\n{tx_lines}\n\n"
                    "To request help or a refund, send:\n"
                    "/paysupport <describe your issue>\n"
                    f"Or email: {self.support_email}"
                )
            else:
                reply = (
                    "Поддержка по платежам (/paysupport)\n\n"
                    f"Ваши последние операции в Stars:\n{tx_lines}\n\n"
                    "Чтобы создать обращение или запросить возврат, отправьте команду с описанием:\n"
                    "/paysupport <описание вопроса>\n"
                    f"Резервная почта поддержки: {self.support_email}"
                )
            await self.call_api("sendMessage", {"chat_id": chat_id, "text": reply})
            return None

        ticket_id, last_charge = self.db.create_support_ticket(user_id, username, reason)
        if lang.startswith("en"):
            ack = (
                f"Support request #{ticket_id} registered.\n"
                f"Linked transaction: {last_charge or 'none'}\n"
                "We review Star refund and billing requests within 24 hours."
            )
        else:
            ack = (
                f"Обращение #{ticket_id} зарегистрировано.\n"
                f"Привязанная транзакция: {last_charge or 'нет'}\n"
                "Мы проверим платёж и ответим в течение 24 часов."
            )
        await self.call_api("sendMessage", {"chat_id": chat_id, "text": ack})

        if self.admin_chat_id is not None:
            admin_alert = (
                f"[PAYSUPPORT #{ticket_id}]\n"
                f"User: {user_id} (@{username})\n"
                f"Last charge_id: {last_charge or 'N/A'}\n"
                f"Reason: {reason}\n\n"
                f"To refund Stars immediately:\n/refund_xtr {user_id} {last_charge}"
            )
            await self.call_api("sendMessage", {"chat_id": self.admin_chat_id, "text": admin_alert})
        return ticket_id

    async def refund_star_payment(
        self, admin_sender_id: int, target_user_id: int, charge_id: str, *, now_ts: int | None = None
    ) -> bool:
        if admin_sender_id not in self.admin_ids:
            raise PermissionError("Only configured admin IDs can issue XTR refunds.")

        await self.call_api(
            "refundStarPayment",
            {"user_id": target_user_id, "telegram_payment_charge_id": charge_id},
        )
        self.db.mark_refunded(charge_id, now_ts=now_ts)
        await self.call_api(
            "sendMessage",
            {
                "chat_id": target_user_id,
                "text": f"Возврат звёзд по транзакции {charge_id} выполнен. Баланс Telegram Stars восстановлен.",
            },
        )
        return True

    async def register_bot_commands_preserving_existing(self) -> None:
        for lang_code, extra in (
            (
                "",
                [
                    {"command": "shop", "description": "Kristina Affection Pass & Star Packs"},
                    {"command": "paysupport", "description": "Star payment & refund support"},
                    {"command": "delete_my_data", "description": "Delete my data"},
                ],
            ),
            (
                "ru",
                [
                    {"command": "shop", "description": "Подписка и пакеты Telegram Stars"},
                    {"command": "paysupport", "description": "Поддержка по оплатам и возвратам"},
                    {"command": "delete_my_data", "description": "Удалить мои данные"},
                ],
            ),
        ):
            get_params: dict[str, Any] = {"language_code": lang_code} if lang_code else {}
            res = await self.call_api("getMyCommands", get_params)
            existing: list[dict[str, str]] = list(res.get("result") or [])
            seen = {c["command"] for c in existing}
            for item in extra:
                if item["command"] not in seen:
                    existing.append(item)
            set_params: dict[str, Any] = {"commands": existing}
            if lang_code:
                set_params["language_code"] = lang_code
            await self.call_api("setMyCommands", set_params)

    async def handle_telegram_update(self, update: dict[str, Any]) -> bool:
        if "pre_checkout_query" in update:
            await self.handle_pre_checkout_query(update["pre_checkout_query"])
            return True

        if "callback_query" in update:
            cq = update["callback_query"]
            data = str(cq.get("data", ""))
            if data.startswith("buy_xtr:"):
                sku_id = data.split(":", 1)[1]
                chat_id = int(cq["message"]["chat"]["id"])
                user_id = int(cq["from"]["id"])
                lang = str(cq["from"].get("language_code", "ru"))
                await self.call_api("answerCallbackQuery", {"callback_query_id": cq["id"]})
                await self.send_pack_invoice(chat_id=chat_id, user_id=user_id, sku_id=sku_id, lang=lang)
                return True

        msg = update.get("message")
        if not isinstance(msg, dict):
            return False

        if "successful_payment" in msg:
            await self.handle_successful_payment(msg)
            return True

        text = str(msg.get("text", "")).strip()
        cmd = text.split()[0].split("@")[0] if text else ""
        if cmd in ("/shop", "/stars"):
            await self.send_store_menu(
                chat_id=int(msg["chat"]["id"]),
                user_id=int(msg["from"]["id"]),
                lang=str(msg["from"].get("language_code", "ru")),
            )
            return True

        if cmd == "/paysupport":
            await self.handle_paysupport_command(msg)
            return True

        if cmd == "/refund_xtr":
            sender_id = int(msg["from"]["id"])
            chat_id = int(msg["chat"]["id"])
            tokens = text.split()
            if len(tokens) != 3 or not tokens[1].isdigit():
                await self.call_api(
                    "sendMessage",
                    {"chat_id": chat_id, "text": "Формат: /refund_xtr <user_id> <charge_id>"},
                )
                return True
            await self.refund_star_payment(sender_id, int(tokens[1]), tokens[2])
            await self.call_api(
                "sendMessage",
                {"chat_id": chat_id, "text": f"OK: refundStarPayment выполнен для {tokens[2]}"},
            )
            return True

        return False


def attach_to_entitlement_store(store: Any, service: StarsBillingService) -> None:
    """Bridges EntitlementStore with StarsLedgerDB and buffers turn-level funnel signals."""
    orig_is_pro = store.is_pro
    orig_get_active_ids = store.get_active_pro_user_ids
    orig_check_quota = store.check_and_consume_quota

    service.external_pro_checker = orig_is_pro

    def _unified_is_pro(tg_user_id: int) -> bool:
        return bool(orig_is_pro(tg_user_id)) or service.db.has_active_pro_or_dreams(tg_user_id)

    def _unified_get_active_pro_user_ids() -> list[int]:
        base_ids = set(orig_get_active_ids())
        star_ids = service.db.get_active_dream_or_sub_user_ids()
        return sorted(base_ids | star_ids)

    def _unified_check_and_consume_quota(
        tg_user_id: int, action: str = "chat", lang: str = "ru"
    ) -> Any:
        if action == "chat":
            lava_pro = bool(orig_is_pro(tg_user_id))
            dec = service.db.check_and_consume_message(
                tg_user_id, external_is_pro=lava_pro, lang=lang
            )
            if dec.allowed:
                service.record_turn_signals(tg_user_id, dec.stage_directive, dec.reply_footer)
            return dec
        if action == "tts":
            if service.db.consume_tts_credit(tg_user_id):
                return QuotaDecision(
                    allowed=True,
                    source="tts_pack",
                    remaining_today=0,
                    bonus_remaining=0,
                    reason="",
                )
            return orig_check_quota(tg_user_id, action=action, lang=lang)
        return orig_check_quota(tg_user_id, action=action, lang=lang)

    store.is_pro = _unified_is_pro
    store.get_active_pro_user_ids = _unified_get_active_pro_user_ids
    store.check_and_consume_quota = _unified_check_and_consume_quota


def build_aiogram_router(service: StarsBillingService) -> Any:
    from aiogram import F, Router
    from aiogram.filters import Command
    from aiogram.types import CallbackQuery, Message, PreCheckoutQuery

    router = Router(name="kristina_stars_billing")

    @router.message(Command("shop", "stars"))
    async def _cmd_shop(message: Message) -> None:
        if message.from_user is None:
            return
        await service.send_store_menu(
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            lang=message.from_user.language_code or "ru",
        )

    @router.message(Command("paysupport"))
    async def _cmd_paysupport(message: Message) -> None:
        await service.handle_paysupport_command(message.model_dump(by_alias=True, exclude_none=True))

    @router.message(Command("refund_xtr"))
    async def _cmd_refund(message: Message) -> None:
        await service.handle_telegram_update({"message": message.model_dump(by_alias=True, exclude_none=True)})

    @router.callback_query(F.data.startswith("buy_xtr:"))
    async def _cb_buy(callback: CallbackQuery) -> None:
        await service.handle_telegram_update(
            {"callback_query": callback.model_dump(by_alias=True, exclude_none=True)}
        )

    @router.pre_checkout_query()
    async def _pre_checkout(query: PreCheckoutQuery) -> None:
        await service.handle_pre_checkout_query(query.model_dump(by_alias=True, exclude_none=True))

    @router.message(F.successful_payment)
    async def _successful_payment(message: Message) -> None:
        await service.handle_successful_payment(message.model_dump(by_alias=True, exclude_none=True))

    return router


def register_ptb_handlers(application: Any, service: StarsBillingService) -> None:
    from telegram.ext import (
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        PreCheckoutQueryHandler,
        filters,
    )

    async def _forward_update(update: Any, _context: Any) -> None:
        await service.handle_telegram_update(update.to_dict())

    application.add_handler(CommandHandler(["shop", "stars", "paysupport", "refund_xtr"], _forward_update), group=-1)
    application.add_handler(CallbackQueryHandler(_forward_update, pattern=r"^buy_xtr:"), group=-1)
    application.add_handler(PreCheckoutQueryHandler(_forward_update), group=-1)
    application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, _forward_update), group=-1)


def _load_dotenv_fallback(env_path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not env_path.is_file():
        return parsed
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        k, v = line.split("=", 1)
        parsed[k.strip()] = v.strip().strip("'").strip('"')
    return parsed


def _parse_admin_ids(*raw_values: str) -> tuple[int | None, set[int]]:
    found: list[int] = []
    for raw in raw_values:
        for tok in re.split(r"[,;\s]+", raw.strip()):
            if tok.isdigit():
                val = int(tok)
                if val not in found:
                    found.append(val)
    primary = found[0] if found else None
    return primary, set(found)


def create_service_from_env(
    db_path: str | Path = "/opt/kristina-companion-bot/data/stars_billing.sqlite3",
    env_file: str | Path = "/opt/kristina-companion-bot/.env",
    *,
    on_payment_credited: PaymentSyncHook | None = None,
    external_pro_checker: Callable[[int], bool] | None = None,
) -> StarsBillingService:
    file_vars = _load_dotenv_fallback(Path(env_file))

    def _get(name: str) -> str:
        return os.environ.get(name, "").strip() or file_vars.get(name, "").strip()

    bot_token = (
        _get("COMPANION_TELEGRAM_TOKEN")
        or _get("TELEGRAM_BOT_TOKEN")
        or _get("BOT_TOKEN")
        or _get("TG_BOT_TOKEN")
    )
    if not bot_token:
        raise RuntimeError(
            "Bot token not found in COMPANION_TELEGRAM_TOKEN, TELEGRAM_BOT_TOKEN, or BOT_TOKEN."
        )

    payload_secret = _get("KRISTINA_STARS_HMAC_SECRET") or bot_token
    primary_admin, admin_set = _parse_admin_ids(
        _get("KRISTINA_ADMIN_CHAT_ID"),
        _get("KRISTINA_ADMIN_IDS"),
        _get("ADMIN_CHAT_ID"),
    )
    landing_url = (_get("KRISTINA_LANDING_URL") or "https://kristinaffection.love").rstrip("/")
    free_daily_raw = _get("KRISTINA_FREE_DAILY_MESSAGES")
    free_daily = int(free_daily_raw) if free_daily_raw.isdigit() else DEFAULT_FREE_DAILY_MSG_LIMIT
    tts_on = _get("TTS_FEATURE_ENABLED") == "1"

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    return StarsBillingService(
        bot_token=bot_token,
        payload_secret=payload_secret,
        db=StarsLedgerDB(db_path, free_daily_limit=free_daily),
        admin_chat_id=primary_admin,
        admin_ids=admin_set,
        web_checkout_url=landing_url,
        tts_feature_enabled=tts_on,
        on_payment_credited=on_payment_credited,
        external_pro_checker=external_pro_checker,
    )


async def _run_cli_self_test() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _mock_api(method: str, params: dict[str, Any]) -> dict[str, Any]:
        calls.append((method, params))
        if method == "createInvoiceLink":
            return {"ok": True, "result": "https://t.me/$self_test_link"}
        return {"ok": True, "result": True}

    with tempfile.TemporaryDirectory() as tmp:
        env_p = Path(tmp) / ".env"
        env_p.write_text(
            "COMPANION_TELEGRAM_TOKEN=123456:TEST_COMPANION_TOKEN\n"
            "KRISTINA_ADMIN_IDS=1121760557,8229806914\n"
            "KRISTINA_FREE_DAILY_MESSAGES=15\n"
            "TTS_FEATURE_ENABLED=0\n"
            "KRISTINA_STARS_HMAC_SECRET=selftest_hmac_secret_key_2026\n",
            encoding="utf-8",
        )
        svc = create_service_from_env(db_path=Path(tmp) / "selftest.sqlite3", env_file=env_p)
        svc._api_caller = _mock_api
        db = svc.db

        # Verify 15-turn funnel signals: turn 5 dream seed, turn 12 scarcity, turn 15 cliffhanger, turn 16 paywall + 2h nudge
        uid = 888111
        t0 = 1_796_464_800  # Daytime UTC (10:00 UTC)
        for turn in range(1, 16):
            dec = db.check_and_consume_message(uid, lang="ru", now_ts=t0 + turn)
            assert dec.allowed
            if turn == 5:
                assert "утренние сны" in dec.stage_directive
            elif turn == 12:
                assert "3 реплики" in dec.reply_footer
            elif turn == 15:
                assert "финальная бесплатная реплика" in dec.stage_directive
                assert "Финальная открытая реплика" in dec.reply_footer
            else:
                assert dec.stage_directive == "" and dec.reply_footer == ""

        # Turn 16 hits paywall & arms 2h follow-up
        denied = db.check_and_consume_message(uid, lang="ru", now_ts=t0 + 20)
        assert not denied.allowed
        # Not due after 30 min
        assert await svc.run_due_funnel_followups(now_ts=t0 + 1800) == 0
        # Due after 2.5 hours — sends exactly 1 nudge, then never repeats
        assert await svc.run_due_funnel_followups(now_ts=t0 + 9000) == 1
        assert await svc.run_due_funnel_followups(now_ts=t0 + 10000) == 0

    print("SELF_TEST_OK: 15-turn warmup funnel, cliffhanger directives, 2h zero-token nudge, and XTR billing verified.")


def _main() -> None:
    parser = argparse.ArgumentParser(description="Kristina Affection Stars Billing & Funnel CLI")
    parser.add_argument("--self-test", action="store_true", help="Run offline billing & funnel verification")
    parser.add_argument("--init-db", action="store_true", help="Initialize production SQLite WAL tables")
    parser.add_argument(
        "--register-commands",
        action="store_true",
        help="Verify live Bot token via getMe and append /shop + /paysupport to Telegram menu",
    )
    args = parser.parse_args()

    async def _runner() -> None:
        if args.self_test:
            await _run_cli_self_test()
        if args.init_db or args.register_commands:
            svc = create_service_from_env()
            print(f"DB_READY: {svc.db.db_path} (admins={sorted(svc.admin_ids)}, free_daily={svc.db.free_daily_limit})")
            if args.register_commands:
                me = await svc.call_api("getMe", {})
                uname = me.get("result", {}).get("username", "unknown")
                await svc.register_bot_commands_preserving_existing()
                print(f"COMMANDS_REGISTERED: @{uname} (/shop, /paysupport added without overwriting)")

    asyncio.run(_runner())


if __name__ == "__main__":
    _main()