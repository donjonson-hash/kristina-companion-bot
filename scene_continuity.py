"""Явные уточнения собеседника в общей истории. Одно состояние на одну пару.

Здесь нет биографии, генератора и хранилища. Запоминаются только собственные
имена и номера реплик, без свободного текста и команд. Распознавание намеренно
узкое: если из реплики нельзя уверенно вывести факт, знания не меняются.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_PAIRS = 4

# Только полное совпадение уже подтверждённого места. Для стран с несколькими
# часовыми поясами нужен город. Склонённые формы встречаются после «в» и «на».
_ZONE_BY_PLACE = {
    name: zone
    for zone, names in {
        "Africa/Casablanca": (
            "марокко", "марракеш", "марракеше", "марракэш", "марракэше",
            "касабланка", "касабланку", "касабланке", "рабат", "рабате", "фес", "фесе",
            "morocco", "marrakesh", "marrakech", "casablanca", "rabat",
        ),
        "Europe/Stockholm": ("стокгольм", "стокгольме", "швеция", "швецию", "швеции", "stockholm", "sweden"),
        "Europe/Moscow": ("москва", "москву", "москве", "moscow"),
        "Asia/Colombo": ("шри-ланка", "шри-ланке", "шри-ланку", "коломбо", "sri lanka", "colombo"),
        "Asia/Tokyo": ("токио", "япония", "японии", "японию", "tokyo", "japan"),
        "America/New_York": ("нью-йорк", "нью-йорке", "new york"),
    }.items()
    for name in names
}

_NAME = r"[А-ЯЁA-Z][а-яёa-z]{1,28}(?:-(?:на-)?[А-ЯЁA-Z][а-яёa-z]{1,24})?"
_PLACE = rf"{_NAME}(?: {_NAME})?"
# Только утверждение о совместном настоящем или состоявшемся перемещении.
_HERE = re.compile(
    r"(?i:(?:[—–-]\s*)?(?:(?:оглянись|посмотри|на самом деле|в действительности|"
    r"наяву|а сейчас|а теперь|сейчас|теперь|вот и|нет)[,.: —–-]+)?"
    r"мы(?: с тобой)?(?: сейчас| теперь| уже| вс[её] ещ[её]| по[- ]прежнему)?"
    r"(?: находимся| (?:при(?:ехали|летели|были)|переехали|вернулись))?)"
    rf"(?: (?i:из) {_PLACE}| (?i:не (?:в|на)) {_PLACE},? (?i:а))? (?i:в|на) "
    r"(?:(?i:(?:[а-яё-]+ )?(?:городе|деревне|пос[её]лке) в ))?"
    rf"(?P<place>{_PLACE})$"
)
_PERSON = rf"{_NAME}(?: из {_PLACE})?"
_DISTINCT = re.compile(
    rf"\b(?P<first>{_PERSON}) (?i:и) (?P<second>{_PERSON})\s*[-—–,]?\s*"
    r"(?i:(?:это )?(?:просто )?(?:(?:дв[ае] )?разны(?:е|х) (?:люди|человека|женщины|мужчины)|т[её]зки))\b"
    rf"|(?i:\b(?:дв[ае](?: разные)?|другая|другой)) (?P<same>{_NAME})\b"
)
# Слова «снимаю», «снизу» и «после сна» не переводят рассказ в сон.
_DREAM = re.compile(
    r"\b(?:во сне|в мо[её]м сне|(?:при)?сни(?:лся|лась|лось|лись|тся|ться)|"
    r"(?:видел[аи]?|увидел[аи]?|приснился) (?:мне )?сон|в мечтах|представ(?:ь|ил[аи]?|ляю))\b",
    re.IGNORECASE,
)
_WAKING = re.compile(r"^[—–-]?\s*(?:наяву|на самом деле|в действительности|а сейчас|а теперь|оглянись)\b", re.I)
_QUOTED = re.compile(r'«[^»]*»|"[^"]*"|“[^”]*”|„[^“]*“')
_UNCERTAIN = re.compile(
    r'[?\[\]<>\d]|\b(?:если|бы|будто|кажется|может|возможно|наверное|вчера|завтра|раньше|'
    r'мечта[люе]\w*|вспом\w*|сказ\w*|говорил\w*|думал\w*)\b',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DistinctPair:
    first: str
    second: str
    source_id: int


@dataclass(frozen=True)
class SceneContinuity:
    place: str = ""
    place_source_id: int = 0
    distinct: tuple[DistinctPair, ...] = ()

    def observe(self, source_id: int, role: str, text: str) -> SceneContinuity:
        """Одна реплика из журнала в хронологическом порядке."""
        if role != "user" or source_id <= 0 or source_id < self.place_source_id:
            return self
        state = self
        text = _QUOTED.sub(" … ", text)
        if any(mark in text for mark in '«»"“”„'):
            return self
        dreaming = False
        for chunk in re.split(r"[.!\n]", text):
            sentence = " ".join(chunk.split())
            if _DREAM.search(sentence):
                dreaming = True
            elif _WAKING.match(sentence):
                dreaming = False
            if dreaming or not sentence or len(sentence) > 500 or _UNCERTAIN.search(sentence):
                continue
            # Берём самостоятельное утверждение, а не хвост «она думает, что мы в …».
            found = _HERE.fullmatch(sentence)
            if found and source_id >= state.place_source_id:
                state = replace(state, place=found["place"], place_source_id=source_id)
            if re.search(r"\bне\b", sentence, re.I):
                continue
            for pair in _DISTINCT.finditer(sentence):
                a, b = pair["same"] or pair["first"], pair["same"] or pair["second"]
                key = {a.split()[0], b.split()[0]}
                previous = next((p for p in state.distinct
                                 if {p.first.split()[0], p.second.split()[0]} == key), None)
                if previous and (previous.source_id > source_id or (
                        " из " in previous.first + previous.second and " из " not in a + b)):
                    continue
                remaining = tuple(p for p in state.distinct if p != previous)
                state = replace(state, distinct=(*remaining, DistinctPair(a, b, source_id))[-MAX_PAIRS:])
        return state

    def agent_timezone(self) -> str | None:
        if self.place_source_id <= 0:
            return None
        zone = _ZONE_BY_PLACE.get(self.place.casefold())
        if zone:
            try:
                ZoneInfo(zone)
            except ZoneInfoNotFoundError:
                return None
        return zone

    def facts(self) -> dict[str, object]:
        """Проекция для модели без служебных идентификаторов."""
        facts: dict[str, object] = {}
        if self.place:
            facts["место сейчас"] = self.place
        if self.distinct:
            facts["разные люди (каждая пара — два человека)"] = [[p.first, p.second] for p in self.distinct]
        return facts

    @classmethod
    def restore(cls, data: object) -> SceneContinuity:
        """После загрузки недопустимые значения не должны стать текстом промпта."""
        if not isinstance(data, dict):
            return cls()
        place, source = data.get("place"), data.get("place_source_id")
        state = cls()
        if isinstance(place, str) and re.fullmatch(_PLACE, place) and type(source) is int and source > 0:
            state = cls(place, source)
        pairs = data.get("distinct")
        if isinstance(pairs, list):
            for pair in pairs[-MAX_PAIRS:]:
                if not isinstance(pair, dict):
                    continue
                a, b, source = pair.get("first"), pair.get("second"), pair.get("source_id")
                if type(source) is int and source > 0 and all(
                    isinstance(n, str) and re.fullmatch(_PERSON, n) for n in (a, b)
                ):
                    state = replace(state, distinct=(*state.distinct, DistinctPair(a, b, source)))
        return state
