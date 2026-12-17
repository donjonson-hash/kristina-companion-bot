"""Exercise B2C webhook routing with isolated databases and no network."""

import importlib
import io
import json
import sqlite3
import sys
from contextlib import closing
from unittest.mock import Mock

import pytest

PRODUCT = "10bf0e6d-bf78-47ec-9867-700aab517aee"
BUYER = "buyer@example.org"


@pytest.fixture
def webhook(tmp_path, monkeypatch):
    # The module creates both stores at import time. Billing also caches its DB path.
    db = tmp_path / "entitlements.db"
    monkeypatch.setenv("KRISTINA_ENTITLEMENTS_DB", str(db))
    monkeypatch.setenv("BRAINENGINE_BILLING_DB", str(tmp_path / "brain.db"))
    monkeypatch.setenv("LAVA_WEBHOOK_SECRET", "local-test-key")
    monkeypatch.setenv("COMPANION_BOT_USERNAME", "kristinaffection_bot")
    for plan in ("STARTER", "PRO", "ENTERPRISE"):
        monkeypatch.delenv(f"BRAINENGINE_{plan}_OFFER_IDS", raising=False)
    monkeypatch.delenv("LAVA_AFFECTION_IDS", raising=False)
    modules = ("lava_webhook_server", "kristina_sfw_billing", "activation_mail")
    for name in modules:
        monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        server = importlib.import_module("lava_webhook_server")
        with closing(sqlite3.connect(db)) as conn:
            yield server.LavaWebhookHandler, conn
    finally:
        # Remove temporary imports even if the modules were absent before this test.
        for name in modules:
            sys.modules.pop(name, None)


def post(
    handler,
    *,
    event="payment.success",
    email=BUYER,
    product=PRODUCT,
    key="local-test-key",
):
    raw = json.dumps(
        {
            "eventType": event,
            "contractId": "test-contract",
            "buyer": {"email": email},
            "product": {"id": product},
        }
    ).encode()
    request = object.__new__(handler)
    request.path = "/webhook/lava"
    request.headers = {"Content-Length": str(len(raw)), "X-Api-Key": key}
    request.rfile = io.BytesIO(raw)
    request._send_json = Mock()
    request.do_POST()
    request._send_json.assert_called_once()
    return request._send_json.call_args.args


def counts(conn):
    return conn.execute(
        "SELECT (SELECT count(*) FROM subscriptions), (SELECT count(*) FROM activation_outbox)"
    ).fetchone()


def test_first_payment_queues_once_and_keeps_activation_private(webhook):
    handler, conn = webhook
    for expected in ("created", "duplicate"):
        code, body = post(handler)
        assert code == 200 and body["status"] == expected
        assert counts(conn) == (1, 1)
        email, token = conn.execute(
            "SELECT email, activation_token FROM subscriptions"
        ).fetchone()
        assert email == BUYER and token
        assert not {"email", "activation_token", "deep_link"}.intersection(body)
        assert email not in json.dumps(body) and token not in json.dumps(body)


@pytest.mark.parametrize(
    "fields, expected_code",
    [
        ({"key": "invalid-key"}, 403),
        ({"event": "payment.failed"}, 200),
        ({"email": "invalid-address"}, 400),
        ({"product": "b45776be-b9c2-4944-8314-082a6d85898b"}, 200),
    ],
)
def test_nonqualifying_webhook_never_grants_or_queues(webhook, fields, expected_code):
    handler, conn = webhook
    code, body = post(handler, **fields)
    assert code == expected_code
    if "product" in fields:
        assert body["status"] == "ignored"
    assert counts(conn) == (0, 0)
