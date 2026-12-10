"""banter.py and its wiring: a mention of the bot gets one short reply, one Reply to that
reply gets one more, and then the chat is left alone for the cooldown."""

import asyncio
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import banter
import bot_listener
from errors import ChatSummaryError
from tests.async_case import AsyncTestCase

BOT_ID = 4242
GROUP = -1001234567890
OTHER_GROUP = -1009876543210
ALICE = {"id": 1, "first_name": "Алиса"}
BORIS = {"id": 2, "first_name": "Борис"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class AddressesBotTests(unittest.TestCase):
    def test_the_word_and_its_forms_count(self):
        for text in (
            "бот, ты тут?", "БОТ опять молчит", "спасибо боту", "а что скажет бота мама",
            "с ботом не спорят", "ботяра проснулся", "ну бот...", "(бот)",
        ):
            with self.subTest(text=text):
                self.assertTrue(banter.addresses_bot(text, "TestBot"))

    def test_the_mention_counts_and_only_ours(self):
        self.assertTrue(banter.addresses_bot("@testbot привет", "TestBot"))
        self.assertTrue(banter.addresses_bot("эй @TestBot, ну", "TestBot"))
        self.assertFalse(banter.addresses_bot("@TestBot2 привет", "TestBot"))
        self.assertFalse(banter.addresses_bot("@otherbot привет", "TestBot"))

    def test_words_that_merely_contain_it_do_not(self):
        for text in ("работа", "забота", "ботинок", "робот", "ботаник", "ботокс", "", "bot"):
            with self.subTest(text=text):
                self.assertFalse(banter.addresses_bot(text, "TestBot"))


class BanterStateTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.state = banter.BanterState(clock=self.clock)

    def test_one_opening_then_quiet_for_the_cooldown(self):
        self.assertTrue(self.state.claim_opening(GROUP))
        self.assertFalse(self.state.claim_opening(GROUP))
        self.assertTrue(self.state.claim_opening(OTHER_GROUP))  # per chat
        self.clock.now += banter.COOLDOWN_SECONDS - 1
        self.assertFalse(self.state.claim_opening(GROUP))
        self.clock.now += 1
        self.assertTrue(self.state.claim_opening(GROUP))

    def test_one_followup_to_the_opening_reply_only(self):
        self.state.claim_opening(GROUP)
        self.assertFalse(self.state.claim_followup(GROUP, 50))  # not sent yet
        self.state.opened(GROUP, 50)
        self.assertFalse(self.state.claim_followup(GROUP, 49))  # some other bot message
        self.assertTrue(self.state.claim_followup(GROUP, 50))
        self.assertFalse(self.state.claim_followup(GROUP, 50))  # only once
        self.assertFalse(self.state.claim_opening(GROUP))  # and the cooldown still holds

    def test_no_followup_once_the_cooldown_is_over(self):
        self.state.claim_opening(GROUP)
        self.state.opened(GROUP, 50)
        self.clock.now += banter.COOLDOWN_SECONDS
        self.assertFalse(self.state.claim_followup(GROUP, 50))

    def test_a_failed_reply_frees_the_chat_soon(self):
        self.state.claim_opening(GROUP)
        self.state.failed(GROUP)
        self.assertFalse(self.state.claim_opening(GROUP))
        self.clock.now += banter.FAILURE_RETRY_SECONDS
        self.assertTrue(self.state.claim_opening(GROUP))


class FakeOpenAI:
    reply = "Конечно, я же только этого и ждал."
    calls: list = []

    def __init__(self, api_key):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        FakeOpenAI.calls.append(kwargs)
        message = SimpleNamespace(content=FakeOpenAI.reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class GenerateReplyTests(unittest.TestCase):
    def setUp(self):
        FakeOpenAI.calls = []
        FakeOpenAI.reply = '"Конечно, я же только этого и ждал."'
        patcher = patch.object(banter, "OpenAI", FakeOpenAI)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_opening_prompt_carries_history_and_the_message(self):
        reply = banter.generate_reply("k", "m", ["[10:00] Борис: ну и где"], "Алиса", "бот, ау")
        self.assertEqual(reply, "Конечно, я же только этого и ждал.")
        (call,) = FakeOpenAI.calls
        self.assertEqual(call["model"], "m")
        system, user = call["messages"]
        self.assertIn("пассивно-агрессивный", system["content"])
        self.assertIn("[10:00] Борис: ну и где", user["content"])
        self.assertIn("бот, ау", user["content"])
        self.assertNotIn("Твоя прошлая реплика", user["content"])

    def test_followup_prompt_carries_the_bot_line_being_answered(self):
        banter.generate_reply("k", "m", [], "Борис", "сам такой", bot_message="Ну да, ну да.")
        user = FakeOpenAI.calls[0]["messages"][1]["content"]
        self.assertIn("Ну да, ну да.", user)
        self.assertIn("сам такой", user)
        self.assertIn("последняя реплика", user)
        self.assertIn("(история недоступна)", user)

    def test_a_long_reply_is_cut_at_a_word(self):
        FakeOpenAI.reply = "слово " * 200
        reply = banter.generate_reply("k", "m", [], "Алиса", "бот")
        self.assertLessEqual(len(reply), banter.MAX_REPLY_CHARS + 1)
        self.assertTrue(reply.endswith("слово…"))

    def test_empty_reply_and_missing_settings_raise(self):
        FakeOpenAI.reply = "  "
        with self.assertRaises(ChatSummaryError):
            banter.generate_reply("k", "m", [], "Алиса", "бот")
        with self.assertRaises(ChatSummaryError):
            banter.generate_reply("", "m", [], "Алиса", "бот")


class FetchLastMessagesTests(AsyncTestCase):
    async def test_newest_humans_in_order_skipping_bots_service_and_empty(self):
        from datetime import datetime, timezone

        import telegram_fetch

        def msg(msg_id, text, sender, action=None):
            async def get_sender():
                return sender
            return SimpleNamespace(
                id=msg_id, text=text, action=action, get_sender=get_sender,
                date=datetime(2026, 12, 10, 9, msg_id, tzinfo=timezone.utc), is_reply=False,
                media=None, photo=None, video=None, gif=None, sticker=None, voice=None,
                video_note=None, document=None, poll=None, geo=None, contact=None, fwd_from=None,
            )

        human = SimpleNamespace(first_name="Алиса", last_name=None, username="alice", id=1, bot=False)
        robot = SimpleNamespace(first_name="Бот", last_name=None, username="testbot", id=2, bot=True)
        history = [  # newest first, as Telegram gives it
            msg(6, "шестое", human), msg(5, "бот ответил", robot), msg(4, "", human),
            msg(3, "закреп", human, action=object()), msg(2, "второе", human), msg(1, "первое", human),
        ]
        asked = []

        class Client:
            async def iter_messages(self, entity, limit):
                asked.append(limit)
                for m in history[:limit]:
                    yield m

        got = await telegram_fetch.fetch_last_messages(Client(), object(), timezone.utc, 3)
        self.assertEqual([m.text for m in got], ["первое", "второе", "шестое"])
        self.assertEqual([m.message_id for m in got], [1, 2, 6])
        self.assertEqual(asked, [6])


class FakeApi:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, reply_to_message_id=None, reply_markup=None, parse_mode=None):
        item = {"chat_id": chat_id, "text": text, "reply_to": reply_to_message_id,
                "message_id": 900 + len(self.sent)}
        self.sent.append(item)
        return item


def _message(text, sender=ALICE, chat_id=GROUP, message_id=10, reply_to=None, title="Покрас"):
    chat = {"id": chat_id, "type": "supergroup", "title": title}
    message = {"message_id": message_id, "chat": chat, "from": sender, "text": text}
    if reply_to is not None:
        message["reply_to_message"] = reply_to
    return message


class BanterDispatchTests(AsyncTestCase):
    def setUp(self):
        self.clock = Clock()
        self.api = FakeApi()
        self.cfg = SimpleNamespace(
            listener_allowed_chats=["Покрас"], stats_enabled=False,
            openai_api_key="k", openai_model="m",
        )
        self.generated = []
        self.fetches = []
        self.history_error = None
        self.reply_error = None
        self.tasks = set()
        for target, name, value in (
            (bot_listener, "_BANTER", banter.BanterState(clock=self.clock)),
            (bot_listener, "fetch_last_messages", self._fetch),
            (banter, "generate_reply", self._generate),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _fetch(self, client, entry, tz, limit):
        self.fetches.append((entry, limit))
        if self.history_error:
            raise self.history_error
        return []

    def _generate(self, api_key, model, lines, sender_name, message, bot_message=None):
        self.generated.append({"sender": sender_name, "message": message, "bot_message": bot_message})
        if self.reply_error:
            raise self.reply_error
        return f"ответ {len(self.generated)}"

    async def _dispatch(self, message):
        await bot_listener._dispatch_update(
            {"message": message}, self.api, object(), self.cfg, None, "TestBot", BOT_ID, set(),
            asyncio.Queue(), self.tasks, "Покрас", {}, {}, {}, {}, log=lambda *_: None,
        )
        await asyncio.gather(*list(self.tasks))

    async def test_a_mention_gets_one_reply_built_from_the_last_messages(self):
        await self._dispatch(_message("бот, скажи что-нибудь"))
        self.assertEqual(self.fetches, [("Покрас", banter.CONTEXT_MESSAGE_COUNT)])
        self.assertEqual(self.generated, [{"sender": "Алиса", "message": "бот, скажи что-нибудь", "bot_message": None}])
        self.assertEqual(self.api.sent, [{"chat_id": GROUP, "text": "ответ 1", "reply_to": 10, "message_id": 900}])

    async def test_one_reply_to_it_is_answered_then_silence(self):
        await self._dispatch(_message("@TestBot ты где", message_id=10))
        bot_line = {"message_id": 900, "from": {"id": BOT_ID, "is_bot": True}, "text": "ответ 1"}
        await self._dispatch(_message("сам такой", sender=BORIS, message_id=11, reply_to=bot_line))
        self.assertEqual(self.generated[1], {"sender": "Борис", "message": "сам такой", "bot_message": "ответ 1"})
        self.assertEqual(self.api.sent[1]["reply_to"], 11)
        # A second reply to the same line, a reply to the follow-up, and a fresh mention:
        await self._dispatch(_message("и ещё", message_id=12, reply_to=bot_line))
        follow_line = {"message_id": 901, "from": {"id": BOT_ID, "is_bot": True}, "text": "ответ 2"}
        await self._dispatch(_message("бот, ну ответь", message_id=13, reply_to=follow_line))
        await self._dispatch(_message("бот?", message_id=14))
        self.assertEqual(len(self.api.sent), 2)
        self.assertEqual(len(self.generated), 2)
        # The cooldown runs out and the next mention is answered again.
        self.clock.now += banter.COOLDOWN_SECONDS
        await self._dispatch(_message("бот, проснись", message_id=15))
        self.assertEqual(len(self.api.sent), 3)

    async def test_two_quick_mentions_are_answered_once(self):
        stalled = threading.Event()
        release = threading.Event()

        def slow(*args, **kwargs):
            stalled.set()
            release.wait(5)
            return "ну ладно"

        with patch.object(banter, "generate_reply", slow):
            await bot_listener._dispatch_update(
                {"message": _message("бот!", message_id=10)}, self.api, object(), self.cfg, None,
                "TestBot", BOT_ID, set(), asyncio.Queue(), self.tasks, "Покрас", {}, {}, {}, {},
                log=lambda *_: None,
            )
            # The dispatcher returned while the reply is still being written: a slow model
            # does not hold up the next update.
            await asyncio.to_thread(stalled.wait, 5)
            self.assertTrue(stalled.is_set())
            self.assertEqual(self.api.sent, [])
            await bot_listener._dispatch_update(
                {"message": _message("бот!!", message_id=11)}, self.api, object(), self.cfg, None,
                "TestBot", BOT_ID, set(), asyncio.Queue(), set(), "Покрас", {}, {}, {}, {},
                log=lambda *_: None,
            )
            release.set()
            await asyncio.gather(*list(self.tasks))
        self.assertEqual([m["reply_to"] for m in self.api.sent], [10])

    async def test_ignored_messages(self):
        await self._dispatch(_message("ну и работа"))
        await self._dispatch(_message("бот", chat_id=OTHER_GROUP, title="Чужой чат"))
        await self._dispatch(_message("бот", sender={"id": 7, "is_bot": True, "first_name": "Другой"}))
        forwarded = _message("бот")
        forwarded["forward_origin"] = {"type": "user"}
        await self._dispatch(forwarded)
        await self._dispatch(_message("/unknowncommand бот"))
        # A reply to some other bot message that does not mention it.
        stat_line = {"message_id": 500, "from": {"id": BOT_ID, "is_bot": True}, "text": "Статистика"}
        await self._dispatch(_message("спасибо", reply_to=stat_line))
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.generated, [])

    async def test_history_failure_still_answers(self):
        self.history_error = RuntimeError("telethon is down")
        await self._dispatch(_message("бот"))
        self.assertEqual(len(self.api.sent), 1)

    async def test_failed_reply_lets_a_later_mention_try_again(self):
        self.reply_error = ChatSummaryError("openai is down")
        await self._dispatch(_message("бот", message_id=10))
        self.assertEqual(self.api.sent, [])
        self.reply_error = None
        await self._dispatch(_message("бот", message_id=11))
        self.assertEqual(self.api.sent, [])  # too soon
        self.clock.now += banter.FAILURE_RETRY_SECONDS
        await self._dispatch(_message("бот", message_id=12))
        self.assertEqual([m["reply_to"] for m in self.api.sent], [12])


if __name__ == "__main__":
    unittest.main()
