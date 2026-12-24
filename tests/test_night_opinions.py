"""Ночные мнения: границы держит код, а не послушание модели."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import night_opinions as no  # noqa: E402
from test_companion_appraisal import isolated_bot  # noqa: E402, F401

UID, OTHER = 700_100, 700_101
HELD = {"id": 1, "topic": "Скука", "thesis": "Скука полезна.", "confidence": 0.7, "would_change": "Пример.",
        "weighed": [], "doubts": 0, "grounds": [1]}


def update(**changes):
    return {"id": 1, "about": "topic", "stance": "changed", "reason": "Помогли часы, а не скука.", "new_reason": True,
            "grounds": [5], "topic": "Скука", "thesis": "Скука бесполезна.", "confidence": 0.2,
            "would_change": "Другой случай.", **changes}


def night(opinions, *updates, said=frozenset({5})):
    return no.apply_updates(opinions, {"updates": list(updates)}, set(said))


def test_one_night_can_shake_an_opinion_but_not_reverse_it() -> None:
    (shaken,), log = night([HELD], update())
    assert (shaken["thesis"], shaken["confidence"]) == ("Скука полезна.", 0.55)
    assert shaken["doubts"] == 1 and log[0]["stance"] == "weakened"
    (moved,), log = night([shaken], update(reason="Второй довод."))
    assert moved["thesis"] == "Скука бесполезна." and not moved["doubts"] and log[0]["stance"] == "changed"
    # Все доводы остаются известными: старая история не сойдёт за новую и после перемены.
    assert moved["weighed"] == ["Помогли часы, а не скука.", "Второй довод."]


def test_a_long_reason_is_cut_between_words() -> None:
    (after,), _ = night([HELD], update(reason="довод " * 100))
    assert after["weighed"][0].endswith("довод…") and len(after["weighed"][0]) <= no.LIMITS["reason"]


def test_the_same_reason_does_not_push_twice() -> None:
    (shaken,), _ = night([HELD], update())
    assert night([shaken], update(new_reason=False)) == ([shaken], [])


def test_strengthening_never_rewrites_the_opinion() -> None:
    (after,), _ = night([HELD], update(stance="strengthened", confidence=1))
    assert (after["thesis"], after["confidence"]) == ("Скука полезна.", 0.85)
    (after,), _ = night([HELD], update(stance="strengthened", confidence=0.1))
    assert after["confidence"] == 0.7


@pytest.mark.parametrize("bad", [
    {"about": "person"}, {"about": "private"}, {"about": None}, {"stance": "kept"}, {"grounds": []}, {"grounds": [6]},
    {"grounds": "5"}, {"grounds": [True]}, {"id": 2}, {"id": None}, {"confidence": True}, {"confidence": 7},
    {"reason": ""}, {"stance": "new"}, {"stance": "new", "topic": "Книги", "thesis": ""},
])
def test_a_bad_update_changes_nothing(bad) -> None:
    assert night([HELD], update(**bad), said={5, 1}) == ([HELD], [])


def test_one_opinion_moves_once_a_night_and_their_number_is_limited() -> None:
    (after,), log = night([HELD], update(), update())
    assert after["doubts"] == 1 and len(log) == 1
    many, _ = night([], *(update(id=None, stance="new", topic=f"Тема {n}", confidence=1, grounds=[n])
                          for n in range(20)), said=set(range(20)))
    assert len(many) == no.MAX_OPINIONS and many[0]["confidence"] == no.MAX_NEW_CONFIDENCE


def test_a_full_memory_retires_the_opinion_touched_longest_ago() -> None:
    held = [{**HELD, "id": n, "topic": f"Тема {n}", "grounds": [100 - n]} for n in range(1, no.MAX_OPINIONS + 1)]
    after, log = night(held, update(id=no.MAX_OPINIONS, grounds=[200]),
                       update(id=None, stance="new", topic="Новая", grounds=[201]), said={200, 201})
    ids = [o["id"] for o in after]
    # У последнего мнения были самые старые реплики, но этой ночью его затронули.
    assert len(ids) == no.MAX_OPINIONS and no.MAX_OPINIONS in ids and no.MAX_OPINIONS - 1 not in ids
    assert log[-1]["stance"] == "new"


def test_a_reworded_topic_does_not_bypass_the_one_night_limit() -> None:
    twin = update(id=None, stance="new", topic="Польза скуки")
    for updates in ((update(), twin), (twin, update())):
        (after,), log = night([HELD], *updates)
        assert after["topic"] == "Скука" and [c["stance"] for c in log] == ["weakened"]


def test_setting_and_block() -> None:
    assert not no.enabled_for("", UID) and not no.enabled_for(" , ", UID) and not no.enabled_for(str(OTHER), UID)
    assert no.enabled_for(f"5, {UID}", UID) and no.enabled_for("all", UID)
    assert "не помнишь" in no.opinions_block([]) and "Скука полезна. (скорее так)" in no.opinions_block([HELD])


class Model:
    def __init__(self, *updates, before=None):
        self.updates, self.before, self.seen = updates, before, []

    async def complete(self, messages, **options):
        self.seen.append(messages[-1]["content"])
        if self.before:
            self.before()
        said = [m["id"] for m in json.loads(self.seen[-1])["реплики"] if m["кто"] == "собеседник"]
        return json.dumps({"updates": [{**u, "grounds": said[-1:]} for u in self.updates]}, ensure_ascii=False)


@pytest.fixture
def bot(isolated_bot, monkeypatch):  # noqa: F811
    bot, clock = isolated_bot, SimpleNamespace(now=datetime(2026, 12, 25, 3, tzinfo=timezone.utc))
    brain = SimpleNamespace(now=lambda: clock.now, profile=SimpleNamespace(timezone="UTC"))
    monkeypatch.setattr(bot, "BRAIN", brain)
    monkeypatch.setattr(bot, "NIGHT_OPINIONS", str(UID))
    monkeypatch.setattr(bot, "OPINIONS", no.OpinionStore(bot.HISTORY.db_path, enabled=True))
    monkeypatch.setattr(bot.HISTORY, "hours_since_last_user_message", lambda uid: 3.0)
    bot.clock = clock
    return bot


def sleep(bot, model, day=25, uid=UID, hour=3):
    bot.OPINION_LLM, bot.clock.now = model, datetime(2026, 12, day, hour, tzinfo=timezone.utc)
    asyncio.run(bot._reflect_once_tonight(uid, f"companion:{uid}"))
    return bot.OPINIONS.get(uid)[0]


WEAK = {**update(), "stance": "weakened"}


class Restating(Model):
    """На второй запрос той же ночи отвечает новой формулировкой."""

    def __init__(self, *updates, answer):
        super().__init__(*updates)
        self.answer, self.asked = answer, []

    async def complete(self, messages, **options):
        if "реплики" in messages[-1]["content"]:
            return await super().complete(messages, **options)
        self.asked.append(messages[-1]["content"])
        return self.answer


def shaken_bot(bot):
    bot.HISTORY.append(UID, "user", "Первый довод.")
    assert sleep(bot, Model(NEW))[0]["confidence"] == 0.7
    bot.HISTORY.append(UID, "user", "Второй довод.")
    assert sleep(bot, Model({**WEAK, "reason": "Первое сомнение."}), day=26)[0]["confidence"] == 0.55
    bot.HISTORY.append(UID, "user", "Третий довод.")


def test_an_opinion_she_no_longer_believes_is_restated(bot) -> None:
    shaken_bot(bot)
    model = Restating({**WEAK, "reason": "Второе сомнение."},
                      answer='{"thesis": "Не знаю, полезна ли скука.", "confidence": 0.9, "would_change": "Опыт."}')
    (after,) = sleep(bot, model, day=27)
    assert (after["thesis"], after["confidence"], after["doubts"]) == ("Не знаю, полезна ли скука.", 0.7, 0)
    assert after["weighed"][-2:] == ["Первое сомнение.", "Второе сомнение."]
    assert len(model.asked) == 1 and "Первое сомнение." in model.asked[0]


def test_a_failed_restatement_leaves_the_night_to_be_repeated(bot) -> None:
    shaken_bot(bot)
    (after,) = sleep(bot, Restating({**WEAK, "reason": "Второе сомнение."}, answer='{"thesis": ""}'), day=27)
    assert after["confidence"] == 0.55 and after["doubts"] == 1 and not bot.MARKS.done(f"opinions:companion:{UID}", "2026-12-27")


def test_one_doubt_never_restates(bot) -> None:
    bot.HISTORY.append(UID, "user", "Довод.")
    sleep(bot, Model({**NEW, "confidence": 0.5}))
    bot.HISTORY.append(UID, "user", "Сомнение.")
    model = Restating(WEAK, answer="{}")
    assert sleep(bot, model, day=26)[0]["confidence"] == 0.35 and not model.asked


NEW = {**HELD, "id": None, "about": "topic", "stance": "new", "reason": "Довод.", "new_reason": True}


def test_a_night_happens_once_only_at_night_and_only_for_the_chosen_person(bot) -> None:
    for uid in (UID, OTHER):
        bot.HISTORY.append(uid, "user", f"Скука {uid}")
    model = Model(NEW)
    assert sleep(bot, model, uid=OTHER) == [] and sleep(bot, model, hour=12) == [] and not model.seen
    assert len(sleep(bot, model)) == 1
    bot.HISTORY.append(UID, "user", "Ещё одна реплика той же ночью.")
    sleep(bot, model, hour=4)
    assert len(model.seen) == 1 and str(OTHER) not in model.seen[0]
    sleep(bot, model, day=26)
    assert "той же ночью" in model.seen[1] and f"Скука {UID}" not in model.seen[1]


def test_a_failed_night_is_tried_again(bot) -> None:
    bot.HISTORY.append(UID, "user", "Скука.")

    class Broken:
        async def complete(self, *_, **__):
            raise RuntimeError("no network")

    assert sleep(bot, Broken()) == [] and len(sleep(bot, Model(NEW))) == 1


def test_forgetting_returns_the_earlier_opinion_and_rereads_later_talks(bot) -> None:
    bot.HISTORY.append(UID, "user", "Первый разговор.")
    first = sleep(bot, Model(NEW))
    second = bot.HISTORY.append(UID, "user", "Второй разговор.")
    assert sleep(bot, Model({**update(), "reason": "Тайный довод."}), day=26)[0]["weighed"][-1] == "Тайный довод."
    bot.HISTORY.append(UID, "user", "Третий разговор.")
    sleep(bot, Model(), day=27)
    bot.OPINIONS.forget_from(UID, second)
    with bot.HISTORY._connect() as conn:
        conn.execute("DELETE FROM messages WHERE id=?", (second,))
        assert "Тайный" not in str([tuple(r) for r in conn.execute("SELECT * FROM opinion_nights")])
    model = Model()
    assert sleep(bot, model, day=28) == first
    assert "Третий" in model.seen[0] and "Второй" not in model.seen[0]


def test_a_clear_during_the_night_wins(bot) -> None:
    bot.HISTORY.append(UID, "user", "Скука.")

    def clear():
        bot.HISTORY.clear(UID)
        bot.OPINIONS.clear(UID)

    assert sleep(bot, Model(NEW, before=clear)) == []


def test_switched_off_leaves_the_database_and_the_prompt_alone(isolated_bot, tmp_path) -> None:  # noqa: F811
    bot = isolated_bot
    assert not bot.NIGHT_OPINIONS and bot._opinions_block(UID) == ""
    with closing(sqlite3.connect(bot.HISTORY.db_path)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert "opinion_nights" not in tables
    bot.OPINIONS.clear(UID)


def test_the_whole_night_is_shorter_than_the_wait_for_erasure(bot, monkeypatch) -> None:
    assert no.NIGHT_SECONDS < bot.ERASE_WAIT_SECONDS
    monkeypatch.setattr(no, "NIGHT_SECONDS", 0.05)
    bot.HISTORY.append(UID, "user", "Скука.")

    class Hanging:
        async def complete(self, *_, **__):
            await asyncio.sleep(5)

    assert sleep(bot, Hanging()) == [] and not bot.MARKS.done(f"opinions:companion:{UID}", "2026-12-25")


def test_a_storage_error_does_not_stop_the_rest_of_the_pass(bot, monkeypatch) -> None:
    bot.HISTORY.append(UID, "user", "Скука.")
    bot.OPINION_LLM = Model(NEW)

    def locked(*_, **__):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bot.OPINIONS, "save", locked)
    asyncio.run(bot._reflect_once_tonight(UID, f"companion:{UID}"))
    assert not bot.MARKS.done(f"opinions:companion:{UID}", "2026-12-25")
