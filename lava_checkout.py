"""Create Kristina monthly invoices. Only authenticated Lava webhooks can grant access."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlsplit
from uuid import UUID

from activation_mail import Mailer, valid_address

log = logging.getLogger("lava_checkout")
PRODUCT_ID = "10bf0e6d-bf78-47ec-9867-700aab517aee"
OFFER_ID = "40ecb8fb-43d4-4588-b303-a3099b25be34"
ORIGINS = {"https://kristinaffection.love", "https://www.kristinaffection.love"}
MAX_BODY = 2048
MAX_RESPONSE = 65536


def invoice_fields(data: dict) -> dict:
    """The browser cannot choose the amount, offer, return URL or billing interval."""
    if (
        not isinstance(data, dict)
        or data.keys() - {"email", "currency", "language", "method", "promo_code"}
        or not all(isinstance(v, str) for v in data.values())
    ):
        raise ValueError
    email = data.get("email", "").strip()
    currency = data.get("currency")
    language = data.get("language")
    method = data.get("method")
    promo = data.get("promo_code", "")
    if (
        not valid_address(email)
        or currency not in {"RUB", "EUR", "USD"}
        or language not in {"ru", "en"}
        or method not in {"card", "paypal"}
        or (method == "paypal" and currency == "RUB")
        or len(promo) > 64
        or (promo and not promo.isprintable())
    ):
        raise ValueError
    fields = {
        "email": email,
        "offerId": OFFER_ID,
        "currency": currency,
        "periodicity": "MONTHLY",
        "buyerLanguage": language.upper(),
    }
    # For cards use the currency's default provider. Do not hard-code a processor.
    if method == "paypal":
        fields["paymentProvider"] = "PAYPAL"
    if promo.strip():
        fields["promoCode"] = promo.strip()
    return fields


def create_invoice(fields: dict, api_key: str) -> tuple[int, bytes]:
    # No redirects, automatic retries, environment proxies or client-controlled endpoints.
    conn = HTTPSConnection("gate.lava.top", timeout=12)
    try:
        conn.request(
            "POST",
            "/api/v3/invoice",
            json.dumps(fields).encode("utf-8"),
            {
                "X-Api-Key": api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        reply = conn.getresponse()
        return reply.status, reply.read(MAX_RESPONSE + 1)
    finally:
        conn.close()


def payment_url(raw: bytes, currency: str) -> str:
    if len(raw) > MAX_RESPONSE:
        raise ValueError
    invoice = json.loads(raw)
    if (
        not isinstance(invoice, dict)
        or not invoice.get("id")
        or not isinstance(invoice["id"], str)
    ):
        raise ValueError
    UUID(invoice["id"])
    total = invoice.get("amountTotal")
    if total is not None and (
        not isinstance(total, dict) or total.get("currency") != currency
    ):
        raise ValueError
    # The authenticated API can return a provider's own widget, not only a lava.top URL.
    url = invoice.get("paymentUrl")
    if (
        not isinstance(url, str)
        or len(url) > 8192
        or not url.startswith("https://")
        or not url.isascii()
        or re.search(r"[\\\x00-\x20\x7f]", url)
    ):
        raise ValueError
    target = urlsplit(url)
    if (
        target.username is not None
        or target.port not in (443, None)
        or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", target.hostname or "")
    ):
        raise ValueError
    return url


class Checkout:
    """One ThreadingHTTPServer process. Bound outgoing requests even for forged origins."""

    def __init__(self, webhook_secret: str, allowed_ids: set[str]):
        key = os.getenv("LAVA_API_KEY", "").strip()
        self._key = key
        self.ready = bool(
            webhook_secret
            and key
            and key != webhook_secret
            and "*" not in key
            and key.isascii()
            and key.isprintable()
            and " " not in key
            and {PRODUCT_ID, OFFER_ID} <= allowed_ids
        )
        try:
            Mailer.from_env()
        except (KeyError, ValueError):
            self.ready = False
        self._lock = threading.Lock()
        self._attempts: list[tuple[float, str, bytes]] = []
        self._slots = threading.BoundedSemaphore(6)

    def _reserve(self, ip: str, email: str) -> int:
        # Keep only one minute of attempts. Never retain payment URLs or raw addresses.
        fingerprint = hashlib.sha256(email.lower().encode()).digest()
        with self._lock:
            now = time.monotonic()
            self._attempts = [r for r in self._attempts if r[0] > now - 60]
            if (
                len(self._attempts) >= 90
                or sum(addr == ip for _, addr, _ in self._attempts) >= 8
            ):
                return 429
            if any(
                t > now - 20 and buyer == fingerprint for t, _, buyer in self._attempts
            ):
                return 409
            self._attempts.append((now, ip, fingerprint))
        return 0

    def start(self, data: dict, ip: str) -> tuple[int, dict]:
        if not self.ready:
            return 503, {"error": "checkout_disabled"}
        try:
            fields = invoice_fields(data)
        except ValueError:
            return 400, {"error": "invalid_checkout"}
        if not self._slots.acquire(blocking=False):
            return 429, {"error": "busy"}
        try:
            blocked = self._reserve(ip, fields["email"])
            if blocked:
                return blocked, {"error": "retry_later"}
            status, raw = create_invoice(fields, self._key)
            if status != 201:
                log.warning("Lava invoice rejected HTTP %d", status)
                code = {400: 422, 422: 422, 429: 429, 401: 503, 403: 503}.get(
                    status, 502
                )
                return code, {"error": "invoice_rejected"}
            url = payment_url(raw, fields["currency"])
            log.info("Lava checkout invoice created currency=%s", fields["currency"])
            return 201, {"payment_url": url}
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            log.warning("Lava checkout unavailable (%s)", type(exc).__name__)
            return 502, {"error": "invoice_unavailable"}
        finally:
            self._slots.release()
