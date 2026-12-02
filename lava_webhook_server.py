"""Lightweight Lava.top webhook receiver for @krististigai_bot (stdlib HTTP server, zero extra deps).

Run alongside `bot.py` on Timeweb (behind Nginx/Caddy HTTPS) or port the POST handler to Cloudflare Workers.
Environment variables:
  LAVA_WEBHOOK_SECRET        - Secret configured in Lava.top Integrations -> Webhooks (header X-Api-Key)
  KRISTINA_ENTITLEMENTS_DB   - Shared SQLite WAL path (default: database/kristina_entitlements.db)
  KRISTINA_BOT_USERNAME      - Bot handle without @ (default: krististigai_bot)
  LAVA_WEBHOOK_HOST          - Bind host (default: 127.0.0.1)
  LAVA_WEBHOOK_PORT          - Bind port (default: 8091)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from kristina_sfw_billing import EntitlementStore, verify_lava_webhook_secret

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("lava_webhook")

WEBHOOK_SECRET = os.getenv("LAVA_WEBHOOK_SECRET", "")
STORE = EntitlementStore()


def _extract_event_id(payload: dict, raw_body: bytes) -> str:
    contract_id = str(payload.get("contractId") or payload.get("id") or "")
    event_type = str(payload.get("eventType") or "")
    timestamp = str(payload.get("timestamp") or "")
    if contract_id and event_type:
        return f"{event_type}:{contract_id}:{timestamp}"
    return hashlib.sha256(raw_body).hexdigest()


class LavaWebhookHandler(BaseHTTPRequestHandler):
    def _send_json(self, status_code: int, body: dict) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._send_json(200, {"ok": True, "service": "kristina-lava-webhook"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/webhook/lava":
            self._send_json(404, {"error": "not_found"})
            return

        provided_secret = self.headers.get("X-Api-Key") or self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not verify_lava_webhook_secret(provided_secret, WEBHOOK_SECRET):
            logger.warning("Rejected Lava.top webhook with invalid secret")
            self._send_json(403, {"error": "invalid_signature"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            payload = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid_json"})
            return

        event_type = str(payload.get("eventType") or "")
        buyer = payload.get("buyer") or {}
        product = payload.get("product") or {}
        email = str(buyer.get("email") or payload.get("email") or "")
        offer_id = str(product.get("id") or payload.get("offerId") or "")
        event_id = _extract_event_id(payload, raw_body)

        result = STORE.record_lava_webhook(
            event_id=event_id,
            event_type=event_type,
            email=email,
            offer_id=offer_id,
        )
        logger.info("Processed Lava webhook event=%s type=%s result=%s", event_id, event_type, result.get("status"))
        self._send_json(200, result)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        logger.debug(format, *args)


def main() -> None:
    if not WEBHOOK_SECRET:
        raise RuntimeError("Set LAVA_WEBHOOK_SECRET before starting the webhook server.")
    host = os.getenv("LAVA_WEBHOOK_HOST", "127.0.0.1")
    port = int(os.getenv("LAVA_WEBHOOK_PORT", "8091"))
    server = ThreadingHTTPServer((host, port), LavaWebhookHandler)
    logger.info("Lava.top webhook server listening on http://%s:%d/webhook/lava", host, port)
    server.serve_forever()


if __name__ == "__main__":
    main()