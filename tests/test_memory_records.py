"""Память записями: человек, дата, источник и статус. Без сети, временные SQLite."""

from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

from long_memory import LongMemory, LongMemoryStore, MemoryEvent, event_lines
from memory_records import RecordMemoryStore, resolve_when

MONDAY = date(2026, 11, 2)
TODAY = date(2026, 12, 21)


@pytest.mark.parametrize(("phrase", "said", "past", "expected"), [
    ("завтра", MONDAY, False, "2026-11-03"),
    ("послезавтра в 9:30", MONDAY, False, "2026-11-04"),
    ("вчера", MONDAY, True, "2026-11-01"),
    ("в пятницу", MONDAY, False, "2026-11-06"),
    ("в понедельник", MONDAY, False, "2026-11-09"),
    ("в пятницу", MONDAY, True, "2026-10-30"),
    ("в следующую среду", MONDAY, False, "2026-11-11"),
    ("в эту субботу", MONDAY, False, "2026-11-07"),
    ("через две недели", MONDAY, False, "2026-11-16"),
    ("через 3 дня", MONDAY, False, "2026-11-05"),
    ("через неделю", MONDAY, False, "2026-11-09"),
    ("через месяц", date(2026, 12, 31), False, "2027-01-31"),
    ("через месяц", date(2027, 1, 31), False, "2027-02-28"),
    ("через две недели, во вторник", MONDAY, False, "2026-11-17"),
    ("4 января", MONDAY, False, "2027-01-04"),
    ("четвёртого января", MONDAY, False, "2027-01-04"),
    ("14 января в 10:00", MONDAY, False, "2027-01-14"),
    ("4 октября", MONDAY, True, "2026-10-04"),
    ("12 декабря 2025", MONDAY, True, "2025-12-12"),
    ("04.01", MONDAY, False, "2027-01-04"),
    ("15-го", MONDAY, False, "2026-11-15"),
    ("1-го", MONDAY, False, "2026-12-01"),
    ("2027-03-13", MONDAY, False, "2027-03-13"),
    ("29 февраля", MONDAY, False, "2028-02-29"),
])
def test_code_resolves_dates(phrase, said, past, expected):
    assert resolve_when(phrase, said, past=past) == date.fromisoformat(expected)


@pytest.mark.parametrize("phrase", ["", "скоро", "на следующей неделе", "в январе", "31 февраля", "на день раньше", "весной"])
def test_unclear_date_is_not_guessed(phrase):
    assert resolve_when(phrase, MONDAY) is None


class FakeLLM:
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    async def complete(self, messages, **kwargs):
        self.requests.append((messages, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)


def talk(*texts, start=1, day="2026-11-02"):
    return [(start + i, "user", text, f"{day}T15:00:00+00:00") for i, text in enumerate(texts)]


@pytest.fixture
def store(tmp_path):
    return RecordMemoryStore(str(tmp_path / "history.db"))


def refresh(store, answer, messages, uid=1):
    if isinstance(answer, dict) and isinstance(answer.get("new"), list):
        lines = {}
        for item in answer["new"]:
            lines.setdefault(str(item.get("src")) if isinstance(item, dict) else "r1", []).append(item)
        answer = {"lines": lines, **{k: v for k, v in answer.items() if k != "new"}}
    llm = FakeLLM(answer)
    return asyncio.run(store.refresh(llm, uid, messages)), llm


def new(src, text, **fields):
    return {"src": src, "about": "собеседник", "text": text, "kind": "other", **fields}


def test_a_change_keeps_both_states_apart_and_links_the_source(store):
    assert refresh(store, {"new": [new(1, "Живёт в Твери", kind="home")]}, talk("Я в Твери"))[0]
    old = store.records(1)[0]
    ok, llm = refresh(store, {"new": [new(1, "Живёт в Казани", kind="home", replaces=[old.id])]},
                      talk("Перебрался в Казань", start=5, day="2026-11-20"))
    assert ok and "Живёт в Твери" in llm.requests[0][0][1]["content"]
    first, second = store.records(1)
    assert (first.status, first.replaced_by, second.status, second.source_id) == ("outdated", second.id, "active", 5)
    block = store.block(store.get(1), TODAY)
    assert "Живёт в Казани" in block and "до этого: Живёт в Твери" in block
    assert store.stale_note(1).startswith("Устарело") and store.stale_note(5) == ""


def test_invalid_references_do_not_enter_memory(store):
    refresh(store, {"new": [new(1, "Любит чай")]}, talk("Люблю чай"))
    known = store.records(1)[0]
    answer = {"new": [new(9, "Выдумка"), new("2", "Любит джаз", replaces=[777, "x"]), new(1, ""), "мусор"],
              "old": {"999": "outdated r1", str(known.id): "outdated r9: не любит чай", "x": None}}
    assert refresh(store, answer, talk("Привет", "Слушаю джаз", start=4))[0]
    assert [(r.text, r.status) for r in store.records(1)] == [("Любит чай", "active"), ("Любит джаз", "active")]


def test_own_words_can_only_support_her_promises(store):
    rows = [(1, "assistant", "Обещаю прислать рецепт. Ты, наверное, врач?", "2026-11-02T15:00:00+00:00")]
    refresh(store, {"new": [new(1, "Врач", kind="work"),
                            {**new(1, "Обещала прислать рецепт", kind="promise"), "about": "Кристина"}]}, rows)
    assert [r.text for r in store.records(1)] == ["Обещала прислать рецепт"]


def test_dream_and_rumour_never_become_a_fact(store):
    refresh(store, {"new": [new(1, "Живёт в Исландии", status="unreal"), new(2, "Тимур женится", status="rumour"),
                            new(3, "Живёт в Перми", status="чепуха")]}, talk("Снилось", "Говорят", "Я из Перми"))
    memory = store.get(1)
    facts, unreal = store.block(memory, TODAY).split("НЕ из жизни")
    assert "Исландии" not in facts and "Тимур" not in facts and "Перми" in facts
    assert "Исландии" in unreal and "Тимур" in unreal


def test_event_date_is_computed_by_code_and_reaches_reminders(store):
    refresh(store, {"new": [new(1, "Экзамен по химии", kind="event", when="14 января в 10:00", date="2026-01-14"),
                            new(1, "Встреча с Олей", kind="event", when="на следующей неделе")]}, talk("Экзамен 14 января в 10"))
    memory = store.get(1)
    assert memory.events == (MemoryEvent("2027-01-14", "Экзамен по химии", "10:00"),)
    assert event_lines(memory, date(2027, 1, 14)) == ["Сегодня у собеседника: Экзамен по химии в 10:00"]
    assert "на следующей неделе" in store.block(memory, TODAY)  # дата неясна: слова сохранены, день сказанного виден


def test_events_of_other_people_and_cancelled_ones_do_not_trigger_reminders(store):
    refresh(store, {"new": [{**new(1, "Свадьба", kind="event", when="5 января"), "about": "Оля (подруга)"},
                            new(1, "Поездка в Сочи", kind="event", when="6 января")]}, talk("..."))
    trip = next(r for r in store.records(1) if "Сочи" in r.text)
    refresh(store, {"new": [], "old": {str(trip.id): "cancelled r1: поездка отменена"}}, talk("Сочи отменили", start=3))
    assert store.get(1).events == ()
    block = store.block(store.get(1), TODAY)
    assert "Поездка в Сочи" in block and "поездка отменена" in block


def test_repeated_or_detailed_record_does_not_duplicate(store):
    refresh(store, {"new": [new(1, "Работает инженером", kind="work")]}, talk("a"))
    refresh(store, {"new": [new(1, "работает инженером."), new(1, "Работает инженером на заводе", kind="work"),
                            {**new(1, "Работает инженером"), "about": "Саша (друг)"}]}, talk("b", start=2))
    active = [(r.about, r.text) for r in store.records(1) if r.status == "active"]
    assert active == [("собеседник", "Работает инженером на заводе"), ("Саша (друг)", "Работает инженером")]


def test_notes_accumulate_instead_of_being_rewritten(store):
    refresh(store, {"new": [], "note": "Поссорились из-за имени."}, talk("a"))
    refresh(store, {"new": [], "note": "Болтали о дожде."}, talk("b", start=2, day="2026-11-20"))
    memory = store.get(1)
    assert "Поссорились из-за имени." in memory.summary and "Болтали о дожде." in memory.summary


def test_important_records_are_never_pushed_out(store, monkeypatch):
    import memory_records
    monkeypatch.setattr(memory_records, "MAX_RECORDS", 5)
    refresh(store, {"new": [new(1, "Аллергия на арахис", kind="health"), new(1, "Старый город", status="unreal")]}, talk("a"))
    for n in range(8):
        refresh(store, {"new": [new(1, f"мелочь номер {n}")]}, talk("b", start=n + 2))
    texts = [r.text for r in store.records(1)]
    assert len(texts) == 5 and texts[0] == "Аллергия на арахис" and texts[-1] == "мелочь номер 7"


def test_bad_answer_changes_nothing(store):
    refresh(store, {"new": [new(1, "Любит чай")]}, talk("a"))
    before = store.get(1), store.records(1)
    for bad in ('{"lines": {"r1": [{"te', {"lines": "строка"}, RuntimeError("offline")):
        assert refresh(store, bad, talk("b", start=2))[0] is False
        assert (store.get(1), store.records(1)) == before


def test_old_memory_is_imported_once_and_stays_untouched(tmp_path):
    path = str(tmp_path / "history.db")
    old = LongMemoryStore(path)
    before = LongMemory(facts=("Зовут Антон",), summary="Говорили о море.", covered_message_id=10,
                        events=(MemoryEvent("2027-01-05", "свадьба", "12:00"),), scene="Кафе.")
    old.save(1, before)
    store = RecordMemoryStore(path)
    memory = store.get(1)
    assert memory.covered_message_id == 10 and memory.events == before.events and memory.scene == "Кафе."
    assert "Зовут Антон" in store.block(memory, TODAY) and "дата неизвестна" in store.block(memory, TODAY)
    refresh(store, {"new": [new(1, "Любит чай")]}, talk("a", start=11))
    assert len(RecordMemoryStore(path).records(1)) == 3
    assert LongMemoryStore(path).get(1) == before


def test_clear_erases_records_with_the_feature_on_or_off(tmp_path):
    path = str(tmp_path / "history.db")
    for eraser in (RecordMemoryStore, LongMemoryStore):
        store = RecordMemoryStore(path)
        for uid in (1, 2):
            refresh(store, {"new": [new(1, "Любит чай")], "note": "Чай."}, talk("a"), uid)
        eraser(path).clear(1)
        assert RecordMemoryStore(path).records(1) == () and RecordMemoryStore(path).get(1).is_empty
        assert RecordMemoryStore(path).records(2)


def test_clear_during_refresh_is_not_undone(store):
    class Clearing(FakeLLM):
        async def complete(self, messages, **kwargs):
            store.clear(1)
            return json.dumps({"lines": {"r1": [new(1, "Любит чай")]}})
    assert asyncio.run(store.refresh(Clearing(), 1, talk("a"))) is False
    assert store.records(1) == ()


def test_verdict_on_an_old_record_links_what_came_instead(store):
    refresh(store, {"new": [new(1, "Живёт в Твери", kind="home")]}, talk("a"))
    old = store.records(1)[0]
    refresh(store, {"old": {str(old.id): "outdated r1: живёт в Казани"}, "new": [new(1, "Живёт в Казани", kind="home")]}, talk("b", start=2))
    first, second = store.records(1)
    assert (first.status, first.replaced_by) == ("outdated", second.id)


def test_past_event_and_relative_word(store):
    refresh(store, {"new": [new(1, "Вчера сломала руку", kind="health", when="вчера", tense="past"),
                            new(1, "Вышел на работу", kind="work", when="в понедельник", tense="past")], "scene": "."},
            talk("...", day="2026-12-02"))
    assert [(r.text, r.due) for r in store.records(1)] == [("Сломала руку", "2026-12-01"), ("Вышел на работу", "2026-11-30")]
    assert store.get(1).scene == ""


def test_old_record_is_closed_only_with_its_new_state(store):
    refresh(store, {"new": [new(1, "Работает геодезистом", kind="work"), new(1, "Ездит на Весте", kind="other")]}, talk("a"))
    job, car = store.records(1)
    refresh(store, {"new": [], "old": {str(job.id): "outdated r1", str(car.id): "outdated r1: ездит на Октавии"}}, talk("b", start=2))
    job, car, fresh = store.records(1)
    assert (job.status, car.status, car.replaced_by) == ("active", "outdated", fresh.id)
    assert (fresh.text, fresh.status, fresh.source_id) == ("ездит на Октавии", "active", 2)


def test_mixed_up_labels_and_repeated_state_change_nothing(store):
    refresh(store, {"new": [new("r1", "Спит у брата на диване", kind="home")]}, talk("a"))
    known = store.records(1)[0]
    refresh(store, {"new": [new(f"m{known.id}", "Выдумка")], "old": {f"m{known.id}": "outdated r1: спит у брата"}}, talk("b", start=2))
    assert store.records(1) == (known,)


def test_exact_words_about_time_travel_as_data(tmp_path):
    from sqlite_util import managed_connection
    path = str(tmp_path / "history.db")
    store = RecordMemoryStore(path)
    with managed_connection(path) as db:
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, tg_user_id INTEGER, role TEXT, content TEXT, created_at TEXT)")
        db.execute("INSERT INTO messages VALUES (1, 1, 'user', 'вчера наконец к врачу сходил', '')")
        db.execute("INSERT INTO messages VALUES (2, 1, 'user', 'люблю чай', '')")
    refresh(store, {"new": [new("r1", "Ходил к врачу", kind="health"), new("r2", "Любит чай")]},
            talk("вчера наконец к врачу сходил", "люблю чай", day="2026-11-21"))
    [lines] = store.quotes(store.get(1)).values()
    assert lines == ["2026-11-21, суббота: «вчера наконец к врачу сходил»", "2026-11-21, суббота: «люблю чай»"]
    assert "наконец" not in store.block(store.get(1), TODAY)


def test_named_date_left_in_the_text_is_still_an_event_day(store):
    refresh(store, {"new": [new("r1", "Биохимия 22 января"), new("r1", "Анатомия 12 января, химия 19 января")]}, talk("биохимия двадцать второго, а анатомия 12 января и химия 19 января"))
    assert [r.due for r in store.records(1)] == ["2027-01-22", ""]


def test_unrelated_verdict_keeps_both_states(store):
    refresh(store, {"new": [new("r1", "Маме оперируют катаракту", kind="health", when="14 января")]}, talk("a"))
    old = store.records(1)[0]
    refresh(store, {"new": [], "old": {f"m{old.id}": "outdated r1: кардиолог перенёс приём"}}, talk("b", start=2))
    assert [r.status for r in store.records(1)] == ["active", "active"]


def test_one_coming_event_gives_one_reminder_and_today_chatter_gives_none(store):
    refresh(store, {"new": [new("r1", "Биохимия 22 января", kind="event"),
                            new("r1", "Биохимию сдвинули на 22 января", kind="plan", when="22 января в 10:00"),
                            new("r1", "Экзамен по физике", kind="event", when="22 января"),
                            new("r1", "Потерялись три машины", when="сегодня")]}, talk("биохимию сдвинули на 22 января, в 10"))
    assert store.get(1).events == (MemoryEvent("2027-01-22", "Биохимия 22 января", "10:00"),
                                   MemoryEvent("2027-01-22", "Экзамен по физике", ""))


def test_refined_record_keeps_its_history(store):
    refresh(store, {"new": [new("r1", "Живёт в Твери", kind="home")]}, talk("a"))
    refresh(store, {"new": [new("r1", "Живёт в Казани", kind="home", replaces=["m1"])]}, talk("b", start=2))
    refresh(store, {"new": [new("r1", "Живёт в Казани у реки", kind="home")]}, talk("c", start=3))
    old, current = store.records(1)
    assert old.replaced_by == current.id and store.stale_note(1).endswith("Живёт в Казани у реки")


def test_lost_negation_is_a_change(store):
    refresh(store, {"new": [new("r1", "Не курит", kind="health")]}, talk("a"))
    refresh(store, {"new": [], "old": {"m1": "outdated r1: снова курит"}}, talk("b", start=2))
    assert store.records(1)[0].status == "outdated"
    refresh(store, {"new": [new("r1", "Не пьёт кофе", kind="health")]}, talk("c", start=3))
    known = store.records(1)[-1]
    refresh(store, {"new": [], "old": {f"m{known.id}": "outdated r1: пьёт кофе"}}, talk("d", start=4))
    assert [r.text for r in store.records(1) if r.status == "active"] == ["снова курит", "пьёт кофе"]


def test_state_that_already_holds_began_in_the_past(store):
    refresh(store, {"new": [new("r1", "Не курит", when="с 8 октября", tense="now"),
                            new("r1", "Работает старшей", when="с 8 января", tense="future")]}, talk("не курю с 8 октября, а с восьмого января буду старшей"))
    assert [r.due for r in store.records(1)] == ["2026-10-08", "2027-01-08"]


def journal(path, *texts):
    from sqlite_util import managed_connection
    with managed_connection(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, tg_user_id INTEGER, role TEXT, content TEXT, created_at TEXT)")
        for i, text in enumerate(texts, 1):
            db.execute("INSERT INTO messages VALUES (?, 1, 'user', ?, '')", (i, text))


def test_joke_admitted_later_is_not_a_fact(tmp_path):
    path, said = str(tmp_path / "h.db"), ("всё, продала машину. и кота покормила", "да шучу я, в пробке стою")
    journal(path, *said)
    store = RecordMemoryStore(path)
    _, llm = refresh(store, {"untrue": {"r1": "продала машину"}, "new": [new("r1", "Продала машину"), new("r1", "Покормила кота")]}, talk(*said))
    assert [(r.text, r.status) for r in store.records(1)] == [("Продала машину", "unreal"), ("Покормила кота", "active")]
    assert "признаёт шутку" in llm.requests[0][0][1]["content"]
    [lines] = store.quotes(store.get(1)).values()
    assert any("продала машину" in line and "да шучу я" in line for line in lines)


def test_important_words_reach_the_reply_exactly(tmp_path):
    path = str(tmp_path / "h.db")
    journal(path, "говорит вылитый отец. его в 23м не стало")
    store = RecordMemoryStore(path)
    refresh(store, {"new": [new("r1", "Отец умер в 23 года", kind="loss")]}, talk("говорит вылитый отец. его в 23м не стало"))
    assert "его в 23м не стало" in str(store.quotes(store.get(1)))


def test_date_the_person_never_said_is_dropped(store):
    refresh(store, {"new": [new("r1", "Стоит стент", when="24 октября", tense="past"),
                            new("r2", "Премьера", when="через две недели после субботы", tense="future")]},
            talk("в октябре двадцать четвёртого стент ставили", "премьера через две недели после субботы"))
    assert [r.due for r in store.records(1)] == ["", ""]


def test_changed_record_shows_both_states_with_days(store):
    refresh(store, {"new": [new("r1", "Ходит на Самару", kind="work")]}, talk("a"))
    refresh(store, {"new": [], "old": {"m1": "outdated r1: на Самару больше не ходит"}}, talk("b", start=2, day="2026-11-20"))
    line = next(x for x in store.block(store.get(1), TODAY).splitlines() if "больше не ходит" in x)
    assert "до этого: Ходит на Самару" in line and "2 ноября" in line and "больше не так" not in line


@pytest.mark.parametrize(("said", "phrase", "expected"), [
    ("сдвинули на двадцать второе", "22 января", "2027-01-22"),
    ("третьего января поедем", "3 января", "2027-01-03"),
    ("завтра в пять", "завтра в 17:00", "2026-11-03"),
    ("в субботу похоронили", "2026-12-02", ""),
])
def test_day_of_month_must_have_been_said(store, said, phrase, expected):
    refresh(store, {"new": [new("r1", "Событие", when=phrase, tense="future")]}, talk(said))
    assert store.records(1)[0].due == expected


def test_records_without_reply_numbers_are_matched_by_words(store):
    answer = {"lines": [{"about": "собеседник", "text": "Работает геодезистом", "kind": "work"},
                        {"about": "собеседник", "text": "Обожает устриц", "kind": "taste"}]}
    assert refresh(store, answer, talk("привет, как ты", "я же геодезист, не пекарь"))[0]
    assert [(r.text, r.source_id) for r in store.records(1)] == [("Работает геодезистом", 2)]


def test_joke_without_a_record_is_still_marked_wherever_it_is_quoted(tmp_path):
    from sqlite_util import managed_connection
    path, said = str(tmp_path / "h.db"), ("справилась уже", "всё, продала машину", "да шучу я")
    journal(path, *said)
    with managed_connection(path) as db:
        db.execute("UPDATE messages SET created_at=CASE id WHEN 1 THEN '2026-11-01T10:00' ELSE '2026-11-02T10:00' END")
    store = RecordMemoryStore(path)
    refresh(store, {"untrue": {"r2": "продала машину"}, "new": [new("r1", "Справилась")]}, talk(*said))
    assert [(r.text, r.status) for r in store.records(1)] == [("Справилась", "active"), ("продала машину", "unreal")]
    assert "не всерьёз" in store.stale_note(2).lower() and "да шучу я" in store.stale_note(2)
    assert store.stale_note(1) == ""  # признание из другого дня к этой реплике не относится


def test_mention_of_a_joke_hides_neither_a_change_nor_marks_her_words(tmp_path):
    from sqlite_util import managed_connection
    path = str(tmp_path / "h.db")
    journal(path, "живу в Твери", "коллега рассказал шутку", "стебель сломался")
    store = RecordMemoryStore(path)
    refresh(store, {"new": [new("r1", "Живёт в Твери", kind="home")]}, talk("живу в Твери"))
    refresh(store, {"new": [new("r1", "Живёт в Казани", kind="home", replaces=["m1"])]}, talk("я в Казани", start=9))
    assert "теперь: Живёт в Казани" in store.stale_note(1) and "шутку" in store.stale_note(1)
    assert store.stale_note(2) == ""
    with managed_connection(path) as db:
        db.execute("UPDATE messages SET role='assistant' WHERE id=1")
    assert "шутку" not in store.stale_note(1)


@pytest.mark.parametrize(("phrase", "expected"), [
    ("завтра после обеда", date(2026, 11, 3)),
    ("в пятницу после работы", date(2026, 11, 6)),
    ("завтра после 18:00", date(2026, 11, 3)),
    ("22 января перед парами", date(2027, 1, 22)),
    ("через две недели после премьеры", None),
    ("через неделю от субботы", None),
    ("после ближайшей субботы", None),
    ("перед 20 января", None),
    ("после двадцатого января", None),
])
def test_time_of_day_is_not_counting_from_another_event(phrase, expected):
    assert resolve_when(phrase, date(2026, 11, 2)) == expected


def test_cool_is_not_an_admitted_joke(tmp_path):
    path = str(tmp_path / "h.db")
    journal(path, "у меня аллергия на орехи", "прикольно, спасибо", "живу в Твери", "это прикол был")
    store = RecordMemoryStore(path)
    assert store.stale_note(1) == "" and "прикол" in store.stale_note(3)


def test_quote_of_something_unreal_or_closed_says_so(tmp_path):
    path, said = str(tmp_path / "h.db"), ("у Веры дочку в роддоме подменили", "еду в Сочи", "живу в Твери, а снилась Луна")
    journal(path, *said)
    store = RecordMemoryStore(path)
    refresh(store, {"new": [new("r1", "Вере подменили дочку (сериал)", status="unreal"), new("r2", "Едет в Сочи", kind="plan"),
                            new("r3", "Живёт в Твери", kind="home"), new("r3", "Снилась Луна", status="unreal")]}, talk(*said))
    trip = next(r for r in store.records(1) if "Сочи" in r.text)
    refresh(store, {"new": [], "old": {f"m{trip.id}": "cancelled r1: поездка в Сочи отменена"}}, talk("Сочи отменили", start=9))
    [lines] = store.quotes(store.get(1)).values()
    marks = {key: next(x for x in lines if key in x).split("»", 1)[1] for key in ("Веры", "Сочи", "Твери")}
    assert "не наяву" in marks["Веры"] and "отменено" in marks["Сочи"] and marks["Твери"] == ""
