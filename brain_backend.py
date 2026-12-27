"""Мозг Кристины за одним интерфейсом: встроенный движок или облако BrainEngine (ADR-0005).

Бот, её жизнь, сны и проактивность обращаются к мозгу только через методы ниже.
Две реализации:

- `LocalBrain` — встроенный `kristina_brain.BrainEngine` со своей SQLite (как было).
- `CloudBrain` — облако BrainEngine через SDK `brainengine` (по умолчанию http://127.0.0.1:8080
  на том же сервере). Оценку реплики бот делает сам своим аппрайзером и отправляет её целиком;
  характер Кристины — персонаж `__default__` тенанта. Тексты и истории людей из её жизни — это
  контент бота, а не мозг: в облачном режиме они лежат в отдельной локальной SQLite.

Выбор — переменная окружения COMPANION_BRAIN_BACKEND=local|cloud (см. `create_brain`).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from kristina_brain import AsyncSQLiteStateStore, BrainEngine, MemorySource, PersonaProfile
from kristina_brain.artifacts import CreativeArtifact
from kristina_brain.characters import profile_to_dict
from kristina_brain.emotions import AsyncEmotionalCore
from kristina_brain.intentions import DurableIntention

from companion_appraisal import CompanionAppraiser, Counterpart, appraisal_turn

logger = logging.getLogger("kristina_companion.brain")

DOMINANT_MODES = 3
DEFAULT_CLOUD_URL = "http://127.0.0.1:8080"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return _utc_now()


def intention_from_dict(scope_id: str, data: Mapping[str, Any]) -> DurableIntention:
    """Намерение из ответа облака в тот же вид, что отдаёт встроенный движок."""
    return DurableIntention(
        intention_id=str(data.get("intention_id") or ""),
        scope_id=scope_id,
        source_event_id=str(data.get("source_event_id") or ""),
        kind=str(data.get("kind") or ""),
        topic=str(data.get("topic") or ""),
        status=str(data.get("status") or ""),
        created_at=_parse_dt(data.get("created_at")),
        due_at=_parse_dt(data.get("due_at")),
        updated_at=_parse_dt(data.get("updated_at")),
        plan=data.get("plan") if isinstance(data.get("plan"), dict) else None,
        result=data.get("result") if isinstance(data.get("result"), dict) else None,
        reason=data.get("reason") if isinstance(data.get("reason"), str) else None,
    )


# Колбэк (scope_id, отчёт консолидации) для сна, который ядро провело само (самообучение).
SleepHook = Callable[[str, Mapping[str, Any]], None]


def _note_auto_sleep(hook: SleepHook | None, scope_id: str, tick: Mapping[str, Any]) -> None:
    """Если в этом тике ядро усыпило Кристину (самообучение), отдаёт отчёт сна боту."""
    learning = tick.get("learning") if isinstance(tick, Mapping) else None
    sleep = learning.get("auto_sleep") if isinstance(learning, Mapping) else None
    if hook is None or not isinstance(sleep, Mapping) or not sleep.get("ran"):
        return
    report = sleep.get("report")
    if isinstance(report, Mapping):
        try:
            hook(scope_id, report)
        except Exception:  # noqa: BLE001 — отчёт для дневника снов не должен ронять тик
            logger.exception("Saving the auto-sleep report failed for scope=%s", scope_id)


def _short(text: Any, limit: int) -> str | None:
    """Текст оценки для облака: без пробелов по краям и не длиннее лимита; пустой — None."""
    cleaned = str(text or "").strip()[:limit].strip()
    return cleaned or None


def _dominant(modes: Sequence[Mapping[str, Any]], limit: int) -> list[dict[str, Any]]:
    ordered = sorted(modes, key=lambda m: (-abs(float(m.get("deviation", 0.0))), str(m.get("name", ""))))
    return [{"name": str(m["name"]), "deviation": float(m.get("deviation", 0.0))} for m in ordered[:limit]]


class LocalBrain:
    """Встроенный движок: всё состояние в SQLite бота."""

    kind = "local"

    def __init__(self, engine: BrainEngine) -> None:
        self.engine = engine
        self.on_auto_sleep: SleepHook | None = None

    @property
    def profile(self) -> PersonaProfile:
        return self.engine.profile

    async def start(self) -> None:
        await self.engine.start()

    async def shutdown(self) -> None:
        await self.engine.shutdown()

    def now(self) -> datetime:
        return self.engine.clock.now_utc()

    def baseline(self) -> dict[str, float]:
        return dict(self.engine.emotions._default_baseline_state())

    async def ingest_turn(
        self,
        scope_id: str,
        event_id: str,
        text: str,
        *,
        history: Sequence[Mapping[str, Any]] = (),
        state_lines: Sequence[str] = (),
        summary: str = "",
        episodes: Sequence[Mapping[str, str]] = (),
        memory_cues: list[str] | None = None,
        agent_timezone: str | None = None,
    ) -> tuple[dict[str, Any], Counterpart | None]:
        with appraisal_turn(state_lines, summary=summary, episodes=episodes, agent_timezone=agent_timezone) as turn:
            res = await self.engine.ingest_message(
                scope_id=scope_id, event_id=event_id, user_input=text, history=history, memory_cues=memory_cues
            )
        return res, turn.counterpart

    async def scene_memory(self, scope_id: str) -> dict[str, Any]:
        return await self.engine.scene_memory(scope_id)

    async def observe_scene(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self.engine.observe_scene(scope_id, **fields)

    async def recall_memory(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self.engine.recall_memory(scope_id, **fields)

    async def record_memory_source(self, scope_id: str, *, source: MemorySource) -> dict[str, Any]:
        return await self.engine.record_memory_source(scope_id, source=source)

    async def remember_intention(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self.engine.remember_intention(scope_id, **fields)

    async def resolve_intention_memory(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self.engine.resolve_intention_memory(scope_id, **fields)

    async def record_dream(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self.engine.record_dream(scope_id, **fields)

    async def clear_expectations(self, scope_id: str) -> dict[str, Any]:
        return await self.engine.clear_expectations(scope_id)

    async def erase_scope(self, scope_id: str) -> dict[str, Any]:
        """Все данные одного человека, а не только память сцены. Повтор безопасен."""
        return await self.engine.erase_scope(scope_id)

    async def get_world_context(self, *, scope_id: str) -> dict[str, Any]:
        return await self.engine.get_world_context(scope_id=scope_id)

    async def snapshot(self, scope_id: str) -> dict[str, Any]:
        profile = await self.engine.profile_for(scope_id)
        fast = await self.engine.emotions.get_emotional_state(scope_id, profile=profile)
        dominant = await self.engine.modes.dominant(scope_id, limit=DOMINANT_MODES)
        return {
            "fast_state": fast,
            "dominant_modes": [{"name": m.name, "deviation": m.deviation} for m in dominant],
            "fatigue": (await self.engine.fatigue_state(scope_id))["fatigue"],
        }

    async def mode_deviations(self, scope_id: str) -> dict[str, float]:
        modes = await self.engine.modes.dominant(scope_id, limit=64)
        return {m.name: float(m.deviation) for m in modes}

    async def record_assistant_reply(
        self, *, scope_id: str, reply_id: str, reply_text: str, is_proactive: bool = False,
        memory_cues: list[str] | None = None,
    ) -> dict[str, Any]:
        return await self.engine.record_assistant_reply(
            scope_id=scope_id, reply_id=reply_id, reply_text=reply_text, is_proactive=is_proactive,
            memory_cues=memory_cues,
        )

    async def heartbeat_tick(
        self, *, scope_id: str, commit_proactive_send: bool = False, memory_cues: list[str] | None = None,
    ) -> dict[str, Any]:
        fields = {"memory_cues": memory_cues} if memory_cues and self.profile.memory_reappraisal else {}
        tick = await self.engine.heartbeat_tick(scope_id=scope_id, commit_proactive_send=commit_proactive_send, **fields)
        _note_auto_sleep(self.on_auto_sleep, scope_id, tick)
        return tick

    async def claim_proactive_slot(self, scope_id: str, *, intention: str = "event") -> dict[str, Any]:
        """Слот первого сообщения: claimed, reason и reservation_id для подтверждения доставки."""
        return await self.engine.claim_proactive_slot(scope_id, intention=intention)

    async def confirm_proactive_delivery(
        self, scope_id: str, *, reservation_id: str, delivery_id: str
    ) -> dict[str, Any]:
        return await self.engine.confirm_proactive_delivery(
            scope_id, reservation_id=reservation_id, delivery_id=delivery_id
        )

    async def cancel_proactive_slot(self, scope_id: str, *, reservation_id: str) -> dict[str, Any]:
        return await self.engine.cancel_proactive_slot(scope_id, reservation_id=reservation_id)

    async def run_sleep_consolidation(self, *, scope_id: str) -> dict[str, Any]:
        return await self.engine.run_sleep_consolidation(scope_id=scope_id)

    async def list_intentions(self, scope_id: str, *, limit: int = 10) -> list[DurableIntention]:
        return await self.engine.intentions.list_for_scope(scope_id, limit=limit)

    async def claim_intention(self, scope_id: str) -> DurableIntention | None:
        return await self.engine.intentions.claim_next_planned(scope_id)

    async def complete_intention(
        self,
        scope_id: str,
        intention_id: str,
        *,
        result: Mapping[str, Any] | None = None,
        status: str = "completed",
        reason: str | None = None,
    ) -> bool:
        return await self.engine.complete_intention(
            scope_id=scope_id, intention_id=intention_id, result=result, status=status, reason=reason
        )

    async def experience(
        self,
        scope_id: str,
        reaction: str,
        *,
        intensity: float,
        reflection: str | None = None,
        mode_deltas: Mapping[str, float] | None = None,
    ) -> dict[str, Any]:
        return await self.engine.apply_experience(
            scope_id=scope_id, reaction=reaction, intensity=intensity, reflection=reflection, mode_deltas=mode_deltas
        )

    async def get_artifacts(self, scope_id: str, *, limit: int = 5) -> list[CreativeArtifact]:
        return await self.engine.get_artifacts(scope_id, limit=limit)

    async def save_artifact(
        self, *, scope_id: str, artifact_id: str, title: str, excerpt: str, status_note: str
    ) -> CreativeArtifact:
        return await self.engine.save_artifact(
            scope_id=scope_id, artifact_id=artifact_id, title=title, excerpt=excerpt, status_note=status_note
        )


class CloudBrain:
    """Облако BrainEngine: мозг в тенанте, аппрайзер и контент жизни — в боте."""

    kind = "cloud"

    def __init__(
        self,
        client: Any,
        *,
        profile: PersonaProfile,
        appraiser: CompanionAppraiser | None,
        life_store: AsyncSQLiteStateStore,
    ) -> None:
        self.client = client  # brainengine.AsyncBrainEngine
        self._profile = profile
        self._automatic_memory = False
        self.appraiser = appraiser
        self.life_store = life_store
        self.on_auto_sleep: SleepHook | None = None
        self._baseline = AsyncEmotionalCore(life_store, profile=profile)._default_baseline_state()

    @property
    def profile(self) -> PersonaProfile:
        return self._profile

    async def start(self) -> None:
        from brainengine import BrainValidationError

        await self.life_store.initialize()
        # Характер Кристины — персонаж тенанта по умолчанию; запись идемпотентна.
        sheet = profile_to_dict(self._profile)
        try:
            await self.client.set_character("__default__", sheet)
        except BrainValidationError as exc:
            # 1.19 и 1.20 поддерживают часы сцены, 1.18 только нейроны памяти.
            optional = (
                "scene_clock", "memory_neurons", "memory_routing", "memory_coordinator",
                "memory_reappraisal", "memory_reflection", "memory_revisit", "memory_desire",
                "memory_priority", "memory_criteria", "memory_pause", "memory_timing", "memory_habit",
                "memory_preference", "memory_values",
            )
            if not exc.detail.startswith("Unknown character fields:") or not any(
                repr(field) in exc.detail for field in optional
            ):
                raise
            for field in optional:
                if repr(field) in exc.detail:
                    sheet.pop(field)
            if "memory_neurons" not in sheet:
                sheet.pop("scene_clock", None)
                sheet.pop("memory_routing", None)
            if "memory_routing" not in sheet:
                sheet.pop("memory_coordinator", None)
            if "memory_coordinator" not in sheet:
                sheet.pop("memory_reappraisal", None)
            if "memory_reappraisal" not in sheet:
                sheet.pop("memory_reflection", None)
            if "memory_reflection" not in sheet:
                sheet.pop("memory_revisit", None)
            if "memory_revisit" not in sheet:
                sheet.pop("memory_desire", None)
            if "memory_desire" not in sheet:
                sheet.pop("memory_priority", None)
            if "memory_priority" not in sheet:
                sheet.pop("memory_criteria", None)
            if "memory_criteria" not in sheet:
                sheet.pop("memory_pause", None)
            if "memory_pause" not in sheet:
                sheet.pop("memory_timing", None)
            if "memory_timing" not in sheet:
                sheet.pop("memory_habit", None)
            if "memory_habit" not in sheet:
                sheet.pop("memory_preference", None)
            if "memory_preference" not in sheet:
                sheet.pop("memory_values", None)
            if not sheet["governor_in_decisions"] and not sheet["governor_axes"]:
                for field in ("governor_in_decisions", "governor_axes"):
                    if repr(field) in exc.detail:
                        sheet.pop(field)
            disabled = {field: False for field in optional if field not in sheet}
            logger.warning("Older BrainEngine Cloud profile, disabling %s", ", ".join(disabled))
            await self.client.set_character("__default__", sheet)
            self._profile = replace(self._profile, **disabled)
        self._automatic_memory = bool(sheet.get("memory_neurons") or sheet.get("memory_routing"))

    async def shutdown(self) -> None:
        await self.client.aclose()
        await self.life_store.close()

    def now(self) -> datetime:
        return _utc_now()

    def baseline(self) -> dict[str, float]:
        return dict(self._baseline)

    async def ingest_turn(
        self,
        scope_id: str,
        event_id: str,
        text: str,
        *,
        history: Sequence[Mapping[str, Any]] = (),
        state_lines: Sequence[str] = (),
        summary: str = "",
        episodes: Sequence[Mapping[str, str]] = (),
        memory_cues: list[str] | None = None,
        agent_timezone: str | None = None,
    ) -> tuple[dict[str, Any], Counterpart | None]:
        with appraisal_turn(state_lines, summary=summary, episodes=episodes, agent_timezone=agent_timezone) as turn:
            appraisal = await self.appraiser.assess_event(text, history=history) if self.appraiser else None
        fields: dict[str, Any] = {}
        if appraisal is not None:
            fields = {
                "reaction": appraisal.reaction,
                "intensity": appraisal.intensity,
                "interest_action": appraisal.interest_action,
                "topic": _short(appraisal.topic, 120),
                "reflection": _short(appraisal.reflection, 300),
                "source_quote": _short(appraisal.source_quote, 300),
                "detected_location": appraisal.detected_location,
                "detected_timezone": appraisal.detected_timezone,
                "environment_cue": appraisal.environment_cue,
            }
            fields = {k: v for k, v in fields.items() if v is not None}
        if memory_cues and self._automatic_memory and not self.client.public:
            # В SDK 0.6.1 отсутствует аргумент memory_cues. Дополняем штатное тело,
            # сохраняя валидацию, ключ, повтор по event_id и один запрос на ход.
            from brainengine.client import _build_ingest_payload

            body = _build_ingest_payload(scope_id, text, event_id=event_id, **fields)
            body["memory_cues"] = memory_cues
            res = await self.client._request("POST", "/v1/ingest", json_body=body, idempotent=True)
        else:
            res = await self.client.ingest(scope_id, text, event_id=event_id, **fields)
        return res, turn.counterpart

    async def _memory_request(
        self, method: str, route: str, scope_id: str, fields: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """До появления методов памяти в SDK 0.6 используем его же транспорт и ключ тенанта."""
        from brainengine import BrainConfigError, BrainHTTPError

        if self.client.public:
            raise BrainConfigError("Companion memory needs a private tenant")
        if not scope_id.strip() or scope_id.strip() in (".", ".."):
            raise ValueError("Invalid scope_id")
        path = f"/v1/{route}/{quote(scope_id.strip(), safe=':$_-.')}"
        # Каждая запись расходует квоту. Повтор DELETE может стереть уже новую историю.
        read_only = method == "GET" or route == "memory/recall"
        try:
            return await self.client._request(method, path, json_body=fields, idempotent=read_only)
        except BrainHTTPError as exc:
            if exc.status_code in (404, 405):
                raise NotImplementedError(f"BrainEngine Cloud lacks {method} /v1/{route}") from exc
            raise

    async def scene_memory(self, scope_id: str) -> dict[str, Any]:
        return await self._memory_request("GET", "scene", scope_id)

    async def observe_scene(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self._memory_request("POST", "scene", scope_id, fields)

    async def recall_memory(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self._memory_request("POST", "memory/recall", scope_id, fields)

    async def record_memory_source(self, scope_id: str, *, source: MemorySource) -> dict[str, Any]:
        return await self._memory_request("POST", "memory/source", scope_id, source.model_dump(mode="json"))

    async def remember_intention(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        if isinstance(fields.get("not_before"), datetime):
            fields["not_before"] = fields["not_before"].isoformat()
        return await self._memory_request("POST", "memory/intention", scope_id, fields)

    async def resolve_intention_memory(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self._memory_request("POST", "memory/resolve", scope_id, fields)

    async def record_dream(self, scope_id: str, **fields: Any) -> dict[str, Any]:
        return await self._memory_request("POST", "memory/dream", scope_id, fields)

    async def clear_expectations(self, scope_id: str) -> dict[str, Any]:
        return await self._memory_request("DELETE", "expectations", scope_id)

    async def erase_scope(self, scope_id: str) -> dict[str, Any]:
        """Нужно облако 1.23+. На более старом запрос отклоняется, и бот сообщает о неудаче."""
        return await self._memory_request("DELETE", "scope", scope_id)

    async def get_world_context(self, *, scope_id: str) -> dict[str, Any]:
        state = await self.client.state(scope_id)
        return dict(state.get("world_context") or {})

    async def snapshot(self, scope_id: str) -> dict[str, Any]:
        state = await self.client.state(scope_id)
        return {
            "fast_state": state.get("fast_state") or {},
            "dominant_modes": _dominant(state.get("modes") or [], DOMINANT_MODES),
            "fatigue": state.get("fatigue"),
        }

    async def mode_deviations(self, scope_id: str) -> dict[str, float]:
        state = await self.client.state(scope_id)
        return {str(m["name"]): float(m.get("deviation", 0.0)) for m in state.get("modes") or []}

    async def record_assistant_reply(
        self, *, scope_id: str, reply_id: str, reply_text: str, is_proactive: bool = False,
        memory_cues: list[str] | None = None,
    ) -> dict[str, Any]:
        if memory_cues and self.profile.memory_routing:
            # В SDK 0.6.1 у reply ещё нет memory_cues. Не повторять отправку хода.
            return await self._memory_request("POST", "reply", scope_id, {
                "reply_id": reply_id, "reply_text": reply_text[:8000],
                "is_proactive": is_proactive, "memory_cues": memory_cues,
            })
        return await self.client.reply(scope_id, reply_id, reply_text[:8000], is_proactive=is_proactive)

    async def heartbeat_tick(
        self, *, scope_id: str, commit_proactive_send: bool = False, memory_cues: list[str] | None = None,
    ) -> dict[str, Any]:
        if memory_cues and self.profile.memory_reappraisal:
            # SDK 0.6.1 не передаёт метки в heartbeat. Запрос выполняется один раз даже при таймауте.
            tick = await self._memory_request("POST", "heartbeat", scope_id, {
                "memory_cues": memory_cues, "commit_proactive_send": commit_proactive_send,
            })
        else:
            tick = await self.client.heartbeat(scope_id, commit_proactive_send=commit_proactive_send)
        _note_auto_sleep(self.on_auto_sleep, scope_id, tick)
        return tick

    async def claim_proactive_slot(self, scope_id: str, *, intention: str = "event") -> dict[str, Any]:
        return await self.client.claim_proactive_slot(scope_id, intention=intention)

    async def confirm_proactive_delivery(
        self, scope_id: str, *, reservation_id: str, delivery_id: str
    ) -> dict[str, Any]:
        # В SDK 0.6.1 этих методов ещё нет.
        return await self._memory_request(
            "POST", "proactive/confirm", scope_id, {"reservation_id": reservation_id, "delivery_id": delivery_id}
        )

    async def cancel_proactive_slot(self, scope_id: str, *, reservation_id: str) -> dict[str, Any]:
        return await self._memory_request("POST", "proactive/cancel", scope_id, {"reservation_id": reservation_id})

    async def run_sleep_consolidation(self, *, scope_id: str) -> dict[str, Any]:
        return await self.client.sleep(scope_id)

    async def list_intentions(self, scope_id: str, *, limit: int = 10) -> list[DurableIntention]:
        return [intention_from_dict(scope_id, item) for item in await self.client.intentions(scope_id, limit=limit)]

    async def claim_intention(self, scope_id: str) -> DurableIntention | None:
        item = await self.client.claim_intention(scope_id)
        return intention_from_dict(scope_id, item) if item else None

    async def complete_intention(
        self,
        scope_id: str,
        intention_id: str,
        *,
        result: Mapping[str, Any] | None = None,
        status: str = "completed",
        reason: str | None = None,
    ) -> bool:
        return await self.client.complete_intention(
            scope_id, intention_id, result=result, status=status, reason=(reason or None)
        )

    async def experience(
        self,
        scope_id: str,
        reaction: str,
        *,
        intensity: float,
        reflection: str | None = None,
        mode_deltas: Mapping[str, float] | None = None,
    ) -> dict[str, Any]:
        return await self.client.experience(
            scope_id,
            reaction,
            intensity=intensity,
            reflection=(reflection or "")[:300] or None,
            mode_deltas=mode_deltas,
        )

    async def get_artifacts(self, scope_id: str, *, limit: int = 5) -> list[CreativeArtifact]:
        return await self.life_store.list_artifacts(scope_id, limit=limit)

    async def save_artifact(
        self, *, scope_id: str, artifact_id: str, title: str, excerpt: str, status_note: str
    ) -> CreativeArtifact:
        art = CreativeArtifact(
            artifact_id=artifact_id.strip(),
            scope_id=scope_id.strip(),
            title=title.strip(),
            excerpt=excerpt.strip(),
            status_note=status_note.strip(),
            updated_at=self.now(),
        )
        await self.life_store.upsert_artifact(art)
        return art


async def erase_unused_local_state(local_db: str, scope_id: str) -> None:
    """После перехода на облако прежняя локальная база остаётся на диске вместе с состоянием людей."""
    if not Path(local_db).is_file():
        return
    engine = BrainEngine(AsyncSQLiteStateStore(local_db))
    await engine.start()
    try:
        await engine.erase_scope(scope_id)
    finally:
        await engine.shutdown()


def create_brain(
    *,
    profile: PersonaProfile,
    appraisal_llm: Any | None,
    local_db: str,
    life_db: str = "data/companion_life.db",
    env: Mapping[str, str] | None = None,
) -> LocalBrain | CloudBrain:
    """Мозг по COMPANION_BRAIN_BACKEND (local по умолчанию). Облаку нужен BRAINENGINE_API_KEY."""
    env = os.environ if env is None else env
    backend = (env.get("COMPANION_BRAIN_BACKEND") or "local").strip().lower()
    if backend == "local":
        engine = BrainEngine(store=AsyncSQLiteStateStore(db_path=local_db), llm=appraisal_llm, profile=profile)
        if appraisal_llm is not None:
            # Тот же один LLM-вызов оценки, но с состоянием Кристины и чувствами собеседника.
            engine.appraiser = CompanionAppraiser(appraisal_llm, profile=engine.profile, clock=engine.clock)
        return LocalBrain(engine)
    if backend != "cloud":
        raise ValueError(f"COMPANION_BRAIN_BACKEND must be 'local' or 'cloud', got {backend!r}")

    from brainengine import AsyncBrainEngine  # SDK нужен только облачному режиму

    api_key = (env.get("BRAINENGINE_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("COMPANION_BRAIN_BACKEND=cloud needs BRAINENGINE_API_KEY (the tenant key)")
    client = AsyncBrainEngine(
        api_key=api_key,
        base_url=(env.get("BRAINENGINE_URL") or DEFAULT_CLOUD_URL).strip(),
        timeout=float(env.get("BRAINENGINE_TIMEOUT_SECONDS") or 10.0),
    )
    appraiser = None
    if appraisal_llm is not None:
        from kristina_brain import SystemClock

        appraiser = CompanionAppraiser(appraisal_llm, profile=profile, clock=SystemClock(profile.timezone))
    life_path = (env.get("COMPANION_LIFE_DB") or life_db).strip()
    return CloudBrain(client, profile=profile, appraiser=appraiser, life_store=AsyncSQLiteStateStore(db_path=life_path))
