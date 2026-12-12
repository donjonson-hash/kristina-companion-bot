"""Один и тот же настоящий момент при разном прошлом. SQLite, без провайдера и сети."""

import json
from dataclasses import replace

import pytest

from companion_appraisal import Counterpart
from reply_behavior import ExperienceLog, reply_messages
from sqlite_util import managed_connection


def state(action="keep", intensity=0.8, **fields):
    return {"event_applied": True, "appraisal": {
        "interest_action": action, "topic": "мастерская", "reflection": "Я всё думаю об этом месте.",
        "intensity": intensity, "reaction": "curiosity",
    }, **fields}


@pytest.fixture
def log(tmp_path):
    return ExperienceLog(str(tmp_path / "history.db"))


def add(log, source="Я закрыл мастерскую.", origin=1, intensity=0.8):
    signals = Counterpart(source_quote=source, room=True)
    assert log.observe(5, origin, source, log.recent(5), signals, state("open", intensity)) is None
    return log.recent(5)[0]


NOW = "У нас впереди целый вечер."
AVAILABLE = Counterpart(source_quote=NOW, room=True)


def test_spontaneous_return_is_personal_and_yields_to_a_specific_association(log):
    strong = add(log)
    quiet = add(log, "Ключ я отдал сестре.", 2, 0.6)
    before = log.recent(5)
    assert log.observe(5, 3, NOW, before, AVAILABLE, state()) == strong
    linked = replace(AVAILABLE, related_quote=quiet.heard)
    assert log.observe(5, 3, NOW, before, linked, state()) == quiet
    assert log.observe(6, 3, NOW, before, linked, state()) is None
    assert log.observe(5, 3, NOW, before, replace(linked, related_quote="чужой эпизод"), state()) is None
    assert log.observe(5, 3, NOW, before, linked, state(event_applied=False)) is None


@pytest.mark.parametrize("action", ["ignore", "resolve"])
def test_only_an_attested_outcome_closes_the_matching_episode_after_restart(log, action):
    first = add(log)
    other = add(log, "Пора реставрировать верстак.", 2)
    text = "С мастерской всё решено."
    outcome = Counterpart(source_quote=text, related_quote=first.heard)
    log.observe(5, 3, "Продолжай.", log.recent(5), outcome, state(action))
    assert len(log.recent(5)) == 2
    log.observe(5, 4, text, log.recent(5), outcome, state(action))
    assert ExperienceLog(log.path).recent(5) == [other]


def test_pause_exhaustion_or_another_reply_in_flight_leave_her_interest_open(log):
    episode = add(log)
    before = log.recent(5)
    for observation, brain, pending in (
        (replace(AVAILABLE, room=False), state(), False),
        (replace(AVAILABLE, need="listen"), state(), False),
        (AVAILABLE, state(fatigue={"level": "tired"}), False),
        (AVAILABLE, state(dominant_modes=[{"name": "withdrawal_147", "deviation": 0.5}]), False),
        (AVAILABLE, state(), True),
        (None, None, False),
    ):
        assert log.observe(5, 2, NOW, before, observation, brain, pending=pending) is None
    assert log.recent(5) == [episode]


def test_explicit_reaction_to_real_action_needs_both_quotes_and_a_similar_situation(log):
    hers = "Я отложила записную книжку."
    his = "Когда ты отложила её, мне стало легче."
    signals = Counterpart(source_quote=his, action_quote=hers)
    with managed_connection(log.path) as db:
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, tg_user_id INT, role TEXT, content TEXT)")
        for key, uid, role, text in [(1, 5, "assistant", "Я пишу."), (2, 6, "assistant", hers),
                                     (3, 5, "user", hers), (4, 5, "assistant", hers)]:
            db.execute("INSERT INTO messages VALUES (?,?,?,?)", (key, uid, role, text))
    # 1 — на входе была видна другая реплика, 2 — другой чат, 3 — чужой поступок.
    for previous in (None, 1, 2, 3):
        log.observe(5, 9, his, [], signals, state(), seen_reply=previous)
    log.observe(5, 9, "Понятно.", [], signals, state(), seen_reply=4)
    assert not log.recent(5)
    log.observe(5, 10, his, [], signals, state(), seen_reply=4)
    log.observe(5, 10, his, [], signals, state(), seen_reply=4)
    before = log.recent(5)
    assert len(before) == 1
    assert log.observe(5, 11, NOW, before, AVAILABLE, state()) is None
    linked = replace(AVAILABLE, related_quote=his, room=False, need="listen")
    focus = log.observe(5, 12, NOW, before, linked, state())
    assert focus and focus.own_action == hers and focus.heard == his
    messages = reply_messages("Голос Кристины.", [], NOW, focus)
    assert messages[0] == {"role": "system", "content": "Голос Кристины."}
    assert messages[1]["role"] == "user" and json.loads(messages[1]["content"])["Память Кристины"]["До этого я"] == hers
    assert messages[-1] == {"role": "user", "content": NOW}
