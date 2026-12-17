"""Durable email delivery for first-time Lava subscriptions. No network in webhooks."""

from __future__ import annotations

import argparse
import logging
import os
import re
import smtplib
import ssl
import threading
import time
from dataclasses import dataclass, field
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate

from kristina_sfw_billing import BOT_USERNAME, DEFAULT_DB_PATH
from sqlite_util import managed_connection

log = logging.getLogger("activation_mail")


def valid_address(value: str) -> bool:
    if (
        not value.isascii()
        or len(value) > 254
        or not re.fullmatch(r'[^\s@,;<>:"()\\]+@[-.\w]+', value)
    ):
        return False
    try:
        address = Address(addr_spec=value)
        return address.addr_spec == value and "." in address.domain
    except (ValueError, IndexError, HeaderParseError):
        return False


@dataclass(frozen=True)
class Mailer:
    host: str
    port: int
    sender: str
    user: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls) -> Mailer:
        cfg = cls(
            os.environ["ACTIVATION_SMTP_HOST"].strip(),
            int(os.getenv("ACTIVATION_SMTP_PORT", "465")),
            os.environ["ACTIVATION_SMTP_FROM"].strip(),
            os.environ["ACTIVATION_SMTP_USER"],
            os.environ["ACTIVATION_SMTP_PASSWORD"],
        )
        if not (cfg.host and cfg.user and cfg.password and valid_address(cfg.sender)):
            raise ValueError("invalid SMTP settings")
        if cfg.port not in (465, 587):
            raise ValueError("expected SMTP over TLS or STARTTLS")
        if BOT_USERNAME == "your_companion_bot" or not re.fullmatch(
            r"(?i)[a-z0-9_]{2,29}bot", BOT_USERNAME
        ):
            raise ValueError("invalid bot username")
        return cfg

    def send(self, recipient: str, token: str) -> None:
        if not valid_address(recipient) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,60}", token
        ):
            raise ValueError("invalid recipient or token")
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = recipient
        message["Subject"] = "Kristina Affection Pro · Активация / Activate"
        message["Date"] = formatdate(usegmt=True)
        message.set_content(
            "Оплата подтверждена. Откройте ссылку в своём аккаунте Telegram и нажмите "
            "«Запустить». Ссылка одноразовая, не пересылайте её.\n\n"
            f"https://t.me/{BOT_USERNAME}?start=sub_{token}\n\n"
            "Payment confirmed. Open the link in your Telegram account and tap Start. "
            "This link is for one use only. Please keep it private.\n"
        )
        context = ssl.create_default_context()
        if self.port == 465:
            client = smtplib.SMTP_SSL(self.host, self.port, timeout=15, context=context)
        else:
            client = smtplib.SMTP(self.host, self.port, timeout=15)
        with client:
            if self.port == 587:
                client.starttls(context=context)
            client.login(self.user, self.password)
            client.send_message(message, from_addr=self.sender, to_addrs=[recipient])


# Use the current state, including changes made by the bot after enqueue.
ELIGIBLE = """
    s.provider = 'lava.top' AND s.status = 'active' AND s.token_redeemed = 0
    AND s.tg_user_id IS NULL AND s.activation_token IS NOT NULL
    AND julianday(s.expires_at) > julianday('now')
"""


def deliver_one(db: str, mailer: Mailer) -> bool:
    now = int(time.time())
    with managed_connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"""SELECT s.id, s.email, s.activation_token, q.attempts
                FROM activation_outbox q JOIN subscriptions s ON s.id = q.subscription_id
                WHERE q.sent_at IS NULL AND q.due_at <= ? AND {ELIGIBLE}
                ORDER BY q.due_at, s.id LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return False
        # Reserve briefly. A process crash must not strand this job forever.
        sid = row["id"]
        attempt = row["attempts"] + 1
        conn.execute(
            "UPDATE activation_outbox SET due_at=?, attempts=?, last_error=NULL WHERE subscription_id=?",
            (now + 300, attempt, sid),
        )

    # Release SQLite before contacting the mail server.
    try:
        mailer.send(row["email"], row["activation_token"])
    except (OSError, ValueError, smtplib.SMTPException) as exc:
        # SMTP exception messages can contain the recipient and message body.
        error = type(exc).__name__
        log.warning(
            "Activation SMTP failed subscription=%d attempt=%d error=%s",
            sid,
            attempt,
            error,
        )
        sent = None
        due = int(time.time()) + min(3600, 60 * 2 ** min(attempt - 1, 6))
    else:
        error = None
        sent = int(time.time())
        due = 0
        log.info("Activation SMTP accepted subscription=%d", sid)
    with managed_connection(db) as conn:
        conn.execute(
            """UPDATE activation_outbox SET sent_at=?, due_at=?, last_error=?
               WHERE subscription_id=? AND attempts=? AND sent_at IS NULL""",
            (sent, due, error, sid, attempt),
        )
    return True


def start_mailer(db: str) -> None:
    try:
        mailer = Mailer.from_env()
    except (KeyError, ValueError):
        log.error(
            "Activation delivery paused. Check ACTIVATION_SMTP_* and COMPANION_BOT_USERNAME"
        )
        return

    def run():
        while True:
            try:
                if deliver_one(db, mailer):
                    continue
            except Exception as exc:  # noqa: BLE001 - keep the worker alive, never log customer data
                log.error("Activation queue unavailable: %s", type(exc).__name__)
            time.sleep(5)

    threading.Thread(target=run, name="activation-mail", daemon=True).start()
    log.info("Activation mail worker started")


def requeue(db: str, sid: int) -> bool:
    """Operator recovery, including verified pre-migration purchases. No address override."""
    with managed_connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        result = conn.execute(
            f"""INSERT INTO activation_outbox(subscription_id)
                SELECT s.id FROM subscriptions s WHERE s.id=? AND {ELIGIBLE}
                ON CONFLICT(subscription_id) DO UPDATE SET sent_at=NULL, due_at=0, last_error=NULL
                WHERE sent_at IS NOT NULL OR last_error IS NOT NULL""",
            (sid,),
        )
        return result.rowcount == 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Requeue an existing unredeemed Lava subscription"
    )
    parser.add_argument("--retry", type=int, required=True, metavar="SUBSCRIPTION_ID")
    parser.add_argument("--db", default=DEFAULT_DB_PATH)
    args = parser.parse_args()
    if not requeue(args.db, args.retry):
        parser.error("Not eligible or already pending")
    print("Queued for delivery to the original checkout address")
