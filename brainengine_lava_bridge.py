"""BrainEngine B2B Lava.top Billing Bridge & One-Time API Key Vault (stdlib-only, zero extra RAM).

Connects Lava.top webhooks (`payment.success`, `subscription.recurring.payment.success`,
`subscription.cancelled`, `payment.refunded`, etc.) to the local BrainEngine Control Plane
(`http://127.0.0.1:8080/v1/admin/tenants`) to automatically provision, renew, rotate, and revoke
commercial `be_live_...` API keys without touching B2C `@kristinaffection_bot` entitlements.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger("brainengine_lava")

PLAN_SPECS: dict[str, dict[str, Any]] = {
    "starter": {
        "plan": "starter",
        "max_scopes": 500,
        "daily_tick_limit": 10_000,
        "drydock_guard_enabled": False,
    },
    "pro": {
        "plan": "pro",
        "max_scopes": 5_000,
        "daily_tick_limit": 100_000,
        "drydock_guard_enabled": True,
    },
    "enterprise_crc": {
        "plan": "enterprise_crc",
        "max_scopes": 100_000,
        "daily_tick_limit": 1_000_000,
        "drydock_guard_enabled": True,
    },
}

PROVISION_EVENTS: frozenset[str] = frozenset(
    {
        "payment.success",
        "subscription.recurring.payment.success",
        "subscription.activated",
    }
)

REVOKE_EVENTS: frozenset[str] = frozenset(
    {
        "payment.refunded",
        "refund.success",
        "chargeback.created",
        "subscription.expired",
        "subscription.cancelled",
        "subscription.recurring.payment.failed",
    }
)

BRIDGE_DDL = """
CREATE TABLE IF NOT EXISTS brain_lava_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    email TEXT NOT NULL,
    offer_id TEXT NOT NULL,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS brain_lava_subscriptions (
    contract_id TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    tenant_id TEXT NOT NULL UNIQUE,
    plan TEXT NOT NULL,
    offer_id TEXT NOT NULL,
    status TEXT NOT NULL,
    key_prefix TEXT NOT NULL DEFAULT '',
    pending_api_key TEXT NOT NULL DEFAULT '',
    claimed_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_brain_lava_subs_email
    ON brain_lava_subscriptions(email, contract_id);
"""


def _utc_iso() -> str:
    return dt.datetime.now(tz=dt.timezone.utc).replace(microsecond=0).isoformat()


def _parse_id_set(raw: str) -> set[str]:
    return {item.strip().lower() for item in (raw or "").split(",") if item.strip()}


def derive_b2b_tenant_id(email: str, contract_id: str) -> str:
    local_part = (email.split("@", 1)[0] if "@" in email else email).lower()
    slug = re.sub(r"[^a-z0-9]+", "", local_part)[:14] or "client"
    digest = hashlib.sha256(f"{email.strip().lower()}:{contract_id.strip()}".encode("utf-8")).hexdigest()[:8]
    return f"be_{slug}_{digest}"


class _IPRateLimiter:
    """Bounds /brainengine/claim attempts per IP (max 8 failed attempts per 300s)."""

    def __init__(self, max_failures: int = 8, window_sec: float = 300.0) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def is_allowed(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hist = [t for t in self._failures.get(ip, []) if now - t < self.window_sec]
            self._failures[ip] = hist
            return len(hist) < self.max_failures

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            hist = [t for t in self._failures.get(ip, []) if now - t < self.window_sec]
            hist.append(now)
            self._failures[ip] = hist


class BrainEngineLavaBridge:
    """Bridges Lava.top B2B webhook events to BrainEngine `/v1/admin/tenants`."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        control_plane_url: str | None = None,
        control_api_key: str | None = None,
    ) -> None:
        default_db = Path(os.getenv("BRAINENGINE_BILLING_DB", "data/brainengine_billing.sqlite3"))
        self.db_path = Path(db_path) if db_path is not None else default_db
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.control_plane_url = (
            control_plane_url or os.getenv("BRAINENGINE_CONTROL_URL", "http://127.0.0.1:8080")
        ).rstrip("/")
        self.control_api_key = (
            control_api_key if control_api_key is not None else os.getenv("BRAIN_CONTROL_API_KEY", "")
        ).strip()
        self._lock = threading.RLock()
        self.rate_limiter = _IPRateLimiter()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(BRIDGE_DDL)
                conn.commit()
            finally:
                conn.close()

    def resolve_b2b_plan(self, offer_id: str, product_title: str = "", force_b2b: bool = False) -> str | None:
        """Returns 'starter' | 'pro' | 'enterprise_crc' if offer belongs to BrainEngine, else None."""
        oid = (offer_id or "").strip().lower()
        title_l = (product_title or "").strip().lower()

        starter_ids = _parse_id_set(os.getenv("BRAINENGINE_STARTER_OFFER_IDS", ""))
        pro_ids = _parse_id_set(os.getenv("BRAINENGINE_PRO_OFFER_IDS", ""))
        ent_ids = _parse_id_set(os.getenv("BRAINENGINE_ENTERPRISE_OFFER_IDS", ""))

        if oid and oid in ent_ids:
            return "enterprise_crc"
        if oid and oid in pro_ids:
            return "pro"
        if oid and oid in starter_ids:
            return "starter"

        is_brain_title = any(kw in title_l for kw in ("brainengine", "brain engine", "neuro studio", "kristina brain"))
        if is_brain_title or force_b2b:
            if "enterprise" in title_l or "crc" in title_l or "on-prem" in title_l:
                return "enterprise_crc"
            if "pro" in title_l or "studio" in title_l:
                return "pro"
            return "starter"

        return None

    def _admin_request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.control_api_key:
            raise RuntimeError("BRAIN_CONTROL_API_KEY is not configured in webhook environment")
        url = f"{self.control_plane_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "X-API-Key": self.control_api_key,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Control Plane {method} {path} HTTP {exc.code}: {err_body}") from exc

    def _notify_admin_telegram(self, text: str) -> None:
        # Strict B2C/B2B isolation: NEVER send technical B2B alerts via @kristinaffection_bot!
        # Only send if dedicated BRAINENGINE_ALERT_BOT_TOKEN & BRAINENGINE_ALERT_CHAT_ID are set.
        token = (os.getenv("BRAINENGINE_ALERT_BOT_TOKEN") or "").strip()
        chat_id = (os.getenv("BRAINENGINE_ALERT_CHAT_ID") or "").strip()
        if not token or not chat_id:
            return
        try:
            target: int | str = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
            payload = json.dumps({"chat_id": target, "text": text}).encode("utf-8")
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=5.0).read()
        except Exception as exc:
            logger.debug("Optional admin Telegram alert skipped: %s", exc)

    def process_webhook(
        self,
        *,
        event_id: str,
        event_type: str,
        contract_id: str,
        email: str,
        offer_id: str,
        product_title: str = "",
        plan: str,
    ) -> dict[str, Any]:
        norm_email = (email or "").strip().lower()
        norm_contract = (contract_id or "").strip()
        norm_event = (event_type or "").strip().lower()
        if not norm_contract or not norm_email:
            return {"status": "ignored_missing_fields", "reason": "contractId and buyer.email are required"}

        spec = PLAN_SPECS.get(plan, PLAN_SPECS["starter"])
        now_iso = _utc_iso()

        with self._lock:
            conn = self._connect()
            try:
                dup = conn.execute(
                    "SELECT 1 FROM brain_lava_events WHERE event_id = ?", (event_id,)
                ).fetchone()
                if dup is not None:
                    return {"status": "duplicate_ignored", "event_id": event_id}

                sub_row = conn.execute(
                    "SELECT * FROM brain_lava_subscriptions WHERE contract_id = ?",
                    (norm_contract,),
                ).fetchone()

                if norm_event in PROVISION_EVENTS:
                    if sub_row is not None and str(sub_row["status"]) == "active" and str(sub_row["plan"]) == spec["plan"]:
                        # Recurring renewal on an already-active tenant: keep existing key working!
                        conn.execute(
                            "UPDATE brain_lava_subscriptions SET updated_at = ? WHERE contract_id = ?",
                            (now_iso, norm_contract),
                        )
                        conn.execute(
                            "INSERT INTO brain_lava_events VALUES (?, ?, ?, ?, ?, ?)",
                            (event_id, norm_event, norm_contract, norm_email, offer_id, now_iso),
                        )
                        conn.commit()
                        return {
                            "status": "renewed_in_place",
                            "tenant_id": str(sub_row["tenant_id"]),
                            "plan": spec["plan"],
                        }

                    tenant_id = str(sub_row["tenant_id"]) if sub_row is not None else derive_b2b_tenant_id(norm_email, norm_contract)
                    provisioned = self._admin_request(
                        "POST",
                        "/v1/admin/tenants",
                        {
                            "tenant_id": tenant_id,
                            "display_name": f"{norm_email} ({spec['plan']})",
                            "plan": spec["plan"],
                            "max_scopes": spec["max_scopes"],
                            "daily_tick_limit": spec["daily_tick_limit"],
                            "drydock_guard_enabled": spec["drydock_guard_enabled"],
                            "key_label": f"lava:{norm_contract[:12]}",
                        },
                    )
                    api_key = str(provisioned["api_key"])
                    key_prefix = str(provisioned["key_prefix"])

                    conn.execute(
                        """
                        INSERT INTO brain_lava_subscriptions (
                            contract_id, email, tenant_id, plan, offer_id, status,
                            key_prefix, pending_api_key, claimed_count, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, 0, ?, ?)
                        ON CONFLICT(contract_id) DO UPDATE SET
                            plan = excluded.plan,
                            offer_id = excluded.offer_id,
                            status = 'active',
                            key_prefix = excluded.key_prefix,
                            pending_api_key = excluded.pending_api_key,
                            claimed_count = 0,
                            updated_at = excluded.updated_at
                        """,
                        (
                            norm_contract,
                            norm_email,
                            tenant_id,
                            spec["plan"],
                            offer_id,
                            key_prefix,
                            api_key,
                            now_iso,
                            now_iso,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO brain_lava_events VALUES (?, ?, ?, ?, ?, ?)",
                        (event_id, norm_event, norm_contract, norm_email, offer_id, now_iso),
                    )
                    conn.commit()

                    if not norm_contract.startswith(("smoke-", "live-verify-")):
                        self._notify_admin_telegram(
                            f"⚡ BrainEngine B2B Sale [{spec['plan'].upper()}]\n"
                            f"Email: {norm_email}\nTenant: {tenant_id}\nOrder: {norm_contract}"
                        )
                    return {
                        "status": "provisioned",
                        "tenant_id": tenant_id,
                        "plan": spec["plan"],
                        "key_prefix": key_prefix,
                    }

                if norm_event in REVOKE_EVENTS:
                    if norm_event == "subscription.cancelled" and os.getenv("BRAINENGINE_REVOKE_ON_CANCEL", "1").strip() == "0":
                        conn.execute(
                            "INSERT INTO brain_lava_events VALUES (?, ?, ?, ?, ?, ?)",
                            (event_id, norm_event, norm_contract, norm_email, offer_id, now_iso),
                        )
                        conn.commit()
                        return {"status": "cancel_noted_grace_active", "contract_id": norm_contract}

                    if sub_row is None:
                        conn.execute(
                            "INSERT INTO brain_lava_events VALUES (?, ?, ?, ?, ?, ?)",
                            (event_id, norm_event, norm_contract, norm_email, offer_id, now_iso),
                        )
                        conn.commit()
                        return {"status": "revoke_ignored_unknown_contract", "contract_id": norm_contract}

                    tenant_id = str(sub_row["tenant_id"])
                    self._admin_request(
                        "POST",
                        f"/v1/admin/tenants/{tenant_id}/revoke",
                        {"deactivate_tenant": True},
                    )
                    conn.execute(
                        """
                        UPDATE brain_lava_subscriptions
                        SET status = 'revoked', pending_api_key = '', updated_at = ?
                        WHERE contract_id = ?
                        """,
                        (now_iso, norm_contract),
                    )
                    conn.execute(
                        "INSERT INTO brain_lava_events VALUES (?, ?, ?, ?, ?, ?)",
                        (event_id, norm_event, norm_contract, norm_email, offer_id, now_iso),
                    )
                    conn.commit()
                    return {"status": "revoked", "tenant_id": tenant_id, "event_type": norm_event}

                conn.execute(
                    "INSERT INTO brain_lava_events VALUES (?, ?, ?, ?, ?, ?)",
                    (event_id, norm_event, norm_contract, norm_email, offer_id, now_iso),
                )
                conn.commit()
                return {"status": "ignored_unhandled_event", "event_type": norm_event}
            finally:
                conn.close()

    def claim_or_rotate_key(
        self,
        *,
        email: str,
        contract_id: str,
        client_ip: str,
        rotate: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        if not self.rate_limiter.is_allowed(client_ip):
            return 429, {"error": "too_many_attempts", "detail": "Too many failed attempts. Wait 5 minutes."}

        norm_email = (email or "").strip().lower()
        norm_contract = (contract_id or "").strip()
        if not norm_email or not norm_contract:
            return 422, {"error": "missing_fields", "detail": "Both email and contract_id are required."}

        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM brain_lava_subscriptions WHERE contract_id = ?",
                    (norm_contract,),
                ).fetchone()
                if row is None or not hmac.compare_digest(str(row["email"]).lower(), norm_email):
                    self.rate_limiter.record_failure(client_ip)
                    return 404, {"error": "not_found", "detail": "No matching active order for this Email + Order ID."}

                if str(row["status"]) != "active":
                    return 403, {"error": "subscription_inactive", "detail": f"Subscription status is '{row['status']}'."}

                tenant_id = str(row["tenant_id"])
                plan = str(row["plan"])
                spec = PLAN_SPECS.get(plan, PLAN_SPECS["starter"])
                pending = str(row["pending_api_key"] or "")

                if pending and not rotate:
                    conn.execute(
                        """
                        UPDATE brain_lava_subscriptions
                        SET pending_api_key = '', claimed_count = claimed_count + 1, updated_at = ?
                        WHERE contract_id = ?
                        """,
                        (_utc_iso(), norm_contract),
                    )
                    conn.commit()
                    return 200, {
                        "status": "claimed",
                        "tenant_id": tenant_id,
                        "plan": plan,
                        "max_scopes": spec["max_scopes"],
                        "daily_tick_limit": spec["daily_tick_limit"],
                        "api_key": pending,
                        "key_prefix": str(row["key_prefix"]),
                    }

                if not rotate:
                    return 200, {
                        "status": "already_claimed",
                        "tenant_id": tenant_id,
                        "plan": plan,
                        "key_prefix": str(row["key_prefix"]),
                        "detail": "API key was already viewed once. Set rotate=true to revoke the old key and issue a new one.",
                    }

                # Rotate: revoke existing keys and issue a fresh one-time key immediately
                self._admin_request("POST", f"/v1/admin/tenants/{tenant_id}/revoke", {"deactivate_tenant": False})
                provisioned = self._admin_request(
                    "POST",
                    "/v1/admin/tenants",
                    {
                        "tenant_id": tenant_id,
                        "display_name": f"{norm_email} ({plan})",
                        "plan": spec["plan"],
                        "max_scopes": spec["max_scopes"],
                        "daily_tick_limit": spec["daily_tick_limit"],
                        "drydock_guard_enabled": spec["drydock_guard_enabled"],
                        "key_label": f"rotated:{int(time.time())}",
                    },
                )
                new_key = str(provisioned["api_key"])
                new_prefix = str(provisioned["key_prefix"])
                conn.execute(
                    """
                    UPDATE brain_lava_subscriptions
                    SET key_prefix = ?, pending_api_key = '', claimed_count = claimed_count + 1, updated_at = ?
                    WHERE contract_id = ?
                    """,
                    (new_prefix, _utc_iso(), norm_contract),
                )
                conn.commit()
                return 200, {
                    "status": "rotated",
                    "tenant_id": tenant_id,
                    "plan": plan,
                    "max_scopes": spec["max_scopes"],
                    "daily_tick_limit": spec["daily_tick_limit"],
                    "api_key": new_key,
                    "key_prefix": new_prefix,
                }
            finally:
                conn.close()


CLAIM_PORTAL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BrainEngine Cloud — Claim API Key</title>
<style>
  :root { color-scheme: dark; }
  body { margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; background: #090d16; color: #e2e8f0; display: flex; min-height: 100vh; align-items: center; justify-content: center; padding: 20px; }
  .card { width: 100%; max-width: 520px; background: #111827; border: 1px solid #1f2937; border-radius: 16px; padding: 28px; box-shadow: 0 20px 50px rgba(0,0,0,.45); }
  h1 { margin: 0 0 8px; font-size: 22px; color: #f8fafc; }
  p { margin: 0 0 20px; font-size: 14px; line-height: 1.5; color: #94a3b8; }
  label { display: block; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: .05em; color: #cbd5e1; margin-bottom: 6px; }
  input { width: 100%; box-sizing: border-box; padding: 11px 13px; border-radius: 10px; border: 1px solid #334155; background: #0b1120; color: #f8fafc; font-size: 14px; margin-bottom: 16px; }
  .row { display: flex; gap: 10px; }
  button { flex: 1; padding: 12px 16px; border-radius: 10px; border: 0; font-weight: 600; font-size: 14px; cursor: pointer; background: #2563eb; color: #fff; }
  button.sec { background: #1e293b; color: #cbd5e1; border: 1px solid #334155; }
  pre { background: #050811; border: 1px solid #1e293b; border-radius: 10px; padding: 14px; overflow-x: auto; font-size: 13px; color: #38bdf8; margin-top: 18px; display: none; white-space: pre-wrap; word-break: break-all; }
  .foot { margin-top: 18px; font-size: 12px; color: #64748b; text-align: center; }
</style>
</head>
<body>
  <div class="card">
    <h1>BrainEngine Cloud — API Key Vault</h1>
    <p>Enter the email used at checkout and your Lava.top Order / Contract ID to retrieve or rotate your <code>be_live_...</code> key.</p>
    <label for="email">Checkout Email</label>
    <input id="email" type="email" placeholder="you@company.com" autocomplete="email">
    <label for="cid">Lava.top Contract / Order ID</label>
    <input id="cid" type="text" placeholder="e.g. 10bf0e6d-bf78-47ec-9867-...">
    <div class="row">
      <button onclick="submitClaim(false)">Claim API Key</button>
      <button class="sec" onclick="submitClaim(true)">Rotate Key</button>
    </div>
    <pre id="out"></pre>
    <div class="foot">Lavalane LTD · One-time zero-plaintext key vault</div>
  </div>
<script>
const params = new URLSearchParams(location.search);
if (params.get('email')) document.getElementById('email').value = params.get('email');
if (params.get('contract_id')) document.getElementById('cid').value = params.get('contract_id');
async function submitClaim(rotate) {
  const out = document.getElementById('out');
  out.style.display = 'block';
  out.textContent = 'Verifying entitlement...';
  const r = await fetch('/brainengine/claim', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      email: document.getElementById('email').value.trim(),
      contract_id: document.getElementById('cid').value.trim(),
      rotate: rotate
    })
  });
  const data = await r.json();
  if (data.api_key) {
    out.textContent =
      `STATUS: ${data.status.toUpperCase()} (${data.plan})\\n` +
      `TENANT: ${data.tenant_id}\\n` +
      `X-API-KEY (save now — shown once):\\n${data.api_key}\\n\\n` +
      `Quick check:\\ncurl -H "X-API-Key: ${data.api_key}" /v1/tenant/usage`;
  } else {
    out.textContent = JSON.stringify(data, null, 2);
  }
}
</script>
</body>
</html>
"""
