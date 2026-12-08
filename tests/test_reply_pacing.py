"""Пауза перед ответом, индикатор набора и порядок доставки (без Telegram и без сети).

Запуск из корня репозитория: python -m pytest tests/test_reply_pacing.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kristina_sfw_billing import SFW_FLIRT_SYSTEM_PROMPT  # noqa: E402
from reply_pacing import DeliveryQueue, paced_delay_seconds, type_for  # noqa: E402


def test_delay_follows_core_pacing_and_scale() -> None:
    res = {"response_pacing": {"delay_seconds": 40.0, "verbosity_hint": "balanced"}}
    assert paced_delay_seconds(res, 1.0) == 40.0
    assert paced_delay_seconds(res, 0.3) == 12.0
    assert paced_delay_seconds(res, 0) == 0.0
    # нет данных ядра — нет паузы
    assert paced_delay_seconds(None, 0.3) == 0.0
    assert paced_delay_seconds({}, 0.3) == 0.0
    assert paced_delay_seconds({"response_pacing": None}, 0.3) == 0.0
    assert paced_delay_seconds({"response_pacing": {"delay_seconds": "скоро"}}, 0.3) == 0.0


def test_typing_indicator_is_refreshed_for_the_whole_wait() -> None:
    async def run() -> None:
        shown: list[int] = []
        slept: list[float] = []

        async def send_typing() -> None:
            shown.append(1)

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        await type_for(send_typing, 10.0, refresh=4.0, sleep=fake_sleep)
        assert len(shown) == 3
        assert slept == [4.0, 4.0, 2.0]

        shown.clear()
        slept.clear()
        await type_for(send_typing, -2.5, sleep=fake_sleep)  # пауза уже прошла, пока отвечал LLM
        assert shown == [] and slept == []

    asyncio.run(run())


def test_typing_failure_does_not_cancel_the_reply() -> None:
    async def run() -> None:
        async def broken_typing() -> None:
            raise RuntimeError("telegram недоступен")

        async def fake_sleep(seconds: float) -> None:
            return None

        await type_for(broken_typing, 5.0, sleep=fake_sleep)

    asyncio.run(run())


def test_replies_in_one_chat_arrive_in_order_and_chats_do_not_block_each_other() -> None:
    async def run() -> None:
        queue = DeliveryQueue()
        delivered: list[str] = []

        def job(label: str, wait: float):
            async def _job() -> None:
                await asyncio.sleep(wait)
                delivered.append(label)

            return _job

        # в чате 1 первый ответ «печатается» дольше второго, но прийти должен первым
        first = queue.submit(1, job("чат1-первый", 0.05))
        second = queue.submit(1, job("чат1-второй", 0.0))
        other = queue.submit(2, job("чат2", 0.0))
        assert queue.pending_chats() == 2

        await asyncio.gather(first, second, other)
        assert delivered.index("чат1-первый") < delivered.index("чат1-второй")
        assert delivered[0] == "чат2"  # другой чат не ждёт чужую паузу
        await asyncio.sleep(0)
        assert queue.pending_chats() == 0

    asyncio.run(run())


def test_failed_delivery_does_not_block_the_next_reply() -> None:
    async def run() -> None:
        queue = DeliveryQueue()
        delivered: list[str] = []

        async def failing() -> None:
            raise RuntimeError("не доставлено")

        async def ok() -> None:
            delivered.append("следующий")

        first = queue.submit(7, failing)
        second = queue.submit(7, ok)
        results = await asyncio.gather(first, second, return_exceptions=True)
        assert isinstance(results[0], RuntimeError)
        assert delivered == ["следующий"]

    asyncio.run(run())


def test_persona_prompt_no_longer_fixes_reply_length() -> None:
    assert "4–7 предложений" not in SFW_FLIRT_SYSTEM_PROMPT
    assert "Отвечай развёрнуто" not in SFW_FLIRT_SYSTEM_PROMPT
    assert "строкой «Форма»" in SFW_FLIRT_SYSTEM_PROMPT
    assert "Твой формат — сексуальное" in SFW_FLIRT_SYSTEM_PROMPT
