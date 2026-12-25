"""Перевод состояния BrainEngine в блок system prompt для отвечающей модели.

Модуль не зависит от Telegram и от конкретной версии kristina-brain-core: он читает
словари, которые отдают BrainEngine.ingest_message / heartbeat_tick, и обращается к
движку только через утиную типизацию. Поэтому его можно тестировать на реальном ядре
с FixedClock без сети и без LLM.

Три правила, ради которых модуль написан:
1. В промпт идёт изменение относительно нормы персоны, а не абсолютный уровень оси:
   иначе модель в любой ситуации видит одни и те же три «ведущие оси».
2. Медленные моды переводятся в поведенческие подсказки. Технические имена мод
   (включая «раны») и числа в промпт не попадают.
3. Состояние управляет формой ответа (длина, сдержанность) и никогда не становится
   поводом упрекнуть собеседника.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

# Порог, ниже которого отклонение быстрой оси от нормы считается шумом.
AXIS_THRESHOLD = 0.06
# Порог отклонения медленной моды от её baseline (ядро считает моду сдвинутой с 0.03).
MODE_THRESHOLD = 0.05
MAX_AXIS_PHRASES = 3
MAX_MODE_HINTS = 2
MAX_RECENT_THOUGHTS = 2

# (слабое, заметное, сильное) отклонение: границы 0.15 и 0.30.
_AXIS_PHRASES: dict[tuple[str, int], tuple[str, str, str]] = {
    ("energy", +1): ("чуть бодрее обычного", "бодра и заряжена", "на подъёме, энергии через край"),
    ("energy", -1): ("немного устала", "устала, сил мало", "вымотана"),
    ("happiness", +1): ("в хорошем настроении", "ей тепло и радостно", "счастлива, это трудно скрыть"),
    ("happiness", -1): ("настроение чуть просело", "настроение испорчено", "на душе тяжело"),
    ("curiosity", +1): ("ей любопытно", "ей очень интересно", "захвачена любопытством"),
    ("curiosity", -1): ("интерес чуть притух", "ей скучновато", "ей скучно"),
    ("anxiety", +1): ("слегка тревожно", "тревожится", "сильно встревожена"),
    ("anxiety", -1): ("спокойнее обычного", "спокойна и расслаблена", "полностью расслаблена"),
    ("loneliness", +1): ("немного соскучилась по общению", "соскучилась", "очень соскучилась"),
    ("loneliness", -1): ("общения ей сейчас хватает", "наобщалась, одиночества нет", "общением сыта"),
    ("creativity", +1): ("тянет на образы", "в творческом настроении", "фантазия разыгралась"),
    ("creativity", -1): ("мыслит приземлённее обычного", "не до фантазий", "совсем не до фантазий"),
    ("irritation", +1): ("слегка задета", "раздражена", "сильно раздражена"),
    ("irritation", -1): ("благодушна", "благодушна, её трудно задеть", "благодушна, её трудно задеть"),
}

# Поведенческие подсказки для медленных мод. Ключ: (имя моды в ядре, знак отклонения).
# Тексты намеренно не содержат имён мод и слов вроде «рана».
_MODE_HINTS: dict[tuple[str, int], str] = {
    ("social_overload", +1): "общения было много — отвечает короче, без напора",
    ("social_overload", -1): "общение не утомляет, ресурс на разговор есть",
    ("withdrawal_147", +1): "держит дистанцию, не спешит открываться",
    ("withdrawal_147", -1): "открыта, легко идёт на близость в разговоре",
    ("crisis_957", +1): "насторожена и собрана, сейчас не до лёгкости",
    ("crisis_957", -1): "спокойна, никакой настороженности",
    ("abandonment_wound", +1): "доверие просело; теплеет медленно и только в ответ на тепло собеседника",
    ("abandonment_wound", -1): "с этим человеком ей спокойно, доверяет больше обычного",
    ("invisibility_wound", +1): "чувствует себя неуслышанной — меньше инициативы, о своём говорит скупо",
    ("invisibility_wound", -1): "чувствует, что её слышат и замечают",
    ("validation_need", +1): "чуть больше обычного ждёт отклика на свои слова, но не выпрашивает его",
    ("empathy_963", +1): "глубоко настроена на собеседника, тонко слышит его состояние",
    ("empathy_963", -1): "меньше обычного настроена на чужие чувства",
    ("creativity_357", +1): "тянет на образы, сцены, игру воображения",
    ("aesthetic_drive", +1): "обострено чувство красоты — замечает детали, свет, звук",
    ("agency_exec", +1): "собранна и инициативна, охотно ведёт разговор сама",
    ("self_critique", +1): "недовольна собой, может иронизировать над собственной неловкостью",
    ("core_741", +1): "устойчива и уверена в себе",
}

# Моды, положительный сдвиг которых означает «нужна дистанция»: при нём ответ
# становится сдержаннее независимо от того, что посчитал ResponsePacingEngine.
_DISTANCE_MODES = frozenset({"withdrawal_147", "abandonment_wound", "social_overload"})

_REACTION_PHRASES = {
    "warmth": "реплика согрела, ей приятно",
    "curiosity": "реплика зацепила, ей любопытно",
    "concern": "реплика встревожила, ей не всё равно",
    "frustration": "реплика задела",
    "neutral": "реплика ровная, сильного отклика нет",
}

# Что собеседнику нужно от разговора (user_need из companion_appraisal).
_NEED_LABELS = {
    "support": "поддержка",
    "listen": "выговориться",
    "advice": "совет",
    "play": "игра и флирт",
    "closeness": "близость и тепло",
}

_PROACTIVE_NOTES = {
    "ru": {
        "talk": "Тебе захотелось побыть с собеседником.",
        "share": "Тебе хочется поделиться чем-то своим.",
        "ask": "Тебе любопытно, как у него складываются дела.",
    },
    "en": {
        "talk": "You feel like spending some time together.",
        "share": "You feel like sharing something of your own.",
        "ask": "You are curious about how things have been going for them.",
    },
}

_HEADER = (
    "[ВНУТРЕННЕЕ СОСТОЯНИЕ КРИСТИНЫ — настроение задаёт тон, ритм и степень открытости. "
    "Не называй состояние вслух, не упоминай "
    "числа, шкалы и технические термины, не предъявляй своё состояние собеседнику и не упрекай "
    "его за паузы, молчание или резкость]"
)

_WS_RE = re.compile(r"\s+")


def _clean(value: Any, limit: int) -> str:
    """Одна строка ограниченной длины: текст приходит от LLM-аппрайзера поверх ввода пользователя."""
    return _WS_RE.sub(" ", str(value or "")).strip()[:limit]


def _grade(deviation: float) -> int:
    magnitude = abs(deviation)
    if magnitude >= 0.30:
        return 2
    if magnitude >= 0.15:
        return 1
    return 0


def _parse_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _ago(delta_hours: float) -> str:
    if delta_hours < 1.5:
        return "около часа назад"
    if delta_hours < 20:
        return f"{round(delta_hours)} ч назад"
    days = max(1, round(delta_hours / 24))
    if days == 1:
        return "вчера"
    return f"{days} дн. назад"


def axis_baseline(brain: Any) -> dict[str, float] | None:
    """Норма быстрых осей для профиля персоны (None, если мозг её не отдаёт)."""
    getter = getattr(brain, "baseline", None)
    if not callable(getter):
        return None
    try:
        raw = getter()
    except Exception:  # noqa: BLE001 — отсутствие нормы не должно ронять ответ
        return None
    if not isinstance(raw, Mapping):
        return None
    return {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float))}


def axis_deviations(fast: Mapping[str, Any], baseline: Mapping[str, float] | None) -> dict[str, float]:
    """Отклонения быстрых осей от нормы персоны: {ось: значение − норма}; {} без нормы."""
    state = fast.get("state") if isinstance(fast, Mapping) else None
    if not isinstance(state, Mapping) or not baseline:
        return {}
    return {
        str(name): float(value) - float(baseline[name])
        for name, value in state.items()
        if isinstance(value, (int, float)) and name in baseline
    }


def distance_active(ingest_res: Mapping[str, Any] | None) -> bool:
    """Держит ли Кристина сейчас дистанцию (медленные моды после резкости выше нормы)."""
    if not isinstance(ingest_res, Mapping):
        return False
    return _needs_distance(_shifted_modes(ingest_res.get("dominant_modes")))


def _axis_line(fast: Mapping[str, Any], baseline: Mapping[str, float] | None) -> str:
    deviations = list(axis_deviations(fast, baseline).items())
    if not deviations:
        return ""
    notable = sorted(
        (item for item in deviations if abs(item[1]) >= AXIS_THRESHOLD),
        key=lambda item: abs(item[1]),
        reverse=True,
    )[:MAX_AXIS_PHRASES]
    phrases = []
    for name, deviation in notable:
        variants = _AXIS_PHRASES.get((name, 1 if deviation > 0 else -1))
        if variants:
            phrases.append(variants[_grade(deviation)])
    if not phrases:
        return "Сейчас: ровное, обычное для неё состояние"
    return "Сейчас: " + "; ".join(phrases)


def _shifted_modes(dominant_modes: Any) -> list[tuple[str, float]]:
    shifted: list[tuple[str, float]] = []
    if not isinstance(dominant_modes, list):
        return shifted
    for mode in dominant_modes:
        if not isinstance(mode, Mapping):
            continue
        deviation = mode.get("deviation")
        if not isinstance(deviation, (int, float)) or abs(deviation) < MODE_THRESHOLD:
            continue
        shifted.append((str(mode.get("name") or ""), float(deviation)))
    return sorted(shifted, key=lambda item: abs(item[1]), reverse=True)


def _mode_line(shifted: list[tuple[str, float]]) -> str:
    hints = []
    for name, deviation in shifted:
        hint = _MODE_HINTS.get((name, 1 if deviation > 0 else -1))
        if hint and hint not in hints:
            hints.append(hint)
    if not hints:
        return ""
    return "Глубже (копится днями): " + "; ".join(hints[:MAX_MODE_HINTS])


def _needs_distance(shifted: list[tuple[str, float]]) -> bool:
    return any(name in _DISTANCE_MODES and deviation > 0 for name, deviation in shifted)


def _background_line(fast: Mapping[str, Any], distance: bool) -> str:
    """Напоминание о недавнем напряжённом моменте — только пока дистанция ещё держится."""
    if not distance:
        return ""
    now = _parse_dt(fast.get("updated_at")) or datetime.now(timezone.utc)
    experiences = fast.get("recent_experiences")
    last_tense: datetime | None = None
    if isinstance(experiences, list):
        for item in reversed(experiences):
            if isinstance(item, Mapping) and item.get("reaction") == "frustration":
                last_tense = _parse_dt(item.get("at"))
                break
    if last_tense is None:
        return "Фон: недавно в разговоре был напряжённый момент, осадок ещё не ушёл"
    hours = max(0.0, (now - last_tense).total_seconds() / 3600.0)
    if hours < 0.5:
        return "Фон: напряжённый момент случился только что"
    return f"Фон: {_ago(hours)} в разговоре был напряжённый момент, осадок ещё не ушёл"


def _local_time(fast: Mapping[str, Any]) -> str:
    # Время последней эмоции может на несколько часов отставать от текущего.
    moment = _parse_dt(fast.get("local_now")) or _parse_dt(fast.get("updated_at"))
    tz_name = fast.get("timezone")
    if moment is None or not isinstance(tz_name, str):
        return ""
    try:
        return moment.astimezone(ZoneInfo(tz_name)).strftime("%H:%M")
    except Exception:  # noqa: BLE001 — неизвестная таймзона не должна ронять ответ
        return ""


def _day_part(hour: int) -> str:
    if 5 <= hour < 11:
        return "утро"
    if 11 <= hour < 17:
        return "день"
    if 17 <= hour < 23:
        return "вечер"
    return "ночь"


def _time_line(fast: Mapping[str, Any]) -> str:
    """Время суток у самой Кристины: без него она не может сказать «у меня тут вечер»."""
    clock = _local_time(fast)
    if not clock:
        return ""
    part = "ночь" if bool(fast.get("is_night")) else _day_part(int(clock[:2]))
    return f"Её время: {clock}, {part}"


def _recent_thoughts_line(
    fast: Mapping[str, Any], current_reflection: str, tracked: Sequence[str] = (),
) -> str:
    """Две предыдущие мысли Кристины — о разговорах и о своих делах; её эмоциональная память эпизодов."""
    experiences = fast.get("recent_experiences")
    if not isinstance(experiences, list):
        return ""
    now = _parse_dt(fast.get("updated_at")) or datetime.now(timezone.utc)
    current = _clean(current_reflection, 200)
    picked: list[str] = []
    for item in reversed(experiences):
        if not isinstance(item, Mapping):
            continue
        thought = _clean(item.get("reflection"), 120)
        moment = _parse_dt(item.get("at"))
        if not thought or moment is None or any(t.startswith(thought) for t in tracked):
            continue
        hours = max(0.0, (now - moment).total_seconds() / 3600.0)
        if hours < 0.5 or (current and current.startswith(thought)):
            continue  # это текущий ход или реплики одной и той же беседы
        picked.append(f"{_ago(hours)} — «{thought}»")
        if len(picked) == MAX_RECENT_THOUGHTS:
            break
    if not picked:
        return ""
    return "Её недавние мысли: " + "; ".join(picked)


def _state_lines(
    ingest_res: Mapping[str, Any], baseline: Mapping[str, float] | None
) -> list[str]:
    """Строки настроения Кристины — по ним отвечающая модель задаёт и форму ответа."""
    fast = ingest_res.get("fast_state")
    fast_map: Mapping[str, Any] = fast if isinstance(fast, Mapping) else {}
    shifted = _shifted_modes(ingest_res.get("dominant_modes"))
    distance = _needs_distance(shifted)
    lines = [
        _axis_line(fast_map, baseline),
        _mode_line(shifted),
        _background_line(fast_map, distance),
        _time_line(fast_map),
    ]
    return [line for line in lines if line]


def describe_state(snapshot: Mapping[str, Any] | None, baseline: Mapping[str, float] | None = None) -> list[str]:
    """Состояние Кристины словами — вход для аппрайзера.

    snapshot — результат snapshot_for_prompt или ingest_message.
    """
    if not isinstance(snapshot, Mapping):
        return []
    return _state_lines(snapshot, baseline)


# Усталость из ядра (ADR-0006): тон ответа, а не глухота. Только для заметной усталости.
_FATIGUE_LINES = {
    "tired": "Сил сейчас мало: она устала — отвечает короче и тише, без лишней инициативы, но не холодно",
    "exhausted": "Она вымотана: коротко и мягко, без новых тем; может честно сказать, что сегодня без сил",
}


def fatigue_line(res: Mapping[str, Any] | None) -> str:
    """Строка об усталости Кристины для блока состояния или ''."""
    fatigue = res.get("fatigue") if isinstance(res, Mapping) else None
    level = fatigue.get("level") if isinstance(fatigue, Mapping) else None
    return _FATIGUE_LINES.get(str(level or ""), "")


def format_brain_context(
    ingest_res: Mapping[str, Any] | None,
    world_ctx: Mapping[str, Any] | None,
    *,
    baseline: Mapping[str, float] | None = None,
    counterpart_affect: str = "",
    counterpart_need: str = "",
    extra_lines: Sequence[str] = (),
    tracked: Sequence[str] = (),
) -> str:
    """Собирает блок состояния для system prompt.

    ingest_res — результат BrainEngine.ingest_message либо снимок из snapshot_for_prompt
    (для проактивного сообщения, где реплики собеседника нет).
    baseline — норма быстрых осей из axis_baseline(); без неё строка «Сейчас» опускается.
    counterpart_affect / counterpart_need — что чувствует собеседник и что ему нужно
    (из companion_appraisal.Counterpart); пустые значения строк не добавляют.
    Потребность собеседника входит в блок как контекст для её настроения.
    extra_lines — готовые строки о жизни Кристины между разговорами (например, мысль о теме).
    """
    parts: list[str] = []
    reflection = ""
    if isinstance(ingest_res, Mapping):
        appraisal = ingest_res.get("appraisal")
        if isinstance(appraisal, Mapping):
            reaction = _REACTION_PHRASES.get(str(appraisal.get("reaction") or ""))
            topic = _clean(appraisal.get("topic"), 80)
            if reaction:
                parts.append(f"Отклик на реплику: {reaction}" + (f" (тема: {topic})" if topic else ""))
            reflection = _clean(appraisal.get("reflection"), 200)
            if reflection:
                parts.append(f"Внутренняя мысль Кристины: {reflection}")

    need = str(counterpart_need or "")
    affect = _clean(counterpart_affect, 80)
    if affect:
        parts.append(f"Собеседник сейчас: {affect}")
    need_label = _NEED_LABELS.get(need)
    if need_label:
        parts.append(f"Собеседнику сейчас нужно: {need_label}")

    if isinstance(ingest_res, Mapping):
        parts.extend(_state_lines(ingest_res, baseline))
        tired = fatigue_line(ingest_res)
        if tired:
            parts.append(tired)
        fast = ingest_res.get("fast_state")
        thoughts_line = _recent_thoughts_line(fast if isinstance(fast, Mapping) else {}, reflection, tracked)
        if thoughts_line:
            parts.append(thoughts_line)
        parts.extend(line for line in (_clean(x, 320) for x in extra_lines) if line)
    else:
        parts.extend(line for line in (_clean(x, 320) for x in extra_lines) if line)

    if isinstance(world_ctx, Mapping):
        prompt_line = _clean(world_ctx.get("prompt_line"), 400)
        if prompt_line:
            parts.append(f"Контекст мира и окружения: {prompt_line}")
        elif world_ctx.get("counterparty_location") or world_ctx.get("environment_cues"):
            parts.append(
                f"Окружение собеседника: локация={world_ctx.get('counterparty_location')}, "
                f"детали={world_ctx.get('environment_cues')}"
            )

    if not parts:
        return ""
    return "\n\n" + _HEADER + "\n" + "\n".join(f"- {p}" for p in parts)


def tick_wants_send(tick: Mapping[str, Any] | None) -> bool:
    """True, если BrainEngine.heartbeat_tick решил написать первым.

    Ядро отдаёт решение в effective_decision.action ("message" | "none"). Старые формы
    (should_send / send / decision) оставлены для совместимости с прежними версиями.
    """
    if not isinstance(tick, Mapping):
        return False
    effective = tick.get("effective_decision")
    if isinstance(effective, Mapping):
        return str(effective.get("action", "")).lower() == "message"
    if tick.get("should_send") is True or tick.get("send") is True:
        return True
    decision = tick.get("decision")
    if isinstance(decision, Mapping):
        return decision.get("should_send") is True or str(decision.get("action", "")).lower() in (
            "send",
            "reach_out",
            "message",
        )
    return str(decision or "").lower() in ("send", "reach_out", "message")


def proactive_intention(tick: Mapping[str, Any] | None) -> str:
    """Намерение проактивного сообщения из тика: talk | share | ask (по умолчанию talk)."""
    effective = tick.get("effective_decision") if isinstance(tick, Mapping) else None
    intention = str(effective.get("intention") or "") if isinstance(effective, Mapping) else ""
    return intention if intention in ("talk", "share", "ask") else "talk"


def proactive_intention_note(intention: str, lang: str = "ru") -> str:
    """Фраза для system prompt о том, зачем Кристина пишет первой."""
    notes = _PROACTIVE_NOTES["ru" if lang == "ru" else "en"]
    return notes.get(intention, notes["talk"])


async def claim_proactive_slot(
    brain: Any,
    scope_id: str,
    *,
    silence_hours: float | None,
    min_silence_hours: float,
    memory_cues: list[str] | None = None,
) -> dict[str, Any] | None:
    """Один тик сердцебиения; возвращает тик, только если слот проактива занят за нами.

    Слот (счётчик за сутки и кулдаун) занимается ДО генерации и отправки. Если занимать
    его после записи проактивной реплики, ядро блокирует тик причиной awaiting_user_turn,
    и суточный лимит с кулдауном не начинают отсчитываться.

    Пока собеседник писал меньше min_silence_hours назад (или не писал вовсе), тик
    выполняется без захвата слота: состояние живёт, но сообщение не уходит.
    """
    ready = silence_hours is not None and silence_hours >= min_silence_hours
    # Пока контакт ещё не разрешён, ядро может само выбрать эпизод без подсказки из переписки.
    if not ready and getattr(getattr(brain, "profile", None), "memory_revisit", False):
        memory_cues = None
    # None сохраняет прежний контракт. Пустой список означает включённый режим без совпадений.
    fields = {"memory_cues": memory_cues} if memory_cues is not None else {}
    tick = await brain.heartbeat_tick(scope_id=scope_id, commit_proactive_send=ready, **fields)
    if memory_cues is not None:
        effective = tick.get("effective_decision") if isinstance(tick, Mapping) else None
        if not ready or not isinstance(effective, Mapping) or effective.get("action") != "message":
            return None
        reservation = tick.get("reservation_id")
        return dict(tick) if isinstance(reservation, str) and reservation.strip() else None
    if ready and tick_wants_send(tick):
        return dict(tick)
    return None


async def snapshot_for_prompt(brain: Any, scope_id: str) -> dict[str, Any]:
    """Снимок состояния для проактивного сообщения в форме, которую понимает format_brain_context."""
    return await brain.snapshot(scope_id)


# Причины, по которым Кристина сейчас не пишет первой: это тишина, а не слабый импульс.
SILENCE_REASONS = frozenset({"wants_space", "quiet_hours", "counterparty_quiet_hours", "user_requested_space"})


async def silence_reason(brain: Any, scope_id: str) -> str:
    """Причина тишины для непрошеного сообщения (утренний сон и т.п.) или '' — писать можно.

    Тишина — это: собеседник просил паузу, ночь у Кристины, ночь у собеседника или ей самой
    нужна дистанция (wants_space). Слабый импульс, кулдаун и суточный лимит тишиной не
    считаются. Причину считает ядро (``silence_reason`` в тике сердцебиения, ядро 1.11.1+):
    дистанцию оно пересчитывает без кулдауна и лимита, чтобы они её не скрывали. Тик заодно
    освежает состояние (затухание эмоций).
    """
    tick = await brain.heartbeat_tick(scope_id=scope_id, commit_proactive_send=False)
    reason = tick.get("silence_reason") if isinstance(tick, Mapping) else None
    return reason if isinstance(reason, str) and reason in SILENCE_REASONS else ""


async def mode_deviations(brain: Any, scope_id: str) -> dict[str, float]:
    """Отклонения всех медленных мод от нормы: {имя: отклонение} — для материала сна."""
    return await brain.mode_deviations(scope_id)
