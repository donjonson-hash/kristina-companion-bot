"""Настоящие обработчики Affection и Brain Core, временные SQLite, без Telegram и LLM."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from kristina_brain import AsyncSQLiteStateStore, BrainEngine
from kristina_brain.clock import FixedClock
from test_cloud_brain import cloud_brain
from test_companion_appraisal import isolated_bot  # noqa: F401

from brain_backend import LocalBrain
from companion_memory import cues
from long_memory import memory_update_messages


@pytest.fixture
def session(isolated_bot, tmp_path):  # noqa: F811
    bot = isolated_bot
    uid = 671
    clock = FixedClock(datetime(2026, 12, 15, 22, 55, tzinfo=UTC))
    scope = f"companion:{bot.hash_telegram_user(uid)}"
    bot._call_llm = AsyncMock(return_value="Я улыбаюсь.")

    async def start():
        bot.HISTORY = bot.PersistentChatHistory(bot.CHAT_HISTORY_DB)
        bot.MEMORY = bot.LongMemoryStore(bot.CHAT_HISTORY_DB)
        engine = BrainEngine(
            AsyncSQLiteStateStore(str(tmp_path / "core.db")), profile=bot._build_companion_profile(), clock=clock,
        )
        bot.BRAIN = LocalBrain(engine)
        await bot.BRAIN.start()

    return bot, uid, scope, clock, start


def test_attention_after_restart_separates_past_people_waking_and_dream(session):
    bot, uid, scope, _, start = session
    past = "В ту ночь мы разговаривали по телефону из соседних комнат."
    dream = "Мне снился вокзал в Токио. Завтра я куплю билет."
    people = "Анна из Осло и Анна из Вены — тёзки."

    async def run():
        await start()
        try:
            await bot.generate_reply(uid, 1, "Мы в Риме.")
            await bot.generate_reply(uid, 2, people)
            await bot.generate_reply(uid, 3, past)
            await bot.generate_reply(uid, 4, "[Голос]: Мы теперь в Перу.", transcript="Мы теперь в Перу.")
            mid = bot.HISTORY.append(uid, "assistant", dream + "\n\nРеклама")
            await bot._dream_delivered(uid, mid, dream, True)
            summary = memory_update_messages(bot.MEMORY.get(uid), bot.HISTORY.since(uid, 0))
            assert "Сон Кристины" in summary[-1]["content"] and "Реклама" not in summary[-1]["content"]
            for _ in range(27):
                bot.HISTORY.append(uid, "user", "Идём дальше.")
        finally:
            await bot.BRAIN.shutdown()
        await start()
        try:
            assert past not in str(bot.HISTORY.recent(uid))
            scene = await bot.BRAIN.scene_memory(scope)
            places = [f for f in scene["facts"] if f["relation"] == "place"]
            assert len(places) == 1 and places[0]["event_id"] == "tg:4"
            assert len(next(iter(scene["aliases"].values()))) == 2
            assert all(word not in str(scene) for word in ("Перу", "Риме", "Анна", "вокзал"))
            await bot.generate_reply(uid, 5, "Анна помнит, как мы говорили по телефону? А вокзал?")
            messages = bot._call_llm.await_args.args[0]
            assert "Перу" in messages[0]["content"] and "Токио" not in messages[0]["content"]
            assert messages[1]["role"] == "user"
            packet = messages[1]["content"]
            assert past in packet
            assert "Имя неоднозначно" in packet and "Анна" in packet
            assert "Мой сон" in packet and dream in packet and "Реклама" not in packet
            assert "план на сегодня" not in packet
            await bot.generate_reply(uid + 1, 6, "Анна, телефон, вокзал?")
            assert past not in str(bot._call_llm.await_args.args[0])
            assert dream not in str(bot._call_llm.await_args.args[0])
            await bot.generate_reply(uid, 7, "Мы в Токио?")
            assert "противоречит текущему месту" in bot._call_llm.await_args.args[0][1]["content"]
            assert (await bot.BRAIN.scene_memory(scope))["facts"] == scene["facts"]
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_tomorrows_idea_reaches_morning_and_proactive_on_local_date_without_extra_tick(session):
    bot, uid, scope, clock, start = session
    plan = "Знаешь, что я сделаю завтра? — говорю я. — Сяду и напишу. Не про погоду. Про тембр."
    app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))

    async def run():
        await start()
        try:
            bot._call_llm.return_value = f"Я задержалась в дверях. «{plan} — Я убираю ключ»."
            reply, _, _, receipt = await bot.generate_reply(uid, 10, "Я тебя слушал.")
            assert (await bot.BRAIN.recall_memory(scope))["working"] == []
            await bot._delivered(uid, receipt, reply)
            assert (await bot.BRAIN.recall_memory(scope, cues=cues(scope, "тембр")))["working"] == []
            for _ in range(25):
                bot.HISTORY.append(uid, "user", "Жду.")
        finally:
            await bot.BRAIN.shutdown()
        await start()
        try:
            clock.advance(minutes=6)  # В Стокгольме уже завтра, по UTC всё ещё вчера.
            morning = await bot._memory_context(uid)
            assert plan in str(morning) and "ключ" not in str(morning)
            assert not await bot._memory_context(uid + 1)
            tick = await bot.BRAIN.heartbeat_tick(scope_id=scope)
            assert tick["memory"]["attention"]["mode"] == "revisit"
            assert "тембр" not in str(tick["memory"])
            bot.BRAIN.heartbeat_tick = AsyncMock(side_effect=AssertionError("повторный тик"))
            bot.BRAIN.recall_memory = AsyncMock(wraps=bot.BRAIN.recall_memory)
            bot._call_llm.return_value = "Уже светает."
            await bot._send_proactive_now(app, uid, scope, bot.HISTORY.recent(uid), tick)
            bot.BRAIN.heartbeat_tick.assert_not_called()
            bot.BRAIN.recall_memory.assert_not_called()
            app.bot.send_message.assert_awaited_once()
            system, data, *_ = bot._call_llm.await_args.args[0]
            assert plan in data["content"] and plan not in system["content"]
            await bot.generate_reply(uid, 11, "Утро.")
            assert plan in bot._call_llm.await_args.args[0][1]["content"]
            clock.advance(hours=24)
            assert plan not in str(await bot._memory_context(uid))
            await bot.generate_reply(uid, 12, "Другой день.")
            assert (await bot.BRAIN.recall_memory(scope))["working"] == []
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_failed_or_stale_delivery_cannot_create_a_plan_and_clear_keeps_other_pair(session):
    bot, uid, scope, clock, start = session
    plan = "Завтра я закончу портрет."
    app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("offline"))))
    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=uid, language_code="ru"))

    async def run():
        await start()
        try:
            bot._call_llm.return_value = plan
            _, _, _, delayed = await bot.generate_reply(uid, 21, "Мы в Киото.")
            await bot.generate_reply(uid + 1, 22, "Мы в Минске.")
            with pytest.raises(RuntimeError, match="offline"):
                await bot._send_proactive_now(app, uid, scope, bot.HISTORY.recent(uid), None)
            clock.advance(hours=7)
            assert not any(t["zone"] == "prospective" for t in (await bot.BRAIN.recall_memory(scope))["working"])
            await bot.clear_cmd(update, None)
            await bot._delivered(uid, delayed, plan)
            assert not bot.HISTORY.recent(uid)
            assert (await bot.BRAIN.recall_memory(scope))["working"] == []
            other = f"companion:{bot.hash_telegram_user(uid+1)}"
            assert (await bot.BRAIN.scene_memory(other))["facts"]
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_cloud_recalls_prior_user_statement_on_chat_and_idle_proactive_tick(session):
    bot, uid, scope, _, _ = session
    earlier = "Вчера мы встретили сестру на вокзале."
    app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))

    async def run():
        async with cloud_brain(profile=bot._build_companion_profile()) as brain:
            bot.BRAIN = brain
            await bot.generate_reply(uid, 1, earlier)
            for _ in range(25):
                bot.HISTORY.append(uid, "user", "Идём.")
            await bot.generate_reply(uid, 2, "Видишь вокзал?")
            assert earlier in bot._call_llm.await_args.args[0][1]["content"]
            tick = await brain.heartbeat_tick(scope_id=scope)
            assert tick["memory"]["attention"]["mode"] == "idle"
            brain.heartbeat_tick = AsyncMock(side_effect=AssertionError("повторный тик"))
            await bot._send_proactive_now(app, uid, scope, bot.HISTORY.recent(uid), tick)
            brain.heartbeat_tick.assert_not_called()
            assert earlier in bot._call_llm.await_args.args[0][1]["content"]
            app.bot.send_message.assert_awaited_once()

    asyncio.run(run())


def test_dream_keeps_its_origin_when_core_declines_a_repeated_question(session):
    bot, uid, _, _, start = session
    text = "Мне снилось море. Ты тут?"

    async def run():
        await start()
        try:
            bot.BRAIN.record_assistant_reply = AsyncMock(return_value={"accepted": False})
            bot.BRAIN.record_dream = AsyncMock()
            mid = bot.HISTORY.append(uid, "assistant", text)
            await bot._dream_delivered(uid, mid, text, False)
            assert bot.HISTORY.since(uid, 0)[0][1] == "dream"
            assert "[Сон Кристины]" in bot.HISTORY.recent(uid)[0]["content"]
            bot.BRAIN.record_dream.assert_not_called()
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_one_unavailable_write_cannot_block_other_memories(session):
    bot, uid, _, clock, start = session
    past = "Мы собирали камешки у реки."

    async def run():
        await start()
        try:
            bot._call_llm.return_value = "Завтра я куплю альбом."
            text, _, _, receipt = await bot.generate_reply(uid, 77, past)
            await bot._delivered(uid, receipt, text)
            clock.advance(hours=26)
            bot.BRAIN.resolve_intention_memory = AsyncMock(side_effect=TimeoutError())
            await bot.generate_reply(uid, 78, "Ты помнишь камешки?")
            bot.BRAIN.resolve_intention_memory.assert_awaited_once()
            packet = bot._call_llm.await_args.args[0][1]["content"]
            assert past in packet and "альбом" not in packet
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_bare_namesake_does_not_activate_someone_elses_biography(session):
    bot, uid, _, _, start = session
    alone = "Мы вместе слушали, как Анна играла на флейте."

    async def run():
        await start()
        try:
            await bot.generate_reply(uid, 41, "Это другая Анна.")
            await bot.generate_reply(uid, 42, alone)
            for _ in range(24):
                bot.HISTORY.append(uid, "user", "Молчу.")
            await bot.generate_reply(uid, 43, "Анна?")
            packet = bot._call_llm.await_args.args[0][1]["content"]
            assert "Имя неоднозначно" in packet and alone not in packet
            await bot.generate_reply(uid, 44, "Анна на флейте?")
            assert alone in bot._call_llm.await_args.args[0][1]["content"]
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_delivery_creates_a_proactive_plan_only_once_and_rollback_keeps_the_chat(session):
    bot, uid, scope, clock, start = session
    app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    plan = "Завтра я позвоню сестре."

    async def run():
        await start()
        try:
            bot.HISTORY.append(uid, "user", "Хорошего вечера.")
            bot.BRAIN.record_assistant_reply = AsyncMock(wraps=bot.BRAIN.record_assistant_reply)
            bot._call_llm.return_value = plan
            await bot._send_proactive_now(app, uid, scope, bot.HISTORY.recent(uid), None)
            bot.BRAIN.record_assistant_reply.assert_awaited_once()
            clock.advance(hours=7)
            assert plan in str(await bot._memory_context(uid))
            bot.MEMORY_NEURONS = False
            assert not bot._build_companion_profile().memory_neurons
            assert await bot._memory_context(uid) == {}
            await bot.generate_reply(uid, 45, "Мы в Берлине.")
            system = bot._call_llm.await_args.args[0][0]["content"]
            assert "Берлине" in system and not (await bot.BRAIN.scene_memory(scope))["facts"]
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_confirmed_trip_updates_the_reply_and_survives_sleep_without_moving_the_other_pair(session):
    from zoneinfo import ZoneInfo

    bot, uid, scope, clock, start = session
    clock.set_utc(datetime(2026, 12, 15, 12, 21, tzinfo=UTC))

    def rendered_time(zone):
        return "Её время: " + clock.now_utc().astimezone(ZoneInfo(zone)).strftime("%H:%M")

    async def run():
        await start()
        try:
            bot.BRAIN.ingest_turn = AsyncMock(wraps=bot.BRAIN.ingest_turn)
            bot.BRAIN.heartbeat_tick = AsyncMock(side_effect=AssertionError("No extra tick"))
            await bot.generate_reply(uid, 1, "[Голос]", transcript="Мы прилетели в Марокко.")
            system = bot._call_llm.await_args.args[0][0]["content"]
            assert rendered_time("Africa/Casablanca") in system and system.count("Её время:") == 1
            bot.BRAIN.ingest_turn.assert_awaited_once()
            assert (await bot.BRAIN.snapshot(scope))["fast_state"]["timezone"] == "Africa/Casablanca"
            for event, speech in enumerate((
                "Я сейчас в Москве.", "Во сне мы в Токио.", "Завтра мы в Москве.",
                "Мы в Москве?", "Вчера мы были в Москве.", "«Мы в Токио»", "Мы не в Токио.",
                "Представь. Мы в Москве.", "Я вспоминаю Стокгольм.", "Мы возвращаемся в Москву.",
            ), 2):
                await bot.generate_reply(uid, event, speech)
                assert (await bot.BRAIN.snapshot(scope))["fast_state"]["timezone"] == "Africa/Casablanca"
            await bot.generate_reply(uid + 1, 80, "Я на Шри-Ланке.")
            assert rendered_time("Europe/Stockholm") in bot._call_llm.await_args.args[0][0]["content"]
        finally:
            await bot.BRAIN.shutdown()
        clock.advance(hours=3, minutes=7)
        await start()
        try:
            lines, zone = await bot._state_for_appraisal(scope)
            assert zone == "Africa/Casablanca" and rendered_time(zone) in str(lines)
            await bot.generate_reply(uid, 81, "Мы не в Марокко, а в Москве.")
            assert rendered_time("Europe/Moscow") in bot._call_llm.await_args.args[0][0]["content"]
            await bot.generate_reply(uid, 82, "Мы в России.")
            assert (await bot.BRAIN.snapshot(scope))["fast_state"]["timezone"] == "Europe/Stockholm"
            await bot.generate_reply(uid, 83, "Мы на Шри-Ланке.")
            assert rendered_time("Asia/Colombo") in bot._call_llm.await_args.args[0][0]["content"]
            await bot.generate_reply(uid, 84, "Мы вернулись в Стокгольм.")
            assert (await bot.BRAIN.snapshot(scope))["fast_state"]["timezone"] == "Europe/Stockholm"
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_cloud_uses_the_same_clock_in_appraisal_and_chat_while_user_calendar_stays_independent(session):
    bot, uid, scope, _, _ = session

    async def run():
        async with cloud_brain(profile=bot._build_companion_profile()) as brain:
            bot.BRAIN = brain
            llm = brain.appraiser.llm
            llm.complete = AsyncMock(wraps=llm.complete)
            await bot.generate_reply(uid, 1, "Мы сейчас в Марракеше.")
            assert (await brain.snapshot(scope))["fast_state"]["timezone"] == "Africa/Casablanca"
            world = await brain.get_world_context(scope_id=scope)
            assert world["agent_timezone"] == "Africa/Casablanca"
            assert world["counterparty_timezone"] == "Europe/Lisbon"
            await bot.generate_reply(uid, 2, "Посмотри в окно.")
            prompt = llm.complete.await_args.args[0][1]["content"]
            assert "(Africa/Casablanca)" in prompt and "(Europe/Stockholm)" not in prompt
            assert llm.complete.await_count == 2
            await brain.clear_expectations(scope)
            assert (await brain.snapshot(scope))["fast_state"]["timezone"] == "Europe/Stockholm"

    asyncio.run(run())


def test_first_reply_replay_beyond_the_history_window(session):
    """Replay the same synthetic opening with and without the opt-in index."""
    bot, first_uid, _, _, start = session
    question = "Помнишь, какое первое слово ты мне сказала, когда мы познакомились?"
    opener = bot.SCENE_OPENERS["jazz_bar"]["ru"]
    original = "— Добралась-таки! Я успела."

    async def run():
        for offset, enabled, routing in ((0, False, False), (10, True, False), (20, False, True)):
            uid = first_uid + offset
            bot.MEMORY_ROUTING, bot.OPENING_RECALL = routing, enabled
            await start()
            try:
                bot._call_llm.return_value = original
                reply, _, _, receipt = await bot.generate_reply(uid, 1, opener, synthetic=True)
                await bot._delivered(uid, receipt, reply)
                bot._call_llm.return_value = "Так и шли."
                for update in range(2, 16):
                    reply, _, _, receipt = await bot.generate_reply(uid, update, "Идём дальше.")
                    await bot._delivered(uid, receipt, reply)
                scope = f"companion:{bot.hash_telegram_user(uid)}"
                await bot.BRAIN.run_sleep_consolidation(scope_id=scope)
            finally:
                await bot.BRAIN.shutdown()
            await start()
            try:
                assert original in str(bot.HISTORY.since(uid, 0))
                assert len(bot.HISTORY.recent(uid)) == 20 and original not in str(bot.HISTORY.recent(uid))
                await bot.generate_reply(uid, 16, question)
                prompt = bot._call_llm.await_args.args[0]
                assert prompt[-1] == {"role": "user", "content": question}
                assert opener not in str(prompt) and original not in prompt[0]["content"]
                assert str(prompt).count(original) == int(enabled or routing)
                if enabled or routing:
                    assert prompt[1]["role"] == "user" and original in prompt[1]["content"]
                    assert len(prompt) == 23  # system + one memory packet + 20 recent + question
                    await bot.generate_reply(uid, 17, "Какое первое слово я тебе сказал?")
                    assert original not in str(bot._call_llm.await_args.args[0])
                    await bot.generate_reply(uid + 1, 18, question)
                    assert original not in str(bot._call_llm.await_args.args[0])
            finally:
                await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_opening_excludes_dreams_missing_delivery_and_cleared_sources(session):
    bot, uid, _, _, start = session
    question = "Что ты сказала мне при знакомстве?"
    reply = "— Первый снег."

    async def run():
        bot.OPENING_RECALL = True
        await start()
        try:
            history = bot.HISTORY
            bridge = history.neurons
            incoming = history.append(uid, "user", "Добрый вечер.")
            receipt = bot.Receipt(incoming, None, 51)
            q = history.append(uid, "user", question)
            assert not bridge.opening(uid, question, q, 0)
            history.delivered(uid, reply, receipt)
            history.delivered(uid, "Изменённый повтор.", receipt)
            q = history.append(uid, "user", question)
            assert not bridge.opening(uid, question, q, 2)  # still visible
            assert list(bridge.opening(uid, question, q, 1).values()) == [reply]
            assert not bridge.opening(uid, question, incoming, 0)
            assert not bridge.opening(uid, "Каким было твоё первое слово?", q, 0)
            assert not bridge.opening(uid + 1, question, q, 0)

            # The archived reply cannot turn into different evidence under the same id.
            with history._connect() as db:
                db.execute("UPDATE messages SET content='Иное' WHERE tg_user_id=? AND content=?", (uid, reply))
            assert not bridge.opening(uid, question, q, 0)
            bot.OPENING_RECALL = False
            bot.PersistentChatHistory(bot.CHAT_HISTORY_DB).clear(uid)
            assert history.delivered(uid, "Слишком поздно.", receipt) is None
            with history._connect() as db:
                assert not db.execute("SELECT 1 FROM first_reply_refs WHERE user_id=?", (uid,)).fetchone()

            mid = history.append(uid, "assistant", "Мне снился мост.")
            await bot._dream_delivered(uid, mid, "Мне снился мост.", False)
            incoming = history.append(uid, "user", "А ещё?")
            history.delivered(uid, reply, bot.Receipt(incoming, None, 53))
            q = history.append(uid, "user", question)
            assert not bridge.opening(uid, question, q, 0)
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())


def test_routed_source_rechecks_the_live_journal_before_quoting(session):
    bot, uid, scope, _, start = session
    opening = "— Наконец-то."
    question = "Каким было твоё первое слово?"

    async def run():
        bot.MEMORY_ROUTING, bot.OPENING_RECALL = True, False
        await start()
        try:
            bot._call_llm.return_value = opening
            answer, _, _, receipt = await bot.generate_reply(uid, 100, "Я уже здесь.")
            await bot._delivered(uid, receipt, answer)
            for _ in range(22):
                bot.HISTORY.append(uid, "user", "Продолжим.")
            mid = bot.HISTORY.append(uid, "user", question)
            turn, _ = await bot.BRAIN.ingest_turn(scope, "tg:123", question)
            memory = turn["memory"]
            bridge = bot.HISTORY.neurons

            def quote(user=uid, pair=scope):
                return bridge.routed_quote(user, pair, memory, question, mid, 20)

            assert list(quote().values()) == [opening]
            assert not quote(uid + 1) and not quote(pair=scope + "-other")
            with bot.HISTORY._connect() as db:
                db.execute("UPDATE messages SET content='Changed' WHERE tg_user_id=? AND role='assistant'", (uid,))
            assert not quote()
            bot.HISTORY.clear(uid)
            assert not quote()
        finally:
            await bot.BRAIN.shutdown()

    asyncio.run(run())
