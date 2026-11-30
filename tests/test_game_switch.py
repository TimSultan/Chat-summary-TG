"""GAME_ENABLED=0 -- the pet game closed, quests still running.

The switch exists for one measured reason: `pets_web` builds the whole Mini App as
module-level strings and costs about 17 MB of the process's ~91 MB. Not importing it is
the entire saving, so the first thing pinned here is that the flag really does skip that
import -- in a fresh interpreter, because a module cannot be un-imported and an in-process
assertion would prove nothing.

The rest is the promise that came with it: closing the game must not close the quest
queue. Somebody painted a model and is waiting to hear whether it counted, and that is a
different thing from wanting to fight in an arena.
"""

import inspect
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bot_listener
import pets_ui


# Everything the import tests ask of a fresh interpreter, printed in one go so that each
# GAME_ENABLED setting costs one bot import rather than one per question.
_FACTS = (
    "import json; print(json.dumps({"
    "'pets_web': 'pets_web' in sys.modules,"
    " 'enabled': bot_listener.GAME_ENABLED,"
    " 'open': bot_listener.game_open(),"
    " 'available': bot_listener.game_available(),"
    " 'pets': bot_listener.pets is not None,"
    " 'pets_ui': bot_listener.pets_ui is not None,"
    " 'shop': bot_listener.shop_open(),"
    " 'seabattle_open': bot_listener.seabattle_open(),"
    " 'seabattle_module': 'seabattle' in sys.modules}))"
)


def _start_fresh_process(flag: str | None) -> subprocess.Popen:
    """Import the bot with GAME_ENABLED set to `flag` (or removed, for None) and print
    _FACTS. A fresh interpreter because a module cannot be un-imported."""
    lines = ["import os, sys", "os.environ.pop('SHOP_ENABLED', None)",
             "os.environ.pop('SEABATTLE_ENABLED', None)"]
    if flag is None:
        lines.append("os.environ.pop('GAME_ENABLED', None)")
    else:
        lines.append(f"os.environ['GAME_ENABLED'] = {flag!r}")
    lines += [f"sys.path.insert(0, {str(ROOT)!r})", "import bot_listener", _FACTS]
    return subprocess.Popen(
        [sys.executable, "-c", chr(10).join(lines)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(ROOT),
    )


class ImportTests(unittest.TestCase):
    """The saving itself. Everything else here is about not breaking quests while taking it."""

    @classmethod
    def setUpClass(cls):
        # The three interpreters run side by side: each spends seconds importing the bot,
        # and none of them depends on another.
        started = {flag: _start_fresh_process(flag) for flag in ("0", "1", None)}
        cls.facts = {}
        for flag, process in started.items():
            out, err = process.communicate()
            cls.facts[flag] = (process.returncode, out, err)

    def _facts(self, flag: str | None) -> dict:
        returncode, out, err = self.facts[flag]
        if returncode != 0:
            raise AssertionError(err.strip()[-800:])
        return json.loads(out)

    def test_the_mini_app_is_not_imported_when_the_game_is_off(self):
        self.assertFalse(self._facts("0")["pets_web"])

    def test_it_is_imported_when_the_game_is_on(self):
        self.assertTrue(self._facts("1")["pets_web"])

    def test_the_default_is_on(self):
        """An unset variable leaves the game exactly as it was.

        The default belongs to the deployment, not to the repository -- the same call
        STATS_ENABLED makes. Checked in a fresh process with GAME_ENABLED removed from the
        environment rather than by reading the module's flag, so this passes whatever the
        developer running it has in their own shell.
        """
        facts = self._facts(None)
        self.assertIs(facts["enabled"], True)
        self.assertIs(facts["open"], True)

    def test_one_variable_closes_it(self):
        facts = self._facts("0")
        self.assertIs(facts["enabled"], False)
        self.assertIs(facts["open"], False)

    def test_the_shop_and_sea_battle_close_with_the_game(self):
        """Closed, sea battle is not even imported: a switched-off board costs nothing."""
        closed = self._facts("0")
        self.assertEqual((closed["shop"], closed["seabattle_open"], closed["seabattle_module"]),
                         (False, False, False))
        for flag in ("1", None):
            opened = self._facts(flag)
            self.assertEqual((opened["shop"], opened["seabattle_open"], opened["seabattle_module"]),
                             (True, True, True))

    def test_quests_still_have_the_modules_they_need(self):
        """`quests` imports `pets`, and review draws `pets_ui` screens. Closing the game
        may not take those away -- only the Mini App goes."""
        facts = self._facts("0")
        self.assertEqual(
            (facts["available"], facts["open"], facts["pets"], facts["pets_ui"]),
            (True, False, True, True),
        )

    def test_the_flag_reads_the_spellings_people_actually_use(self):
        for raw, expected in (
            ("0", False), ("false", False), ("off", False), ("no", False), ("", True),
            ("1", True), ("true", True), ("on", True), ("yes", True), ("YES", True),
        ):
            with self.subTest(raw=raw), patch.dict("os.environ", {"GAME_ENABLED": raw}):
                self.assertIs(bot_listener._env_flag("GAME_ENABLED", True), expected)

    def test_an_unset_flag_keeps_the_default(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertTrue(bot_listener._env_flag("GAME_ENABLED", True))
            self.assertFalse(bot_listener._env_flag("GAME_ENABLED", False))


class ClosedGameTests(unittest.TestCase):
    def setUp(self):
        # The flag is read once at import; these pin the behaviour it selects, not the read.
        patcher = patch.object(bot_listener, "GAME_ENABLED", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_closed_game_is_not_a_broken_one(self):
        self.assertTrue(bot_listener.game_available())
        self.assertFalse(bot_listener.game_open())

    def test_players_are_told_it_is_closed_rather_than_being_repaired(self):
        """"чиню" is a promise it comes back today. A closed game makes no such promise."""
        notice = bot_listener._game_down_notice(False)
        self.assertEqual(notice, bot_listener.GAME_CLOSED_NOTICE)
        self.assertNotEqual(notice, bot_listener.GAME_UNAVAILABLE_NOTICE)
        self.assertIn("квест", notice.lower(), "the one thing still working goes unmentioned")
        self.assertIn("GAME_ENABLED", bot_listener._game_down_reason(False))

    def test_a_genuinely_broken_game_still_says_it_is_being_fixed(self):
        with patch.object(bot_listener, "GAME_IMPORT_ERROR", "Traceback: boom"):
            self.assertEqual(
                bot_listener._game_down_notice(False), bot_listener.GAME_UNAVAILABLE_NOTICE,
            )
            self.assertIn("boom", bot_listener._game_down_reason(False))

    def test_the_weekly_vote_is_a_separate_switch(self):
        # arena* is the #итогинедели vote, not the game. Closing one may not close it.
        self.assertTrue(bot_listener.arena_available())
        self.assertEqual(
            bot_listener._game_down_notice(True), bot_listener.ARENA_UNAVAILABLE_NOTICE,
        )

    def test_no_mini_app_link_is_offered(self):
        cfg = type("Cfg", (), {"webapp_public_url": "https://example.com"})()
        with patch.object(bot_listener, "pets_web", None):
            self.assertIsNone(bot_listener._pets_page_url(cfg))

    def test_the_quest_alert_keeps_its_telegram_button_and_drops_the_web_one(self):
        submission = {"id": "s1", "quest_code": "nmm", "author_name": "Аня"}
        _, keyboard = pets_ui.quest_submission_notification_view("42", submission, None)
        buttons = [b for row in keyboard["inline_keyboard"] for b in row]
        self.assertEqual(len(buttons), 1)
        self.assertIn("callback_data", buttons[0])
        self.assertNotIn("web_app", buttons[0])
        # And with a URL -- the game open -- both surfaces are offered, as before.
        _, open_keyboard = pets_ui.quest_submission_notification_view(
            "42", submission, "https://example.com/pets",
        )
        self.assertEqual(len([b for row in open_keyboard["inline_keyboard"] for b in row]), 2)


class DeclineTests(unittest.TestCase):
    """What a player actually gets back, rather than what a flag says."""

    def setUp(self):
        patcher = patch.object(bot_listener, "GAME_ENABLED", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_play_command_is_refused_with_the_closed_notice(self):
        import asyncio

        sent = []

        class Api:
            async def send_message(self, chat_id, text, reply_to_message_id=None,
                                   parse_mode=None):
                sent.append(text)
                return {"message_id": 1}

        message = {"chat": {"id": 555, "type": "private"}, "message_id": 5}
        declined = asyncio.run(
            bot_listener._decline_game_command(Api(), message, log=lambda *a: None)
        )
        self.assertTrue(declined)
        self.assertEqual(sent, [bot_listener.GAME_CLOSED_NOTICE])

    def test_a_play_button_is_refused_as_a_toast(self):
        import asyncio

        answered = []

        class Api:
            async def answer_callback_query(self, callback_id, text=None):
                answered.append(text)

        declined = asyncio.run(
            bot_listener._decline_game_callback(
                Api(), {"id": "cb"}, log=lambda *a: None,
            )
        )
        self.assertTrue(declined)
        self.assertEqual(answered, [bot_listener.GAME_CLOSED_NOTICE])

    def test_nothing_is_refused_while_the_game_is_open(self):
        import asyncio

        with patch.object(bot_listener, "GAME_ENABLED", True):
            self.assertFalse(asyncio.run(bot_listener._decline_game_callback(
                object(), {"id": "cb"}, log=lambda *a: None,
            )))


class AllowListTests(unittest.TestCase):
    """Which buttons survive the close, and the drift that would quietly break review."""

    def test_every_quest_action_the_menu_handles_is_allowed_through(self):
        source = inspect.getsource(bot_listener.handle_pets_callback)
        handled = {
            "questreview", "questaccept", "questreject",
            "questmods", "questmodadd", "questmoddel",
        }
        for action in handled:
            with self.subTest(action=action):
                self.assertIn(action, source, "action no longer handled -- update the set")
                self.assertIn(action, bot_listener.QUEST_MODERATION_ACTIONS)

    def test_nothing_that_reads_as_play_is_allowed_through(self):
        for action in ("fight", "farm", "dungeon", "casino", "cage", "train", "shop",
                       "main", "quests", "questdetail"):
            with self.subTest(action=action):
                self.assertNotIn(action, bot_listener.QUEST_MODERATION_ACTIONS)

    def test_the_close_is_narrower_than_a_pause(self):
        """A pause is a few minutes mid-deploy and keeps navigation open; a close is
        indefinite and must not advertise a game nobody can play."""
        self.assertLess(
            len(bot_listener.QUEST_MODERATION_ACTIONS),
            len(bot_listener.PAUSE_SAFE_PET_ACTIONS),
        )
        self.assertNotIn("main", bot_listener.QUEST_MODERATION_ACTIONS)
        self.assertIn("main", bot_listener.PAUSE_SAFE_PET_ACTIONS)


class WiringTests(unittest.TestCase):
    """Source-level, like tests/test_feature_isolation.py: what these pin is a shape that
    no in-process call can reach, and getting it wrong costs RAM or pays out prizes into a
    game nobody can open."""

    def test_the_game_s_clocks_only_run_while_it_is_open(self):
        source = inspect.getsource(bot_listener.run_bot_listener)
        opened = source.split("if game_open():")[1].split("else:")[0]
        self.assertIn("_farm_returns_loop()", opened)
        self.assertIn("_daily_chatter_prize_loop()", opened)
        # And nowhere else -- an unconditional copy would undo the whole branch.
        self.assertEqual(source.count("tasks.append(_farm_returns_loop())"), 1)
        self.assertEqual(source.count("_daily_chatter_prize_loop()"), 2)  # def + the one call

    def test_the_mini_app_is_attached_only_when_it_was_imported(self):
        source = inspect.getsource(bot_listener.run_bot_listener)
        self.assertIn("if pets_web is None:", source)

    def test_the_callback_door_checks_for_modules_not_for_an_open_game(self):
        # Reversing these two is exactly how closing the game would close quest review.
        source = inspect.getsource(bot_listener.handle_pets_callback)
        self.assertIn("if not game_available() and await _decline_game_callback", source)
        self.assertIn("action not in OPEN_WITHOUT_GAME_ACTIONS", source)
        self.assertLessEqual(bot_listener.QUEST_MODERATION_ACTIONS, bot_listener.OPEN_WITHOUT_GAME_ACTIONS)


class ClosedGameMenuTests(unittest.TestCase):
    """With GAME_ENABLED=0 no menu offers the game, and painting quests stay reachable."""

    def setUp(self):
        import tempfile

        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        patcher = patch("stats._stats_dir", return_value=Path(self._temporary.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _buttons(keyboard):
        return [b for row in keyboard["inline_keyboard"] for b in row]

    def _actions(self, keyboard):
        return [pets_ui.parse_callback(b["callback_data"]) for b in self._buttons(keyboard)
                if pets_ui.parse_callback(b.get("callback_data", ""))]

    def test_the_command_menu_drops_the_game_and_keeps_quests(self):
        for commands in (bot_listener.PRIVATE_CHAT_COMMANDS, bot_listener.GROUP_CHAT_COMMANDS):
            closed = {c["command"] for c in bot_listener.bot_menu_commands(commands, False)}
            self.assertFalse(closed & {"arena", "testfight", "pet", "duel"})
            self.assertIn("quests", closed)
            self.assertIn("vote", closed)
            opened = [c["command"] for c in bot_listener.bot_menu_commands(commands, True)]
            self.assertEqual(opened, [c["command"] for c in commands])
        private = {c["command"] for c in bot_listener.bot_menu_commands(
            bot_listener.PRIVATE_CHAT_COMMANDS, False)}
        self.assertEqual(private, {"quests", "cabinet", "stat", "works", "top", "shop",
                                   "tree", "vote", "hall"})

    def test_the_command_menu_drops_the_shop_and_sea_battle_when_they_are_off(self):
        for commands in (bot_listener.PRIVATE_CHAT_COMMANDS, bot_listener.GROUP_CHAT_COMMANDS):
            shown = {c["command"] for c in bot_listener.bot_menu_commands(commands, False, False, False)}
            self.assertFalse(shown & {"shop", "seabattle", "arena", "pet", "duel", "testfight"})
            self.assertIn("quests", shown)
        group = {c["command"] for c in bot_listener.bot_menu_commands(
            bot_listener.GROUP_CHAT_COMMANDS, False, False, False)}
        self.assertEqual(group, {"quests", "stat", "works", "top", "tree", "vote", "hall"})

    def test_the_registered_menu_follows_the_switch(self):
        import asyncio

        registered = {}

        class Api:
            async def set_my_commands(self, commands, scope=None):
                registered[scope["type"]] = {c["command"] for c in commands}

        with patch.object(bot_listener, "GAME_ENABLED", False), \
                patch.object(bot_listener, "SHOP_ENABLED", False), \
                patch.object(bot_listener, "SEABATTLE_ENABLED", False):
            asyncio.run(bot_listener.register_bot_menu(Api(), log=lambda *a: None))
        self.assertNotIn("arena", registered["all_private_chats"])
        self.assertNotIn("shop", registered["all_private_chats"])
        self.assertNotIn("duel", registered["all_group_chats"])
        self.assertNotIn("seabattle", registered["all_group_chats"])
        self.assertIn("quests", registered["all_group_chats"])

    def test_the_admin_panel_hides_the_game_section(self):
        import admin_menu

        closed = [b["text"] for b in self._buttons(admin_menu.menu_keyboard(False))]
        self.assertNotIn("📰 Новости арены", closed)
        self.assertNotIn("/arenanews", admin_menu.menu_text(False))
        self.assertIn("🗳 Голосование", closed)
        self.assertIn("📰 Новости арены", [b["text"] for b in self._buttons(admin_menu.menu_keyboard())])

    def test_the_cabinet_opens_the_painting_quests(self):
        import cabinet
        import stats

        user = stats.UserStats(user_id="77", username="anya", display_name="Аня")
        _, plain = cabinet.main_view("chat", user, 0, 1, 1, 0)
        self.assertNotIn(("77", "quests", "paint"), self._actions(plain))
        _, keyboard = cabinet.main_view("chat", user, 0, 1, 1, 0, show_quests=True)
        self.assertIn(("77", "quests", "paint"), self._actions(keyboard))

    def test_the_cabinet_without_the_shop_has_no_shop_or_title(self):
        import cabinet
        import stats

        user = stats.UserStats(user_id="77", username="anya", display_name="Аня")
        _, keyboard = cabinet.main_view("chat", user, 0, 1, 1, 0, show_quests=True, show_shop=False)
        actions = {cabinet.parse_callback(b["callback_data"])[1]
                   for b in self._buttons(keyboard) if cabinet.parse_callback(b["callback_data"])}
        self.assertEqual(actions, {"stats", "works", "badges", "main"})
        self.assertIn(("77", "quests", "paint"), self._actions(keyboard))
        self.assertTrue(all(len(row) <= 2 for row in keyboard["inline_keyboard"]))

    def test_shop_and_sea_battle_are_not_routed_when_off(self):
        source = inspect.getsource(bot_listener._handle_update) if hasattr(bot_listener, "_handle_update") else inspect.getsource(bot_listener)
        self.assertIn("if seabattle_open() and any(", source)
        self.assertIn('startswith(f"{SEABATTLE_CALLBACK_PREFIX_LITERAL}:") and seabattle_open()', source)
        self.assertIn("if cfg.stats_enabled and shop_open() and text_lower.startswith(SHOP_COMMANDS)", source)
        with patch.object(bot_listener, "SEABATTLE_ENABLED", False):
            self.assertFalse(bot_listener.seabattle_open())
        with patch.object(bot_listener, "SHOP_ENABLED", False):
            self.assertFalse(bot_listener.shop_open())

    def test_closed_quest_board_shows_only_painting_and_real_tabs_and_goes_back_to_the_cabinet(self):
        import cabinet

        text, keyboard = pets_ui.quests_view("chat", "77", "paint", game_open=False)
        self.assertIn("Квесты на покрас", text)
        tabs = {argument for _, action, argument in self._actions(keyboard) if action == "quests"}
        self.assertEqual(tabs, {"real"})
        self.assertNotIn(("77", "main", ""), self._actions(keyboard))
        back = self._buttons(keyboard)[-1]
        self.assertEqual(cabinet.parse_callback(back["callback_data"])[1], "main")
        # A game tab asked for anyway falls back to the painting quests.
        gear_text, _ = pets_ui.quests_view("chat", "77", "gear", game_open=False)
        self.assertIn("Квесты на покрас", gear_text)
        # Open game: every tab and the arena menu, as before.
        _, open_keyboard = pets_ui.quests_view("chat", "77", "paint")
        open_tabs = {argument for _, action, argument in self._actions(open_keyboard) if action == "quests"}
        self.assertEqual(open_tabs, {"real", "rune", "gear"})
        self.assertIn(("77", "main", ""), self._actions(open_keyboard))

    def test_closed_quest_brief_promises_coins_only(self):
        _, keyboard = pets_ui.quests_view("chat", "77", "paint", game_open=False)
        code = next(argument for _, action, argument in self._actions(keyboard)
                    if action == "questdetail").split(":", 1)[1]
        text, _ = pets_ui.quest_detail_view("chat", "77", "paint", code, game_open=False)
        reward = next(line for line in text.splitlines() if line.startswith("<b>Награда:</b>"))
        self.assertIn("🪙", reward)
        self.assertNotIn("опыта", reward)
        self.assertNotIn("%", reward)
        open_text, _ = pets_ui.quest_detail_view("chat", "77", "paint", code)
        self.assertIn("опыта", open_text)

    def test_quest_buttons_answer_while_the_game_is_closed(self):
        self.assertLessEqual({"quests", "questdetail", "questsdone", "questreroll"},
                             bot_listener.OPEN_WITHOUT_GAME_ACTIONS)
        self.assertNotIn("main", bot_listener.OPEN_WITHOUT_GAME_ACTIONS)
        self.assertNotIn("dungeon", bot_listener.OPEN_WITHOUT_GAME_ACTIONS)

    def test_quests_command_opens_the_board_while_the_game_is_closed(self):
        import asyncio

        sent = []

        class Api:
            async def send_message(self, chat_id, text, reply_to_message_id=None,
                                   reply_markup=None, parse_mode=None, **kwargs):
                sent.append((text, reply_markup))
                return {"message_id": 9}

        cfg = type("Cfg", (), {"webapp_public_url": None})()
        message = {"chat": {"id": 77, "type": "private"}, "message_id": 5,
                   "from": {"id": 77, "first_name": "Аня"}}
        with patch.object(bot_listener, "GAME_ENABLED", False):
            asyncio.run(bot_listener.handle_quests_command(
                Api(), cfg, message, "chat", "bot", set(), log=lambda *a: None))
        self.assertEqual(len(sent), 1)
        text, markup = sent[0]
        self.assertNotEqual(text, bot_listener.GAME_CLOSED_NOTICE)
        self.assertIn("Квесты на покрас", text)
        self.assertNotIn("rune", {a for _, action, a in self._actions(markup) if action == "quests"})


if __name__ == "__main__":
    unittest.main()
