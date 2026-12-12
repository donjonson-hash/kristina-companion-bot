"""Выбор поступка, проверка источника и сборка запроса без генерации текста."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from reply_behavior import choose_behavior, reply_messages


def signals(cue="open", impulse="speak", *, need="talk", quote=""):
    return SimpleNamespace(turn_cue=cue, impulse=impulse, need=need, recall_quote=quote)


def test_shared_pause_is_narrated_without_a_funnel_question():
    history = [{"role": "assistant", "content": "Можно я ещё немного послушаю дождь?"}]
    text = "Я остаюсь рядом, будем слушать вместе."
    choice = choose_behavior(text, history, signals("quiet", "shift"), None)
    messages = reply_messages("Биография.", history, text, choice, "Заверши вопросом!")
    assert choice.mode == "stay"
    assert "Заверши вопросом!" not in messages[0]["content"]
    assert "Никакой прямой речи" in messages[0]["content"]
    assert messages[1:] == [*history, {"role": "user", "content": text}]


def test_her_own_impulse_can_change_the_same_scene():
    text = "У нас есть ещё час."
    assert choose_behavior(text, [], signals(impulse="shift"), None).mode == "shift"
    assert choose_behavior(text, [], signals(impulse="act"), None).mode == "act"
    tired = {"fatigue": {"level": "tired"}}
    assert choose_behavior(text, [], signals(impulse="shift"), tired).mode != "shift"
    distant = {"dominant_modes": [{"name": "withdrawal_147", "deviation": 0.16}]}
    gesture = signals("gesture", "act", need="closeness")
    assert choose_behavior("Протягиваю тебе руку.", [], gesture, distant).mode == "stay"


@pytest.mark.parametrize("text,signal,mode", [
    ("Почему ты молчишь?", signals("answer", "stay"), "speak"),
    ("¿Te quedas?", signals("gesture", "act"), "speak"),
    ("Давай про музыку.", signals("change", "stay"), "shift"),
    ("Мне нужно выговориться.", signals(impulse="shift", need="listen"), "speak"),
    ("Жду твоего совета.", signals(impulse="act", need="advice"), "speak"),
    ("Я молча слушаю ветер.", None, "stay"),
    ("Я молча кивнул. Что дальше?", None, "speak"),
    ("Let's sit in silence.", None, "stay"),
    ("Не надо молчать.", None, "speak"),
    ("Да.", None, "speak"),
])
def test_user_intent_can_interrupt_the_previous_rhythm(text, signal, mode):
    history = [{"role": "assistant", "content": "Слушаю ветер."}]
    assert choose_behavior(text, history, signal, None).mode == mode


def test_spontaneous_memory_needs_a_source_in_this_chat():
    history = [
        {"role": "assistant", "content": "Во сне у меня был билет\nна паром, но я не уехала."},
        {"role": "user", "content": "И что было потом?"},
    ]
    original = deepcopy(history)
    text = "С набережной слышен гудок."
    association = signals(impulse="recall", quote="билет на паром")
    choice = choose_behavior(text, history, association, None)
    assert choice.mode == "recall" and choice.source == 0
    prompt = reply_messages("Голос Кристины.", history, text, choice)
    assert "билет" not in prompt[0]["content"]
    assert prompt[1]["content"].endswith(history[0]["content"])
    assert prompt[1]["role"] == "assistant" and prompt[2] == history[1]
    assert history == original
    assert choose_behavior(text, [], association, None).mode != "recall"
    other = signals(impulse="recall", quote="вместе уплыли на остров")
    assert choose_behavior(text, history, other, None).mode != "recall"


def test_asking_for_a_memory_does_not_certify_the_premise():
    question = "Помнишь наш поход в горы?"
    choice = choose_behavior(question, [], signals("recall", "stay"), None)
    assert choice.source is None
    system = reply_messages("Текст.", [], question, choice)[0]["content"]
    assert "не помнишь" in system and "поход" not in system
