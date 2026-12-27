"""Lava purchase -> durable outbox -> mail -> one-time Telegram redemption."""

import logging
import smtplib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from activation_mail import Mailer, deliver_one, requeue
from kristina_sfw_billing import EntitlementStore
from sqlite_util import managed_connection

EMAIL = "test+buyer@example.org"


@pytest.fixture
def store(tmp_path):
    return EntitlementStore(str(tmp_path / "billing.db"), admin_ids=[])


@pytest.mark.parametrize("port", [465, 587])
def test_email_delivers_private_redeemable_link(store, monkeypatch, port):
    monkeypatch.setattr("activation_mail.BOT_USERNAME", "kristinaffection_bot")
    smtp = Mock()
    smtp.return_value.__enter__ = Mock(return_value=smtp.return_value)
    smtp.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(smtplib, "SMTP_SSL" if port == 465 else "SMTP", smtp)
    mailer = Mailer("smtp.example.org", port, "pro@example.org", "user", "password")
    store.record_lava_webhook("first", "payment.success", EMAIL)
    assert deliver_one(store.db_path, mailer)
    assert not deliver_one(store.db_path, mailer)
    client = smtp.return_value
    if port == 587:
        assert [c[0] for c in client.method_calls][:2] == ["starttls", "login"]
    else:
        assert smtp.call_args.kwargs["context"].check_hostname
    message = client.send_message.call_args.args[0]
    assert message["To"] == EMAIL
    link = next(
        line for line in message.get_content().splitlines() if line.startswith("https:")
    )
    assert link.startswith("https://t.me/kristinaffection_bot?start=sub_")
    arg = link.split("?start=")[1]
    assert len(arg) <= 64
    assert store.redeem_activation_token(321, arg)[0] and store.is_pro(321)
    assert not store.redeem_activation_token(322, arg)[0]
    assert not requeue(store.db_path, 1)
    assert (
        store.record_lava_webhook(
            "renew", "subscription.recurring.payment.success", EMAIL
        )["status"]
        == "renewed"
    )
    assert not deliver_one(store.db_path, mailer)


def test_smtp_failure_survives_restart_and_retry_keeps_same_secret(store, caplog):
    token = store.record_lava_webhook("payment", "payment.success", EMAIL)[
        "activation_token"
    ]
    mailer = Mock()
    mailer.send.side_effect = smtplib.SMTPRecipientsRefused({EMAIL: (450, token)})
    with caplog.at_level(logging.INFO):
        assert deliver_one(store.db_path, mailer)
    assert EMAIL not in caplog.text and token not in caplog.text
    assert not deliver_one(store.db_path, mailer)
    reopened = EntitlementStore(store.db_path)
    with managed_connection(reopened.db_path) as conn:
        row = conn.execute("SELECT * FROM activation_outbox").fetchone()
        assert row["sent_at"] is None and row["last_error"] == "SMTPRecipientsRefused"
        conn.execute("UPDATE activation_outbox SET due_at=0")
    mailer.send.side_effect = None
    assert deliver_one(reopened.db_path, mailer)
    assert requeue(reopened.db_path, 1)
    assert deliver_one(reopened.db_path, mailer)
    assert all(call.args == (EMAIL, token) for call in mailer.send.call_args_list)


@pytest.mark.parametrize("state", ["cancelled", "expired", "redeemed"])
def test_no_delivery_when_access_changed(store, state):
    token = store.record_lava_webhook("payment", "payment.success", EMAIL)[
        "activation_token"
    ]
    if state == "cancelled":
        store.record_lava_webhook("cancel", "subscription.cancelled", EMAIL)
    elif state == "expired":
        with managed_connection(store.db_path) as conn:
            conn.execute("UPDATE subscriptions SET expires_at='2001-01-01'")
    else:
        store.redeem_activation_token(42, token)
    mailer = Mock()
    assert not deliver_one(store.db_path, mailer)
    assert not requeue(store.db_path, 1)
    mailer.send.assert_not_called()


def test_outbox_insert_failure_rolls_back_payment(store):
    with managed_connection(store.db_path) as conn:
        conn.execute("DROP TABLE activation_outbox")
    with pytest.raises(sqlite3.OperationalError):
        store.record_lava_webhook("payment", "payment.success", EMAIL)
    with managed_connection(store.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM webhook_events").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0] == 0


def test_racing_workers_and_redemptions(store):
    token = store.record_lava_webhook("payment", "payment.success", EMAIL)[
        "activation_token"
    ]
    mailer = Mock()
    with ThreadPoolExecutor(2) as pool:
        assert (
            sum(pool.map(lambda _: deliver_one(store.db_path, mailer), range(2))) == 1
        )
        stores = [store, EntitlementStore(store.db_path)]
        results = list(
            pool.map(
                lambda i: stores[i].redeem_activation_token(i + 1, token)[0], range(2)
            )
        )
        assert sum(results) == 1
    mailer.send.assert_called_once_with(EMAIL, token)


def test_no_second_grant_for_legacy_delivery(store):
    store.record_lava_webhook(
        "payment.success:old:2026-01-02", "payment.success", EMAIL
    )
    retry = store.record_lava_webhook("payment.success:old:", "payment.success", EMAIL)
    assert retry["status"] == "duplicate"


@pytest.mark.parametrize("state", ["cancelled", "expired"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_used_link_reports_current_subscription_state(store, state, lang):
    token = store.record_lava_webhook("sale", "payment.success", EMAIL)["activation_token"]
    arg = f"sub_{token}"
    assert store.redeem_activation_token(42, arg, lang=lang)[0]
    assert store.redeem_activation_token(42, arg, lang=lang)[0]
    _, used = store.redeem_activation_token(99, arg, lang=lang)

    if state == "cancelled":
        store.record_lava_webhook("cancel", "subscription.cancelled", EMAIL)
    else:
        with managed_connection(store.db_path) as conn:
            conn.execute("UPDATE subscriptions SET expires_at='2001-01-01'")

    assert not store.is_pro(42)
    ok, reply = store.redeem_activation_token(42, arg, lang=lang)
    assert not ok
    assert ("неактивна" if lang == "ru" else "inactive") in reply
    assert store.redeem_activation_token(99, arg, lang=lang) == (False, used)
    assert not store.is_pro(42) and not store.is_pro(99)
