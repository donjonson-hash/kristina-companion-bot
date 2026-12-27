"""Память одной пары. Core выбирает связи, исходные слова остаются в messages."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from kristina_brain import MemorySource

from brain_backend import CloudBrain, LocalBrain
from intention_capture import capture_intention
from scene_continuity import SceneContinuity
from sqlite_util import managed_connection

logger = logging.getLogger("kristina_companion.memory")
Brain = LocalBrain | CloudBrain

_WORD = re.compile(r"[а-яёa-z]{3,}", re.IGNORECASE)
_COMMON = frozenset({
    "это", "эта", "эти", "что", "как", "когда", "где", "так", "еще", "тут", "она", "они", "его", "ему",
    "для", "меня", "тебя", "тебе", "мне", "нас", "нам", "уже", "было", "была", "были", "был", "просто",
    "сейчас", "очень", "него", "этот", "все", "есть", "нет", "давай", "раз", "сам", "кто", "потом", "тоже",
    "или", "надо", "даже", "вдруг", "если", "только", "сегодня", "вчера", "завтра", "хочу", "твой", "мой",
    "наш", "снова", "здесь", "самом", "деле", "помнишь", "помню", "правда", "почему", "сказал", "говорю",
    "всегда", "пока", "the", "and", "was", "that", "you", "are", "for", "our", "this", "about", "with",
})
# Узкая форма совместного воспоминания. На уровне Core засвидетельствована именно
# реплика собеседника об эпизоде. Обстановка наяву при этом не меняется.
_PAST = re.compile(
    r"(?:[—–-]\s*)?(?:(?:вчера|тогда|в ту ночь|в тот день|на самом деле)[, ]+)?"
    r"мы(?: с тобой)? (?:[а-яё-]+ ){0,5}[а-яё]{2,}ли(?:сь)?\b[^?!.\n]{0,165}[.!]?",
    re.IGNORECASE,
)
_DOUBT = re.compile(
    r'[«»"“”„\[\]<>]|\b(?:если|бы|может|наверное|кажется|будто|словно|возможно|'
    r'думал[аи]?|представ\w*|придум\w*|мечта\w*|сни\w*|присни\w*|сон|сне|могли|хотели)\b',
    re.IGNORECASE,
)
_DREAM = re.compile(r"^(?:мне (?:при)?сни(?:лся|лась|лось|лись)|во сне)\b", re.IGNORECASE)
# An explicit request about *my* first reply, never a suggested answer or another person's words.
_OPENING_QUESTION = re.compile(
    r"(?:помнишь,?\s+)?(?:"
    r"(?:какое (?:было )?|каким было )тво[её] (?:самое )?первое слово|"
    r"какое (?:самое )?первое слово ты (?:мне )?(?:сказала|написала)(?: мне)?|"
    r"что ты (?:мне )?(?:сказала|написала)(?: мне)? (?:первым делом|в самом начале|при знакомстве)|"
    r"с (?:какого слова|какой фразы) ты начала (?:наш разговор|нашу переписку|наше знакомство)"
    r")(?:,? когда мы познакомились| (?:при знакомстве|в нашей переписке|в нашем чате))?\?",
    re.IGNORECASE,
)


def _key(scope: str, value: str) -> str:
    data = scope + "\0" + value.casefold().replace("ё", "е")
    return "k:" + hashlib.sha256(data.encode()).hexdigest()[:32]


def cues(scope: str, text: str) -> list[str]:
    """Имена в начале списка. Совпадение слова активирует связь, но не доказывает факт."""
    words = [w for w in _WORD.findall(text) if w.casefold().replace("ё", "е") not in _COMMON]
    words.sort(key=lambda w: not w[0].isupper())
    # Слабая связь между падежными формами. Имя и доказательство всегда точные.
    labels = dict.fromkeys(_key(scope, w) for w in words[:64])
    for word in words[:64]:
        if len(labels) >= 16:
            break
        if len(word) >= 6 and word.islower():
            stem = re.sub(r"(?:ами|ями|ах|ях|ом|ем|ов|ев|[аяоеыуию])$", "", word)
            labels[_key(scope, stem)] = None
    return list(labels)[:16]


_REMIND = re.compile(r"напомни[ \t]+[^.?!\r\n]{1,200}[.!]?", re.I)
_REQUEST_WORDS = {"напомни", "какой", "какая", "каким", "какое", "какие", "какую", "please", "what", "which"}
_BOUNDARY = re.compile(r"[.!?\n]")


def _anchors(scope: str, text: str, keys: set[str]) -> list[tuple[int, int]]:
    """Count independent words, never both a word and its stem as two grounds."""
    found = []
    remaining = keys.copy()
    for word in _WORD.finditer(text):
        if word[0].casefold() in _REQUEST_WORDS:
            continue
        hits = remaining.intersection(cues(scope, word[0]))
        if hits:
            found.append(word.span())
            remaining.difference_update(hits)
            if not remaining:
                break
    return found


def _quote_spans(text: str, anchors: list[tuple[int, int]]) -> list[list[int]]:
    """Zero-based, half-open character ranges. Never join separated words into a single quote."""
    if len(text) <= 240 or not anchors:
        return [[0, min(240, len(text))]]
    left, right = anchors[0][0], anchors[min(1, len(anchors) - 1)][1]
    start = max((m.end() for m in _BOUNDARY.finditer(text, 0, left)), default=0)
    end = _BOUNDARY.search(text, right)
    stop = end.end() if end else len(text)
    if stop - start <= 240:
        return [[start, stop]]
    # A long sentence can introduce the subject up front and give the answer at the end.
    start = max(start, left - 32)
    if stop - start <= 240:
        return [[start, stop]]
    return [[start, start + 120], [stop - 120, stop]]


def _home_now(brain: Brain) -> datetime:
    return brain.now().astimezone(ZoneInfo(brain.profile.timezone))


async def _plan_zone(brain: Brain, scope: str) -> ZoneInfo:
    """Снимок нужен только в момент, когда Кристина дала обещание."""
    if getattr(brain.profile, "scene_clock", False):
        try:
            state = await brain.snapshot(scope)
            return ZoneInfo(state["fast_state"]["timezone"])
        except Exception as exc:  # noqa: BLE001 — при отказе бэкенда сохраняем план по домашним часам.
            logger.warning("Using home timezone for a plan (%s)", type(exc).__name__)
    return ZoneInfo(brain.profile.timezone)


def _plan_day(home_now: datetime, zone: str | None) -> str:
    """До появления часов сцены все даты планов считались в домашнем поясе."""
    local = home_now.astimezone(ZoneInfo(zone)) if zone else home_now
    return local.date().isoformat()


def _place(scope: str, place: str) -> dict[str, str]:
    return {"subject": "pair", "relation": "place", "value": _key(scope, place)}


def _people(scope: str, scene: SceneContinuity) -> list[dict[str, str]]:
    facts = []
    for pair in scene.distinct:
        names = sorted([pair.first.split()[0], pair.second.split()[0]], key=str.casefold)
        group = _key(scope, " ".join(names))
        # Перестановка двух тёзок не переносит биографию с одного на другого.
        for index, name in enumerate(names):
            facts.append({"subject": f"person:{group}:{index}", "relation": "alias", "value": _key(scope, name)})
    return facts


def _only_questions(text: str) -> bool:
    parts = [part.strip() for part in re.findall(r"[^.!?\n]+[.!?]*", text) if part.strip()]
    return bool(parts) and all(part.rstrip("!").endswith("?") for part in parts)


class MemoryBridge:
    """Ссылки на фрагменты журнала. Нет второго архива текстов и произвольных SQL из Core."""

    def __init__(self, path: str, *, opening_recall: bool = False, coordinated: bool = False) -> None:
        self.coordinated = coordinated
        self.path = path
        self.opening_recall = opening_recall
        # Включает память записями: цитата получает дату и пометку, если сказанное уже не действует.
        self.stale_note: Callable[[int], str] | None = None
        with managed_connection(path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS memory_refs (
                    message_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                    event_id TEXT NOT NULL, kind TEXT NOT NULL,
                    start INTEGER NOT NULL, size INTEGER NOT NULL, due TEXT, due_zone TEXT,
                    UNIQUE (user_id, event_id)
                )
            """)
            if "due_zone" not in {r[1] for r in db.execute("PRAGMA table_info(memory_refs)")}:
                db.execute("ALTER TABLE memory_refs ADD COLUMN due_zone TEXT")
            if opening_recall:
                # Independent of memory_refs: one reply may also carry a plan.
                db.execute("""
                    CREATE TABLE IF NOT EXISTS first_reply_refs (
                        user_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
                        incoming_id INTEGER NOT NULL, update_id INTEGER NOT NULL,
                        synthetic INTEGER NOT NULL, digest BLOB NOT NULL
                    )
                """)

    @staticmethod
    def clear(db: sqlite3.Connection, uid: int) -> None:
        db.execute("DELETE FROM memory_refs WHERE user_id=?", (uid,))
        # A user can clear after a restart with the experiment disabled.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='first_reply_refs'").fetchone():
            db.execute("DELETE FROM first_reply_refs WHERE user_id=?", (uid,))

    def note_opening(self, db: sqlite3.Connection, uid: int, mid: int, incoming_id: int,
                     update_id: int, synthetic: bool) -> None:
        """Bind a delivery in its own journal transaction. Never promote a later reply on upgrade."""
        if not self.opening_recall:
            return
        row = db.execute("""
            SELECT m.content FROM messages m JOIN messages original ON original.tg_user_id=m.tg_user_id
            WHERE m.tg_user_id=? AND m.id=? AND m.role='assistant'
              AND original.id=? AND original.id<m.id AND original.role='user'
              AND NOT EXISTS (SELECT 1 FROM messages prev
                              WHERE prev.tg_user_id=m.tg_user_id AND prev.role='assistant' AND prev.id<m.id)
        """, (uid, mid, incoming_id)).fetchone()
        if row:
            db.execute("""
                INSERT INTO first_reply_refs(user_id, message_id, incoming_id, update_id, synthetic, digest)
                VALUES (?,?,?,?,?,?) ON CONFLICT(user_id) DO NOTHING
            """, (uid, mid, incoming_id, update_id, int(synthetic), hashlib.sha256(row[0].encode()).digest()))

    def opening(self, uid: int, question: str, before: int, window: int) -> dict[str, str]:
        """Quote only the start of the delivered message. Prose is not proof of a scene fact."""
        if not self.opening_recall or window < 0 or not _OPENING_QUESTION.fullmatch(question.strip()):
            return {}
        with managed_connection(self.path) as db:
            row = db.execute("""
                SELECT m.content, r.digest, q.content FROM first_reply_refs r
                JOIN messages m ON m.id=r.message_id AND m.tg_user_id=r.user_id AND m.role='assistant'
                JOIN messages i ON i.id=r.incoming_id AND i.tg_user_id=r.user_id AND i.role='user'
                JOIN messages q ON q.id=? AND q.tg_user_id=r.user_id AND q.role='user'
                WHERE r.user_id=? AND i.id<m.id AND m.id<q.id
                  AND m.id NOT IN (SELECT id FROM messages WHERE tg_user_id=r.user_id
                                   AND id<q.id ORDER BY id DESC LIMIT ?)
            """, (before, uid, window)).fetchone()
        if not row or row[2].strip() != question.strip() or not row[0].strip():
            return {}
        if hashlib.sha256(row[0].encode()).digest() != row[1]:
            return {}
        return {"Начало моего первого ответа в этой переписке (цитата из сообщения)": row[0][:240]}

    @staticmethod
    def reply_cues(brain: Brain, scope: str, text: str) -> dict[str, list[str]]:
        # An incidental word in a plan must not return the reminder before its due date.
        if getattr(getattr(brain, "profile", None), "memory_routing", False) and not capture_intention(text):
            return {"memory_cues": cues(scope, text)}
        return {}

    @staticmethod
    def _source_id(scope, mid, role, event, kind, stamp, text):
        # The row number is only a locator. Verify scope, role and exact bytes on every read.
        raw = "\0".join((scope, str(mid), role, event, kind, stamp, text))
        return f"m.{mid}." + hashlib.sha256(raw.encode()).hexdigest()

    async def register(self, brain: Brain, scope: str, uid: int, mid: int, event: str, kind: str, *, own: bool) -> None:
        if not getattr(getattr(brain, "profile", None), "memory_routing", False):
            return
        role = "assistant" if own else "user"
        try:
            with managed_connection(self.path) as db:
                row = db.execute(
                    "SELECT created_at,content FROM messages WHERE id=? AND tg_user_id=? AND role=?",
                    (mid, uid, role),
                ).fetchone()
            if not row:
                return
            stamp, original = row
            source = MemorySource(
                source_id=self._source_id(scope, mid, role, event, kind, stamp, original),
                observer_id="kristina_affection", author_id="kristina_affection" if own else "peer",
                channel="reply" if own else "observation", event_id=event, kind=kind,
                occurred_at=datetime.fromisoformat(stamp), delivery_id=f"delivered:{mid}" if own else None,
            )
            await brain.record_memory_source(scope, source=source)
        except Exception as exc:
            # A transient loss of the index must not retry a send or disable established scene handling.
            logger.warning("Memory source unavailable (%s)", type(exc).__name__)

    def routed_quote(
        self, uid: int, scope: str, memory: dict, question: str, before: int, window: int,
        *, trace: dict | None = None,
    ) -> dict[str, str]:
        """Resolve an out-of-window source. Keep text and diagnostics in separate channels."""
        audit = trace if trace is not None else {}
        audit.clear()
        rejected: dict[str, int] = {}
        audit.update(status="no_match", rejected=rejected)

        def reject(reason: str) -> None:
            rejected[reason] = rejected.get(reason, 0) + 1
            audit.setdefault("first_rejection", reason)
            audit["status"] = audit["first_rejection"]

        imperative = self.coordinated and bool(_REMIND.fullmatch(question))
        if window < 0 or not (question.endswith("?") or imperative):
            audit["status"] = "not_requested"
            return {}
        if memory["attention"].get("ambiguous"):
            audit["status"] = "ambiguous"
            return {}
        first = bool(re.search(r"\b(?:перв\w*|first)\b", question, re.I))
        query = set(cues(scope, question))
        result = {}
        with managed_connection(self.path) as db:
            for item in memory["working"]:
                if item.get("reason") != "direct" or item.get("zone") != "association":
                    reject("not_direct")
                    continue
                origin = item.get("origin", {})
                channel, kind = origin.get("channel"), origin.get("kind")
                own = channel == "reply"
                source_id = origin.get("source_id")
                if (channel not in ("reply", "observation")
                        or kind not in (("statement", "fiction") if own else ("reported",))
                        or origin.get("author_id") != ("kristina_affection" if own else "peer")
                        or origin.get("observer_id") != "kristina_affection"
                        or not isinstance(source_id, str) or item.get("source_id") != source_id
                        or not isinstance(origin.get("event_id"), str) or item.get("event_id") != origin["event_id"]
                        or item.get("channel") != channel or item.get("source") != kind):
                    reject("invalid_origin")
                    continue
                matches = set(item.get("matched", []))
                if first and f"@first.{channel}" not in matches:
                    if not (own and "@first" in matches and _OPENING_QUESTION.fullmatch(question)):
                        reject("not_first")
                        continue
                keys = matches & query
                topical = matches & {"@prospective", "@emotional", "@creative"}
                need_pair = not first and (imperative or not topical)
                if need_pair and (len(keys) < 2 or self.coordinated and len(_anchors(scope, question, keys)) < 2):
                    reject("weak_match")
                    continue
                locator = re.fullmatch(r"m\.([1-9][0-9]{0,18})\.[0-9a-f]{64}", source_id)
                if not locator or (mid := int(locator[1])) >= min(before, 2**63):
                    reject("invalid_origin")
                    continue
                role = "assistant" if own else "user"
                row = db.execute("""
                    SELECT m.created_at,m.content,q.content,
                        m.id IN (SELECT id FROM messages WHERE tg_user_id=? AND id<?
                                 ORDER BY id DESC LIMIT ?) AS in_window
                    FROM messages m JOIN messages q ON q.tg_user_id=m.tg_user_id AND q.id=? AND q.role='user'
                    WHERE m.tg_user_id=? AND m.id=? AND m.role=?
                """, (uid, before, window, before, uid, mid, role)).fetchone()
                if not row:
                    reject("unavailable")
                    continue
                if row[3]:
                    reject("in_window")
                    continue
                if row[2].strip() != question or source_id != self._source_id(
                    scope, mid, role, origin["event_id"], kind, row[0], row[1]
                ):
                    reject("stale")
                    continue
                if first and db.execute(
                    "SELECT 1 FROM messages WHERE tg_user_id=? AND role=? AND id<? LIMIT 1", (uid, role, mid),
                ).fetchone():
                    reject("not_first")
                    continue
                original = row[1]
                anchors = _anchors(scope, original, keys) if self.coordinated and not first else []
                if self.coordinated and need_pair and len(anchors) < 2:
                    reject("weak_match")
                    continue
                if self.coordinated and need_pair:
                    # Another equally strong source can fall outside the working budget.
                    coord = memory.get("coordination", {})
                    if coord.get("status") == "partial" or any(
                        entry["source_id"] != source_id and entry["hits"] >= len(keys)
                        for entry in coord.get("index", ())
                    ):
                        audit["status"] = "ambiguous"
                        return {}
                if result and source_id != resolved:
                    audit["status"] = "ambiguous"
                    return {}
                label = {"statement": "Мои слова", "reported": "Слова собеседника",
                         "fiction": "Мой художественный текст"}[kind]
                if self.stale_note is not None and not own and _only_questions(row[1]):
                    reject("question_only")
                    continue  # Его прежний вопрос — не воспоминание.
                resolved = source_id
                spans = _quote_spans(original, anchors)
                truncated = spans != [[0, len(original)]]
                when = f"{self._when(mid, row[0])}; " if self.stale_note is not None else ""
                for start, stop in spans:
                    part = f", фрагмент {start + 1}–{stop} из {len(original)}" if self.coordinated and truncated else ""
                    result[f"{label} ({when}цитата из сообщения{part}, не подтверждение события)"] = original[start:stop]
                if not imperative:
                    break
        if result:
            audit.update(status="resolved", source_id=resolved, spans=spans, truncated=truncated)
        return result

    def _when(self, mid: int, stamp: str) -> str:
        note = self.stale_note(mid) if self.stale_note else ""
        return f"сказано {stamp[:10]}" + (f"; {note}" if note else "")

    def _link(self, uid: int, message_id: int, event: str, kind: str, quote: str,
              *, due: str | None = None, due_zone: str | None = None) -> bool:
        # Если за время запроса произошёл /clear, старого сообщения больше нет.
        role = "assistant" if kind in ("plan", "dream") else "user"
        with managed_connection(self.path) as db:
            result = db.execute("""
                INSERT OR IGNORE INTO memory_refs(message_id,user_id,event_id,kind,start,size,due,due_zone)
                SELECT id,tg_user_id,?,?,instr(content,?),?,?,? FROM messages
                WHERE tg_user_id=? AND id=? AND role=? AND instr(content,?)>0
            """, (event, kind, quote, len(quote), due, due_zone, uid, message_id, role, quote))
            return bool(result.rowcount)

    async def observe(
        self, brain: Brain, scope: str, uid: int, mid: int, event: str, text: str, scene: SceneContinuity,
    ) -> bool:
        """Один пакет на применённое событие. Возвращает True, если поменялась текущая сцена."""
        current = scene.place_source_id == mid or any(p.source_id == mid for p in scene.distinct)
        fragment = text.strip()
        past = len(fragment) <= 240 and _PAST.fullmatch(fragment) and not _DOUBT.search(fragment)
        kind = "confirmed" if current or past else "dream" if _DREAM.match(fragment) else "reported"
        await self.register(brain, scope, uid, mid, event, kind, own=False)
        if current:
            previous = (await brain.scene_memory(scope))["facts"]
            facts = []
            clock = {}
            if scene.place_source_id == mid:
                if getattr(brain.profile, "scene_clock", False) and (zone := scene.agent_timezone()):
                    clock["agent_timezone"] = zone
                place = _place(scope, scene.place)
                for old in previous:
                    if (old["subject"], old["relation"]) == ("pair", "place") and old["value"] != place["value"]:
                        place["replaces"] = old["event_id"]
                facts.append(place)
            if any(p.source_id == mid for p in scene.distinct):
                active = _people(scope, scene)
                # Снимаем только наши вытесненные записи. У одной пары не более четырёх групп.
                for old in previous:
                    if (old["relation"] == "alias" and old["subject"].startswith("person:k:")
                            and not any(f["subject"] == old["subject"] for f in active)):
                        facts.append({"subject": old["subject"], "relation": "alias",
                                      "value": None, "replaces": old["event_id"]})
                fresh = SceneContinuity(distinct=tuple(p for p in scene.distinct if p.source_id == mid))
                facts.extend(_people(scope, fresh))
            await brain.observe_scene(scope, event_id=event, source="confirmed", facts=facts, **clock)
            return True

        if kind == "dream":
            await self._image(brain, scope, uid, mid, event, fragment, own=False)
        elif past:
            await brain.observe_scene(
                scope, event_id=event, source="confirmed", episode_id=f"past:{event}",
                facts=[{"subject": "peer", "relation": "recollection", "value": _key(scope, fragment)}],
                cues=cues(scope, fragment),
            )
            self._link(uid, mid, event, "past", fragment)
        return False

    async def _image(self, brain: Brain, scope: str, uid: int, mid: int, event: str, text: str, *, own: bool) -> None:
        # В ассоциацию входит только начало сна, без рекламного хвоста.
        quote = text.split("\n", 1)[0][:240]
        labels = cues(scope, quote)
        facts = [{"subject": "self" if own else "peer", "relation": "image", "value": _key(scope, quote)}]
        if own:
            await brain.record_dream(scope, reply_id=event, facts=facts, cues=labels)
        else:
            await brain.observe_scene(scope, event_id=event, source="dream", facts=facts, cues=labels)
            self._link(uid, mid, event, "reported_dream", quote)

    async def dream(self, brain: Brain | None, scope: str, uid: int, mid: int, text: str, automatic: bool) -> None:
        event = f"dream:{mid}"
        # Тип доставленного сообщения известен и при отказе облака или повторном вопросе.
        if not self._link(uid, mid, event, "dream", text) or brain is None:
            return
        recorded = await brain.record_assistant_reply(
            scope_id=scope, reply_id=event, reply_text=text, is_proactive=automatic,
            **self.reply_cues(brain, scope, text),
        )
        if recorded.get("accepted") is True:
            await self.register(brain, scope, uid, mid, event, "dream", own=True)
            await self._image(brain, scope, uid, mid, event, text.strip(), own=True)

    async def plan(self, brain: Brain, scope: str, uid: int, mid: int, event: str, text: str) -> None:
        quote = capture_intention(text)
        if not quote:
            return
        delivered = brain.now()
        zone = await _plan_zone(brain, scope)
        day = delivered.astimezone(zone).date() + timedelta(days=1)
        topic = _key(scope, quote)
        await brain.remember_intention(
            scope, reply_id=event, intention_id=f"plan:{event}", topic=topic,
            target={"subject": topic, "relation": "status", "value": "done"},
            cues=cues(scope, quote), not_before=datetime.combine(day, time.min, zone),
        )
        self._link(uid, mid, event, "plan", quote, due=day.isoformat(), due_zone=zone.key)

    async def retire(self, brain: Brain, scope: str, uid: int, event: str) -> None:
        """Снять истёкшее напоминание при следующем входящем. Выполнение из времени не выводится."""
        now = _home_now(brain)
        with managed_connection(self.path) as db:
            rows = db.execute(
                "SELECT event_id, due, due_zone FROM memory_refs WHERE user_id=? AND due IS NOT NULL", (uid,),
            ).fetchall()
        for plan_id, due, zone in rows:
            if due >= _plan_day(now, zone):
                continue
            try:
                await brain.resolve_intention_memory(
                    scope, intention_id=f"plan:{plan_id}", event_id=event, outcome="withdrawn",
                )
            except Exception as exc:  # noqa: BLE001 — отказ одной записи не отключает чтение остальных
                # Закрытие могло сохраниться в ядре до перезапуска бота.
                reason = getattr(exc, "detail", str(exc))
                if reason not in ("intention already resolved", "no pending intention with this id"):
                    logger.warning("Could not retire an expired reminder (%s)", type(exc).__name__)
                    continue
            with managed_connection(self.path) as db:
                db.execute("DELETE FROM memory_refs WHERE user_id=? AND event_id=?", (uid, plan_id))

    def project(self, uid: int, scope: str, memory: dict[str, Any], scene: SceneContinuity,
                home_now: datetime, *, exclude: str = "", audit: dict | None = None) -> dict[str, object]:
        """Разрешаем только локальные источники той же пары, роли и категории."""
        result: dict[str, object] = {}
        collisions = {a["alias"] for a in memory["attention"]["ambiguous"]}
        ambiguous = [p.first.split()[0] for p in scene.distinct if _key(scope, p.first.split()[0]) in collisions]
        if ambiguous:
            result["Имя неоднозначно"] = ambiguous
        types = {
            ("episode", "confirmed", "observation", "past"): "Слова собеседника о прошлом",
            ("association", "dream", "reply", "dream"): "Мой сон, без подтверждения наяву",
            ("association", "dream", "observation", "reported_dream"): "Сон собеседника",
            ("prospective", "intention", "reply", "plan"): "Мой план на сегодня, результат неизвестен",
        }
        if not memory["working"]:
            return result
        stamp_column = ", m.created_at" if (self.stale_note is not None or audit is not None) else ""
        with managed_connection(self.path) as db:
            for trace in memory["working"]:
                if trace["event_id"] == exclude or trace["reason"] == "recent" or trace["zone"] == "scene":
                    continue
                # Голое имя тёзок не позволяет вернуть поступок одного из них.
                if trace["matched"] and set(trace["matched"]) <= collisions and trace["zone"] != "prospective":
                    continue
                # A dated label needs created_at; a coordinated read needs the full row.
                extra = ", m.role, m.content, r.start, r.size" if audit is not None else ""
                row = db.execute(f"""
                    SELECT kind, substr(m.content,r.start,r.size), due, due_zone, m.id{stamp_column}{extra}
                    FROM memory_refs r JOIN messages m ON m.id=r.message_id AND m.tg_user_id=r.user_id
                    WHERE r.user_id=? AND r.event_id=?
                """, (uid, trace["event_id"])).fetchone()
                if not row:
                    continue
                kind, quote, due, zone, mid = row[:5]
                rest = list(row[5:])
                stamp = rest.pop(0) if (self.stale_note is not None or audit is not None) else None
                label = types.get((trace["zone"], trace["source"], trace.get("channel"), kind))
                if not label or label in result:
                    continue
                if due is not None and due != _plan_day(home_now, zone):
                    if audit is not None:
                        audit["status"] = "out_of_date"
                    continue
                if audit is not None:
                    role, original, start, size = rest
                    own = trace["channel"] == "reply"
                    origin = trace.get("origin", {})
                    category = "statement" if kind == "plan" else trace["source"]
                    sid = self._source_id(scope, mid, role, trace["event_id"], category, stamp, original)
                    if (role != ("assistant" if own else "user") or not quote or start < 1 or size != len(quote)
                            or trace.get("source_id") != sid or origin.get("source_id") != sid
                            or origin.get("observer_id") != "kristina_affection"
                            or origin.get("author_id") != ("kristina_affection" if own else "peer")
                            or origin.get("event_id") != trace["event_id"] or origin.get("kind") != category
                            or origin.get("channel") != trace["channel"]):
                        audit["status"] = "stale"
                        continue
                    if kind == "plan":
                        focus = memory["coordination"]["reflection"]
                        if (focus["action"] != "revisit_intention" or focus["source_id"] != sid
                                or focus["intention_id"] != trace["intention_id"] or not due):
                            audit["status"] = "not_selected"
                            continue
                    audit.setdefault("resolved", []).append(sid)
                if self.stale_note is not None and kind == "past":
                    label += f" ({self._when(mid, stamp)})"
                result[label] = quote.strip().split("\n", 1)[0][:240] if kind == "dream" else quote
        return result

    async def context(
        self, brain: Brain, scope: str, uid: int, scene: SceneContinuity, *,
        labels: list[str], memory: dict[str, Any] | None = None, exclude: str = "", question: str = "",
        audit: dict | None = None, before: int | None = None, window: int = 20,
    ) -> dict[str, object]:
        # Та же строгая грамматика. Вопрос запускает проверку, но никогда не становится фактом.
        candidate = ""
        if question.endswith("?") and not re.search(r"[.!?\n]", question[:-1]):
            candidate = SceneContinuity().observe(1, "user", question[:-1]).place
        if candidate:
            memory = await brain.recall_memory(scope, cues=labels, probe=[_place(scope, candidate)])
        elif memory is None:
            memory = await brain.recall_memory(scope, cues=labels)
        if audit is not None:
            coord = memory.get("coordination")
            if not coord:
                audit["status"] = "unavailable"
                return {}
            audit.update(status="no_match", revision=memory["revision"], selection=coord["status"],
                         candidates=len(coord["index"]), working=len(memory["working"]),
                         focus=coord["reflection"]["action"], sources=coord["selected_sources"])
        data = self.project(uid, scope, memory, scene, _home_now(brain), exclude=exclude, audit=audit)
        if candidate:
            probe = memory["probe"]
            evidence = probe["slots"][0]["evidence"]
            # Прежняя запись сервера после офлайн-поправки не перевешивает журнал.
            if evidence and scene.place and evidence["value"] == _key(scope, scene.place):
                status = "подтверждено" if probe["status"] == "verified" else "противоречит текущему месту"
                data["Проверка места в вопросе"] = [candidate, status]
            elif not scene.place:
                data["Проверка места в вопросе"] = [candidate, "нет подтверждения"]
        if audit is not None:
            if data:
                audit["status"] = "projected"
            elif before is not None and audit["status"] == "no_match":
                # Resolve against the exact packet used above, even after the scene changed.
                quote_trace: dict[str, Any] = {}
                data.update(self.routed_quote(uid, scope, memory, question, before, window, trace=quote_trace))
                audit.update(quote_trace)
        return data
