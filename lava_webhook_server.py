"""Lightweight Lava.top webhook receiver for @kristinaffection_bot + BrainEngine B2B Cloud.

Routes:
  GET  /health               - Service health check
  POST /checkout/lava        - Create a monthly Kristina Affection invoice
  POST /webhook/lava         - Unified Lava.top webhook (routes BrainEngine offers to BrainEngineLavaBridge,
                               known Affection products to B2C EntitlementStore)
  POST /webhook/brainengine  - Dedicated BrainEngine B2B Lava.top webhook endpoint
  GET  /brainengine/claim    - Self-serve one-time API key claim & rotation portal
  POST /brainengine/claim    - JSON API to claim or rotate `be_live_...` key via (email + contractId)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from activation_mail import start_mailer, valid_address
from brainengine_lava_bridge import CLAIM_PORTAL_HTML, BrainEngineLavaBridge
from kristina_sfw_billing import EntitlementStore, verify_lava_webhook_secret
from lava_checkout import MAX_BODY, OFFER_ID, ORIGINS, PRODUCT_ID, Checkout

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("lava_webhook")

WEBHOOK_SECRET = os.getenv("LAVA_WEBHOOK_SECRET", "")
# Product and monthly offer configured on the server. Never grant Pro for an unrelated sale.
AFFECTION_IDS = {
    item.strip().lower() for item in os.getenv(
        "LAVA_AFFECTION_IDS",
        f"{PRODUCT_ID},{OFFER_ID}",
    ).split(",") if item.strip()
}
CHECKOUT = Checkout(WEBHOOK_SECRET, AFFECTION_IDS)
STORE = EntitlementStore()
BRAIN_BRIDGE = BrainEngineLavaBridge()


def _extract_event_id(payload: dict, raw_body: bytes) -> str:
    contract_id = str(payload.get("contractId") or payload.get("id") or "")
    event_type = str(payload.get("eventType") or "")
    timestamp = str(payload.get("timestamp") or "")
    if contract_id and event_type:
        return f"{event_type}:{contract_id}:{timestamp}"
    return hashlib.sha256(raw_body).hexdigest()


class LavaWebhookHandler(BaseHTTPRequestHandler):
    def _client_ip(self) -> str:
        cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            return cf_ip
        xff = (self.headers.get("X-Forwarded-For") or "").split(",", 1)[0].strip()
        if xff:
            return xff
        return str(self.client_address[0]) if self.client_address else "unknown"

    def _send_json(self, status_code: int, body: dict, *, checkout: bool = False) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        if checkout:
            self.send_header("Vary", "Origin")
            origin = self.headers.get("Origin")
            if origin in ORIGINS:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
            if status_code in (409, 429):
                self.send_header("Retry-After", "20" if status_code == 409 else "60")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _send_html(self, status_code: int, html_text: str) -> None:
        encoded = html_text.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_OPTIONS(self) -> None:
        if self.path != "/checkout/lava":
            self._send_json(404, {"error": "not_found"})
        elif (self.headers.get("Origin") not in ORIGINS
              or self.headers.get("Access-Control-Request-Method") != "POST"):
            self._send_json(403, {"error": "forbidden"}, checkout=True)
        else:
            self._send_json(200, {}, checkout=True)

    def _checkout(self) -> tuple[int, dict]:
        if self.headers.get("Origin") not in ORIGINS:
            return 403, {"error": "forbidden"}
        if self.headers.get_content_type() != "application/json":
            return 415, {"error": "expected_json"}
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            return 400, {"error": "invalid_length"}
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_BODY:
                return 413, {"error": "invalid_size"}
            raw = self.rfile.read(length)
            if len(raw) != length:
                return 400, {"error": "short_body"}
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            return 400, {"error": "invalid_json"}
        return CHECKOUT.start(data, self._client_ip())

    def do_GET(self) -> None:
        clean_path = self.path.split("?", 1)[0].rstrip("/")
        if clean_path == "/health":
            self._send_json(200, {
                "ok": True, "service": "kristina-lava-webhook", "b2b_bridge": True,
                "checkout_ready": CHECKOUT.ready,
            })
            return
        if clean_path == "/brainengine/claim":
            self._send_html(200, CLAIM_PORTAL_HTML)
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if self.path == "/checkout/lava":
            self._send_json(*self._checkout(), checkout=True)
            return
        clean_path = self.path.split("?", 1)[0].rstrip("/")

        if clean_path == "/brainengine/claim":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 16_384:
                    self._send_json(413, {"error": "payload_too_large"})
                    return
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"error": "invalid_json"})
                return

            status_code, resp_body = BRAIN_BRIDGE.claim_or_rotate_key(
                email=str(body.get("email") or ""),
                contract_id=str(body.get("contract_id") or ""),
                client_ip=self._client_ip(),
                rotate=bool(body.get("rotate", False)),
            )
            self._send_json(status_code, resp_body)
            return

        if clean_path not in ("/webhook/lava", "/webhook/brainengine"):
            self._send_json(404, {"error": "not_found"})
            return

        provided_secret = (
            self.headers.get("X-Api-Key")
            or self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        )
        if not verify_lava_webhook_secret(provided_secret, WEBHOOK_SECRET):
            logger.warning("Rejected Lava.top webhook with invalid secret on %s", clean_path)
            self._send_json(403, {"error": "invalid_signature"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            payload = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid_json"})
            return

        if not isinstance(payload, dict) or any(
            payload.get(key) is not None and not isinstance(payload[key], dict)
            for key in ("buyer", "product")
        ):
            self._send_json(400, {"error": "invalid_payload"})
            return

        event_type = str(payload.get("eventType") or "")
        buyer = payload.get("buyer") or {}
        product = payload.get("product") or {}
        email = str(buyer.get("email") or payload.get("email") or "")
        offer_obj = payload.get("offer") if isinstance(payload.get("offer"), dict) else {}
        cand_ids = [
            str(x).strip()
            for x in (
                payload.get("offerId"),
                offer_obj.get("id"),
                product.get("id"),
                payload.get("productId"),
            )
            if x
        ]
        offer_id = cand_ids[0] if cand_ids else ""
        product_title = str(product.get("title") or payload.get("productTitle") or "")
        contract_id = str(payload.get("contractId") or payload.get("id") or "")
        event_id = _extract_event_id(payload, raw_body)

        matched_b2b_plan = None
        for cid in cand_ids:
            matched_b2b_plan = BRAIN_BRIDGE.resolve_b2b_plan(cid, "", force_b2b=False)
            if matched_b2b_plan is not None:
                offer_id = cid
                break
        if matched_b2b_plan is None:
            matched_b2b_plan = BRAIN_BRIDGE.resolve_b2b_plan(
                offer_id,
                product_title,
                force_b2b=(clean_path == "/webhook/brainengine"),
            )
        if matched_b2b_plan is not None:
            try:
                b2b_res = BRAIN_BRIDGE.process_webhook(
                    event_id=event_id,
                    event_type=event_type,
                    contract_id=contract_id,
                    email=email,
                    offer_id=offer_id,
                    product_title=product_title,
                    plan=matched_b2b_plan,
                )
            except Exception as exc:  # noqa: BLE001 - isolate the B2B control plane
                logger.error("BrainEngine B2B webhook error (%s): %s", event_id, exc)
                self._send_json(502, {"error": "control_plane_provisioning_failed", "detail": str(exc)})
                return

            logger.info(
                "Processed BrainEngine B2B Lava webhook event=%s type=%s plan=%s result=%s",
                event_id,
                event_type,
                matched_b2b_plan,
                b2b_res.get("status"),
            )
            self._send_json(200, b2b_res)
            return

        if event_type not in {
            "payment.success", "subscription.recurring.payment.success",
            "subscription.cancelled", "subscription.recurring.payment.failed",
        }:
            self._send_json(200, {"status": "ignored"})
            return
        if not any(cid.lower() in AFFECTION_IDS for cid in cand_ids):
            logger.warning("Lava event for unrecognised product, no Affection grant")
            self._send_json(200, {"status": "ignored"})
            return
        if not contract_id.strip() or not valid_address(email.strip()):
            self._send_json(400, {"error": "missing_contract_or_invalid_buyer"})
            return

        # A first payment remains the same even if a retry has a new timestamp.
        if event_type == "payment.success":
            event_id = f"payment.success:{contract_id}:"

        result = STORE.record_lava_webhook(
            event_id=event_id,
            event_type=event_type,
            email=email,
            offer_id=offer_id,
        )
        logger.info("Processed B2C Lava webhook type=%s result=%s", event_type, result["status"])
        self._send_json(200, {"status": result["status"]})

    def log_message(self, format: str, *args) -> None:
        logger.debug(format, *args)


def main() -> None:
    if not WEBHOOK_SECRET:
        raise RuntimeError("Set LAVA_WEBHOOK_SECRET before starting the webhook server.")
    host = os.getenv("LAVA_WEBHOOK_HOST", "127.0.0.1")
    port = int(os.getenv("LAVA_WEBHOOK_PORT", "8091"))
    server = ThreadingHTTPServer((host, port), LavaWebhookHandler)
    logger.info("Lava.top webhook server (B2C + BrainEngine B2B) listening on http://%s:%d", host, port)
    start_mailer(STORE.db_path)
    server.serve_forever()


if __name__ == "__main__":
    main()
