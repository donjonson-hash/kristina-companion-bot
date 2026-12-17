"""Run the real HTTP handlers without binding sockets or contacting a provider."""

import importlib
import io
import json
import sqlite3
import sys
from contextlib import closing
from email.parser import BytesParser
from email.policy import HTTP
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

import lava_checkout as api

ORIGIN = "https://kristinaffection.love"
BUYER = "buyer+kr@example.org"
ORDER = {"email": BUYER, "currency": "RUB", "language": "ru", "method": "card"}
URL = "https://example.org/checkout?invoice=123&key=test"
ID = "c5a0cacc-3453-44b0-9532-aa492f1ba191"
INVOICE = {
    "id": ID,
    "paymentUrl": URL,
    "status": "new",
    "amountTotal": {"currency": "RUB", "amount": 983.38},
}


@pytest.fixture
def server(monkeypatch, tmp_path):
    settings = {
        "LAVA_API_KEY": "provider-test",
        "LAVA_WEBHOOK_SECRET": "receiver-test",
        "KRISTINA_ENTITLEMENTS_DB": str(tmp_path / "billing.db"),
        "BRAINENGINE_BILLING_DB": str(tmp_path / "brain.db"),
        "COMPANION_BOT_USERNAME": "kristinaffection_bot",
        "ACTIVATION_SMTP_HOST": "smtp.resend.com",
        "ACTIVATION_SMTP_PORT": "465",
        "ACTIVATION_SMTP_FROM": "support@kristinaffection.love",
        "ACTIVATION_SMTP_USER": "resend",
        "ACTIVATION_SMTP_PASSWORD": "smtp-test",
    }
    for k, v in settings.items():
        monkeypatch.setenv(k, v)
    for k in (
        "LAVA_AFFECTION_IDS",
        "KRISTINA_ADMIN_IDS",
        "BRAINENGINE_PRO_OFFER_IDS",
        "BRAINENGINE_ENTERPRISE_OFFER_IDS",
        "BRAINENGINE_STARTER_OFFER_IDS",
    ):
        monkeypatch.delenv(k, raising=False)
    modules = (
        "lava_webhook_server",
        "kristina_sfw_billing",
        "activation_mail",
        "lava_checkout",
    )
    for name in modules:
        monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        srv = importlib.import_module("lava_webhook_server")
        client = MagicMock()
        monkeypatch.setattr(sys.modules["lava_checkout"], "HTTPSConnection", client)
        reply = client.return_value.getresponse.return_value
        reply.status = 201
        reply.read.return_value = json.dumps(INVOICE).encode()
        yield srv, client, reply
    finally:
        for name in modules:
            sys.modules.pop(name, None)


def request(
    srv,
    data=None,
    *,
    method="POST",
    path="/checkout/lava",
    origin=ORIGIN,
    content_type="application/json",
    secret=None,
):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    headers = {
        "Host": "lava.kristinaffection.love",
        "Content-Type": content_type,
        "Content-Length": str(len(body)),
        "Connection": "close",
    }
    if origin:
        headers["Origin"] = origin
    if secret:
        headers["X-Api-Key"] = secret
    if method == "OPTIONS":
        headers["Access-Control-Request-Method"] = "POST"
        headers["Access-Control-Request-Headers"] = "content-type"
    raw = f"{method} {path} HTTP/1.1\r\n" + "".join(
        f"{k}: {v}\r\n" for k, v in headers.items()
    )
    h = object.__new__(srv.LavaWebhookHandler)
    h.client_address = ("127.0.0.1", 12456)
    h.rfile = io.BytesIO(raw.encode() + b"\r\n" + body)
    h.wfile = io.BytesIO()
    h.handle_one_request()
    status, rest = h.wfile.getvalue().split(b"\r\n", 1)
    message = BytesParser(policy=HTTP).parsebytes(rest)
    return int(status.split()[1]), message, json.loads(message.get_payload())


@pytest.mark.parametrize(
    "currency,method,language",
    [
        ("RUB", "card", "ru"),
        ("USD", "card", "en"),
        ("EUR", "card", "ru"),
        ("USD", "paypal", "ru"),
        ("EUR", "paypal", "en"),
    ],
)
def test_invoice_to_activation(server, monkeypatch, currency, method, language, caplog):
    srv, client, reply = server
    reply.read.return_value = json.dumps(
        dict(INVOICE, amountTotal={"currency": currency, "amount": 11})
    ).encode()
    mail = sys.modules["activation_mail"]
    smtp = MagicMock()
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", smtp)
    order = dict(
        ORDER, currency=currency, method=method, language=language, promo_code="PRO10"
    )
    code, headers, result = request(srv, order)
    assert code == 201 and result == {"payment_url": URL}
    assert (
        headers["Access-Control-Allow-Origin"] == ORIGIN
        and headers["Cache-Control"] == "no-store"
    )
    client.assert_called_once_with("gate.lava.top", timeout=12)
    conn = client.return_value
    verb, path, raw, auth = conn.request.call_args.args
    assert (verb, path, auth["X-Api-Key"]) == (
        "POST",
        "/api/v3/invoice",
        "provider-test",
    )
    expected = {
        "email": BUYER,
        "currency": currency,
        "periodicity": "MONTHLY",
        "offerId": "40ecb8fb-43d4-4588-b303-a3099b25be34",
        "buyerLanguage": language.upper(),
        "promoCode": "PRO10",
    }
    if method == "paypal":
        expected["paymentProvider"] = "PAYPAL"
    assert json.loads(raw) == expected
    conn.close.assert_called_once()
    assert request(srv, order)[0] == 409
    client.assert_called_once()
    db = srv.STORE.db_path
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT count(*) FROM subscriptions").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM activation_outbox").fetchone()[0] == 0

    def event(data, secret="receiver-test"):
        return request(srv, data, path="/webhook/lava", origin=None, secret=secret)

    paid = {
        "eventType": "payment.success",
        "contractId": ID,
        "product": {
            "id": "10bf0e6d-bf78-47ec-9867-700aab517aee",
            "title": "Kristina Affection Pro",
        },
        "buyer": {"email": BUYER},
        "status": "subscription-active",
        "currency": currency,
        "amount": 11,
        "timestamp": "2026-12-17T08:44:32Z",
    }
    assert event(paid, "provider-test")[0] == 403
    assert event(dict(paid, eventType="payment.failed"))[2] == {"status": "ignored"}
    assert not mail.deliver_one(db, mail.Mailer.from_env())
    code, headers, body = event(paid)
    assert code == 200 and body == {"status": "created"}
    assert "Access-Control-Allow-Origin" not in headers
    assert event(dict(paid, timestamp="2026-12-17T08:46:32Z"))[2] == {
        "status": "duplicate"
    }
    assert mail.deliver_one(db, mail.Mailer.from_env())
    assert not mail.deliver_one(db, mail.Mailer.from_env())
    smtp.return_value.send_message.assert_called_once()
    message = smtp.return_value.send_message.call_args.args[0]
    assert message["To"] == BUYER and message["From"] == "support@kristinaffection.love"
    (link,) = [
        line
        for line in message.get_content().splitlines()
        if line.startswith("https://")
    ]
    url = urlsplit(link)
    assert (url.hostname, url.path) == ("t.me", "/kristinaffection_bot")
    (arg,) = parse_qs(url.query)["start"]
    assert arg.startswith("sub_") and len(arg) <= 64
    assert srv.STORE.redeem_activation_token(10, arg)[0] and srv.STORE.is_pro(10)
    assert not srv.STORE.redeem_activation_token(11, arg)[0] and not srv.STORE.is_pro(
        11
    )
    assert event(
        dict(
            paid,
            eventType="subscription.recurring.payment.success",
            contractId="second",
            parentContractId=ID,
        )
    )[2] == {"status": "renewed"}
    assert not mail.deliver_one(db, mail.Mailer.from_env())
    for value in (BUYER, URL, "provider-test", arg):
        assert value not in caplog.text


def test_preflight_scope_and_disallowed_origins(server):
    srv, client, _ = server
    code, headers, _ = request(srv, method="OPTIONS")
    assert code == 200 and headers["Access-Control-Allow-Origin"] == ORIGIN
    assert headers["Access-Control-Allow-Headers"] == "Content-Type"
    assert request(srv, method="OPTIONS", path="/webhook/lava")[0] == 404
    for origin in (None, "null", ORIGIN + ".example.org"):
        code, headers, _ = request(srv, ORDER, origin=origin)
        assert code == 403 and "Access-Control-Allow-Origin" not in headers
    assert request(srv, ORDER, content_type="text/plain")[0] == 415
    assert request(srv, b"a" * 2049)[0] == 413
    client.assert_not_called()


def test_unsafe_or_incomplete_checkout_rejected(server):
    srv, client, _ = server
    for bad in (
        None,
        [],
        b"{",
        {},
        {"amount": 0},
        {"offerId": ID},
        {"currency": "ABC"},
        {"method": "paypal"},
        {"method": "crypto"},
        {"periodicity": "ONE_TIME"},
        {"email": "bad"},
        {"email": ["no"]},
        {"promo_code": "X\r\nY"},
        {"language": "fr"},
        {"successful_return_url": "https://example.org"},
    ):
        order = {**ORDER, **bad} if bad and isinstance(bad, dict) else bad
        assert request(srv, order)[0] == 400
    client.assert_not_called()


def test_no_key_no_invoice_or_direct_fallback(server, monkeypatch):
    srv, client, _ = server
    for key in ("", "receiver-test", "abc***xyz"):
        monkeypatch.setenv("LAVA_API_KEY", key)
        srv.CHECKOUT = srv.Checkout(srv.WEBHOOK_SECRET, srv.AFFECTION_IDS)
        assert request(srv, method="GET", path="/health")[2]["checkout_ready"] is False
        assert request(srv, ORDER)[0] == 503
    client.assert_not_called()


def test_timeout_does_not_retry_or_leak(server, caplog):
    srv, client, _ = server
    client.return_value.getresponse.side_effect = TimeoutError("provider-test " + BUYER)
    code, _, body = request(srv, ORDER)
    assert code == 502 and body == {"error": "invoice_unavailable"}
    assert request(srv, ORDER)[0] == 409
    client.return_value.request.assert_called_once()
    client.return_value.close.assert_called_once()
    assert BUYER not in caplog.text and "provider-test" not in caplog.text


def test_abuse_limit_and_no_provider_error_disclosure(server):
    srv, client, reply = server
    reply.read.return_value = b'{"error":"private details"}'
    for i, (status, expected) in enumerate(
        [
            (301, 502),
            (400, 422),
            (401, 503),
            (403, 503),
            (429, 429),
            (500, 502),
            (201, 502),
            (422, 422),
        ]
    ):
        reply.status = status
        code, _, body = request(srv, dict(ORDER, email=f"user{i}@example.org"))
        assert code == expected and "private" not in str(body)
    assert request(srv, ORDER)[0] == 429
    assert client.call_count == 8


@pytest.mark.parametrize(
    "bad",
    [
        {"paymentUrl": u}
        for u in (
            None,
            "http://example.org",
            "javascript:alert(1)",
            "https://a@example.org",
            "https://127.0.0.1",
            "https://example.org:90",
            "https://example.org/\nunsafe",
            "https://example.org\\@invalid.test",
        )
    ]
    + [{"id": ""}, {"amountTotal": {"currency": "USD"}}],
)
def test_invalid_invoice_response(bad):
    with pytest.raises(ValueError):
        api.payment_url(json.dumps({**INVOICE, **bad}).encode(), "RUB")
