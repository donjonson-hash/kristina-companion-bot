"""Exercise the handoff from the real recall engine back to a private journal."""
import asyncio

import pytest
from test_companion_appraisal import isolated_bot  # noqa: F401
from test_companion_memory import session  # noqa: F401

from companion_memory import cues


@pytest.mark.parametrize("padding", [False, True])
def test_reminder_recovers_exact_detail_without_leaking_text_or_conflating_spans(session, padding):
    bot, uid, scope, _, start = session
    original = "Код маяка " + ("был записан в журнале " * 13 if padding else "") + "— Полярис."
    query = "Напомни код маяка"

    async def run():
        await start()
        try:
            await bot.generate_reply(uid, 1, original)
            for _ in range(21):
                bot.HISTORY.append(uid, "user", "Продолжим.")
            mid = bot.HISTORY.append(uid, "user", query)
            memory = await bot.BRAIN.recall_memory(scope, cues=cues(scope, query))
            bridge = bot.HISTORY.neurons
            audit = {}

            def resolve(user=uid, pair=scope, window=20):
                return bridge.routed_quote(user, pair, memory, query, mid, window, trace=audit)

            bridge.coordinated = False
            assert not resolve() and audit["status"] == "not_requested"
            bridge.coordinated = True
            packet = resolve()
            assert audit["status"] == "resolved" and audit["source_id"] == memory["working"][0]["source_id"]
            assert list(packet.values()) == [original[a:b] for a, b in audit["spans"]]
            assert sum(map(len, packet.values())) <= 240
            assert "Полярис" in str(packet) and "Полярис" not in str(audit) and "маяка" not in str(audit)
            assert audit["truncated"] is padding
            if padding:
                assert len(packet) == 2 and all("фрагмент" in k for k in packet)
            assert not resolve(window=30) and audit["status"] == "in_window"
            assert "source_id" not in audit
            assert not resolve(user=uid + 1) and audit["status"] == "unavailable"
            assert not resolve(pair=scope + "-other")
            memory["attention"]["ambiguous"] = [{"alias": "a"}]
            assert not resolve() and audit["status"] == "ambiguous"
            memory["attention"]["ambiguous"] = []
            with bot.HISTORY._connect() as db:
                db.execute("UPDATE messages SET content='Код маяка изменён.' WHERE content=?", (original,))
            assert not resolve() and audit["status"] == "stale"
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(("statements", "query", "status"), [
    (["Среди тумана стояли паруса."], "Напомни паруса", "weak_match"),
    (["Код маяка — Альфа.", "Код маяка — Бета."], "Напомни код маяка", "ambiguous"),
    (["Код маяка — Альфа."], "Не напомни код маяка", "not_requested"),
])
def test_reminder_refuses_a_stem_alone_or_competing_sources(session, statements, query, status):
    bot, uid, scope, _, start = session

    async def run():
        await start()
        try:
            for i, text in enumerate(statements):
                await bot.generate_reply(uid, i + 1, text)
            for _ in range(21):
                bot.HISTORY.append(uid, "user", "Продолжим.")
            mid = bot.HISTORY.append(uid, "user", query)
            memory = await bot.BRAIN.recall_memory(scope, cues=cues(scope, query))
            assert memory["working"]
            bridge = bot.HISTORY.neurons
            bridge.coordinated = True
            audit = {}
            assert not bridge.routed_quote(uid, scope, memory, query, mid, 20, trace=audit)
            assert audit["status"] == status and "source_id" not in audit
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_resolves_after_restart_before_text_generation_with_optional_audit(session, monkeypatch):
    bot, uid, scope, _, start = session
    bot.MEMORY_COORDINATOR = True

    async def run():
        await start()
        try:
            await bot.generate_reply(uid, 1, "Код маяка — Полярис.")
            for index in range(2, 24):
                await bot.generate_reply(uid, index, "За окном тихо.")
            await bot.BRAIN.run_sleep_consolidation(scope_id=scope)
        finally:
            await bot.BRAIN.shutdown()
        await start()
        try:
            ingest = bot.BRAIN.ingest_turn
            turn = {}

            async def trace(*args, **kwargs):
                result = await ingest(*args, **kwargs)
                turn["packet"] = result[0]
                return result

            async def check(messages, **kwargs):
                audit = turn["packet"]["memory_trace"]
                assert audit["status"] == "resolved"
                assert audit["source_id"] in audit["sources"]
                assert "Полярис" in messages[1]["content"] and "Полярис" not in str(audit)
                assert "Полярис" not in messages[0]["content"]
                assert audit["source_id"] not in str(messages)
                return "Хорошо."

            monkeypatch.setattr(bot.BRAIN, "ingest_turn", trace)
            monkeypatch.setattr(bot, "_call_llm", check)
            await bot.generate_reply(uid, 24, "Напомни код маяка")
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_plan_requires_both_core_focus_and_intact_local_original(session):
    bot, uid, scope, clock, start = session
    bot.MEMORY_COORDINATOR = True
    plan = "Завтра я закончу портрет."

    async def run():
        await start()
        try:
            bot._call_llm.return_value = plan
            reply, _, _, receipt = await bot.generate_reply(uid, 1, "Я слушаю.")
            await bot._delivered(uid, receipt, reply)
            clock.advance(minutes=6)
            tick = await bot.BRAIN.heartbeat_tick(scope_id=scope)
            focus = tick["memory"]["coordination"]["reflection"]
            assert focus["action"] == "revisit_intention"
            assert plan in str(await bot._memory_context(uid, tick=tick))
            assert tick["memory_trace"]["resolved"] == [focus["source_id"]]
            focus["action"] = "defer"
            assert not await bot._memory_context(uid, tick=tick)
            assert tick["memory_trace"]["status"] == "not_selected"
            focus["action"] = "revisit_intention"
            with bot.HISTORY._connect() as db:
                db.execute("UPDATE messages SET content=content || '!' WHERE role='assistant'")
            assert not await bot._memory_context(uid, tick=tick)
            assert tick["memory_trace"]["status"] == "stale"
            clock.advance(hours=24)
            assert not await bot._memory_context(uid, tick=tick)
            assert tick["memory_trace"]["status"] == "out_of_date"
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())
