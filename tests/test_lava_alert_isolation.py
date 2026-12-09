"""B2B BrainEngine alerts never go through @kristinaffection_bot (production hand edit, 2026-12-09)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import brainengine_lava_bridge as bridge_mod  # noqa: E402
from brainengine_lava_bridge import BrainEngineLavaBridge  # noqa: E402


class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"{}"


def _capture(monkeypatch):
    sent = []

    def fake_urlopen(req, timeout=None):
        sent.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return _Resp()

    monkeypatch.setattr(bridge_mod.urllib.request, "urlopen", fake_urlopen)
    return sent


def _bridge(tmp_path):
    return BrainEngineLavaBridge(db_path=tmp_path / "billing.sqlite3", control_plane_url="http://127.0.0.1:9", control_api_key="k")


def test_no_alert_without_the_dedicated_alert_bot(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPANION_TELEGRAM_TOKEN", "111:companion")
    monkeypatch.setenv("KRISTINA_ADMIN_IDS", "42")
    monkeypatch.delenv("BRAINENGINE_ALERT_BOT_TOKEN", raising=False)
    monkeypatch.delenv("BRAINENGINE_ALERT_CHAT_ID", raising=False)
    sent = _capture(monkeypatch)
    _bridge(tmp_path)._notify_admin_telegram("sale")
    assert sent == []  # the companion bot is never used for B2B alerts


def test_alert_goes_only_to_the_dedicated_bot_and_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPANION_TELEGRAM_TOKEN", "111:companion")
    monkeypatch.setenv("BRAINENGINE_ALERT_BOT_TOKEN", "222:alerts")
    monkeypatch.setenv("BRAINENGINE_ALERT_CHAT_ID", "-100500")
    sent = _capture(monkeypatch)
    _bridge(tmp_path)._notify_admin_telegram("sale")
    assert len(sent) == 1
    url, body = sent[0]
    assert "bot222:alerts/" in url and "companion" not in url
    assert body == {"chat_id": -100500, "text": "sale"}


def test_channel_username_chat_id_is_kept_as_text(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAINENGINE_ALERT_BOT_TOKEN", "222:alerts")
    monkeypatch.setenv("BRAINENGINE_ALERT_CHAT_ID", "@brainengine_alerts")
    sent = _capture(monkeypatch)
    _bridge(tmp_path)._notify_admin_telegram("sale")
    assert sent[0][1]["chat_id"] == "@brainengine_alerts"
