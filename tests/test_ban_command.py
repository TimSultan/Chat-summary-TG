"""/banuser and /unbanuser: the owner's ban -- one confirmation before it lands, except in
reply to the person's own message in the group, which bans at once and tells the chat.
/mutebot and /unmutebot: the same targets, no confirmation, and a mute instead of a ban."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot_listener
import stats

OWNER = {"id": 1, "username": "Sultan_Kembayev", "first_name": "Султан"}
STRANGER = {"id": 2, "username": "someone", "first_name": "Кто-то"}
ADMIN = {"id": 3, "username": "chat_admin", "first_name": "Админ"}
DM = 1
MAIN_CHAT = -1001234567890
GROUP = -1009876543210
TARGET_ID = 555


class FakeApi:
    def __init__(self, member=None, ban_error=None, restrict_error=None, delete_error=None, admins=None):
        self.sent, self.edits, self.answered = [], [], []
        # chat id -> the user ids getChatAdministrators names there
        self.admins = admins or {}
        self.banned, self.unbanned, self.deleted = [], [], []
        self.restricted = []
        self.restrict_error = restrict_error
        self.delete_error = delete_error
        self.member = member if member is not None else {
            "status": "member", "user": {"id": TARGET_ID, "first_name": "Павел", "username": "Alecsiel"},
        }
        self.ban_error = ban_error

    async def send_message(self, chat_id, text, reply_to_message_id=None, reply_markup=None, parse_mode=None):
        item = {"chat_id": chat_id, "text": text, "reply_markup": reply_markup,
                "reply_to": reply_to_message_id, "message_id": 100 + len(self.sent)}
        self.sent.append(item)
        return item

    async def get_chat_member(self, chat_id, user_id):
        return self.member

    async def get_chat_administrators(self, chat_id):
        return [{"status": "administrator", "user": {"id": i}} for i in self.admins.get(chat_id, ())]

    async def ban_chat_member(self, chat_id, user_id):
        if self.ban_error:
            raise RuntimeError(self.ban_error)
        self.banned.append((chat_id, user_id))

    async def unban_chat_member(self, chat_id, user_id):
        self.unbanned.append((chat_id, user_id))

    async def restrict_chat_member(self, chat_id, user_id, muted):
        if self.restrict_error:
            raise RuntimeError(self.restrict_error)
        self.restricted.append((chat_id, user_id, muted))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def delete_message_or_error(self, chat_id, message_id):
        if self.delete_error:
            return self.delete_error
        self.deleted.append((chat_id, message_id))
        return None

    async def answer_callback_query(self, callback_id, text=None):
        self.answered.append(text)

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None, parse_mode=None):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup})


class FakeRegistry:
    def __init__(self, people=()):
        self._people = list(people)

    def people(self, status=None):
        return self._people


class FakeTelethon:
    """The userbot: get_entity for @usernames, iter_participants for the member search
    (and, with a filter, the banned list)."""

    def __init__(self, entity=None, members=(), banned=(), can_delete=True):
        self.entity = entity
        self.members, self.banned_members = list(members), list(banned)
        self.searches = []
        self.can_delete, self.deleted = can_delete, []

    async def delete_messages(self, chat, message_ids):
        if not self.can_delete:
            return [SimpleNamespace(pts=1, pts_count=0)]
        self.deleted.append((chat, list(message_ids)))
        return [SimpleNamespace(pts=1, pts_count=len(message_ids))]

    async def get_entity(self, username):
        if self.entity is None:
            raise ValueError("No user has that username")
        return self.entity

    def iter_participants(self, chat, search=None, filter=None, limit=None):
        self.searches.append({"chat": chat, "search": search, "filter": filter})
        pool = self.banned_members if filter is not None else self.members

        async def found():
            for member in pool:
                yield member

        return found()


def _member(user_id, first_name, last_name=None, username=None):
    return SimpleNamespace(id=user_id, first_name=first_name, last_name=last_name, username=username,
                           bot=False, deleted=False)


COURTNEY_ID = 777
COURTNEY = _member(COURTNEY_ID, "Courtney", "Hernandez")


def _message(text, sender=OWNER, chat_id=DM, reply_to=None, forward_origin=None):
    message = {"message_id": 7, "from": sender, "text": text,
               "chat": {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"}}
    if reply_to is not None:
        message["reply_to_message"] = {"message_id": 6, "from": reply_to}
        if forward_origin is not None:
            message["reply_to_message"]["forward_origin"] = forward_origin
    return message


class ChatFixture:
    """The userbot, the people who started the bot and the stats, all stubbed: shared by
    the ban and the mute tests."""

    def setUp(self):
        async def resolve(*args, **kwargs):
            return MAIN_CHAT

        async def resolve_chat(client, chat_ref):
            return chat_ref

        for patcher in (
            patch.object(bot_listener, "_resolve_chat_id", resolve),
            patch.object(bot_listener, "resolve_chat", resolve_chat),
            patch.object(bot_listener.bot_users, "registry", lambda: FakeRegistry()),
            patch.object(stats, "aggregate_all_time", lambda entry: {}),
            patch.dict(bot_listener._ban_joke_times, clear=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class BanCommandTests(ChatFixture, unittest.TestCase):
    def _command(self, text, api=None, telethon=None, **message):
        api = api or FakeApi()
        asyncio.run(bot_listener.handle_ban_command(
            api, telethon, _message(text, **message), text, "Chat", {},
            unban=text.startswith(bot_listener.UNBAN_COMMAND), log=lambda *_: None,
        ))
        return api

    def _tap(self, api, button, sender=OWNER):
        question = api.sent[-1]
        asyncio.run(bot_listener.handle_ban_callback(api, {
            "id": "cb", "from": sender, "data": button["callback_data"],
            "message": {"message_id": question["message_id"], "chat": {"id": question["chat_id"]},
                        "text": question["text"]},
        }, log=lambda *_: None))

    def _buttons(self, api):
        return [b for row in (api.sent[-1]["reply_markup"] or {}).get("inline_keyboard", []) for b in row]

    def test_the_owner_is_asked_first_and_nothing_is_banned_yet(self):
        telethon = FakeTelethon(SimpleNamespace(id=TARGET_ID, first_name="Павел", last_name=None, username="Alecsiel"))
        api = self._command("/banuser @Alecsiel", telethon=telethon)
        self.assertEqual(api.banned, [])
        self.assertIn("Забанить Павел (@Alecsiel) в основном чате?", api.sent[-1]["text"])
        self.assertEqual([b["text"] for b in self._buttons(api)], ["🚫 Да, забанить", "Отмена"])

    def test_confirming_bans_in_the_main_chat_and_tells_that_chat(self):
        telethon = FakeTelethon(SimpleNamespace(id=TARGET_ID, first_name="Павел", last_name=None, username="Alecsiel"))
        api = self._command("/banuser @Alecsiel", telethon=telethon)
        self._tap(api, self._buttons(api)[0])
        self.assertEqual(api.banned, [(MAIN_CHAT, TARGET_ID)])
        announcement = api.sent[-1]
        self.assertEqual((announcement["chat_id"], announcement["text"]), (MAIN_CHAT, "🚫 Бан: Павел (@Alecsiel)"))
        self.assertIsNone(announcement["reply_markup"])
        self.assertIn("🚫 Бан: Павел (@Alecsiel) в основном чате. Написал об этом в чате.", api.edits[-1]["text"])
        self.assertIn(f"/unbanuser {TARGET_ID}", api.edits[-1]["text"])
        self.assertIsNone(api.edits[-1]["reply_markup"])

    def test_cancelling_bans_nobody(self):
        api = self._command(f"/banuser {TARGET_ID}")
        self._tap(api, self._buttons(api)[1])
        self.assertEqual(api.banned, [])
        self.assertIn("отменён", api.edits[-1]["text"])

    def test_somebody_else_pressing_the_button_bans_nobody(self):
        api = self._command(f"/banuser {TARGET_ID}")
        self._tap(api, self._buttons(api)[0], sender=STRANGER)
        self.assertEqual(api.banned, [])
        self.assertIn("только для администраторов", api.answered[-1])

    def test_anybody_else_typing_it_in_a_group_gets_a_joke_and_bans_nobody(self):
        api = self._command("/banuser @Alecsiel", sender=STRANGER, chat_id=GROUP)
        self.assertEqual((api.banned, api.deleted), ([], []))
        self.assertEqual(len(api.sent), 1)
        jokes = [j.format(target="@Alecsiel", actor="Кто-то") for j in bot_listener.BAN_JOKES]
        self.assertIn(api.sent[0]["text"], jokes)
        self.assertEqual((api.sent[0]["chat_id"], api.sent[0]["reply_to"]), (GROUP, 7))

    def test_anybody_elses_joke_in_reply_names_the_person_replied_to(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney", "last_name": "Hernandez"}
        with patch.object(bot_listener.random, "choice", lambda jokes: jokes[0]):
            api = self._command("/banuser", sender=STRANGER, chat_id=GROUP, reply_to=target)
        self.assertEqual(api.sent[-1]["text"], "🚫 Courtney Hernandez забанен(а) на 0 секунд. Срок истёк. С возвращением!")
        self.assertEqual(api.banned, [])

    def test_anybody_elses_second_joke_within_the_cooldown_is_ignored(self):
        api = FakeApi()
        self._command("/banuser @Alecsiel", api=api, sender=STRANGER, chat_id=GROUP)
        self._command("/banuser @Alecsiel", api=api, sender=STRANGER, chat_id=GROUP)
        self.assertEqual(len(api.sent), 1)

    def test_anybody_else_with_no_target_or_unbanning_in_a_group_gets_silence(self):
        self.assertEqual(self._command("/banuser", sender=STRANGER, chat_id=GROUP).sent, [])
        self.assertEqual(self._command("/unbanuser @Alecsiel", sender=STRANGER, chat_id=GROUP).sent, [])

    def test_anybody_else_typing_it_in_the_dm_is_told_no(self):
        api = self._command("/banuser @Alecsiel", sender=STRANGER, chat_id=2)
        self.assertIn("только для администраторов", api.sent[-1]["text"])

    def test_in_reply_in_a_group_it_bans_at_once_deletes_the_command_and_tells_the_chat(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney", "last_name": "Hernandez"}
        api = FakeApi(member={"status": "member", "user": target})
        self._command("/banuser", api=api, chat_id=GROUP, reply_to=target)
        self.assertEqual(api.banned, [(GROUP, COURTNEY_ID)])
        self.assertEqual(api.deleted, [(GROUP, 7)])
        self.assertEqual(len(api.sent), 1)
        self.assertEqual((api.sent[0]["chat_id"], api.sent[0]["text"]), (GROUP, "🚫 Бан: Courtney Hernandez"))
        self.assertIsNone(api.sent[0]["reply_markup"])

    def test_in_reply_in_a_group_to_a_forwarded_post_it_bans_the_poster(self):
        spammer = {"id": COURTNEY_ID, "first_name": "Courtney", "last_name": "Hernandez"}
        api = FakeApi(member={"status": "member", "user": spammer})
        self._command("/banuser", api=api, chat_id=GROUP, reply_to=spammer,
                      forward_origin={"type": "user", "sender_user": {"id": 999, "first_name": "Чужой"}})
        self.assertEqual(api.banned, [(GROUP, COURTNEY_ID)])
        self.assertEqual(api.deleted, [(GROUP, 7)])

    def test_in_reply_in_a_group_an_administrator_is_answered_and_the_command_stays(self):
        target = {"id": TARGET_ID, "first_name": "Админ"}
        api = FakeApi(member={"status": "administrator", "user": target})
        self._command("/banuser", api=api, chat_id=GROUP, reply_to=target)
        self.assertEqual((api.banned, api.deleted), ([], []))
        self.assertIn("администратор", api.sent[-1]["text"])
        self.assertEqual(api.sent[-1]["reply_to"], 7)

    def test_in_reply_in_a_group_a_refused_ban_is_answered_and_the_command_stays(self):
        target = {"id": TARGET_ID, "first_name": "Павел"}
        api = FakeApi(ban_error="not enough rights to restrict/unrestrict chat member")
        self._command("/banuser", api=api, chat_id=GROUP, reply_to=target)
        self.assertEqual(api.deleted, [])
        self.assertIn("Не получилось забанить: not enough rights", api.sent[-1]["text"])

    def test_in_reply_in_the_dm_to_a_forward_it_targets_the_forwards_author_not_the_owner(self):
        courtney = {"id": COURTNEY_ID, "first_name": "Courtney", "last_name": "Hernandez"}
        api = FakeApi(member={"status": "member", "user": courtney})
        self._command("/banuser", api=api, reply_to=OWNER,
                      forward_origin={"type": "user", "sender_user": courtney})
        self.assertEqual(api.banned, [])
        self.assertIn(f"Забанить Courtney Hernandez (id {COURTNEY_ID}) в основном чате?", api.sent[-1]["text"])
        self._tap(api, self._buttons(api)[0])
        self.assertEqual(api.banned, [(MAIN_CHAT, COURTNEY_ID)])

    def test_in_reply_in_the_dm_to_a_hidden_forward_it_searches_by_the_name(self):
        telethon = FakeTelethon(members=[COURTNEY])
        api = self._command("/banuser", telethon=telethon, reply_to=OWNER,
                            forward_origin={"type": "hidden_user", "sender_user_name": "Courtney Hernandez"})
        self.assertEqual(telethon.searches[-1]["search"], "Courtney Hernandez")
        self._tap(api, self._buttons(api)[0])
        self.assertEqual(api.banned, [(MAIN_CHAT, COURTNEY_ID)])

    def test_a_name_finds_a_member_with_no_username_in_the_main_chat(self):
        telethon = FakeTelethon(members=[COURTNEY])
        api = FakeApi(member={"status": "member",
                              "user": {"id": COURTNEY_ID, "first_name": "Courtney", "last_name": "Hernandez"}})
        self._command("/banuser Courtney Hernandez", api=api, telethon=telethon)
        self.assertEqual(telethon.searches, [{"chat": "Chat", "search": "Courtney Hernandez", "filter": None}])
        self.assertEqual(api.banned, [])
        self.assertIn(f"Забанить Courtney Hernandez (id {COURTNEY_ID}) в основном чате?", api.sent[-1]["text"])
        self._tap(api, self._buttons(api)[0])
        self.assertEqual(api.banned, [(MAIN_CHAT, COURTNEY_ID)])
        self.assertEqual((api.sent[-1]["chat_id"], api.sent[-1]["text"]), (MAIN_CHAT, "🚫 Бан: Courtney Hernandez"))

    def test_a_name_several_people_share_lists_them_and_the_pick_asks_before_banning(self):
        other = _member(778, "Courtney", "Hernandez", username="real_courtney")
        api = self._command("/banuser Courtney Hernandez", telethon=FakeTelethon(members=[COURTNEY, other]))
        self.assertIn("нашлось несколько", api.sent[-1]["text"])
        self.assertEqual([b["text"] for b in self._buttons(api)], [
            f"Courtney Hernandez · без ника · id {COURTNEY_ID}",
            "Courtney Hernandez · @real_courtney",
            "Отмена",
        ])
        self._tap(api, self._buttons(api)[0])
        self.assertEqual(api.banned, [])
        question = api.edits[-1]
        self.assertIn("Забанить", question["text"])
        self.assertEqual([b["text"] for row in question["reply_markup"]["inline_keyboard"] for b in row],
                         ["🚫 Да, забанить", "Отмена"])
        api.sent[-1]["text"] = question["text"]
        self._tap(api, question["reply_markup"]["inline_keyboard"][0][0])
        self.assertEqual(api.banned, [(MAIN_CHAT, COURTNEY_ID)])

    def test_one_word_is_tried_both_as_a_username_and_as_a_name(self):
        holder = SimpleNamespace(id=TARGET_ID, first_name="Павел", last_name=None, username="Courtney")
        api = self._command("/banuser Courtney", telethon=FakeTelethon(holder, members=[COURTNEY]))
        self.assertEqual(len(self._buttons(api)), 3)  # @Courtney's holder, the member, "Отмена"
        self.assertEqual(api.banned, [])

    def test_a_name_nobody_has_is_said_plainly(self):
        api = self._command("/banuser Никто Никтович", telethon=FakeTelethon())
        self.assertIn("Не нашёл «Никто Никтович» в основном чате", api.sent[-1]["text"])
        self.assertIsNone(api.sent[-1]["reply_markup"])

    def test_unban_by_name_looks_among_the_banned(self):
        telethon = FakeTelethon(banned=[COURTNEY])
        api = FakeApi(member={"status": "kicked", "user": {"id": COURTNEY_ID, "first_name": "Courtney"}})
        self._command("/unbanuser Courtney Hernandez", api=api, telethon=telethon)
        self.assertIsNotNone(telethon.searches[-1]["filter"])
        self.assertEqual(api.unbanned, [(MAIN_CHAT, COURTNEY_ID)])

    def test_a_username_is_found_among_the_people_who_started_the_bot(self):
        person = bot_listener.bot_users.Person(
            user_id=str(TARGET_ID), name="Павел", username="Alecsiel", status="active", changed_at="", seen="",
        )
        with patch.object(bot_listener.bot_users, "registry", lambda: FakeRegistry([person])):
            api = self._command("/banuser alecsiel")
        self._tap(api, self._buttons(api)[0])
        self.assertEqual(api.banned, [(MAIN_CHAT, TARGET_ID)])

    def test_a_username_is_found_in_the_chats_stats(self):
        users = {"9": stats.UserStats(user_id=str(TARGET_ID), username="Alecsiel", display_name="Павел")}
        with patch.object(stats, "aggregate_all_time", lambda entry: users):
            api = self._command("/banuser @Alecsiel")
        self.assertTrue(self._buttons(api))

    def test_an_unknown_username_is_said_plainly(self):
        api = self._command("/banuser @nobody_here")
        self.assertIn("Не нашёл @nobody_here", api.sent[-1]["text"])
        self.assertIsNone(api.sent[-1]["reply_markup"])

    def test_a_username_now_held_by_somebody_else_is_flagged(self):
        users = {"9": stats.UserStats(user_id=str(TARGET_ID), username="old_nick", display_name="Павел")}
        with patch.object(stats, "aggregate_all_time", lambda entry: users):
            api = self._command("/banuser @old_nick")
        self.assertIn("⚠️ Сейчас у этого человека ник @Alecsiel, не @old_nick", api.sent[-1]["text"])

    def test_an_administrator_cannot_be_banned(self):
        api = FakeApi(member={"status": "administrator", "user": {"id": TARGET_ID, "first_name": "Админ"}})
        self._command(f"/banuser {TARGET_ID}", api=api)
        self.assertIn("администратор", api.sent[-1]["text"])
        self.assertIsNone(api.sent[-1]["reply_markup"])

    def test_somebody_already_banned_is_not_asked_about_again(self):
        api = FakeApi(member={"status": "kicked", "user": {"id": TARGET_ID, "first_name": "Павел"}})
        self._command(f"/banuser {TARGET_ID}", api=api)
        self.assertIn("уже в бане", api.sent[-1]["text"])

    def test_a_ban_telegram_refuses_is_reported(self):
        api = self._command(f"/banuser {TARGET_ID}", api=FakeApi(ban_error="not enough rights to restrict/unrestrict chat member"))
        self._tap(api, self._buttons(api)[0])
        self.assertIn("Не получилось забанить: not enough rights", api.edits[-1]["text"])

    def test_no_target_at_all_explains_how(self):
        api = self._command("/banuser")
        self.assertIn("Как пользоваться", api.sent[-1]["text"])

    def test_unban_lifts_it_without_asking(self):
        api = FakeApi(member={"status": "kicked", "user": {"id": TARGET_ID, "first_name": "Павел"}})
        self._command(f"/unbanuser {TARGET_ID}", api=api)
        self.assertEqual(api.unbanned, [(MAIN_CHAT, TARGET_ID)])
        self.assertIn("Бан снят", api.sent[-1]["text"])


class BanDispatchTests(unittest.TestCase):
    def _dispatch(self, update):
        calls = []

        async def command(*args, **kwargs):
            calls.append(("command", kwargs.get("unban")))

        async def callback(*args, **kwargs):
            calls.append(("callback", None))

        cfg = SimpleNamespace(listener_allowed_chats=[], stats_enabled=False)

        async def go():
            with patch.object(bot_listener, "handle_ban_command", command), \
                    patch.object(bot_listener, "handle_ban_callback", callback):
                await bot_listener._dispatch_update(
                    update, FakeApi(), None, cfg, None, "testbot", 1, set(), asyncio.Queue(),
                    set(), "chat", {}, {}, {}, {}, log=lambda *_: None,
                )

        asyncio.run(go())
        return calls

    def test_both_commands_and_the_button_reach_their_handlers(self):
        self.assertEqual(self._dispatch({"message": _message("/banuser @x")}), [("command", False)])
        self.assertEqual(self._dispatch({"message": _message("/unbanuser @x")}), [("command", True)])
        self.assertEqual(self._dispatch({"message": _message("/banuser@testbot", chat_id=GROUP)}), [("command", False)])
        self.assertEqual(self._dispatch({"callback_query": {
            "id": "cb", "from": OWNER, "data": bot_listener._ban_callback_data("ban", MAIN_CHAT, TARGET_ID),
            "message": {"message_id": 1, "chat": {"id": DM, "type": "private"}},
        }}), [("callback", None)])



MUTED = {"status": "restricted", "user": {"id": TARGET_ID, "first_name": "Павел", "username": "Alecsiel"},
         **{name: False for name in bot_listener.SEND_PERMISSIONS}}


class ChatAdminTests(ChatFixture, unittest.TestCase):
    """The chat's administrators may ban and mute as the owner does: in a group, those of
    that group; from the DM, those of the main chat."""

    def _run(self, text, api, mute=False, **message):
        asyncio.run(bot_listener.handle_ban_command(
            api, None, _message(text, sender=ADMIN, **message), text, "Chat", {},
            unban=text.startswith((bot_listener.UNBAN_COMMAND, bot_listener.UNMUTE_COMMAND)),
            mute=mute, log=lambda *_: None,
        ))
        return api

    def test_a_group_admin_mutes_in_reply_like_the_owner(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney"}
        api = FakeApi(member={"status": "member", "user": target}, admins={GROUP: [ADMIN["id"]]})
        self._run("/mutebot", api, mute=True, chat_id=GROUP, reply_to=target)
        self.assertEqual(api.restricted, [(GROUP, COURTNEY_ID, True)])
        self.assertEqual(api.deleted, [(GROUP, 7)])
        self.assertEqual(api.sent[-1]["text"], "Молчать, бот ебаный")

    def test_a_main_chat_admin_mutes_and_unmutes_from_the_dm(self):
        api = self._run(f"/mutebot {TARGET_ID}", FakeApi(admins={MAIN_CHAT: [ADMIN["id"]]}), mute=True, chat_id=ADMIN["id"])
        self.assertEqual(api.restricted, [(MAIN_CHAT, TARGET_ID, True)])
        api = self._run(f"/unmutebot {TARGET_ID}", FakeApi(member=MUTED, admins={MAIN_CHAT: [ADMIN["id"]]}),
                        mute=True, chat_id=ADMIN["id"])
        self.assertEqual(api.restricted, [(MAIN_CHAT, TARGET_ID, False)])

    def test_a_group_admin_bans_in_reply_at_once(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney"}
        api = FakeApi(member={"status": "member", "user": target}, admins={GROUP: [ADMIN["id"]]})
        self._run("/banuser", api, chat_id=GROUP, reply_to=target)
        self.assertEqual(api.banned, [(GROUP, COURTNEY_ID)])

    def test_a_main_chat_admin_is_asked_and_their_own_tap_bans(self):
        api = self._run(f"/banuser {TARGET_ID}", FakeApi(admins={MAIN_CHAT: [ADMIN["id"]]}), chat_id=ADMIN["id"])
        self.assertIn("Забанить", api.sent[-1]["text"])
        question = api.sent[-1]
        ban_button = question["reply_markup"]["inline_keyboard"][0][0]
        asyncio.run(bot_listener.handle_ban_callback(api, {
            "id": "cb", "from": ADMIN, "data": ban_button["callback_data"],
            "message": {"message_id": question["message_id"], "chat": {"id": question["chat_id"]},
                        "text": question["text"]},
        }, log=lambda *_: None))
        self.assertEqual(api.banned, [(MAIN_CHAT, TARGET_ID)])

    def test_an_admin_of_another_chat_is_still_nobody_here(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney"}
        api = FakeApi(member={"status": "member", "user": target}, admins={MAIN_CHAT: [ADMIN["id"]]})
        self._run("/mutebot", api, mute=True, chat_id=GROUP, reply_to=target)
        self.assertEqual((api.restricted, api.deleted, api.sent), ([], [], []))
        api = self._run(f"/mutebot {TARGET_ID}", FakeApi(admins={GROUP: [ADMIN["id"]]}), mute=True, chat_id=ADMIN["id"])
        self.assertEqual(api.restricted, [])
        self.assertIn("только для администраторов", api.sent[-1]["text"])


class MuteCommandTests(ChatFixture, unittest.TestCase):
    def _command(self, text, api=None, telethon=None, **message):
        api = api or FakeApi()
        asyncio.run(bot_listener.handle_ban_command(
            api, telethon, _message(text, **message), text, "Chat", {},
            unban=text.startswith(bot_listener.UNMUTE_COMMAND), mute=True, log=lambda *_: None,
        ))
        return api

    def test_in_reply_in_a_group_it_mutes_deletes_the_command_and_answers_their_message(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney", "last_name": "Hernandez"}
        api = FakeApi(member={"status": "member", "user": target})
        self._command("/mutebot", api=api, chat_id=GROUP, reply_to=target)
        self.assertEqual(api.restricted, [(GROUP, COURTNEY_ID, True)])
        self.assertEqual((api.banned, api.deleted), ([], [(GROUP, 7)]))
        # Under the muted person's own message (6), not the deleted command (7).
        self.assertEqual([(m["chat_id"], m["text"], m["reply_to"]) for m in api.sent],
                         [(GROUP, "Молчать, бот ебаный", 6)])

    def test_in_reply_in_a_group_unmute_lifts_it_the_same_way(self):
        target = {"id": TARGET_ID, "first_name": "Павел", "username": "Alecsiel"}
        api = FakeApi(member=MUTED)
        self._command("/unmutebot", api=api, chat_id=GROUP, reply_to=target)
        self.assertEqual(api.restricted, [(GROUP, TARGET_ID, False)])
        self.assertEqual(api.deleted, [(GROUP, 7)])
        self.assertEqual((api.sent[-1]["text"], api.sent[-1]["reply_to"]), ("🔊 Мут снят: Павел (@Alecsiel)", 6))

    def test_by_username_in_the_dm_it_mutes_in_the_main_chat_without_asking(self):
        telethon = FakeTelethon(SimpleNamespace(id=TARGET_ID, first_name="Павел", last_name=None, username="Alecsiel"))
        api = self._command("/mutebot @Alecsiel", telethon=telethon)
        self.assertEqual(api.restricted, [(MAIN_CHAT, TARGET_ID, True)])
        self.assertEqual((api.sent[0]["chat_id"], api.sent[0]["text"]),
                         (MAIN_CHAT, "Павел (@Alecsiel), молчать, бот ебаный"))
        answer = api.sent[-1]
        self.assertEqual(answer["chat_id"], DM)
        self.assertIn("🔇 Мут: Павел (@Alecsiel) в основном чате", answer["text"])
        self.assertIn(f"/unmutebot {TARGET_ID}", answer["text"])
        self.assertIn("Написал об этом в чате", answer["text"])
        self.assertIsNone(answer["reply_markup"])

    def test_by_id_in_a_group_the_command_goes_and_the_chat_gets_one_line_without_the_id(self):
        api = self._command(f"/mutebot {TARGET_ID}", chat_id=GROUP)
        self.assertEqual(api.restricted, [(GROUP, TARGET_ID, True)])
        self.assertEqual(api.deleted, [(GROUP, 7)])
        self.assertEqual([(m["chat_id"], m["text"]) for m in api.sent],
                         [(GROUP, "Павел (@Alecsiel), молчать, бот ебаный")])

    def test_by_username_in_a_group_the_command_goes_and_no_id_is_written(self):
        telethon = FakeTelethon(SimpleNamespace(id=TARGET_ID, first_name="Павел", last_name=None, username="Alecsiel"))
        api = self._command("/mutebot @Alecsiel", telethon=telethon, chat_id=GROUP)
        self.assertEqual(api.restricted, [(GROUP, TARGET_ID, True)])
        self.assertEqual(api.deleted, [(GROUP, 7)])
        self.assertEqual(len(api.sent), 1)
        self.assertNotIn(str(TARGET_ID), api.sent[0]["text"])

    def test_somebody_with_no_name_known_gets_the_bare_phrase_never_their_id(self):
        api = FakeApi(member={"status": "member", "user": {"id": TARGET_ID}})
        self._command(f"/mutebot {TARGET_ID}", api=api, chat_id=GROUP)
        self.assertEqual(api.sent[-1]["text"], "Молчать, бот ебаный")

    def test_in_a_group_nothing_written_carries_the_id_even_when_nothing_changed(self):
        for member in (MUTED, {"status": "member", "user": {"id": TARGET_ID}}):
            for text in (f"/mutebot {TARGET_ID}", f"/unmutebot {TARGET_ID}"):
                api = self._command(text, api=FakeApi(member=member), chat_id=GROUP)
                self.assertEqual(api.deleted, [(GROUP, 7)])
                self.assertTrue(all(str(TARGET_ID) not in m["text"] for m in api.sent), api.sent)

    def test_anybody_else_gets_silence_in_a_group_and_a_no_in_the_dm(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney"}
        for text in ("/mutebot @Alecsiel", f"/unmutebot {TARGET_ID}"):
            api = self._command(text, sender=STRANGER, chat_id=GROUP, reply_to=target)
            self.assertEqual((api.sent, api.restricted, api.deleted), ([], [], []))
        api = self._command("/mutebot @Alecsiel", sender=STRANGER, chat_id=2)
        self.assertEqual(api.restricted, [])
        self.assertIn("только для администраторов", api.sent[-1]["text"])

    def test_when_the_bot_may_not_delete_the_userbot_deletes_the_command(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney"}
        api = FakeApi(member={"status": "member", "user": target}, delete_error="message can't be deleted")
        telethon = FakeTelethon()
        self._command("/mutebot", api=api, telethon=telethon, chat_id=GROUP, reply_to=target)
        self.assertEqual(telethon.deleted, [(str(GROUP), [7])])
        self.assertEqual(api.restricted, [(GROUP, COURTNEY_ID, True)])
        self.assertEqual([(m["chat_id"], m["text"]) for m in api.sent], [(GROUP, "Молчать, бот ебаный")])

    def test_when_nobody_can_delete_it_the_owner_is_told_why_in_the_dm_not_the_chat(self):
        target = {"id": COURTNEY_ID, "first_name": "Courtney"}
        api = FakeApi(member={"status": "member", "user": target}, delete_error="message can't be deleted")
        self._command("/mutebot", api=api, telethon=FakeTelethon(can_delete=False), chat_id=GROUP, reply_to=target)
        self.assertEqual(api.restricted, [(GROUP, COURTNEY_ID, True)])
        dm = [m for m in api.sent if m["chat_id"] == OWNER["id"]]
        self.assertEqual(len(dm), 1)
        self.assertIn("message can't be deleted", dm[0]["text"])
        self.assertIn("Удаление сообщений", dm[0]["text"])
        self.assertEqual([m["text"] for m in api.sent if m["chat_id"] == GROUP], ["Молчать, бот ебаный"])

    def test_an_administrator_is_not_muted_and_the_chat_is_told_why(self):
        target = {"id": TARGET_ID, "first_name": "Админ"}
        api = FakeApi(member={"status": "administrator", "user": target})
        self._command("/mutebot", api=api, chat_id=GROUP, reply_to=target)
        self.assertEqual((api.restricted, api.deleted), ([], [(GROUP, 7)]))
        self.assertIn("администратора бот замутить не может", api.sent[-1]["text"])

    def test_somebody_already_muted_is_not_muted_again(self):
        api = self._command(f"/mutebot {TARGET_ID}", api=FakeApi(member=MUTED))
        self.assertEqual(api.restricted, [])
        self.assertIn("уже в муте", api.sent[-1]["text"])

    def test_restricted_but_still_able_to_write_is_muted(self):
        partly = {**MUTED, "can_send_messages": True}
        api = self._command(f"/mutebot {TARGET_ID}", api=FakeApi(member=partly))
        self.assertEqual(api.restricted, [(MAIN_CHAT, TARGET_ID, True)])

    def test_unmuting_somebody_not_muted_changes_nothing(self):
        api = self._command(f"/unmutebot {TARGET_ID}")
        self.assertEqual(api.restricted, [])
        self.assertIn("не в муте", api.sent[-1]["text"])

    def test_unmute_by_id_in_the_dm_lifts_it_in_the_main_chat(self):
        api = self._command(f"/unmutebot {TARGET_ID}", api=FakeApi(member=MUTED))
        self.assertEqual(api.restricted, [(MAIN_CHAT, TARGET_ID, False)])
        self.assertIn("🔊 Мут снят: Павел (@Alecsiel) в основном чате", api.sent[-1]["text"])

    def test_a_mute_telegram_refuses_is_reported(self):
        api = self._command(f"/mutebot {TARGET_ID}", api=FakeApi(restrict_error="not enough rights"))
        self.assertIn("Не получилось замутить: not enough rights", api.sent[-1]["text"])

    def test_a_name_that_fits_several_people_is_listed_by_id(self):
        other = _member(888, "Courtney", "Love")
        api = self._command("/mutebot Courtney", telethon=FakeTelethon(members=[COURTNEY, other]))
        self.assertEqual(api.restricted, [])
        self.assertIn(f"/mutebot {COURTNEY_ID}", api.sent[-1]["text"])
        self.assertIn("/mutebot 888", api.sent[-1]["text"])
        self.assertIsNone(api.sent[-1]["reply_markup"])

    def test_in_a_group_a_name_that_fits_several_people_lists_no_ids(self):
        other = _member(888, "Courtney", "Love")
        api = self._command("/mutebot Courtney", telethon=FakeTelethon(members=[COURTNEY, other]), chat_id=GROUP)
        self.assertEqual(api.restricted, [])
        self.assertNotIn(str(COURTNEY_ID), api.sent[-1]["text"])
        self.assertNotIn("888", api.sent[-1]["text"])
        self.assertIn("ответом на сообщение", api.sent[-1]["text"])

    def test_no_target_at_all_explains_how(self):
        self.assertIn("/mutebot @username", self._command("/mutebot").sent[-1]["text"])


class MuteDispatchTests(unittest.TestCase):
    def _dispatch(self, message):
        calls = []

        async def command(*args, **kwargs):
            calls.append((kwargs.get("unban"), kwargs.get("mute")))

        cfg = SimpleNamespace(listener_allowed_chats=[], stats_enabled=False)

        async def go():
            with patch.object(bot_listener, "handle_ban_command", command):
                await bot_listener._dispatch_update(
                    {"message": message}, FakeApi(), None, cfg, None, "testbot", 1, set(), asyncio.Queue(),
                    set(), "chat", {}, {}, {}, {}, log=lambda *_: None,
                )

        asyncio.run(go())
        return calls

    def test_both_commands_reach_the_handler_as_a_mute(self):
        self.assertEqual(self._dispatch(_message("/mutebot @x")), [(False, True)])
        self.assertEqual(self._dispatch(_message("/unmutebot @x")), [(True, True)])
        self.assertEqual(self._dispatch(_message("/mutebot@testbot", chat_id=GROUP, reply_to=OWNER)), [(False, True)])
        self.assertEqual(self._dispatch(_message("/banuser @x")), [(False, None)])


class RestrictPayloadTests(unittest.TestCase):
    def _payload(self, muted):
        import bot_api

        api = bot_api.TelegramBotAPI("token", session=None)
        calls = []

        async def call(method, **params):
            calls.append((method, params))

        api._call = call
        asyncio.run(api.restrict_chat_member(GROUP, TARGET_ID, muted=muted))
        self.assertEqual(calls[0][0], "restrictChatMember")
        return calls[0][1]

    def test_a_mute_takes_every_send_right_and_leaves_the_rest_to_the_chat(self):
        params = self._payload(muted=True)
        permissions = params["permissions"]
        self.assertEqual((params["chat_id"], params["user_id"]), (GROUP, TARGET_ID))
        self.assertTrue(params["use_independent_chat_permissions"])
        self.assertFalse(any(permissions[name] for name in bot_listener.SEND_PERMISSIONS))
        self.assertTrue(permissions["can_invite_users"])
        self.assertNotIn("until_date", params)

    def test_an_unmute_passes_every_right_as_true(self):
        self.assertTrue(all(self._payload(muted=False)["permissions"].values()))


if __name__ == "__main__":
    unittest.main()
