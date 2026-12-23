"""Ритм доставки ответа: пауза из ResponsePacingEngine, индикатор набора, порядок сообщений.

Модуль не зависит от Telegram: бот передаёт сюда корутины «показать набор» и «отправить»,
поэтому логику можно тестировать без сети.

Зачем отдельная очередь. Обработчики python-telegram-bot по умолчанию выполняются по одному:
если ждать паузу прямо в обработчике, на это время встанет весь бот для всех пользователей.
Поэтому доставка уходит в фоновую задачу, а очередь по чату гарантирует, что ответы одному
собеседнику приходят в том порядке, в котором были написаны.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

# Telegram показывает «печатает…» около 5 секунд, поэтому индикатор обновляется чаще.
TYPING_REFRESH_SECONDS = 4.0


def paced_delay_seconds(ingest_res: Mapping[str, Any] | None, scale: float) -> float:
    """Сколько секунд должно пройти от реплики собеседника до ответа.

    Берёт delay_seconds, который ядро посчитало из состояния (энергия, любопытство,
    раздражение, ночь, длина реплики), и умножает на scale: 1.0 — ровно как считает ядро,
    0 — без паузы.
    """
    if scale <= 0 or not isinstance(ingest_res, Mapping):
        return 0.0
    pacing = ingest_res.get("response_pacing")
    if not isinstance(pacing, Mapping):
        return 0.0
    raw = pacing.get("delay_seconds")
    if not isinstance(raw, (int, float)) or raw <= 0:
        return 0.0
    return float(raw) * float(scale)


async def type_for(
    send_typing: Callable[[], Awaitable[Any]],
    seconds: float,
    *,
    refresh: float = TYPING_REFRESH_SECONDS,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """Держит индикатор набора заданное время. Сбой индикатора не отменяет ответ."""
    remaining = float(seconds)
    while remaining > 0:
        with contextlib.suppress(Exception):
            await send_typing()
        step = min(refresh, remaining)
        await sleep(step)
        remaining -= step


class DeliveryQueue:
    """Фоновая доставка ответов с сохранением порядка внутри одного чата."""

    def __init__(self) -> None:
        self._tails: dict[int, Any] = {}

    def pending(self, chat_id: int) -> bool:
        task = self._tails.get(chat_id)
        return task is not None and not task.done()

    async def drain(self, chat_id: int) -> None:
        """Ждёт, пока уйдут все ответы, уже поставленные в очередь этого чата."""
        while self.pending(chat_id):
            await asyncio.wait([self._tails[chat_id]])

    def pending_chats(self) -> int:
        return len(self._tails)

    def submit(
        self,
        chat_id: int,
        job: Callable[[], Awaitable[None]],
        *,
        create_task: Callable[[Awaitable[None]], Any] = asyncio.ensure_future,
    ) -> Any:
        """Ставит доставку в очередь чата и сразу возвращает управление обработчику."""
        previous = self._tails.get(chat_id)

        async def run() -> None:
            if previous is not None and not previous.done():
                # ждём предыдущий ответ в этом чате; его ошибка или отмена нас не останавливают
                await asyncio.wait([previous])
            await job()

        task = create_task(run())
        self._tails[chat_id] = task

        def _forget(finished: Any) -> None:
            if self._tails.get(chat_id) is finished:
                del self._tails[chat_id]

        task.add_done_callback(_forget)
        return task
