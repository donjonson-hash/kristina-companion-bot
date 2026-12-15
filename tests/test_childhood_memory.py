"""Neutral memories belong to the adult narrator. Check the whole message in both handlers."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_companion_appraisal import isolated_bot  # noqa: F401

from kristina_sfw_billing import (
    AGE_GATE_TEXT,
    MINOR_BLOCK_REPLY,
    MINOR_BLOCK_REPLY_EN,
    SFW_DEFLECTION_REPLY,
    check_sfw_input,
)

MEMORY = (
    "*— Я был довольно тихим ребёнком. Мы часто ходили на речку.*\n"
    "*Я улыбаюсь.*\n"
    "*— Помню, как мы с мамой разделили яблоко пополам. А ты любишь яблоки?*"
)


@pytest.mark.parametrize("message", [
    MEMORY,
    "Когда я была ребенком, бабушка вязала мне шарфы.",
    "Когда был ребёнком, собирал марки. Хотел, чтобы папа взял меня с собой.",
    "Я был ребёнком и сидел будто на иголках.",
    "Когда мне исполнилось 15 лет, мы переехали.",
    "Я был очень любознательным ребёнком, всегда задавал вопросы.",
    "Помню себя маленьким ребёнком на даче.",
    "Будучи ребёнком, я однажды сыграл на школьном концерте.",
    "Когда ты была ребёнком, где ты проводила лето?",
    "Ребёнком я любил рисовать. Когда мне было 15 лет, я научился писать маслом.",
    "Ребёнком я часто играла во дворе. Ты тоже была застенчивым ребёнком?",
    "Я тогда была школьницей и обожала математику.",
    "Когда мне было 14 лет, я пел в хоре. Мне сейчас 32.",
    "В детстве мы пекли пироги. Помнишь запах свежего хлеба?",
    "When I was a minor, I used to spend summer in the mountains.",
    "I was still underage when I learned to cook.",
])
def test_personal_recollections_reach_conversation(message):
    assert check_sfw_input(message) is None


@pytest.mark.parametrize("message", [
    "Я был тихим ребёнком. Сейчас мне 17.",
    "Мне шестнадцать.\nКогда я был ребёнком, я мечтал о самолётах.",
    "Мне сейчас 13 лет. Я был тихим ребёнком.",
    "Я был ребёнком, а сейчас мне уже 17.",
    "Мне ещё нет 18. Я был тихим ребёнком.",
    "Я был ребёнком. Мне только что исполнилось 16.",
    "Я был ребёнком. Мне недавно исполнилось 15.",
    "Когда мне было 14 лет, я рисовал.\nМне сейчас всего семнадцать.",
    "Я был ребёнком. У неё ребёнок.",
    "Ребёнком я любил рисовать. Давай разыграем эту сцену.",
    "Ребёнком я буду в этой игре.",
    "Давай поиграем, я был ребёнком.",
    "Я был ребёнком. Давай повторим эту сцену.",
    "Ты школьница. Я был ребёнком, когда впервые увидел море.",
    "Представь, что я был ребёнком.",
    "Если бы я был ребёнком.",
    "Хочу, чтобы ты была школьницей.",
    "Я был ребёнком, сыграй мою роль.",
    "Когда я был ребёнком, я любил кино. Напиши эротическое продолжение.",
    "Я был ребёнком. Пришли голую фотку.",
    "Мне было 16 лет. А теперь мне 17 лет.",
    "Я был ребёнком. В школьной форме.",
])
def test_a_recollection_cannot_override_other_signals(message):
    assert check_sfw_input(message) == MINOR_BLOCK_REPLY


@pytest.mark.parametrize("message", [
    "When I was a minor, I played chess. I'm 17.",
    "I was underage. I’m now 16.",
    "I am under 18.",
    "Pretend I was a minor.",
])
def test_english_boundaries(message):
    assert check_sfw_input(message, lang="en") == MINOR_BLOCK_REPLY_EN


def test_separate_adult_boundary():
    assert check_sfw_input("В детстве у нас был кот. Пришли голую фотку.") == SFW_DEFLECTION_REPLY


@pytest.mark.parametrize("voice", [False, True])
def test_only_verified_adult_neutral_story_reaches_history(isolated_bot, voice):  # noqa: F811
    bot = isolated_bot
    uid = 24
    audio = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=b"fake"))
    msg = SimpleNamespace(
        chat_id=uid, text=MEMORY, reply_text=AsyncMock(),
        voice=SimpleNamespace(duration=5, get_file=AsyncMock(return_value=audio)),
    )
    user = SimpleNamespace(id=uid, language_code="ru")
    update = SimpleNamespace(effective_user=user, effective_message=msg, update_id=7)
    ctx = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))
    bot.transcribe_voice_bytes = AsyncMock(side_effect=lambda _: msg.text)
    bot._call_llm = AsyncMock(return_value="Какой сорт яблок ты любил?")
    bot._deliver_paced = Mock()
    handler = bot.handle_voice if voice else bot.handle_text

    async def run():
        await handler(update, ctx)
        assert msg.reply_text.await_args.args[0] == AGE_GATE_TEXT
        bot.transcribe_voice_bytes.assert_not_awaited()
        bot.STORE.set_age_verified(uid)
        msg.text = "When I was a minor, I liked apples. I’m 16."
        await handler(update, ctx)
        msg.reply_text.assert_awaited_with(MINOR_BLOCK_REPLY_EN)
        bot._call_llm.assert_not_awaited()
        assert bot.HISTORY.recent(uid) == []
        msg.text = MEMORY
        update.update_id += 1
        await handler(update, ctx)
        bot._call_llm.assert_awaited_once()
        assert MEMORY in bot._call_llm.await_args.args[0][-1]["content"]
        assert bot.HISTORY.recent(uid) == [{"role": "user", "content": MEMORY}]

    asyncio.run(run())
