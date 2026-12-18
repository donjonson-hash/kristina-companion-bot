from datetime import datetime, timedelta, timezone

from start_sources import SourceLog, format_report, normalize_label


def test_normalize_label():
    assert normalize_label("Reddit") == "reddit"
    assert normalize_label("vc_ru") == "vc_ru"
    assert normalize_label("sub_abc123") is None
    assert normalize_label("") is None
    assert normalize_label(None) is None
    assert normalize_label("bad label!") is None
    assert normalize_label("x" * 33) is None


def test_first_touch_and_counts(tmp_path):
    log = SourceLog(str(tmp_path / "s.db"))
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    assert log.record(1, "reddit", now=now)
    assert not log.record(1, "channel", now=now)  # первая метка остаётся
    assert log.record(2, "channel", now=now - timedelta(days=10))
    assert log.record(3, "channel", now=now)
    assert not log.record(4, "sub_token", now=now)
    assert log.counts(now=now) == [("channel", 2), ("reddit", 1)]
    assert log.counts(days=7, now=now) == [("channel", 1), ("reddit", 1)]


def test_format_report():
    text = format_report([("reddit", 2)], [], [("reddit", 2)])
    assert "reddit: 2" in text and "—" in text
