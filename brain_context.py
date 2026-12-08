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

_VERBOSITY_FORMS = {
    "concise": "коротко — 1–2 фразы, без развёрнутых сцен",
    "balanced": "средне — 2–4 предложения",
    "expansive": "можно развёрнуто, до 1–2 абзацев, если реплика собеседника этого стоит",
}

# Что собеседнику нужно от разговора (user_need из companion_appraisal).
_NEED_LABELS = {
    "support": "поддержка",
    "listen": "выговориться",
    "advice": "совет",
    "play": "игра и флирт",
    "closeness": "близость и тепло",
}

# Как потребность собеседника меняет форму ответа. «play» не задаёт длину — её оставляет ядро.
_NEED_FORMS = {
    "support": (
        "бережно и коротко (2–4 предложения): сначала отклик на его состояние; "
        "без советов и без игривости, пока он сам не сменит тон"
    ),
    "listen": (
        "коротко (1–3 предложения), оставляя место ему: отрази услышанное, "
        "не решай за него и не переводи разговор на себя"
    ),
    "advice": "по делу и конкретно, своим голосом; без длинных сцен",
    "closeness": "тихо и тепло (2–4 предложения), без шуток поверх чувств",
}
_PLAY_SUFFIX = "с искрой — уместны подначка и флирт"

_PROACTIVE_NOTES = {
    "ru": {
        "talk": "Тебе просто захотелось написать: поделись моментом своего дня или настроением.",
        "share": "Тебе хочется поделиться своим: мыслью, наблюдением или строчкой из того, над чем работаешь.",
        "ask": "Тебе любопытно: спроси о том, что собеседник упоминал раньше и что тебя зацепило.",
    },
    "en": {
        "talk": "You simply felt like writing: share a moment of your day or your mood.",
        "share": "You want to share something of your own: a thought, an observation, a line you are working on.",
        "ask": "You are curious: ask about something the user mentioned earlier that stayed with you.",
    },
}

_HEADER = (
    "[ВНУТРЕННЕЕ СОСТОЯНИЕ КРИСТИНЫ — оно определяет тон, длину и степень открытости ответа. "
    "Длину и сдержанность ответа задаёт строка «Форма». Не называй состояние вслух, не упоминай "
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


def axis_baseline(engine: Any) -> dict[str, float] | None:
    """Норма быстрых осей для профиля персоны (None, если ядро её не отдаёт).

    В kristina-brain-core 1.5.x норму считает AsyncEmotionalCore._default_baseline_state();
    публичного метода пока нет, поэтому обращение обёрнуто: если метод исчезнет,
    блок состояния просто останется без строки «Сейчас».
    """
    getter = getattr(getattr(engine, "emotions", None), "_default_baseline_state", None)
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
    moment = _parse_dt(fast.get("updated_at"))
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


def _form_line(fast: Mapping[str, Any], pacing: Any, distance: bool, need: str = "") -> str:
    """Форма ответа. Приоритет: дистанция → потребность собеседника → ночь → длина от ядра."""
    is_night = bool(fast.get("is_night"))
    clock = _local_time(fast)
    night_when = f" ({clock})" if clock else ""

    if distance:
        form = (
            "Форма: сдержаннее и короче обычного (1–3 предложения); без инициативы во флирте, "
            "пока собеседник сам не потеплеет; о напряжённом моменте первой не напоминает"
        )
        if need in ("support", "listen"):
            form += "; на его состояние при этом откликается по-человечески, без холода"
        return form

    need_form = _NEED_FORMS.get(need)
    if need_form:
        night = f"; у неё ночь{night_when} — пишет тише" if is_night else ""
        return f"Форма: {need_form}{night}"

    if is_night:
        return f"Форма: у неё ночь{night_when} — сонная, пишет тихо и коротко (1–3 предложения)"

    verbosity = pacing.get("verbosity_hint") if isinstance(pacing, Mapping) else None
    form = _VERBOSITY_FORMS.get(str(verbosity or ""))
    if need == "play":
        return f"Форма: {form}; {_PLAY_SUFFIX}" if form else f"Форма: легко, {_PLAY_SUFFIX}"
    return f"Форма: {form}" if form else ""


def _recent_thoughts_line(fast: Mapping[str, Any], current_reflection: str) -> str:
    """Две предыдущие мысли Кристины об этих разговорах — её эмоциональная память эпизодов."""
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
        if not thought or moment is None:
            continue
        hours = max(0.0, (now - moment).total_seconds() / 3600.0)
        if hours < 0.5 or (current and current.startswith(thought)):
            continue  # это текущий ход или реплики одной и той же беседы
        picked.append(f"{_ago(hours)} — «{thought}»")
        if len(picked) == MAX_RECENT_THOUGHTS:
            break
    if not picked:
        return ""
    return "Её прошлые мысли об этих разговорах: " + "; ".join(picked)


def _state_lines(
    ingest_res: Mapping[str, Any], baseline: Mapping[str, float] | None, need: str = ""
) -> tuple[list[str], str]:
    """Строки о состоянии Кристины и отдельно строка «Форма» (она нужна только отвечающей модели)."""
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
    form_line = _form_line(fast_map, ingest_res.get("response_pacing"), distance, need)
    return [line for line in lines if line], form_line


def describe_state(snapshot: Mapping[str, Any] | None, baseline: Mapping[str, float] | None = None) -> list[str]:
    """Состояние Кристины словами (без строки «Форма») — вход для аппрайзера.

    snapshot — результат snapshot_for_prompt или ingest_message.
    """
    if not isinstance(snapshot, Mapping):
        return []
    return _state_lines(snapshot, baseline)[0]


def format_brain_context(
    ingest_res: Mapping[str, Any] | None,
    world_ctx: Mapping[str, Any] | None,
    *,
    baseline: Mapping[str, float] | None = None,
    counterpart_affect: str = "",
    counterpart_need: str = "",
    extra_lines: Sequence[str] = (),
) -> str:
    """Собирает блок состояния для system prompt.

    ingest_res — результат BrainEngine.ingest_message либо снимок из snapshot_for_prompt
    (для проактивного сообщения, где реплики собеседника нет).
    baseline — норма быстрых осей из axis_baseline(); без неё строка «Сейчас» опускается.
    counterpart_affect / counterpart_need — что чувствует собеседник и что ему нужно
    (из companion_appraisal.Counterpart); пустые значения строк не добавляют.
    Потребность собеседника меняет и строку «Форма».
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
        state_lines, form_line = _state_lines(ingest_res, baseline, need)
        parts.extend(state_lines)
        fast = ingest_res.get("fast_state")
        thoughts_line = _recent_thoughts_line(fast if isinstance(fast, Mapping) else {}, reflection)
        if thoughts_line:
            parts.append(thoughts_line)
        parts.extend(line for line in (_clean(x, 320) for x in extra_lines) if line)
        if form_line:
            parts.append(form_line)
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
    engine: Any,
    scope_id: str,
    *,
    silence_hours: float | None,
    min_silence_hours: float,
) -> dict[str, Any] | None:
    """Один тик сердцебиения; возвращает тик, только если слот проактива занят за нами.

    Слот (счётчик за сутки и кулдаун) занимается ДО генерации и отправки. Если занимать
    его после записи проактивной реплики, ядро блокирует тик причиной awaiting_user_turn,
    и суточный лимит с кулдауном не начинают отсчитываться.

    Пока собеседник писал меньше min_silence_hours назад (или не писал вовсе), тик
    выполняется без захвата слота: состояние живёт, но сообщение не уходит.
    """
    ready = silence_hours is not None and silence_hours >= min_silence_hours
    tick = await engine.heartbeat_tick(scope_id=scope_id, commit_proactive_send=ready)
    if ready and tick_wants_send(tick):
        return dict(tick)
    return None


async def snapshot_for_prompt(engine: Any, scope_id: str) -> dict[str, Any]:
    """Снимок состояния для проактивного сообщения в форме, которую понимает format_brain_context."""
    fast = await engine.emotions.get_emotional_state(scope_id)
    dominant = await engine.modes.dominant(scope_id, limit=3)
    return {
        "fast_state": fast,
        "dominant_modes": [{"name": m.name, "deviation": m.deviation} for m in dominant],
    }


# Причины, по которым Кристина сейчас не пишет первой: это тишина, а не слабый импульс.
SILENCE_REASONS = frozenset({"wants_space", "quiet_hours", "counterparty_quiet_hours", "user_requested_space"})


async def silence_reason(engine: Any, scope_id: str) -> str:
    """Причина тишины для непрошеного сообщения (утренний сон и т.п.) или '' — писать можно.

    Тишина — это: собеседник просил паузу, ночь у Кристины, ночь у собеседника или ей самой
    нужна дистанция (wants_space). Слабый импульс, кулдаун и суточный лимит тишиной не
    считаются: они про спонтанную инициативу, а не про «не беспокоить».

    Сначала выполняется обычный тик сердцебиения — он освежает состояние (затухание эмоций).
    Но причина из тика может быть скрыта: кулдаун и суточный лимит ядро проверяет раньше
    тихих часов и дистанции. Поэтому решение пересчитывается теми же DesireEngine и
    DecisionEngine ядра на чистом контексте, без кулдауна и лимита.
    """
    now = engine.clock.now_utc()

    try:
        from kristina_brain.dialogue import dialogue_proactive_block_reason
    except ImportError:  # другая версия ядра: проверка паузы останется только через тик
        dialogue_proactive_block_reason = None  # type: ignore[assignment]
    if dialogue_proactive_block_reason is not None:
        state = await engine.store.get_dialogue_state(scope_id)
        if dialogue_proactive_block_reason(state, now) == "user_requested_space":
            return "user_requested_space"

    tick = await engine.heartbeat_tick(scope_id=scope_id, commit_proactive_send=False)
    effective = tick.get("effective_decision") if isinstance(tick, Mapping) else None
    reason = str(effective.get("reason") or "") if isinstance(effective, Mapping) else ""
    if reason in SILENCE_REASONS:
        return reason

    fast = await engine.emotions.get_emotional_state(scope_id)
    if bool(fast.get("is_night")):
        return "quiet_hours"
    world = tick.get("world_clock") if isinstance(tick, Mapping) else None
    if isinstance(world, Mapping) and bool(world.get("counterparty_is_night")):
        return "counterparty_quiet_hours"

    schedule = await engine.store.get_proactive_schedule(scope_id)
    last_activity = getattr(schedule, "last_user_activity", None)
    hours = max(0.0, (now - last_activity).total_seconds() / 3600.0) if last_activity else 4.0
    context: dict[str, Any] = {"hours_since_contact": hours}
    if getattr(engine.profile, "enable_slow_modes_in_decisions", True):
        context["organism_projection"] = await engine.modes.project(scope_id)
    desires = engine.desire_engine.calculate(fast, context)
    decision = engine.decision_engine.decide(desires, {}, now=now)
    return "wants_space" if decision.reason == "wants_space" else ""


async def mode_deviations(engine: Any, scope_id: str) -> dict[str, float]:
    """Отклонения всех медленных мод от нормы: {имя: отклонение} — для материала сна."""
    modes = await engine.modes.dominant(scope_id, limit=64)
    return {m.name: float(m.deviation) for m in modes}
