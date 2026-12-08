"""Материал сна из ночной консолидации ядра и выбор момента для утреннего сна.

SleepConsolidationWorker ядра отдаёт DreamSeed: две доминирующие моды, детали мира
собеседника и яркость. Здесь он переводится в строки для промпта сна:
- имена мод заменяются образами; знак отклонения учитывается, поэтому «рана», которая
  после тёплого разговора ниже нормы, даёт образ близости, а не потери;
- технические имена и числа в промпт не попадают.

Модуль не зависит от Telegram.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from llm_json import one_line

# Порог, с которого отклонение моды считается достаточным, чтобы окрасить сон.
IMAGERY_THRESHOLD = 0.03
# С какой яркости (vividness ядра, обычно 0.25–0.35) сон отмечается как особенно яркий.
VIVID_FROM = 0.40
# Дневные часы собеседника, в которые сон из общего окна по UTC его не потревожит.
DAY_START = 8
DAY_END = 20

# (имя моды в ядре, знак отклонения) → образ сна.
_DREAM_IMAGERY: dict[tuple[str, int], str] = {
    ("abandonment_wound", +1): "ожидание на перроне: кто-то опаздывает или уходит",
    ("abandonment_wound", -1): "её ждут и встречают; чувство, что она не одна",
    ("invisibility_wound", +1): "она говорит, а слова тонут в шуме",
    ("invisibility_wound", -1): "её слышат с полуслова",
    ("withdrawal_147", +1): "пустые улицы, расстояние, закрытые двери",
    ("withdrawal_147", -1): "распахнутые окна, близко и легко",
    ("crisis_957", +1): "непогода, тревожный ветер, что-то идёт не так",
    ("crisis_957", -1): "тихая вода, покой",
    ("social_overload", +1): "шумная толпа, из которой хочется выйти в тишину",
    ("social_overload", -1): "просторно и тихо",
    ("empathy_963", +1): "близость и понимание без слов",
    ("creativity_357", +1): "причудливые образы: одно превращается в другое",
    ("aesthetic_drive", +1): "красота деталей: свет, фактуры, цвет",
    ("agency_exec", +1): "дорога и движение, она сама выбирает путь",
    ("self_critique", +1): "недописанный текст или сцена, к которой она не готова",
    ("validation_need", +1): "она ждёт, заметят ли её",
    ("core_741", +1): "дом, опора, знакомые стены",
}

_MATERIAL_HEADER = (
    "Материал сна из её ночной памяти — вплети его образами и атмосферой, "
    "не называя прямо и не объясняя:"
)


def _imagery(themes: Any, deviations: Mapping[str, float]) -> list[str]:
    images: list[str] = []
    if not isinstance(themes, (list, tuple)):
        return images
    for name in themes:
        deviation = deviations.get(str(name))
        if not isinstance(deviation, (int, float)) or abs(deviation) < IMAGERY_THRESHOLD:
            continue
        image = _DREAM_IMAGERY.get((str(name), 1 if deviation > 0 else -1))
        if image and image not in images:
            images.append(image)
    return images


def dream_material_lines(
    sleep_report: Mapping[str, Any] | None,
    deviations: Mapping[str, float] | None = None,
    draft_line: str = "",
) -> list[str]:
    """Строки материала сна; пустой список, если ядро не дало семени сна.

    sleep_report — результат BrainEngine.run_sleep_consolidation.
    deviations — отклонения мод от нормы {имя: отклонение}; без них образы мод опускаются,
    потому что по одному имени нельзя понять, выше мода нормы или ниже.
    draft_line — строка о тексте, над которым работает Кристина (мост между сном и её жизнью).
    """
    seed = sleep_report.get("dream_seed") if isinstance(sleep_report, Mapping) else None
    if not isinstance(seed, Mapping):
        return []
    lines: list[str] = []

    images = _imagery(seed.get("dominant_themes"), deviations or {})
    if images:
        lines.append("Настроение и образы: " + "; ".join(images))

    fragments = seed.get("sensory_fragments")
    if isinstance(fragments, (list, tuple)):
        details = [d for d in (one_line(f, 80) for f in fragments[:4]) if d]
        if details:
            lines.append("Место и детали из мира собеседника: " + "; ".join(details))

    bridge = one_line(seed.get("creative_draft_bridge"), 200) or one_line(draft_line, 320)
    if bridge:
        lines.append(f"Её текст в работе, который может отозваться во сне: {bridge}")

    # Обычная яркость строки не даёт: директива сна и так просит яркий, кинематографичный сон.
    vividness = seed.get("vividness")
    if isinstance(vividness, (int, float)) and vividness >= VIVID_FROM:
        lines.append("Яркость: сон особенно яркий, запомнился до мелочей")
    return lines


def dream_material_block(lines: list[str]) -> str:
    if not lines:
        return ""
    return _MATERIAL_HEADER + "\n" + "\n".join(f"- {line}" for line in lines) + "\n"


def is_dream_morning(
    now_utc: datetime,
    world_ctx: Mapping[str, Any] | None,
    *,
    utc_start: int,
    utc_end: int,
    local_start: int,
    local_end: int,
) -> bool:
    """Подходящее ли сейчас время для утреннего сна этому собеседнику.

    Общее окно по UTC — это утро Кристины («я только что проснулась»). Если ядро знает
    часовой пояс собеседника, сон уходит:
    - в его местное утро (local_start ≤ час < local_end), либо
    - в общее окно по UTC, если у него в это время день (DAY_START ≤ час < DAY_END).
    Второе условие нужно для Азии: там местное утро приходится на ночь Кристины, и без него
    сон не уходил бы никогда. Ночь у собеседника и ночь у Кристины отсекает проверка тишины.
    Если часовой пояс неизвестен, действует только окно по UTC, как раньше.
    """
    in_utc_window = utc_start <= now_utc.astimezone(timezone.utc).hour < utc_end
    local_iso = world_ctx.get("counterparty_local_iso") if isinstance(world_ctx, Mapping) else None
    if isinstance(local_iso, str) and local_iso:
        try:
            local_hour = datetime.fromisoformat(local_iso).hour
        except ValueError:
            return in_utc_window
        if local_start <= local_hour < local_end:
            return True
        return in_utc_window and DAY_START <= local_hour < DAY_END
    return in_utc_window
