import asyncio
from datetime import datetime, timezone

from channel_dreams import ChannelDreamPoster, build_messages, format_post
from daily_marks import DailyMarks


def run(coro):
    return asyncio.run(coro)


def make(tmp_path, **kw):
    return ChannelDreamPoster(DailyMarks(str(tmp_path / "marks.db")), channel_id="@chan", lang="en", utc_hour=7, **kw)


async def life():
    return "\n- Ты пишешь эссе в Стокгольме."


def test_prompt_has_life_and_no_user_material():
    msgs = build_messages("PERSONA", "\nLIFE", "en")
    assert msgs[0]["role"] == "system" and "PERSONA" in msgs[0]["content"] and "LIFE" in msgs[0]["content"]
    assert "Never mention anyone you chat with privately" in msgs[0]["content"]
    assert len(msgs) == 2 and msgs[1]["role"] == "user"


def test_format_post_adds_header_and_rejects_bad_output():
    assert format_post("I dreamt of ferries.", "en").startswith("🌙 Dream Diary\n\n")
    assert format_post("🌙 Already titled", "en") == "🌙 Already titled"
    assert format_post("   ", "en") == ""
    assert format_post("x" * 2000, "en") == ""


def test_posts_once_per_day_after_hour(tmp_path):
    sent = []

    async def llm(messages, max_tokens):
        return "I dreamt the ferry sailed over the rooftops."

    async def send(chat_id, text):
        sent.append((chat_id, text))

    poster = make(tmp_path)
    early = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)
    later = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
    assert not run(poster.tick(persona_prompt="P", get_life=life, call_llm=llm, send=send, now=early))
    assert run(poster.tick(persona_prompt="P", get_life=life, call_llm=llm, send=send, now=later))
    assert not run(poster.tick(persona_prompt="P", get_life=life, call_llm=llm, send=send, now=later))
    assert len(sent) == 1 and sent[0][0] == "@chan" and sent[0][1].startswith("🌙 Dream Diary")
    next_day = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    assert run(poster.tick(persona_prompt="P", get_life=life, call_llm=llm, send=send, now=next_day))
    assert len(sent) == 2


def test_no_channel_does_nothing(tmp_path):
    async def llm(messages, max_tokens):
        raise AssertionError("must not be called")

    poster = ChannelDreamPoster(DailyMarks(str(tmp_path / "m.db")), channel_id="", utc_hour=0)
    assert not run(poster.tick(persona_prompt="P", get_life=life, call_llm=llm, send=llm))


def test_failures_retry_limited(tmp_path):
    calls = []

    async def llm(messages, max_tokens):
        calls.append(1)
        raise RuntimeError("llm down")

    async def send(chat_id, text):
        raise AssertionError("must not send")

    poster = make(tmp_path)
    now = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
    for _ in range(5):
        assert not run(poster.tick(persona_prompt="P", get_life=life, call_llm=llm, send=send, now=now))
    assert len(calls) == 3
