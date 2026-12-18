from channel_promo import OncePerDay, channel_button, limit_nudge_text


def test_no_button_without_url():
    assert channel_button("ru", url="") is None
    assert channel_button("en", url="   ") is None


def test_button_text_by_language():
    assert channel_button("ru", url="https://t.me/x") == {"text": "Мой дневник 📓", "url": "https://t.me/x"}
    assert channel_button("en", url="https://t.me/x")["text"] == "My diary 📓"


def test_nudge_text_by_language():
    assert "дневник" in limit_nudge_text("ru")
    assert "diary" in limit_nudge_text("en")


def test_once_per_day():
    gate = OncePerDay()
    day = 86400 * 20000
    assert gate.take(1, now_ts=day + 10)
    assert not gate.take(1, now_ts=day + 5000)
    assert gate.take(2, now_ts=day + 10)
    assert gate.take(1, now_ts=day + 86400 + 1)
