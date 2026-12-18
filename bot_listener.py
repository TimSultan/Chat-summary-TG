"""Long-polls the Telegram Bot HTTP API for /summary requests and every other command in
the same chats listener.py's Telethon-based listener watches, and answers them as the bot
account instead of your personal account.

Why this exists alongside listener.py: a bot account lets people trigger this without it
coming from (or being confused with) your own account. The tradeoff is that the Bot API
gives a bot no retroactive access to chat history at all -- it only ever sees messages
sent after it's added to a chat. So message fetching here still goes through the already-
connected Telethon `client` passed into run_bot_listener() (same
fetch_range_messages_cached() listener.py itself uses); only trigger detection and
replying happen over the bot's HTTP API.

Save ("сохрани") is NOT handled here -- it only makes sense as *your own* account
reposting to your own channel. See listener.py's on_message: it stops handling /summary
itself once TELEGRAM_BOT_TOKEN is set, so only one of the two ever replies to a given
request.

A private chat (DM) with the bot is always accepted as a trigger source too, regardless
of LISTENER_ALLOWED_CHATS -- but since a DM has no group history of its own, data
fetching for a DM-originated request is redirected to a single "home" chat instead (see
_home_chat_ref): whichever chat LISTENER_ALLOWED_CHATS names, IF it names exactly one.
With zero or multiple entries there's no unambiguous default, and a DM request gets told
to ask in the group instead of guessing which one you meant.

The DM is also where every summary ANSWER goes, including for a request typed in a group
-- the group only gets a receipt with an "Отправить мне тоже" button that sends the same
answer to whoever presses it (see summary_share.py). Short notices -- a request that
could not be parsed, say -- still sweep themselves and the request after ten seconds
(SUMMARY_RECEIPT_DELETE_AFTER). Since
Telegram forbids a bot from writing first, somebody who has never opened the DM has
nowhere to receive an answer, and is told to open it instead of being answered.

A group message in a tracked chat that @mentions the bot or says "бот" gets one short
passive-aggressive reply a few messages later, one Reply to that gets one more, then the
chat is left alone for a few hours -- see banter.py and maybe_banter.

Always uses the v2 pipeline (intent_v2 + responder_v2) regardless of
SUMMARY_PIPELINE_VERSION, which only governs the older Telethon-listener code path kept
for rollback/comparison -- see intent_v2.py's module docstring.

/vote opens the weekly-contest voting Mini App (voting.py / vote_web.py) -- a real web
page served by this same process, alongside the long-poll loop, whenever WEBAPP_PUBLIC_URL
and PORT are set (see run_bot_listener). Bare "/vote" is the plain ballot for everyone,
including an admin (also a status/control panel for one); "/vote выбрать" (DM, admin-only)
is the separate moderation screen; "/vote собрать" (DM, admin-only) asks for the days in
a calendar and (re-)scans that span's #итогинедели posts into the poll;
"/vote очистить" (DM, admin-only, tap-to-confirm)
deletes it outright; "/vote chat" (DM, admin-only) drafts an announcement and posts it to
the chats the admin picks; "/vote картинка" (DM, admin-only) renders the standings as one
picture (vote_image.py) and sends it back as a file. See handle_vote_command's docstring.
/vote2 (the arena) and /vote3 (nominations, a test) are separate systems on the same
server that share none of /vote's data -- see handle_arena_command and
handle_nominations_command.

Run with: python bot_listener.py (standalone, using load_config()'s own Telethon
session) -- or, more commonly, let listener.py's main() start this automatically
alongside its own Telethon listener when TELEGRAM_BOT_TOKEN is set.
"""

# Before every project import: the modules read DATA_DIR as they load, and an attached
# Railway Volume must be where they read it from (see storage.py).
import storage

storage.use_railway_volume()

import asyncio
import html
import os
import re
import secrets
import sys
import tempfile
import random
import time
import traceback
import uuid
import calendar
from datetime import date, datetime, time as day_time, timedelta, timezone
from pathlib import Path

import aiohttp
from telethon import utils as tl_utils

import admin_menu
import banter
import broadcast
import bot_users
import cabinet
import button_builder
import donations
import economy
import maintenance
import history
import quests
import post_stats_web
import preview
import stats
import summary_share
import tg_markdown
import tripo
import via_cleaner
import vote_audit
import vote_eligibility
import vote_image
import vote_web
import voting

# --------------------------------------------------------------------------- the game
#
# The pet game is half this repo and none of the chat. Imported behind a guard because the
# two share one process and therefore one import: a NameError in any of the thirty-odd
# game modules used to mean the WHOLE bot failed to boot -- no summaries, no stats, no
# quests, no votes, no badges -- for a bug in a dungeon shop. That is not hypothetical; it
# is how a stray `Final` annotation took the chat down.
#
# Nothing here is touched at module scope. Every one of the ~380 references to these
# modules in this file sits inside a function (checked with an AST walk, and pinned by
# tests/test_module_import_safety.py), so a failed import costs the game its commands and
# costs the chat nothing at all.
#
# The traceback is printed rather than swallowed: an unavailable game must be loud in the
# logs, or the first anyone hears of it is a player asking why a button does nothing.
# Two groups, not one. The weekly duel vote (arena*) and the pet game (pets*) are separate
# features that happen to share a process, and folding them together would mean a bug in a
# dungeon shop closing the voting the chat runs its contest on.
GAME_IMPORT_ERROR: str | None = None
ARENA_IMPORT_ERROR: str | None = None
# Vote v3, the nominations test (nominations*), on a guard of its own for the same
# reason: it is new, and nothing new may be able to take /vote down with it.
NOMINATIONS_IMPORT_ERROR: str | None = None
# The Hall of Fame site (hall_of_fame*, hall_web), likewise: a broken hall must cost the
# hall and nothing else -- not the ballot, and not the close that records into it.
HALL_IMPORT_ERROR: str | None = None
# Морской бой (seabattle.py), the same again: a broken board costs the chat its board.
SEABATTLE_IMPORT_ERROR: str | None = None


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


# GAME_ENABLED=0 closes the pet game without removing a line of it (see game_open below).
#
# WHY AN ENVIRONMENT VARIABLE AND NOT THE PAUSE FILE. maintenance.py argues, correctly,
# that a pause belongs on the volume because flipping an env var IS a restart. This is the
# opposite case: the whole point of this switch is to NOT IMPORT pets_web, and a module
# cannot be un-imported. Closing the game this way is a restart however it is spelled, so
# it may as well be spelled the way the host already restarts things.
#
# WHAT IT SAVES. Measured with tracemalloc against this tree: the process holds ~91 MB of
# Python objects with everything loaded and ~70 MB with the game off. Effectively ALL of
# that difference is pets_web, which builds the Mini App's entire HTML/CSS/JS as
# module-level strings. Every other game module is either already pulled in by quests
# (pets, pets_combat, pets_dungeon, the catalogues) or free once pets_ui is there (casino,
# pets_updates), so skipping those would buy nothing measurable and cost a dozen
# None-checks on paths quest moderation still runs through.
#
# WHAT STAYS RUNNING. Quests, in full: the hashtag submission, the moderator alerts, and
# review inside Telegram (see QUEST_MODERATION_ACTIONS). Only the WEB review surface goes,
# because that surface IS pets_web. Figurine farm tickets and painting scrolls keep being
# granted as well -- they cost one small write, and dropping them would quietly rob
# everybody who paints while the game is shut.
# Defaults to ON, and the default is the deployment's business rather than the
# repository's -- same as STATS_ENABLED. It was briefly flipped to off here to express
# "the game is closed" in the code, and that was wrong twice over: seventy-odd tests
# exercise play surfaces and would have had to be told to open the game first, and
# somebody running a single test file directly would have got a closed game with no
# obvious reason why. Closing the game is one variable on the host, where every other
# operational choice this bot makes already lives.
GAME_ENABLED = _env_flag("GAME_ENABLED", True)
# The coin shop (/shop, /buy, /coins and the cabinet's Магазин and Титул) and Морской бой
# (/seabattle) close with the game unless set on their own. Closed, the shop's commands
# and buttons are not routed at all, and seabattle is not even imported.
SHOP_ENABLED = _env_flag("SHOP_ENABLED", GAME_ENABLED)
SEABATTLE_ENABLED = _env_flag("SEABATTLE_ENABLED", GAME_ENABLED)
try:
    import pets
    import pets_combat
    import pets_config as C
    import pets_image
    import pets_ui
    import pets_updates
    import casino

    if GAME_ENABLED:
        import pets_web
    else:
        # The one import actually worth skipping, and the only reason this switch exists.
        pets_web = None
except Exception:  # noqa: BLE001 -- ANY failure here must still leave the chat running
    GAME_IMPORT_ERROR = traceback.format_exc()
    pets = pets_combat = C = pets_image = pets_ui = pets_updates = pets_web = None
    casino = None
try:
    import arena
    import arena_core
    import arena_web
except Exception:  # noqa: BLE001
    ARENA_IMPORT_ERROR = traceback.format_exc()
    arena = arena_core = arena_web = None
try:
    import nominations
    import nominations_web
except Exception:  # noqa: BLE001
    NOMINATIONS_IMPORT_ERROR = traceback.format_exc()
    nominations = nominations_web = None
try:
    import hall_of_fame
    import hall_web
    import curator
    import curator_ingest
    import rater_report
    # The month's rounds are built from the hall's records of the weeks, so they stand or
    # fall with it.
    import vote_monthly
except Exception:  # noqa: BLE001
    HALL_IMPORT_ERROR = traceback.format_exc()
    hall_of_fame = hall_web = vote_monthly = rater_report = None
try:
    if SEABATTLE_ENABLED:
        import seabattle
    else:
        seabattle = None  # switched off: nothing of it loaded, routed or kept in memory
except Exception:  # noqa: BLE001
    SEABATTLE_IMPORT_ERROR = traceback.format_exc()
    seabattle = None
try:
    # Mirrors /vote and the Hall of Fame to the Stranger Hands website (/competition). It
    # reads the hall, so it stands or falls with it; a broken import costs the site its
    # mirror, never the bot.
    import site_mirror
except Exception:  # noqa: BLE001
    site_mirror = None
import backup


def game_available() -> bool:
    """Whether the pet game's modules loaded.

    Deliberately NOT the same question as "may people play" (see game_open). This one asks
    whether the code is here at all, and it is what quest moderation depends on: reviewing
    a painting draws pets_ui screens and reads the pets store, so it needs the modules
    present -- but it does not need the game to be OPEN, and closing the game must not
    close the review queue.
    """
    return GAME_IMPORT_ERROR is None


def game_open() -> bool:
    """Whether anybody may play right now: the modules are here AND the owner has not
    switched the game off. Every play surface asks this; the quest surfaces ask
    game_available instead."""
    return GAME_IMPORT_ERROR is None and GAME_ENABLED


def arena_available() -> bool:
    """The same for the weekly duel vote, which fails and recovers on its own."""
    return ARENA_IMPORT_ERROR is None


def nominations_available() -> bool:
    """The same for vote v3 (/vote3, the nominations test)."""
    return NOMINATIONS_IMPORT_ERROR is None


def hall_available() -> bool:
    """The same for the Hall of Fame (/hall)."""
    return HALL_IMPORT_ERROR is None


def seabattle_available() -> bool:
    """The same for Морской бой (/seabattle)."""
    return SEABATTLE_IMPORT_ERROR is None


def seabattle_open() -> bool:
    """Морской бой is switched on and loaded. False: /seabattle and its buttons are not
    routed at all, so a switched-off board costs nothing."""
    return SEABATTLE_ENABLED and seabattle_available() and seabattle is not None


def shop_open() -> bool:
    """The coin shop is switched on (SHOP_ENABLED, which follows GAME_ENABLED)."""
    return SHOP_ENABLED


GAME_UNAVAILABLE_NOTICE = (
    "Игра сейчас недоступна — чиню. Остальные команды чата работают как обычно."
)
# Said instead when the game is CLOSED rather than broken (GAME_ENABLED=0). Two
# wordings because they are two different situations and a player deserves to know
# which one they are in: "чиню" promises it is coming back today, and a game switched
# off deliberately makes no such promise. Quests are named because they are the one
# thing that keeps working, and the people who care are the ones still painting.
GAME_CLOSED_NOTICE = (
    "Арена сейчас закрыта. Квесты работают как обычно — присылайте покрасы с хештегом квеста, их по-прежнему проверяют."
)
ARENA_UNAVAILABLE_NOTICE = (
    "Голосование сейчас недоступно — чиню. Остальные команды чата работают как обычно."
)
# The pet menu's callback prefix, spelled out instead of read from pets_ui. That module is
# exactly what may be missing when this is needed, and a router that cannot route without
# the thing it is routing around is no router. Pinned against the real value by a test.
PETS_CALLBACK_PREFIX_LITERAL = "pet"


def _game_down_notice(arena: bool) -> str:
    """What to tell somebody whose command or button just bounced.

    A game that is switched off and a game that failed to import look identical from the
    outside and are nothing alike: one is a decision, the other is a bug, and telling a
    player "чиню" about a decision is a promise nobody is going to keep.
    """
    if arena:
        return ARENA_UNAVAILABLE_NOTICE
    if GAME_IMPORT_ERROR is not None:
        return GAME_UNAVAILABLE_NOTICE
    return GAME_CLOSED_NOTICE


def _game_down_reason(arena: bool) -> str:
    """The same distinction for the log, where it decides whether anybody is paged."""
    if arena:
        return "the weekly vote's modules never loaded:\n" + (ARENA_IMPORT_ERROR or "")
    if GAME_IMPORT_ERROR is not None:
        return "the game's modules never loaded:\n" + GAME_IMPORT_ERROR
    return "the game is switched off (GAME_ENABLED=0)"


async def _decline_game_command(
    api: "TelegramBotAPI", message: dict, log=print, *, arena: bool = False,
) -> bool:
    """Say the feature is down, and say it once. True means the caller should stop.

    Answering matters more than it looks: a handler that simply raises leaves the
    player with a command that did nothing and no idea whether they typed it wrong.
    The chat commands around it keep working, which is the whole point of the guard.
    """
    if arena_available() if arena else game_open():
        return False
    notice = _game_down_notice(arena)
    log(f"[bot_listener] refused a command: {_game_down_reason(arena)}")
    try:
        await api.send_message(
            (message.get("chat") or {}).get("id"), notice,
            reply_to_message_id=message.get("message_id"), parse_mode=None,
        )
    except Exception:
        log("[bot_listener] could not even say it is down:\n" + traceback.format_exc())
    return True


async def _decline_game_callback(
    api: "TelegramBotAPI", callback: dict, log=print, *, arena: bool = False,
) -> bool:
    """The same for a button. An unanswered callback spins on screen for ever."""
    if arena_available() if arena else game_open():
        return False
    log(f"[bot_listener] refused a button: {_game_down_reason(arena)}")
    try:
        await api.answer_callback_query(callback.get("id"), _game_down_notice(arena))
    except Exception:
        log("[bot_listener] could not answer a button:\n" + traceback.format_exc())
    return True


from bot_api import CAPTION_LIMIT, SEND_PERMISSIONS, TelegramBotAPI
from config import SUMMARY_COMMAND, build_session, load_config
from critique import critique_work
from errors import ChatSummaryError
from intent import resolve_name_hint
from intent_v2 import route_request
from listener import (
    BLOCKED_FILE_NOTICE_DELETE_AFTER,
    QUEST_REFUSAL_NOTICE_DELETE_AFTER,
    COMMANDS_FOOTER,
    DAY_LIMIT_MESSAGE,
    DISMISS_DELETE_AFTER,
    ERROR_DELETE_AFTER,
    FIGURINE_ACK_EMOJI,
    PROCRASTINATOR_NONE_FOUND_MESSAGE,
    STATS_DELETE_AFTER,
    SUMMARY_ACK_EMOJI,
    DayLimitExceeded,
    _expand_sparse_impression_history,
    _format_hours,
    default_lookback_hours,
    extract_mentioned_usernames,
    is_summary_command,
    resolve_time_window,
    strip_summary_command,
)
from main import period_label, resolve_tz
from responder_v2 import answer_request
import tree
from telegram_fetch import (
    fetch_last_messages,
    fetch_range_messages_cached,
    format_transcript_lines,
    resolve_chat,
    sender_matches,
)

MAX_REPLY_CHARS = 4000
POLL_TIMEOUT_SECONDS = 30

# A summary asked for in a group is ANSWERED IN THE REQUESTER'S DM with the bot. A real
# answer leaves a lasting receipt with a "send me too" button (summary_share.py); the
# short notices below -- and the request that prompted them -- are swept after this long,
# since they are bookkeeping and bookkeeping shouldn't outlive being read. The same 10s
# ERROR_DELETE_AFTER gives its notices: long enough to read one line and tap a link.
SUMMARY_RECEIPT_DELETE_AFTER = 10
SUMMARY_RECEIPT_TEXT = "Сообщение отправлено 👍"
# Telegram forbids a bot from writing first, so somebody who has never opened the DM is
# simply unreachable -- there is no way to deliver their answer and nothing to do but say
# so. Same 10s sweep: the request is gone either way.
SUMMARY_DM_CLOSED_TEXT = "Активируй личку бота, чтобы получать ответы там."

# How long ONE update may take before the poll loop abandons it and moves on.
#
# Updates are handled one at a time (see _poll_loop), so this is what stands between a
# single stuck handler and a bot that stops answering anything at all -- which is not a
# hypothetical: a Telethon call on a session that cannot connect waits indefinitely rather
# than raising, and it took the whole bot down with it, the visible symptom being an
# unrelated menu that "stopped opening" long after the button that actually wedged it.
#
# Generous on purpose. The genuinely slow inline paths are the vision critique and the
# conversational reply, both offloaded to a thread and bounded by the OpenAI client's own
# timeout; three minutes is far beyond either, so this can only ever fire on something
# pathological. Note that cancelling an asyncio.to_thread does not stop the thread -- the
# call finishes and its result is discarded, which costs one wasted request and no
# correctness.
UPDATE_HANDLING_TIMEOUT_SECONDS = 180

BADGE_CALLBACK_PREFIX = "badge"
BADGE_FLOW_TTL_SECONDS = 10 * 60
BADGE_CREATE_BUTTON_TEXT = "➕ Создать значок"
BADGE_RENAME_BUTTON_TEXT = "✏️ Переименовать значок"
BADGE_GIVE_BUTTON_TEXT = "🎁 Выдать значок"
# Same award, minus the group announcement (see _award_badge_from_flow). A separate
# button rather than a toggle on the menu: a toggle has a state the admin has to read
# back before tapping, and getting it wrong publishes something meant to stay quiet.
BADGE_GIVE_QUIET_BUTTON_TEXT = "🤫 Выдать без уведомления"
BADGE_REVOKE_BUTTON_TEXT = "➖ Забрать у участника"
BADGE_DELETE_BUTTON_TEXT = "🗑 Удалить значок совсем"
# Same label the pet game and the cabinet use (pets_ui.BACK_BUTTON, cabinet.BACK_BUTTON):
# every menu in the bot should get out the same way, whichever one you are standing in.
BADGE_BACK_BUTTON_TEXT = "◀️ Назад"
# The way back from a step that asked for TEXT. A force-reply prompt cannot also carry an
# inline keyboard -- Telegram allows one reply_markup per message -- so on those steps the
# button is a word instead, named in the prompt itself. "отмена" already dropped the flow;
# "назад" returns to the menu, which is what somebody who mistyped an emoji wants.
BADGE_BACK_WORDS = frozenset({"назад", "back", "меню", "menu"})
BADGE_BACK_HINT = "Ответьте «назад», чтобы вернуться в меню."
# One reply can name several recipients. Bounded so a pasted wall of text turns into one
# clear refusal instead of a few dozen resolve_stat_target lookups and a summary message
# too long for Telegram to accept.
BADGE_MAX_RECIPIENTS = 30
WEEK_WINNER_COMMAND = "/weekwinner"
DELETE_POKRAS_COMMAND = "/deletepokras"
BADGE_ADMIN_COMMAND = "/badgeadmin"
REPLANT_COMMAND = "/replant"
SEND_COMMAND = "/send"
PREVIEW_COMMAND = "/preview"
BUTTON_BUILDER_COMMAND = button_builder.COMMAND
BUTTON_BUILDER_FLOW_TTL_SECONDS = button_builder.FLOW_TTL_SECONDS

# The management panel. Deliberately absent from PRIVATE_CHAT_COMMANDS for the same
# reason every command it contains is: Telegram's menu is published to all 190 members,
# and advertising the panel would advertise the commands inside it.
ADMIN_MENU_COMMAND = admin_menu.COMMAND
ADMIN_PANEL_REFUSAL = "Панель доступна только администраторам чата."

# The ViaCleaner settings menu. DM-only and unadvertised, exactly like /badgeadmin and
# /preview: it switches on message deletion in a chat of 190 people, so it belongs in
# front of the administrators who can already do that by hand and nobody else.
VIA_CLEANER_COMMANDS = via_cleaner.COMMANDS
# How long the sweeper backs off after a pass that found work it could not do -- the only
# case being a chat whose id would not resolve. Without it those items stay permanently
# due and the loop spins on them at full speed.
VIA_CLEANER_STUCK_BACKOFF_SECONDS = 60

# Opens the planting ceremony. Two spellings for one action: Telegram only treats
# [a-zA-Z0-9_] after a slash as a command, so "/посадить_семечко" is never highlighted,
# never autocompletes, and -- if the bot's privacy mode is ever turned back on -- never
# reaches the bot in a group at all. "/plant" always works and can be registered in the
# menu; the Cyrillic spelling is kept because it is the one that was asked for and reads
# far better in the chat.
PLANT_COMMANDS = ("/посадить_семечко", "/plant")
PLANT_REMINDER_COMMANDS = ("/напомнить_посадку", "/plantreminder")
# The real planting button, as opposed to preview.SAMPLE_CALLBACK, which looks identical
# and does nothing.
PLANT_CALLBACK_PREFIX = "plant"

# Explicit bot-management delegates. These users may use the DM-only management
# commands even without Telegram administrator status in the configured home chat.
# Usernames are compared case-insensitively and without a leading @.
PRIVILEGED_MANAGEMENT_USERNAMES = frozenset({"sultan_kembayev"})

# A one-tap delete for a moderator: when one of these members puts REACTION_DELETE_EMOJI on
# any message in a tracked chat, the bot deletes that message. Kept apart from
# PRIVILEGED_MANAGEMENT_USERNAMES on purpose -- being trusted with the badge menu and being
# able to delete anybody's message are different powers, granted one name at a time.
# Telegram sends the reaction as the bare ✍ (U+270D); the variant with the emoji selector
# is accepted too, so the check never depends on which form a client happens to send.
REACTION_DELETE_USERNAMES = frozenset({"sultan_kembayev"})
REACTION_DELETE_EMOJI = frozenset({"✍", "✍️"})

# "/banuser @username" (or a name, for an account with no @username) bans somebody from
# the main chat; "/unbanuser" lifts it. For the owner (BAN_USERNAMES) and the chat's
# administrators -- in a group, of that group; in the DM, of the main chat.
BAN_COMMAND = "/banuser"
UNBAN_COMMAND = "/unbanuser"
# "/mutebot" takes the same targets as /banuser -- in reply to the person's message too --
# and mutes instead: they stay in the chat and read, but cannot write or send any media
# until "/unmutebot". The owner and the chat's administrators, as /banuser; anybody else
# gets silence.
MUTE_COMMAND = "/mutebot"
UNMUTE_COMMAND = "/unmutebot"
# What the chat sees when somebody is muted there. The owner's command is deleted at once,
# and no line in the chat carries anybody's id.
MUTE_PHRASE = "Молчать, бот ебаный"
BAN_USERNAMES = frozenset({"sultan_kembayev"})
BAN_CALLBACK_PREFIX = "banuser"
# How many people a name search offers to pick from; also what fits on one screen of buttons.
BAN_PICK_LIMIT = 8
# What can be a Telegram @username: 5-32 letters, digits and "_", starting with a letter
# (4 for the short ones sold on Fragment). Anything else typed after /banuser is a name.
_BAN_USERNAME_RE = re.compile(r"^@?[A-Za-z][A-Za-z0-9_]{3,31}$")
# /banuser from anybody else in a group: a fake ban, one of these, picked at random.
# Nobody is banned. {target} is who they pointed at, {actor} who typed it.
BAN_JOKES = (
    "🚫 {target} забанен(а) на 0 секунд. Срок истёк. С возвращением!",
    "🚫 Бан: {target}. Причина: слишком хорошо рисует. Апелляция принята, бан снят.",
    "🔨 {actor} достаёт банхаммер… и роняет его себе на ногу. {target} остаётся в чате.",
    "🚫 {target} отправлен(а) в бан… в баню. Пар хороший, возвращайся. 🧖",
    "⚖️ Суд рассмотрел иск {actor} против {target}. Приговор: нарисовать котика. В бане отказано.",
    "🚫 Бан: {target}. Шутка. Банят здесь только админы, а {actor} -- только мечтает.",
)
# One joke per person per chat this often; more is ignored, so it cannot flood the chat.
BAN_JOKE_COOLDOWN_SECONDS = 60
_ban_joke_times: dict[tuple, float] = {}


SHOP_COMMANDS = ("/shop", "/buy", "/coins")

CABINET_COMMAND = "/cabinet"

# Opens the weekly-contest voting Mini App (voting.py / vote_web.py). Two spellings for
# the same reason /plant has two: "/голосование" is what people type, "/vote" is what
# Telegram can highlight and register in the menu.
VOTE_COMMANDS = ("/vote", "/голосование")
# Adds to the entry list the #итогинедели posts of the previous and the current contest
# week -- Monday 00:00 a week ago through now. Admin-only and
# separate from opening the page: collecting downloads every photo in every nomination,
# which is slow enough that it must be something somebody asks for, not something that
# happens each time a voter taps a button.
#
# Two spellings of it, one button each. "Собрать все заявки" reads the whole window every
# time; "Добавить новые" stops at the newest work the poll already has, which is quick but
# only right when the poll was filled from the same window -- a poll holding just this
# week's works makes it stop before it ever reaches last week (see
# voting.collect_entries' stop_at_known). Neither re-downloads a work already collected.
VOTE_COLLECT_WORDS = frozenset({"собрать", "собрать все", "collect", "collect all"})
VOTE_ADD_NEW_WORDS = frozenset({"добавить", "добавить новые", "новые", "обновить", "refresh", "add", "new"})
# How many calendar weeks "/vote добавить" reads, ending with the week in progress (and
# what "/vote собрать" read before it asked for dates -- its "Прошлая и эта" period). Two,
# because the vote is run around the turn of the week: on a Monday the works are all in
# the week just ended, on a Sunday in the week still running, and a work posted late on
# Sunday or early on Monday belongs to whichever vote is being put together. One window
# over both means the moderator sees everything and admits what belongs, instead of
# having to know which week to ask for. Everything collected arrives pending (see
# voting.Poll.approved), so the wider window can never put a work in front of voters.
VOTE_COLLECT_WEEKS = 2
# "Собрать все заявки" asks WHICH DAYS first: a calendar in the DM (from, then till, or a
# ready-made period), then a confirmation naming the dates and whatever already-collected
# work falls outside them -- and the poll then holds exactly the works posted in those
# days. Every button carries the dates picked so far, so the picker holds no server state
# and survives a restart. "/vote собрать 28.09 05.10" typed out skips the calendar.
VOTE_DATE_CALLBACK_PREFIX = "votedate"
# WHICH HASHTAG the collect reads is chosen on the picker's first screen too: #итогинедели
# unless the administrator picks a thematic contest's own tag ("🏷 Хэштег"). A tag picked
# once is remembered (voting.remember_theme) and offered as a button after that; a new one
# is typed in answer to VOTE_HASHTAG_PROMPT, or straight into the command:
# "/vote собрать #аниме 🌸 Лучший аниме-покрас 28.09 05.10". The picker's buttons carry
# the tag's six-character slug rather than the tag, which would not fit in 64 bytes.
VOTE_HASHTAG_PROMPT = "Пришли хэштег конкурса ответом на это сообщение."
# How many remembered themes the hashtag screen offers as buttons, newest first.
VOTE_THEMES_SHOWN = 8
# The longest span the picker will collect. A collect downloads every nomination's photos,
# and one mis-tapped month a year back would be minutes of scanning and hundreds of
# downloads; a contest is a week or two.
VOTE_COLLECT_MAX_DAYS = 31
# Opens the moderation screen (admit toggles, live counts, closing the vote) explicitly,
# as opposed to bare "/vote" -- which now always opens the plain ballot, even for an
# administrator, so admitting entries never blocks an admin from casting their own vote.
VOTE_MODERATE_WORDS = frozenset({"выбрать", "модерация", "moderate", "admin"})
# Deletes the current poll outright -- entries, votes, admitted flags, downloaded photos
# -- so the next "/vote собрать" starts genuinely fresh. Destructive and irreversible, so
# it goes through the same tap-to-confirm inline button as everything else that deletes
# real data (see VOTE_CLEAR_CALLBACK_PREFIX below), rather than firing on the word alone.
VOTE_CLEAR_WORDS = frozenset({"очистить", "сброс", "clear", "reset"})
VOTE_CLEAR_CALLBACK_PREFIX = "voteclear"
VOTE_OPEN_BUTTON_TEXT = "🗳 Открыть голосование"
# "/vote chat" -- drafts an announcement (custom text + the vote button) for posting
# somewhere. Asks for the text via the same force-reply convention as every other
# short text-entry flow in this file (badge_flows, cabinet_flows), rather than trying to
# read a message-after-the-command, since that has no natural end and would swallow
# whatever the admin says next in the DM.
VOTE_CHAT_WORDS = frozenset({"chat", "объявление", "announce"})
# "/vote картинка" -- renders the standings as one tall picture (vote_image.py) and sends
# it back as a FILE. Admin-only like everything else that reads the whole poll, and
# deliberately not offered to voters: it shows every vote count at once, which is exactly
# what the page withholds from somebody who hasn't voted yet.
VOTE_IMAGE_WORDS = frozenset({"картинка", "картинку", "изображение", "image", "png"})
# "/vote месяц" -- «Лучшая работа месяца»: three votes (bronze, silver, gold) between the
# weeks' third, second and first places, built from their records in the Hall of Fame
# (vote_monthly.py). A screen in the DM picks the month -- this one or the one before --
# and the weeks; its "Создать" makes all three rounds, which the page shows together.
# "/vote месяц 10.2026" opens a given month. Every button carries the month, the ticked
# weeks as a bit mask and a fingerprint of the list they were ticked on, so the screen
# holds no server state.
VOTE_MONTH_WORDS = ("итоги месяца", "месяц", "month")
VOTE_MONTH_CALLBACK_PREFIX = "votemonth"
VOTE_CHAT_FLOW_TTL_SECONDS = 10 * 60
# The draft is written in the admin's DM but is almost never meant to stay there, so the
# finished text is not sent anywhere until they say where it goes: the main chat, the
# second group (VOTE_ANNOUNCE_EXTRA_CHAT), or both. That choice is what keeps a /vote chat
# flow alive past its own text step -- the text has to survive in memory until the button
# is pressed, so unlike every other force-reply flow here the entry is popped on the
# button, not on the reply.
VOTE_CHAT_DEST_CALLBACK_PREFIX = "votechatdest"
# "dm" is everybody who has the bot started (bot_users.py), each in their own DM. It asks
# once more before anything goes out -- "dmyes" -- because that is hundreds of messages
# nobody can take back, where a group post is one the admin can delete.
VOTE_CHAT_DESTINATIONS = ("main", "extra", "both", "dm", "dmyes", "cancel", "buttons", "nobuttons")
# "/vote люди" -- the list of who has the bot started and who blocked it (bot_users.py),
# with the check that finds the people who started it before the list existed ("/vote
# проверить"). DM and admin-only like the rest of the panel: it names people.
VOTE_PEOPLE_WORDS = frozenset({"люди", "кто", "подписчики", "people", "users"})
VOTE_CHECK_WORDS = frozenset({"проверить", "проверка", "check"})
# "/vote админам" -- a plain message to the administrators, in their DMs: text, or a
# picture with or without a caption. No vote button: it is a note between the people who
# run the chat, not an announcement. Drafted through the same force-reply flow as
# "/vote chat" (tagged with this system), then previewed exactly as it will arrive.
VOTE_ADMINS_WORDS = frozenset({"админам", "админы", "admins"})
ADMIN_NOTICE_SYSTEM = "admins"
# "/broadcast" (broadcast.py): the same draft as "/vote chat" -- text, a picture or an
# album, to the chat, the second group, both or everybody's DM -- without the vote button.
# Between the text and the preview it asks for the admin's own link buttons ("buttons":
# a force-reply for them, "nobuttons": none). Real chat administrators and the owner
# only, like /admin itself: a badge delegate may announce a vote, not mail anything at all.
BROADCAST_COMMANDS = broadcast.COMMANDS
BROADCAST_SYSTEM = "broadcast"
VOTE_ADMINS_CALLBACK_PREFIX = "voteadmins"
VOTE_ADMINS_ACTIONS = ("send", "cancel")
# A Telegram message's own length limit, less a margin: past it the list of people goes
# as a file instead of a message.
BOT_USERS_LIST_INLINE_LIMIT = 3900
# Buttons on an administrator's bare-/vote status message for собрать/chat/картинка/
# очистить -- unlike "Открыть голосование"/"Модерация", those are bot ACTIONS, not Mini
# App pages, so they can't be a web_app button; tapping one runs the exact same code path
# as typing the command (see handle_vote_action_callback), just via a synthetic message.
# ---------------------------------------------------------------- the arena (v2)
#
# The second voting system: head-to-head duels instead of a grid ballot (arena.py,
# arena_core.py, arena_web.py). It shares this file's admin/membership checks and the web
# server's port, and NOTHING else -- separate storage, separate media, separate moderation,
# separate commands. Both can run in the same week; neither can break the other.
# Spelled "/vote2" and nothing else. "/arena" and "/арена" used to reach this system and
# now belong to the pet game (pets.py) -- the name was reassigned deliberately, and the
# voting system it used to open is unchanged underneath, only re-spelled. Old chat posts
# still carry a "?start=arena" deep link, which is why that payload keeps pointing here
# (see _dispatch_update): a button already sitting in the group must not start opening a
# different feature than the message around it describes.
ARENA_COMMANDS = ("/vote2", "/голосование2")
ARENA_COLLECT_WORDS = frozenset({"собрать", "обновить", "collect", "refresh"})
ARENA_MODERATE_WORDS = frozenset({"выбрать", "модерация", "moderate", "admin"})
ARENA_IMPORT_WORDS = frozenset({"импорт", "import", "изv1", "изv1"})
ARENA_RESULTS_WORDS = frozenset({"итоги", "результаты", "standings", "results"})
ARENA_CLEAR_WORDS = frozenset({"очистить", "сброс", "clear", "reset"})
# "/vote2 chat" -- the arena's own announcement, drafted and posted through the SAME flow
# v1's uses (vote_chat_flows, tagged with which system asked for it). The two systems keep
# their data apart; a composer that asks for a line of text and offers two groups to post
# it into is not either system's data, and two copies of it would drift.
ARENA_CHAT_WORDS = frozenset({"chat", "объявление", "announce"})
ARENA_OPEN_BUTTON_TEXT = "⚔️ Открыть арену"
# Buttons on the /vote2 status message, same synthetic-message trick as VOTE_ACTIONS.
ARENA_ACTION_CALLBACK_PREFIX = "arenaaction"
ARENA_ACTIONS = {
    "collect": "/vote2 собрать",
    "import": "/vote2 импорт",
    "chat": "/vote2 chat",
    "results": "/vote2 итоги",
    "clear": "/vote2 очистить",
}

# ------------------------------------------------------------- nominations (v3, a test)
#
# The week's works voted on in named nominations, one tab each (nominations.py,
# nominations_web.py). It votes apart from /vote -- its own storage, its own copies of the
# photos, its own lock, routes and commands -- but offers the works /vote COLLECTED: one
# collection for both, synced read-only (nominations.sync_from_v1). It writes nothing of v1's.
#
# Spelled "/vote3" for the same reason "/vote2" is spelled that way. It must be routed
# BEFORE VOTE_COMMANDS: "/vote3" starts with "/vote", and the v1 handler would take it.
NOMINATIONS_COMMANDS = ("/vote3", "/голосование3")
NOMINATIONS_COLLECT_WORDS = frozenset({"собрать", "обновить", "collect", "refresh"})
NOMINATIONS_IMPORT_WORDS = frozenset({"импорт", "import", "взять", "изv1"})
NOMINATIONS_MODERATE_WORDS = frozenset({"выбрать", "настроить", "модерация", "moderate", "admin"})
NOMINATIONS_RESULTS_WORDS = frozenset({"итоги", "результаты", "standings", "results"})
NOMINATIONS_CLEAR_WORDS = frozenset({"очистить", "сброс", "clear", "reset"})
# The confirmation is a word on the end rather than a separate callback flow: clearing
# takes the contest and its photos off the page, so it is asked first, and the button that
# answers simply replays the command with the confirmation spelled out.
NOMINATIONS_CLEAR_CONFIRM_WORDS = frozenset({"очистить да", "clear yes"})
NOMINATIONS_OPEN_BUTTON_TEXT = "🏷 Открыть номинации"
NOMINATIONS_UNAVAILABLE_NOTICE = (
    "Номинации сейчас недоступны — чиню. Основное голосование (/vote) работает как обычно."
)
NOMINATIONS_ACTION_CALLBACK_PREFIX = "nomaction"
NOMINATIONS_ACTIONS = {
    "collect": "/vote3 собрать",
    "import": "/vote3 импорт",
    "results": "/vote3 итоги",
    "clear": "/vote3 очистить",
    "clearyes": "/vote3 очистить да",
}

# ------------------------------------------------------------ the Hall of Fame (/hall)
#
# «Доска почёта»: every closed /vote contest -- the weekly one and the thematic ones -- with
# its whole field, the artists' pages and their badges (hall_of_fame.py, hall_web.py at
# /hall on the voting server). A contest is recorded when its vote is closed; "/hall
# импорт" (DM, administrators) brings in the weeks announced before the hall existed.
HALL_COMMANDS = ("/hall", "/зал", "/доска")
HALL_IMPORT_WORDS = frozenset({"импорт", "import", "история", "history"})
HALL_OPEN_BUTTON_TEXT = "🏆 Доска почёта"
HALL_ACTION_CALLBACK_PREFIX = "hallaction"
HALL_ACTIONS = {"import": "/hall импорт", "contests": "/hall конкурсы"}
# Saying after the fact what a recorded contest was -- a week recorded as "Итоги недели"
# that was really #МассПокрас. "/hall конкурсы" lists the contests as buttons; a tap asks
# for the hashtag and title (HALL_THEME_PROMPT, answered by a reply, matched by the
# contest's code on its last line, so nothing is held in memory). Typed in one go:
# "/hall тема 2026-W40 #МассПокрас 🎨 МассПокрас". "#итогинедели" makes it weekly again.
HALL_CONTESTS_WORDS = frozenset({"конкурсы", "конкурс", "contests"})
HALL_THEME_WORDS = ("тема", "theme")
HALL_THEME_CALLBACK_PREFIX = "halltheme"
HALL_THEME_PROMPT = "✏️ Пришли хэштег этого конкурса ответом на это сообщение."
HALL_THEME_CODE = re.compile(r"Код конкурса: ([A-Za-z0-9_.-]+)\s*$")
HALL_CONTEST_BUTTONS = 20

# "/backup" (DM; real chat administrators and the owner, not delegates -- the zip holds
# every ballot, which is the vote-statistics screen's gate for the same reason): a zip of
# the whole voting history, sent as a file (backup.py). One also goes to BACKUP_CHAT_ID
# after every closed vote when that is set.
BACKUP_COMMANDS = ("/backup", "/бэкап")

VOTE_ACTION_CALLBACK_PREFIX = "voteaction"
VOTE_ACTIONS = {
    "collect": "/vote собрать",
    "collectnew": "/vote добавить",
    # The "за прошлую неделю" button of status messages sent before собрать read both weeks
    # at once. Kept so tapping one of those still collects, rather than doing nothing.
    "collectprev": "/vote собрать",
    "chat": "/vote chat",
    "image": "/vote картинка",
    # Same command with the column count on the end -- see _vote_image_columns. A separate
    # button rather than a setting, because "how wide" is the only choice the picture has
    # and a button that renders it is shorter than a menu that asks first.
    "image4": "/vote картинка 4",
    "clear": "/vote очистить",
    "month": "/vote месяц",
    "people": "/vote люди",
    "check": "/vote проверить",
    "admins": "/vote админам",
}

# "Закрыть голосование и объявить победителя" in the Mini App no longer announces anything
# by itself. It closes the poll and records the winner exactly as before, but what the
# admin then gets is a DRAFT in their DM with the bot -- the results text on its own --
# and three buttons:
#
#   Редактировать -- a force-reply prompt whose answer replaces the text; repeatable
#   Отправить     -- posts the text straight into the main chat, no destination picker
#                    (unlike "/vote chat": the results always belong in the chat)
#   Отмена        -- posts nothing at all; the poll stays CLOSED and the results stay saved
#
# The results text is the one message a week whose wording the admin actually cares about,
# which is the whole reason nothing reaches the chat until they say so.
VOTE_RESULT_CALLBACK_PREFIX = "voteresult"
VOTE_RESULT_ACTIONS = ("edit", "send", "cancel")
# Deliberately far longer than VOTE_CHAT_FLOW_TTL_SECONDS: rewriting the week's results is
# a "let me think about the wording" job, not a one-line announcement, and nothing is
# racing it -- the poll is already closed and the results are already on disk by the time
# this draft appears, so an expired flow costs the admin their wording, never the result.
VOTE_RESULT_FLOW_TTL_SECONDS = 60 * 60

# Registered with Telegram so the client shows a tappable ☰ Menu next to the input field
# -- the point being that nobody has to know a command exists in order to use the bot.
# Deliberately excludes the admin-only DM commands (/badge, /weekwinner, /deletepokras):
# advertising them to all 190 members would invite a wave of "нужны права администратора".
PRIVATE_CHAT_COMMANDS = (
    {"command": "arena", "description": "Арена: клетка, существо, бои"},
    {"command": "quests", "description": "Квесты: задания на покрас и награды"},
    {"command": "testfight", "description": "Тестовый случайный бой"},
    {"command": "cabinet", "description": "Личный кабинет"},
    {"command": "stat", "description": "Моя статистика"},
    {"command": "works", "description": "Все мои работы (#япокрасил)"},
    {"command": "top", "description": "Рейтинг чата"},
    {"command": "shop", "description": "Магазин"},
    {"command": "tree", "description": "Наше дерево ЕПХ"},
    {"command": "vote", "description": "Голосование за итоги недели"},
    {"command": "hall", "description": "Доска почёта: победители и их работы"},
    {"command": "pet", "description": "Моё существо"},
)
GROUP_CHAT_COMMANDS = (
    {"command": "arena", "description": "Арена: клетка, существо, бои"},
    {"command": "quests", "description": "Квесты: задания на покрас и награды"},
    {"command": "testfight", "description": "Тестовый случайный бой"},
    {"command": "stat", "description": "Моя статистика"},
    {"command": "works", "description": "Все мои работы (#япокрасил)"},
    {"command": "top", "description": "Рейтинг чата"},
    {"command": "shop", "description": "Магазин"},
    {"command": "tree", "description": "Наше дерево ЕПХ"},
    {"command": "vote", "description": "Голосование за итоги недели"},
    {"command": "hall", "description": "Доска почёта: победители и их работы"},
    {"command": "pet", "description": "Моё существо"},
    {"command": "duel", "description": "Вызвать существо на дуэль"},
    {"command": "seabattle", "description": "Морской бой: вызвать соперника"},
)

# Commands that only open the pet game. Left out of the ☰ lists while it is switched off
# (GAME_ENABLED=0): a menu entry that answers "closed" is clutter. /quests stays.
GAME_ONLY_COMMANDS = frozenset({"arena", "testfight", "pet", "duel"})


def bot_menu_commands(
    commands, open_game: bool | None = None, open_shop: bool | None = None,
    open_seabattle: bool | None = None,
) -> list[dict]:
    """`commands` as the ☰ menu should list them right now: without the game, the shop
    or Морской бой while each is switched off."""
    hidden = set()
    if not (game_open() if open_game is None else open_game):
        hidden |= GAME_ONLY_COMMANDS
    if not (shop_open() if open_shop is None else open_shop):
        hidden.add("shop")
    if not (seabattle_open() if open_seabattle is None else open_seabattle):
        hidden.add("seabattle")
    return [c for c in commands if c["command"] not in hidden]


# An unhandled DM gets the menu back instead of silence -- see maybe_send_menu. The
# cooldown only stops a burst of messages producing a wall of identical menus; set it to
# 0 to answer literally every message.
MENU_FALLBACK_COOLDOWN_SECONDS = 60
# Same ten-minute window the badge flows use: only the two force-reply steps (setting a
# title, sending coins) need server-side state at all -- every button in the cabinet
# carries its own owner id, so navigation itself survives a restart.
CABINET_FLOW_TTL_SECONDS = 10 * 60
CABINET_DM_ONLY_NOTICE = "Личный кабинет работает в личке с ботом: напиши мне /cabinet."


def _display_name(user: dict | None) -> str:
    if not user:
        return "Unknown"
    parts = [user.get("first_name"), user.get("last_name")]
    name = " ".join(p for p in parts if p)
    if name:
        return name
    if user.get("username"):
        return f"@{user['username']}"
    return f"id{user.get('id')}"




def _badge_callback_data(action: str, flow_id: str, badge_id: str | None = None) -> str:
    parts = [BADGE_CALLBACK_PREFIX, action, flow_id]
    if badge_id:
        parts.append(badge_id)
    return ":".join(parts)


def _badge_menu_keyboard(flow_id: str) -> dict:
    """The root badge menu. One definition, shown both by /badge and by every Назад --
    two copies would drift the moment a sixth action is added."""
    return {
        "inline_keyboard": [
            [{"text": BADGE_CREATE_BUTTON_TEXT, "callback_data": _badge_callback_data("create", flow_id)}],
            [{"text": BADGE_RENAME_BUTTON_TEXT, "callback_data": _badge_callback_data("renlist", flow_id)}],
            [{"text": BADGE_GIVE_BUTTON_TEXT, "callback_data": _badge_callback_data("list", flow_id)}],
            [{"text": BADGE_GIVE_QUIET_BUTTON_TEXT, "callback_data": _badge_callback_data("listq", flow_id)}],
            [{"text": BADGE_REVOKE_BUTTON_TEXT, "callback_data": _badge_callback_data("revlist", flow_id)}],
            [{"text": BADGE_DELETE_BUTTON_TEXT, "callback_data": _badge_callback_data("dellist", flow_id)}],
        ]
    }


def _badge_back_row(flow_id: str) -> list[dict]:
    """The Назад row appended to every screen below the root."""
    return [{"text": BADGE_BACK_BUTTON_TEXT, "callback_data": _badge_callback_data("menu", flow_id)}]


def _reset_badge_flow_step(flow: dict) -> None:
    """Forgets what the current step had gathered, so Назад really goes back.

    Without this, leaving the "give" step half-done and choosing Удалить would still be
    carrying a selected badge and a recipient, and the next confirmation would act on
    them."""
    flow["awaiting"] = None
    flow["selected_badge_id"] = None
    flow["prompt_message_id"] = None
    flow["silent"] = False
    flow.pop("revoke_user_ids", None)
    flow.pop("revoke_name", None)
    # `target` is a preset recipient (/badge in reply to somebody). It belongs to the flow
    # as a whole rather than to a step, so it survives -- going back to the menu must not
    # silently turn "give this badge to Петя" into "give this badge to nobody in particular".


def _parse_badge_recipients(text: str) -> list[str]:
    """Split one force-reply into the names it lists.

    Separators are commas, semicolons and newlines -- deliberately NOT spaces: plenty of
    members are tracked under a two-word display name ("Алексей Белявский"), and splitting
    on whitespace would go looking for two people who do not exist. Repeats are dropped
    case-insensitively (and ignoring a leading @) so pasting a list twice still awards
    once, which matters because the confirmation reports a count.
    """
    seen = set()
    names = []
    for chunk in re.split(r"[,;\n]+", text or ""):
        name = chunk.strip()
        if not name:
            continue
        key = name.lower().lstrip("@")
        if key in seen:
            continue
        seen.add(key)
        names.append(name)
    return names


def _parse_badge_callback(data: str) -> tuple[str, str, str | None] | None:
    parts = (data or "").split(":")
    if len(parts) not in (3, 4) or parts[0] != BADGE_CALLBACK_PREFIX:
        return None
    return parts[1], parts[2], parts[3] if len(parts) == 4 else None


def _new_badge_flow(chat_id, admin_chat_id, entry, admin, target=None) -> dict:
    """The scratch space one badge menu works in. Carries no authority of its own.

    Every callback and every force-reply re-checks `_can_manage_chat` against the chat
    being managed, so nothing here decides who may do what -- it only remembers which
    step the admin is on and what they have picked so far.
    """
    return {
        "created_at": time.monotonic(),
        "chat_id": chat_id,
        "admin_chat_id": admin_chat_id,
        "entry": entry,
        "admin_id": (admin or {}).get("id"),
        "admin_name": _display_name(admin or {}),
        "target": target,
        "awaiting": None,
        "selected_badge_id": None,
        "prompt_message_id": None,
        # Set when the admin enters the give step, by which button they used. Defaults to
        # announcing: a flow that somehow reached the award without passing through either
        # button behaves the way it always did.
        "silent": False,
    }


def _restart_badge_flow(flow: dict) -> None:
    """Back to the root menu with nothing half-chosen, and the clock wound back.

    Finishing an action used to DELETE the flow, which killed the menu it was reached
    from: create a badge, then press anything on the same message, and the answer was
    "Меню устарело или принадлежит другому администратору" -- for a menu the admin was
    looking at, had just used, and owned. A menu is a place you do several things from.
    """
    flow["created_at"] = time.monotonic()
    _reset_badge_flow_step(flow)
    # The recipient goes too. It survives a plain Назад on purpose (see
    # _reset_badge_flow_step), but an award that has already been handed over must not
    # leave the next one silently aimed at the same person.
    flow["target"] = None


def _badge_flow(
    badge_flows: dict[str, dict],
    flow_id: str,
    chat_id: int,
    admin_id: int,
    *,
    admin: dict | None = None,
    admin_chat_id=None,
    entry: str | None = None,
) -> dict | None:
    """The flow behind one menu, rebuilt in place when it is not there any more.

    The state is in memory and nothing else, so it does not survive a restart -- and a
    deploy therefore used to turn every badge menu anybody had open into a dead one. The
    ten-minute TTL did the same to an admin who came back from lunch. Neither is a reason
    to refuse: the flow holds no permission, only a half-finished step, and losing that
    costs the admin one tap on the menu they are already looking at.

    Reviving keeps the SAME flow_id, which is what the buttons on screen already say, so
    an old message keeps working instead of having to be sent again. `admin_chat_id` and
    `entry` are needed to rebuild one; without them a missing flow is still a dead end.
    """
    flow = badge_flows.get(flow_id)
    if flow is not None and time.monotonic() - flow["created_at"] > BADGE_FLOW_TTL_SECONDS:
        badge_flows.pop(flow_id, None)
        flow = None
    if flow is None:
        if admin_chat_id is None or entry is None or not admin_id:
            return None
        flow = badge_flows[flow_id] = _new_badge_flow(
            chat_id, admin_chat_id, entry, admin or {"id": admin_id},
        )
        return flow
    if flow["chat_id"] != chat_id or flow["admin_id"] != admin_id:
        return None
    return flow


# Who the latest administrator list named, per chat, as strings. Only so the cabinet can
# decide whether to DRAW «🛠 Админка» without a Telegram round trip per render (see
# _shows_admin_panel_button) -- never a permission: the panel asks Telegram itself.
_SEEN_CHAT_ADMIN_IDS: dict = {}


async def _is_chat_admin(api: TelegramBotAPI, chat_id: int, user_id: int) -> bool:
    try:
        administrators = await api.get_chat_administrators(chat_id)
    except ChatSummaryError:
        return False
    ids = [(member.get("user") or {}).get("id") for member in administrators]
    _SEEN_CHAT_ADMIN_IDS[chat_id] = frozenset(str(i) for i in ids if i is not None)
    return any(i == user_id for i in ids)


_CHAT_MEMBER_STATUSES = frozenset({"creator", "administrator", "member"})


async def _is_chat_member(api: TelegramBotAPI, chat_id: int, user_id: int) -> bool:
    """Whether this user is currently a member of the chat -- the "подписчики" snapshot
    for /vote's statistics. See vote_eligibility.in_chat for why "restricted" is not
    enough on its own: trusting the status alone would count a departed user."""
    try:
        member = await api.get_chat_member(chat_id, user_id)
    except ChatSummaryError:
        # A user who never joined makes Telegram return an error here, same as a
        # transient API failure -- either way, failing closed beats counting a
        # non-member as one.
        return False
    return vote_eligibility.in_chat(member)


# getChatMember's errors that mean "no such member" rather than "could not ask".
_NO_SUCH_MEMBER = re.compile(r"user not found|member not found|participant_id_invalid", re.I)

# One JoinLog per voting member chat and storage place, for the life of the process: it
# reads its file once and answers from memory after that.
_VOTE_JOIN_LOGS: dict[Path, "vote_eligibility.JoinLog"] = {}


def _vote_join_log(chat_ref: str) -> "vote_eligibility.JoinLog":
    """The recent joins of `chat_ref` (Папка художников), as the bot saw them happen --
    beside the polls, one level down so voting.latest_poll's glob never meets it."""
    path = voting._voting_dir() / "joins" / f"{voting._poll_key(chat_ref)}.json"
    log = _VOTE_JOIN_LOGS.get(path)
    if log is None:
        log = _VOTE_JOIN_LOGS[path] = vote_eligibility.JoinLog(path)
    return log


async def _note_vote_member_update(
    cfg, update: dict, home_chat_ref: str | None, known_chat_ids: dict, log=print,
) -> None:
    """One chat_member update: if it is Папка художников gaining or losing somebody, the
    JoinLog writes it down -- the join date the voting rule needs and the Bot API
    otherwise never gives. Every other chat's updates are of no interest here."""
    chat_ref = getattr(cfg, "vote_member_chat", None) or home_chat_ref
    chat = update.get("chat")
    if not vote_eligibility.matches_chat(chat, chat_ref, known_chat_ids.get(chat_ref or "")):
        return
    change = await asyncio.to_thread(_vote_join_log(chat_ref).note, update)
    if change:
        user = (update.get("new_chat_member") or {}).get("user") or {}
        log(f"[vote] {user.get('username') or user.get('id')} {change} {chat_ref}")


async def _check_vote_join_watch(api: TelegramBotAPI, chat_ref: str | None, bot_id, log=print) -> None:
    """Says once, at startup, whether the bot can see who joins `chat_ref`: Telegram sends
    joins and leaves only to an administrator bot. Without that, voting still requires
    membership, but the day's wait has nothing to measure from -- worth a line in the
    log rather than a silent gap."""
    if not chat_ref or not (chat_ref.startswith("@") or chat_ref.lstrip("-").isdigit()):
        return
    try:
        me = await api.get_chat_member(chat_ref, bot_id)
    except Exception as e:  # noqa: BLE001 -- a startup note, never a startup failure
        log(f"[vote] could not check the bot's rights in {chat_ref}: {e}")
        return
    if (me or {}).get("status") in ("administrator", "creator"):
        log(f"[vote] watching who joins {chat_ref}: the 24-hour voting rule is on")
    else:
        log(f"[vote] ⚠️ the bot is not an administrator of {chat_ref}, so Telegram does not "
            f"tell it who joins: voting checks membership only, not the 24 hours")


async def _vote_verdict(
    api: TelegramBotAPI, telethon_client, chat_ref: str | None, user: dict,
    known_chat_ids: dict, log=print,
) -> "vote_eligibility.Verdict":
    """Whether this person may cast a ballot in any of the votes -- a member of `chat_ref`
    (Папка художников, cfg.vote_member_chat) for at least vote_eligibility.MIN_MEMBERSHIP
    -- and, as part of the same answer, whether they are a member at all (the snapshot a
    ballot records). Membership is getChatMember's; the join date is the JoinLog's, and
    no join written down means a member from before the bot was watching. Fails closed
    on membership: a chat that cannot be asked refuses the ballot as unverified."""
    user_id = user.get("id")
    if not chat_ref or user_id is None:
        return vote_eligibility.Verdict(is_member=False, reason=vote_eligibility.UNVERIFIED)
    # An @username or a numeric id is a chat id the Bot API takes as it is; anything else
    # (the home chat's own reference, when no member chat is configured) is resolved.
    if chat_ref.startswith("@") or chat_ref.lstrip("-").isdigit():
        bot_chat_id = chat_ref
    else:
        bot_chat_id = await _resolve_chat_id(telethon_client, chat_ref, known_chat_ids, log=log)
        if bot_chat_id is None:
            log(f"[bot_listener] vote eligibility: could not resolve '{chat_ref}'.")
            return vote_eligibility.Verdict(is_member=False, reason=vote_eligibility.UNVERIFIED)
    try:
        member = await api.get_chat_member(bot_chat_id, user_id)
    except ChatSummaryError as e:
        if not _NO_SUCH_MEMBER.search(str(e)):
            # The bot cannot ask at all (not in that chat, say): telling everybody "join
            # first" would be wrong, and the log is where the owner finds out why.
            log(f"[bot_listener] vote eligibility: getChatMember in {chat_ref} failed: {e}")
            return vote_eligibility.Verdict(is_member=False, reason=vote_eligibility.UNVERIFIED)
        member = None
    joined_at = None
    if vote_eligibility.in_chat(member):
        try:
            joined_at = await asyncio.to_thread(_vote_join_log(chat_ref).joined_at, user_id)
        except Exception as e:  # noqa: BLE001 -- an unreadable log is "no join written down"
            log(f"[vote] could not read the join log for {chat_ref}: {e}")
    return vote_eligibility.judge(member, joined_at)


async def _can_manage_chat(
    api: TelegramBotAPI, chat_id: int, user: dict | None, entry: str | None = None
) -> bool:
    """Who may create and award custom badges from a DM.

    Three routes: a Telegram administrator of the home chat, a hardcoded delegate
    (PRIVILEGED_MANAGEMENT_USERNAMES), or somebody an administrator delegated at runtime
    with /badgeadmin (stats.is_badge_manager). The last one is checked first because it
    is a local file read, while the admin check is a Telegram round trip.
    """
    user = user or {}
    user_id = user.get("id")
    if entry and user_id and stats.is_badge_manager(entry, user_id):
        return True
    username = (user.get("username") or "").strip().lstrip("@").lower()
    if username in PRIVILEGED_MANAGEMENT_USERNAMES:
        return True
    return bool(user_id and await _is_chat_admin(api, chat_id, user_id))


def _is_privileged_username(user: dict | None) -> bool:
    """Whether this person is a hardcoded delegate (PRIVILEGED_MANAGEMENT_USERNAMES).

    Split out so it can be checked ON ITS OWN, and FIRST, wherever an admin gate sits in
    front of work that needs no chat at all. The full gate below has to resolve the home
    chat's id before it can ask Telegram for the administrator list, and resolving goes
    through the Telethon session -- which, when unwell, waits instead of failing. For a
    button whose entire job is to write a message back into the DM it is already in, that
    round trip was the only thing that could go wrong, and it did.
    """
    username = ((user or {}).get("username") or "").strip().lstrip("@").lower()
    return username in PRIVILEGED_MANAGEMENT_USERNAMES


async def _is_chat_admin_or_privileged(
    api: TelegramBotAPI, chat_id: int, user: dict | None
) -> bool:
    """Who may DELEGATE badge management. Deliberately excludes the delegates themselves:
    a badge manager can hand out badges, not hand out the right to hand out badges."""
    if _is_privileged_username(user):
        return True
    user_id = (user or {}).get("id")
    return bool(user_id and await _is_chat_admin(api, chat_id, user_id))


async def handle_badge_command(
    api: TelegramBotAPI,
    message: dict,
    entry: str | None,
    admin_chat_id: int | None,
    badge_flows: dict[str, dict],
) -> None:
    """Start an admin-bound custom-badge flow in a private chat with the bot."""
    chat = message["chat"]
    dm_chat_id = chat["id"]
    admin = message.get("from") or {}
    admin_id = admin.get("id")
    # Management commands are deliberately silent in a group. Apart from keeping the
    # admin UI private, this prevents command/menu clutter in the public chat.
    if chat.get("type") != "private":
        return
    if entry is None or admin_chat_id is None:
        await api.send_message(
            dm_chat_id,
            "Не настроен единственный основной чат для управления значками.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return
    if not admin_id or not await _can_manage_chat(api, admin_chat_id, admin, entry):
        await api.send_message(
            dm_chat_id,
            "Создавать и выдавать значки могут только администраторы чата.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return

    flow_id = uuid.uuid4().hex[:10]
    badge_flows[flow_id] = _new_badge_flow(dm_chat_id, admin_chat_id, entry, admin)
    await api.send_message(
        dm_chat_id,
        "🏅 Управление значками\nРаботает только в этой личной переписке.",
        reply_to_message_id=message["message_id"],
        reply_markup=_badge_menu_keyboard(flow_id),
        parse_mode=None,
    )


async def _award_badge_from_flow(
    api: TelegramBotAPI,
    flow: dict,
    badge_id: str,
    targets: dict | list[dict],
    reply_to_message_id: int | None,
    log=print,
    missing: list[str] | None = None,
) -> None:
    """Award one badge to one or more members.

    However many recipients there are, the admin gets ONE summary and the group gets ONE
    announcement -- handing a badge to eight people must not post eight messages. A single
    dict is still accepted so the preset-target path reads unchanged.

    `flow["silent"]` skips the group announcement entirely (the 🤫 button). The admin's own
    confirmation is never silenced: it is the only thing telling them the award landed.
    `missing` are names that resolved to nobody; they are reported alongside rather than
    discarding the recipients that did resolve.
    """
    if isinstance(targets, dict):
        targets = [targets]
    badge = None
    awarded, already = [], []
    results = await asyncio.to_thread(stats.give_custom_badges, flow['entry'], badge_id, targets,
                                      flow['admin_id'], flow['admin_name'], stack=True)
    for target, (badge, newly_awarded, count) in zip(targets, results):
        # A human pressing this button means "another one", so this is the ONE grant path
        # that stacks -- giving the same badge to somebody who already holds it now makes
        # it x2 rather than quietly doing nothing. The automatic awarders (quests, the
        # founder ceremony) deliberately do not pass this.
        target = {**target, "badge_count": count}
        (awarded if newly_awarded else already).append(target)

    def _with_count(target: dict) -> str:
        """One recipient, and how many of this badge they now hold if it is more than one.

        Written per recipient rather than once for the whole message: several people can
        be given the same badge in one go and end on different totals, so a single shared
        "x2" in the header would be wrong for everybody it did not describe.
        """
        count = int(target.get("badge_count", 1) or 1)
        return target["display_name"] + (f" (×{count})" if count > 1 else "")

    lines = []
    if awarded:
        who = ", ".join(_with_count(target) for target in awarded)
        lines.append(
            f"🎉 {who} получает значок {badge.label}!" if len(awarded) == 1
            else f"🎉 Значок {badge.label} получают ({len(awarded)}): {who}"
        )
    if already:
        who = ", ".join(target["display_name"] for target in already)
        lines.append(
            f"{who} уже имеет значок {badge.label}." if len(already) == 1
            else f"Уже имели значок ({len(already)}): {who}"
        )
    if missing:
        lines.append("Не нашёл в статистике: " + ", ".join(missing))
    if awarded and flow.get("silent"):
        lines.append("Без объявления в чате.")
    await api.send_message(
        flow["chat_id"],
        "\n".join(lines),
        reply_to_message_id=reply_to_message_id,
        parse_mode=None,
    )
    if awarded and not flow.get("silent"):
        await _announce_badge_in_chat(api, flow.get("admin_chat_id"), badge, awarded, log=log)


async def _announce_badge_in_chat(
    api: TelegramBotAPI, chat_id, badge, targets: dict | list[dict], log=print
) -> None:
    """Tell the group somebody was given a badge.

    A repeat award is announced too, and says which time it is. Badges stack now, so
    winning the same thing again is news rather than a duplicate message -- but three
    identical "получил значок" posts would read as a bug, so the count rides along with
    the name of whoever earned it. Several recipients can be on different counts, which is
    why it is written per person rather than once in the header.

    Best-effort: the badge is already recorded by the time this runs, so a failed send
    costs the announcement, never the badge.

    Sent as plain text with the @username inline rather than an HTML mention: a display
    name is user-controlled and would have to be escaped, and a plain @username is what
    actually notifies the person. Several recipients share one message, which still
    notifies each of them, rather than one message apiece.
    """
    if chat_id is None:
        return
    if isinstance(targets, dict):
        targets = [targets]
    if not targets:
        return
    names = []
    repeat = False
    for target in targets:
        username = (target.get("username") or "").lstrip("@")
        name = f"@{username}" if username else target.get("display_name", "Участник")
        count = int(target.get("badge_count", 1) or 1)
        if count > 1:
            repeat = True
            name += f" (×{count})"
        names.append(name)
    who = ", ".join(names)
    verb = "получил" if len(names) == 1 else "получили"
    if repeat:
        verb = "снова " + verb
    try:
        await api.send_message(
            chat_id,
            f"{who} {verb} уникальный значок: {badge.label}",
            parse_mode=None,
        )
    except Exception:
        log(f"[bot_listener] failed to announce a badge in the chat:\n{traceback.format_exc()}")


async def handle_badge_callback(
    api: TelegramBotAPI,
    callback: dict,
    badge_flows: dict[str, dict],
    *,
    admin_chat_id=None,
    entry: str | None = None,
) -> None:
    parsed = _parse_badge_callback(callback.get("data") or "")
    if parsed is None:
        return
    action, flow_id, badge_id = parsed
    callback_id = callback.get("id")
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    actor = callback.get("from") or {}
    flow = _badge_flow(
        badge_flows, flow_id, chat.get("id"), actor.get("id"),
        admin=actor, admin_chat_id=admin_chat_id, entry=entry,
    )
    if flow is None:
        await api.answer_callback_query(callback_id, "Это меню принадлежит другому администратору.")
        return
    if not await _can_manage_chat(api, flow["admin_chat_id"], actor, flow.get("entry")):
        await api.answer_callback_query(callback_id, "Нужны права администратора.")
        return

    await api.answer_callback_query(callback_id)
    if badge_id == stats.CURATOR_BADGE_ID:
        await api.send_message(flow['chat_id'], 'Этот значок больше не используется.',
            reply_markup=_badge_menu_keyboard(flow_id), parse_mode=None)
        return
    if action == "menu":
        # Every screen below the root comes back here. The step's half-finished state goes
        # with it, so the menu is a real starting point rather than the same dead end
        # wearing a different message.
        _reset_badge_flow_step(flow)
        flow["created_at"] = time.monotonic()  # navigating is using it -- don't time out
        await api.send_message(
            flow["chat_id"],
            "🏅 Управление значками",
            reply_to_message_id=message.get("message_id"),
            reply_markup=_badge_menu_keyboard(flow_id),
            parse_mode=None,
        )
        return

    if action == "create":
        flow["awaiting"] = "create_spec"
        prompt = await api.send_message(
            flow["chat_id"],
            "Ответьте на это сообщение: сначала эмодзи, затем название.\nНапример: 🎯 Меткий глаз"
            f"\n\n{BADGE_BACK_HINT}",
            reply_to_message_id=message.get("message_id"),
            reply_markup={"force_reply": True, "selective": True},
            parse_mode=None,
        )
        flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
        return

    # Both give buttons land here; they differ only in whether the award is announced in
    # the group, which the flow carries from this point on.
    if action in ("list", "listq"):
        flow["silent"] = action == "listq"
        badges = await asyncio.to_thread(stats.list_custom_badges, flow["entry"])
        if not badges:
            await api.send_message(
                flow["chat_id"],
                "Пока нет пользовательских значков. Сначала создайте первый.",
                reply_to_message_id=message.get("message_id"),
                reply_markup={"inline_keyboard": [_badge_back_row(flow_id)]},
                parse_mode=None,
            )
            return
        keyboard = [
            [{"text": badge.label, "callback_data": _badge_callback_data("give", flow_id, badge.badge_id)}]
            for badge in badges
        ]
        keyboard.append(_badge_back_row(flow_id))
        await api.send_message(
            flow["chat_id"],
            "Выберите значок (без объявления в чате):" if flow["silent"] else "Выберите значок:",
            reply_to_message_id=message.get("message_id"),
            reply_markup={"inline_keyboard": keyboard},
            parse_mode=None,
        )
        return

    if action == "give" and badge_id:
        if flow["target"]:
            await _award_badge_from_flow(
                api, flow, badge_id, flow["target"], message.get("message_id")
            )
            _restart_badge_flow(flow)
        else:
            flow["selected_badge_id"] = badge_id
            flow["awaiting"] = "target"
            prompt = await api.send_message(
                flow["chat_id"],
                "Ответьте на это сообщение именем или @username получателя.\n"
                "Можно сразу несколько — через запятую или с новой строки.\n"
                "Участник должен уже присутствовать в статистике основного чата."
                + ("\n\n🤫 Объявления в чате не будет." if flow.get("silent") else "")
                + f"\n\n{BADGE_BACK_HINT}",
                reply_to_message_id=message.get("message_id"),
                reply_markup={"force_reply": True, "selective": True},
                parse_mode=None,
            )
            flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
        return

    # Pick a badge for renaming or either of the two destructive actions.
    if action in ("renlist", "dellist", "revlist"):
        badges = await asyncio.to_thread(stats.list_custom_badges, flow["entry"])
        if action != "revlist":
            badges = [b for b in badges if b.badge_id != stats.CURATOR_BADGE_ID]
        if not badges:
            await api.send_message(
                flow["chat_id"], "Пока нет пользовательских значков.",
                reply_to_message_id=message.get("message_id"),
                reply_markup={"inline_keyboard": [_badge_back_row(flow_id)]},
                parse_mode=None,
            )
            return
        next_action = {"renlist": "rename", "dellist": "del", "revlist": "rev"}[action]
        prompt_text = {
            "renlist": "Какой значок переименовать?",
            "dellist": "Какой значок удалить совсем?",
            "revlist": "Какой значок забрать у участника?",
        }[action]
        await api.send_message(
            flow["chat_id"], prompt_text,
            reply_to_message_id=message.get("message_id"),
            reply_markup={"inline_keyboard": [
                [{"text": badge.label,
                  "callback_data": _badge_callback_data(next_action, flow_id, badge.badge_id)}]
                for badge in badges
            ] + [_badge_back_row(flow_id)]},
            parse_mode=None,
        )
        return

    if action == "rename" and badge_id:
        badge = next(
            (item for item in stats.list_custom_badges(flow["entry"]) if item.badge_id == badge_id),
            None,
        )
        if badge is None:
            await api.send_message(
                flow["chat_id"], "Этот значок уже удалён.",
                reply_to_message_id=message.get("message_id"),
                reply_markup={"inline_keyboard": [_badge_back_row(flow_id)]},
                parse_mode=None,
            )
            return
        flow["selected_badge_id"] = badge_id
        flow["awaiting"] = "rename_name"
        prompt = await api.send_message(
            flow["chat_id"],
            f"Текущее название: {badge.label}\n"
            "Ответьте на это сообщение тем, как значок должен выглядеть целиком, "
            "вместе с эмодзи — например: 🎖 Майор запаса.\n"
            "Только название — эмодзи останется прежним. Только эмодзи — останется название."
            f"\n\n{BADGE_BACK_HINT}",
            reply_to_message_id=message.get("message_id"),
            reply_markup={"force_reply": True, "selective": True},
            parse_mode=None,
        )
        flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
        return

    if action == "del" and badge_id:
        # Deleting a definition takes the badge away from everybody holding it, so the
        # count is spelled out before the second tap rather than discovered afterwards.
        badge = next(
            (item for item in stats.list_custom_badges(flow["entry"]) if item.badge_id == badge_id),
            None,
        )
        if badge is None:
            await api.send_message(
                flow["chat_id"], "Этот значок уже удалён.",
                reply_to_message_id=message.get("message_id"),
                reply_markup={"inline_keyboard": [_badge_back_row(flow_id)]},
                parse_mode=None,
            )
            return
        holders = stats.custom_badge_holder_count(flow["entry"], badge_id)
        note = f"\nСейчас он есть у {holders} чел. — у них он тоже пропадёт." if holders else ""
        await api.send_message(
            flow["chat_id"],
            f"Удалить значок {badge.label} совсем?{note}\nОтменить будет нельзя.",
            reply_to_message_id=message.get("message_id"),
            # The way OUT of an irreversible confirmation is a button too. Leaving only
            # "Да, удалить" meant the only way not to delete was to ignore the message,
            # which is a poor thing to ask of somebody who has just been told the action
            # cannot be undone.
            reply_markup={"inline_keyboard": [
                [{"text": "🗑 Да, удалить",
                  "callback_data": _badge_callback_data("delok", flow_id, badge_id)}],
                _badge_back_row(flow_id),
            ]},
            parse_mode=None,
        )
        return

    if action == "delok" and badge_id:
        deleted = await asyncio.to_thread(stats.delete_custom_badge, flow["entry"], badge_id)
        await api.send_message(
            flow["chat_id"],
            f"Значок {deleted.label} удалён." if deleted else "Этот значок уже удалён.",
            reply_to_message_id=message.get("message_id"),
            reply_markup=_badge_menu_keyboard(flow_id), parse_mode=None,
        )
        _restart_badge_flow(flow)
        return

    if action == "revone" and badge_id:
        # A badge picked from what the person actually holds (see _revoke_badge_from_flow).
        user_ids = flow.get("revoke_user_ids")
        if not user_ids:
            await api.send_message(
                flow["chat_id"], "Эта кнопка устарела — выбери «Забрать значок» заново.",
                reply_to_message_id=message.get("message_id"),
                reply_markup=_badge_menu_keyboard(flow_id), parse_mode=None,
            )
            return
        flow["created_at"] = time.monotonic()
        await _revoke_badge_from_flow(
            api, flow, flow_id, badge_id, user_ids, flow.get("revoke_name") or "участника",
            message.get("message_id"), offer_held=False,
        )
        return

    if action == "rev" and badge_id:
        flow["selected_badge_id"] = badge_id
        flow["awaiting"] = "revoke_target"
        prompt = await api.send_message(
            flow["chat_id"],
            "Ответьте на это сообщение именем или @username участника, у которого забрать значок."
            f"\n\n{BADGE_BACK_HINT}",
            reply_to_message_id=message.get("message_id"),
            reply_markup={"force_reply": True, "selective": True},
            parse_mode=None,
        )
        flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
        return


async def _revoke_badge_from_flow(api: TelegramBotAPI, flow: dict, flow_id: str, badge_id: str,
                                  user_ids: list, name: str, reply_to_message_id,
                                  offer_held: bool = True) -> None:
    """Takes one `badge_id` away from the person behind `user_ids` and says so in the DM.

    When they turn out not to hold it, the badges they DO hold come back as buttons
    instead of a dead end: an administrator who picked the wrong one of two look-alike
    badges, or whose award landed somewhere the lookup does not reach, can still take
    the right one off with one tap.

    Deliberately NOT announced in the group: an award is good news worth sharing, having
    one taken away is not something to publish about somebody.
    """
    revoked = await asyncio.to_thread(stats.revoke_custom_badge_from, flow["entry"], badge_id, user_ids)
    if revoked is not None:
        badge, _, left = revoked
        await api.send_message(
            flow["chat_id"],
            f"Забрал значок {badge.label} у {name}." + (f" Осталось: ×{left}." if left else ""),
            reply_to_message_id=reply_to_message_id, parse_mode=None,
        )
        return
    held = await asyncio.to_thread(stats.custom_badges_held, flow["entry"], user_ids) if offer_held else []
    if not held:
        await api.send_message(
            flow["chat_id"],
            f"У {name} нет этого значка." + ("" if not offer_held else " И других значков от админов тоже нет."),
            reply_to_message_id=reply_to_message_id, parse_mode=None,
        )
        return
    flow["revoke_user_ids"] = [str(user_id) for user_id in dict.fromkeys(user_ids)]
    flow["revoke_name"] = name
    await api.send_message(
        flow["chat_id"],
        f"У {name} нет значка, который ты выбрал. Вот значки, которые у {name} есть, — нажми тот, что забрать:",
        reply_to_message_id=reply_to_message_id,
        reply_markup={"inline_keyboard": [
            [{"text": badge.label, "callback_data": _badge_callback_data("revone", flow_id, badge.badge_id)}]
            for badge in held
        ] + [_badge_back_row(flow_id)]},
        parse_mode=None,
    )


async def handle_badge_text_input(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    tz,
    badge_flows: dict[str, dict],
    log=print,
) -> bool:
    """Consumes the admin's force-reply after Create or after choosing a recipient."""
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    actor_id = actor.get("id")
    replied_message_id = (message.get("reply_to_message") or {}).get("message_id")
    flow_pair = next(
        (
            (flow_id, flow)
            for flow_id, flow in badge_flows.items()
            if flow.get("chat_id") == chat_id
            and flow.get("admin_id") == actor_id
            and flow.get("awaiting") in ("create_spec", "rename_name", "target", "revoke_target")
            and flow.get("prompt_message_id") == replied_message_id
            and time.monotonic() - flow["created_at"] <= BADGE_FLOW_TTL_SECONDS
        ),
        None,
    )
    if flow_pair is None:
        return False
    flow_id, flow = flow_pair
    text = (message.get("text") or "").strip()
    if text.lower() in ("/cancel", "отмена"):
        badge_flows.pop(flow_id, None)
        await api.send_message(
            chat_id, "Действие отменено.", reply_to_message_id=message["message_id"], parse_mode=None
        )
        return True
    # The Назад of a step that asked for text: back to the menu with the flow intact,
    # rather than dropped like "отмена" does. A force-reply message cannot carry an inline
    # keyboard, so this word is the button (see BADGE_BACK_WORDS).
    if text.lower() in BADGE_BACK_WORDS:
        _reset_badge_flow_step(flow)
        flow["created_at"] = time.monotonic()
        await api.send_message(
            chat_id,
            "🏅 Управление значками",
            reply_to_message_id=message["message_id"],
            reply_markup=_badge_menu_keyboard(flow_id),
            parse_mode=None,
        )
        return True
    if not await _can_manage_chat(api, flow["admin_chat_id"], actor, flow.get("entry")):
        badge_flows.pop(flow_id, None)
        return True

    if flow["awaiting"] == "create_spec":
        try:
            emoji, name = stats.parse_custom_badge_spec(text)
            badge = await asyncio.to_thread(stats.create_custom_badge,
                flow["entry"], emoji, name, flow["admin_id"], flow["admin_name"]
            )
        except ValueError as e:
            prompt = await api.send_message(
                chat_id,
                f"{e}\n\n{BADGE_BACK_HINT}",
                reply_to_message_id=message["message_id"],
                reply_markup={"force_reply": True, "selective": True},
                parse_mode=None,
            )
            flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
            return True
        _restart_badge_flow(flow)
        await api.send_message(
            chat_id,
            f"Создан значок {badge.label}. Теперь его можно выдать через /badge.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return True

    if flow["awaiting"] == "rename_name":
        try:
            badge = await asyncio.to_thread(stats.rename_custom_badge,
                flow["entry"], flow["selected_badge_id"], text
            )
            if badge is None:
                raise ValueError("Этот значок уже удалён.")
        except ValueError as e:
            prompt = await api.send_message(
                chat_id,
                f"{e}\n\n{BADGE_BACK_HINT}",
                reply_to_message_id=message["message_id"],
                reply_markup={"force_reply": True, "selective": True},
                parse_mode=None,
            )
            flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
            return True
        _restart_badge_flow(flow)
        await api.send_message(
            chat_id,
            f"Значок переименован: {badge.label}.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return True

    if flow["awaiting"] == "revoke_target":
        # Every record the answer names, not only the first: one person can sit in the
        # stats twice, and the badge may be on the other one (see revoke_custom_badge_from).
        matches: list = []
        target, _, _, _, _ = await stats.resolve_stat_target(
            telethon_client, flow["entry"], flow["entry"], text, None, "", tz, log=log,
            also_matching=matches,
        )
        if target is None:
            prompt = await api.send_message(
                chat_id,
                f"Участник не найден в статистике. Попробуйте точный @username.\n\n{BADGE_BACK_HINT}",
                reply_to_message_id=message["message_id"],
                reply_markup={"force_reply": True, "selective": True},
                parse_mode=None,
            )
            flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
            return True
        badge_id = flow["selected_badge_id"]
        _restart_badge_flow(flow)
        await _revoke_badge_from_flow(
            api, flow, flow_id, badge_id,
            [target.user_id] + [match.user_id for match in matches],
            target.display_name, message["message_id"],
        )
        return True

    try:
        names = _parse_badge_recipients(text)
        if not names:
            raise ValueError("Укажите имя или @username получателя.")
        if len(names) > BADGE_MAX_RECIPIENTS:
            raise ValueError(
                f"Слишком много получателей ({len(names)}), максимум {BADGE_MAX_RECIPIENTS} за раз."
            )
        resolved, missing = [], []
        seen_ids = set()
        for name in names:
            target, _, _, _, _ = await stats.resolve_stat_target(
                telethon_client,
                flow["entry"],
                flow["entry"],
                name,
                None,
                "",
                tz,
                log=log,
            )
            if target is None:
                missing.append(name)
                continue
            # Two spellings of the same member (a name and their @username) resolve to one
            # person; awarding twice is harmless but would be counted twice in the summary.
            if str(target.user_id) in seen_ids:
                continue
            seen_ids.add(str(target.user_id))
            resolved.append({
                "user_id": target.user_id,
                "display_name": target.display_name,
                "username": target.username,
            })
        if not resolved:
            # Nobody at all matched -- re-prompt, since there is nothing to report but the
            # failure and the admin most likely mistyped.
            raise ValueError(
                "Не нашёл в статистике: " + ", ".join(missing)
                + "\nПопробуйте точный @username."
            )
        await _award_badge_from_flow(
            api,
            flow,
            flow["selected_badge_id"],
            resolved,
            message["message_id"],
            log=log,
            missing=missing,
        )
        _restart_badge_flow(flow)
    except ValueError as e:
        prompt = await api.send_message(
            chat_id,
            f"{e}\n\n{BADGE_BACK_HINT}",
            reply_to_message_id=message["message_id"],
            reply_markup={"force_reply": True, "selective": True},
            parse_mode=None,
        )
        flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
    return True


async def handle_week_winner_command(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    command_text: str,
    entry: str | None,
    admin_chat_id: int | None,
    tz,
    log=print,
) -> None:
    """DM-only admin command: /weekwinner <contest week> @username."""
    chat = message["chat"]
    dm_chat_id = chat["id"]
    admin = message.get("from") or {}
    admin_id = admin.get("id")
    if chat.get("type") != "private":
        return
    if entry is None or admin_chat_id is None:
        await api.send_message(
            dm_chat_id,
            "Не настроен единственный основной чат для назначения победителя.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return
    if not admin_id or not await _can_manage_chat(api, admin_chat_id, admin, entry):
        await api.send_message(
            dm_chat_id,
            "Назначать победителя могут только администраторы чата.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return

    parts = command_text.strip().split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit() or int(parts[1]) < 1:
        await api.send_message(
            dm_chat_id,
            "Использование: /weekwinner 1 @username",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return
    contest_week = int(parts[1])

    tracked, _, _, _, _ = await stats.resolve_stat_target(
        telethon_client,
        entry,
        entry,
        parts[2],
        None,
        "",
        tz,
        log=log,
    )
    target = (
        {"user_id": tracked.user_id, "display_name": tracked.display_name,
         "username": tracked.username}
        if tracked
        else None
    )

    if target is None:
        await api.send_message(
            dm_chat_id,
            "Не нашёл победителя. Укажите точный @username участника из статистики.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return

    status, wins, existing_winner = stats.record_weekly_contest_winner(
        entry,
        contest_week,
        target["user_id"],
        target["display_name"],
        admin_id,
        _display_name(admin),
    )
    if status == "awarded":
        text = (
            f"🏆 {target['display_name']} — победитель Недельного Конкурса №{contest_week}!\n"
            f"Всего побед: {wins}"
        )
    elif status == "already":
        text = (
            f"{target['display_name']} уже записан(а) победителем недели №{contest_week}. "
            f"Всего побед: {wins}"
        )
    else:
        text = f"Неделя №{contest_week} уже записана за участником {existing_winner}."
    await api.send_message(
        dm_chat_id,
        text,
        reply_to_message_id=message["message_id"],
        parse_mode=None,
    )


async def handle_delete_pokras_command(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    command_text: str,
    entry: str | None,
    admin_chat_id: int | None,
    tz,
    log=print,
) -> None:
    """DM-only admin command: /deletepokras @username <visible work number>."""
    chat = message["chat"]
    dm_chat_id = chat["id"]
    admin = message.get("from") or {}
    admin_id = admin.get("id")
    if chat.get("type") != "private":
        return
    if entry is None or admin_chat_id is None:
        await api.send_message(
            dm_chat_id,
            "Не настроен единственный основной чат для удаления покраса.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return
    if not admin_id or not await _can_manage_chat(api, admin_chat_id, admin, entry):
        await api.send_message(
            dm_chat_id,
            "Удалять покрасы из статистики могут только администраторы чата.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return

    parts = command_text.strip().split()
    if len(parts) != 3 or not parts[2].isdigit() or int(parts[2]) < 1:
        await api.send_message(
            dm_chat_id,
            "Использование: /deletepokras @username 1",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return
    work_number = int(parts[2])
    tracked, _, _, _, _ = await stats.resolve_stat_target(
        telethon_client,
        entry,
        entry,
        parts[1],
        None,
        "",
        tz,
        log=log,
    )
    if tracked is None:
        await api.send_message(
            dm_chat_id,
            "Не нашёл участника. Укажите точный @username из статистики.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return

    # /stat numbers only posts that can produce a Telegram deep link. Use the same
    # newest-first filter here so N always selects the number the administrator sees.
    linked_posts = [
        post
        for post in tracked.recent_figurine_posts
        if len(post) >= 2
        and stats.figurine_message_link(None, admin_chat_id, post[1]) is not None
    ]
    if not linked_posts:
        await api.send_message(
            dm_chat_id,
            f"У {tracked.display_name} нет работ с доступными ссылками.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return
    if work_number > len(linked_posts):
        await api.send_message(
            dm_chat_id,
            f"У {tracked.display_name} доступны номера работ от 1 до {len(linked_posts)}.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return

    _, selected_message_id = linked_posts[work_number - 1]
    stats.delete_figurine_submission(
        entry,
        tracked.user_id,
        int(selected_message_id),
        admin_id,
        _display_name(admin),
    )
    remaining = max(0, tracked.figurines_painted - 1)
    await api.send_message(
        dm_chat_id,
        f"Удалил работу №{work_number} пользователя {tracked.display_name} из статистики.\n"
        f"Фигурок осталось: {remaining}. Номера оставшихся работ обновились.",
        reply_to_message_id=message["message_id"],
        parse_mode=None,
    )


async def handle_replant_command(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    entry: str | None,
    admin_chat_id: int | None,
    tz,
    log=print,
) -> None:
    """/replant — post the planting announcement to the chat and start the tree over.

    Exists because the planting date lives in the stats directory, which on a deployed
    host is a volume nothing else here can reach: without a command there is no way to
    re-run the opening post at all.

    Both halves happen together on purpose. Re-posting "сегодня мы посадили семечко"
    while the tree is already a metre tall would be a lie, and re-planting without
    posting would silently reset the chat's progress with no announcement.

    The announcement is sent through the same path as the morning digest and, like it, is
    never scheduled for deletion -- this is the post the whole thing opens with.
    """
    dm_chat_id = message["chat"]["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}

    async def reply(text: str) -> None:
        try:
            await api.send_message(dm_chat_id, text, reply_to_message_id=reply_to, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer /replant:\n{traceback.format_exc()}")

    if entry is None or admin_chat_id is None:
        await reply("Основной чат не настроен.")
        return
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, actor):
        await reply("Запустить дерево заново могут только администраторы чата.")
        return

    today = datetime.now(stats.tree_digest_tz()).date()
    try:
        await api.send_message(admin_chat_id, tree.format_planting_message(), parse_mode="HTML")
    except Exception:
        log(f"[bot_listener] failed to post the planting message:\n{traceback.format_exc()}")
        await reply("Не удалось отправить пост в чат. Данные дерева остались без изменений.")
        return

    # Only after the announcement actually landed: a reset with no post would leave the
    # chat's progress silently zeroed.
    stats.replant_tree(entry, today)
    await reply("Готово: пост отправлен, отсчёт дерева начат заново с сегодняшнего дня.")


async def handle_plant_command(
    api: TelegramBotAPI,
    message: dict,
    entry: str | None,
    admin_chat_id: int | None,
    log=print,
) -> None:
    """/посадить_семечко (or /plant) — post the invitation and start collecting presses.

    Works from the chat itself and from the bot's DM alike. The invitation always goes to
    the chat; only the acknowledgement follows the admin back to wherever they typed it.

    Nothing is pinned here. The admin pins the invitation by hand, which is why the bot
    never asks for can_pin_messages -- and why nothing has to remember to unpin at 10:00.
    """
    where = message["chat"]["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}

    async def reply(text: str) -> None:
        try:
            await api.send_message(where, text, reply_to_message_id=reply_to, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer the plant command:\n{traceback.format_exc()}")

    if entry is None or admin_chat_id is None:
        await reply("Основной чат не настроен.")
        return
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, actor):
        await reply("Посадку может открыть только администратор чата.")
        return
    if stats.planting_is_open(entry):
        signed = len(stats.planters(entry))
        await reply(f"Посадка уже открыта. Сейчас в списке: {signed}. Перекличка в 10:00.")
        return
    if stats.tree_planted_on(entry) is not None:
        await reply("Дерево уже растёт. Чтобы начать заново, используй /replant в личке.")
        return

    now = datetime.now(stats.tree_digest_tz())
    # Opened before 10:00 and the roll call is today, otherwise tomorrow morning. No
    # minimum window is enforced: the admin chooses when to open it, and the invitation
    # says which morning it closes, so a short one is a decision rather than a surprise.
    same_day = now.hour < stats.TREE_DIGEST_HOUR
    try:
        sent = await api.send_message(
            admin_chat_id,
            tree.format_seed_ceremony_message(same_day=same_day),
            parse_mode="HTML",
            reply_markup=tree.seed_keyboard(f"{PLANT_CALLBACK_PREFIX}:join"),
        )
    except Exception:
        log(f"[bot_listener] failed to post the planting invitation:\n{traceback.format_exc()}")
        await reply("Приглашение не отправилось. Попробуй ещё раз.")
        return

    stats.open_planting(entry, admin_chat_id, sent["message_id"], now.date())
    await reply(
        "Посадка открыта. Закрепи приглашение — перекличка "
        + ("сегодня" if same_day else "завтра")
        + " в 10:00."
    )


async def handle_plant_callback(
    api: TelegramBotAPI, callback: dict, entry: str | None, log=print
) -> None:
    """The planting button. Answered as a toast on the presser's own screen and nowhere
    else: 190 members tapping a button must not become 190 messages in the chat."""
    callback_id = callback["id"]
    presser = callback.get("from") or {}
    if entry is None or not stats.planting_is_open(entry):
        await api.answer_callback_query(callback_id, "Эта посадка уже завершена.")
        return
    try:
        added = stats.add_planter(
            entry, presser.get("id"), _display_name(presser), presser.get("username"),
        )
    except Exception:
        log(f"[bot_listener] failed to record a planter:\n{traceback.format_exc()}")
        await api.answer_callback_query(callback_id, "Не удалось добавить тебя в список. Попробуй ещё раз.")
        return
    await api.answer_callback_query(
        callback_id, tree.SEED_BUTTON_ACK if added else tree.SEED_BUTTON_ALREADY
    )


async def handle_plant_reminder_command(
    api: TelegramBotAPI,
    message: dict,
    entry: str | None,
    admin_chat_id: int | None,
    log=print,
) -> None:
    """Post a count-only reminder for the currently open planting ceremony."""
    where = message["chat"]["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}

    async def reply(text: str) -> None:
        try:
            await api.send_message(where, text, reply_to_message_id=reply_to, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer the plant reminder command:\n{traceback.format_exc()}")

    if entry is None or admin_chat_id is None:
        await reply("Основной чат не настроен.")
        return
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, actor):
        await reply("Напоминание о посадке может отправить только администратор чата.")
        return
    if not stats.planting_is_open(entry):
        await reply("Посадка сейчас не открыта. Сначала используй /plant.")
        return

    try:
        await api.send_message(
            admin_chat_id,
            tree.format_seed_reminder_message(len(stats.planters(entry))),
            parse_mode="HTML",
            reply_markup=tree.seed_keyboard(f"{PLANT_CALLBACK_PREFIX}:join"),
        )
    except Exception:
        log(f"[bot_listener] failed to post the planting reminder:\n{traceback.format_exc()}")
        await reply("Напоминание не отправилось. Попробуй ещё раз.")
        return

    await reply("Напоминание о посадке отправлено.")


async def handle_poker_command(
    api: TelegramBotAPI,
    message: dict,
    command_text: str,
    entry: str | None,
    admin_chat_id: int | None,
    log=print,
) -> None:
    """/poker -- open a table. Only a holder of the «Диллер» badge may do it.

    "/poker стоп" closes the current one. That exists because the button that normally
    does it lives on a message in the chat, and a table opened yesterday is a table whose
    message has scrolled away -- without a command form, a chat could end up unable to
    open a new table and unable to close the old one.

    Like the planting command this works from the chat and from the bot's DM alike: the
    table always goes to the chat, and only the acknowledgement follows whoever typed it.
    """
    where = message["chat"]["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}

    async def reply(text: str) -> None:
        try:
            await api.send_message(where, text, reply_to_message_id=reply_to, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer the poker command:\n{traceback.format_exc()}")

    if entry is None or admin_chat_id is None:
        await reply("Основной чат не настроен.")
        return

    parts = (command_text or "").split(maxsplit=1)
    argument = parts[1].strip().casefold() if len(parts) > 1 else ""
    existing = poker.load_table(entry)

    if argument in POKER_STOP_WORDS:
        # Checked before the badge gate: an administrator clearing a stuck table may not
        # be a dealer at all, and requiring the badge to close would recreate the dead end
        # this branch exists to remove.
        if existing is None:
            await reply("Открытого стола нет.")
            return
        if not (
            poker.is_table_dealer(existing, actor.get("id"))
            or await _is_chat_admin_or_privileged(api, existing["chat_id"], actor)
        ):
            await reply("Закрыть стол может только его диллер или администратор чата.")
            return
        await _poker_close_table(api, entry, existing, "Стол закрыт командой.", log=log)
        await reply("Стол закрыт.")
        return

    if not poker.is_dealer(entry, actor.get("id")):
        await reply("Открыть стол может только участник со значком «Диллер».")
        return

    if existing is not None:
        await reply(
            "Стол уже открыт. Закрой его кнопкой «Завершить стол» "
            "или командой /poker стоп, и открывай новый."
        )
        return

    table = poker.open_table(admin_chat_id, actor.get("id"), _display_name(actor))
    try:
        sent = await api.send_message(
            admin_chat_id,
            poker.format_lobby(table),
            parse_mode="HTML",
            reply_markup=poker.lobby_keyboard(table),
        )
    except Exception:
        log(f"[bot_listener] failed to open a poker table:\n{traceback.format_exc()}")
        await reply("Стол не открылся. Попробуй ещё раз.")
        return

    table["lobby_message_id"] = sent.get("message_id")
    poker.save_table(entry, table)
    if where != admin_chat_id:
        await reply("Стол открыт в чате.")


async def _poker_join(api: TelegramBotAPI, entry: str, table: dict, callback_id: str, presser: dict, log=print) -> None:
    """One member takes a seat. Pressing twice is answered, not seated twice."""
    result = poker.seat(
        table, presser.get("id"), _display_name(presser), presser.get("username")
    )
    if result != "seated":
        await api.answer_callback_query(callback_id, {
            "already": "Ты уже за столом.",
            "full": f"За столом уже {poker.MAX_PLAYERS} игроков.",
            "closed": "Игра уже началась.",
        }[result])
        return

    # Reachability is checked HERE, before the spinner stops, and deliberately so: cards
    # are dealt privately, and a bot cannot write to somebody who has never started it.
    # Finding that out at the deal would mean a player sitting through a hand blind.
    try:
        await api.send_message(
            int(presser["id"]),
            "Ты за покерным столом. Карты придут сюда, как только диллер начнёт игру.",
            parse_mode=None,
        )
    except Exception:
        table["players"] = [p for p in table["players"] if p["user_id"] != str(presser.get("id"))]
        poker.save_table(entry, table)
        await api.answer_callback_query(
            callback_id, "Сначала открой чат со мной и нажми Start — туда придут карты.",
        )
        return

    poker.save_table(entry, table)
    await api.answer_callback_query(callback_id, "Ты в игре.")
    try:
        await api.edit_message_text(
            table["chat_id"], table["lobby_message_id"], poker.format_lobby(table),
            reply_markup=poker.lobby_keyboard(table), parse_mode="HTML",
        )
    except Exception:
        log(f"[bot_listener] failed to update the poker lobby:\n{traceback.format_exc()}")


async def handle_poker_callback(
    api: TelegramBotAPI,
    callback: dict,
    entry: str | None,
    log=print,
) -> None:
    """Every poker button in the group.

    Telegram has no per-viewer keyboards, so everybody sees everybody's buttons and the
    wrong person pressing is not an error case but the normal case: it is answered with a
    toast on that person's own screen and changes nothing at all.
    """
    parsed = poker.parse_callback(callback.get("data") or "")
    if parsed is None:
        return
    action, table_id, hand_no, street = parsed
    callback_id = callback["id"]
    presser = callback.get("from") or {}
    if presser.get("id") is None:
        await api.answer_callback_query(callback_id, "Не удалось определить, кто нажал.")
        return

    table = poker.load_table(entry) if entry else None
    if table is None or table.get("table_id") != table_id:
        await api.answer_callback_query(callback_id, "Этот стол уже закрыт.")
        return

    if action == "join":
        if table.get("phase") != poker.PHASE_LOBBY:
            await api.answer_callback_query(callback_id, "Игра уже началась.")
            return
        await _poker_join(api, entry, table, callback_id, presser, log=log)
        return

    if action == "end":
        # The one action a chat administrator can also take: without it a dealer who has
        # left, muted the chat or simply gone to bed would wedge the table forever, and
        # no new one can be opened while it exists.
        # The table carries its own chat id, so this works after a restart too -- unlike
        # known_chat_ids, which is only populated by messages the process has itself seen.
        allowed = poker.is_table_dealer(table, presser.get("id")) or (
            await _is_chat_admin_or_privileged(api, table["chat_id"], presser)
        )
        if not allowed:
            await api.answer_callback_query(callback_id, "Закрыть стол может только диллер.")
            return
        await api.answer_callback_query(callback_id, "Стол закрыт.")
        await _poker_close_table(api, entry, table, "Диллер закрыл стол.", log=log)
        return

    if action in ("start", "next"):
        if not poker.is_table_dealer(table, presser.get("id")):
            await api.answer_callback_query(callback_id, "Начать игру может только диллер.")
            return
        expected = poker.PHASE_LOBBY if action == "start" else poker.PHASE_SHOWDOWN
        if table.get("phase") != expected:
            await api.answer_callback_query(callback_id, "Сейчас это не нужно.")
            return
        if poker.players_with_chips(table) < poker.MIN_PLAYERS:
            await api.answer_callback_query(
                callback_id, f"Нужно хотя бы {poker.MIN_PLAYERS} игрока с фишками.",
            )
            return
        await api.answer_callback_query(callback_id)
        # Read before the deal: starting a hand replaces `hand`, and with it the id of the
        # message whose buttons have to be taken away.
        previous_id = _poker_live_message(table)
        try:
            await _poker_start_hand(api, entry, table, log=log)
        except ValueError as error:
            log(f"[bot_listener] refused to start a poker hand: {error}")
            return
        except Exception:
            log(f"[bot_listener] failed to start a poker hand:\n{traceback.format_exc()}")
            return
        await _poker_retire_message(api, table["chat_id"], previous_id, log=log)
        return

    # Everything left is a betting action, and every one of them is refused unless it is
    # this person's turn on this exact street of this exact hand.
    if table.get("phase") != poker.PHASE_HAND or not table.get("hand"):
        await api.answer_callback_query(callback_id, "Сейчас нет активной раздачи.")
        return
    if hand_no != table["hand_no"] or street != table["hand"]["street"]:
        await api.answer_callback_query(callback_id, "Эта раздача уже сыграна.")
        return

    street_before = table["hand"]["street"]
    message_before = table["hand"].get("message_id")
    ok, problem = poker.act(table, presser.get("id"), action)
    if not ok:
        await api.answer_callback_query(callback_id, problem)
        return

    poker.save_table(entry, table)
    await api.answer_callback_query(callback_id)

    if poker.hand_is_over(table):
        await _poker_retire_message(api, table["chat_id"], message_before, log=log)
        try:
            sent = await api.send_message(
                table["chat_id"], poker.format_showdown(table),
                parse_mode="HTML", reply_markup=poker.showdown_keyboard(table),
            )
            # Remembered so the next hand can take these buttons away: without it the
            # finished hand keeps a live "Следующая раздача" that would deal a second one.
            table["hand"]["showdown_message_id"] = sent.get("message_id")
            poker.save_table(entry, table)
        except Exception:
            log(f"[bot_listener] failed to post a poker showdown:\n{traceback.format_exc()}")
        return

    if table["hand"]["street"] != street_before:
        await _poker_retire_message(api, table["chat_id"], message_before, log=log)
        await _poker_post_street(api, entry, table, log=log)
        return

    try:
        await api.edit_message_text(
            table["chat_id"], message_before, poker.format_hand(table),
            reply_markup=poker.action_keyboard(table), parse_mode="HTML",
        )
    except Exception:
        log(f"[bot_listener] failed to update a poker hand:\n{traceback.format_exc()}")


async def handle_send_command(
    api: TelegramBotAPI,
    message: dict,
    command_text: str,
    entry: str | None,
    admin_chat_id: int | None,
    log=print,
) -> None:
    """DM-only admin command: /send <text> posts plain text to the home chat."""
    chat = message["chat"]
    if chat.get("type") != "private":
        return
    dm_chat_id = chat["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}
    text = command_text[len(SEND_COMMAND):].strip()

    async def reply(text: str) -> None:
        try:
            await api.send_message(dm_chat_id, text, reply_to_message_id=reply_to, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer /send:\n{traceback.format_exc()}")

    if entry is None or admin_chat_id is None:
        await reply("Основной чат не настроен.")
        return
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, actor):
        await reply("Отправлять сообщения в чат могут только администраторы.")
        return
    if not text:
        await reply("Использование: /send текст сообщения")
        return

    try:
        await api.send_message(admin_chat_id, text, parse_mode=None)
    except Exception:
        log(f"[bot_listener] failed to send an admin message:\n{traceback.format_exc()}")
        await reply("Не удалось отправить сообщение в чат. Попробуй ещё раз.")
        return
    await reply("Сообщение отправлено в чат.")


async def _send_preview(
    api: TelegramBotAPI, dm_chat_id: int, preview_id: str, log=print
) -> bool:
    """Render one sample into the DM. True when it existed and went out."""
    text = preview.render(preview_id)
    if text is None:
        return False
    keyboard = preview.keyboard_for(preview_id)
    # Same rule the real post follows (see _consume_stats_digests): the picture is
    # optional, and a failure to send it must still leave the admin with the text.
    image = preview.image_for(preview_id)
    if image is not None and len(text) <= CAPTION_LIMIT:
        try:
            await api.send_photo_file(
                dm_chat_id, image, caption=text, parse_mode="HTML", reply_markup=keyboard,
            )
            return True
        except Exception:
            log(f"[bot_listener] failed to preview {image.name}, falling back to text:\n{traceback.format_exc()}")
    await api.send_message(dm_chat_id, text, parse_mode="HTML", reply_markup=keyboard)
    return True


async def _post_group_test(
    api: TelegramBotAPI, dm_chat_id: int, admin_chat_id: int, entry: str, log=print
) -> None:
    """Post a neutral button test and start a fresh, persistent participant list."""
    sent = await api.send_message(
        admin_chat_id,
        preview.GROUP_TEST_TEXT,
        parse_mode=None,
        reply_markup=preview.group_test_keyboard(),
    )
    try:
        stats.open_preview_button_test(entry, admin_chat_id, sent["message_id"])
    except Exception:
        # Do not leave a visible test whose button can never record anyone.
        await api.delete_message(admin_chat_id, sent["message_id"])
        raise
    text, keyboard = preview.group_test_sent_view(admin_chat_id, sent["message_id"])
    await api.send_message(dm_chat_id, text, parse_mode="HTML", reply_markup=keyboard)


async def handle_preview_command(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    command_text: str,
    entry: str | None,
    known_chat_ids: dict[str, int],
    log=print,
) -> None:
    """/preview — look at the scheduled and one-off posts without waiting for them.

        /preview              the menu, one button per message
        /preview rollcall     one sample straight away
        /preview test_button  post the real thing to the chat, with an undo

    DM-only, and NOT gated on being an administrator. The gate was removed deliberately:
    it had to resolve the home chat before it could ask Telegram for the administrator
    list, and resolving goes through the Telethon session, which when unwell waits rather
    than failing -- so the check was the only part of this that could hang, on a command
    whose entire job is to write a message back into the DM it was typed in.

    Still DM-only, because a preview of the planting invitation loose in the group would
    be indistinguishable from the real invitation. The command is not registered in the
    menu and not advertised anywhere.
    """
    dm_chat_id = message["chat"]["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}

    async def reply(text: str, parse_mode: str | None = None, reply_markup=None) -> None:
        try:
            await api.send_message(
                dm_chat_id, text, reply_to_message_id=reply_to,
                parse_mode=parse_mode, reply_markup=reply_markup,
            )
        except Exception:
            log(f"[bot_listener] failed to answer /preview:\n{traceback.format_exc()}")

    argument = command_text[len(PREVIEW_COMMAND):].strip().lower()
    if not argument:
        text, keyboard = preview.menu_view()
        await reply(text, parse_mode="HTML", reply_markup=keyboard)
        return

    try:
        if argument == preview.GROUP_TEST_ID:
            admin_chat_id = (
                await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
                if entry
                else None
            )
            if admin_chat_id is None:
                await reply("Не удалось найти основной чат. Проверь подключение бота.")
                return
            await _post_group_test(api, dm_chat_id, admin_chat_id, entry, log=log)
            return
        if not await _send_preview(api, dm_chat_id, argument, log=log):
            await reply(preview.unknown_preview_text(), parse_mode="HTML")
    except Exception:
        log(f"[bot_listener] /preview {argument} failed:\n{traceback.format_exc()}")
        await reply("Не удалось отправить превью.")


async def handle_preview_callback(
    api: TelegramBotAPI,
    telethon_client,
    callback: dict,
    entry: str | None,
    known_chat_ids: dict[str, int],
    log=print,
) -> None:
    """Buttons from the /preview menu, plus the button on the test post itself.

    The spinner is stopped FIRST, before anything that can be slow, and errors arrive as a
    DM rather than as a toast -- a fair trade for a button that always responds.

    There is no administrator check here, by decision. It was the only thing on this path
    that could hang: it had to resolve the home chat through the Telethon session before
    it could ask Telegram for the administrator list, and an unwell session waits rather
    than failing. What the buttons actually do is write into the DM they are already in,
    and the menu is only reachable from a DM command that is registered nowhere.
    """
    data = callback.get("data") or ""
    callback_id = callback["id"]
    presser = callback.get("from") or {}
    callback_message = callback.get("message") or {}
    dm_chat_id = callback_message.get("chat", {}).get("id")
    callback_message_id = callback_message.get("message_id")

    deletion = preview.parse_delete_callback(data)
    publication = preview.parse_publish_callback(data) if deletion is None else None
    preview_id = (
        preview.parse_callback(data)
        if deletion is None and publication is None
        else None
    )

    # This is the button on the neutral post in the group. Unlike the sample planting
    # buttons rendered inside the DM, it really records each member once.
    if preview_id == preview.GROUP_TEST_JOIN_ID:
        try:
            result = (
                stats.add_preview_button_tester(
                    entry,
                    dm_chat_id,
                    callback_message_id,
                    presser.get("id"),
                    _display_name(presser),
                    presser.get("username"),
                )
                if entry is not None
                and dm_chat_id is not None
                and callback_message_id is not None
                and presser.get("id") is not None
                else None
            )
        except Exception:
            log(f"[bot_listener] failed to record a test-button press:\n{traceback.format_exc()}")
            await api.answer_callback_query(
                callback_id, "Не удалось добавить тебя в тестовый список. Попробуй ещё раз."
            )
            return
        acknowledgement = (
            preview.GROUP_TEST_BUTTON_ACK
            if result is True
            else preview.GROUP_TEST_BUTTON_ALREADY
            if result is False
            else preview.GROUP_TEST_BUTTON_CLOSED
        )
        await api.answer_callback_query(callback_id, acknowledgement)
        return

    # A sample planting button from a DM preview: no rights needed, nothing is recorded,
    # and everybody who taps it gets told what it is.
    if preview_id == preview.SAMPLE_BUTTON_ID:
        await api.answer_callback_query(callback_id, tree.SEED_BUTTON_TEST_ACK)
        return

    await api.answer_callback_query(callback_id)
    if dm_chat_id is None:
        return

    async def say(text: str) -> None:
        try:
            await api.send_message(dm_chat_id, text, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer a preview button:\n{traceback.format_exc()}")

    try:
        # Deleting the test post and rendering a sample into this DM both already know
        # every id they need -- the DM's from the callback, the test post's from the
        # button. Only posting a NEW test to the group needs the group resolved, so that
        # is the only branch that reaches for it.
        if publication is not None:
            chat_id, message_id = publication
            testers = (
                stats.preview_button_testers(entry, chat_id, message_id)
                if entry is not None
                else None
            )
            if testers is None:
                await say("Этот тест уже завершён.")
                return
            for chunk in preview.group_test_result_chunks(testers):
                await api.send_message(chat_id, chunk, parse_mode="HTML")
            await say("Список нажавших опубликован в общем чате.")
            return

        if deletion is not None:
            chat_id, message_id = deletion
            await api.delete_message(chat_id, message_id)
            if entry is not None:
                stats.close_preview_button_test(entry, chat_id, message_id)
            await say("Тестовый пост удалён из общего чата.")
            return

        if not preview_id:
            return

        if preview_id == preview.GROUP_TEST_ID:
            admin_chat_id = (
                await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
                if entry
                else None
            )
            if admin_chat_id is None:
                await say("Не удалось найти основной чат. Проверь подключение бота.")
                return
            await _post_group_test(api, dm_chat_id, admin_chat_id, entry, log=log)
            return

        if not await _send_preview(api, dm_chat_id, preview_id, log=log):
            await say("Нет такого превью.")
    except Exception:
        log(f"[bot_listener] preview button {preview_id} failed:\n{traceback.format_exc()}")
        await say("Не удалось показать превью. Попробуй ещё раз.")


def _button_builder_flow(
    flows: dict[str, dict],
    flow_id: str,
    chat_id,
    user_id,
) -> dict | None:
    flow = flows.get(flow_id)
    if flow is None:
        return None
    if time.monotonic() - flow["created_at"] > BUTTON_BUILDER_FLOW_TTL_SECONDS:
        flows.pop(flow_id, None)
        return None
    if flow.get("chat_id") != chat_id or flow.get("user_id") != user_id:
        return None
    return flow


def _button_builder_buttons(flow: dict) -> list[dict]:
    return [{"text": text, "count": 0} for text in flow.get("button_texts", [])]


async def _button_builder_force_reply(
    api: TelegramBotAPI,
    flow: dict,
    text: str,
    reply_to_message_id: int | None,
) -> None:
    prompt = await api.send_message(
        flow["chat_id"],
        text,
        reply_to_message_id=reply_to_message_id,
        reply_markup={"force_reply": True, "selective": True},
        parse_mode=None,
    )
    flow["prompt_message_id"] = prompt.get("message_id") if prompt else None


async def _send_button_builder_preview(
    api: TelegramBotAPI,
    flow_id: str,
    flow: dict,
    reply_to_message_id: int | None,
) -> None:
    buttons = _button_builder_buttons(flow)
    with_photo = bool(flow.get("photo_file_id"))
    button_builder.validate_rendered_length(flow["message_text"], buttons, with_photo)
    rendered = button_builder.render_post(flow["message_text"], buttons)
    keyboard = button_builder.preview_keyboard(flow_id, buttons)
    if with_photo:
        sent = await api.send_photo(
            flow["chat_id"],
            flow["photo_file_id"],
            rendered,
            reply_to_message_id=reply_to_message_id,
            reply_markup=keyboard,
            parse_mode=None,
        )
    else:
        sent = await api.send_message(
            flow["chat_id"],
            rendered,
            reply_to_message_id=reply_to_message_id,
            reply_markup=keyboard,
            parse_mode=None,
        )
    flow["awaiting"] = "ready"
    flow["preview_message_id"] = sent.get("message_id") if sent else None


async def handle_button_builder_command(
    api: TelegramBotAPI,
    message: dict,
    entry: str | None,
    admin_chat_id: int | None,
    flows: dict[str, dict],
) -> None:
    """/buttons — start an admin-only DM flow for a one-to-five-button counter post."""
    chat = message["chat"]
    if chat.get("type") != "private":
        return
    dm_chat_id = chat["id"]
    actor = message.get("from") or {}
    actor_id = actor.get("id")
    if entry is None or admin_chat_id is None:
        await api.send_message(
            dm_chat_id,
            "Основной чат не настроен.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return
    if not actor_id or not await _is_chat_admin_or_privileged(api, admin_chat_id, actor):
        await api.send_message(
            dm_chat_id,
            "Публиковать сообщения с кнопками могут только администраторы чата.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return

    for old_flow_id, old_flow in list(flows.items()):
        if old_flow.get("chat_id") == dm_chat_id and old_flow.get("user_id") == actor_id:
            flows.pop(old_flow_id, None)
    flow_id = uuid.uuid4().hex[:10]
    flow = {
        "created_at": time.monotonic(),
        "chat_id": dm_chat_id,
        "admin_chat_id": admin_chat_id,
        "entry": entry,
        "user_id": actor_id,
        "awaiting": "message",
        "message_text": None,
        "button_count": None,
        "button_texts": [],
        "photo_file_id": None,
    }
    flows[flow_id] = flow
    await _button_builder_force_reply(
        api,
        flow,
        "Отправь текст будущего сообщения.\n"
        "Картинку можно будет добавить отдельным шагом. Для отмены: /cancel",
        message["message_id"],
    )


async def handle_button_builder_text_input(
    api: TelegramBotAPI,
    message: dict,
    flows: dict[str, dict],
    log=print,
) -> bool:
    """Consume the text, button labels or optional photo requested by /buttons."""
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    actor_id = actor.get("id")
    replied_message_id = (message.get("reply_to_message") or {}).get("message_id")
    flow_pair = next(
        (
            (flow_id, flow)
            for flow_id, flow in flows.items()
            if flow.get("chat_id") == chat_id
            and flow.get("user_id") == actor_id
            and flow.get("awaiting") in ("message", "button_text", "photo")
            and flow.get("prompt_message_id") == replied_message_id
            and time.monotonic() - flow["created_at"] <= BUTTON_BUILDER_FLOW_TTL_SECONDS
        ),
        None,
    )
    if flow_pair is None:
        return False
    flow_id, flow = flow_pair
    raw_text = (message.get("text") or message.get("caption") or "").strip()
    if raw_text.lower() in ("/cancel", "отмена"):
        flows.pop(flow_id, None)
        await api.send_message(
            chat_id,
            "Конструктор закрыт.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        return True

    try:
        if flow["awaiting"] == "message":
            flow["message_text"] = button_builder.validate_message_text(raw_text)
            flow["awaiting"] = "count"
            await api.send_message(
                chat_id,
                "Сколько кнопок добавить?",
                reply_to_message_id=message["message_id"],
                reply_markup=button_builder.choose_count_keyboard(flow_id),
                parse_mode=None,
            )
            return True

        if flow["awaiting"] == "button_text":
            label = button_builder.validate_button_text(raw_text)
            flow["button_texts"].append(label)
            if len(flow["button_texts"]) < int(flow["button_count"]):
                next_number = len(flow["button_texts"]) + 1
                await _button_builder_force_reply(
                    api,
                    flow,
                    f"Отправь текст кнопки №{next_number}.",
                    message["message_id"],
                )
            else:
                flow["awaiting"] = "photo_choice"
                await api.send_message(
                    chat_id,
                    "Добавить картинку к сообщению?",
                    reply_to_message_id=message["message_id"],
                    reply_markup=button_builder.choose_photo_keyboard(flow_id),
                    parse_mode=None,
                )
            return True

        photos = message.get("photo") or []
        if not photos:
            await _button_builder_force_reply(
                api,
                flow,
                "Пришли картинку как фото. Для отмены: /cancel",
                message["message_id"],
            )
            return True
        button_builder.validate_rendered_length(
            flow["message_text"], _button_builder_buttons(flow), with_photo=True
        )
        flow["photo_file_id"] = photos[-1]["file_id"]
        await _send_button_builder_preview(api, flow_id, flow, message["message_id"])
        return True
    except ValueError as error:
        prompt = (
            "Пришли картинку как фото. Для отмены: /cancel"
            if flow.get("awaiting") == "photo"
            else str(error)
        )
        if flow.get("awaiting") == "photo":
            await api.send_message(
                chat_id, str(error), reply_to_message_id=message["message_id"], parse_mode=None
            )
        await _button_builder_force_reply(api, flow, prompt, message["message_id"])
        return True
    except Exception:
        log(f"[bot_listener] button-builder text step failed:\n{traceback.format_exc()}")
        await api.send_message(
            chat_id,
            "Не удалось продолжить конструктор. Запусти /buttons ещё раз.",
            reply_to_message_id=message["message_id"],
            parse_mode=None,
        )
        flows.pop(flow_id, None)
        return True


async def _edit_button_builder_control(
    api: TelegramBotAPI,
    callback_message: dict,
    text: str,
    reply_markup: dict | None,
) -> None:
    chat_id = (callback_message.get("chat") or {}).get("id")
    message_id = callback_message.get("message_id")
    if chat_id is None or message_id is None:
        return
    if callback_message.get("photo"):
        await api.edit_message_caption(
            chat_id, message_id, text, reply_markup=reply_markup, parse_mode=None
        )
    else:
        await api.edit_message_text(
            chat_id, message_id, text, reply_markup=reply_markup, parse_mode=None
        )


async def handle_button_builder_callback(
    api: TelegramBotAPI,
    callback: dict,
    entry: str | None,
    flows: dict[str, dict],
    log=print,
) -> None:
    parsed = button_builder.parse_callback(callback.get("data") or "")
    if parsed is None:
        return
    action, item_id, argument = parsed
    callback_id = callback.get("id")
    callback_message = callback.get("message") or {}
    chat = callback_message.get("chat") or {}
    actor = callback.get("from") or {}
    actor_id = actor.get("id")

    # Public buttons remain valid across restarts, so their state lives on disk rather
    # than in the short-lived builder flow.
    if action == "press":
        result = None
        try:
            if (
                entry is not None
                and argument is not None
                and chat.get("id") is not None
                and callback_message.get("message_id") is not None
                and actor_id is not None
            ):
                result = stats.record_button_post_vote(
                    entry,
                    item_id,
                    chat["id"],
                    callback_message["message_id"],
                    argument,
                    actor_id,
                )
        except Exception:
            log(f"[bot_listener] failed to count a generated-button press:\n{traceback.format_exc()}")
        answer = (
            "Голос учтён."
            if result is not None and result[0] == "added"
            else "Ты уже голосовал в этом сообщении."
            if result is not None
            else "Эта кнопка уже неактивна."
        )
        await api.answer_callback_query(callback_id, answer)
        return

    if action == "delete":
        post = stats.button_post(entry, item_id) if entry is not None else None
        if post is None:
            await api.answer_callback_query(callback_id, "Этот пост уже удалён.")
            return
        if str(post.get("created_by_id")) != str(actor_id):
            await api.answer_callback_query(callback_id, "Удалить пост может только его автор.")
            return
        await api.answer_callback_query(callback_id)
        await api.delete_message(post["chat_id"], post["message_id"])
        stats.delete_button_post(entry, item_id, post["chat_id"], post["message_id"])
        try:
            await _edit_button_builder_control(
                api, callback_message, "Пост удалён из общего чата.", reply_markup=None
            )
        except Exception:
            log(f"[bot_listener] failed to update generated-post delete control:\n{traceback.format_exc()}")
        return

    flow = _button_builder_flow(flows, item_id, chat.get("id"), actor_id)
    if flow is None:
        await api.answer_callback_query(callback_id, "Конструктор устарел или принадлежит другому человеку.")
        return
    if action == "sample":
        await api.answer_callback_query(callback_id, "Это предпросмотр — счётчик не изменился.")
        return
    await api.answer_callback_query(callback_id)

    try:
        if action == "cancel":
            flows.pop(item_id, None)
            await _edit_button_builder_control(
                api, callback_message, "Конструктор закрыт.", reply_markup=None
            )
            return
        if (
            action == "count"
            and argument is not None
            and 1 <= argument <= button_builder.MAX_BUTTONS
            and flow.get("awaiting") == "count"
        ):
            flow["button_count"] = argument
            flow["button_texts"] = []
            flow["awaiting"] = "button_text"
            await _button_builder_force_reply(
                api, flow, "Отправь текст кнопки №1.", callback_message.get("message_id")
            )
            return
        if action == "photo" and argument in (0, 1) and flow.get("awaiting") == "photo_choice":
            if argument == 1:
                button_builder.validate_rendered_length(
                    flow["message_text"], _button_builder_buttons(flow), with_photo=True
                )
                flow["awaiting"] = "photo"
                await _button_builder_force_reply(
                    api,
                    flow,
                    "Пришли картинку как фото. Для отмены: /cancel",
                    callback_message.get("message_id"),
                )
            else:
                await _send_button_builder_preview(
                    api, item_id, flow, callback_message.get("message_id")
                )
            return
        if action == "send" and flow.get("awaiting") == "ready":
            buttons = _button_builder_buttons(flow)
            with_photo = bool(flow.get("photo_file_id"))
            button_builder.validate_rendered_length(flow["message_text"], buttons, with_photo)
            post_id = uuid.uuid4().hex[:10]
            rendered = button_builder.render_post(flow["message_text"], buttons)
            keyboard = button_builder.post_keyboard(post_id, buttons)
            if with_photo:
                sent = await api.send_photo(
                    flow["admin_chat_id"],
                    flow["photo_file_id"],
                    rendered,
                    reply_markup=keyboard,
                    parse_mode=None,
                )
            else:
                sent = await api.send_message(
                    flow["admin_chat_id"],
                    rendered,
                    reply_markup=keyboard,
                    parse_mode=None,
                )
            try:
                stats.create_button_post(
                    flow["entry"],
                    post_id,
                    flow["admin_chat_id"],
                    sent["message_id"],
                    flow["message_text"],
                    [button["text"] for button in buttons],
                    flow["user_id"],
                    flow["chat_id"],
                    photo_file_id=flow.get("photo_file_id"),
                )
            except Exception:
                await api.delete_message(flow["admin_chat_id"], sent["message_id"])
                raise
            flows.pop(item_id, None)
            try:
                await _edit_button_builder_control(
                    api,
                    callback_message,
                    "Пост отправлен в общий чат.",
                    reply_markup=button_builder.delete_keyboard(post_id),
                )
            except Exception:
                # The public post and its persistent counters already exist. Losing the
                # in-place DM edit must not report the publish as failed or lose the only
                # delete control; send a fresh receipt instead.
                log(
                    "[bot_listener] failed to edit generated-post receipt; "
                    "sending a new control message"
                )
                await api.send_message(
                    flow["chat_id"],
                    "Пост отправлен в общий чат.",
                    reply_markup=button_builder.delete_keyboard(post_id),
                    parse_mode=None,
                )
            return
    except ValueError as error:
        await api.send_message(
            flow["chat_id"],
            str(error),
            reply_to_message_id=callback_message.get("message_id"),
            parse_mode=None,
        )
    except Exception:
        log(f"[bot_listener] button-builder callback failed:\n{traceback.format_exc()}")
        await api.send_message(
            flow["chat_id"],
            "Не удалось выполнить действие. Попробуй ещё раз.",
            reply_to_message_id=callback_message.get("message_id"),
            parse_mode=None,
        )


async def refresh_button_counters_once(
    api: TelegramBotAPI,
    entry: str | None,
    rendered_counts: dict[str, tuple[int, ...]],
    log=print,
) -> None:
    """Edit every changed generated post once; the caller supplies the in-memory cache."""
    if entry is None:
        return
    posts = stats.active_button_posts(entry)
    active_ids = set()
    for post in posts:
        post_id = post["post_id"]
        active_ids.add(post_id)
        counts = tuple(int(button.get("count", 0)) for button in post["buttons"])
        if rendered_counts.get(post_id) == counts:
            continue
        try:
            text = button_builder.render_post(post["message_text"], post["buttons"])
            keyboard = button_builder.post_keyboard(post_id, post["buttons"])
            if post.get("photo_file_id"):
                await api.edit_message_caption(
                    post["chat_id"],
                    post["message_id"],
                    text,
                    reply_markup=keyboard,
                    parse_mode=None,
                )
            else:
                await api.edit_message_text(
                    post["chat_id"],
                    post["message_id"],
                    text,
                    reply_markup=keyboard,
                    parse_mode=None,
                )
        except Exception as error:
            lowered = str(error).lower()
            permanently_gone = any(
                marker in lowered
                for marker in (
                    "message to edit not found",
                    "message can't be edited",
                    "message_id_invalid",
                )
            )
            if permanently_gone:
                # Somebody removed the post by hand. Drop the orphaned state so the loop
                # does not retry it forever.
                stats.delete_button_post(
                    entry, post_id, post["chat_id"], post["message_id"]
                )
            else:
                # A network or Telegram-side failure is temporary: leave the cache
                # unchanged so the same counts are retried three seconds later.
                log(
                    f"[bot_listener] failed to refresh button counters for {post_id}:\n"
                    f"{traceback.format_exc()}"
                )
            continue
        rendered_counts[post_id] = counts
    for stale_id in set(rendered_counts) - active_ids:
        rendered_counts.pop(stale_id, None)


async def _button_counter_refresh_loop(
    api: TelegramBotAPI,
    entry: str | None,
    log=print,
) -> None:
    rendered_counts: dict[str, tuple[int, ...]] = {}
    while True:
        await asyncio.sleep(button_builder.COUNTER_REFRESH_SECONDS)
        try:
            await refresh_button_counters_once(api, entry, rendered_counts, log=log)
        except Exception:
            # A corrupt store entry or one unexpected Telegram response must not kill the
            # permanent refresh task. The next cycle gets a fresh read three seconds later.
            log(f"[bot_listener] button-counter refresh cycle failed:\n{traceback.format_exc()}")


async def handle_badge_admin_command(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    command_text: str,
    entry: str | None,
    admin_chat_id: int | None,
    tz,
    log=print,
) -> None:
    """/badgeadmin — delegate custom-badge management to another member.

        /badgeadmin                  list current delegates
        /badgeadmin @username        grant
        /badgeadmin - @username      revoke

    Only chat administrators (and the hardcoded delegates) may run this: a delegate can
    award badges, not appoint further delegates -- see _is_chat_admin_or_privileged.
    """
    dm_chat_id = message["chat"]["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}

    async def reply(text: str) -> None:
        try:
            await api.send_message(dm_chat_id, text, reply_to_message_id=reply_to, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer /badgeadmin:\n{traceback.format_exc()}")

    if entry is None or admin_chat_id is None:
        await reply("Не настроен основной чат.")
        return
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, actor):
        await reply("Выдавать это право могут только администраторы чата.")
        return

    argument = command_text[len(BADGE_ADMIN_COMMAND):].strip()
    if not argument:
        managers = stats.list_badge_managers(entry)
        if not managers:
            await reply(
                "Пока никому не выдано.\n"
                f"Выдать: {BADGE_ADMIN_COMMAND} @username\n"
                f"Забрать: {BADGE_ADMIN_COMMAND} - @username"
            )
            return
        listed = "\n".join(
            f"• {record.get('display_name') or record['user_id']}"
            + (f" (@{record['username']})" if record.get("username") else "")
            for record in managers
        )
        await reply(f"Могут выдавать значки:\n{listed}")
        return

    revoking = argument.startswith("-")
    target_name = argument.lstrip("-").strip()
    if not target_name:
        await reply(f"Формат: {BADGE_ADMIN_COMMAND} - @username")
        return

    target, _, _, _, _ = await stats.resolve_stat_target(
        telethon_client, entry, entry, target_name, None, "", tz, log=log
    )
    if target is None:
        await reply("Не нашёл такого участника в статистике чата.")
        return

    if revoking:
        removed = stats.revoke_badge_manager(entry, target.user_id)
        await reply(
            f"{target.display_name} больше не может выдавать значки."
            if removed
            else f"У {target.display_name} и так не было этого права."
        )
        return

    granted = stats.grant_badge_manager(
        entry, target.user_id, target.username, target.display_name,
        actor.get("id"), _display_name(actor),
    )
    await reply(
        f"{target.display_name} теперь может создавать и выдавать значки.\n"
        "Кнопка появится у него в /cabinet."
        if granted
        else f"{target.display_name} уже мог это делать."
    )


async def handle_via_cleaner_command(
    api: TelegramBotAPI,
    message: dict,
    entry: str | None,
    admin_chat_id: int | None,
    log=print,
) -> None:
    """/viacleaner -- the ViaCleaner settings menu (see via_cleaner.py).

    DM-only, and gated on being an administrator of the home chat, exactly like every
    other management command here. The menu itself carries the whole feature: there are no
    sub-commands and no arguments to remember, because the one thing an administrator ever
    does with this is switch it on and pick how long a via-message may stand.
    """
    dm_chat_id = message["chat"]["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}

    async def reply(text: str) -> None:
        try:
            await api.send_message(dm_chat_id, text, reply_to_message_id=reply_to, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer /viacleaner:\n{traceback.format_exc()}")

    if entry is None or admin_chat_id is None:
        await reply("Основной чат не настроен.")
        return
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, actor):
        await reply("Настройками ViaCleaner управляют только администраторы чата.")
        return

    try:
        await api.send_message(
            dm_chat_id,
            via_cleaner.menu_text(entry),
            reply_to_message_id=reply_to,
            parse_mode="HTML",
            reply_markup=via_cleaner.menu_keyboard(entry),
        )
    except Exception:
        log(f"[bot_listener] failed to open the ViaCleaner menu:\n{traceback.format_exc()}")
        await reply("Не удалось открыть настройки. Попробуй ещё раз.")


async def _edit_via_cleaner_screen(
    api: TelegramBotAPI, chat_id, message_id: int, entry: str, screen: str, log=print,
) -> None:
    """Redraw the open menu in place -- one definition, so every button that changes
    something ends on a screen that already reflects the change."""
    text = via_cleaner.delay_text(entry) if screen == "delays" else via_cleaner.menu_text(entry)
    keyboard = via_cleaner.delay_keyboard(entry) if screen == "delays" else via_cleaner.menu_keyboard(entry)
    try:
        await api.edit_message_text(chat_id, message_id, text, reply_markup=keyboard, parse_mode="HTML")
    except Exception:
        log(f"[bot_listener] failed to redraw the ViaCleaner menu:\n{traceback.format_exc()}")


async def handle_via_cleaner_callback(
    api: TelegramBotAPI,
    telethon_client,
    callback: dict,
    entry: str | None,
    known_chat_ids: dict[str, int],
    log=print,
) -> None:
    """The ViaCleaner menu's buttons.

    The spinner is stopped FIRST, before anything that can wait: the administrator check
    below needs the home chat's id, and resolving one goes through the Telethon session,
    which -- when unwell -- waits rather than failing, leaving a button spinning for ever.
    Nothing here needs a toast to explain itself; every button's effect is visible in the
    screen it redraws.
    """
    callback_id = callback["id"]
    await api.answer_callback_query(callback_id)

    parsed = via_cleaner.parse_callback(callback.get("data") or "")
    if parsed is None:
        return
    action, argument = parsed
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    presser = callback.get("from") or {}
    if entry is None or chat_id is None or message_id is None:
        return

    # Re-checked rather than trusted: the menu only ever exists in the DM of somebody who
    # was an administrator when it was opened, so this can only differ if they have since
    # stopped being one -- in which case the buttons must stop working, not keep working
    # because the message is still on their screen.
    admin_chat_id = await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
    if admin_chat_id is None or not await _is_chat_admin_or_privileged(api, admin_chat_id, presser):
        try:
            await api.edit_message_text(
                chat_id, message_id,
                "Настройками ViaCleaner управляют только администраторы чата.",
                parse_mode=None,
            )
        except Exception:
            log(f"[bot_listener] failed to close the ViaCleaner menu:\n{traceback.format_exc()}")
        return

    by = _display_name(presser)
    if action == "toggle":
        current = via_cleaner.settings(entry)
        updated = via_cleaner.set_enabled(entry, not current["enabled"], by=by)
        log(
            f"[bot_listener] ViaCleaner in '{entry}' turned "
            + ("on" if updated["enabled"] else "off")
            + f" by {by}"
        )
        await _edit_via_cleaner_screen(api, chat_id, message_id, entry, "menu", log=log)
        return
    if action == "delays":
        await _edit_via_cleaner_screen(api, chat_id, message_id, entry, "delays", log=log)
        return
    if action == "delay":
        try:
            seconds = int(argument)
        except (TypeError, ValueError):
            return
        updated = via_cleaner.set_delay(entry, seconds, by=by)
        log(
            f"[bot_listener] ViaCleaner delay in '{entry}' set to "
            f"{updated['delay_seconds']}s by {by}"
        )
        # Back to the root screen rather than staying here: it names the chosen delay in a
        # sentence, which is a better confirmation than a tick beside a button, and it is
        # the screen somebody who is finished wants to be on.
        await _edit_via_cleaner_screen(api, chat_id, message_id, entry, "menu", log=log)
        return
    await _edit_via_cleaner_screen(api, chat_id, message_id, entry, "menu", log=log)


# --------------------------------------------------------------------------- /tripo
#
# Photos in, a 3D model out, through image generator web's Tripo endpoint (see tripo.py).
# The panel and the photos live in tripo_flows, keyed by user id. A restart loses them,
# which costs a re-sent photo. It does not lose a model: a running generation's message
# carries its Tripo task id on a button that fetches the result from any process.
#
# Each generation costs the owner real Tripo credits, so everybody else spends a bot credit
# on it: taken when "Отправить" is pressed, given back if no model came of it. Only the owner
# grants credits (/tripocredits); the owner never needs any.

TRIPO_OWNER_ONLY = "Начислять кредиты Tripo может только владелец бота."
# Tasks a "Проверить результат" / "Новая ссылка" press is already working on, so a
# double-tap does not download and send the same model twice.
_TRIPO_CHECKING: set[str] = set()


def _tripo_is_owner(user: dict | None) -> bool:
    """The owner generates for free and is the only one who grants credits. A username
    check, not a chat-administrator one: being a chat admin spends nobody's Tripo money,
    and nothing here should wait on the Telethon session. BAN_USERNAMES is the owner;
    PRIVILEGED_MANAGEMENT_USERNAMES is a delegate list that may grow, and a delegate must
    not be able to hand out the owner's Tripo money."""
    return _is_ban_owner(user)


def _tripo_credits(flow: dict) -> int | None:
    """What the panel shows: the balance, or None for the owner, who needs none."""
    return None if flow["unlimited"] else tripo.balance(flow["user_id"])


def _tripo_live_flow(tripo_flows: dict, user_id) -> dict | None:
    flow = tripo_flows.get(user_id)
    if flow is not None and tripo.is_expired(flow, time.monotonic()):
        flow["closed"] = True
        tripo_flows.pop(user_id, None)
        return None
    return flow


async def _tripo_post_panel(api: TelegramBotAPI, flow: dict, log=print) -> None:
    """Put the panel at the bottom of the DM, below the photos just sent, and remove the
    one above them. Locked so two refreshes can never leave two panels behind."""
    async with flow["lock"]:
        if flow.get("closed"):
            return
        if flow["panel_id"]:
            await api.delete_message(flow["chat_id"], flow["panel_id"])
            flow["panel_id"] = None
        credits = _tripo_credits(flow)
        try:
            sent = await api.send_message(
                flow["chat_id"], tripo.panel_text(flow, credits),
                parse_mode="HTML", reply_markup=tripo.panel_keyboard(flow, credits),
            )
        except Exception:
            log(f"[bot_listener] failed to post the /tripo panel:\n{traceback.format_exc()}")
            return
        flow["panel_id"] = (sent or {}).get("message_id")


async def _tripo_redraw_panel(api: TelegramBotAPI, flow: dict, log=print) -> None:
    if not flow["panel_id"]:
        return
    credits = _tripo_credits(flow)
    try:
        await api.edit_message_text(
            flow["chat_id"], flow["panel_id"], tripo.panel_text(flow, credits),
            reply_markup=tripo.panel_keyboard(flow, credits), parse_mode="HTML",
        )
    except Exception:
        log(f"[bot_listener] failed to redraw the /tripo panel:\n{traceback.format_exc()}")


def _tripo_spawn(coro, background_tasks: set) -> None:
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def _tripo_refresh_later(api: TelegramBotAPI, flow: dict, background_tasks: set, log=print) -> None:
    """Move the panel below the photos once they stop arriving. An album reaches the bot
    as one message per photo; this posts one panel after the last, not one per photo."""
    flow["photo_seq"] += 1
    seq = flow["photo_seq"]

    async def refresh() -> None:
        await asyncio.sleep(tripo.PANEL_REFRESH_DELAY_SECONDS)
        if flow["photo_seq"] == seq:
            await _tripo_post_panel(api, flow, log=log)

    _tripo_spawn(refresh(), background_tasks)


async def handle_tripo_command(
    api: TelegramBotAPI,
    message: dict,
    tripo_flows: dict,
    background_tasks: set,
    log=print,
) -> None:
    """/tripo -- opens the panel. DM-only. Starting again forgets the previous photos but
    leaves a generation that is already running to finish and deliver.

    Anybody but the owner needs a credit to open it. Opening it is also when the bot learns
    their id, so credits granted to their @username before then are handed over here.
    """
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    owner = _tripo_is_owner(actor)

    async def reply(text: str, parse_mode: str | None = None) -> None:
        try:
            await api.send_message(
                chat_id, text, reply_to_message_id=message["message_id"], parse_mode=parse_mode,
            )
        except Exception:
            log(f"[bot_listener] failed to answer /tripo:\n{traceback.format_exc()}")

    if not actor.get("id"):
        return
    if not owner and tripo.remember_user(actor)["credits"] < 1:
        # Balance first, then where to get more -- the same two lines the panel opens with.
        await reply(tripo.no_credits_text(), parse_mode="HTML")
        return

    previous = tripo_flows.pop(actor["id"], None)
    if previous is not None:
        previous["closed"] = True
        if previous["panel_id"]:
            await api.delete_message(previous["chat_id"], previous["panel_id"])
    flow = tripo.new_flow(actor["id"], chat_id, time.monotonic(), unlimited=owner)
    flow["lock"] = asyncio.Lock()
    tripo_flows[actor["id"]] = flow
    # "/tripo" typed as a photo's caption: that photo is the front view.
    file_id, problem = tripo.image_from_message(message)
    if file_id:
        tripo.accept_photo(flow, file_id)
    await _tripo_post_panel(api, flow, log=log)
    if problem:
        await reply(problem)


async def maybe_handle_tripo_photo(
    api: TelegramBotAPI,
    message: dict,
    tripo_flows: dict,
    background_tasks: set,
    log=print,
) -> bool:
    """A picture sent to the DM while the /tripo panel is open fills the selected view.
    Returns whether the message was taken."""
    if (message.get("chat") or {}).get("type") != "private":
        return False
    flow = _tripo_live_flow(tripo_flows, (message.get("from") or {}).get("id"))
    if flow is None:
        return False
    file_id, problem = tripo.image_from_message(message)
    if problem:
        try:
            await api.send_message(
                flow["chat_id"], problem, reply_to_message_id=message["message_id"], parse_mode=None,
            )
        except Exception:
            log(f"[bot_listener] failed to refuse a /tripo file:\n{traceback.format_exc()}")
        return True
    if not file_id:
        return False
    tripo.accept_photo(flow, file_id)
    flow["touched"] = time.monotonic()
    _tripo_refresh_later(api, flow, background_tasks, log=log)
    return True


async def handle_tripo_callback(
    api: TelegramBotAPI,
    callback: dict,
    tripo_flows: dict,
    background_tasks: set,
    log=print,
) -> None:
    """The panel's buttons, and the task buttons on a generation's messages.

    Every branch decides its toast from memory alone and answers before anything that
    touches the network, so no button is ever left spinning.
    """
    callback_id = callback["id"]
    parsed = tripo.parse_callback(callback.get("data") or "")
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    presser = callback.get("from") or {}
    if parsed is None or chat_id is None or message_id is None:
        await api.answer_callback_query(callback_id)
        return
    action, argument = parsed

    if action in ("task", "link"):
        # These buttons only ever sit on somebody's own generation, but a stranger must not
        # be able to make the bot download models on their behalf either.
        if not argument or not (_tripo_is_owner(presser) or tripo.is_known(presser.get("id"))):
            await api.answer_callback_query(callback_id)
            return
        running = next(
            (f for f in tripo_flows.values() if f["running"] and f["task_id"] == argument), None,
        )
        if running is not None:
            await api.answer_callback_query(callback_id, f"Ещё генерируется: {running['progress']}%")
            return
        if argument in _TRIPO_CHECKING:
            await api.answer_callback_query(callback_id, "Уже проверяю.")
            return
        await api.answer_callback_query(callback_id, "Проверяю…")
        _TRIPO_CHECKING.add(argument)
        _tripo_spawn(
            _tripo_check_task(api, chat_id, argument, links_only=action == "link", log=log),
            background_tasks,
        )
        return

    user_id = presser.get("id")
    flow = _tripo_live_flow(tripo_flows, user_id)
    if flow is None or flow["panel_id"] != message_id:
        await api.answer_callback_query(callback_id, "Эта панель устарела. Набери /tripo.")
        try:
            await api.edit_message_reply_markup(chat_id, message_id)
        except Exception:
            pass
        return
    flow["touched"] = time.monotonic()

    if action == "go":
        if "front" not in flow["views"]:
            await api.answer_callback_query(callback_id, "Сначала пришли фото спереди.")
            return
        if flow["running"]:
            await api.answer_callback_query(callback_id, "Генерация уже идёт.")
            return
        # Taken before anything is sent, so two panels cannot spend one credit twice; given
        # back by _tripo_run if no model comes of it.
        charged = not flow["unlimited"]
        if charged and not tripo.spend_credit(user_id):
            await api.answer_callback_query(callback_id, "Кредиты закончились. Их начисляет владелец бота.")
            await _tripo_redraw_panel(api, flow, log=log)
            return
        await api.answer_callback_query(callback_id)
        # Set before the task exists, so a double-tap lands on the check above.
        flow["running"] = True
        _tripo_spawn(_tripo_run(api, flow, tripo_flows, charged=charged, log=log), background_tasks)
        return

    await api.answer_callback_query(callback_id)
    if action == "view" and argument in tripo.VIEWS:
        flow["target"] = argument
    elif action == "faces" and argument and argument.isdigit() and int(argument) in tripo.FACE_LIMITS:
        flow["faces"] = int(argument)
    elif action == "clear":
        flow["views"] = {}
        flow["target"] = "front"
    elif action == "cancel":
        flow["closed"] = True
        tripo_flows.pop(user_id, None)
        try:
            await api.edit_message_text(chat_id, message_id, "Tripo закрыт.", parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to close the /tripo panel:\n{traceback.format_exc()}")
        return
    await _tripo_redraw_panel(api, flow, log=log)


async def _tripo_run(
    api: TelegramBotAPI, flow: dict, tripo_flows: dict, charged: bool = False, log=print,
) -> None:
    """One generation, in the background: Telegram photos → image generator web → Tripo,
    then the model back into the DM.

    The panel message becomes the progress report. Afterwards a fresh panel is posted
    with the photos kept, so the same views at another polygon budget are one press away.

    A `charged` run gives its credit back when no model came of it: the task never started,
    or Tripo reported it failed. Not when it timed out (Tripo may still finish it, and the
    check button will fetch it) and not when only the delivery failed.
    """
    chat_id = flow["chat_id"]
    views = dict(flow["views"])
    faces = flow["faces"]
    status_id = flow["panel_id"]
    flow["panel_id"] = None
    flow["task_id"] = None
    flow["progress"] = 0
    shown = None

    async def show(line: str, keyboard: dict | None = None) -> None:
        nonlocal status_id, shown
        text = tripo.progress_text(views, faces, flow["task_id"], line)
        if (text, keyboard) == shown:
            return
        shown = (text, keyboard)
        try:
            if status_id:
                await api.edit_message_text(
                    chat_id, status_id, text,
                    reply_markup=keyboard or {"inline_keyboard": []}, parse_mode="HTML",
                )
            else:
                sent = await api.send_message(chat_id, text, parse_mode="HTML", reply_markup=keyboard)
                status_id = (sent or {}).get("message_id")
        except Exception:
            log(f"[bot_listener] failed to report /tripo progress:\n{traceback.format_exc()}")

    def task_buttons() -> dict | None:
        return tripo.task_keyboard(flow["task_id"]) if flow["task_id"] else None

    def refund(error: Exception | None = None) -> str:
        if not charged or not (flow["task_id"] is None or isinstance(error, tripo.TripoTaskFailed)):
            return ""
        try:
            left = tripo.refund_credit(flow["user_id"], flow["task_id"])
        except Exception:
            log(f"[bot_listener] /tripo could not refund a credit:\n{traceback.format_exc()}")
            return ""
        return f" Кредит возвращён, осталось {left}."

    try:
        endpoint = tripo.web_endpoint()
        await show("Готовлю фото…")
        images = {view: await api.download_file(file_id) for view, file_id in views.items()}
        encoded = await asyncio.to_thread(tripo.prepare_images, images)
        async with aiohttp.ClientSession() as session:
            client = tripo.TripoWebClient(session, endpoint, tripo.api_key())
            await show("Отправляю в Tripo…")
            flow["task_id"] = await client.submit(
                tripo.submit_payload(encoded, faces),
                on_wait=lambda: show("Tripo занят, жду свободного места…"),
            )
            log(
                f"[bot_listener] /tripo task {flow['task_id']} started: "
                f"{', '.join(views)} at {tripo.format_faces(faces)}"
            )
            await show("Генерация: 0%", task_buttons())
            result = await _tripo_poll(client, flow, lambda: show(
                f"Генерация: {flow['progress']}%", task_buttons(),
            ))
            if result.get("status") != "success":
                raise tripo.TripoTaskFailed(
                    result.get("errorMessage") or f"задача завершилась со статусом {result.get('status')}"
                )
            await show("Готово, загружаю модель…", task_buttons())
            await _tripo_deliver(api, client, chat_id, flow["task_id"], result, faces, views, log=log)
        await show("Готово.")
    except tripo.TripoWebError as e:
        await show(f"Не получилось: {html.escape(str(e).rstrip('.'))}.{refund(e)}", task_buttons())
    except ChatSummaryError as e:
        log(f"[bot_listener] /tripo failed on a Telegram call: {e}")
        await show(f"Не получилось: Telegram не отдал фото или не принял файл.{refund(e)}", task_buttons())
    except Exception as e:
        log(f"[bot_listener] /tripo generation failed:\n{traceback.format_exc()}")
        await show(f"Не получилось: внутренняя ошибка, подробности в логе.{refund(e)}", task_buttons())
    finally:
        flow["running"] = False
        if tripo_flows.get(flow["user_id"]) is flow and not flow.get("closed"):
            flow["touched"] = time.monotonic()
            await _tripo_post_panel(api, flow, log=log)


async def _tripo_poll(client, flow: dict, on_progress) -> dict:
    """Ask for the task's status until Tripo reports it finished. A failed status read is
    asked again on the next tick; the task keeps running on Tripo's side regardless."""
    for _ in range(tripo.POLL_LIMIT):
        await asyncio.sleep(tripo.POLL_INTERVAL_SECONDS)
        try:
            result = await client.status(flow["task_id"])
        except tripo.TripoWebError as e:
            if e.status is None or e.status == 429 or e.status >= 500:
                continue
            raise
        flow["progress"] = int(result.get("progress") or 0)
        if result.get("done"):
            return result
        await on_progress()
    raise tripo.TripoWebError("Tripo не закончил за 20 минут. Проверь результат кнопкой позже.")


async def _tripo_deliver(
    api: TelegramBotAPI, client, chat_id, task_id: str, result: dict,
    faces: int | None, views, log=print,
) -> None:
    """Send a finished task's model to the DM, with Tripo's render above it.

    Tripo's links expire minutes after a task ends, so the model is fetched at once, and a
    failed fetch asks the task for a fresh link once. The GLB is then turned into an STL
    (or, too big for that, an OBJ) and zipped if Telegram's 50 MB upload limit needs it, all
    in one worker thread (tripo.file_to_send); a model too big even so goes out as a link.
    """
    files = result.get("files") or []
    model = tripo.model_file(files)
    if model is None:
        raise tripo.TripoWebError("Tripo не вернул файл модели.")
    caption = "Tripo 3D"
    if faces:
        caption += f" · {tripo.format_faces(faces)}"
    if views:
        caption += f" · виды: {tripo.view_names(views)}"

    with tempfile.TemporaryDirectory(prefix="tripo-") as folder:
        folder = Path(folder)
        render = tripo.preview_file(files)
        if render is not None:
            try:
                raw = folder / "render.img"
                await client.download(render["Url"], raw, limit=tripo.TELEGRAM_DOWNLOAD_LIMIT)
                data = await asyncio.to_thread(raw.read_bytes)
                photo = await asyncio.to_thread(tripo.preview_to_jpeg, data, folder / "render.jpg")
                await api.send_photo_file(chat_id, photo, caption=caption)
            except Exception:
                # The model is what was paid for; a missing picture of it is not worth failing over.
                log(f"[bot_listener] /tripo render not sent:\n{traceback.format_exc()}")

        path = folder / tripo.model_name(task_id, faces, model.get("Type") or "glb")
        try:
            await client.download(model["Url"], path)
        except tripo.TripoWebError:
            fresh = tripo.model_file((await client.status(task_id)).get("files") or [])
            if fresh is None:
                raise
            model = fresh
            await client.download(model["Url"], path)
        sendable, note = await asyncio.to_thread(tripo.file_to_send, path, log)
        if sendable is not None:
            await api.send_document_file(
                chat_id, sendable, caption=f"{caption}\n{note}" if note else caption,
            )
            return
    await _tripo_send_link(api, chat_id, task_id, model, caption)


async def _tripo_send_link(api: TelegramBotAPI, chat_id, task_id: str, model: dict, caption: str) -> None:
    kind = (model.get("Type") or "GLB").upper()
    await api.send_message(
        chat_id,
        f"{html.escape(caption)}\n\nМодель больше 50 МБ даже в архиве, а это предел Telegram "
        f"для ботов. Ссылка живёт несколько минут, кнопка ниже выдаёт новую.\n"
        f'<a href="{html.escape(model["Url"], quote=True)}">Скачать {kind}</a>',
        parse_mode="HTML",
        reply_markup=tripo.link_keyboard(task_id),
    )


async def _tripo_check_task(api: TelegramBotAPI, chat_id, task_id: str, links_only: bool, log=print) -> None:
    """The "Проверить результат" and "Новая ссылка" buttons: one status read, then the
    model, or only a fresh link to it. This is what recovers a model whose generation was
    running when the bot restarted: Tripo finished it, and charged for it, regardless."""
    try:
        endpoint = tripo.web_endpoint()
        async with aiohttp.ClientSession() as session:
            client = tripo.TripoWebClient(session, endpoint, tripo.api_key())
            result = await client.status(task_id)
            model = tripo.model_file(result.get("files") or [])
            if not result.get("done"):
                text = f"Tripo ещё генерирует: {int(result.get('progress') or 0)}%."
            elif result.get("status") != "success":
                text = f"Задача не удалась: {result.get('errorMessage') or result.get('status')}"
            elif model is None:
                text = "Tripo не вернул файл модели."
            elif links_only:
                await _tripo_send_link(api, chat_id, task_id, model, "Tripo 3D")
                return
            else:
                await _tripo_deliver(api, client, chat_id, task_id, result, None, {}, log=log)
                return
        await api.send_message(chat_id, text, parse_mode=None)
    except tripo.TripoWebError as e:
        try:
            await api.send_message(chat_id, f"Не получилось: {e}", parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to report a /tripo check:\n{traceback.format_exc()}")
    except Exception:
        log(f"[bot_listener] /tripo check of {task_id} failed:\n{traceback.format_exc()}")
    finally:
        _TRIPO_CHECKING.discard(task_id)


async def handle_tripo_credits_command(
    api: TelegramBotAPI, message: dict, command_text: str, log=print,
) -> None:
    """/tripocredits -- the owner's ledger. With no argument it lists every balance;
    "@username 5" grants, "@username -2" takes away. A person the bot already knows is told
    about a grant in their DM; a username it has never seen keeps the credits waiting until
    they open /tripo."""
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}

    async def reply(text: str, parse_mode: str | None = None) -> None:
        try:
            await api.send_message(
                chat_id, text, reply_to_message_id=message["message_id"], parse_mode=parse_mode,
            )
        except Exception:
            log(f"[bot_listener] failed to answer /tripocredits:\n{traceback.format_exc()}")

    if not _tripo_is_owner(actor):
        await reply(TRIPO_OWNER_ONLY)
        return
    argument = command_text[len(tripo.CREDITS_COMMAND):].strip()
    if not argument:
        await reply(tripo.credits_overview(), parse_mode="HTML")
        return
    parsed = tripo.parse_credit_change(argument)
    if isinstance(parsed, str):
        await reply(parsed)
        return
    target, change = parsed
    result = tripo.change_credits(target, change, by=_display_name(actor))
    log(f"[bot_listener] /tripocredits {change:+d} for {result['label']}, now {result['credits']}")
    verb = f"Начислено {change}" if change > 0 else f"Списано {-change}"
    text = f"{verb}. У {result['label']} теперь {result['credits']}."
    if result["pending"]:
        text += (
            f" Бот ещё не знает {result['label']}: кредиты дождутся, когда этот человек "
            "напишет боту /tripo."
        )
    elif change > 0:
        try:
            await api.send_message(
                int(result["user_id"]),
                f"Тебе начислено кредитов Tripo: {change}. Баланс: {result['credits']}. "
                "Один кредит — одна 3D-модель из фото: открой /tripo.",
                parse_mode=None,
            )
            text += " Уведомил в личке."
        except Exception:
            text += " Написать в личку не вышло: пусть сам откроет бота и наберёт /tripo."
    await reply(text)


async def handle_admin_command(
    api: TelegramBotAPI,
    message: dict,
    entry: str | None,
    admin_chat_id: int | None,
    log=print,
) -> None:
    """/admin -- the management panel (see admin_menu.py).

    DM-only and administrator-gated, like every command it contains. It is the index for
    them, not a new permission: each button ends in the same handler the typed command
    runs, and that handler checks the same rights again on its own.
    """
    dm_chat_id = message["chat"]["id"]
    reply_to = message["message_id"]
    actor = message.get("from") or {}

    async def reply(text: str) -> None:
        try:
            await api.send_message(dm_chat_id, text, reply_to_message_id=reply_to, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to answer /admin:\n{traceback.format_exc()}")

    if entry is None or admin_chat_id is None:
        await reply("Основной чат не настроен.")
        return
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, actor):
        await reply(ADMIN_PANEL_REFUSAL)
        return

    try:
        await api.send_message(
            dm_chat_id,
            admin_menu.menu_text(game_open()),
            reply_to_message_id=reply_to,
            parse_mode="HTML",
            reply_markup=admin_menu.menu_keyboard(game_open()),
        )
    except Exception:
        log(f"[bot_listener] failed to open the admin panel:\n{traceback.format_exc()}")
        await reply("Не удалось открыть панель. Попробуй ещё раз.")


async def _run_admin_action(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    item: dict,
    message: dict,
    command_text: str,
    entry: str | None,
    admin_chat_id: int | None,
    bot_username: str | None,
    background_tasks: set,
    known_chat_ids: dict[str, int],
    badge_flows: dict[str, dict],
    button_builder_flows: dict[str, dict],
    vote_chat_flows: dict[str, dict],
    log=print,
) -> None:
    """Hand one panel action to the very handler its typed command uses.

    `message` is either the administrator's real reply (for an `ask`) or one built from
    the button press (for `open` and `confirm`) -- the handlers read only `chat`,
    `message_id` and `from`, all of which a callback carries. Going through them rather
    than around them is the whole design: the permission check, the argument parsing and
    the wording all stay in one place, and the panel cannot drift from the command.
    """
    action_id = item["id"]
    if action_id == "broadcast":
        await handle_broadcast_command(
            api, telethon_client, message, entry, admin_chat_id, vote_chat_flows, log=log,
        )
    elif action_id == "people":
        # "/vote люди" -- the message carries that text, which is how /vote finds it.
        await handle_vote_command(
            api, telethon_client, cfg, tz, message, entry, bot_username,
            background_tasks, log=log, vote_chat_flows=vote_chat_flows,
        )
    elif action_id == "send":
        await handle_send_command(api, message, command_text, entry, admin_chat_id, log=log)
    elif action_id == "preview":
        await handle_preview_command(
            api, telethon_client, message, command_text, entry, known_chat_ids, log=log,
        )
    elif action_id == "buttons":
        await handle_button_builder_command(
            api, message, entry, admin_chat_id, button_builder_flows,
        )
    elif action_id == "via":
        await handle_via_cleaner_command(api, message, entry, admin_chat_id, log=log)
    elif action_id == "vote":
        await handle_vote_command(
            api, telethon_client, cfg, tz, message, entry, bot_username,
            background_tasks, log=log, vote_chat_flows=vote_chat_flows,
        )
    elif action_id == "vote2":
        await handle_arena_command(
            api, telethon_client, cfg, tz, message, entry, bot_username,
            background_tasks, log=log, vote_chat_flows=vote_chat_flows,
        )
    elif action_id == "vote3":
        await handle_nominations_command(
            api, telethon_client, cfg, tz, message, entry, bot_username,
            background_tasks, log=log,
        )
    elif action_id == "backup":
        await handle_backup_command(api, telethon_client, message, entry, log=log)
    elif action_id == "votelog":
        await handle_votelog_command(api, telethon_client, message, entry, command_text, log=log)
    elif action_id == "badge":
        await handle_badge_command(api, message, entry, admin_chat_id, badge_flows)
    elif action_id == "badgeadmin":
        await handle_badge_admin_command(
            api, telethon_client, message, command_text, entry, admin_chat_id, tz, log=log,
        )
    elif action_id == "weekwinner":
        await handle_week_winner_command(
            api, telethon_client, message, command_text, entry, admin_chat_id, tz, log=log,
        )
    elif action_id == "deletepokras":
        await handle_delete_pokras_command(
            api, telethon_client, message, command_text, entry, admin_chat_id, tz, log=log,
        )
    elif action_id in ("banuser", "unbanuser"):
        await handle_ban_command(
            api, telethon_client, message, command_text, entry, known_chat_ids,
            unban=action_id == "unbanuser", log=log,
        )
    elif action_id in ("mutebot", "unmutebot"):
        await handle_ban_command(
            api, telethon_client, message, command_text, entry, known_chat_ids,
            unban=action_id == "unmutebot", mute=True, log=log,
        )
    elif action_id == "plant":
        await handle_plant_command(api, message, entry, admin_chat_id, log=log)
    elif action_id == "plantreminder":
        await handle_plant_reminder_command(api, message, entry, admin_chat_id, log=log)
    elif action_id == "replant":
        await handle_replant_command(
            api, telethon_client, message, entry, admin_chat_id, tz, log=log,
        )
    elif action_id == "arenanews":
        await handle_arena_news_command(
            api, telethon_client, message, entry or "", command_text, entry,
            known_chat_ids, log=log,
        )
    else:  # pragma: no cover -- an action in the catalogue with nothing wired to it
        log(f"[bot_listener] admin panel has no handler for {action_id!r}")


def _admin_message_from_callback(callback: dict, command_text: str) -> dict:
    """The button press, shaped like the command message a handler expects.

    Carries `text` as well as the three obvious fields, because /vote and /vote2 read it
    to find their sub-command: they would still open their root panel without it, but a
    stand-in that is only accidentally right is one bad afternoon away from being wrong.
    Replies thread onto the panel itself, which is what an administrator who pressed a
    button on it is looking at anyway.
    """
    message = callback.get("message") or {}
    return {
        "chat": message.get("chat") or {},
        "message_id": message.get("message_id"),
        "from": callback.get("from") or {},
        "text": command_text,
    }


async def handle_admin_callback(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    callback: dict,
    entry: str | None,
    admin_flows: dict[str, dict],
    bot_username: str | None,
    background_tasks: set,
    known_chat_ids: dict[str, int],
    badge_flows: dict[str, dict],
    button_builder_flows: dict[str, dict],
    vote_chat_flows: dict[str, dict],
    log=print,
) -> None:
    """The panel's buttons.

    The spinner is stopped first, before the home chat is resolved: resolving goes through
    the Telethon session, which when unwell waits rather than failing, and a button that
    never reaches answerCallbackQuery spins on screen for ever.
    """
    callback_id = callback["id"]
    await api.answer_callback_query(callback_id)

    parsed = admin_menu.parse_callback(callback.get("data") or "")
    if parsed is None:
        return
    step, action_id = parsed
    source = callback.get("message") or {}
    chat = source.get("chat") or {}
    chat_id = chat.get("id")
    message_id = source.get("message_id")
    presser = callback.get("from") or {}
    if chat_id is None or message_id is None:
        return

    async def redraw(text: str, keyboard: dict | None, parse_mode: str | None) -> None:
        try:
            await api.edit_message_text(
                chat_id, message_id, text, reply_markup=keyboard, parse_mode=parse_mode,
            )
        except Exception:
            log(f"[bot_listener] failed to redraw the admin panel:\n{traceback.format_exc()}")

    async def refuse(text: str) -> None:
        # «🛠 Админка» sits on somebody else's screen -- the /vote panel, which a badge
        # delegate sees too, or the cabinet -- so its refusal is a new message: redrawing
        # would wipe the screen it was pressed on.
        if step != "open":
            await redraw(text, None, None)
            return
        try:
            await api.send_message(chat_id, text, reply_to_message_id=message_id, parse_mode=None)
        except Exception:
            log(f"[bot_listener] failed to refuse the admin panel:\n{traceback.format_exc()}")

    admin_chat_id = (
        await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
        if entry
        else None
    )
    if entry is None or admin_chat_id is None:
        await refuse("Основной чат не настроен.")
        return
    # Re-checked rather than trusted: the panel only ever exists in the DM of somebody who
    # was an administrator when it was opened, so this differs only if they have stopped
    # being one -- in which case the buttons must stop working, not keep working because
    # the message is still on their screen. Every handler below checks again anyway; this
    # one is here so a stranger never even reaches a force-reply prompt.
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, presser):
        await refuse(ADMIN_PANEL_REFUSAL)
        return

    if step == "menu":
        await redraw(admin_menu.menu_text(game_open()), admin_menu.menu_keyboard(game_open()), "HTML")
        return
    if step == "open":
        # «🛠 Админка» on the /vote panel or in the cabinet: the panel as a new message,
        # leaving the screen the button sat on where it was.
        try:
            await api.send_message(
                chat_id, admin_menu.menu_text(game_open()), reply_to_message_id=message_id,
                parse_mode="HTML", reply_markup=admin_menu.menu_keyboard(game_open()),
            )
        except Exception:
            log(f"[bot_listener] failed to open the admin panel:\n{traceback.format_exc()}")
        return

    item = admin_menu.action(action_id)
    if item is None:
        await redraw(admin_menu.menu_text(game_open()), admin_menu.menu_keyboard(game_open()), "HTML")
        return

    if step == "run" and item["kind"] == "confirm":
        # Everything that writes into the group, or resets something shared, asks first.
        # One stray tap must not be able to post to 190 people or start the tree over.
        await redraw(admin_menu.confirm_text(item), admin_menu.confirm_keyboard(item), None)
        return

    if step == "run" and item["kind"] == "ask":
        try:
            prompt = await api.send_message(
                chat_id, admin_menu.prompt_text(item),
                reply_to_message_id=message_id,
                reply_markup={"force_reply": True, "selective": True},
                parse_mode=None,
            )
        except Exception:
            log(f"[bot_listener] failed to ask for {action_id!r}:\n{traceback.format_exc()}")
            return
        admin_flows[uuid.uuid4().hex] = {
            "chat_id": chat_id,
            "user_id": presser.get("id"),
            "action_id": action_id,
            "awaiting": "argument",
            "prompt_message_id": (prompt or {}).get("message_id"),
            "created_at": time.monotonic(),
        }
        return

    log(f"[bot_listener] admin panel: {_display_name(presser)} ran {item['command']}")
    await _run_admin_action(
        api, telethon_client, cfg, tz, item,
        _admin_message_from_callback(callback, item["command"]),
        item["command"], entry, admin_chat_id, bot_username, background_tasks,
        known_chat_ids, badge_flows, button_builder_flows, vote_chat_flows, log=log,
    )
    if step == "go":
        # A confirmed action leaves the confirmation screen behind; the panel is what the
        # administrator wants back, not the question they have already answered.
        await redraw(admin_menu.menu_text(game_open()), admin_menu.menu_keyboard(game_open()), "HTML")


async def handle_admin_text_input(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    entry: str | None,
    admin_flows: dict[str, dict],
    bot_username: str | None,
    background_tasks: set,
    known_chat_ids: dict[str, int],
    badge_flows: dict[str, dict],
    button_builder_flows: dict[str, dict],
    vote_chat_flows: dict[str, dict],
    log=print,
) -> bool:
    """Consumes the reply to an `ask` button's force-reply and runs the command with it.

    Correlated on the prompt's own message id, like every other force-reply flow here, so
    an administrator with several prompts open answers whichever one they replied to
    rather than the most recent one.
    """
    chat_id = (message.get("chat") or {}).get("id")
    actor = message.get("from") or {}
    replied_message_id = (message.get("reply_to_message") or {}).get("message_id")
    if replied_message_id is None:
        return False
    flow_pair = next(
        (
            (flow_id, flow)
            for flow_id, flow in admin_flows.items()
            if flow.get("chat_id") == chat_id
            and flow.get("user_id") == actor.get("id")
            and flow.get("prompt_message_id") == replied_message_id
            and time.monotonic() - flow["created_at"] <= admin_menu.FLOW_TTL_SECONDS
        ),
        None,
    )
    if flow_pair is None:
        return False
    flow_id, flow = flow_pair
    # Dropped whatever happens next: this prompt asked one question and now has its
    # answer. Leaving it open would let a later reply to the same message run the command
    # a second time -- which for /send is a second post to the chat.
    admin_flows.pop(flow_id, None)

    item = admin_menu.action(flow.get("action_id") or "")
    if item is None:
        return True
    text = (message.get("text") or message.get("caption") or "").strip()
    if not text or admin_menu.is_cancel(text):
        try:
            await api.send_message(
                chat_id, "Отменено.",
                reply_to_message_id=message.get("message_id"), parse_mode=None,
            )
        except Exception:
            log(f"[bot_listener] failed to confirm an admin cancel:\n{traceback.format_exc()}")
        return True

    admin_chat_id = (
        await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
        if entry
        else None
    )
    log(f"[bot_listener] admin panel: {_display_name(actor)} ran {item['command']}")
    try:
        # No permission check here on purpose: the handler about to run has its own, and
        # it is the one that has always decided this. A second gate would be a second
        # answer to the same question, and the two would eventually disagree.
        await _run_admin_action(
            api, telethon_client, cfg, tz, item, message, f"{item['command']} {text}",
            entry, admin_chat_id, bot_username, background_tasks, known_chat_ids,
            badge_flows, button_builder_flows, vote_chat_flows, log=log,
        )
    except Exception:
        log(f"[bot_listener] admin panel action {item['id']!r} failed:\n{traceback.format_exc()}")
        try:
            await api.send_message(
                chat_id,
                "Не получилось. Попробуй ещё раз или набери команду вручную.",
                reply_to_message_id=message.get("message_id"), parse_mode=None,
            )
        except Exception:
            pass
    return True


def _is_chat_allowed(allowed_chats: set[str], chat: dict) -> bool:
    # A private chat (DM) with the bot itself is always a legitimate input channel,
    # regardless of the group allowlist -- see _home_chat_ref: it's how you ask about the
    # group without posting in it.
    if chat.get("type") == "private":
        return True
    if not allowed_chats:
        return True
    username = (chat.get("username") or "").lower()
    title = (chat.get("title") or "").lower()
    chat_id = str(chat.get("id", ""))
    return username in allowed_chats or title in allowed_chats or chat_id in allowed_chats


def _match_allowed_chat(chat: dict, allowed_chats_original: list[str]) -> str | None:
    """Like _is_chat_allowed, but returns the actual LISTENER_ALLOWED_CHATS entry
    (original casing) that matched a group chat, instead of a bool -- used to key
    known_chat_ids (see run_bot_listener) so anything queued by listener.py under that
    same entry string (a figurine reaction, a stats digest) can be resolved back to this
    Bot-API chat_id. Deliberately does NOT special-case private chats the way
    _is_chat_allowed does: a DM isn't a postable target for chat-wide content."""
    username = (chat.get("username") or "").lower()
    title = (chat.get("title") or "").lower()
    chat_id = str(chat.get("id", ""))
    for entry in allowed_chats_original:
        e = entry.lower().lstrip("@")
        if e in (username, title, chat_id):
            return entry
    return None


# How long any interactive path will wait on the Telethon session before giving up. Ten
# seconds is longer than a healthy resolve (milliseconds) and shorter than a member's
# patience with a button that appears to do nothing.
CHAT_RESOLVE_TIMEOUT_SECONDS = 10


async def _resolve_chat_id(telethon_client, entry: str, known_chat_ids: dict[str, int], log=print) -> int | None:
    """Bot-API chat_id for `entry` (a LISTENER_ALLOWED_CHATS string). known_chat_ids
    (learned passively as _dispatch_update observes live updates from that chat -- see
    the comment there) is checked first since it's free; on a miss, this actively resolves
    `entry` via the Telethon session instead of waiting for a future update to teach it.

    This works because Telethon's default "marked" peer ids (telethon.utils.get_peer_id,
    what event.chat_id etc. already use throughout this project) use exactly the same
    numbering the Bot API uses for chat_id -- -100<channel_id> for supergroups/channels,
    -chat_id for basic groups -- a stable, documented Telegram-wide convention, not
    something specific to this bot. Without this fallback, a chat the bot hasn't
    happened to see a live message from yet (e.g. right after a restart, or one whose
    only traffic is manual "пошути" DMs) would be permanently unreachable by chat_id."""
    chat_id = known_chat_ids.get(entry)
    if chat_id is not None:
        return chat_id
    try:
        # Bounded, because a Telethon session that cannot connect does not raise -- it
        # waits, indefinitely, retrying underneath. On an interactive path that is far
        # worse than failing: an inline button whose handler is stuck here never reaches
        # answerCallbackQuery, so the button spins forever with no error anywhere.
        entity = await asyncio.wait_for(
            resolve_chat(telethon_client, entry), timeout=CHAT_RESOLVE_TIMEOUT_SECONDS
        )
        chat_id = tl_utils.get_peer_id(entity)
    except asyncio.TimeoutError:
        log(f"[bot_listener] timed out resolving chat_id for '{entry}' -- is the Telethon session alive?")
        return None
    except Exception:
        log(f"[bot_listener] failed to resolve chat_id for '{entry}':\n{traceback.format_exc()}")
        return None
    known_chat_ids[entry] = chat_id
    return chat_id


def _home_chat_ref(cfg) -> str | None:
    """The one group chat a DM with the bot should be treated as being about, since a DM
    has no group history of its own to fetch. Only well-defined when LISTENER_ALLOWED_CHATS
    names exactly one chat -- with zero or multiple entries there's no unambiguous default."""
    if len(cfg.listener_allowed_chats) == 1:
        return cfg.listener_allowed_chats[0]
    return None


def _telegram_html(text: str) -> str:
    """Escapes arbitrary model output for Telegram HTML, then restores the one bit of
    formatting the summary prompt deliberately asks for: **bold topic names**.

    The prompt forbids every other kind of markdown and the model still emits some --
    `backticks` around commands and usernames above all -- which Telegram shows as
    literal symbols. Those are unwrapped here instead: backticks dropped, a "#" heading
    turned bold, a "* " bullet turned into "• ". Bold never spans a line break, so one
    stray ** cannot embolden every paragraph below it.

    Escaping first means usernames containing underscores and literal <, >, or & can
    never become malformed Telegram entities. Any unmatched ** remains harmless text.
    """
    lines = []
    for line in text.split("\n"):
        line = line.replace("`", "").rstrip()
        heading = re.match(r"\s*#{1,6}\s+(.+)", line)
        if heading:
            line = f"**{heading.group(1).strip('* ')}**"
        lines.append(re.sub(r"^(\s*)\* ", r"\1• ", line))
    escaped = html.escape("\n".join(lines), quote=False)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)


def _split_for_telegram(text: str, limit: int = MAX_REPLY_CHARS) -> list[str]:
    """Cuts a long answer into messages at the weakest boundary that fits: between
    paragraphs, then between lines, then between words. Slicing every `limit` characters
    used to cut through a word or a **bold** pair, leaving raw asterisks on both sides
    of the break. A boundary in the first half of the window is passed over so no
    message ends up a stub; only a single word longer than `limit` is ever hard-cut."""
    chunks = []
    rest = text.strip()
    while len(rest) > limit:
        window = rest[: limit + 1]
        cut = next(
            (pos for pos in (window.rfind(sep) for sep in ("\n\n", "\n")) if pos > limit // 2),
            window.rfind(" "),
        )
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks


async def send_long_bot_message(api: TelegramBotAPI, chat_id, text: str, reply_to_message_id: int | None) -> list[int]:
    sent_ids = []
    for index, chunk in enumerate(_split_for_telegram(text)):
        sent = await api.send_message(
            chat_id,
            _telegram_html(chunk),
            reply_to_message_id=reply_to_message_id if index == 0 else None,
            parse_mode="HTML",
        )
        if sent and "message_id" in sent:
            sent_ids.append(sent["message_id"])
    return sent_ids


def schedule_bot_delete(
    api: TelegramBotAPI,
    chat_id,
    message_ids: list[int],
    delay_seconds: int,
    log,
    background_tasks: set,
    trigger_message_id: int | None = None,
):
    """Fire-and-forget: deletes `message_ids` after `delay_seconds`.

    `trigger_message_id` is the user's command that asked for the reply -- it goes with
    the answer, so a self-deleting exchange leaves nothing behind on either side rather
    than a chat full of orphaned "/stat" lines replying to messages that no longer exist.
    Only pass it for replies a user actually prompted: a dismissal (a reaction on a
    message we sent) or a scheduled post has no such command. Deletion is best-effort in
    api.delete_message, so a bot without delete rights in the chat quietly removes only
    its own message, exactly as it did before.
    """

    async def _do():
        await asyncio.sleep(delay_seconds)
        for mid in message_ids:
            await api.delete_message(chat_id, mid)
        if trigger_message_id is not None and trigger_message_id not in message_ids:
            await api.delete_message(chat_id, trigger_message_id)

    task = asyncio.create_task(_do())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def _can_dm(api: TelegramBotAPI, user_id: int | None, log=print) -> bool:
    """Whether the bot may write to this person's DM at all.

    Probed with sendChatAction rather than by just trying the real send and handling the
    failure: a summary answer is only ready after a minute of OpenAI work, and finding out
    THEN that there was nowhere to put it means having paid for an answer nobody can read.
    The probe costs nothing, delivers no message to someone who has opened the DM, and
    fails with exactly the 403 the real send would have.
    """
    if not user_id:
        return False
    try:
        await api.send_chat_action(user_id, "typing")
        return True
    except ChatSummaryError as e:
        log(f"[bot_listener] cannot DM {user_id}: {e}")
        return False


async def _post_summary_receipt(
    api: TelegramBotAPI,
    chat_id,
    trigger_message_id: int,
    text: str,
    bot_username: str | None,
    background_tasks: set,
    log=print,
) -> None:
    """Leaves the group a short receipt for a summary that was answered in the DM (or
    couldn't be), with a link into that DM, and schedules both it and the request that
    prompted it for deletion -- see SUMMARY_RECEIPT_DELETE_AFTER.

    The link is an inline button rather than a URL in the text so the receipt reads as one
    line whichever of the two things it is saying.
    """
    markup = (
        {"inline_keyboard": [[{"text": "Открыть чат с ботом", "url": f"https://t.me/{bot_username}"}]]}
        if bot_username else None
    )
    sent = None
    try:
        sent = await api.send_message(
            chat_id, text, reply_to_message_id=trigger_message_id,
            parse_mode=None, reply_markup=markup,
        )
    except Exception as e:
        log(f"[bot_listener] failed to post the summary receipt: {e}")
    # Scheduled even when the receipt itself failed to send: the request still has to go,
    # and schedule_bot_delete takes the trigger separately from the message list.
    schedule_bot_delete(
        api, chat_id, [sent["message_id"]] if sent and "message_id" in sent else [],
        SUMMARY_RECEIPT_DELETE_AFTER, log, background_tasks,
        trigger_message_id=trigger_message_id,
    )


def _shared_summary_text(requester: str, request_text: str, answer: str) -> str:
    """What an "Отправить мне тоже" press delivers: the answer under one line saying
    whose request it was and what it asked -- without it, a summary that turns up in
    somebody's DM unannounced does not say what it is a summary of."""
    question = strip_summary_command(request_text)
    header = f"Саммари по запросу {requester}" + (f": «{question}»" if question else "")
    return f"{header}\n\n{answer}"


async def _post_summary_share_receipt(
    api: TelegramBotAPI, chat_id, trigger_message_id: int, shared_text: str, requester_id,
    log=print,
) -> None:
    """The group's half of a summary answered in the DM: one line replying to the
    request, with an "Отправить мне тоже" button and a counter of how many people took it.

    Unlike the notices _post_summary_receipt leaves, nothing here is swept: not the
    receipt, which is useful to whoever reads the chat later, and not the request it
    replies to, which is what tells them what the summary is about.
    """
    try:
        token = summary_share.create(shared_text, requester_id)
        sent = await api.send_message(
            chat_id, summary_share.receipt_text(0), reply_to_message_id=trigger_message_id,
            parse_mode=None, reply_markup=summary_share.receipt_keyboard(token),
        )
        if sent and "message_id" in sent:
            summary_share.attach_message(token, chat_id, sent["message_id"])
    except Exception:
        log(f"[bot_listener] failed to post the summary share receipt:\n{traceback.format_exc()}")


async def _refresh_share_receipt(api: TelegramBotAPI, token: str, entry: dict, log=print) -> None:
    """Edit the receipt's counter in place after somebody new took the summary."""
    if entry.get("chat_id") is None or entry.get("message_id") is None:
        return
    try:
        await api.edit_message_text(
            entry["chat_id"], entry["message_id"], summary_share.receipt_text(entry["count"]),
            reply_markup=summary_share.receipt_keyboard(token),
        )
    except Exception as e:
        log(f"[bot_listener] could not update the summary receipt counter: {e}")


async def _send_shared_summary(
    api: TelegramBotAPI, token: str, user_id, resend: bool = False, log=print,
) -> tuple[str, dict | None]:
    """Deliver a shared summary to `user_id`'s DM.

    Returns ("sent", entry) for a new reader, ("resent", entry) when somebody already
    counted comes back through the deep link with `resend`, ("already", entry) for a
    repeat press, ("expired", None) past summary_share.SHARE_TTL, and ("closed", None)
    when the DM cannot be written to -- in which case their claim is released, so the
    counter only ever counts people who actually received the text.
    """
    status, entry = summary_share.claim(token, user_id)
    if status == "expired" or (status == "already" and not resend):
        return status, entry
    try:
        await send_long_bot_message(api, int(user_id), entry["text"], None)
    except Exception as e:
        log(f"[bot_listener] could not DM a shared summary to {user_id}: {e}")
        if status == "claimed":
            summary_share.release(token, user_id)
        return "closed", None
    return ("sent" if status == "claimed" else "resent"), entry


async def handle_summary_share_callback(
    api: TelegramBotAPI, callback: dict, bot_username: str | None, log=print,
) -> None:
    """The "Отправить мне тоже" button under a group summary receipt.

    The DM is written BEFORE the spinner stops, the way _poker_join does it, because
    whether that worked decides what the press is answered with. Everything before the
    answer is a Bot API call, never Telethon, so the button cannot hang on a stalled
    session.
    """
    callback_id = callback["id"]
    token = (callback.get("data") or "").split(":", 1)[-1]
    presser = callback.get("from") or {}
    receipt = callback.get("message") or {}
    status, entry = await _send_shared_summary(api, token, presser.get("id"), log=log)
    if status == "expired":
        await api.answer_callback_query(callback_id, summary_share.STALE_TEXT)
        # The receipt and its count stay; only the button that can no longer do
        # anything goes.
        if receipt.get("chat") and receipt.get("message_id"):
            try:
                await api.edit_message_reply_markup(receipt["chat"]["id"], receipt["message_id"])
            except Exception as e:
                log(f"[bot_listener] could not remove a stale summary button: {e}")
        return
    if status == "already":
        await api.answer_callback_query(callback_id, "Уже лежит у тебя в личке.")
        return
    if status == "closed":
        # A bot cannot write first. This url opens the bot's DM with a Start button, and
        # Start brings the token back as /start sum-<token> (handle_summary_share_start).
        if bot_username:
            await api.answer_callback_query(
                callback_id, url=summary_share.start_link(bot_username, token),
            )
        else:
            await api.answer_callback_query(callback_id, "Сначала открой личку с ботом и нажми Start.")
        return
    await api.answer_callback_query(callback_id, "Отправил в личку.")
    await _refresh_share_receipt(api, token, entry, log=log)


async def handle_summary_share_start(api: TelegramBotAPI, message: dict, token: str, log=print) -> None:
    """/start sum-<token>: the second half of a press by somebody whose DM was closed.
    They asked for it explicitly, so an earlier copy does not stop this one."""
    user_id = (message.get("from") or {}).get("id")
    status, entry = await _send_shared_summary(api, token, user_id, resend=True, log=log)
    if status == "sent":
        await _refresh_share_receipt(api, token, entry, log=log)
    elif status == "expired":
        try:
            await api.send_message(message["chat"]["id"], summary_share.STALE_TEXT, parse_mode=None)
        except Exception as e:
            log(f"[bot_listener] could not send the stale-summary notice: {e}")


async def _deliver_shop_item(
    api, telethon_client, cfg, tz, entry, chat_ref, item, user, xp, requester, log,
):
    """Produce the thing a purchase actually bought.

    Returns the reply text. Raising is the documented way to signal that delivery failed
    -- handle_shop_command catches it and refunds, so a member is never charged for an
    LLM call that errored or a work that turned out not to exist.
    """
    if item.code == "freeze":
        held = economy.add_streak_freeze(entry, user.user_id)
        return (
            f"Заморозка куплена. В запасе: {held}.\n"
            "Она сработает сама, когда ты пропустишь день -- серия не оборвётся."
        )

    if item.code == "critique":
        if not user.recent_figurine_posts:
            raise ChatSummaryError("no tracked work to critique")
        _, message_id = user.recent_figurine_posts[0]
        source = await telethon_client.get_messages(chat_ref, ids=message_id)
        if source is None:
            raise ChatSummaryError("the tracked work is no longer available")
        image_bytes = await telethon_client.download_media(source, file=bytes)
        if not image_bytes:
            raise ChatSummaryError("the tracked work has no downloadable image")
        critique = await asyncio.to_thread(
            critique_work,
            api_key=cfg.openai_api_key, model=cfg.openai_model,
            image_bytes=image_bytes, caption=getattr(source, "message", "") or "",
        )
        return f"🎨 Разбор твоей последней работы:\n\n{critique}"

    raise ChatSummaryError(f"unknown shop item {item.code}")


# A chat's id and @username never change while the process runs, but resolving them costs
# a Telethon get_entity round trip each time. The cabinet re-renders on every button
# press, so this is the difference between a menu that responds instantly and one that
# waits on Telegram twice per tap.
_CABINET_CHAT_REF_CACHE: dict[str, tuple] = {}

# (entry, user_id) -> (deadline, context). resolve_stat_target re-reads every recorded
# day file AND may refetch today's transcript; doing that again for each tap of a
# six-button menu is what made the cabinet feel slow. Balances, titles and freezes are
# deliberately NOT part of this -- every view reads those straight from the ledger -- so a
# purchase still shows up immediately while navigation stays cheap.
_CABINET_CONTEXT_CACHE: dict[tuple, tuple] = {}
CABINET_CONTEXT_TTL_SECONDS = 45
# Longer than CHAT_RESOLVE_TIMEOUT_SECONDS because this call legitimately re-reads every
# recorded day file and may refetch today's transcript, but still bounded -- see
# _cabinet_context.
CABINET_CONTEXT_TIMEOUT_SECONDS = 30


async def _cabinet_chat_ref(telethon_client, entry: str, known_chat_ids: dict, log=print):
    """(chat_id, username) for building t.me links into the group from a DM."""
    cached = _CABINET_CHAT_REF_CACHE.get(entry)
    if cached is not None:
        return cached
    chat_id = await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
    username = None
    try:
        # Bounded for the same reason as _resolve_chat_id: this is only here to build a
        # t.me link, and a Telethon session that cannot connect would otherwise stall the
        # whole cabinet redraw waiting for one.
        entity = await asyncio.wait_for(
            resolve_chat(telethon_client, entry), timeout=CHAT_RESOLVE_TIMEOUT_SECONDS
        )
        username = getattr(entity, "username", None)
    except Exception:
        log(f"[bot_listener] could not resolve '{entry}' for cabinet links")
    resolved = (chat_id, username)
    # Only cache a usable answer, so a transient failure doesn't permanently break links.
    if chat_id is not None or username:
        _CABINET_CHAT_REF_CACHE[entry] = resolved
    return resolved


async def _cabinet_context(telethon_client, entry: str, tz, from_user: dict, log=print):
    """(user, xp, rank, total, streak) for whoever is using the cabinet, or None.

    Every cabinet view needs the same resolved identity, and resolve_stat_target is also
    what applies any bought streak freeze, so this is the one place that call is made.

    Cached for CABINET_CONTEXT_TTL_SECONDS per member: the underlying call re-reads every
    recorded day file and can refetch today's transcript from Telegram, which is far too
    much work to repeat for each tap of a menu. Skipping it also skips re-applying streak
    freezes, which is harmless -- consume_streak_freeze is idempotent per day and runs
    again on the next uncached read.
    """
    cache_key = (entry, from_user.get("id"))
    cached = _CABINET_CONTEXT_CACHE.get(cache_key)
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]

    try:
        # Bounded: this call can refetch today's transcript through the Telethon session,
        # and a session that cannot connect waits rather than failing. Unbounded, that is
        # what made "магазин не открывается" a symptom -- the callback had already been
        # answered, so the spinner stopped and the screen simply never arrived.
        user, rank, total, xp, streak = await asyncio.wait_for(
            stats.resolve_stat_target(
                telethon_client, entry, entry, "",
                from_user.get("username"), _display_name(from_user), tz, log=log,
                frozen_days_for=economy.streak_freeze_lookup(entry),
                requester_id=from_user.get("id"),
            ),
            timeout=CABINET_CONTEXT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        log(
            f"[bot_listener] cabinet context for '{entry}' timed out after "
            f"{CABINET_CONTEXT_TIMEOUT_SECONDS}s -- is the Telethon session alive?"
        )
        return None
    if user is None:
        return None
    context = (user, xp, rank, total, streak)
    _CABINET_CONTEXT_CACHE[cache_key] = (time.monotonic() + CABINET_CONTEXT_TTL_SECONDS, context)
    return context


async def _render_cabinet_section(
    telethon_client, api, cfg, entry, tz, action, argument, from_user, chat_id,
    known_chat_ids: dict | None = None, log=print,
) -> tuple[str, dict] | None:
    """Build one cabinet screen. Returns None when the member isn't tracked yet."""
    context = await _cabinet_context(telethon_client, entry, tz, from_user, log=log)
    if context is None:
        return None
    user, xp, rank, total, streak = context

    async def links():
        """Resolved lazily and only by the two screens that show links -- every other
        screen used to pay for two Telegram entity lookups it never read."""
        home_chat_id, home_username = await _cabinet_chat_ref(
            telethon_client, entry, known_chat_ids if known_chat_ids is not None else {}, log=log
        )
        figurines = stats.figurine_message_links(home_username, home_chat_id, user)
        best, workplace = stats.showcase_message_links(home_username, home_chat_id, user)
        return figurines, best, workplace

    def badges():
        return (
            stats.custom_badges_for_user(entry, user.user_id)
            + stats.weekly_winner_badges_for_user(entry, user.user_id)
        )

    if action == "stats":
        figurines, best, workplace = await links()
        return cabinet.stats_view(
            entry, user, xp, rank, total, streak, figurines, badges(), best, workplace,
        )
    # Shop screens are not drawn while the shop is switched off: an old message's button
    # lands back on the cabinet instead.
    if action == "shop" and shop_open():
        return cabinet.shop_view(entry, user, xp)
    if action == "works":
        figurines, best, workplace = await links()
        return cabinet.works_view(entry, user, figurines, best, workplace, page=argument or 1)
    if action == "badges":
        return cabinet.badges_view(
            entry, user, xp, badges(),
            chat_custom_badge_total=len(stats.list_custom_badges(entry)),
        )
    if action == "title" and shop_open():
        return cabinet.title_view(entry, user, xp)
    if action == "buy" and shop_open():
        return await _cabinet_buy(
            api, telethon_client, cfg, entry, tz, user, xp, argument, from_user, chat_id, log=log
        )
    rendered = cabinet.main_view(
        entry, user, xp, rank, total, streak,
        can_manage_badges=_shows_badge_admin_button(entry, user.user_id, user.username),
        can_open_admin_panel=_shows_admin_panel_button(user.user_id, user.username),
        show_quests=game_available(),
        show_shop=shop_open(),
    )
    await _add_curator_button(entry, user.user_id, rendered[1])
    return rendered


async def _cabinet_buy(
    api, telethon_client, cfg, entry, tz, user, xp, code, from_user, chat_id, log=print,
) -> tuple[str, dict]:
    """Purchase from a shop button, then re-render the shop with the outcome on top.

    The title is not bought here: it needs text back from the member first, so its button
    opens a force-reply step instead and only debits once that arrives.
    """
    item = economy.find_item(code)
    if item is None:
        return cabinet.shop_view(entry, user, xp, notice="Не знаю такой товар.")
    if item.code == "title":
        return cabinet.title_view(entry, user, xp)

    ok, refusal, remaining = economy.purchase(entry, user.user_id, xp, item)
    if not ok:
        return cabinet.shop_view(entry, user, xp, notice=f"❌ {refusal}")

    try:
        delivered = await _deliver_shop_item(
            api, telethon_client, cfg, tz, entry, entry, item, user, xp,
            _display_name(from_user), log,
        )
    except Exception:
        log(f"[bot_listener] cabinet delivery failed for {item.code}:\n{traceback.format_exc()}")
        restored = economy.refund(entry, user.user_id, xp, item.price, item.code)
        return cabinet.shop_view(
            entry, user, xp,
            notice=f"❌ Не получилось выдать «{item.name}» — монеты вернул. Баланс: {restored}.",
        )

    return cabinet.result_view(
        user.user_id, f"{delivered}\n\n🪙 Осталось: {remaining}."
    )


def _shows_admin_panel_button(user_id, username: str | None) -> bool:
    """Whether the cabinet draws «🛠 Админка». No Telegram call, for the same reason as the
    badge button below: the owner always, and a chat administrator once any admin check
    since the restart has fetched the list that names them (_SEEN_CHAT_ADMIN_IDS) -- their
    first /vote or /admin does. Drawing only: the panel re-checks on the press."""
    if (username or "").strip().lstrip("@").lower() in PRIVILEGED_MANAGEMENT_USERNAMES:
        return True
    wanted = str(user_id)
    return any(wanted in ids for ids in _SEEN_CHAT_ADMIN_IDS.values())


def _shows_badge_admin_button(entry: str | None, user_id, username: str | None) -> bool:
    """Whether to draw the delegate button. Deliberately does NOT call Telegram to check
    chat-admin status: this runs on every cabinet render, and administrators already know
    about /badge. The button only decides what is DRAWN -- handle_cabinet_callback
    re-verifies with the full check before acting on it."""
    if not entry:
        return False
    if (username or "").strip().lstrip("@").lower() in PRIVILEGED_MANAGEMENT_USERNAMES:
        return True
    return stats.is_badge_manager(entry, user_id)


async def _stat_link_chat(telethon_client, chat: dict, entry: str, known_chat_ids: dict, log=print):
    """(username, chat_id) to build work links from for a /stat or /работы reply.

    The works live in the tracked group, so links must point there. In the group itself
    that is the chat being answered; in a DM it is the home chat, resolved the way the
    cabinet resolves it. Building them from the DM's own id produced no links at all --
    a private chat has no t.me/c/ address -- so /stat in a DM showed no works.
    """
    if chat.get("type") != "private":
        return chat.get("username"), chat.get("id")
    chat_id, username = await _cabinet_chat_ref(telethon_client, entry, known_chat_ids, log=log)
    return username, chat_id


def _stats_entry_for(chat: dict, matched_entry: str | None, home_chat_ref: str | None) -> str | None:
    """Which tracked chat a stats/wallet command should read.

    In a group that is the group itself. In a DM there is no tracked chat to match --
    _match_allowed_chat deliberately never matches a private chat -- so it falls back to
    the single configured home chat, exactly as /cabinet and the summary pipeline already
    do. Without this, every command in the DM menu below would either answer
    "недоступна в этом чате" or do nothing at all, which is a poor advertisement for a
    menu the bot itself publishes.
    """
    if matched_entry is not None:
        return matched_entry
    if chat.get("type") == "private":
        return home_chat_ref
    return None


def _has_pending_flow(flows: dict[str, dict], chat_id, user_id, ttl_seconds: int) -> bool:
    """Whether this person is mid-way through a force-reply step in `flows`.

    The menu must not barge in on somebody who has been asked a question -- they may be
    typing the answer, or may have replied without using Telegram's reply UI, in which
    case the correlated handler already declined and silence is the right response.
    """
    return any(
        flow.get("chat_id") == chat_id
        and flow.get("user_id", flow.get("admin_id")) == user_id
        # A flow that is merely OPEN is not a question. Badge menus now outlive the action
        # they were used for, so without this an admin who created one badge would get no
        # menu for the next ten minutes. Flow kinds that never carry the key are unchanged.
        and ("awaiting" not in flow or flow.get("awaiting"))
        and time.monotonic() - flow["created_at"] <= ttl_seconds
        for flow in flows.values()
    )


async def maybe_send_menu(
    api: TelegramBotAPI,
    telethon_client,
    tz,
    message: dict,
    entry: str | None,
    cabinet_flows: dict[str, dict],
    badge_flows: dict[str, dict],
    menu_last_sent: dict,
    button_builder_flows: dict[str, dict] | None = None,
    admin_flows: dict[str, dict] | None = None,
    log=print,
) -> None:
    """Answer an otherwise-unhandled DM with the cabinet menu.

    This is the last thing tried in a private chat, deliberately: every specific handler
    -- commands, summary keywords, both force-reply flows -- gets to
    claim the message first, and only what none of them wanted lands here. Without it a
    DM the bot doesn't recognise produces total silence, which reads as "the bot is
    broken" rather than "that wasn't a request I understand".

    Never fires in a group: a menu posted in reply to ordinary chatter would be spam, and
    it renders one person's private balance in front of everybody.
    """
    chat = message.get("chat") or {}
    if chat.get("type") != "private":
        return
    chat_id = chat.get("id")
    actor = message.get("from") or {}
    user_id = actor.get("id")

    if _has_pending_flow(cabinet_flows, chat_id, user_id, CABINET_FLOW_TTL_SECONDS):
        return
    if _has_pending_flow(badge_flows, chat_id, user_id, BADGE_FLOW_TTL_SECONDS):
        return
    if _has_pending_flow(
        button_builder_flows or {}, chat_id, user_id, BUTTON_BUILDER_FLOW_TTL_SECONDS
    ):
        return
    if _has_pending_flow(admin_flows or {}, chat_id, user_id, admin_menu.FLOW_TTL_SECONDS):
        return

    now = time.monotonic()
    last = menu_last_sent.get(chat_id)
    if last is not None and now - last < MENU_FALLBACK_COOLDOWN_SECONDS:
        return
    menu_last_sent[chat_id] = now

    try:
        if entry is None:
            text, keyboard = cabinet.welcome_view(user_id)
        else:
            context = await _cabinet_context(telethon_client, entry, tz, actor, log=log)
            if context is None:
                text, keyboard = cabinet.welcome_view(user_id)
            else:
                user, xp, rank, total, streak = context
                text, keyboard = cabinet.main_view(
                    entry, user, xp, rank, total, streak,
                    can_manage_badges=_shows_badge_admin_button(entry, user.user_id, user.username),
                    can_open_admin_panel=_shows_admin_panel_button(user.user_id, user.username),
                    show_quests=game_available(),
                    show_shop=shop_open(),
                )
                await _add_curator_button(entry, user.user_id, keyboard)
        await api.send_message(
            chat_id, text, reply_to_message_id=message.get("message_id"),
            reply_markup=keyboard, parse_mode="HTML",
        )
    except Exception:
        log(f"[bot_listener] failed to send the fallback menu:\n{traceback.format_exc()}")


async def send_stats_digest(
    api: TelegramBotAPI,
    chat_id,
    entry: str,
    text: str,
    parse_mode: str | None,
    photo=None,
    log=print,
) -> None:
    """Post one scheduled digest, with its stage picture when there is one.

    The picture is the part that is allowed to fail, and every way it can fail ends in the
    same place -- the post goes out as plain text:

      * no file for the current stage (nobody has uploaded it yet, which is the normal
        state of a half-filled assets/tree_stages),
      * a caption over Telegram's 1024-character limit, which is rejected outright,
      * an upload Telegram refuses (odd dimensions, a file somebody replaced with
        something huge, a file that vanished between the check and the send).

    Lives out here rather than inside run_bot_listener's queue consumer so all of that is
    testable: it is the code path that decides whether the chat gets its morning post.
    """
    if photo is not None and len(text) > CAPTION_LIMIT:
        log(f"[bot_listener] text too long for a caption ({len(text)}), sending '{entry}' without {photo.name}")
        photo = None
    if photo is not None:
        try:
            await api.send_photo_file(chat_id, photo, caption=text, parse_mode=parse_mode)
            log(f"[bot_listener] sent stats notification to '{entry}' with {photo.name}")
            return
        except Exception:
            log(f"[bot_listener] failed to send {photo.name}, falling back to text:\n{traceback.format_exc()}")
    try:
        # The producer decides the mode: the procrastinator call-out is plain text because
        # it embeds raw display names, while the tree digest is HTML and escapes them
        # itself. Sending one with the other's mode either prints tags verbatim or has
        # Telegram reject the whole message.
        await api.send_message(chat_id, text, parse_mode=parse_mode)
        log(f"[bot_listener] sent stats notification to '{entry}'")
    except Exception:
        log(f"[bot_listener] failed to send stats notification:\n{traceback.format_exc()}")


async def register_bot_menu(api: TelegramBotAPI, log=print) -> None:
    """Publish the ☰ Menu command lists once at startup. Best-effort: the bot works
    without a menu, so a transient failure here must not stop it from starting."""
    for scope, commands in (
        ({"type": "all_private_chats"}, bot_menu_commands(PRIVATE_CHAT_COMMANDS)),
        ({"type": "all_group_chats"}, bot_menu_commands(GROUP_CHAT_COMMANDS)),
    ):
        try:
            await api.set_my_commands(commands, scope=scope)
        except ChatSummaryError as e:
            log(f"[bot_listener] could not register the {scope['type']} menu: {e}")


async def handle_cabinet_command(
    api: TelegramBotAPI,
    telethon_client,
    tz,
    message: dict,
    entry: str | None,
    log=print,
) -> None:
    """Open the cabinet. DM only: it shows one person's own balance and buttons that
    spend their coins, neither of which belongs in a group."""
    chat_id = message["chat"]["id"]
    reply_to = message["message_id"]
    if entry is None:
        await api.send_message(
            chat_id,
            "Не настроен основной чат — кабинет недоступен.",
            reply_to_message_id=reply_to, parse_mode=None,
        )
        return
    context = await _cabinet_context(telethon_client, entry, tz, message.get("from") or {}, log=log)
    if context is None:
        await api.send_message(
            chat_id,
            "Ты ещё не отслеживаешься — напиши что-нибудь в чат и попробуй снова.",
            reply_to_message_id=reply_to, parse_mode=None,
        )
        return
    user, xp, rank, total, streak = context
    text, keyboard = cabinet.main_view(
        entry, user, xp, rank, total, streak,
        can_manage_badges=_shows_badge_admin_button(entry, user.user_id, user.username),
        can_open_admin_panel=_shows_admin_panel_button(user.user_id, user.username),
        show_quests=game_available(),
        show_shop=shop_open(),
    )
    await _add_curator_button(entry, user.user_id, keyboard)
    await api.send_message(
        chat_id, text, reply_to_message_id=reply_to, reply_markup=keyboard, parse_mode="HTML"
    )


async def handle_cabinet_callback(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    callback: dict,
    entry: str | None,
    cabinet_flows: dict[str, dict],
    badge_flows: dict[str, dict] | None = None,
    known_chat_ids: dict | None = None,
    log=print,
) -> None:
    parsed = cabinet.parse_callback(callback.get("data") or "")
    if parsed is None:
        return
    owner_id, action, argument = parsed
    callback_id = callback.get("id")
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    actor = callback.get("from") or {}

    # The owner id rides inside the button, so somebody forwarded this menu -- or a
    # second person in the same DM, which cannot happen but is cheap to rule out --
    # cannot press buttons that spend another member's coins.
    if str(actor.get("id")) != str(owner_id):
        await api.answer_callback_query(callback_id, "Это чужой кабинет.")
        return
    if entry is None:
        await api.answer_callback_query(callback_id, "Основной чат не настроен.")
        return

    # The two text-entry actions answer with a force-reply prompt instead of redrawing.
    if action == "badge_admin":
        admin_chat_id = await _resolve_chat_id(
            telethon_client, entry, known_chat_ids if known_chat_ids is not None else {}, log=log
        )
        if not await _can_manage_chat(api, admin_chat_id, actor, entry):
            await api.answer_callback_query(callback_id, "Нет прав на управление значками.")
            return
        await api.answer_callback_query(callback_id)
        # Reuses the existing /badge menu wholesale -- same flow, same prompts, same
        # idempotent awarding -- so this button adds an entry point, not a second
        # implementation to keep in step.
        if badge_flows is None:
            # Only reachable from a caller that did not thread the flow state through;
            # starting the menu without it would draw buttons that can never resolve.
            log("[bot_listener] cabinet badge button pressed without badge_flows state")
            return
        await handle_badge_command(
            api,
            {"chat": {"id": chat_id, "type": "private"},
             "message_id": message.get("message_id"), "from": actor},
            entry, admin_chat_id, badge_flows,
        )
        return

    if action == "work_delete_ok":
        context = await _cabinet_context(telethon_client, entry, tz, actor, log=log)
        if context is None:
            await api.answer_callback_query(callback_id, "Статистика не найдена.")
            return
        user = context[0]
        # Only ever their OWN work: the message_id is checked against this member's own
        # tracked posts, so a hand-crafted callback cannot delete somebody else's.
        if argument not in {str(post[1]) for post in user.recent_figurine_posts}:
            await api.answer_callback_query(callback_id, "Эта работа уже удалена.")
            return
        await api.answer_callback_query(callback_id)
        stats.delete_figurine_submission(
            entry, user.user_id, int(argument), actor.get("id"), _display_name(actor)
        )
        # The name would otherwise outlive the work it belonged to.
        stats.set_work_name(entry, user.user_id, argument, "")
        _CABINET_CONTEXT_CACHE.pop((entry, actor.get("id")), None)
        rendered = await _render_cabinet_section(
            telethon_client, api, cfg, entry, tz, "works", "", actor, chat_id,
            known_chat_ids=known_chat_ids, log=log,
        )
        if rendered:
            text, keyboard = rendered
            try:
                await api.edit_message_text(
                    chat_id, message.get("message_id"), text,
                    reply_markup=keyboard, parse_mode="HTML",
                )
            except Exception:
                log(f"[bot_listener] redraw after delete failed:\n{traceback.format_exc()}")
        return

    if action == "title_set" and not shop_open():
        await api.answer_callback_query(callback_id, "Магазин сейчас закрыт.")
        return
    if action in ("title_set", "work_rename", "work_delete"):
        await api.answer_callback_query(callback_id)
        flow_id = uuid.uuid4().hex[:10]
        prompt_text = (
            f"Ответь на это сообщение текстом титула (до {economy.TITLE_MAX_CHARS} символов)."
            if action == "title_set"
            else (
                "Ответь на это сообщение в формате: номер и название.\n"
                f"Например: 3 Дредноут (до {stats.WORK_NAME_MAX_CHARS} символов).\n"
                "Один только номер — убрать название."
            )
        )
        prompt = await api.send_message(
            chat_id, prompt_text,
            reply_to_message_id=message.get("message_id"),
            reply_markup={"force_reply": True, "selective": True},
            parse_mode=None,
        )
        cabinet_flows[flow_id] = {
            "created_at": time.monotonic(),
            "chat_id": chat_id,
            "user_id": actor.get("id"),
            "entry": entry,
            "awaiting": {"title_set": "title", "work_delete": "work_delete"}.get(
                action, "work_rename"
            ),
            "prompt_message_id": prompt.get("message_id") if prompt else None,
        }
        return

    await api.answer_callback_query(callback_id)
    try:
        rendered = await _render_cabinet_section(
            telethon_client, api, cfg, entry, tz, action, argument, actor, chat_id,
            known_chat_ids=known_chat_ids, log=log,
        )
    except Exception:
        log(f"[bot_listener] cabinet section '{action}' failed:\n{traceback.format_exc()}")
        return
    if rendered is None:
        return
    text, keyboard = rendered
    try:
        await api.edit_message_text(
            chat_id, message.get("message_id"), text, reply_markup=keyboard, parse_mode="HTML"
        )
    except Exception:
        log(f"[bot_listener] cabinet redraw failed:\n{traceback.format_exc()}")


async def _works_screen(telethon_client, entry: str, user, notice: str = "", log=print):
    """Re-render "Мои работы" after a rename, links and all.

    The chat ref is cached per process (_CABINET_CHAT_REF_CACHE), so by the time anybody
    can rename a work -- they had to open this screen to see the numbers -- this costs no
    Telegram round trip at all.
    """
    chat_id, username = await _cabinet_chat_ref(telethon_client, entry, {}, log=log)
    figurines = stats.figurine_message_links(username, chat_id, user)
    best, workplace = stats.showcase_message_links(username, chat_id, user)
    return cabinet.works_view(entry, user, figurines, best, workplace, notice=notice)


async def handle_cabinet_text_input(
    api: TelegramBotAPI,
    telethon_client,
    tz,
    message: dict,
    cabinet_flows: dict[str, dict],
    log=print,
) -> bool:
    """Consume the force-reply after "Сменить титул" or "Отправить монеты".

    Returns True once this message belonged to a cabinet flow, so the caller stops
    treating it as ordinary chat input."""
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    replied_to = (message.get("reply_to_message") or {}).get("message_id")
    found = next(
        (
            (flow_id, flow)
            for flow_id, flow in cabinet_flows.items()
            if flow.get("chat_id") == chat_id
            and flow.get("user_id") == actor.get("id")
            and flow.get("prompt_message_id") == replied_to
            and time.monotonic() - flow["created_at"] <= CABINET_FLOW_TTL_SECONDS
        ),
        None,
    )
    if found is None:
        return False
    flow_id, flow = found
    cabinet_flows.pop(flow_id, None)
    entry = flow["entry"]
    text = (message.get("text") or "").strip()

    async def answer(rendered: tuple[str, dict]) -> None:
        body, keyboard = rendered
        try:
            await api.send_message(
                chat_id, body, reply_to_message_id=message["message_id"],
                reply_markup=keyboard, parse_mode="HTML",
            )
        except Exception:
            log(f"[bot_listener] cabinet reply failed:\n{traceback.format_exc()}")

    if text.lower() in ("отмена", "/cancel"):
        return True

    context = await _cabinet_context(telethon_client, entry, tz, actor, log=log)
    if context is None:
        return True
    user, xp, _, _, _ = context

    if flow["awaiting"] == "title":
        item = economy.find_item("title")
        ok, refusal, remaining = economy.purchase(entry, user.user_id, xp, item)
        if not ok:
            await answer(cabinet.title_view(entry, user, xp, notice=f"❌ {refusal}"))
            return True
        saved = economy.set_title(entry, user.user_id, text)
        if not saved:
            economy.refund(entry, user.user_id, xp, item.price, "title")
            await answer(cabinet.title_view(entry, user, xp, notice="❌ Пустой титул — монеты вернул."))
            return True
        await answer(cabinet.result_view(
            user.user_id,
            f"✅ Титул «{html.escape(saved)}» активен {economy.TITLE_DAYS} дней.\n"
            f"🪙 Осталось: {remaining}.",
        ))
        return True

    if flow["awaiting"] == "work_delete":
        try:
            position = int(text.strip())
        except ValueError:
            await answer(await _works_screen(
                telethon_client, entry, user, notice="❌ Нужен номер работы.", log=log))
            return True
        message_id = cabinet.message_id_for_position(user, position)
        if message_id is None:
            await answer(await _works_screen(
                telethon_client, entry, user, notice=f"❌ Работы №{position} нет.", log=log))
            return True
        names = stats.work_names_for_user(entry, user.user_id)
        await answer(cabinet.confirm_work_delete_view(
            user.user_id, position, names.get(str(message_id)), message_id
        ))
        return True

    parsed = cabinet.parse_rename_request(text)
    if parsed is None:
        await answer(await _works_screen(telethon_client, entry, user, notice="❌ Формат: 3 Дредноут", log=log))
        return True
    position, name = parsed
    message_id = cabinet.message_id_for_position(user, position)
    if message_id is None:
        await answer(await _works_screen(telethon_client, entry, user, notice=f"❌ Работы №{position} нет.", log=log))
        return True
    saved = stats.set_work_name(entry, user.user_id, message_id, name)
    notice = f"✅ Работа №{position}: «{html.escape(saved)}»" if saved else f"✅ Название работы №{position} убрано."
    await answer(await _works_screen(telethon_client, entry, user, notice=notice, log=log))
    return True


async def handle_tree_command(
    api: TelegramBotAPI,
    telethon_client,
    tz,
    message: dict,
    entry: str,
    background_tasks: set,
    log=print,
) -> None:
    """/tree -- the chat's shared progression. Self-deletes like every other stats reply,
    since the standing announcement of the tree is the 10:00 morning post."""
    chat_id = message["chat"]["id"]
    try:
        # While a ceremony is open there is no tree yet, and the ordinary status would
        # answer "0 мм" -- which reads as a broken feature rather than as one that hasn't
        # started.
        if entry and stats.planting_is_open(entry):
            text = tree.format_awaiting_planting_status()
            parse_mode = "HTML"
        else:
            yesterday = datetime.now(tz).date() - timedelta(days=1)
            total_xp, day_xp, contributors = await stats.chat_tree_totals(
                telethon_client, entry, entry, yesterday, tz, log=log, live_total=True
            )
            text = tree.format_tree_status(total_xp, day_xp, contributors)
            parse_mode = "HTML"
    except Exception:
        log(f"[bot_listener] failed to build the tree status:\n{traceback.format_exc()}")
        text, parse_mode = "Не удалось посчитать дерево.", None
    try:
        sent = await api.send_message(
            chat_id, text, reply_to_message_id=message["message_id"], parse_mode=parse_mode
        )
        if sent and "message_id" in sent:
            schedule_bot_delete(
                api, chat_id, [sent["message_id"]], STATS_DELETE_AFTER, log, background_tasks,
                trigger_message_id=message["message_id"],
            )
    except Exception:
        log(f"[bot_listener] failed to send the tree status:\n{traceback.format_exc()}")


def _pets_page_url(cfg) -> str | None:
    """The pet game's Mini App (pets_web.py), or None when no public URL is configured --
    in which case the menu simply doesn't offer it and the buttons remain the whole game.

    Also None when the game is closed: pets_web was never imported and nothing is serving
    that route, so offering the button would hand somebody a link to a 404. This is why
    the quest alert's "Проверить в вебе" button disappears while "Проверить в Telegram"
    stays -- see _send_quest_submission_notifications.
    """
    if pets_web is None or not cfg.webapp_public_url:
        return None
    return f"{cfg.webapp_public_url}{pets_web.ROUTE_PREFIX}"


def _vote_page_url(cfg) -> str | None:
    return f"{cfg.webapp_public_url}{vote_web.ROUTE_PREFIX}" if cfg.webapp_public_url else None


# The way round a Telegram that will not open the Mini App: a plain web page in the phone's
# browser (vote_web.BROWSER_HTML) whose last step is a link back to this bot carrying the
# choices. Put beside the v1 vote buttons in the DM only -- never in a group, where the
# owner wants one button -- worded the way the owner asked for it.
VOTE_BROWSER_BUTTON_TEXT = "Если Бот не работает"


def _vote_browser_url(cfg) -> str | None:
    if not cfg.webapp_public_url:
        return None
    return f"{cfg.webapp_public_url}{vote_web.ROUTE_PREFIX}{vote_web.BROWSER_PATH}"


def _vote_browser_row(cfg) -> list[list[dict]]:
    """The fallback button as a keyboard row of its own, or no row when there is no page
    to send anybody to -- concatenated onto a keyboard either way."""
    url = _vote_browser_url(cfg)
    return [[{"text": VOTE_BROWSER_BUTTON_TEXT, "url": url}]] if url else []


async def handle_vote_link_ballot(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    entry: str | None,
    payload: str,
    log=print,
    member_chat: str | None = None,
) -> None:
    """A ballot cast from the browser page: "/start vote-<ids>" arriving in the DM, from
    the page's link or pasted by hand. The sender's Telegram account is the voter -- the
    identity the Mini App gets from signed initData, here from the message itself -- so it
    is the same one ballot per person, and it REPLACES that person's ballot however they
    cast the last one.

    Every rule handle_ballot keeps is kept here, under the same voting.poll_lock: the
    voter must have been in Папка художников for a day (vote_eligibility), the poll must be open, a
    locked ballot (allow_revote off) stays locked, and going over max_choices is refused
    rather than trimmed. A choice that is no longer admitted (the page was opened before
    moderation changed) is dropped and said so; a link with nothing valid left in it
    records nothing, so it can never wipe a ballot already cast.
    """
    chat_id = message["chat"]["id"]
    user = message.get("from") or {}

    async def reply(text: str, reply_markup=None):
        try:
            await api.send_message(chat_id, text, reply_to_message_id=message.get("message_id"),
                                   parse_mode=None, reply_markup=reply_markup)
        except Exception as e:
            log(f"[bot_listener] failed to answer a link ballot: {e}")

    choices = voting.decode_ballot_link(payload)
    if not choices or not entry or user.get("id") is None:
        await reply("Не понял ссылку голосования. Откройте страницу заново и выберите работы ещё раз.")
        return

    # The same rule the Mini App applies (vote_web.handle_ballot): only somebody who has
    # been in Папка художников (`member_chat`) for a day. Its membership half is the
    # snapshot the ballot records.
    try:
        verdict = await _vote_verdict(
            api, telethon_client, member_chat or entry, user, {}, log=log,
        )
    except Exception as e:
        log(f"[bot_listener] link ballot: eligibility check failed: {e}")
        verdict = vote_eligibility.Verdict(is_member=False, reason=vote_eligibility.UNVERIFIED)
    if not verdict.can_vote:
        markup = None
        if verdict.reason == vote_eligibility.NOT_A_MEMBER:
            markup = {"inline_keyboard": [[
                {"text": "Вступить в Папку художников", "url": vote_web.SUBSCRIBE_URL},
            ]]}
        await reply(verdict.message() + "\nГолос не записан.", reply_markup=markup)
        return
    subscribed = verdict.is_member

    voter_id = str(user["id"])
    if len(voting.page_polls(entry)) > 1:
        await _record_link_ballot_in_rounds(reply, entry, user, choices, subscribed, log=log)
        return
    async with voting.poll_lock:
        poll = voting.latest_poll(entry)
        if poll is None:
            await reply("Голосование ещё не создано.")
            return
        if not poll.open:
            await reply("Голосование уже закрыто -- голос не записан.")
            return
        admitted = set(poll.approved)
        valid = [c for c in choices if c in admitted]
        if not valid:
            await reply("Этих работ больше нет в голосовании -- откройте страницу заново и выберите ещё раз.")
            return
        if not poll.allow_revote and poll.votes.get(voter_id):
            await reply("Вы уже проголосовали, а менять голос в этом голосовании нельзя.")
            return
        if poll.max_choices and len(valid) > poll.max_choices:
            await reply(f"Можно выбрать не более {poll.max_choices} -- голос не записан. Выберите заново.")
            return
        voting.record_vote(poll, user["id"], valid, subscriber=subscribed)
        voting.save_poll(poll)
        recorded = list(poll.votes[voter_id])
        poll_id = poll.poll_id
        by_id = {e.entry_id: e for e in poll.entries}
        chosen = [by_id[c] for c in valid]
        allow_revote = poll.allow_revote
    log(f"[bot_listener] link ballot from {user.get('username') or voter_id}: {len(valid)} choice(s)")
    # A ballot cast through the forwarded link rather than the Mini App -- logged the same
    # way, with via="link", so a run of link votes is distinguishable from in-app ones.
    vote_audit.record_vote_event(
        entry, system="v1", poll_id=poll_id, voter_id=user["id"],
        name=voting.display_name(user), username=user.get("username"),
        choices=recorded, is_member=subscribed, via="link", log=log,
    )

    lines = ["Спасибо! Ваш голос учтён:"]
    lines += [f"{index}. {voting.who(work)}" for index, work in enumerate(chosen, start=1)]
    if len(valid) < len(choices):
        lines += ["", f"Работ, которых уже нет в голосовании, пропущено: {len(choices) - len(valid)}."]
    if allow_revote:
        lines += ["", "Передумаете -- выберите заново на странице и отправьте ещё раз: новый голос заменит этот."]
    await reply("\n".join(lines))


async def _record_link_ballot_in_rounds(reply, entry: str, user: dict, choices: list[str],
                                        subscribed: bool, log=print) -> None:
    """The browser page's one link for the month's rounds: every chosen work goes to the
    round it is in, and each round records its own ballot under its own rules -- a round
    with nothing chosen keeps whatever ballot this voter already has there."""
    voter_id = str(user["id"])
    recorded, refused, events = [], [], []
    async with voting.poll_lock:
        polls = voting.page_polls(entry)
        claimed: set[str] = set()
        for poll in polls:
            mine = [c for c in choices if c in set(poll.approved) and c not in claimed]
            if not mine:
                continue
            claimed.update(mine)
            name = f"{poll.badge} {poll.round[2]}" if poll.round else poll.label()
            if not poll.open:
                refused.append(f"{name}: голосование уже закрыто")
                continue
            if not poll.allow_revote and poll.votes.get(voter_id):
                refused.append(f"{name}: голос уже есть, менять нельзя")
                continue
            if poll.max_choices and len(mine) > poll.max_choices:
                refused.append(f"{name}: можно выбрать не более {poll.max_choices}")
                continue
            voting.record_vote(poll, user["id"], mine, subscriber=subscribed)
            voting.save_poll(poll)
            by_id = {e.entry_id: e for e in poll.entries}
            recorded.append(f"{name} — " + ", ".join(voting.who(by_id[c]) for c in mine))
            events.append((poll.poll_id, list(poll.votes[voter_id])))
    for poll_id, ballot in events:
        vote_audit.record_vote_event(
            entry, system="v1", poll_id=poll_id, voter_id=user["id"],
            name=voting.display_name(user), username=user.get("username"),
            choices=ballot, is_member=subscribed, via="link", log=log,
        )
    log(f"[bot_listener] link ballot from {user.get('username') or voter_id}: {len(recorded)} round(s)")
    if not recorded and not refused:
        await reply("Этих работ больше нет в голосовании -- откройте страницу заново и выберите ещё раз.")
        return
    lines = ["Спасибо! Ваш голос учтён:", *recorded] if recorded else ["Голос не записан."]
    if refused:
        lines += ["", "Не записано:", *refused]
    if len(claimed) < len(choices):
        lines += ["", f"Работ, которых уже нет в голосовании, пропущено: {len(choices) - len(claimed)}."]
    lines += ["", "Передумаете -- выберите заново на странице и отправьте ещё раз: новый голос заменит прежний."]
    await reply("\n".join(lines))


def _vote_group_button_url(cfg, bot_username: str | None) -> str | None:
    """What the vote button links to in a message that lands in a GROUP. A web_app button
    is private-chat only -- Telegram rejects one posted to a group outright -- so a group
    can only carry a plain url, and which url depends on how the bot is registered.

    With a Direct Link Mini App (BotFather's /newapp short name) the url opens the Mini App
    in place, which is what the button promises. Without one the best available is the
    ?start=vote deep link into the DM, where the real web_app button is waiting: it still
    gets there, at the cost of one extra tap.
    """
    if not bot_username:
        return None
    if cfg.vote_miniapp_short_name:
        return f"https://t.me/{bot_username}/{cfg.vote_miniapp_short_name}?startapp=vote"
    return f"https://t.me/{bot_username}?start=vote"


_VOTE_MEDALS = ("🥇", "🥈", "🥉")


def _vote_heading(entry: str) -> str:
    """What a voter is told the vote is: the weekly one, unless the page is running one
    of the month's rounds, which is named."""
    polls = voting.page_polls(entry)
    if len(polls) > 1:
        badges = "".join(p.badge for p in polls if p.round)
        week = " и итоги недели" if any(not p.round for p in polls) else ""
        return f"Голосование «{polls[0].group_label()}» {badges}{week}"
    if polls and polls[0].is_monthly:
        return f"Голосование «{polls[0].label()}» {polls[0].badge}".rstrip()
    return "Голосование за итоги недели"


def _vote_who(entry) -> str:
    return f"{entry.author_name} (@{entry.author_username})" if entry.author_username else entry.author_name


def _vote_status_text(entry: str) -> str:
    """The "current standings" block shared by an administrator's bare /vote status
    message and (implicitly, via the same shape) the winner announcement -- top 3 with
    medals, or an explanation of why there's nothing to show yet. The month's rounds,
    all on the page at once, get a line each."""
    polls = voting.page_polls(entry, include_pending=True)
    if len(polls) > 1:
        rounds = [poll for poll in polls if poll.round]
        lines = [f"Голосование: {polls[0].group_label()} -- раундов на странице: {len(rounds)}", ""]
        for poll in polls:
            top = poll.tally()[:1]
            leader = f" · лидер: {_vote_who(top[0][0])} ({top[0][1]})" if top and top[0][1] > 0 else ""
            name = f"{poll.badge} {poll.round[2]}" if poll.round else f"🏆 {poll.label()} ({poll.poll_id})"
            state = ("открыто" if poll.approved else "ждёт модерации") if poll.open else "закрыто"
            lines.append(f"{name}: {state} · проголосовало {len(poll.votes)} чел.{leader}")
        lines += ["", "У каждого голосования своя вкладка в модерации, и итоги подводятся отдельно."]
        return "\n".join(lines)
    poll = polls[0] if polls else None
    if poll is None:
        return "Голосование ещё не создано."
    # The week is named because there can now be more than one poll in play: собрать has
    # a button per week, and the panel's other buttons all act on whichever one this is.
    lines = [
        f"{'Раунд' if poll.is_monthly else 'Неделя'}: {poll.poll_id} · Проголосовало: {len(poll.votes)} чел. · "
        f"{'открыто' if poll.open else 'закрыто'}"
    ]
    if poll.is_monthly:
        lines.insert(0, f"Голосование: {poll.badge} {poll.label()}")
    elif not poll.is_weekly:
        # A thematic contest's poll id ends in a slug nobody can read: say which it is.
        lines.insert(0, f"Конкурс: {poll.label()} ({poll.hashtag})")
    top = poll.tally()[:3]
    # poll.tally() lists every APPROVED entry, zero-vote ones included -- so "top" alone
    # doesn't mean anyone actually voted, only that something was admitted.
    if top and top[0][1] > 0:
        lines.append("")
        lines.append("Топ сейчас:" if poll.open else "Топ:")
        for medal, (e, v) in zip(_VOTE_MEDALS, top):
            if v <= 0:
                break  # don't pad the top with zero-vote entries just to reach 3
            lines.append(f"{medal} {_vote_who(e)} — {v} голосов")
    elif poll.approved:
        lines.append("Пока никто не проголосовал.")
    else:
        lines.append("Работы ещё не допущены к голосованию -- /vote выбрать.")
    return "\n".join(lines)


def _current_vote_poll_id(tz) -> str:
    """Keyed by ISO week, not by today's date: собрать/выбрать/очистить all need to agree
    on which poll "this week" refers to regardless of which day of the week they're run,
    and a date-keyed id would silently point at a different poll once the day rolls over
    mid-week. The poll is named after the week it was collected in, even though its
    collection window also covers the week before (VOTE_COLLECT_WEEKS)."""
    iso_year, iso_week, _ = datetime.now(tz).isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def _vote_clear_callback_data(chat_id, user_id) -> str:
    return f"{VOTE_CLEAR_CALLBACK_PREFIX}:{chat_id}:{user_id}"


def _parse_vote_clear_callback(data: str) -> tuple[int, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != VOTE_CLEAR_CALLBACK_PREFIX:
        return None
    try:
        return int(parts[1]), int(parts[2])
    except ValueError:
        return None


async def handle_vote_clear_callback(
    api: TelegramBotAPI, cfg, tz, callback: dict, entry: str | None, log=print,
) -> None:
    """Confirms and executes "/vote очистить"'s tap-to-confirm button. Re-checks admin
    status against the tapper (not just whoever the confirmation was originally sent to)
    even though a DM only that person can see the button in the first place -- the same
    belt-and-suspenders check every other confirm flow in this file does."""
    parsed = _parse_vote_clear_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    chat_id, target_user_id = parsed

    clicker = callback.get("from") or {}
    if clicker.get("id") != target_user_id:
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    if not entry or not await _can_manage_chat(api, chat_id, clicker, entry):
        await api.answer_callback_query(callback["id"], text="Только администраторы.")
        return

    # Every week, not just the current one. Clearing one week at a time meant the previous
    # week immediately became the latest poll, so the admin saw old works right after
    # clearing and tapped again -- eating one more week per tap.
    await api.answer_callback_query(callback["id"], text="Очищаю")
    # Rendering a board per week is seconds of Pillow each, so say what is happening
    # before starting rather than going quiet on the one action that deletes things.
    pending = len(voting.poll_ids(entry))
    if pending:
        try:
            await api.send_message(
                chat_id,
                f"Сохраняю итоги картинками ({pending} нед.), потом очищаю. Секунду.",
                parse_mode=None,
            )
        except Exception as e:
            log(f"[bot_listener] failed to announce the vote clear: {e}")
    # Pictures first: the boards are rendered from the live photo directories, which the
    # clear moves into the archive, where nothing draws from them.
    archived = await _archive_vote_boards(entry, log=log)
    cleared = voting.archive_all_polls(entry)
    log(f"[bot_listener] {clicker.get('username') or target_user_id} cleared ALL vote polls ({cleared}, boards {archived})")
    try:
        await api.send_message(
            chat_id,
            (
                f"Голосование очищено полностью: снято с показа — {cleared}.\n"
                f"Сохранено картинками: {archived}. Итоги, статистика, сами голосования "
                "и фото работ убраны в архив, а не удалены.\n"
                "Собери заново: /vote собрать"
            ) if cleared else "Голосований и так нет.",
            parse_mode=None,
        )
    except Exception as e:
        log(f"[bot_listener] failed to confirm the vote clear: {e}")


# ------------------------------------------------- "/vote собрать": the date picker

_RU_MONTHS = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август",
              "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
_RU_WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_VOTE_DATE_TOKEN = re.compile(
    r"(?P<iy>\d{4})-(?P<im>\d{1,2})-(?P<id>\d{1,2})"
    r"|(?P<d>\d{1,2})\.(?P<m>\d{1,2})(?:\.(?P<y>\d{2,4}))?"
)


def _ru_days(count: int) -> str:
    tail_two, tail_one = count % 100, count % 10
    if 11 <= tail_two <= 14 or tail_one == 0 or tail_one >= 5:
        return f"{count} дней"
    return f"{count} день" if tail_one == 1 else f"{count} дня"


def _vote_day(day: date, today: date | None = None) -> str:
    """28.09 -- with the year only when it is not this one."""
    if today is not None and day.year != today.year:
        return day.strftime("%d.%m.%Y")
    return day.strftime("%d.%m")


def _vote_range_label(since: date, till: date, today: date | None = None) -> str:
    return f"с {_vote_day(since, today)} по {_vote_day(till, today)}"


def _vote_range_bounds(since: date, till: date, tz) -> tuple[datetime, datetime]:
    """[since 00:00, the day after `till` 00:00) in the chat's timezone: `till` is
    inclusive the way a person means "по 5 октября"."""
    zone = tz or datetime.now().astimezone().tzinfo
    start = datetime.combine(since, day_time(), tzinfo=zone)
    end = datetime.combine(till + timedelta(days=1), day_time(), tzinfo=zone)
    return start, end


def _vote_range_problem(since: date, till: date, today: date) -> str | None:
    """Why this range cannot be collected, or None if it can."""
    if since > till:
        return "Дата начала позже даты конца."
    if till > today:
        return "Этот день ещё не наступил."
    if (till - since).days + 1 > VOTE_COLLECT_MAX_DAYS:
        return f"Слишком длинный период: можно не больше {_ru_days(VOTE_COLLECT_MAX_DAYS)}."
    return None


def _parse_vote_collect_range(text: str, today: date) -> tuple[date, date] | str:
    """The dates typed after "/vote собрать": one or two of 28.09, 28.09.2026 or
    2026-09-28, in any separator. One date means "from then until today". Returns the
    range, or a sentence saying what is wrong with it.

    A day typed without a year is the most recent one that is not in the future, so
    "28.12" typed in January means the December just gone."""
    tokens = list(_VOTE_DATE_TOKEN.finditer(text or ""))
    if not tokens or len(tokens) > 2:
        return "Не понял даты."
    days = []
    try:
        for token in tokens:
            if token.group("iy"):
                days.append(date(int(token.group("iy")), int(token.group("im")), int(token.group("id"))))
                continue
            year = token.group("y")
            if year:
                days.append(date(int(year) + (2000 if len(year) == 2 else 0), int(token.group("m")), int(token.group("d"))))
                continue
            day = date(today.year, int(token.group("m")), int(token.group("d")))
            days.append(day if day <= today else day.replace(year=today.year - 1))
    except ValueError:
        return "Такой даты нет."
    since, till = days[0], (days[1] if len(days) > 1 else today)
    return _vote_range_problem(since, till, today) or (since, till)


def _vote_date_callback_data(action: str, user_id, first: str = "-", second: str = "-",
                             theme: str = "") -> str:
    """`theme` is the hashtag's slug (voting.hashtag_slug), appended only for a thematic
    contest -- so every #итогинедели button reads exactly as it did before themes."""
    data = f"{VOTE_DATE_CALLBACK_PREFIX}:{action}:{first}:{second}:{user_id}"
    return f"{data}:{theme}" if theme else data


def _parse_vote_date_callback(data: str) -> tuple[str, str, str, int, str] | None:
    """(action, first, second, user id, theme slug -- '' for #итогинедели)."""
    parts = (data or "").split(":")
    if len(parts) not in (5, 6) or parts[0] != VOTE_DATE_CALLBACK_PREFIX:
        return None
    theme = parts[5] if len(parts) == 6 else ""
    if theme and not re.fullmatch(r"[0-9a-f]{6}", theme):
        return None
    try:
        return parts[1], parts[2], parts[3], int(parts[4]), theme
    except ValueError:
        return None


def _split_vote_collect_argument(rest: str) -> tuple[str, str]:
    """What follows "/vote собрать", split into the theme and the dates:
    '#аниме 🌸 Лучший аниме-покрас 28.09 05.10' -> ('#аниме 🌸 Лучший аниме-покрас',
    '28.09 05.10'). No leading '#' means there is no theme, only dates."""
    rest = " ".join((rest or "").split())
    if not rest.startswith("#"):
        return "", rest
    # Looked for after the hashtag itself, so a tag with digits in it is not read as a date.
    first_word = rest.split(" ", 1)[0]
    match = _VOTE_DATE_TOKEN.search(rest, len(first_word))
    if match is None:
        return rest, ""
    return rest[:match.start()].strip(), rest[match.start():].strip()


def _vote_theme_line(theme) -> str:
    """'#итогинедели', or '#аниме — «Лучший аниме-покрас» (значок 🌸)'."""
    if theme is None or voting.is_weekly_hashtag(theme.hashtag):
        return voting.CONTEST_HASHTAG
    line = theme.hashtag
    if theme.title:
        line += f" — «{theme.title}»"
    if theme.badge:
        line += f" (значок {theme.badge})"
    return line


def _vote_hashtag_screen(entry: str, user_id, current) -> tuple[str, dict]:
    """"Какой хэштег собрать?": the weekly tag, every remembered thematic one (newest
    first), and "✏️ Новый хэштег". Choosing one goes back to the first day of the picker
    with it; nothing is collected from here."""
    current_slug = current.slug if current is not None else ""
    themes = voting.load_themes(entry)[:VOTE_THEMES_SHOWN]

    def option(theme, slug: str) -> list[dict]:
        mark = "✓ " if slug == current_slug else ""
        label = (f"{theme.hashtag} — {theme.title}" if theme.title else theme.hashtag)
        return [{"text": f"{mark}{theme.badge + ' ' if theme.badge else ''}{label}"[:64],
                 "callback_data": _vote_date_callback_data("hs", user_id, theme=slug)}]

    rows = [option(voting.Theme(hashtag=voting.CONTEST_HASHTAG), "")]
    rows += [option(theme, theme.slug) for theme in themes]
    rows.append([{"text": "✏️ Новый хэштег", "callback_data": _vote_date_callback_data("hn", user_id)}])
    rows.append([{"text": "‹ Назад", "callback_data": _vote_date_callback_data("back", user_id, theme=current_slug)},
                 {"text": "✖️ Отмена", "callback_data": _vote_date_callback_data("x", user_id)}])
    text = (
        f"Какой хэштег собрать? Сейчас: {_vote_theme_line(current)}.\n\n"
        f"{voting.CONTEST_HASHTAG} — еженедельные итоги. Для тематического конкурса выбери "
        "его хэштег или добавь новый: у каждого хэштега своё голосование, и итоги недели "
        "он не трогает."
    )
    return text, {"inline_keyboard": rows}


def _vote_hashtag_prompt_text() -> str:
    return (
        f"{VOTE_HASHTAG_PROMPT}\n\n"
        "Например: #аниме\n"
        "Можно сразу со значком победителя и названием темы:\n"
        "#аниме 🌸 Лучший аниме-покрас"
    )


def _vote_calendar_rows(month: date, user_id, lowest: date, highest: date,
                        pick, navigate, marked: date | None = None) -> list[list[dict]]:
    """One month as inline buttons: ‹ Месяц ›, the weekday names, then the days.

    A day outside [lowest, highest] is a "·" that does nothing rather than a gap, so the
    grid keeps its shape and nobody wonders why a date is missing. `pick(day)` and
    `navigate(month)` build the callback data for a chosen day and for another month.
    """
    noop = _vote_date_callback_data("noop", user_id)
    first = month.replace(day=1)
    previous = (first - timedelta(days=1)).replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    rows = [[
        {"text": "‹", "callback_data": navigate(previous)} if previous >= lowest.replace(day=1)
        else {"text": " ", "callback_data": noop},
        {"text": f"{_RU_MONTHS[first.month - 1]} {first.year}", "callback_data": noop},
        {"text": "›", "callback_data": navigate(following)} if following <= highest
        else {"text": " ", "callback_data": noop},
    ]]
    rows.append([{"text": name, "callback_data": noop} for name in _RU_WEEKDAYS])
    for week in calendar.monthcalendar(first.year, first.month):
        row = []
        for number in week:
            if not number:
                row.append({"text": " ", "callback_data": noop})
                continue
            day = first.replace(day=number)
            if not lowest <= day <= highest:
                row.append({"text": "·", "callback_data": noop})
            else:
                row.append({"text": f"[{number}]" if day == marked else str(number),
                            "callback_data": pick(day)})
        rows.append(row)
    return rows


def _vote_date_picker(today: date, user_id, month: date | None = None,
                      since: date | None = None, problem: str | None = None,
                      theme=None) -> tuple[str, dict]:
    """The picker's screen: step 1 (no `since` yet) asks for the first day and offers
    ready-made periods; step 2 asks for the last day, from `since` onward.

    `theme` (a voting.Theme; None is #итогинедели) is which hashtag the collect will read.
    Step 1 names it and has the button that changes it; every button carries its slug."""
    slug = theme.slug if theme is not None else ""
    hashtag = theme.hashtag if theme is not None else voting.CONTEST_HASHTAG

    def data(action: str, first: str = "-", second: str = "-") -> str:
        return _vote_date_callback_data(action, user_id, first, second, theme=slug)

    cancel = [{"text": "✖️ Отмена", "callback_data": _vote_date_callback_data("x", user_id)}]
    intro = (f"{problem}\n\n" if problem else "") + f"Собрать заявки с {hashtag} заново.\n"
    if slug:
        intro += f"Конкурс: {_vote_theme_line(theme)}.\n"
    intro += "\n"
    if since is None:
        earliest = today - timedelta(days=365)
        # Opens on the month of a week ago: the first day is usually last week's Monday,
        # and early in a month that is in the month before -- one page back otherwise.
        rows = _vote_calendar_rows(
            month or (today - timedelta(days=7)), user_id, earliest, today,
            pick=lambda day: data("f", day.strftime("%Y%m%d")),
            navigate=lambda m: data("fm", m.strftime("%Y%m")),
        )
        monday = today - timedelta(days=today.weekday())

        def preset(label: str, start: date) -> dict:
            return {"text": label, "callback_data": data(
                "t", start.strftime("%Y%m%d"), today.strftime("%Y%m%d"))}

        rows.append([preset("Эта неделя", monday), preset("Прошлая и эта", monday - timedelta(days=7))])
        rows.append([preset("7 дней", today - timedelta(days=6)), preset("14 дней", today - timedelta(days=13))])
        rows.append([{"text": f"🏷 Хэштег: {hashtag} — сменить", "callback_data": data("h")}])
        rows.append(cancel)
        return (intro + "Шаг 1 из 2: с какого дня? Или выбери готовый период внизу.",
                {"inline_keyboard": rows})

    latest = min(today, since + timedelta(days=VOTE_COLLECT_MAX_DAYS - 1))
    stamp = since.strftime("%Y%m%d")
    rows = _vote_calendar_rows(
        month or latest, user_id, since, latest,
        pick=lambda day: data("t", stamp, day.strftime("%Y%m%d")),
        navigate=lambda m: data("tm", stamp, m.strftime("%Y%m")),
        marked=since,
    )
    if latest == today:
        rows.append([{"text": f"По сегодня ({_vote_day(today)})", "callback_data": data(
            "t", stamp, today.strftime("%Y%m%d"))}])
    rows.append([{"text": "‹ Другая дата начала", "callback_data": data("back")}] + cancel)
    return (intro + f"С {_vote_day(since, today)}.\nШаг 2 из 2: по какой день включительно?",
            {"inline_keyboard": rows})


def _vote_collect_confirmation(entry: str, tz, since: date, till: date, today: date,
                               user_id, theme=None) -> tuple[str, dict]:
    """The last screen before the collect: the dates in words, and -- because the poll
    will hold exactly those days' works -- how many already-collected works fall outside
    them and will leave the vote, admitted ones and voted-for ones counted separately.
    Reads the poll the collect writes to (that hashtag's, see voting.poll_id_for), and
    changes nothing."""
    hashtag = theme.hashtag if theme is not None else voting.CONTEST_HASHTAG
    slug = theme.slug if theme is not None else ""
    poll = voting.load_poll(entry, voting.poll_id_for(_current_vote_poll_id(tz), hashtag))
    start, end = _vote_range_bounds(since, till, tz)
    outside = [e for e in poll.entries if not voting.posted_within(e, start, end)] if poll else []
    lines = [
        f"Собрать заявки {_vote_range_label(since, till, today)} ({_ru_days((till - since).days + 1)})?",
        "",
        f"В голосование попадут работы с {hashtag}, опубликованные в эти дни. Уже "
        "собранные работы из этих дней останутся со своими допусками и голосами и заново "
        "не скачиваются.",
    ]
    if slug:
        lines += ["", f"Конкурс: {_vote_theme_line(theme)}. У него своё голосование -- "
                      f"работы с {voting.CONTEST_HASHTAG} и их голоса он не трогает."]
    if outside:
        admitted = set(poll.approved)
        voted_for = {choice for choices in poll.votes.values() for choice in choices}
        admitted_outside = sum(1 for e in outside if e.entry_id in admitted)
        voted_outside = sum(1 for e in outside if e.entry_id in voted_for)
        details = []
        if admitted_outside:
            details.append(f"допущено {admitted_outside}")
        if voted_outside:
            details.append(f"с голосами {voted_outside}")
        lines += ["", f"Внимание: уже собранных работ вне этих дат — {len(outside)}"
                      + (f" ({', '.join(details)})" if details else "")
                      + ". Они уйдут из голосования."]
    span = (since.strftime("%Y%m%d"), till.strftime("%Y%m%d"))
    return "\n".join(lines), {"inline_keyboard": [
        [{"text": "✅ Собрать", "callback_data": _vote_date_callback_data("go", user_id, *span, theme=slug)}],
        [{"text": "✏️ Другие даты", "callback_data": _vote_date_callback_data("back", user_id, theme=slug)},
         {"text": "✖️ Отмена", "callback_data": _vote_date_callback_data("x", user_id)}],
    ]}


async def handle_vote_date_callback(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    callback: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    vote_chat_flows: dict[str, dict] | None = None,
    log=print,
) -> None:
    """Every tap on the "/vote собрать" date picker. Navigation edits the picker message
    in place; "Собрать" replays "/vote собрать <from> <till>" through handle_vote_command,
    so the admin/DM gate and the collect itself live in one place -- the same trick the
    status panel's buttons use. Bound to the administrator who asked, like those.

    The hashtag travels as its slug on every button; "h" opens the hashtag screen, "hs"
    picks a tag from it, and "hn" asks for a new one (see handle_vote_hashtag_reply)."""
    parsed = _parse_vote_date_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, first, second, target_user_id, slug = parsed
    clicker = callback.get("from") or {}
    if clicker.get("id") != target_user_id:
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    # Answered before anything that reads a file or talks to Telegram again.
    await api.answer_callback_query(callback["id"])
    if action == "noop":
        return

    trigger = callback.get("message") or {}
    chat = trigger.get("chat") or {}
    today = datetime.now(tz).date()

    async def show(text: str, markup: dict | None) -> None:
        try:
            await api.edit_message_text(chat.get("id"), trigger.get("message_id"), text,
                                        reply_markup=markup or {"inline_keyboard": []})
        except Exception as e:
            log(f"[bot_listener] could not redraw the vote date picker: {e}")

    def day(stamp: str) -> date:
        return datetime.strptime(stamp, "%Y%m%d").date()

    if action == "hn":
        # A new message rather than an edit: a force-reply can only be attached to one.
        # The answer is recognised by the prompt it replies to, so nothing is held here.
        try:
            await api.send_message(chat.get("id"), _vote_hashtag_prompt_text(), parse_mode=None,
                                   reply_markup={"force_reply": True, "selective": True})
        except Exception as e:
            log(f"[bot_listener] could not ask for a vote hashtag: {e}")
        return

    theme = voting.find_theme(entry or "", slug) if slug else None
    if slug and theme is None:
        # A tag the registry no longer knows (a hand-made button, or a lost file): the
        # collect must never fall back to some other hashtag silently.
        text, markup = _vote_hashtag_screen(entry or "", target_user_id, None)
        await show(f"Не знаю такого хэштега -- выбери заново.\n\n{text}", markup)
        return

    try:
        if action == "x":
            await show("Сбор заявок отменён -- ничего не изменилось.", None)
        elif action == "h":
            await show(*_vote_hashtag_screen(entry or "", target_user_id, theme))
        elif action == "hs":
            if theme is not None:
                theme = voting.remember_theme(entry or "", theme.hashtag)
            await show(*_vote_date_picker(today, target_user_id, theme=theme))
        elif action in ("back", "fm"):
            month = datetime.strptime(first, "%Y%m").date() if action == "fm" else None
            await show(*_vote_date_picker(today, target_user_id, month=month, theme=theme))
        elif action == "f":
            await show(*_vote_date_picker(today, target_user_id, since=day(first), theme=theme))
        elif action == "tm":
            await show(*_vote_date_picker(today, target_user_id, since=day(first),
                                          month=datetime.strptime(second, "%Y%m").date(), theme=theme))
        elif action in ("t", "go"):
            since, till = day(first), day(second)
            problem = _vote_range_problem(since, till, today)
            if problem:
                await show(*_vote_date_picker(today, target_user_id, problem=problem, theme=theme))
            elif action == "t":
                await show(*await asyncio.to_thread(
                    _vote_collect_confirmation, entry or "", tz, since, till, today, target_user_id,
                    theme,
                ))
            else:
                # The buttons go first, so a second tap has nothing left to press.
                await show(f"Собираю заявки {_vote_range_label(since, till, today)} -- прогресс ниже.", None)
                tag = f"{theme.hashtag} " if theme is not None else ""
                synthetic_message = {
                    "message_id": trigger.get("message_id"),
                    "chat": {"id": chat.get("id"), "type": chat.get("type") or "private"},
                    "from": clicker,
                    "text": f"/vote собрать {tag}{since.isoformat()} {till.isoformat()}",
                }
                task = asyncio.create_task(handle_vote_command(
                    api, telethon_client, cfg, tz, synthetic_message, entry, bot_username,
                    background_tasks, log=log, vote_chat_flows=vote_chat_flows,
                ))
                background_tasks.add(task)
                task.add_done_callback(background_tasks.discard)
    except ValueError:
        # A hand-made or mangled button: start the picker over rather than guess.
        await show(*_vote_date_picker(today, target_user_id, problem="Не понял дату."))


async def handle_vote_hashtag_reply(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    vote_chat_flows: dict[str, dict] | None = None,
    log=print,
) -> bool:
    """The answer to "✏️ Новый хэштег": a DM reply to the bot's VOTE_HASHTAG_PROMPT.

    Recognised by the prompt it answers rather than by a flow held in memory, so it still
    works after a restart. The text is handed to "/vote собрать" as typed -- "#аниме 🌸
    Лучший аниме-покрас" -- which checks the administrator, remembers the theme and opens
    the date picker for it, exactly as if the command had been written out. Returns True
    once the message was such an answer, so nothing else treats it as chat input."""
    chat = message.get("chat") or {}
    replied = message.get("reply_to_message") or {}
    if (
        chat.get("type") != "private"
        or not (replied.get("from") or {}).get("is_bot")
        or not str(replied.get("text") or "").startswith(VOTE_HASHTAG_PROMPT)
    ):
        return False
    text = " ".join(str(message.get("text") or "").split())
    if not text or text.lower() in ("/cancel", "отмена"):
        try:
            await api.send_message(chat["id"], "Хорошо, хэштег не меняю.", parse_mode=None)
        except Exception as e:
            log(f"[bot_listener] could not answer a cancelled vote hashtag: {e}")
        return True
    if voting.parse_theme_text(text) is None:
        try:
            await api.send_message(
                chat["id"],
                "Это не хэштег: нужны буквы, цифры или _ после #, например #аниме. "
                "Ответь на вопрос выше ещё раз.",
                parse_mode=None,
            )
        except Exception as e:
            log(f"[bot_listener] could not refuse a vote hashtag: {e}")
        return True
    synthetic_message = dict(message, text=f"/vote собрать {text if text.startswith('#') else '#' + text}")
    task = asyncio.create_task(handle_vote_command(
        api, telethon_client, cfg, tz, synthetic_message, entry, bot_username,
        background_tasks, log=log, vote_chat_flows=vote_chat_flows,
    ))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return True


# One collection per chat per system at a time. Scanning a whole contest week and
# downloading every nominated photo takes minutes, and the bot says "собираю" and then
# nothing -- so the button gets pressed again. Without this that second press starts a
# SECOND full scan against the same chat: nothing has been saved yet, so it re-downloads
# everything the first one is still working through, and the two race each other into
# Telegram's rate limiter, which makes the stall dramatically worse rather than better.
_VOTE_COLLECTIONS_IN_PROGRESS: set[tuple[str, str]] = set()
# How often the "собираю" message may be rewritten with its progress. Telegram rate-limits
# edits to the same message, and the point is only to prove the bot is still alive.
VOTE_PROGRESS_EDIT_SECONDS = 4.0


def _vote_progress_reporter(api, chat_id, message_id, week_label="за эту неделю", log=print):
    """An async progress callback for voting.collect_entries that edits one message.

    Throttled, and every failure is swallowed: this exists to show the collection is alive,
    so it must never be able to be the reason one dies. `week_label` says which window is
    being read, since the two собрать buttons look identical once the scan has started.
    """
    state = {"last": 0.0}

    async def report(stage: str, done: int, total: int) -> None:
        if message_id is None:
            return
        now = time.monotonic()
        if now - state["last"] < VOTE_PROGRESS_EDIT_SECONDS:
            return
        state["last"] = now
        if stage == "scan":
            text = f"Читаю чат {week_label}… просмотрено сообщений: {done}"
        else:
            text = f"Скачиваю работы: {done} из {total}…"
        try:
            await api.edit_message_text(chat_id, message_id, text, parse_mode=None)
        except Exception as e:
            log(f"[bot_listener] vote progress edit failed: {e}")

    return report


async def _archive_vote_boards(entry: str, log=print) -> int:
    """Render every poll's board picture before clearing throws its photos away.

    Clearing keeps the announced results (voting.save_results) but those are numbers and
    names; the pictures live in the poll's media directory and go with it. Rendering first
    is what makes "очистить" safe to run on a contest with history -- afterwards the week
    still exists as a JPEG under the exports directory even though nothing can rebuild it.

    Best-effort per poll: a week whose photos are already gone, or that never admitted
    anything, simply has no board to draw and must not stop the clear.
    """
    saved = 0
    for poll_id in voting.poll_ids(entry):
        destination = voting.export_image_path(entry, poll_id)
        if destination.exists():
            saved += 1
            continue  # already archived, and re-rendering would only cost time
        poll = voting.load_poll(entry, poll_id)
        if poll is None or not poll.tally():
            continue
        subtitle = (
            f"Проголосовало: {len(poll.votes)} чел. · работ: {len(poll.tally())} · "
            f"архив от очистки"
        )
        try:
            # Threaded for the same reason /vote картинка is: Pillow re-encodes every
            # photo in the poll, and several weeks of that would stall the whole bot.
            await asyncio.to_thread(
                vote_image.render_poll_image, poll, destination, subtitle=subtitle,
            )
            saved += 1
            log(f"[bot_listener] archived vote board for {poll_id} -> {destination}")
        except Exception:
            log(f"[bot_listener] could not archive vote board for {poll_id}:\n{traceback.format_exc()}")
    return saved


def _vote_image_columns(argument: str) -> int | None:
    """How many works per row "/vote картинка" was asked for, or None if this isn't the
    картинка command at all.

    Accepts the bare word (the default board), the word with a number after it
    ("картинка 4", "image 4") and the two run together ("картинка4"), because all three
    get typed and none of them should land on the plain ballot by falling through the
    parser. The number itself is bounded by vote_image.clamp_columns, not here."""
    normalized = (argument or "").strip().lower()
    if normalized in VOTE_IMAGE_WORDS:
        return vote_image.COLUMNS
    match = re.match(r"^(?P<word>[^\s\d]+)\s*(?P<columns>\d{1,2})$", normalized)
    if match and match.group("word") in VOTE_IMAGE_WORDS:
        return vote_image.clamp_columns(match.group("columns"))
    return None


# ------------------------------------------------- "/vote месяц": the month's rounds


def _ru_works(count: int) -> str:
    tail_two, tail_one = count % 100, count % 10
    if 11 <= tail_two <= 14 or tail_one == 0 or tail_one >= 5:
        return f"{count} работ"
    return f"{count} работа" if tail_one == 1 else f"{count} работы"


def _vote_month_default(today: date) -> tuple[int, int]:
    """The month the screen opens on: the one just ended early in a month, when its
    rounds are what is due, and this one from the middle on."""
    if today.day <= 15:
        return vote_monthly.previous_month(today.year, today.month)
    return today.year, today.month


def _parse_vote_month_argument(text: str, today: date) -> tuple[int, int] | None:
    """'10.2026', '10.26', '2026-10' or '10' (this year) -> (year, month); None when it
    is not a month or is one still to come."""
    text = (text or "").strip()
    match = (re.fullmatch(r"(\d{4})-(\d{1,2})", text) or re.fullmatch(r"(\d{1,2})[./](\d{2,4})", text)
             or re.fullmatch(r"(\d{1,2})", text))
    if match is None:
        return None
    parts = match.groups()
    if len(parts) == 1:
        year, month = today.year, int(parts[0])
    elif len(parts[0]) == 4:
        year, month = int(parts[0]), int(parts[1])
    else:
        month, year = int(parts[0]), int(parts[1])
        year += 2000 if year < 100 else 0
    if not 1 <= month <= 12 or (year, month) > (today.year, today.month):
        return None
    return year, month


def _vote_month_callback_data(action: str, year: int, month: int, user_id,
                              mask: int | None = None, fingerprint: str = "-") -> str:
    """votemonth:<action>:<YYYYMM>:<mask in hex, or - for the default>:<fingerprint>:<user>"""
    mask_text = "-" if mask is None else format(mask, "x")
    return f"{VOTE_MONTH_CALLBACK_PREFIX}:{action}:{year:04d}{month:02d}:{mask_text}:{fingerprint}:{user_id}"


def _parse_vote_month_callback(data: str) -> tuple[str, int, int, int | None, str, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 6 or parts[0] != VOTE_MONTH_CALLBACK_PREFIX:
        return None
    action, stamp, mask_text, fingerprint, user_text = parts[1:]
    if action not in ("m", "go", "x") or not re.fullmatch(r"\d{6}", stamp):
        return None
    if fingerprint != "-" and not re.fullmatch(r"[0-9a-f]{4}", fingerprint):
        return None
    try:
        mask = None if mask_text == "-" else int(mask_text, 16)
        return action, int(stamp[:4]), int(stamp[4:]), mask, fingerprint, int(user_text)
    except ValueError:
        return None


def _vote_month_name(year: int, month: int) -> str:
    return f"{_RU_MONTHS[month - 1]} {year}"


def _vote_month_round_line(state, works: int) -> str:
    head = f"{state.round.badge} {state.round.name}"
    status = state.status
    if status == "voting":
        return f"{head} — идёт голосование, {voting.votes_label(len(state.poll.votes))}: не трогаю"
    if status == "closed":
        return f"{head} — итоги подведены: не трогаю"
    if status == "recorded":
        return f"{head} — уже проведено (есть на Доске почёта)"
    line = f"{head} — {_ru_works(works) if works else 'нет работ'}"
    return line + (" (уже создано, обновлю)" if status == "pending" else "")


def _vote_month_screen(entry: str, tz, today: date, year: int, month: int, user_id,
                       mask: int | None = None, fingerprint: str = "-", note: str = "") -> tuple[str, dict]:
    """The month's weeks with their medallists, which of them go in (each a tick button),
    how far each round has got, and "Создать". Reads the hall and every live poll, so it
    is called in a worker thread."""
    plan = vote_monthly.plan_month(entry, year, month, tz)
    if fingerprint != "-" and fingerprint != plan.fingerprint():
        mask = None
        note = note or "Список недель изменился -- проверь отметки ещё раз."
    if mask is not None:
        mask &= (1 << len(plan.weeks)) - 1
    else:
        mask = plan.default_mask()
    chosen = plan.selected(mask)
    current = plan.fingerprint()
    previous_name = vote_monthly.MONTH_NAMES_GENITIVE[vote_monthly.previous_month(year, month)[1] - 1]

    lines = [f"🏅 Итоги месяца · {_vote_month_name(year, month)}"]
    if note:
        lines += ["", note]
    lines += [
        "",
        "Три отдельных голосования: 🥉 бронза — третьи места недель, 🥈 серебро — вторые, "
        "🥇 золото — первые. Недели — по воскресеньям месяца; фото и имена берутся из итогов недель.",
        "",
    ]
    if plan.weeks:
        lines.append("Недели:")
        for index, week in enumerate(plan.weeks):
            mark = "✅" if mask >> index & 1 else "⬜"
            origin = f" — неделя {previous_name}, в итоги {previous_name} не попала" if week.carried else (
                f" — неделя {previous_name}" if (week.sunday.year, week.sunday.month) != (year, month) else "")
            lines.append(f"{mark} {week.sunday:%d.%m}{origin}")
            lines.append("    " + " · ".join(
                f"{medal} {week.medals[tier].author_name[:24]}"
                for tier, medal in zip((1, 2, 3), _VOTE_MEDALS) if tier in week.medals
            ))
    else:
        lines.append(
            "На Доске почёта нет закрытых недель этого месяца с призёрами. Неделя попадает "
            "туда, когда её голосование закрыто."
        )
    for sunday in plan.running:
        lines.append(f"⏳ {sunday:%d.%m} — голосование недели ещё идёт, призёров пока нет")

    buildable = False
    lines += ["", "Голосования:"]
    for state in plan.rounds:
        works = sum(1 for week in chosen if state.round.tier in week.medals)
        buildable = buildable or (state.can_build and works > 0)
        lines.append(_vote_month_round_line(state, works))
    lines += ["", "На странице все три сразу, вкладками: проголосовал в одном раунде — страница сама "
                  "переходит к следующему."]
    shown = plan.shown
    if (shown is not None and shown.open and shown.approved and not shown.is_monthly and buildable):
        lines.append(
            f"Сейчас идёт «{shown.label()}» ({voting.votes_label(len(shown.votes))}): оно останется "
            "на странице своей вкладкой рядом с раундами, голоса не пропадут."
        )

    rows = []
    months = [vote_monthly.previous_month(today.year, today.month), (today.year, today.month)]
    rows.append([
        {"text": ("✓ " if (y, m) == (year, month) else "") + _RU_MONTHS[m - 1],
         "callback_data": _vote_month_callback_data("m", y, m, user_id)}
        for y, m in months
    ])
    toggles = [
        {"text": f"{'✅' if mask >> index & 1 else '⬜'} {week.sunday:%d.%m}",
         "callback_data": _vote_month_callback_data("m", year, month, user_id, mask ^ (1 << index), current)}
        for index, week in enumerate(plan.weeks)
    ]
    rows += [toggles[i:i + 3] for i in range(0, len(toggles), 3)]
    if buildable:
        fresh = all(state.status == "missing" for state in plan.rounds)
        rows.append([{"text": "🏅 Создать голосования" if fresh else "🔄 Обновить голосования",
                      "callback_data": _vote_month_callback_data("go", year, month, user_id, mask, current)}])
    rows.append([{"text": "✖️ Закрыть", "callback_data": _vote_month_callback_data("x", year, month, user_id)}])
    return "\n".join(lines), {"inline_keyboard": rows}


def _vote_month_create(entry: str, tz, year: int, month: int, mask: int | None, fingerprint: str) -> str | None:
    """Creates the rounds and says how it went -- or None when the list of weeks is no
    longer the one the administrator ticked (the screen is then shown again). Disk work
    under voting.poll_lock, which the caller holds: run in a worker thread."""
    plan = vote_monthly.plan_month(entry, year, month, tz)
    if fingerprint != plan.fingerprint():
        return None
    weeks = plan.selected(None if mask is None else mask & ((1 << len(plan.weeks)) - 1))
    results = vote_monthly.create_rounds(entry, plan, weeks)
    lines = [f"🏅 Голосования за {vote_monthly.MONTH_NAMES[month - 1]} {year}:"]
    skipped = []
    for result in results:
        head = f"{result.round.badge} {result.round.name}"
        lines.append({
            "created": f"{head} — создано, {_ru_works(result.works)}",
            "rebuilt": f"{head} — обновлено, {_ru_works(result.works)}",
            "kept": f"{head} — уже идёт или проведено: не трогал",
            "empty": f"{head} — не создано: ни у одной отмеченной недели нет этого места",
        }[result.outcome])
        skipped += result.without_photos
    if skipped:
        lines += ["", "Без фото, поэтому не попали: " + ", ".join(skipped)
                  + ". Верни фото командой /hall импорт и нажми «Обновить голосования»."]
    shown = voting.page_polls(entry)
    if len(shown) > 1:
        lines += ["", "На странице все раунды сразу: " + " ".join(f"{p.badge} {p.round[2]}" for p in shown if p.round)
                  + "".join(f", и рядом своей вкладкой «{p.label()}»" for p in shown if not p.round) + "."]
    elif shown:
        lines += ["", f"На странице сейчас: {shown[0].label()}."]
    if shown and shown[0].is_monthly:
        lines.append(
            "Все работы уже допущены. Объяви голосование (📣 Объявление в /vote). Итоги каждого "
            "раунда подводятся отдельно: в модерации переключи вкладку и закрой голосование."
        )
    return "\n".join(lines)


async def handle_vote_month_callback(
    api: TelegramBotAPI, telethon_client, cfg, tz, callback: dict, entry: str | None, log=print,
) -> None:
    """Every tap on the "/vote месяц" screen. Choosing a month or ticking a week redraws it
    in place; "Создать" checks the administrator again -- the button is theirs, but the
    role may have gone since -- and makes the rounds. Bound to whoever asked, like the
    date picker."""
    parsed = _parse_vote_month_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, year, month, mask, fingerprint, target_user_id = parsed
    clicker = callback.get("from") or {}
    if clicker.get("id") != target_user_id:
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    await api.answer_callback_query(callback["id"])
    trigger = callback.get("message") or {}
    chat = trigger.get("chat") or {}
    today = datetime.now(tz).date()

    async def show(text: str, markup: dict | None) -> None:
        try:
            await api.edit_message_text(chat.get("id"), trigger.get("message_id"), text,
                                        reply_markup=markup or {"inline_keyboard": []})
        except Exception as e:
            log(f"[bot_listener] could not redraw the monthly vote screen: {e}")

    if action == "x":
        await show("Итоги месяца: закрыто, ничего не создано.", None)
        return
    if not entry or vote_monthly is None:
        await show("Итоги месяца сейчас недоступны: не работает Доска почёта.", None)
        return
    if not 1 <= month <= 12 or (year, month) > (today.year, today.month):
        year, month = today.year, today.month
        mask, fingerprint = None, "-"
    if action == "m":
        await show(*await asyncio.to_thread(
            _vote_month_screen, entry, tz, today, year, month, target_user_id, mask, fingerprint,
        ))
        return

    admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
    if admin_chat_id is None or not await _can_manage_chat(api, admin_chat_id, clicker, entry):
        await show("Создавать голосования могут только администраторы.", None)
        return
    # The buttons go first, so a second tap has nothing left to press.
    await show(f"Создаю голосования за {vote_monthly.MONTH_NAMES[month - 1]} {year}…", None)
    try:
        async with voting.poll_lock:
            summary = await asyncio.to_thread(_vote_month_create, entry, tz, year, month, mask, fingerprint)
    except Exception:
        log(f"[bot_listener] creating the monthly vote failed:\n{traceback.format_exc()}")
        await show("Не получилось создать голосования -- смотри логи.", None)
        return
    if summary is None:
        await show(*await asyncio.to_thread(
            _vote_month_screen, entry, tz, today, year, month, target_user_id, None, "-",
            "Пока ты выбирал, закрылась ещё одна неделя -- проверь отметки и нажми «Создать» ещё раз.",
        ))
        return
    log(f"[bot_listener] {clicker.get('username') or target_user_id} built the monthly vote for {year}-{month:02d}")
    await show(summary, None)
    page_url = _vote_page_url(cfg)
    if page_url:
        try:
            await api.send_message(
                chat.get("id"), "Голосование месяца:", parse_mode=None,
                reply_markup={"inline_keyboard": [[
                    {"text": VOTE_OPEN_BUTTON_TEXT, "web_app": {"url": page_url}},
                    {"text": "🛠 Модерация", "web_app": {"url": f"{page_url}?mode=admin"}},
                ]]},
            )
        except Exception as e:
            log(f"[bot_listener] could not send the monthly vote buttons: {e}")


def _vote_action_callback_data(action: str, chat_id, user_id) -> str:
    return f"{VOTE_ACTION_CALLBACK_PREFIX}:{action}:{chat_id}:{user_id}"


def _parse_vote_action_callback(data: str) -> tuple[str, int, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 4 or parts[0] != VOTE_ACTION_CALLBACK_PREFIX or parts[1] not in VOTE_ACTIONS:
        return None
    try:
        return parts[1], int(parts[2]), int(parts[3])
    except ValueError:
        return None


async def handle_vote_action_callback(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    callback: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    vote_chat_flows: dict[str, dict],
    log=print,
) -> None:
    """One button per subcommand on an administrator's bare-/vote status message
    (собрать/chat/картинка/очистить -- "Открыть голосование"/"Модерация" are plain web_app
    buttons, not callbacks, since those just open a page). Rather than duplicating
    those subcommands' logic here, this builds the same message shape
    handle_vote_command already parses and hands it straight over -- the admin/DM gate,
    the actual work, all of it, from one place."""
    parsed = _parse_vote_action_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, chat_id, target_user_id = parsed

    clicker = callback.get("from") or {}
    if clicker.get("id") != target_user_id:
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    # собрать can take close to a minute -- answered immediately regardless of action, so
    # the tap never sits spinning while handle_vote_command does the real (re-verified)
    # admin check and the actual work in the background.
    await api.answer_callback_query(callback["id"])

    trigger = callback.get("message") or {}
    synthetic_message = {
        "message_id": trigger.get("message_id"),
        "chat": {"id": chat_id, "type": "private"},
        "from": clicker,
        "text": VOTE_ACTIONS[action],
    }
    task = asyncio.create_task(
        handle_vote_command(
            api, telethon_client, cfg, tz, synthetic_message, entry, bot_username,
            background_tasks, log=log, vote_chat_flows=vote_chat_flows,
        )
    )
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def _arena_page_url(cfg) -> str | None:
    return f"{cfg.webapp_public_url}{arena_web.ROUTE_PREFIX}" if cfg.webapp_public_url else None


def _arena_group_button_url(cfg, bot_username: str | None) -> str | None:
    """What the arena button links to in a message that lands in a GROUP -- the same
    constraint as v1's (a web_app button is private-chat only), and the same deep link the
    group /vote2 reply already leaves behind.

    No Direct Link Mini App branch, unlike _vote_group_button_url: a short name is
    registered against ONE url in BotFather, VOTE_MINIAPP_SHORT_NAME points at v1's page,
    and sending arena voters there with ?startapp=arena would open the wrong ballot.
    """
    return f"https://t.me/{bot_username}?start=vote2" if bot_username else None


def _announce_button(cfg, bot_username: str | None, system: str) -> dict | None:
    """The one button an announcement carries into a group, for whichever system drafted
    it. None when the link cannot be built (an unknown bot username), which every caller
    reports rather than posting a message whose only promise is a button that isn't there.
    """
    if system == "arena":
        url = _arena_group_button_url(cfg, bot_username)
        return {"text": ARENA_OPEN_BUTTON_TEXT, "url": url} if url else None
    url = _vote_group_button_url(cfg, bot_username)
    return {"text": VOTE_OPEN_BUTTON_TEXT, "url": url} if url else None


# An announcement is what the admin replied with: text with its formatting (and typed
# Markdown, see tg_markdown), a picture with a caption, or an album. An album reaches the
# bot as one message per picture, so the first one waits this long for the rest before
# the preview is drawn -- a background task's wait, never the update loop's.
ANNOUNCE_ALBUM_SETTLE_SECONDS = 1.5
ANNOUNCE_MAX_PHOTOS = 10  # Telegram's own limit for one album
# An album carries no buttons, so the text and the button follow it as their own message;
# an album with no text at all still needs a line for the button to sit under.
_ANNOUNCE_ALBUM_TEXT = {"vote": "🗳 Голосуем!", "arena": "⚔️ На арену!", BROADCAST_SYSTEM: "👇"}
# Album waits started without a caller's background_tasks set: kept referenced here so
# the event loop does not collect them half-way.
_ANNOUNCE_TASKS: set = set()


def _announce_restart_hint(system: str | None) -> str:
    if system == BROADCAST_SYSTEM:
        return BROADCAST_COMMANDS[0]
    return "/vote2 chat" if system == "arena" else "/vote chat"


def _largest_photo_id(message: dict) -> str | None:
    """The file_id of a photo message's biggest size (Telegram lists them smallest first)."""
    sizes = message.get("photo") or []
    return (sizes[-1] or {}).get("file_id") if sizes else None


def _announcement_steps(flow: dict, keyboard: dict | None) -> list[tuple[str, dict]]:
    """The Bot API calls that post a draft (an announcement, or the results), in order, as
    (method, keyword arguments) without the chat. A list rather than one call because a
    picture with a long caption, and any album, take two messages -- and a retry after a
    flood wait must be able to send the second without posting the first twice (see
    _post_announcement).

    - text: one message, its formatting carried as entities;
    - one picture: the picture with the text as its caption and `keyboard` under it, or,
      past a bot's caption limit, the picture and then the text with `keyboard`;
    - an album: the pictures, then the text with `keyboard` (an album takes no buttons);
      an album with neither text nor `keyboard` (a broadcast of pictures alone) is just
      the pictures.
    """
    text = flow.get("text") or ""
    entities = flow.get("entities") or None
    photos = list(flow.get("photos") or [])[:ANNOUNCE_MAX_PHOTOS]

    # Formatting only goes along when there is some: plain text is sent exactly as it
    # always was.
    def message(body: str, body_entities) -> tuple[str, dict]:
        kwargs = {"parse_mode": None, "reply_markup": keyboard}
        if body_entities:
            kwargs["entities"] = body_entities
        return ("send_message", {"text": body, **kwargs})

    if not photos:
        return [message(text, entities)]
    if len(photos) == 1:
        if tg_markdown.utf16_len(text) <= CAPTION_LIMIT:
            kwargs = {"photo": photos[0], "caption": text or None, "reply_markup": keyboard}
            if entities:
                kwargs["caption_entities"] = entities
            return [("send_photo", kwargs)]
        return [("send_photo", {"photo": photos[0], "caption": None}), message(text, entities)]
    album = [{"type": "photo", "media": file_id} for file_id in photos]
    if not text and keyboard is None:
        return [("send_media_group", {"media": album})]
    if not text:
        text, entities = _ANNOUNCE_ALBUM_TEXT.get(flow.get("system") or "vote", "🗳 Голосуем!"), None
    return [("send_media_group", {"media": album}), message(text, entities)]


def _announce_keyboard(button: dict) -> dict:
    return {"inline_keyboard": [[button]]}


def _draft_content(message: dict) -> tuple[str, list[dict], str | None]:
    """(text, entities, picture file_id) of a draft reply: the text or the caption with
    the sender's formatting and typed Markdown (tg_markdown), and the photo if there is
    one."""
    if message.get("text"):
        text, entities = tg_markdown.prepare(message.get("text"), message.get("entities"))
    else:
        text, entities = tg_markdown.prepare(message.get("caption"), message.get("caption_entities"))
    return text, entities, _largest_photo_id(message)


def _has_other_media(message: dict) -> bool:
    return any(message.get(kind) for kind in (
        "document", "video", "animation", "sticker", "audio", "voice", "video_note",
    ))


def _start_album(flow: dict, message: dict, photo: str, caption_taken: bool) -> None:
    """The first picture of an album: the rest join the draft by media_group_id."""
    flow["media_group_id"] = message.get("media_group_id")
    flow["album"] = {message["message_id"]: photo}
    flow["album_caption_taken"] = caption_taken
    flow["offered"] = False


def _add_album_picture(flow: dict, message: dict, log=print) -> None:
    """Another picture of the album the draft started with, and its caption if the album's
    first picture had none. One that comes after the preview was drawn is left out: the
    preview is the promise of what gets posted."""
    photo = _largest_photo_id(message)
    if photo is None:
        return
    if flow.get("offered"):
        log("[bot_listener] a picture came after the draft's preview; left out")
        return
    flow.setdefault("album", {})[message["message_id"]] = photo
    if not flow.get("album_caption_taken") and (message.get("caption") or "").strip():
        flow["text"], flow["entities"], _ = _draft_content(message)
        flow["album_caption_taken"] = True


def _finish_album(flow: dict) -> None:
    """The album is in: its pictures, in the order they were sent, become the draft's."""
    flow["offered"] = True
    album = flow.pop("album", None)
    if album:
        flow["photos"] = [album[key] for key in sorted(album)][:ANNOUNCE_MAX_PHOTOS]


def _wait_for_album(flow_id: str, flow: dict, flows: dict[str, dict], offer,
                    background_tasks: set | None, log=print) -> None:
    """Calls `offer()` once the album's other pictures have had time to arrive -- in a
    background task, so the update loop goes on reading them meanwhile."""
    async def settle() -> None:
        await asyncio.sleep(ANNOUNCE_ALBUM_SETTLE_SECONDS)
        if flows.get(flow_id) is not flow or flow.get("offered"):
            return
        _finish_album(flow)
        try:
            await offer()
        except Exception:  # noqa: BLE001 -- a background task has nobody to raise to
            log(f"[bot_listener] showing the album draft failed:\n{traceback.format_exc()}")

    tasks = background_tasks if background_tasks is not None else _ANNOUNCE_TASKS
    task = asyncio.create_task(settle())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _post_announcement(api: TelegramBotAPI, chat_id, steps, done: int = 0,
                             on_step=None) -> None:
    """Runs `steps` (see _announcement_steps) into one chat, from step `done` on.
    `on_step(n)` hears how many have gone out, so a caller that retries after a flood
    wait can resume after the album instead of posting it again."""
    for index in range(done, len(steps)):
        method, kwargs = steps[index]
        await getattr(api, method)(chat_id, **kwargs)
        if on_step is not None:
            on_step(index + 1)


async def _start_announcement_draft(
    vote_chat_flows: dict[str, dict] | None,
    reply,
    telethon_client,
    chat_id,
    user: dict,
    entry: str,
    system: str,
    prompt_text: str,
    log=print,
) -> None:
    """Open the force-reply draft an announcement starts as -- for "/vote chat" and for
    "/vote2 chat" alike, tagged with which of them asked.

    One pending draft per (chat, admin), across BOTH systems on purpose: they share the
    prompt convention, so two live drafts would both be waiting on a reply to a message and
    the wrong one could swallow it. Starting a second abandons the first rather than
    accumulating flows nobody will ever answer.
    """
    if vote_chat_flows is None:
        await reply("Не получилось открыть черновик объявления -- попробуй ещё раз.")
        return
    for old_flow_id, old_flow in list(vote_chat_flows.items()):
        if old_flow.get("chat_id") == chat_id and old_flow.get("user_id") == user.get("id"):
            vote_chat_flows.pop(old_flow_id, None)
    prompt = await reply(prompt_text, reply_markup={"force_reply": True, "selective": True})
    if prompt is None:
        return
    vote_chat_flows[uuid.uuid4().hex[:10]] = {
        "chat_id": chat_id,
        "user_id": user.get("id"),
        "entry": entry,
        "system": system,
        # Resolved again (require_admin_in_dm's own lookup isn't exposed) so the consuming
        # side (handle_vote_chat_text_input) can re-check admin status without needing the
        # Telethon client at all -- the same "store what you'll need to re-verify"
        # convention badge_flows/cabinet_flows already follow.
        "admin_chat_id": await _resolve_chat_id(telethon_client, entry, {}, log=log),
        "prompt_message_id": prompt.get("message_id"),
        "created_at": time.monotonic(),
    }


def _arena_status_text(entry: str) -> str:
    """The arena's own status block for its /vote2 menu -- deliberately NOT v1's numbers.
    Two systems reporting one another's progress is how somebody ends up announcing the
    wrong result."""
    tournament = arena.latest_tournament(entry)
    if tournament is None:
        return "Арена ещё не создана. Собери работы: /vote2 собрать (или возьми их из v1: /vote2 импорт)."

    progress = tournament.progress()
    lines = [
        f"Работ: {len(tournament.approved)} допущено из {len(tournament.entries)} · "
        f"{'открыта' if tournament.open else 'закрыта'}",
        f"Проголосовало: {progress['completed']} чел. (в процессе {progress['in_progress']}) · "
        f"сравнений: {progress['judgements']}",
    ]
    rows = tournament.standings()["rows"]
    if progress["judgements"] and rows:
        lines.append("")
        lines.append("Топ по рейтингу:")
        for medal, row in zip(_VOTE_MEDALS, rows[:3]):
            margin = f" ±{round(row['margin'])}" if row["margin"] is not None else ""
            lines.append(
                f"{medal} {_vote_who(row['entry'])} — {round(row['rating'])}{margin} "
                f"({row['played']} дуэлей)"
            )
        # The sizing rule from import/CLAUDE.md: below ~4 judgements per possible pair the
        # top of the table is not separated, and reporting a winner from it would be
        # reporting noise.
        if progress["coverage"] < 4:
            lines.append("")
            lines.append(
                f"Голосов пока мало ({progress['coverage']:.1f} на пару из 4 нужных) -- "
                "верх таблицы ещё может перевернуться."
            )
    elif tournament.approved:
        lines.append("Пока никто не голосовал.")
    else:
        lines.append("Работы ещё не допущены -- /vote2 выбрать.")
    return "\n".join(lines)


def _arena_action_callback_data(action: str, chat_id, user_id) -> str:
    return f"{ARENA_ACTION_CALLBACK_PREFIX}:{action}:{chat_id}:{user_id}"


def _parse_arena_action_callback(data: str) -> tuple[str, int, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 4 or parts[0] != ARENA_ACTION_CALLBACK_PREFIX or parts[1] not in ARENA_ACTIONS:
        return None
    try:
        return parts[1], int(parts[2]), int(parts[3])
    except ValueError:
        return None


async def handle_arena_action_callback(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    callback: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    vote_chat_flows: dict[str, dict] | None = None,
    log=print,
) -> None:
    """The /vote2 menu's buttons, built the same way v1's are: the tap is answered first,
    then a synthetic message goes through handle_arena_command so the admin/DM gate and
    the work itself live in exactly one place."""
    # Nothing below this line exists without the arena modules.
    if await _decline_game_callback(api, callback, log=log, arena=True):
        return
    parsed = _parse_arena_action_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, chat_id, target_user_id = parsed

    clicker = callback.get("from") or {}
    if clicker.get("id") != target_user_id:
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    # Answered before any of the slow work, or the button spins until Telegram times it out.
    await api.answer_callback_query(callback["id"])

    trigger = callback.get("message") or {}
    synthetic_message = {
        "message_id": trigger.get("message_id"),
        "chat": {"id": chat_id, "type": "private"},
        "from": clicker,
        "text": ARENA_ACTIONS[action],
    }
    task = asyncio.create_task(
        handle_arena_command(
            api, telethon_client, cfg, tz, synthetic_message, entry, bot_username,
            background_tasks, log=log, vote_chat_flows=vote_chat_flows,
        )
    )
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def handle_arena_command(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    log=print,
    vote_chat_flows: dict[str, dict] | None = None,
) -> None:
    """/vote2 -- the second voting system, with the same shape as /vote so an admin who
    knows one knows the other:

    - "/vote2 собрать" (DM, admin) scans #итогинедели into the ARENA's own store, with its
      own copy of the photos. It never reads or writes a poll.
    - "/vote2 импорт" (DM, admin) copies the works v1 has ADMITTED into the arena, so a
      week already moderated in v1 doesn't have to be moderated from scratch here. One
      way, on demand, by copy: v1 is not touched. They still arrive unadmitted -- this
      system's moderation is its own.
    - "/vote2 выбрать" (DM, admin) opens the arena's moderation screen: admit works, set
      pairs per voter and the pairing mode, open or close it.
    - "/vote2 chat" (DM, admin) drafts an announcement for the group with the arena's own
      button on it, through the same composer "/vote chat" uses (see
      _start_announcement_draft) -- tagged "arena", so the button leads here and not to v1.
    - "/vote2 итоги" (DM, admin) prints the fitted table.
    - "/vote2 очистить" (DM, admin) deletes the arena and nothing else.
    - bare "/vote2" opens the duels for everyone, and is the status/control panel for an
      administrator. A voter who is not one gets a single button and no panel: every other
      button here is an administrator's, and one they cannot use is one that only lies.
    """
    # Nothing below this line exists without the arena modules.
    if await _decline_game_command(api, message, log=log, arena=True):
        return
    chat = message["chat"]
    chat_id = chat["id"]
    is_private = chat.get("type") == "private"
    user = message.get("from") or {}

    async def reply(text: str, reply_markup=None):
        try:
            return await api.send_message(
                chat_id, text, reply_to_message_id=message["message_id"],
                parse_mode=None, reply_markup=reply_markup,
            )
        except Exception as e:
            log(f"[arena] failed to send the reply: {e}")
            return None

    page_url = _arena_page_url(cfg)
    if not page_url:
        await reply("Арена не настроена: не задан WEBAPP_PUBLIC_URL.")
        return
    if not entry:
        await reply("Не настроен основной чат (LISTENER_ALLOWED_CHATS).")
        return

    argument = stats.strip_command_bot_mention(message.get("text") or "", bot_username)
    for spelling in ARENA_COMMANDS:
        if argument.lower().startswith(spelling):
            argument = argument[len(spelling):]
            break
    normalized = argument.strip().lower()
    wants_collect = normalized in ARENA_COLLECT_WORDS
    wants_moderate = normalized in ARENA_MODERATE_WORDS
    wants_import = normalized in ARENA_IMPORT_WORDS
    wants_results = normalized in ARENA_RESULTS_WORDS
    wants_clear = normalized in ARENA_CLEAR_WORDS
    wants_chat = normalized in ARENA_CHAT_WORDS

    async def require_admin_in_dm(denial: str) -> bool:
        if not is_private:
            url = f"https://t.me/{bot_username}" if bot_username else None
            await reply(
                "Это только в личке с ботом.",
                reply_markup=({"inline_keyboard": [[{"text": "Открыть в личке", "url": url}]]} if url else None),
            )
            return False
        admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
        if admin_chat_id is None or not await _can_manage_chat(api, admin_chat_id, user, entry):
            await reply(denial)
            return False
        return True

    tournament_id = _current_vote_poll_id(tz)  # same ISO-week key, its own file

    if wants_collect:
        if not await require_admin_in_dm("Собирать работы могут только администраторы."):
            return
        lock_key = ("arena", entry)
        if lock_key in _VOTE_COLLECTIONS_IN_PROGRESS:
            await reply(
                "Уже собираю -- подожди, пожалуйста. Второй запуск только замедлит первый: "
                "он полез бы качать те же фотографии заново."
            )
            return

        status = await reply(
            "Собираю работы с #итогинедели за эту неделю (с понедельника) в арену. "
            "Это может занять несколько минут -- буду показывать прогресс здесь."
        )
        existing = arena.load_tournament(entry, tournament_id)
        known = {e.entry_id for e in existing.entries} if existing else set()
        _VOTE_COLLECTIONS_IN_PROGRESS.add(lock_key)
        try:
            new_entries = await voting.collect_entries(
                client=telethon_client,
                chat_ref=entry,
                tz=tz,
                # The arena's OWN media directory: v1's photos stay v1's, and clearing
                # either system cannot delete the other's pictures.
                media_dir=arena.media_path(entry, tournament_id),
                skip_entry_ids=known,
                progress=_vote_progress_reporter(
                    api, chat_id, (status or {}).get("message_id"), log=log,
                ),
                log=log,
            )
        except Exception:
            log(f"[arena] collecting failed:\n{traceback.format_exc()}")
            await reply("Не получилось собрать работы -- смотри логи.")
            return
        finally:
            _VOTE_COLLECTIONS_IN_PROGRESS.discard(lock_key)

        all_entries = (existing.entries if existing else []) + new_entries
        tournament = arena.build_tournament(entry, tournament_id, all_entries, existing=existing)
        arena.save_tournament(tournament)
        arena.invalidate_standings(tournament_id)
        if not all_entries:
            await reply("Постов с #итогинедели не нашлось. Можно взять работы из v1: /vote2 импорт")
            return
        await reply(
            f"Новых работ: {len(new_entries)} (всего {len(all_entries)}). "
            "Открой модерацию и отметь, что допустить.",
            reply_markup={"inline_keyboard": [[
                {"text": "🛠 Модерация арены", "web_app": {"url": f"{page_url}?mode=admin"}}
            ]]},
        )
        return

    if wants_import:
        if not await require_admin_in_dm("Импортировать работы могут только администраторы."):
            return
        poll = voting.latest_poll(entry)
        if poll is None or not poll.approved:
            await reply("В v1 нет допущенных работ -- импортировать нечего.")
            return
        tournament = arena.load_tournament(entry, tournament_id) or arena.Tournament(
            tournament_id=tournament_id, entry=entry,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        added = arena.import_entries_from_poll(tournament, poll)
        arena.save_tournament(tournament)
        arena.invalidate_standings(tournament_id)
        log(f"[arena] imported {added} work(s) from poll {poll.poll_id}")
        await reply(
            (f"Взял из v1: {added} работ (всего в арене {len(tournament.entries)}). "
             "Голосование v1 не изменилось. Работы пока НЕ допущены -- отметь их в модерации."
             if added else
             "Все работы из v1 уже в арене -- ничего не добавилось."),
            reply_markup={"inline_keyboard": [[
                {"text": "🛠 Модерация арены", "web_app": {"url": f"{page_url}?mode=admin"}}
            ]]},
        )
        return

    if wants_moderate:
        if not await require_admin_in_dm("Модерировать арену могут только администраторы."):
            return
        await reply(
            "Модерация арены: отметь работы, задай число пар на голосующего и режим подбора.",
            reply_markup={"inline_keyboard": [[
                {"text": "🛠 Модерация арены", "web_app": {"url": f"{page_url}?mode=admin"}}
            ]]},
        )
        return

    if wants_results:
        if not await require_admin_in_dm("Смотреть итоги арены могут только администраторы."):
            return
        tournament = arena.latest_tournament(entry)
        if tournament is None:
            await reply("Арена ещё не создана.")
            return
        rows = tournament.standings()["rows"]
        if not rows:
            await reply("В арене пока нет допущенных работ.")
            return
        lines = ["Рейтинг арены (Bradley-Terry, 1500 — середина поля):"]
        for place, row in enumerate(rows, start=1):
            margin = f" ±{round(row['margin'])}" if row["margin"] is not None else ""
            lines.append(
                f"{place}. {_vote_who(row['entry'])} — {round(row['rating'])}{margin} "
                f"({row['played']} дуэлей, {row['score']:g} очк.)"
            )
        progress = tournament.progress()
        lines.append("")
        lines.append(
            f"Сравнений: {progress['judgements']} · покрытие {progress['coverage']:.1f} на пару"
        )
        if len(rows) > 1 and not arena_core.is_separated(rows[0], rows[1]):
            # Saying so is the whole point of carrying a margin around: two overlapping
            # error bars are not a first and a second place, whatever the order shows.
            lines.append("Первое и второе место статистически не разделены -- нужно больше голосов.")
        await reply("\n".join(lines))
        return

    if wants_chat:
        if not await require_admin_in_dm("Готовить объявление могут только администраторы."):
            return
        await _start_announcement_draft(
            vote_chat_flows, reply, telethon_client, chat_id, user, entry, "arena",
            "Какой текст написать в объявлении об арене? "
            "Ответь на это сообщение текстом -- можно с картинкой или альбомом. Ссылки и "
            "форматирование сохранятся, Markdown тоже работает: [текст](ссылка), **жирный**, "
            "__курсив__. Перед отправкой покажу, как это будет выглядеть.",
            log=log,
        )
        return

    if wants_clear:
        if not await require_admin_in_dm("Очищать арену могут только администраторы."):
            return
        # Every tournament, not just the newest. Clearing only latest_tournament made a
        # second tap eat the week before the one the admin meant to clear.
        cleared = arena.archive_all_tournaments(entry)
        await reply(
            f"Арена очищена полностью: снято с показа турниров — {cleared}. "
            "Сами турниры со статистикой и фото убраны в архив, а не удалены. "
            "Голосование v1 не тронуто."
            if cleared else "Арена уже пуста."
        )
        return

    # Bare "/vote2": the duels for everyone, plus a control panel for an administrator.
    if is_private:
        admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
        is_manager = admin_chat_id is not None and await _can_manage_chat(api, admin_chat_id, user, entry)
        if is_manager:
            admin_user_id = user.get("id")
            # Status and buttons, and no list of the commands the buttons already are:
            # every line of it was a slower way to press the button underneath it.
            await reply(
                f"{_arena_status_text(entry)}\n\n"
                "Это отдельная система: v1 (/vote) работает как работал.",
                reply_markup={"inline_keyboard": [
                    [
                        {"text": ARENA_OPEN_BUTTON_TEXT, "web_app": {"url": page_url}},
                        {"text": "🛠 Модерация", "web_app": {"url": f"{page_url}?mode=admin"}},
                    ],
                    [
                        {"text": "🔄 Собрать", "callback_data": _arena_action_callback_data("collect", chat_id, admin_user_id)},
                        {"text": "⬇️ Взять из v1", "callback_data": _arena_action_callback_data("import", chat_id, admin_user_id)},
                    ],
                    [
                        {"text": "📣 Объявление", "callback_data": _arena_action_callback_data("chat", chat_id, admin_user_id)},
                        {"text": "📊 Рейтинг", "callback_data": _arena_action_callback_data("results", chat_id, admin_user_id)},
                    ],
                    [
                        {"text": "🗑 Очистить", "callback_data": _arena_action_callback_data("clear", chat_id, admin_user_id)},
                    ],
                ]},
            )
        else:
            # Everything else on the panel above is an administrator's, and each one is
            # refused twice over (the callback is bound to one user id, and the command it
            # replays re-checks admin status). So a voter is shown none of them rather than
            # buttons that exist only to say no.
            await reply(
                "Арена: сравни работы попарно.",
                reply_markup={"inline_keyboard": [[{"text": ARENA_OPEN_BUTTON_TEXT, "web_app": {"url": page_url}}]]},
            )
        return

    # In a group a web_app button is not allowed, so the same deep link v1 uses.
    url = _arena_group_button_url(cfg, bot_username)
    await reply(
        "Арена открывается в личке с ботом:",
        reply_markup=({"inline_keyboard": [[{"text": ARENA_OPEN_BUTTON_TEXT, "url": url}]]} if url else None),
    )


def _nominations_page_url(cfg) -> str | None:
    return f"{cfg.webapp_public_url}{nominations_web.ROUTE_PREFIX}" if cfg.webapp_public_url else None


def _nominations_group_button_url(bot_username: str | None) -> str | None:
    """The deep link a group /vote3 leaves behind -- a web_app button is private-chat
    only. No Direct Link Mini App branch, for the arena's reason: the short name in
    BotFather points at v1's page."""
    return f"https://t.me/{bot_username}?start=vote3" if bot_username else None


def _nominations_status_text(contest) -> str:
    """v3's own status block for its /vote3 panel -- never v1's numbers, so the two votes
    cannot be mistaken for one another in the DM."""
    if contest is None:
        return (
            "Номинации (v3, тестовая версия)\n\n"
            "Работы берутся из основного голосования, а там пока ничего не собрано. "
            "Собери их через /vote -- они появятся здесь сами."
        )
    lines = [
        "Номинации (v3, тестовая версия)",
        "Работы берутся из /vote автоматически.",
        f"Работ: {len(contest.entries)} · номинаций: {len(contest.nominations)} · "
        f"{'голосование открыто' if contest.open else 'голосование закрыто'}",
    ]
    if contest.nominations:
        lines.append("")
        for nomination in contest.nominations:
            lines.append(
                f"• {nomination.name} — работ {len(contest.members(nomination))}, "
                f"проголосовало {contest.voter_count(nomination)}"
            )
    else:
        lines.append("Номинаций пока нет -- добавь их в настройке.")
    return "\n".join(lines)


def _nominations_action_callback_data(action: str, chat_id, user_id) -> str:
    return f"{NOMINATIONS_ACTION_CALLBACK_PREFIX}:{action}:{chat_id}:{user_id}"


def _parse_nominations_action_callback(data: str) -> tuple[str, int, int] | None:
    parts = (data or "").split(":")
    if (len(parts) != 4 or parts[0] != NOMINATIONS_ACTION_CALLBACK_PREFIX
            or parts[1] not in NOMINATIONS_ACTIONS):
        return None
    try:
        return parts[1], int(parts[2]), int(parts[3])
    except ValueError:
        return None


async def handle_nominations_action_callback(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    callback: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    log=print,
) -> None:
    """The /vote3 panel's buttons, built the way v1's and the arena's are: the tap is
    answered first, then a synthetic message goes through handle_nominations_command so
    the admin/DM gate and the work live in exactly one place."""
    if not nominations_available():
        log("[bot_listener] refused a /vote3 button: the nominations modules never loaded:\n"
            + (NOMINATIONS_IMPORT_ERROR or ""))
        await api.answer_callback_query(callback["id"], text=NOMINATIONS_UNAVAILABLE_NOTICE)
        return
    parsed = _parse_nominations_action_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, chat_id, target_user_id = parsed

    clicker = callback.get("from") or {}
    if clicker.get("id") != target_user_id:
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    # Answered before any of the slow work, or the button spins until Telegram gives up.
    await api.answer_callback_query(callback["id"])

    trigger = callback.get("message") or {}
    synthetic_message = {
        "message_id": trigger.get("message_id"),
        "chat": {"id": chat_id, "type": "private"},
        "from": clicker,
        "text": NOMINATIONS_ACTIONS[action],
    }
    task = asyncio.create_task(
        handle_nominations_command(
            api, telethon_client, cfg, tz, synthetic_message, entry, bot_username,
            background_tasks, log=log,
        )
    )
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def handle_nominations_command(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    log=print,
) -> None:
    """/vote3 -- vote v3, the nominations test. The same shape as /vote and /vote2 so an
    administrator who knows those knows this one:

    - The works are the ones /vote COLLECTED -- there is no second collection. The pool
      follows /vote by itself every time an administrator opens the panel or the editing
      view (nominations.sync_from_v1); "/vote3 обновить" (also "импорт"/"собрать", DM,
      admin) does the same on demand and says what changed. Read-only on v1's side.
    - "/vote3 выбрать" (DM, admin) opens the editing view: add nominations, name them, and
      pick which pool works play in each.
    - "/vote3 итоги" (DM, admin) prints every nomination's standings.
    - "/vote3 очистить" (DM, admin) asks, then archives the contest and deletes v3's photos.
    - bare "/vote3" opens the tabs for everyone, and is the control panel for an
      administrator -- which is what the /admin panel's button opens.

    Nothing here writes a poll; the sync only reads them.
    """
    chat = message["chat"]
    chat_id = chat["id"]
    is_private = chat.get("type") == "private"
    user = message.get("from") or {}

    async def reply(text: str, reply_markup=None):
        try:
            return await api.send_message(
                chat_id, text, reply_to_message_id=message["message_id"],
                parse_mode=None, reply_markup=reply_markup,
            )
        except Exception as e:
            log(f"[nominations] failed to send the reply: {e}")
            return None

    if not nominations_available():
        log("[bot_listener] refused /vote3: the nominations modules never loaded:\n"
            + (NOMINATIONS_IMPORT_ERROR or ""))
        await reply(NOMINATIONS_UNAVAILABLE_NOTICE)
        return
    page_url = _nominations_page_url(cfg)
    if not page_url:
        await reply("Номинации не настроены: не задан WEBAPP_PUBLIC_URL.")
        return
    if not entry:
        await reply("Не настроен основной чат (LISTENER_ALLOWED_CHATS).")
        return

    argument = stats.strip_command_bot_mention(message.get("text") or "", bot_username)
    for spelling in NOMINATIONS_COMMANDS:
        if argument.lower().startswith(spelling):
            argument = argument[len(spelling):]
            break
    normalized = " ".join(argument.lower().split())
    wants_collect = normalized in NOMINATIONS_COLLECT_WORDS
    wants_import = normalized in NOMINATIONS_IMPORT_WORDS
    wants_moderate = normalized in NOMINATIONS_MODERATE_WORDS
    wants_results = normalized in NOMINATIONS_RESULTS_WORDS
    confirms_clear = normalized in NOMINATIONS_CLEAR_CONFIRM_WORDS
    wants_clear = confirms_clear or normalized in NOMINATIONS_CLEAR_WORDS

    async def require_admin_in_dm(denial: str) -> bool:
        if not is_private:
            url = f"https://t.me/{bot_username}" if bot_username else None
            await reply(
                "Это только в личке с ботом.",
                reply_markup=({"inline_keyboard": [[{"text": "Открыть в личке", "url": url}]]} if url else None),
            )
            return False
        admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
        if admin_chat_id is None or not await _can_manage_chat(api, admin_chat_id, user, entry):
            await reply(denial)
            return False
        return True

    settings_markup = {"inline_keyboard": [[
        {"text": "🛠 Настроить номинации", "web_app": {"url": f"{page_url}?mode=admin"}}
    ]]}

    if wants_import or wants_collect:
        if not await require_admin_in_dm("Обновлять работы могут только администраторы."):
            return
        contest, added, _ = await asyncio.to_thread(nominations.sync_from_v1, entry)
        total = len(contest.entries) if contest else 0
        log(f"[nominations] synced from /vote: {added} new, {total} in the pool")
        if not total:
            await reply(
                "В основном голосовании пока нет собранных работ. Собери их там -- "
                "/vote собрать -- и они появятся здесь сами."
            )
            return
        await reply(
            (f"Работы взяты из основного голосования: новых {added}, всего {total}. "
             if added else f"Работы и так совпадают с основным голосованием (всего {total}). ")
            + "Голосование /vote не изменилось.",
            reply_markup=settings_markup,
        )
        return

    if wants_moderate:
        if not await require_admin_in_dm("Настраивать номинации могут только администраторы."):
            return
        await reply(
            "Настройка номинаций: «＋ Номинация» добавляет вкладку, а касание работы "
            "добавляет её в открытую номинацию или убирает из неё.",
            reply_markup=settings_markup,
        )
        return

    if wants_results:
        if not await require_admin_in_dm("Смотреть итоги могут только администраторы."):
            return
        contest = await asyncio.to_thread(nominations.load_contest, entry)
        await reply(nominations.results_text(contest) if contest else "Номинации ещё не созданы.")
        return

    if wants_clear:
        if not await require_admin_in_dm("Очищать номинации могут только администраторы."):
            return
        if not confirms_clear:
            await reply(
                "Точно очистить номинации? Все номинации и голоса в них уйдут из показа "
                "(сам файл с голосами останется в архиве). Работы вернутся сами -- они "
                "берутся из /vote. Основное голосование не тронется.",
                reply_markup={"inline_keyboard": [[{
                    "text": "🗑 Да, очистить",
                    "callback_data": _nominations_action_callback_data("clearyes", chat_id, user.get("id")),
                }]]},
            )
            return
        cleared = await asyncio.to_thread(nominations.archive_contest, entry)
        log(f"[nominations] {user.get('username') or user.get('id')} cleared the contest ({cleared})")
        await reply(
            "Номинации очищены и убраны в архив вместе с фото. Основное голосование не тронуто."
            if cleared else "Номинаций и так нет."
        )
        return

    # Bare "/vote3": the tabs for everyone, plus the control panel for an administrator.
    if is_private:
        admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
        is_manager = admin_chat_id is not None and await _can_manage_chat(api, admin_chat_id, user, entry)
        if is_manager:
            admin_user_id = user.get("id")
            # Synced first, so the numbers below are the pool the editing view will show.
            try:
                contest, _, _ = await asyncio.to_thread(nominations.sync_from_v1, entry)
            except nominations.ContestError as e:
                log(f"[nominations] could not sync from /vote: {e.message}")
                contest = await asyncio.to_thread(nominations.load_contest, entry)
            await reply(
                _nominations_status_text(contest),
                reply_markup={"inline_keyboard": [
                    [
                        {"text": NOMINATIONS_OPEN_BUTTON_TEXT, "web_app": {"url": page_url}},
                        {"text": "🛠 Настроить", "web_app": {"url": f"{page_url}?mode=admin"}},
                    ],
                    [
                        {"text": "📊 Итоги", "callback_data": _nominations_action_callback_data("results", chat_id, admin_user_id)},
                        {"text": "🗑 Очистить", "callback_data": _nominations_action_callback_data("clear", chat_id, admin_user_id)},
                    ],
                ]},
            )
        else:
            # A voter is shown none of the administrator's buttons -- each of them would
            # only ever answer "не для тебя" (the arena's rule).
            await reply(
                "Голосование по номинациям:",
                reply_markup={"inline_keyboard": [[{"text": NOMINATIONS_OPEN_BUTTON_TEXT, "web_app": {"url": page_url}}]]},
            )
        return

    url = _nominations_group_button_url(bot_username)
    await reply(
        "Голосование по номинациям открывается в личке с ботом:",
        reply_markup=({"inline_keyboard": [[{"text": NOMINATIONS_OPEN_BUTTON_TEXT, "url": url}]]} if url else None),
    )


async def _add_curator_button(entry, user_id, keyboard):
    if not hall_available() or not entry:
        return
    button = await asyncio.to_thread(curator.button, entry, user_id)
    if button:
        keyboard.setdefault('inline_keyboard', []).insert(0, [button])


# curator.RATE_CALLBACK_PREFIX, spelled out: the router must not need curator to route
# around it when it failed to load. Pinned against the real value by a test.
CURATOR_RATE_CALLBACK_PREFIX = 'crate'
CURATOR_RECEIPT_TEXT = 'Работа принята.'


CURATOR_RATE_THANKS = 'Спасибо, ваш голос учтён.'
CURATOR_RATE_ALREADY = 'Ваш голос уже учтён.'


async def handle_curator_rate_callback(api, callback: dict, entry: str | None, log=print, *,
                                       telethon_client=None, cfg=None, known_chat_ids=None) -> None:
    """A medal from the buttons under «Работа принята.» in the chat. Only a member of Папка
    художников for at least a day may give one -- the weekly vote's rule (_vote_verdict).
    Counted by the rating card's rules (curator.rate_from_chat: once, never changed, not
    one's own work). The rater alone sees a popup -- thanks, that their vote is already in,
    or why it cannot be taken -- and never which medal; nothing goes to the chat but the
    message's «Оценили: N чел.»."""
    async def answer(text=None):
        try:
            # A dialog with «OK», not a toast that slips away unread.
            await api.answer_callback_query(callback.get('id'), text=text, show_alert=bool(text))
        except Exception as e:
            log(f'[bot_listener] failed to answer a chat rating: {e}')

    parts = (callback.get('data') or '').split(':')
    if not entry or not hall_available() or len(parts) != 3 or not parts[2].isdigit() \
            or not re.fullmatch(r'-?\d{1,20}', parts[1]):
        await answer()
        return
    member_chat = getattr(cfg, 'vote_member_chat', None) or entry
    verdict = await _vote_verdict(api, telethon_client, member_chat, callback.get('from') or {},
                                  known_chat_ids if known_chat_ids is not None else {}, log=log)
    if not verdict.can_vote:
        await answer(verdict.message())
        return
    try:
        state, count = await asyncio.to_thread(
            curator.rate_from_chat, entry, (callback.get('from') or {}).get('id'), parts[1], int(parts[2]))
    except (PermissionError, ValueError):
        await answer()        # one's own work, a work gone, a made-up medal: nothing to say
        return
    except Exception:
        log(f'[bot_listener] a chat rating failed:\n{traceback.format_exc()}')
        await answer()
        return
    await answer(CURATOR_RATE_THANKS if state == 'recorded' else CURATOR_RATE_ALREADY)
    message = callback.get('message') or {}
    if state != 'recorded' or not message.get('message_id'):
        return
    try:
        await api.edit_message_text(message['chat']['id'], message['message_id'],
                                    f'{CURATOR_RECEIPT_TEXT}\nОценили: {count} чел.',
                                    reply_markup=message.get('reply_markup'))
    except Exception as e:
        log(f'[bot_listener] could not update the rating count: {e}')


async def handle_curator_command(api, cfg, message, entry, bot_username=None, log=print, *, target=None):
    chat = message.get('chat') or {}
    url = _hall_page_url(cfg)
    if not entry or not url:
        await api.send_message(chat.get('id'), 'Оценивание работ пока недоступно.')
        return
    if target is not None:
        try:
            work_id = curator.token_work_id(entry, target)
        except ValueError as exc:
            await api.send_message(chat.get('id'), str(exc), parse_mode=None)
            return
        # Upgrade a valid legacy payload before handing it to Hall, which may use
        # another spelling of this same normalized store identity.
        target = curator.work_token(entry, work_id)
        if chat.get('type') == 'private':
            # Preserve the target through Telegram authentication. The queue endpoint
            # rechecks permission and chat ownership; the link itself grants nothing.
            await api.send_message(chat['id'], 'Открой работу для оценки.', reply_markup={
                'inline_keyboard': [[{'text':'Оценить работу', 'web_app':{'url':url+'#/curator/'+target}}]]})
            return
    if chat.get('type') != 'private':
        await api.send_message(chat['id'], 'Оценка работ — в личном кабинете бота.', reply_markup={
            'inline_keyboard': [[{'text':'Открыть кабинет', 'url':f'https://t.me/{bot_username}?start=curator'}]]})
        return
    button = await asyncio.to_thread(curator.button, entry, (message.get('from') or {}).get('id'))
    if not button:
        await api.send_message(chat['id'], 'Откройте оценивание через Telegram.', reply_markup={
            'inline_keyboard': [[{'text':'🎖 Оценки работ', 'web_app':{'url':url+'#/rated'}}]]})
        return
    await api.send_message(chat['id'], '🎖 Выбери медаль и подтверди оценку — следующая работа откроется сразу.',
        reply_markup={'inline_keyboard': [[{'text':button['text'],'web_app':{'url':url+'#/curator'}}],
                                        [{'text':'Оценки работ','web_app':{'url':url+'#/rated'}}]]})


def _hall_page_url(cfg) -> str | None:
    if not cfg.webapp_public_url or hall_web is None:
        return None
    return f"{cfg.webapp_public_url}{hall_web.ROUTE_PREFIX}"


def _record_vote_in_hall(poll, standings: list, log=print) -> None:
    """Writes a just-closed vote into the Hall of Fame. Synchronous disk and image work
    (photo copies, thumbnails), so callers run it in a worker thread; and best-effort,
    because the vote itself is already closed and saved -- a hall that failed to record
    must not cost the administrator their results draft. "/hall импорт" picks up any
    week this missed, from the results record written beside it."""
    if hall_of_fame is None or not standings:
        return
    try:
        contest = hall_of_fame.record_poll(poll, standings)
        log(f"[bot_listener] recorded poll {poll.poll_id} in the Hall of Fame ({len(contest.works)} works)")
    except Exception:
        log(f"[bot_listener] could not record poll {poll.poll_id} in the Hall of Fame:\n{traceback.format_exc()}")


async def _restore_hall_photos(telethon_client, entry: str, log=print) -> tuple[int, int]:
    """Fetches back from the chat every Hall of Fame photo that is missing on disk, and
    returns (works that have pictures again, works whose post is gone).

    The posts are the originals: a week whose photos were deleted -- by a clear before
    clears kept them, or a disk that was lost -- still has every picture in the chat, and
    each work in the hall knows the message it was posted as. Sequential on purpose: a
    burst of downloads is what makes Telegram throttle the session the bot also reads
    the chat with."""
    if telethon_client is None or hall_of_fame is None:
        return 0, 0
    missing = await asyncio.to_thread(hall_of_fame.works_missing_photos, entry)
    curator_missing = await asyncio.to_thread(curator.missing_media, entry)
    if not missing and not curator_missing:
        return 0, 0
    try:
        entity = await asyncio.wait_for(resolve_chat(telethon_client, entry), timeout=CHAT_RESOLVE_TIMEOUT_SECONDS)
    except Exception as e:
        log(f"[bot_listener] could not open the chat to restore hall photos: {e}")
        return 0, 0
    restored = gone = 0
    for contest_id, entry_id, message_id in missing:
        try:
            names = await voting.download_post_photos(
                telethon_client, entity, message_id, hall_of_fame.media_dir(entry, contest_id), log=log,
            )
        except Exception as e:
            log(f"[bot_listener] could not fetch post {message_id} for the hall: {e}")
            continue
        if not names:
            gone += 1
            continue
        if await asyncio.to_thread(hall_of_fame.attach_photos, entry, contest_id, entry_id, names):
            restored += 1
    for message_id in curator_missing:
        try:
            message = await telethon_client.get_messages(entity, ids=message_id)
            if not message:
                gone += 1
                continue
            await curator_ingest.import_post(telethon_client, entity, entry, message, log)
            restored += 1
        except Exception as exc:
            log(f'[curator] could not restore post {message_id}: {exc}')
    log(f"[bot_listener] hall photos: {restored} work(s) restored from the chat, {gone} post(s) gone")
    return restored, gone


def _hall_contest_label(contest) -> str:
    """"2026-W40 · Итоги недели · 🥇 Аня" -- one contest, as a button names it."""
    winner = contest.winner()
    parts = [contest.week() or contest.contest_id, contest.label()]
    if winner is not None:
        parts.append(f"🥇 {winner.author_name}")
    return " · ".join(parts)


async def _relabel_hall_contest(entry: str, contest_id: str, theme_text: str, url: str | None, log=print) -> str:
    """Applies "#хэштег [значок] [название]" to a recorded contest -- in the Hall of Fame,
    in the results record it would be imported from again, and as a remembered theme so
    the next collect offers it -- and says what it did, in one sentence for the reply."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", contest_id or ""):
        return "Не понял, какой это конкурс — открой /hall конкурсы."
    parsed = voting.parse_theme_text(theme_text) if (theme_text or "").startswith("#") else None
    if parsed is None:
        return ("Нужен хэштег с # в начале: «#МассПокрас», можно со значком и названием — "
                "«#МассПокрас 🎨 МассПокрас». «#итогинедели» вернёт обычные итоги недели.")
    tag, title, badge = parsed
    if not voting.is_weekly_hashtag(tag) and not title:
        # The tag as it was typed reads better than the lower-cased one: "МассПокрас".
        title = theme_text.split()[0].lstrip("#")

    def apply():
        contest = hall_of_fame.relabel_contest(entry, contest_id, tag, title, badge)
        if contest is None:
            return None
        voting.relabel_results(entry, contest_id, tag, contest.title, contest.badge)
        if not contest.is_weekly:
            voting.remember_theme(entry, tag, contest.title, contest.badge or None)
        return contest

    contest = await asyncio.to_thread(apply)
    if contest is None:
        return f"Конкурса {contest_id} на Доске почёта нет — открой /hall конкурсы."
    log(f"[bot_listener] hall contest {contest_id} is now {contest.hashtag} «{contest.label()}»")
    what = "итоги недели" if contest.is_weekly else f"«{contest.label()}» ({contest.hashtag}), значок победителя {contest.winner_badge()}"
    return f"Готово: {contest.week() or contest_id} теперь {what}." + (f"\n{url}#/contest/{contest_id}" if url else "")


def _hall_theme_callback_data(contest_id: str, user_id) -> str:
    return f"{HALL_THEME_CALLBACK_PREFIX}:{contest_id}:{user_id}"


async def handle_hall_theme_callback(api: TelegramBotAPI, callback: dict, entry: str | None, log=print) -> None:
    """A tap on one contest of "/hall конкурсы": asks for its hashtag and title. The
    administrator check comes with the reply, which is what changes anything."""
    parts = (callback.get("data") or "").split(":")
    if (len(parts) != 3 or parts[0] != HALL_THEME_CALLBACK_PREFIX
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[1]) or not parts[2].lstrip("-").isdigit()):
        await api.answer_callback_query(callback["id"])
        return
    contest_id, target_user_id = parts[1], int(parts[2])
    clicker = callback.get("from") or {}
    if clicker.get("id") != target_user_id:
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    await api.answer_callback_query(callback["id"])
    hall = await asyncio.to_thread(hall_of_fame.snapshot, entry or "")
    contest = hall.by_id.get(contest_id)
    now = f"Сейчас: {_hall_contest_label(contest)}" if contest else ""
    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id") or target_user_id
    try:
        await api.send_message(
            chat_id,
            f"{HALL_THEME_PROMPT}\nМожно со значком победителя и названием: «#МассПокрас 🎨 МассПокрас». "
            f"«#итогинедели» — обычные итоги недели.\n\n{now}\nКод конкурса: {contest_id}",
            parse_mode=None,
            reply_markup={"force_reply": True, "selective": True},
        )
    except Exception as e:
        log(f"[bot_listener] could not ask for a hall contest's hashtag: {e}")


async def handle_hall_theme_reply(api: TelegramBotAPI, telethon_client, cfg, message: dict,
                                  entry: str | None, log=print) -> bool:
    """A DM reply to HALL_THEME_PROMPT: the hashtag and title for the contest its code
    names. Returns True once the message was such a reply. Re-checks the administrator."""
    chat = message.get("chat") or {}
    replied = message.get("reply_to_message") or {}
    prompt = str(replied.get("text") or "")
    if (chat.get("type") != "private" or not (replied.get("from") or {}).get("is_bot")
            or not prompt.startswith(HALL_THEME_PROMPT)):
        return False

    async def answer(text: str) -> None:
        try:
            await api.send_message(chat["id"], text, reply_to_message_id=message.get("message_id"), parse_mode=None)
        except Exception as e:
            log(f"[bot_listener] could not answer a hall contest's hashtag: {e}")

    code = HALL_THEME_CODE.search(prompt)
    if code is None or hall_of_fame is None or not entry:
        await answer("Не понял, какой это конкурс — открой /hall конкурсы заново.")
        return True
    user = message.get("from") or {}
    admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
    if admin_chat_id is None or not await _can_manage_chat(api, admin_chat_id, user, entry):
        await answer("Менять конкурсы на Доске почёта могут только администраторы.")
        return True
    await answer(await _relabel_hall_contest(
        entry, code.group(1), " ".join(str(message.get("text") or "").split()), _hall_page_url(cfg), log=log,
    ))
    return True


def _hall_action_callback_data(action: str, user_id) -> str:
    return f"{HALL_ACTION_CALLBACK_PREFIX}:{action}:{user_id}"


def _parse_hall_action_callback(data: str) -> tuple[str, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != HALL_ACTION_CALLBACK_PREFIX or parts[1] not in HALL_ACTIONS:
        return None
    try:
        return parts[1], int(parts[2])
    except ValueError:
        return None


async def handle_hall_command(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    message: dict,
    entry: str | None,
    bot_username: str | None,
    log=print,
) -> None:
    """"/hall": the link to the Hall of Fame -- a plain url, so it opens from a group as
    well as from the DM, and in any browser. In the DM it is also a Mini App button, and
    an administrator gets "📥 Перенести историю" ("/hall импорт"), which records every
    announced week the hall does not have yet."""
    chat = message["chat"]
    chat_id = chat["id"]
    is_private = chat.get("type") == "private"
    user = message.get("from") or {}

    async def reply(text: str, reply_markup=None):
        try:
            return await api.send_message(
                chat_id, text, reply_to_message_id=message.get("message_id"),
                parse_mode=None, reply_markup=reply_markup,
            )
        except Exception as e:
            log(f"[bot_listener] failed to send the hall reply: {e}")
            return None

    if not hall_available():
        await reply("Доска почёта сейчас недоступна — чиню. Голосование (/vote) работает как обычно.")
        return
    url = _hall_page_url(cfg)
    if not url:
        await reply("Доска почёта не настроена: не задан WEBAPP_PUBLIC_URL (нужен https-адрес приложения).")
        return
    if not entry:
        await reply("Не настроен основной чат (LISTENER_ALLOWED_CHATS).")
        return

    argument = stats.strip_command_bot_mention(message.get("text") or "", bot_username)
    for spelling in HALL_COMMANDS:
        if argument.lower().startswith(spelling):
            argument = argument[len(spelling):]
            break
    wants_import = " ".join(argument.lower().split()) in HALL_IMPORT_WORDS
    wants_contests = " ".join(argument.lower().split()) in HALL_CONTESTS_WORDS
    words = argument.split()
    theme_request = (words[1:] if words and words[0].lower() in HALL_THEME_WORDS else None)

    async def is_admin() -> bool:
        admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
        return admin_chat_id is not None and await _can_manage_chat(api, admin_chat_id, user, entry)

    if wants_import:
        if not is_private:
            await reply("Перенос истории — только в личке с ботом.")
            return
        if not await is_admin():
            await reply("Переносить историю в Доску почёта могут только администраторы.")
            return
        await reply("Переношу прошлые итоги в Доску почёта… Это может занять минуту: копирую фото.")

        def import_all() -> tuple[dict, dict]:
            # The bot's own records, then the contests run in the channel before the bot
            # (hall_archive/). Both copy photos and draw thumbnails: one worker thread, so
            # the chat is not kept waiting behind it.
            return hall_of_fame.import_history(entry), hall_of_fame.import_archive(entry)

        try:
            counts, archived = await asyncio.to_thread(import_all)
        except Exception:
            log(f"[bot_listener] the hall import failed:\n{traceback.format_exc()}")
            await reply("Не получилось перенести историю — смотри логи.")
            return
        log(f"[bot_listener] hall import: history {counts}, pre-bot archive {archived}")
        lines = [f"Готово. Перенесено конкурсов: {counts['added'] + archived['added']}, "
                 f"уже были: {counts['known'] + archived['known']}."]
        if archived["added"]:
            lines.append(f"Из них конкурсов до бота (из канала ЕПХ): {archived['added']}.")
        restored, gone = await _restore_hall_photos(telethon_client, entry, log=log)
        if restored:
            lines.append(f"Фото возвращены из чата: {restored} работ.")
        if gone:
            lines.append(
                f"Без фото остались {gone} работ: их посты в чате удалены, взять фото неоткуда. "
                "Имена, места и голоса на месте."
            )
        await reply("\n".join(lines), reply_markup={"inline_keyboard": [[{"text": HALL_OPEN_BUTTON_TEXT, "web_app": {"url": url}}]]})
        return

    if wants_contests or theme_request is not None:
        if not is_private:
            await reply("Это — только в личке с ботом.")
            return
        if not await is_admin():
            await reply("Менять конкурсы на Доске почёта могут только администраторы.")
            return
        if theme_request:
            await reply(await _relabel_hall_contest(
                entry, theme_request[0], " ".join(theme_request[1:]), url, log=log,
            ))
            return
        if theme_request is not None:
            await reply("Напиши так: /hall тема 2026-W40 #МассПокрас — или открой /hall конкурсы.")
            return
        hall = await asyncio.to_thread(hall_of_fame.snapshot, entry)
        if not hall.contests:
            await reply("На Доске почёта пока нет конкурсов.")
            return
        rows = [[{"text": _hall_contest_label(contest)[:64],
                  "callback_data": _hall_theme_callback_data(contest.contest_id, user.get("id"))}]
                for contest in hall.contests[:HALL_CONTEST_BUTTONS]]
        await reply(
            "Какой конкурс поправить? Нажми на него и пришли его хэштег и название — "
            "например «#МассПокрас 🎨 МассПокрас». Сначала самые новые.",
            reply_markup={"inline_keyboard": rows},
        )
        return

    hall = await asyncio.to_thread(hall_of_fame.snapshot, entry)
    summary = (
        f"Конкурсов: {len(hall.contests)} · художников: {len(hall.artists)}."
        if hall.contests else
        "Пока пусто: первый победитель появится здесь, как только закроется голосование."
    )
    text = f"Доска почёта — победители, их работы и вся хронология итогов.\n{summary}"
    if not is_private:
        # A web_app button is private-chat only. A plain link here opened the hall as a
        # bare website in Telegram's in-app browser, where Telegram tells it nobody's name
        # and «Мой профиль», «Комментарии» and «Оценить работы» could only ask to be
        # opened from the bot. So the button is the deep link into the bot's DM, whose
        # buttons open the Mini App; the address stays in the text for a quick look.
        button = ({"text": HALL_OPEN_BUTTON_TEXT, "url": f"https://t.me/{bot_username}?start=hall"}
                  if bot_username else {"text": HALL_OPEN_BUTTON_TEXT, "url": url})
        await reply(f"{text}\n\n{url}", reply_markup={"inline_keyboard": [[button]]})
        return
    # Every button in the DM opens the Mini App: no plain link to the site, which would
    # open it in the in-app browser without the reader's identity (see above).
    rows = [
        [{"text": HALL_OPEN_BUTTON_TEXT, "web_app": {"url": url}}],
    ]
    if await is_admin():
        rows.append([{"text": "📥 Перенести историю итогов",
                      "callback_data": _hall_action_callback_data("import", user.get("id"))}])
        if hall.contests:
            rows.append([{"text": "✏️ Хэштег и название конкурса",
                          "callback_data": _hall_action_callback_data("contests", user.get("id"))}])
        warning = storage.persistence_warning()
        if warning:
            text = f"{warning}\n\n{text}"
    rows.append([{'text':'Мой профиль', 'web_app':{'url':url+'#/profile'}},
                 {'text':'💬 Комментарии', 'web_app':{'url':url+'#/talk'}}])
    rows.append([{'text':'🎖 Оценки работ', 'web_app':{'url':url+'#/rated'}}])
    button = await asyncio.to_thread(curator.button, entry, user.get('id'))
    if button:
        rows.append([{'text':button['text'], 'web_app':{'url':url+'#/curator'}}])
    await reply(text, reply_markup={"inline_keyboard": rows})


async def handle_hall_action_callback(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    callback: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    log=print,
) -> None:
    """The /hall panel's buttons, replayed as the command they stand for -- the admin
    check and the work happen there, as for every other panel in this file."""
    parsed = _parse_hall_action_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, target_user_id = parsed
    clicker = callback.get("from") or {}
    if clicker.get("id") != target_user_id:
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    await api.answer_callback_query(callback["id"])
    trigger = callback.get("message") or {}
    synthetic_message = {
        "message_id": trigger.get("message_id"),
        "chat": trigger.get("chat") or {"id": target_user_id, "type": "private"},
        "from": clicker,
        "text": HALL_ACTIONS[action],
    }
    task = asyncio.create_task(handle_hall_command(
        api, telethon_client, cfg, synthetic_message, entry, bot_username, log=log,
    ))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def _history_sources() -> dict:
    """Where each voting store lives, by the name it has under DATA_DIR -- read from the
    stores themselves, so a test that moves one moves its backup too. A store whose module
    did not load is left out rather than guessed at."""
    sources = {"voting": voting._voting_dir()}
    if arena is not None:
        sources["arena"] = arena._arena_dir()
    if nominations is not None:
        sources["nominations"] = nominations._nominations_dir()
    if hall_of_fame is not None:
        sources["hall_of_fame"] = hall_of_fame._hall_dir()
    return sources


def _backups_dir() -> Path:
    """DATA_DIR/backups -- beside the stores, not inside one of them."""
    return voting._voting_dir().parent / "backups"


async def _send_history_backup(api: TelegramBotAPI, chat_id, why: str, log=print) -> str | None:
    """Builds the zip (in a worker thread) and sends it to `chat_id`. Returns None once
    sent, or a sentence saying why it was not -- the zip is on disk either way."""
    try:
        path, count = await asyncio.to_thread(backup.build_backup, _history_sources(), _backups_dir())
    except Exception:
        log(f"[bot_listener] building the history backup failed:\n{traceback.format_exc()}")
        return "Не получилось собрать резервную копию — смотри логи."
    if backup.too_big_to_send(path):
        return (f"Резервная копия собрана ({count} записей), но больше 50 МБ — Telegram такую не "
                f"примет. Она лежит на сервере: {path}")
    caption = (
        f"Резервная копия истории голосований {why}: записей — {count}. Голоса, участники, "
        "итоги, Доска почёта. Фото в неё не входят: они в постах чата, и Доска почёта "
        "возвращает их оттуда (/hall импорт). Чтобы восстановить — распаковать в DATA_DIR."
    )
    try:
        await api.send_document_file(chat_id, path, caption=caption)
    except Exception as e:
        log(f"[bot_listener] sending the history backup to {chat_id} failed: {e}")
        return f"Резервная копия собрана, но отправить её не вышло: {e}. Она лежит на сервере: {path}"
    log(f"[bot_listener] sent a history backup ({count} records) to {chat_id}")
    return None


async def handle_backup_command(api: TelegramBotAPI, telethon_client, message: dict, entry: str | None,
                                log=print) -> None:
    """"/backup": the zip of the voting history, to whoever asked -- in the DM, and only
    for a real administrator of the chat or the owner. Delegates are left out, as they
    are from the vote statistics: the zip says who voted for whom."""
    chat = message["chat"]
    user = message.get("from") or {}

    async def reply(text: str):
        try:
            await api.send_message(chat["id"], text, reply_to_message_id=message.get("message_id"), parse_mode=None)
        except Exception as e:
            log(f"[bot_listener] failed to send the backup reply: {e}")

    if chat.get("type") != "private":
        await reply("Резервная копия — только в личке с ботом.")
        return
    admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log) if entry else None
    if admin_chat_id is None or not await _is_chat_admin_or_privileged(api, admin_chat_id, user):
        await reply("Резервную копию могут получить только администраторы чата.")
        return
    warning = storage.persistence_warning()
    if warning:
        await reply(warning)
    problem = await _send_history_backup(api, chat["id"], "по запросу", log=log)
    if problem:
        await reply(problem)


# "/raters" -- how the participants rate #япокрасил works (rater_report.py): each rater's
# average medal, their split, how far they sit from the others on the same works, and the
# ones who give the same medal almost every time. DM-only, and only for a real chat
# administrator or the owner -- the gate of "/backup" and "/votelog": it says who rated
# how. Kept out of the command menus, like the other admin-only commands.
RATERS_COMMANDS = ("/raters", "/оценщики")


async def handle_raters_command(api: TelegramBotAPI, telethon_client, message: dict, entry: str | None,
                                log=print) -> None:
    chat = message["chat"]
    user = message.get("from") or {}

    async def reply(text: str):
        try:
            await api.send_message(chat["id"], text, reply_to_message_id=message.get("message_id"), parse_mode=None)
        except Exception as e:
            log(f"[bot_listener] failed to send the raters reply: {e}")

    if chat.get("type") != "private":
        await reply("Статистика оценщиков — только в личке с ботом.")
        return
    if rater_report is None:
        await reply("Оценки работ сейчас недоступны — чиню.")
        return
    admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log) if entry else None
    if admin_chat_id is None or not await _is_chat_admin_or_privileged(api, admin_chat_id, user):
        await reply("Статистику оценщиков видят только администраторы чата.")
        return
    try:
        messages, table = await asyncio.to_thread(rater_report.build, entry)
    except Exception:
        log(f"[bot_listener] the raters report failed:\n{traceback.format_exc()}")
        await reply("Не получилось собрать статистику — смотри логи.")
        return
    for text in messages:
        await reply(text)
    if table:
        with tempfile.TemporaryDirectory(prefix="raters-") as folder:
            path = Path(folder) / "оценщики.csv"
            path.write_text(table, encoding="utf-8-sig")   # with a BOM, so Excel reads the Cyrillic
            try:
                await api.send_document_file(chat["id"], path, caption="Все оценщики со всеми цифрами")
            except Exception as e:
                log(f"[bot_listener] sending the raters table failed: {e}")


# "/votelog" -- an administrators' read of the vote audit log (vote_audit.py): where the
# current /vote poll's votes came from and who cast them, so a work pulling a suspicious
# count can be checked against how organic those votes look. DM-only, and only for a real
# chat administrator or the owner -- not a delegate -- the same gate as "/backup", since it
# discloses who voted for whom. Kept out of the registered command menu on purpose, like
# the other admin-only commands.
VOTELOG_COMMANDS = ("/votelog", "/журналголосов")
# How many voter lines the text report prints before deferring the rest to the CSV -- a
# Telegram message is capped at 4096 characters and the full detail is in the file anyway.
VOTELOG_TEXT_VOTERS = 40
_VOTELOG_MEMBER_CONCURRENCY = 8


def _votelog_source_label(source: dict | None) -> str:
    """The launch origin as one short field for a report line: where the Mini App was
    opened (chat_type) and the start parameter it carried, whichever are present."""
    source = source or {}
    parts = []
    chat_type = source.get("chat_type")
    if chat_type:
        parts.append(str(chat_type))
    start_param = source.get("start_param")
    if start_param:
        parts.append(f"sp={start_param}")
    return "/".join(parts) if parts else "—"


def _votelog_via_label(via: str | None) -> str:
    return {"miniapp": "мини-апп", "link": "ссылка", "nomination": "номинация"}.get(via or "", via or "—")


def _votelog_first_active(user) -> str:
    """The earliest day this voter was seen active in the chat -- the closest the stats
    cache comes to "how long they have been around", honestly labelled as first activity
    rather than a join date the Bot API does not expose."""
    if user is None:
        return "—"
    dates = getattr(user, "active_day_dates", None)
    return min(dates) if dates else "—"


async def handle_votelog_command(api: TelegramBotAPI, telethon_client, message: dict,
                                 entry: str | None, command_text: str = "", log=print) -> None:
    """The report. Loads the current poll's logged submissions, cross-checks them against
    the stats cache (chat activity) and a live membership lookup, and sends an overview
    plus a CSV of every (work, voter) pair. A bare "/votelog" covers the whole poll; a
    query ("/votelog имя") narrows it to the works whose author matches.

    `command_text` is the message's text with any "@bot" command mention already stripped
    by the dispatcher, so the query is whatever follows the command word."""
    chat = message["chat"]
    user = message.get("from") or {}
    query = command_text or (message.get("text") or "")
    for spelling in VOTELOG_COMMANDS:
        if query.lower().startswith(spelling):
            query = query[len(spelling):].strip()
            break

    async def reply(body: str, document: Path | None = None):
        try:
            if document is not None:
                await api.send_document_file(chat["id"], document, caption=body[:CAPTION_LIMIT])
            else:
                await api.send_message(chat["id"], body, reply_to_message_id=message.get("message_id"),
                                       parse_mode=None)
        except Exception as e:
            log(f"[bot_listener] failed to send the votelog reply: {e}")

    if chat.get("type") != "private":
        await reply("Журнал голосов — только в личке с ботом.")
        return
    admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log) if entry else None
    if admin_chat_id is None or not await _is_chat_admin_or_privileged(api, admin_chat_id, user):
        await reply("Журнал голосов доступен только администраторам чата.")
        return

    poll = voting.latest_poll(entry)
    if poll is None:
        await reply("Голосование ещё не создано.")
        return

    events = vote_audit.read_events(entry, poll_id=poll.poll_id, system="v1")
    rollup = vote_audit.voter_rollup(events)
    users = stats.aggregate_all_time(entry)

    standings = poll.tally()
    matched = standings
    if query:
        needle = query.lstrip("@").lower()
        matched = [
            (e, c) for e, c in standings
            if needle in (e.author_name or "").lower()
            or needle in (e.author_username or "").lower()
        ]
        if not matched:
            await reply(f"Работ по запросу «{query}» не нашлось. Без запроса — весь список.")
            return

    # The voters we will describe: everyone whose current ballot names a work in scope.
    scope_entry_ids = {e.entry_id for e, _ in matched}
    voter_ids = sorted(
        vid for vid, choices in poll.votes.items() if scope_entry_ids.intersection(choices)
    )

    # One getChatMember per voter, bounded so a big poll cannot fan out into hundreds of
    # simultaneous Bot API calls. The SAME call that confirms membership also carries the
    # person's current name and @username -- so a voter we have no stored identity for
    # (they voted before this log existed, or never wrote a tracked message, so neither the
    # audit log nor the stats cache knows their name) is still named here from the check
    # that found them, instead of showing a bare id. A failed lookup stays None --
    # "unknown", never a wrong "not a member".
    semaphore = asyncio.Semaphore(_VOTELOG_MEMBER_CONCURRENCY)

    async def look_up(voter_id: str) -> tuple[str, bool | None, dict | None]:
        try:
            async with semaphore:
                member = await api.get_chat_member(admin_chat_id, int(voter_id))
        except Exception:
            return voter_id, None, None
        if not isinstance(member, dict):
            return voter_id, None, None
        status = member.get("status")
        # "restricted" is the one status Telegram reuses for both a restricted member and
        # someone who was restricted and then left -- only is_member tells them apart.
        is_member = bool(member.get("is_member")) if status == "restricted" else status in _CHAT_MEMBER_STATUSES
        return voter_id, is_member, (member.get("user") if isinstance(member.get("user"), dict) else None)

    looked_up = await asyncio.gather(*(look_up(vid) for vid in voter_ids))
    membership = {vid: is_member for vid, is_member, _ in looked_up}
    profiles = {vid: profile for vid, _, profile in looked_up if profile}

    def _real(value) -> str:
        """A stored name/handle worth showing, or "" -- an empty string, the "Unknown"
        placeholder stats uses, and the bare "id12345" fallback all mean "we don't really
        know", so they yield to the live profile below rather than masking it."""
        value = (value or "").strip()
        return "" if not value or value == "Unknown" or re.fullmatch(r"id\d+", value) else value

    def voter_fields(voter_id: str) -> dict:
        info = rollup.get(voter_id, {})
        person = users.get(voter_id)
        profile = profiles.get(voter_id) or {}
        profile_name = " ".join(p for p in (profile.get("first_name"), profile.get("last_name")) if p)
        name = (
            _real(info.get("name"))
            or _real(profile_name)
            or _real(getattr(person, "display_name", None) if person else None)
            or f"id{voter_id}"
        )
        username = (
            _real(info.get("username"))
            or _real(profile.get("username"))
            or _real(getattr(person, "username", None) if person else None)
            or None
        )
        return {
            "id": voter_id,
            "name": name,
            "username": username,
            "member_now": membership.get(voter_id),
            "member_at_vote": info.get("is_member_at_vote"),
            "submissions": info.get("submissions", 0),
            "first_ts": info.get("first_ts", ""),
            "last_ts": info.get("last_ts", ""),
            "via": info.get("via"),
            "source": info.get("source") or {},
            "messages": getattr(person, "messages", 0) if person else 0,
            "active_days": getattr(person, "active_days", 0) if person else 0,
            "first_active": _votelog_first_active(person),
        }

    def yes_no_unknown(value) -> str:
        return "да" if value is True else ("нет" if value is False else "?")

    # ---- the CSV: one row per (work, voter), the whole thing regardless of the text cap
    header = [
        "работа", "работа_автор_id", "голосующий", "@", "id",
        "в_чате_сейчас", "в_чате_при_голосе", "подач_голоса",
        "первый_голос", "последний_голос", "как", "откуда_тип", "откуда_параметр",
        "сообщений_всего", "активных_дней", "первая_активность",
    ]
    rows: list[list] = []
    for work, _count in matched:
        work_voters = [vid for vid in voter_ids if work.entry_id in poll.votes.get(vid, [])]
        for vid in work_voters:
            f = voter_fields(vid)
            rows.append([
                work.author_name, work.author_id, f["name"], f["username"] or "", f["id"],
                yes_no_unknown(f["member_now"]), yes_no_unknown(f["member_at_vote"]),
                f["submissions"], f["first_ts"], f["last_ts"], _votelog_via_label(f["via"]),
                (f["source"].get("chat_type") or ""), (f["source"].get("start_param") or ""),
                f["messages"], f["active_days"], f["first_active"],
            ])

    # ---- the text overview
    lines = [f"Журнал голосов — {poll.label()} ({poll.poll_id})"]
    if query:
        lines[0] += f" · по запросу «{query}»"
    lines.append(f"Голосующих в охвате: {len(voter_ids)} чел.")
    if voter_ids:
        members = sum(1 for v in voter_ids if membership.get(v) is True)
        outsiders = sum(1 for v in voter_ids if membership.get(v) is False)
        unknown = len(voter_ids) - members - outsiders
        silent = sum(1 for v in voter_ids if voter_fields(v)["messages"] == 0)
        by_link = sum(1 for v in voter_ids if (rollup.get(v, {}).get("via")) == "link")
        rerolled = sum(1 for v in voter_ids if rollup.get(v, {}).get("submissions", 0) >= 3)
        lines.append(
            f"В чате сейчас: {members} · не в чате: {outsiders} · не проверено: {unknown}"
        )
        lines.append(f"Ни одного сообщения в чате: {silent} · по ссылке: {by_link} · переголосовывали ≥3 раз: {rerolled}")

    lines.append("")
    lines.append("Работы (в охвате):")
    for place, (work, count) in enumerate(matched, start=1):
        work_voters = [vid for vid in voter_ids if work.entry_id in poll.votes.get(vid, [])]
        w_members = sum(1 for v in work_voters if membership.get(v) is True)
        w_silent = sum(1 for v in work_voters if voter_fields(v)["messages"] == 0)
        w_link = sum(1 for v in work_voters if (rollup.get(v, {}).get("via")) == "link")
        lines.append(
            f"{place}. {voting.who(work)} — {voting.votes_label(count)} "
            f"[в чате {w_members} · молчуны {w_silent} · по ссылке {w_link}]"
        )

    if query:
        lines.append("")
        shown = 0
        for work, count in matched:
            work_voters = [vid for vid in voter_ids if work.entry_id in poll.votes.get(vid, [])]
            lines.append(f"• {voting.who(work)} — {voting.votes_label(count)}:")
            for vid in work_voters:
                if shown >= VOTELOG_TEXT_VOTERS:
                    break
                f = voter_fields(vid)
                handle = f" (@{f['username']})" if f["username"] else ""
                lines.append(
                    f"   {f['name']}{handle} id={f['id']} | в чате: {yes_no_unknown(f['member_now'])}"
                    f" | сообщений: {f['messages']} | как: {_votelog_via_label(f['via'])}"
                    f" | откуда: {_votelog_source_label(f['source'])} | {f['last_ts']}"
                )
                shown += 1
            if shown >= VOTELOG_TEXT_VOTERS:
                lines.append("   … остальные — в CSV")
                break

    if not rows:
        lines.append("")
        lines.append("Голосов в охвате пока нет — журнал заполнится по мере голосования.")
        await reply("\n".join(lines))
        return

    path = vote_audit.write_csv(entry, f"{poll.poll_id}{('_' + query) if query else ''}", header, rows)
    body = "\n".join(lines)
    if len(body) > 3500:
        body = body[:3500] + "\n…(полный текст урезан; детали — в CSV)"
    await reply(body)
    await reply("Детали по каждому голосу — в CSV.", document=path)


async def _send_vote_image(api, reply, chat_id, message: dict, entry: str, poll, image_columns: int,
                           named: bool = False, log=print) -> None:
    """Renders one poll's standings as a picture and sends it as a file -- "/vote
    картинка". `named` says which of the month's rounds it is in every reply."""
    label = (f"{poll.badge} {poll.round[2]}: " if poll.round else f"{poll.label()}: ") if named else ""
    standings = poll.tally()
    if not standings:
        await reply(f"{label}{'к' if label else 'К'} голосованию ещё не допущена ни одна работа -- рисовать нечего. /vote выбрать.")
        return

    await reply(
        f"{label}Рисую картинку: {len(standings)} работ, {image_columns} в ряд. "
        "Это займёт несколько секунд."
    )
    subtitle = (
        f"Проголосовало: {len(poll.votes)} чел. · работ: {len(standings)} · "
        f"{'голосование открыто' if poll.open else 'голосование закрыто'}"
    )
    try:
        # In a thread: Pillow decodes, scales and re-encodes every photo in the poll,
        # which is seconds of straight CPU work -- on the event loop it would stall
        # every other chat the bot is serving for the whole render.
        path = await asyncio.to_thread(
            vote_image.render_poll_image,
            poll,
            voting.export_image_path(entry, poll.poll_id, image_columns),
            subtitle=subtitle,
            columns=image_columns,
        )
    except Exception:
        log(f"[bot_listener] rendering the vote image failed:\n{traceback.format_exc()}")
        await reply("Не получилось нарисовать картинку -- смотри логи.")
        return
    log(
        f"[bot_listener] rendered vote image for poll {poll.poll_id}: {path} "
        f"({image_columns} columns, {path.stat().st_size} bytes)"
    )

    # As a document, not a photo: Telegram re-encodes photos and refuses one past
    # 10000px of width+height or a 20:1 side ratio, and a board of a whole contest is
    # exactly that shape (see bot_api.send_document_file). The file stays on disk
    # either way -- the send is a copy, not the save.
    try:
        await api.send_document_file(
            chat_id, path,
            caption=f"{label}Итоги голосования одной картинкой. Файлом, чтобы Telegram не сжимал.",
            reply_to_message_id=message["message_id"],
        )
    except Exception as e:
        log(f"[bot_listener] failed to send the vote image: {e}")
        await reply(f"Картинка отрисована ({path.name}), но отправить её не вышло -- смотри логи.")


async def _send_month_image(api, reply, chat_id, message: dict, entry: str, rounds: list,
                            image_columns: int, log=print) -> None:
    """"/vote картинка" while the month's rounds are on the page: all of them in one
    picture (vote_image.render_month_image), sent as one file."""
    counts = [len(poll.tally()) for poll in rounds]
    if not any(counts):
        await reply("К голосованиям месяца ещё не допущена ни одна работа -- рисовать нечего.")
        return
    await reply(
        f"Рисую картинку месяца: раундов {len(rounds)}, работ {sum(counts)}, {image_columns} в ряд. "
        "Это займёт несколько секунд."
    )
    month = rounds[0].poll_id.rsplit("-", 1)[0]
    try:
        # In a thread, like _send_vote_image: decoding and scaling every photo of three
        # rounds is seconds of CPU the event loop must not spend.
        path = await asyncio.to_thread(
            vote_image.render_month_image, rounds,
            voting.export_image_path(entry, f"{month}-rounds", image_columns),
            columns=image_columns,
        )
    except Exception:
        log(f"[bot_listener] rendering the month's picture failed:\n{traceback.format_exc()}")
        await reply("Не получилось нарисовать картинку -- смотри логи.")
        return
    log(
        f"[bot_listener] rendered the month's picture for {month}: {path} "
        f"({image_columns} columns, {path.stat().st_size} bytes)"
    )
    badges = ", ".join(f"{poll.round[3]} {poll.round[2]}" for poll in rounds)
    try:
        await api.send_document_file(
            chat_id, path,
            caption=f"Итоги месяца одной картинкой: {badges}. Файлом, чтобы Telegram не сжимал.",
            reply_to_message_id=message["message_id"],
        )
    except Exception as e:
        log(f"[bot_listener] failed to send the month's picture: {e}")
        await reply(f"Картинка отрисована ({path.name}), но отправить её не вышло -- смотри логи.")


async def handle_vote_command(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    entry: str | None,
    bot_username: str | None,
    background_tasks: set,
    log=print,
    forced_mode: str | None = None,
    vote_chat_flows: dict[str, dict] | None = None,
) -> None:
    """Six distinct things live behind /vote, deliberately kept apart rather than one
    page that changes shape depending who opens it:

    - "/vote собрать" (DM, admin-only) first asks WHICH DAYS, in a calendar (see
      _vote_date_picker), then collects exactly that span's #итогинедели posts into the
      current week's poll and makes it the one the page opens. The picker's "🏷 Хэштег"
      collects a thematic contest's own tag instead, into that tag's own poll for the
      week ("/vote собрать #аниме 🌸 Лучший аниме-покрас 28.09 05.10" typed out). Works already collected
      inside the span are left alone, not re-fetched; ones outside it leave the poll, as
      the confirmation step said they would. Everything found waits in moderation until
      an administrator admits it. "/vote собрать 28.09 05.10" skips the calendar.
      "/vote добавить" is the quick variant: the fixed two-week window
      (VOTE_COLLECT_WEEKS), stopping at the newest work already collected.
    - "/vote выбрать" (DM, admin-only) opens the moderation screen -- admit toggles, live
      counts, ballot settings, and closing the vote.
    - "/vote очистить" (DM, admin-only, tap-to-confirm) deletes the current poll outright.
    - "/vote chat" (DM, admin-only) drafts an announcement -- asks for the text via a
      force-reply, then asks where it goes (main chat, the second group, or both) and
      posts that text plus the vote button there (see handle_vote_chat_text_input and
      handle_vote_chat_destination_callback). One of the destinations is "📬 Всем в
      личку": everybody who has the bot started (bot_users.py), each in their own DM.
    - "/vote люди" (DM, admin-only) lists who has the bot started and who blocked it;
      "/vote проверить" asks Telegram about everybody the bot has seen, to fill that
      list with the people who started it before it existed (see _check_bot_users).
    - "/vote админам" (DM, admin-only) sends a plain note -- text, or a picture with or
      without a caption -- to the other administrators, after a preview (see
      _take_admin_notice and handle_vote_admins_callback).
    - "/vote картинка" (DM, admin-only) renders the standings as one tall picture
      (vote_image.py), saves it under the poll's own exports directory and sends it back
      as a file.
    - bare "/vote" opens the actual ballot, for EVERYONE including an administrator --
      an admin is never forced into moderation mode just to cast their own vote. For an
      administrator specifically, it's also a status/control panel: current standings
      plus the full command list, since remembering four subcommands is more friction
      than a menu.

    `forced_mode` ("moderate", "clear", "chat", or "image") is set by the /start deep-link
    an admin-only group message hands out for "выбрать"/"очистить"/"chat"/"картинка",
    bypassing the usual text parsing since a /start payload never carries the Russian word
    itself (see VOTE_MODERATE_WORDS/VOTE_CLEAR_WORDS/VOTE_CHAT_WORDS/VOTE_IMAGE_WORDS
    below). `vote_chat_flows` is
    required for "/vote chat" to have anywhere to remember it's waiting for text; every
    other subcommand ignores it.

    Every web_app button differs by chat type because Telegram only allows one in a
    private chat. In a group the same command therefore offers a plain link into the DM,
    where the real Mini App button is waiting: the round trip is what buys a signed
    identity, which is the whole basis for one-vote-per-person.
    """
    chat = message["chat"]
    chat_id = chat["id"]
    is_private = chat.get("type") == "private"
    user = message.get("from") or {}

    async def reply(text: str, reply_markup=None):
        try:
            return await api.send_message(
                chat_id, text, reply_to_message_id=message["message_id"],
                parse_mode=None, reply_markup=reply_markup,
            )
        except Exception as e:
            log(f"[bot_listener] failed to send the vote reply: {e}")
            return None

    page_url = _vote_page_url(cfg)
    if not page_url:
        await reply(
            "Голосование не настроено: не задан WEBAPP_PUBLIC_URL (нужен https-адрес приложения)."
        )
        return
    if not entry:
        await reply("Не настроен основной чат (LISTENER_ALLOWED_CHATS) -- нечего выносить на голосование.")
        return

    wants_collect = wants_moderate = wants_clear = wants_chat = wants_image = False
    wants_people = wants_check = wants_admins = False
    month_argument = None
    collect_only_new = False
    collect_dates = None
    collect_theme_text = ""
    image_columns = vote_image.COLUMNS
    if forced_mode == "moderate":
        wants_moderate = True
    elif forced_mode == "clear":
        wants_clear = True
    elif forced_mode == "chat":
        wants_chat = True
    elif forced_mode == "image":
        wants_image = True
    else:
        argument = stats.strip_command_bot_mention(message.get("text") or "", bot_username)
        for spelling in VOTE_COMMANDS:
            if argument.lower().startswith(spelling):
                argument = argument[len(spelling):]
                break
        normalized = " ".join(argument.lower().split())
        collect_only_new = normalized in VOTE_ADD_NEW_WORDS
        # "собрать" may carry a hashtag and the dates on the end ("собрать #аниме 🌸
        # Лучший аниме-покрас 28.09 05.10"); whatever follows the word is kept for the
        # collect branch to read -- in its original case, since a theme's title has one.
        collect_word = next(
            (word for word in sorted(VOTE_COLLECT_WORDS, key=len, reverse=True)
             if normalized == word or normalized.startswith(word + " ")),
            None,
        )
        collect_dates = None
        if collect_word is not None:
            collect_theme_text, collect_dates = _split_vote_collect_argument(
                " ".join(argument.split())[len(collect_word):]
            )
        wants_collect = collect_only_new or collect_dates is not None
        month_word = next(
            (word for word in VOTE_MONTH_WORDS if normalized == word or normalized.startswith(word + " ")),
            None,
        )
        if month_word is not None:
            month_argument = normalized[len(month_word):].strip()
        wants_moderate = normalized in VOTE_MODERATE_WORDS
        wants_clear = normalized in VOTE_CLEAR_WORDS
        wants_chat = normalized in VOTE_CHAT_WORDS
        wants_people = normalized in VOTE_PEOPLE_WORDS
        wants_check = normalized in VOTE_CHECK_WORDS
        wants_admins = normalized in VOTE_ADMINS_WORDS
        requested_columns = _vote_image_columns(normalized)
        wants_image = requested_columns is not None
        if requested_columns is not None:
            image_columns = requested_columns

    async def require_admin_in_dm(denial: str) -> bool:
        """Common gate for собрать/выбрать/очистить/chat/картинка: DM only, admin only.
        Returns whether the caller passed; the group-vs-DM split lives here once instead
        of being repeated for all five admin-only subcommands."""
        if not is_private:
            if not bot_username:
                await reply("Открой в личке с ботом.")
                return False
            start_payload = (
                "vote_admin" if wants_moderate else
                "vote_clear" if wants_clear else
                "vote_chat" if wants_chat else
                "vote_image" if wants_image else None
            )
            url = f"https://t.me/{bot_username}" + (f"?start={start_payload}" if start_payload else "")
            await reply(
                "Это только в личке с ботом:",
                reply_markup={"inline_keyboard": [[{"text": "Открыть в личке", "url": url}]]},
            )
            return False
        admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
        if admin_chat_id is None or not await _can_manage_chat(api, admin_chat_id, user, entry):
            await reply(denial)
            return False
        return True

    if month_argument is not None:
        if not await require_admin_in_dm("Создавать голосования за итоги месяца могут только администраторы."):
            return
        if vote_monthly is None:
            await reply("Итоги месяца сейчас недоступны: не работает Доска почёта, из которой берутся недели.")
            return
        today = datetime.now(tz).date()
        if month_argument:
            chosen = _parse_vote_month_argument(month_argument, today)
            if chosen is None:
                await reply("Не понял месяц. Напиши так: /vote месяц 10.2026 -- или просто /vote месяц.")
                return
        else:
            chosen = _vote_month_default(today)
        await reply(*await asyncio.to_thread(
            _vote_month_screen, entry, tz, today, chosen[0], chosen[1], user.get("id"),
        ))
        return

    if wants_collect:
        theme_parts = voting.parse_theme_text(collect_theme_text) if collect_theme_text else None
        if collect_theme_text and theme_parts is None:
            await reply(
                "Не понял хэштег: нужны буквы, цифры или _ после #. Например: "
                "/vote собрать #аниме -- или просто /vote собрать и кнопка «🏷 Хэштег»."
            )
            return
        if not await require_admin_in_dm("Собирать заявки могут только администраторы."):
            return

        # Which hashtag: the one typed (remembered, with its title and badge if given --
        # left out, they keep what was remembered before), else #итогинедели. "Добавить
        # новые" has no tag of its own and tops up the contest the page is showing.
        if theme_parts is not None:
            tag, title, badge = theme_parts
            theme = voting.remember_theme(entry, tag, title or None, badge or None)
        elif collect_only_new:
            shown_poll = voting.latest_poll(entry)
            if shown_poll is not None and shown_poll.is_monthly:
                # A monthly round's works are the weeks' medallists, never the chat's posts:
                # with one on the page, "добавить" tops up the weekly vote.
                shown_poll = None
            theme = voting.theme_for(entry, shown_poll.hashtag if shown_poll else voting.CONTEST_HASHTAG)
            if shown_poll is not None and not shown_poll.is_weekly:
                theme.title = theme.title or shown_poll.title
                theme.badge = theme.badge or shown_poll.badge
        else:
            theme = voting.Theme(hashtag=voting.CONTEST_HASHTAG)
        hashtag = theme.hashtag
        picker_theme = None if voting.is_weekly_hashtag(hashtag) else theme

        # "Собрать все заявки" is always for days somebody chose. Without dates on the
        # end it opens the picker and collects nothing yet; the picker's "Собрать" comes
        # back here with them. "Добавить новые" keeps its fixed window (see below).
        collect_range = None
        if not collect_only_new:
            today = datetime.now(tz).date()
            if not collect_dates:
                await reply(*_vote_date_picker(today, user.get("id"), theme=picker_theme))
                return
            collect_range = _parse_vote_collect_range(collect_dates, today)
            if isinstance(collect_range, str):
                await reply(
                    f"{collect_range} Напиши даты так: /vote собрать 28.09 05.10 -- или просто "
                    "/vote собрать, чтобы выбрать их в календаре."
                )
                return

        lock_key = ("vote", entry)
        if lock_key in _VOTE_COLLECTIONS_IN_PROGRESS:
            await reply(
                "Уже собираю -- подожди, пожалуйста. Второй запуск только замедлит первый: "
                "он полез бы качать те же фотографии заново."
            )
            return

        if collect_range:
            since_day, till_day = collect_range
            window_start, window_end = _vote_range_bounds(since_day, till_day, tz)
            week_label = _vote_range_label(since_day, till_day, today)
            window = {"since": window_start, "until": window_end, "stop_at_known": False}
        else:
            week_label = "за прошлую и эту неделю"
            window = {"weeks": VOTE_COLLECT_WEEKS, "stop_at_known": True}
        status = await reply(
            (
                f"Добавляю новые заявки с {hashtag} {week_label}: читаю чат до последней "
                "уже собранной работы. Если не хватает работ за прошлую неделю -- нажми "
                "«Собрать все заявки»."
            ) if collect_only_new else (
                f"Собираю все заявки с {hashtag} {week_label}. Уже собранные не скачиваю "
                "заново. Это может занять несколько минут -- буду показывать прогресс здесь."
            )
        )
        # Each hashtag has its own poll in the week, so a thematic contest is collected
        # beside the weekly vote and never into it (see voting.poll_id_for).
        poll_id = voting.poll_id_for(_current_vote_poll_id(tz), hashtag)
        existing_poll = voting.load_poll(entry, poll_id)

        # Nothing is copied out of another poll: this one holds exactly what the chat scan
        # finds in its window. A work that was already in last week's poll is found again
        # if it was posted inside the window, and arrives here pending like any other.
        known_ids = {e.entry_id for e in existing_poll.entries} if existing_poll else set()
        _VOTE_COLLECTIONS_IN_PROGRESS.add(lock_key)
        try:
            new_entries = await voting.collect_entries(
                client=telethon_client,
                chat_ref=entry,
                tz=tz,
                media_dir=voting.media_path(entry, poll_id),
                hashtag=hashtag,
                skip_entry_ids=known_ids,
                progress=_vote_progress_reporter(
                    api, chat_id, (status or {}).get("message_id"), week_label, log=log,
                ),
                log=log,
                **window,
            )
        except Exception:
            log(f"[bot_listener] collecting vote entries failed:\n{traceback.format_exc()}")
            await reply("Не получилось собрать заявки -- смотри логи.")
            return
        finally:
            _VOTE_COLLECTIONS_IN_PROGRESS.discard(lock_key)

        # Already-known entries are carried over as-is, not re-fetched -- collect_entries
        # only ever resolves and returns what's new (see its docstring). Concatenating
        # rather than replacing is what makes build_poll's "known" set include them, so
        # their admitted/vote state survives untouched.
        kept = existing_poll.entries if existing_poll else []
        # Collected for chosen days, the poll holds exactly those days' works: one already
        # collected that was posted outside them leaves, with its admission and votes
        # (build_poll drops what is no longer an entry). The picker's confirmation said
        # how many before this ran.
        dropped = []
        if collect_range:
            dropped = [e for e in kept if not voting.posted_within(e, window_start, window_end)]
            kept = [e for e in kept if voting.posted_within(e, window_start, window_end)]
        if dropped:
            # They leave the vote, but not the record: the poll as it was -- those works,
            # their admissions and their votes -- is kept in the archive first.
            try:
                voting.snapshot_poll(entry, poll_id)
            except OSError as e:
                log(f"[bot_listener] could not snapshot poll {poll_id} before narrowing it: {e}")
        all_entries = kept + new_entries
        poll = voting.build_poll(entry, poll_id, all_entries, existing=existing_poll, theme=theme)
        # The poll just collected is the one being worked on, so it becomes what the page
        # and the status message open -- otherwise an older unmoderated poll still on disk
        # (one the old "за прошлую неделю" button wrote, say) could be handed to the
        # moderator instead (see voting.make_current). Only if it actually holds something:
        # a collection that found no nominations must not push aside a poll that has them.
        if all_entries:
            voting.make_current(poll)
        voting.save_poll(poll)
        log(
            f"[bot_listener] vote poll {poll_id} ({week_label}): {len(all_entries)} entries "
            f"({len(new_entries)} new, {len(dropped)} outside the dates removed), "
            f"{len(poll.approved)} admitted"
        )
        removed = f" Убрано работ вне этих дат: {len(dropped)}." if dropped else ""
        if not all_entries:
            await reply(f"{week_label.capitalize()} постов с {hashtag} не нашлось.{removed}")
            return
        summary = (
            f"Новых заявок: {len(new_entries)} (всего {len(all_entries)})." if new_entries
            else f"Новых заявок нет (всего {len(all_entries)})."
        ) + removed
        # Collecting a week does not necessarily hand it the page: a vote already running
        # in another week keeps it (voting.latest_poll). Said outright, because otherwise
        # the admin opens модерация, sees a different week, and concludes the collect
        # failed -- and, worse, might clear a live vote trying to fix it.
        shown = voting.latest_poll(entry)
        if any(p.poll_id == poll_id for p in voting.page_polls(entry, include_pending=True)):
            # Beside the month's rounds it has a tab of its own (voting.page_polls): on the
            # page as much as anything is, so there is nothing to wait for.
            shown = poll
        # A different hashtag's vote is "другой конкурс", not "другая неделя" -- it may well
        # be this very week. Either way closing it is what hands the page over: a closed
        # vote ranks with a pending one and the newer wins (voting._ballot_rank), whereas
        # clearing would archive this freshly collected poll too.
        other = (
            "открыта пока другая неделя -- " + shown.poll_id
            if shown is not None and shown.hashtag == poll.hashtag
            else f"открыт пока другой конкурс -- {shown.label()} ({shown.poll_id})"
            if shown is not None else ""
        )
        elsewhere = (
            ""
            if shown is None or shown.poll_id == poll_id else
            f"\n\nНо {other}: там идёт голосование "
            f"({len(shown.votes)} голосов, работ допущено {len(shown.approved)}). "
            "Оно и остаётся на странице. Подведи в нём итоги (закрой голосование) -- и "
            "откроется это; заявки уже собраны и никуда не денутся."
        )
        contest = "" if poll.is_weekly else f" Конкурс: {poll.label()} ({hashtag})."
        await reply(
            f"{summary} Неделя: {poll_id} (заявки {week_label}).{contest} "
            f"Открой модерацию и отметь, какие работы допустить.{elsewhere}",
            reply_markup={"inline_keyboard": [[
                {"text": "🛠 Модерация заявок", "web_app": {"url": f"{page_url}?mode=admin"}}
            ]]},
        )
        return

    if wants_moderate:
        if not await require_admin_in_dm("Модерировать заявки могут только администраторы."):
            return
        await reply(
            "Модерация: отметь, какие работы допустить к голосованию, и закрой голосование, когда пора подводить итоги.",
            reply_markup={"inline_keyboard": [[
                {"text": "🛠 Модерация заявок", "web_app": {"url": f"{page_url}?mode=admin"}}
            ]]},
        )
        return

    if wants_clear:
        if not await require_admin_in_dm("Очищать голосование могут только администраторы."):
            return
        # Asked of every week on disk, not just the one in progress: the confirm button
        # archives all of them (handle_vote_clear_callback), and after collecting the
        # PREVIOUS week the current one may have no poll at all -- checking only that one
        # would answer "нечего очищать" while sitting on the poll being voted in.
        pending = voting.poll_ids(entry)
        if not pending:
            await reply("Голосование ещё не создано -- нечего очищать.")
            return
        await reply(
            f"Точно очистить голосование? Недель на очистку: {len(pending)}. "
            "Все заявки, голоса и настройки уйдут из показа.",
            reply_markup={"inline_keyboard": [[
                {"text": "🗑 Да, очистить", "callback_data": _vote_clear_callback_data(chat_id, user.get("id"))}
            ]]},
        )
        return

    if wants_chat:
        if not await require_admin_in_dm("Готовить объявление могут только администраторы."):
            return
        await _start_announcement_draft(
            vote_chat_flows, reply, telethon_client, chat_id, user, entry, "vote",
            "Какой текст написать в объявлении о голосовании? "
            "Ответь на это сообщение текстом -- можно с картинкой или альбомом. Ссылки и "
            "форматирование сохранятся, Markdown тоже работает: [текст](ссылка), **жирный**, "
            "__курсив__. Перед отправкой покажу, как это будет выглядеть.",
            log=log,
        )
        return

    if wants_people:
        if not await require_admin_in_dm("Список тех, кто запустил бота, видят только администраторы."):
            return
        await _send_bot_users_list(api, chat_id, user.get("id"), tz, reply, log=log)
        return

    if wants_check:
        if not await require_admin_in_dm("Проверять, у кого запущен бот, могут только администраторы."):
            return
        if not _start_bot_users_job(
            background_tasks, lambda: _check_bot_users(api, chat_id, user.get("id"), entry, log=log),
        ):
            await reply(BOT_USERS_JOB_BUSY_TEXT)
        return

    if wants_admins:
        if not await require_admin_in_dm("Писать админам через бота могут только администраторы."):
            return
        await _start_announcement_draft(
            vote_chat_flows, reply, telethon_client, chat_id, user, entry, ADMIN_NOTICE_SYSTEM,
            "Что отправить админам? Ответь на это сообщение текстом -- или картинкой "
            "(подпись по желанию). Перед отправкой покажу, как это будет выглядеть.",
            log=log,
        )
        return

    if wants_image:
        if not await require_admin_in_dm("Рендерить картинку итогов могут только администраторы."):
            return
        polls = voting.page_polls(entry)
        if not polls:
            await reply("Голосование ещё не создано -- нечего рисовать. Сначала /vote собрать.")
            return
        # The month's rounds are three votes on the page at once, but one contest: ONE
        # picture with a section per round. A week voted in beside them gets its own.
        rounds = [poll for poll in polls if poll.round]
        others = [poll for poll in polls if not poll.round]
        if len(rounds) > 1:
            await _send_month_image(api, reply, chat_id, message, entry, rounds, image_columns, log=log)
        else:
            others = polls
        for poll in others:
            await _send_vote_image(api, reply, chat_id, message, entry, poll, image_columns,
                                   named=len(polls) > 1, log=log)
        return

    # Bare "/vote": the actual ballot, for everyone -- an administrator gets this too,
    # unless they specifically asked for "выбрать". An administrator's bare /vote is also
    # a status/control panel: current standings and a button per command, rather than just
    # the vote button, since they're the one who has four subcommands to remember. The
    # written-out command list that used to sit here is gone: the buttons below say the
    # same thing and do it in one tap.
    if is_private:
        admin_chat_id = await _resolve_chat_id(telethon_client, entry, {}, log=log)
        is_manager = admin_chat_id is not None and await _can_manage_chat(api, admin_chat_id, user, entry)
        if is_manager:
            text = _vote_status_text(entry)
            # The one place an administrator looks every week, so a history that the next
            # deploy would wipe is said here, above the standings.
            warning = storage.persistence_warning()
            if warning:
                text = f"{warning}\n\n{text}"
            admin_user_id = user.get("id")
            await reply(
                text,
                reply_markup={"inline_keyboard": [
                    [
                        {"text": VOTE_OPEN_BUTTON_TEXT, "web_app": {"url": page_url}},
                        {"text": "🛠 Модерация", "web_app": {"url": f"{page_url}?mode=admin"}},
                    ],
                    # Here too, so an administrator can see exactly what a voter is sent
                    # and pass the page on to anybody whose Telegram will not open it.
                    *_vote_browser_row(cfg),
                    # "Собрать все заявки" asks for the days first (the date picker);
                    # "Добавить новые" reads the fixed two-week window and stops at the
                    # newest work already collected (see VOTE_ADD_NEW_WORDS).
                    [
                        {
                            "text": "🔄 Собрать все заявки",
                            "callback_data": _vote_action_callback_data("collect", chat_id, admin_user_id),
                        },
                        {
                            "text": "➕ Добавить новые",
                            "callback_data": _vote_action_callback_data("collectnew", chat_id, admin_user_id),
                        },
                    ],
                    [
                        {
                            "text": "📣 Объявление",
                            "callback_data": _vote_action_callback_data("chat", chat_id, admin_user_id),
                        },
                        # The month's three rounds, from the weeks' medallists (/vote месяц).
                        *([{
                            "text": "🏅 Итоги месяца",
                            "callback_data": _vote_action_callback_data("month", chat_id, admin_user_id),
                        }] if vote_monthly is not None else []),
                    ],
                    [
                        # Who would get "📣 Объявление" → "📬 Всем в личку" (bot_users.py).
                        # "/vote админам" has no button here on purpose: it is typed.
                        {
                            "text": "👥 Кто активировал бота",
                            "callback_data": _vote_action_callback_data("people", chat_id, admin_user_id),
                        },
                    ],
                    [
                        {
                            "text": "🖼 Картинка 3 в ряд",
                            "callback_data": _vote_action_callback_data("image", chat_id, admin_user_id),
                        },
                        {
                            "text": "🖼 4 в ряд",
                            "callback_data": _vote_action_callback_data("image4", chat_id, admin_user_id),
                        },
                    ],
                    [
                        # A web_app button, not a callback: cropping is a page, and this is
                        # a DM, which is the only place Telegram allows one (see the
                        # docstring). It renders and delivers the picture itself, so it is
                        # the картинка buttons with a framing step in front of them.
                        {"text": "✂️ Кадрировать и выгрузить", "web_app": {"url": f"{page_url}/board"}},
                    ],
                    # Where every closed vote ends up (see _record_vote_in_hall).
                    *([[{"text": HALL_OPEN_BUTTON_TEXT, "web_app": {"url": _hall_page_url(cfg)}}]]
                      if _hall_page_url(cfg) else []),
                    [
                        {
                            "text": "🗑 Очистить",
                            "callback_data": _vote_action_callback_data("clear", chat_id, admin_user_id),
                        },
                    ],
                    # Every other management command, the broadcast among them (admin_menu).
                    [admin_menu.entry_button()],
                ]},
            )
        else:
            # The page's address is in the text as well as behind the button: when the
            # Mini App will not open, Telegram's own in-app browser is often the next thing
            # that fails, and a link that can be long-pressed and copied into a real
            # browser is the way out of both.
            browser_url = _vote_browser_url(cfg)
            await reply(
                _vote_heading(entry) + ":" + (
                    f"\n\nЕсли кнопка не открывается -- проголосуйте в браузере: {browser_url}"
                    if browser_url else ""
                ),
                reply_markup={"inline_keyboard": [
                    [{"text": VOTE_OPEN_BUTTON_TEXT, "web_app": {"url": page_url}}],
                    *_vote_browser_row(cfg),
                ]},
            )
        return

    # In a group: a plain url button, since a web_app button is private-chat only. Where
    # that url goes -- the Mini App itself or the DM -- is _vote_group_button_url's call,
    # so the wording follows it rather than promising a trip through the DM that a
    # configured Direct Link Mini App no longer needs.
    group_url = _vote_group_button_url(cfg, bot_username)
    if not group_url:
        await reply("Открой голосование в личке с ботом.")
        return
    # Deliberately kept in the chat, unlike the stats replies this codebase otherwise
    # sweeps away as noise -- people need to be able to find the vote announcement later,
    # so it is never scheduled for auto-delete. One button only, like the posted
    # announcement: the owner wants nothing in the group but the vote itself, so "Если Бот
    # не работает" stays in the DM, where this button leads anyway.
    await reply(
        f"{_vote_heading(entry)}:" if cfg.vote_miniapp_short_name
        else f"{_vote_heading(entry)} -- открывается в личке с ботом:",
        reply_markup={"inline_keyboard": [
            [{"text": VOTE_OPEN_BUTTON_TEXT, "url": group_url}],
        ]},
    )
    # background_tasks is now unused in this function, but stays a required parameter --
    # callers (handle_vote_action_callback, _dispatch_update) pass it positionally.


async def handle_vote_chat_text_input(
    api: TelegramBotAPI,
    cfg,
    message: dict,
    vote_chat_flows: dict[str, dict],
    log=print,
    background_tasks: set | None = None,
) -> bool:
    """Consumes "/vote chat"'s force-reply and asks where the finished announcement should
    go -- the main chat, the second group (VOTE_ANNOUNCE_EXTRA_CHAT), or both. Nothing is
    posted here: the draft is parked in its own flow and
    handle_vote_chat_destination_callback sends it once a destination button is pressed,
    which is why this is the one force-reply flow in this file that does NOT pop its entry
    on the reply.

    The reply can be text, a picture with a caption, or an album. The text keeps the
    formatting the admin's app put on it and has typed Markdown converted (tg_markdown):
    reading only the bare text used to drop every hidden link's address. Before the
    destination buttons comes a preview -- the announcement itself, exactly as it will be
    posted -- so a link that did not come out is seen in the DM, not in the group. An
    album's pictures arrive one message each; the first waits ANNOUNCE_ALBUM_SETTLE_SECONDS
    in `background_tasks` for the rest, and those are added to the same draft.

    Returns True once this message belonged to a pending draft, so the caller stops
    treating it as ordinary chat input -- same contract as handle_badge_text_input/
    handle_cabinet_text_input/handle_button_builder_text_input.
    """
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    replied_to = (message.get("reply_to_message") or {}).get("message_id")
    album = message.get("media_group_id")
    found = next(
        (
            (flow_id, flow)
            for flow_id, flow in vote_chat_flows.items()
            if flow.get("chat_id") == chat_id
            and flow.get("user_id") == actor.get("id")
            and (
                flow.get("prompt_message_id") == replied_to
                # The album's other pictures belong to the draft whether or not each one
                # carries the reply.
                or (album is not None and flow.get("media_group_id") == album)
            )
            and time.monotonic() - flow["created_at"] <= VOTE_CHAT_FLOW_TTL_SECONDS
        ),
        None,
    )
    if found is None:
        return False
    flow_id, flow = found
    if flow.get("system") == ADMIN_NOTICE_SYSTEM:
        # "/vote админам" shares the draft convention but takes a picture as well as text,
        # and goes to a preview rather than a destination picker.
        await _take_admin_notice(api, message, flow_id, flow, vote_chat_flows, log=log)
        return True

    if album is not None and flow.get("media_group_id") == album:
        _add_album_picture(flow, message, log=log)
        return True

    raw_text = message.get("text") or message.get("caption") or ""
    system = flow.get("system") or "vote"

    async def say(body: str) -> None:
        await api.send_message(chat_id, body, reply_to_message_id=message["message_id"], parse_mode=None)

    if raw_text.strip().lower() in ("/cancel", "отмена"):
        vote_chat_flows.pop(flow_id, None)
        await say("Черновик отменён.")
        return True
    if not await _may_post_draft(api, flow, actor):
        vote_chat_flows.pop(flow_id, None)
        return True  # silently dropped, same as badge_flows -- admin status changed mid-flow
    if flow.get("awaiting") == "buttons":
        # A broadcast's second answer: its link buttons, not its text.
        await _take_broadcast_buttons(api, cfg, message, flow_id, flow, vote_chat_flows, log=log)
        return True
    photo = _largest_photo_id(message)
    if _has_other_media(message):
        # A file, a video, a sticker: posting only its caption would quietly lose the
        # very thing the admin attached.
        vote_chat_flows.pop(flow_id, None)
        await say(
            "Такое не отправить: пришли текст или картинку (фото, не файлом). "
            f"Начни заново: {_announce_restart_hint(system)}"
        )
        return True
    if not raw_text.strip() and photo is None:
        vote_chat_flows.pop(flow_id, None)
        await say("Пустой текст -- объявление не отправлено.")
        return True

    # Which system asked for the draft decides where its button goes; "vote" is the default
    # so a flow written before the arena existed still means what it did. A broadcast has
    # no page to lead to: its buttons are the admin's own.
    if system != BROADCAST_SYSTEM and not (_arena_page_url(cfg) if system == "arena" else _vote_page_url(cfg)):
        vote_chat_flows.pop(flow_id, None)
        await say(
            "Арена не настроена -- некуда вести кнопку." if system == "arena"
            else "Голосование не настроено -- некуда вести кнопку."
        )
        return True

    text, entities, _ = _draft_content(message)
    flow.update(
        text=text, entities=entities, photos=[photo] if photo else [],
        source_message_id=message["message_id"], offered=True,
        # The next step gets the full TTL of its own: the clock so far measured how long
        # the admin took to write the text, which says nothing about how long they need to
        # decide where it goes.
        created_at=time.monotonic(),
    )
    for key in ("media_group_id", "album", "album_caption_taken", "keyboard", "awaiting"):
        flow.pop(key, None)
    if system == BROADCAST_SYSTEM:
        # The buttons come between the text and the preview: the preview is the promise of
        # what goes out, so it has to show them.
        offer = lambda: _ask_broadcast_buttons(api, flow_id, flow, vote_chat_flows, log=log)  # noqa: E731
    else:
        offer = lambda: _offer_announcement(api, cfg, flow_id, flow, vote_chat_flows, log=log)  # noqa: E731
    if album is not None and photo is not None:
        _start_album(flow, message, photo, caption_taken=bool(text))
        _wait_for_album(flow_id, flow, vote_chat_flows, offer, background_tasks, log=log)
        return True
    await offer()
    return True


async def _offer_announcement(api: TelegramBotAPI, cfg, flow_id: str, flow: dict,
                              vote_chat_flows: dict[str, dict], log=print) -> None:
    """Shows the admin the announcement exactly as it will be posted, then asks where it
    goes. A preview Telegram refuses (a link it does not accept, a text over its limit)
    ends the draft here, with Telegram's reason, before anything reaches a group."""
    chat_id = flow["chat_id"]
    reply_to = flow.get("source_message_id")
    system = flow.get("system") or "vote"

    if system == BROADCAST_SYSTEM:
        keyboard = flow.get("keyboard")
    else:
        preview_button = _announce_dm_button(cfg, system)
        if preview_button is None:
            vote_chat_flows.pop(flow_id, None)
            await api.send_message(chat_id, "Голосование не настроено -- некуда вести кнопку.", parse_mode=None)
            return
        keyboard = _announce_keyboard(preview_button)
    try:
        await _post_announcement(api, chat_id, _announcement_steps(flow, keyboard))
    except Exception as e:  # noqa: BLE001 -- Telegram's reason goes back to the admin
        vote_chat_flows.pop(flow_id, None)
        log(f"[bot_listener] the announcement's preview was refused: {e}")
        try:
            await api.send_message(
                chat_id,
                f"Telegram не принял объявление: {e}\nПоправь и начни заново: {_announce_restart_hint(system)}",
                reply_to_message_id=reply_to, parse_mode=None,
            )
        except Exception as report_error:  # noqa: BLE001
            log(f"[bot_listener] failed to report the refused preview: {report_error}")
        return

    destinations = [[{
        "text": "📣 В чат", "callback_data": _vote_chat_dest_callback_data("main", flow_id),
    }]]
    # The second group only appears when it's configured -- offering "В оба" with nothing
    # on the other side would be a button whose only possible outcome is an error.
    if cfg.vote_announce_extra_chat:
        destinations[0].append({
            "text": "🎨 В Папку художников",
            "callback_data": _vote_chat_dest_callback_data("extra", flow_id),
        })
        destinations.append([{
            "text": "📣 В оба", "callback_data": _vote_chat_dest_callback_data("both", flow_id),
        }])
    # Everybody who has the bot started, each in their own DM. The count is on the button
    # so the admin sees the reach before tapping; the tap still asks once more.
    destinations.append([{
        "text": f"📬 Всем в личку ({await _bot_users_active_count(log=log)})",
        "callback_data": _vote_chat_dest_callback_data("dm", flow_id),
    }])
    destinations.append([{
        "text": "Отмена", "callback_data": _vote_chat_dest_callback_data("cancel", flow_id),
    }])

    flow["created_at"] = time.monotonic()
    question = (
        "Куда отправить рассылку? Выше -- как она будет выглядеть." if system == BROADCAST_SYSTEM
        else "Куда отправить объявление? Выше -- как оно будет выглядеть."
    )
    try:
        await api.send_message(
            chat_id, question,
            reply_to_message_id=reply_to, parse_mode=None,
            reply_markup={"inline_keyboard": destinations},
        )
    except Exception as e:
        log(f"[bot_listener] failed to offer the vote announcement destinations: {e}")
        vote_chat_flows.pop(flow_id, None)
        return
    photos = len(flow.get("photos") or [])
    buttons = sum(len(row) for row in (flow.get("keyboard") or {}).get("inline_keyboard", []))
    log(
        f"[bot_listener] user {flow.get('user_id')} drafted a {system} announcement "
        f"({len(flow.get('text') or '')} chars, {len(flow.get('entities') or [])} entities, {photos} pictures"
        + (f", {buttons} buttons)" if system == BROADCAST_SYSTEM else ")")
    )


def _vote_chat_dest_callback_data(destination: str, flow_id: str) -> str:
    return f"{VOTE_CHAT_DEST_CALLBACK_PREFIX}:{destination}:{flow_id}"


def _parse_vote_chat_dest_callback(data: str) -> tuple[str, str] | None:
    parts = (data or "").split(":")
    if (
        len(parts) != 3
        or parts[0] != VOTE_CHAT_DEST_CALLBACK_PREFIX
        or parts[1] not in VOTE_CHAT_DESTINATIONS
        or not parts[2]
    ):
        return None
    return parts[1], parts[2]


async def handle_vote_chat_destination_callback(
    api: TelegramBotAPI,
    cfg,
    callback: dict,
    vote_chat_flows: dict[str, dict],
    bot_username: str | None,
    log=print,
    background_tasks: set | None = None,
) -> None:
    """Posts a drafted "/vote chat" announcement once the admin picks where it goes, or
    drops it on "Отмена". Either way the flow is finished with here -- this is where the
    entry handle_vote_chat_text_input deliberately left alive gets popped.

    Each destination is its own send, with its own try/except: two groups are two Bot API
    calls, and a bot that has been kicked from one of them must still get the announcement
    into the other rather than failing the whole thing. The report back to the admin names
    both sides so a silent half-delivery is impossible.

    "📬 Всем в личку" ("dm") is the exception to finishing here: it only asks whether to
    send to that many people, and keeps the draft for the answer ("dmyes" or "cancel").
    The mailing itself runs in `background_tasks` -- hundreds of messages at Telegram's
    pace would otherwise hold up every other update -- or is awaited when none is given.
    """
    parsed = _parse_vote_chat_dest_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    destination, flow_id = parsed

    flow = vote_chat_flows.get(flow_id)
    if flow is None or time.monotonic() - flow["created_at"] > VOTE_CHAT_FLOW_TTL_SECONDS:
        vote_chat_flows.pop(flow_id, None)
        hint = _announce_restart_hint((flow or {}).get("system")) if flow else "/vote chat или /broadcast"
        await api.answer_callback_query(callback["id"], text=f"Черновик устарел -- начни заново: {hint}")
        return
    clicker = callback.get("from") or {}
    if clicker.get("id") != flow.get("user_id"):
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    # Answered before anything else that talks to Telegram: posting into two groups is two
    # round trips plus the re-verification below, and a button that waits for all of them
    # sits spinning on the presser's screen for the whole time.
    await api.answer_callback_query(callback["id"])

    dm_chat_id = flow["chat_id"]

    async def report(text: str, reply_markup=None) -> None:
        try:
            await api.send_message(dm_chat_id, text, parse_mode=None, reply_markup=reply_markup)
        except Exception as e:
            log(f"[bot_listener] failed to report the vote announcement result: {e}")

    is_broadcast = flow.get("system") == BROADCAST_SYSTEM
    if destination in ("buttons", "nobuttons"):
        # A broadcast's question between its text and its preview. Only while it is still
        # open: once the preview is out, a second press would draw a second one.
        if is_broadcast and flow.get("awaiting") in ("choice", "buttons"):
            await _choose_broadcast_buttons(api, cfg, destination, flow_id, flow, vote_chat_flows, log=log)
        return

    if destination == "dm":
        # Nothing is sent yet: the draft lives on, with a fresh TTL, for the answer.
        flow["created_at"] = time.monotonic()
        count = await _bot_users_active_count(log=log)
        if not count:
            await report(
                "В списке пока никого: бот ещё не знает, у кого он запущен. Открой "
                "/vote → «👥 Кто активировал бота» → «🔍 Проверить всех из чата» -- и "
                "выбери «📬 Всем в личку» ещё раз. Черновик пока жив."
            )
            return
        what = (
            "Каждый получит её такой, как в превью выше."
            if is_broadcast else
            "Каждый получит его таким, как в превью выше, с кнопкой голосования."
        )
        await report(
            f"Разослать {'эту рассылку' if is_broadcast else 'это объявление'} в личку {count} "
            f"{_ru_people(count)}, у которых запущен бот? {what} Отменить разосланное будет нельзя.",
            reply_markup={"inline_keyboard": [
                [{"text": f"✅ Да, разослать ({count})",
                  "callback_data": _vote_chat_dest_callback_data("dmyes", flow_id)}],
                [{"text": "Отмена", "callback_data": _vote_chat_dest_callback_data("cancel", flow_id)}],
            ]},
        )
        return
    vote_chat_flows.pop(flow_id, None)

    if destination == "cancel":
        await report("Рассылка отменена." if is_broadcast else "Объявление отменено.")
        return
    # Re-checked against the tapper even though only they could see the button, the same
    # belt-and-suspenders check every other confirm flow in this file does -- admin status
    # can have been taken away between writing the text and choosing a destination.
    if not await _may_post_draft(api, flow, clicker):
        await report("Публиковать объявление могут только администраторы.")
        return

    if destination == "dmyes":
        if is_broadcast:
            keyboard = flow.get("keyboard")
        else:
            # A web_app button, unlike the group posts below: every message here lands in
            # a private chat, the one place Telegram allows one, and it opens the page
            # directly.
            button = _announce_dm_button(cfg, flow.get("system") or "vote")
            if button is None:
                await report("Голосование не настроено -- некуда вести кнопку.")
                return
            keyboard = _announce_keyboard(button)
        mailing = lambda: _mail_bot_users(  # noqa: E731 -- built only if the job starts
            api, dm_chat_id, _announcement_steps(flow, keyboard), log=log,
        )
        if background_tasks is None:
            await mailing()
        elif not _start_bot_users_job(background_tasks, mailing):
            await report(
                f"{BOT_USERS_JOB_BUSY_TEXT} Черновик сброшен -- начни заново: "
                f"{_announce_restart_hint(flow.get('system'))}"
            )
        log(f"[bot_listener] {clicker.get('username') or clicker.get('id')} started a DM mailing")
        return

    if is_broadcast:
        # The admin's own link buttons, or none: url buttons go into a group as they are.
        steps = _announcement_steps(flow, flow.get("keyboard"))
    else:
        # A url button, never web_app: every destination here is a group, and Telegram
        # accepts a web_app button only in a private chat (see _vote_group_button_url).
        button = _announce_button(cfg, bot_username, flow.get("system") or "vote")
        if button is None:
            await report("Не удалось собрать кнопку голосования -- неизвестно имя бота.")
            return
        # One button only: the owner wants the posted announcement without "Если Бот не
        # работает" -- the browser page stays on the voter's DM and the admin panel.
        steps = _announcement_steps(flow, _announce_keyboard(button))

    targets: list[tuple[str, object]] = []
    if destination in ("main", "both"):
        targets.append(("основной чат", flow.get("admin_chat_id")))
    if destination in ("extra", "both") and cfg.vote_announce_extra_chat:
        targets.append(("Папка художников", cfg.vote_announce_extra_chat))

    posted: list[str] = []
    failed: list[str] = []
    for label, target in targets:
        if target is None:
            failed.append(f"{label} (чат не определён)")
            continue
        try:
            # Never scheduled for auto-delete, unlike the stats replies this codebase
            # sweeps away as noise: an announcement whose whole purpose is to be come back
            # to and voted from is the one message that has to still be there tomorrow.
            await _post_announcement(api, target, steps)
        except Exception as e:
            log(f"[bot_listener] failed to post the vote announcement to {label}: {e}")
            failed.append(f"{label} ({e})")
        else:
            posted.append(label)

    if not targets:
        await report("Некуда отправлять: второй чат не настроен (VOTE_ANNOUNCE_EXTRA_CHAT).")
        return
    lines = []
    if posted:
        lines.append(("Рассылка отправлена: " if is_broadcast else "Объявление опубликовано: ")
                     + ", ".join(posted) + ".")
    if failed:
        lines.append("Не получилось отправить: " + "; ".join(failed))
    await report("\n".join(lines))
    log(
        f"[bot_listener] {clicker.get('username') or clicker.get('id')} posted a vote "
        f"announcement to {destination}: {len(posted)} ok, {len(failed)} failed"
    )


async def _may_post_draft(api: TelegramBotAPI, flow: dict, user: dict | None) -> bool:
    """The draft's gate, asked again at every step that can send it. An announcement is
    for whoever may run the vote (_can_manage_chat, badge delegates included); a broadcast
    carries anything at all, so only real chat administrators and the owner."""
    if flow.get("system") == BROADCAST_SYSTEM:
        if flow.get("admin_chat_id") is None:
            return _is_privileged_username(user)
        return await _is_chat_admin_or_privileged(api, flow["admin_chat_id"], user)
    return await _can_manage_chat(api, flow["admin_chat_id"], user, flow.get("entry"))


async def handle_broadcast_command(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    entry: str | None,
    admin_chat_id: int | None,
    vote_chat_flows: dict[str, dict] | None,
    log=print,
) -> None:
    """/broadcast -- opens the draft (see broadcast.py). DM-only; the dispatcher has
    already made sure of that. Real chat administrators and the owner only."""
    chat_id = message["chat"]["id"]
    user = message.get("from") or {}

    async def reply(text: str, reply_markup=None):
        try:
            return await api.send_message(
                chat_id, text, reply_to_message_id=message.get("message_id"),
                reply_markup=reply_markup, parse_mode=None,
            )
        except Exception:
            log(f"[bot_listener] failed to answer /broadcast:\n{traceback.format_exc()}")
            return None

    if entry is None or admin_chat_id is None:
        await reply("Основной чат не настроен.")
        return
    if not await _is_chat_admin_or_privileged(api, admin_chat_id, user):
        await reply("Рассылку могут делать только администраторы чата.")
        return
    await _start_announcement_draft(
        vote_chat_flows, reply, telethon_client, chat_id, user, entry, BROADCAST_SYSTEM,
        "📬 Рассылка. Что отправить? Ответь на это сообщение текстом -- можно с картинкой "
        "или альбомом. Ссылки и форматирование сохранятся, Markdown тоже работает: "
        "[текст](ссылка), **жирный**, __курсив__. Кнопку голосования не добавлю; свои "
        "кнопки-ссылки -- следующим шагом. Перед отправкой покажу, как это будет выглядеть.",
        log=log,
    )


async def _ask_broadcast_buttons(api: TelegramBotAPI, flow_id: str, flow: dict,
                                 vote_chat_flows: dict[str, dict], log=print) -> None:
    """A broadcast's text is in: buttons under it, or none?"""
    flow["awaiting"] = "choice"
    flow["created_at"] = time.monotonic()
    try:
        await api.send_message(
            flow["chat_id"], "Добавить под рассылкой кнопки-ссылки?",
            reply_to_message_id=flow.get("source_message_id"), parse_mode=None,
            reply_markup={"inline_keyboard": [
                [
                    {"text": "🔗 Добавить кнопки",
                     "callback_data": _vote_chat_dest_callback_data("buttons", flow_id)},
                    {"text": "➡️ Без кнопок",
                     "callback_data": _vote_chat_dest_callback_data("nobuttons", flow_id)},
                ],
                [{"text": "Отмена", "callback_data": _vote_chat_dest_callback_data("cancel", flow_id)}],
            ]},
        )
    except Exception as e:  # noqa: BLE001
        log(f"[bot_listener] failed to ask for the broadcast's buttons: {e}")
        vote_chat_flows.pop(flow_id, None)


async def _ask_for_button_lines(api: TelegramBotAPI, flow: dict, lead: str,
                                reply_to: int | None = None, log=print) -> bool:
    """The force-reply the buttons are typed into. The draft now waits on THIS message."""
    try:
        prompt = await api.send_message(
            flow["chat_id"],
            f"{lead}\n\n{broadcast.FORMAT_HELP}\n\n"
            "Ответь на это сообщение. «нет» -- без кнопок, «отмена» -- выйти.",
            reply_to_message_id=reply_to, parse_mode=None,
            reply_markup={"force_reply": True, "selective": True},
        )
    except Exception as e:  # noqa: BLE001
        log(f"[bot_listener] failed to ask for the broadcast's button lines: {e}")
        return False
    flow["awaiting"] = "buttons"
    flow["prompt_message_id"] = (prompt or {}).get("message_id")
    flow["created_at"] = time.monotonic()
    return True


async def _choose_broadcast_buttons(api: TelegramBotAPI, cfg, choice: str, flow_id: str, flow: dict,
                                    vote_chat_flows: dict[str, dict], log=print) -> None:
    """«🔗 Добавить кнопки» asks for them; «➡️ Без кнопок» goes straight to the preview."""
    if choice == "buttons":
        if not await _ask_for_button_lines(api, flow, "🔗 Кнопки под рассылкой.", log=log):
            vote_chat_flows.pop(flow_id, None)
        return
    flow["keyboard"] = None
    flow.pop("awaiting", None)
    await _offer_announcement(api, cfg, flow_id, flow, vote_chat_flows, log=log)


async def _take_broadcast_buttons(api: TelegramBotAPI, cfg, message: dict, flow_id: str, flow: dict,
                                  vote_chat_flows: dict[str, dict], log=print) -> None:
    """The reply to the buttons prompt. A line that does not parse asks again, with what was
    wrong, rather than ending the draft: the text above it is the part that took work."""
    raw = message.get("text") or message.get("caption") or ""
    if broadcast.wants_no_buttons(raw):
        flow["keyboard"] = None
    else:
        try:
            rows = broadcast.parse_buttons(raw)
        except broadcast.ButtonsError as e:
            if not await _ask_for_button_lines(api, flow, f"⚠️ {e}", message.get("message_id"), log=log):
                vote_chat_flows.pop(flow_id, None)
            return
        flow["keyboard"] = {"inline_keyboard": rows}
    flow.pop("awaiting", None)
    await _offer_announcement(api, cfg, flow_id, flow, vote_chat_flows, log=log)


# ------------------------------------------------------------- who has the bot started
#
# The /vote panel's "👥 Кто активировал бота", the "📬 Всем в личку" mailing and the
# check that fills the list (bot_users.py keeps it). The mailing and the check are long
# runs at Telegram's pace, so they go to background tasks, one at a time: two at once
# would share the same flood limit and both crawl.

BOT_USERS_JOB_BUSY_TEXT = "Уже идёт рассылка или проверка -- дождись, пока она закончится."
_BOT_USERS_JOBS: set[str] = set()


def _ru_people(count: int) -> str:
    """Dative, after a number: "1 человеку", "5 людям"."""
    return "человеку" if count % 10 == 1 and count % 100 != 11 else "людям"


async def _note_bot_user(user: dict | None, log=print) -> None:
    """Somebody did something in the bot's DM, so they have it started. Answered from
    memory when nothing is new -- the common case, every message after the first of the
    day -- and only otherwise handed to a thread, since that is a disk write. Never
    raises: the list is a side note to whatever they actually came to do."""
    if not user or user.get("is_bot") or user.get("id") is None:
        return
    registry = bot_users.registry()
    if registry.is_current(user):
        return
    try:
        await asyncio.to_thread(registry.note_seen, user)
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not note {user.get('id')}: {e}")


async def _note_bot_member_update(update: dict, log=print) -> None:
    """A my_chat_member update: in a DM, somebody blocking or unblocking the bot."""
    try:
        status = await asyncio.to_thread(bot_users.registry().note_member_update, update)
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not note a block/unblock: {e}")
        return
    if status:
        user = update.get("from") or {}
        log(f"[bot_users] {user.get('username') or user.get('id')} is now {status}")


async def _bot_users_active_count(log=print) -> int:
    try:
        return (await asyncio.to_thread(bot_users.registry().counts))[bot_users.ACTIVE]
    except Exception as e:  # noqa: BLE001 -- a count on a button is never worth failing over
        log(f"[bot_users] could not count the list: {e}")
        return 0


def _start_bot_users_job(background_tasks: set, make_job) -> bool:
    """Start `make_job()` as a background task unless a mailing or a check is already
    running. Returns whether it started. `make_job` is a factory, so a refused job never
    creates a coroutine that is then left unawaited."""
    if "mailing" in _BOT_USERS_JOBS:
        return False
    _BOT_USERS_JOBS.add("mailing")

    async def run():
        try:
            await make_job()
        finally:
            _BOT_USERS_JOBS.discard("mailing")

    task = asyncio.create_task(run())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return True


def _announce_dm_button(cfg, system: str) -> dict | None:
    """The announcement's one button in a DM: the page itself, as a web_app button --
    which a private chat allows and a group does not (see _announce_button)."""
    if system == "arena":
        url = _arena_page_url(cfg)
        return {"text": ARENA_OPEN_BUTTON_TEXT, "web_app": {"url": url}} if url else None
    url = _vote_page_url(cfg)
    return {"text": VOTE_OPEN_BUTTON_TEXT, "web_app": {"url": url}} if url else None


def _bot_users_progress(api: TelegramBotAPI, chat_id, message_id, label: str, every: int = 25, log=print):
    """A deliver() progress callback that rewrites one status message every `every`
    people -- not after each, which would be an edit per send and half the flood limit."""
    async def progress(done: int, total: int) -> None:
        if message_id is None or done == total or done % every:
            return
        try:
            await api.edit_message_text(chat_id, message_id, f"{label}: {done} из {total}…")
        except Exception as e:  # noqa: BLE001
            log(f"[bot_users] could not update the progress message: {e}")
    return progress


async def _finish_status(api: TelegramBotAPI, chat_id, message_id, text: str, reply_markup=None,
                         log=print) -> None:
    """The final word of a run: in place of the progress message, or as a new one."""
    try:
        if message_id is not None:
            await api.edit_message_text(chat_id, message_id, text, reply_markup=reply_markup)
        else:
            await api.send_message(chat_id, text, parse_mode=None, reply_markup=reply_markup)
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not report the result: {e}")


async def _mail_bot_users(api: TelegramBotAPI, dm_chat_id, steps: list, log=print) -> "bot_users.Delivery":
    """Send the announcement (_announcement_steps) to everybody whose bot is started, then
    write down what came back (who turned out to have blocked it since) in one store
    write, and report."""
    registry = bot_users.registry()
    recipients = [p.user_id for p in await asyncio.to_thread(registry.people, bot_users.ACTIVE)]
    status = None
    try:
        status = await api.send_message(
            dm_chat_id, f"📬 Рассылаю объявление: 0 из {len(recipients)}…", parse_mode=None,
        )
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not post the mailing's progress message: {e}")
    status_id = (status or {}).get("message_id")

    # How many of the steps each person already has. deliver() retries a person after a
    # flood wait, and an album that went out before the wait must not go out again.
    sent_steps: dict[str, int] = {}

    async def send(user_id: str) -> None:
        await _post_announcement(
            api, int(user_id), steps, sent_steps.get(user_id, 0),
            on_step=lambda done: sent_steps.__setitem__(user_id, done),
        )

    result = await bot_users.deliver(
        recipients, send,
        progress=_bot_users_progress(api, dm_chat_id, status_id, "📬 Рассылаю объявление", log=log),
    )
    try:
        await asyncio.to_thread(registry.record_outcomes, result.outcomes)
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not record the mailing's outcomes: {e}")

    lines = [f"📬 Рассылка закончена: доставлено {result.delivered} из {result.total}."]
    blocked = result.count(bot_users.BLOCKED)
    gone = result.count(bot_users.GONE)
    never = result.count(bot_users.NEVER)
    if blocked:
        lines.append(f"⛔ Заблокировали бота: {blocked} -- теперь они в списке заблокировавших.")
    if gone:
        lines.append(f"🗑 Удалили аккаунт: {gone}.")
    if never:
        lines.append(f"Бот у них больше не запущен: {never} -- убраны из списка.")
    if result.errors:
        example = next(iter(result.errors.values()))
        lines.append(f"Не дошло по другой причине: {len(result.errors)} (например: {example}).")
    await _finish_status(api, dm_chat_id, status_id, "\n".join(lines), log=log)
    log(
        f"[bot_users] mailing: {result.delivered}/{result.total} delivered, {blocked} blocked, "
        f"{gone} gone, {never} never started, {len(result.errors)} other errors"
    )
    return result


def _bot_user_candidates(entry: str, log=print) -> dict[str, dict]:
    """Everybody the bot could have a DM with, as {user_id: {"name", "username"}}: whoever
    it has seen in the chat (the stats), whoever voted, and whoever is on the list already.
    Blocking -- reads every recorded day -- so it runs in a worker thread."""
    people: dict[str, dict] = {}
    try:
        for key, person in stats.aggregate_all_time(entry).items():
            user_id = str(getattr(person, "user_id", None) or key)
            if not user_id.isdigit():
                continue
            name = getattr(person, "display_name", "") or ""
            people[user_id] = {
                "name": "" if name == "Unknown" else name,
                "username": getattr(person, "username", "") or "",
            }
    except Exception as e:  # noqa: BLE001 -- the other sources still count
        log(f"[bot_users] could not read the chat's members from the stats: {e}")
    try:
        for week in voting.weekly_vote_records(entry):
            for user_id in week.get("voter_ids") or ():
                if str(user_id).isdigit():
                    people.setdefault(str(user_id), {})
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not read the voters: {e}")
    for person in bot_users.registry().people():
        people.setdefault(person.user_id, {})
    return people


async def _check_bot_users(api: TelegramBotAPI, chat_id, user_id, entry: str, log=print) -> None:
    """"🔍 Проверить всех из чата": asks Telegram, person by person, whether the bot may
    write to them. sendChatAction is the question -- it sends nothing, fails for anybody
    who never pressed Start or has blocked the bot, and says which of the two. The one
    trace it leaves is a second of "печатает…" in the DM of someone who has the bot."""
    status = None
    try:
        status = await api.send_message(
            chat_id, "🔍 Собираю всех, кого бот видел в чате и в голосованиях…", parse_mode=None,
        )
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not post the check's progress message: {e}")
    status_id = (status or {}).get("message_id")

    candidates = await asyncio.to_thread(_bot_user_candidates, entry, log)

    async def ask(candidate_id: str) -> None:
        await api.send_chat_action(int(candidate_id), "typing")

    result = await bot_users.deliver(
        candidates, ask,
        progress=_bot_users_progress(api, chat_id, status_id, "🔍 Проверяю", log=log),
    )
    registry = bot_users.registry()
    try:
        await asyncio.to_thread(registry.record_outcomes, result.outcomes, candidates, True)
        counts = await asyncio.to_thread(registry.counts)
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not record the check: {e}")
        counts = {s: result.count(s) for s in bot_users.STATUSES}
    lines = [
        f"🔍 Проверка закончена: проверено {result.total}.",
        f"✅ Бот запущен: {counts[bot_users.ACTIVE]}",
        f"⛔ Заблокировали: {counts[bot_users.BLOCKED]}",
    ]
    if counts[bot_users.GONE]:
        lines.append(f"🗑 Удалили аккаунт: {counts[bot_users.GONE]}")
    lines.append(f"Не запускали бота: {result.count(bot_users.NEVER)}")
    if result.errors:
        lines.append(f"Не удалось проверить: {len(result.errors)} -- их статус не менялся.")
    await _finish_status(
        api, chat_id, status_id, "\n".join(lines),
        reply_markup={"inline_keyboard": [[{
            "text": "👥 Показать список",
            "callback_data": _vote_action_callback_data("people", chat_id, user_id),
        }]]},
        log=log,
    )
    log(f"[bot_users] check: {result.total} asked, {counts}")


def _bot_users_list_text(people: list, checked_at, tz, with_ids: bool = False) -> tuple[str, str]:
    """(the counts on their own, the counts followed by everybody by name)."""
    groups = [
        ("✅ Бот запущен", [p for p in people if p.status == bot_users.ACTIVE]),
        ("⛔ Заблокировали", [p for p in people if p.status == bot_users.BLOCKED]),
        ("🗑 Удалили аккаунт", [p for p in people if p.status == bot_users.GONE]),
    ]
    head = ["👥 Кто активировал бота", ""]
    head += [f"{title}: {len(rows)}" for title, rows in groups if rows or title.startswith(("✅", "⛔"))]
    head.append("")
    if checked_at is not None:
        when = checked_at.astimezone(tz) if tz is not None else checked_at
        head.append(f"Последняя проверка: {when.strftime('%d.%m.%Y %H:%M')}.")
    else:
        head.append(
            "Проверки ещё не было: здесь только те, кто писал боту или жал его кнопки после "
            "обновления. «🔍 Проверить всех из чата» найдёт и тех, кто запускал бота раньше."
        )
    head.append("🔕 Кто замьютил бота -- Telegram боту не сообщает, это узнать нельзя.")
    sections = []
    for title, rows in groups:
        if rows:
            sections.append(f"{title} ({len(rows)}):\n" + "\n".join(
                f"{index}. {p.label()}" + (f" -- id {p.user_id}" if with_ids else "")
                for index, p in enumerate(rows, 1)
            ))
    head_text = "\n".join(head)
    return head_text, head_text + ("\n\n" + "\n\n".join(sections) if sections else "")


async def _send_bot_users_list(api: TelegramBotAPI, chat_id, user_id, tz, reply, log=print) -> None:
    """The list behind "👥 Кто активировал бота": counts and names in one message, or the
    counts in a message and everybody in a file once they no longer fit."""
    registry = bot_users.registry()
    people, checked_at = await asyncio.to_thread(lambda: (registry.people(), registry.checked_at()))
    head, full = _bot_users_list_text(people, checked_at, tz)
    keyboard = {"inline_keyboard": [
        [{"text": "🔍 Проверить всех из чата",
          "callback_data": _vote_action_callback_data("check", chat_id, user_id)}],
        [{"text": "📣 Сделать объявление",
          "callback_data": _vote_action_callback_data("chat", chat_id, user_id)}],
    ]}
    if len(full) <= BOT_USERS_LIST_INLINE_LIMIT:
        await reply(full, keyboard)
        return
    await reply(head + "\n\nВесь список -- в файле ниже.", keyboard)
    _, with_ids = _bot_users_list_text(people, checked_at, tz, with_ids=True)
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bot_users.txt"
            await asyncio.to_thread(path.write_text, with_ids, encoding="utf-8")
            await api.send_document_file(chat_id, path, caption="Кто активировал бота")
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not send the list as a file: {e}")
        await reply("Не получилось отправить список файлом -- смотри логи.")


# ------------------------------------------------------------- a note to the admins


def _vote_admins_callback_data(action: str, flow_id: str) -> str:
    return f"{VOTE_ADMINS_CALLBACK_PREFIX}:{action}:{flow_id}"


def _parse_vote_admins_callback(data: str) -> tuple[str, str] | None:
    parts = (data or "").split(":")
    if (
        len(parts) != 3
        or parts[0] != VOTE_ADMINS_CALLBACK_PREFIX
        or parts[1] not in VOTE_ADMINS_ACTIONS
        or not parts[2]
    ):
        return None
    return parts[1], parts[2]


async def _admin_notice_recipients(api: TelegramBotAPI, admin_chat_id, entry: str | None,
                                   exclude_id, log=print) -> list[dict]:
    """Who "/vote админам" reaches, as [{"id", "label"}]: the main chat's administrators
    (people, not bots) and the members an administrator delegated management to
    (/badgeadmin) -- the same people _can_manage_chat lets onto this panel -- less the
    sender, who sees the preview instead."""
    people: dict[str, str] = {}
    if admin_chat_id is not None:
        try:
            for member in await api.get_chat_administrators(admin_chat_id):
                user = member.get("user") or {}
                if user.get("id") is None or user.get("is_bot"):
                    continue
                people[str(user["id"])] = bot_users.person_label(
                    bot_users.display_name(user), user.get("username"), user["id"],
                )
        except Exception as e:  # noqa: BLE001
            log(f"[bot_listener] could not list the chat's administrators: {e}")
    if entry:
        try:
            for record in await asyncio.to_thread(stats.list_badge_managers, entry):
                user_id = str(record.get("user_id") or "")
                if user_id.isdigit():
                    people.setdefault(user_id, bot_users.person_label(
                        record.get("display_name"), record.get("username"), user_id,
                    ))
        except Exception as e:  # noqa: BLE001
            log(f"[bot_listener] could not read the delegated managers: {e}")
    people.pop(str(exclude_id), None)
    return [{"id": user_id, "label": label} for user_id, label in people.items()]


async def _take_admin_notice(api: TelegramBotAPI, message: dict, flow_id: str, flow: dict,
                             vote_chat_flows: dict[str, dict], log=print) -> None:
    """The answer to "/vote админам"'s prompt: any message -- text, a picture, a picture
    with a caption. It is not retyped: the preview, and later every administrator's copy,
    is copyMessage of the admin's own message, so formatting and picture arrive as they
    were written. The preview carries Отправить/Отмена and the list of who gets it."""
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    text = (message.get("text") or "").strip()

    async def say(body: str) -> None:
        try:
            await api.send_message(chat_id, body, reply_to_message_id=message["message_id"], parse_mode=None)
        except Exception as e:  # noqa: BLE001
            log(f"[bot_listener] failed to answer the admins' note: {e}")

    if text.lower() in ("/cancel", "отмена"):
        vote_chat_flows.pop(flow_id, None)
        await say("Черновик отменён.")
        return
    if not await _can_manage_chat(api, flow.get("admin_chat_id"), actor, flow.get("entry")):
        vote_chat_flows.pop(flow_id, None)
        return
    recipients = await _admin_notice_recipients(
        api, flow.get("admin_chat_id"), flow.get("entry"), actor.get("id"), log=log,
    )
    if not recipients:
        vote_chat_flows.pop(flow_id, None)
        await say("Некому отправлять: кроме тебя администраторов не нашлось.")
        return
    flow.update(
        source_chat_id=chat_id, source_message_id=message["message_id"],
        recipients=recipients, created_at=time.monotonic(),
    )
    await say(
        f"Получат админы ({len(recipients)}): "
        + ", ".join(r["label"] for r in recipients)
        + ".\nВот как это будет выглядеть:"
    )
    try:
        preview = await api.copy_message(
            chat_id, chat_id, message["message_id"],
            reply_markup={"inline_keyboard": [[
                {"text": f"✅ Отправить ({len(recipients)})",
                 "callback_data": _vote_admins_callback_data("send", flow_id)},
                {"text": "Отмена", "callback_data": _vote_admins_callback_data("cancel", flow_id)},
            ]]},
        )
    except Exception as e:  # noqa: BLE001
        vote_chat_flows.pop(flow_id, None)
        log(f"[bot_listener] could not preview the admins' note: {e}")
        await say("Такое сообщение не получится переслать -- пришли текст или картинку. Начни заново: /vote админам")
        return
    flow["preview_message_id"] = (preview or {}).get("message_id")
    log(f"[bot_listener] {actor.get('username') or actor.get('id')} drafted a note to {len(recipients)} admins")


async def handle_vote_admins_callback(api: TelegramBotAPI, callback: dict,
                                      vote_chat_flows: dict[str, dict], log=print) -> None:
    """Отправить/Отмена under the preview of "/vote админам". A handful of people, so the
    copies go out right here rather than in the background; each one that does not arrive
    is named in the report with the reason -- most often that admin never pressed Start."""
    parsed = _parse_vote_admins_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, flow_id = parsed
    flow = vote_chat_flows.get(flow_id)
    if (
        flow is None
        or flow.get("system") != ADMIN_NOTICE_SYSTEM
        or "source_message_id" not in flow
        or time.monotonic() - flow["created_at"] > VOTE_CHAT_FLOW_TTL_SECONDS
    ):
        if flow is not None and flow.get("system") == ADMIN_NOTICE_SYSTEM:
            vote_chat_flows.pop(flow_id, None)
        await api.answer_callback_query(callback["id"], text="Черновик устарел -- начни заново: /vote админам")
        return
    clicker = callback.get("from") or {}
    if clicker.get("id") != flow.get("user_id"):
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    await api.answer_callback_query(callback["id"])
    vote_chat_flows.pop(flow_id, None)
    dm_chat_id = flow["chat_id"]
    if flow.get("preview_message_id") is not None:
        try:
            # The buttons go, so the preview cannot be sent twice.
            await api.edit_message_reply_markup(dm_chat_id, flow["preview_message_id"], None)
        except Exception as e:  # noqa: BLE001
            log(f"[bot_listener] could not take the preview's buttons away: {e}")

    async def report(text: str) -> None:
        try:
            await api.send_message(dm_chat_id, text, parse_mode=None)
        except Exception as e:  # noqa: BLE001
            log(f"[bot_listener] failed to report the admins' note: {e}")

    if action == "cancel":
        await report("Не отправлено.")
        return
    if not await _can_manage_chat(api, flow.get("admin_chat_id"), clicker, flow.get("entry")):
        await report("Писать админам через бота могут только администраторы.")
        return

    recipients = flow.get("recipients") or []
    labels = {r["id"]: r["label"] for r in recipients}

    async def send(user_id: str) -> None:
        await api.copy_message(int(user_id), flow["source_chat_id"], flow["source_message_id"])

    result = await bot_users.deliver([r["id"] for r in recipients], send)
    try:
        await asyncio.to_thread(bot_users.registry().record_outcomes, result.outcomes)
    except Exception as e:  # noqa: BLE001
        log(f"[bot_users] could not record the admins' note outcomes: {e}")

    reasons = {
        bot_users.NEVER: "не запускал бота -- пусть откроет его и нажмёт Start",
        bot_users.BLOCKED: "заблокировал бота",
        bot_users.GONE: "аккаунт удалён",
    }
    lines = [f"📢 Отправлено админам: {result.delivered} из {result.total}."]
    for user_id, outcome in result.outcomes.items():
        if outcome in reasons:
            lines.append(f"— {labels.get(user_id, user_id)}: {reasons[outcome]}")
    for user_id, error in result.errors.items():
        lines.append(f"— {labels.get(user_id, user_id)}: {error}")
    await report("\n".join(lines))
    log(
        f"[bot_listener] {clicker.get('username') or clicker.get('id')} sent a note to admins: "
        f"{result.delivered}/{result.total}"
    )


def _vote_result_callback_data(action: str, flow_id: str) -> str:
    return f"{VOTE_RESULT_CALLBACK_PREFIX}:{action}:{flow_id}"


def _parse_vote_result_callback(data: str) -> tuple[str, str] | None:
    parts = (data or "").split(":")
    if (
        len(parts) != 3
        or parts[0] != VOTE_RESULT_CALLBACK_PREFIX
        or parts[1] not in VOTE_RESULT_ACTIONS
        or not parts[2]
    ):
        return None
    return parts[1], parts[2]


def _vote_result_keyboard(flow_id: str) -> dict:
    """The three buttons every copy of the draft carries. Emoji-free like the results text
    itself: this whole flow speaks in the bot's plain voice."""
    return {"inline_keyboard": [[
        {"text": "Редактировать", "callback_data": _vote_result_callback_data("edit", flow_id)},
        {"text": "Отправить", "callback_data": _vote_result_callback_data("send", flow_id)},
        {"text": "Отмена", "callback_data": _vote_result_callback_data("cancel", flow_id)},
    ]]}


def _vote_results_text(standings: list, places: int | None = None, header: str | None = None) -> str:
    """voting.format_results_text owns the wording -- this only guarantees there IS one.

    `places` is passed straight through, and None (the default) means every entrant gets a
    line: the announcement is the whole board, not a podium, so nothing here may cap it.

    The poll is already closed by the time this is reached, so a formatting error would
    otherwise leave the admin with a finished vote and no way to announce it. Falling back
    to a bare list keeps the flow alive at the cost of the dictated wording.
    """
    try:
        # The weekly wording is called exactly as before; only a thematic contest, which
        # names itself in the first line, passes a header.
        if header:
            return voting.format_results_text(standings, places, header=header)
        return voting.format_results_text(standings, places)
    except Exception:
        # Not traceback-logged at error level on purpose: this also covers running against
        # an older voting.py that has no format_results_text at all.
        lines = [header or "Результаты недельного голосования:"]
        for index, (entry, votes) in enumerate(
            standings if places is None else standings[:places], start=1
        ):
            lines.append(f"{index}. {_vote_who(entry)} — {votes} голосов")
        return "\n".join(lines)


def _save_vote_results(poll, standings: list, text: str, log=print) -> None:
    """Writes the results record to disk.

    Called three times over the life of one draft -- when the results are first produced,
    after every edit, and after a successful post -- so that (a) the record exists even if
    the admin presses Отмена and never announces anything, which is precisely what the
    cancellation message promises them, and (b) what is on disk always matches the wording
    they last saw rather than the first machine-generated draft.

    Best-effort: this record is a convenience for later lookups, not the poll's own state
    (voting.save_poll already stored that), so losing it must not cost the admin the draft
    sitting in front of them.
    """
    try:
        voting.save_results(poll, standings, text)
    except Exception:
        log(f"[bot_listener] failed to save the vote results record:\n{traceback.format_exc()}")


async def _send_vote_result_draft(api: TelegramBotAPI, flow_id: str, flow: dict, log=print,
                                  errors: list | None = None) -> bool:
    """Puts one copy of the draft in front of the admin: the results text with the three
    buttons under it.

    Sent as a NEW message on every edit rather than edited in place, so the earlier wording
    stays visible while the admin works on the next one -- an edit-in-place would make
    "what did I just replace?" unanswerable in the middle of a rewrite.

    Deliberately never handed to schedule_bot_delete, exactly like the /vote announcement
    in the group: the draft is something the admin comes back to when they have thought of
    better wording, so nothing in this bot's auto-delete sweep may touch it.

    An edited draft can carry formatting and pictures (see handle_vote_result_text_input);
    it is shown exactly as Отправить will post it, the buttons on its last message.

    Returns False when nothing could be delivered at all, which is the caller's cue to drop
    the flow rather than leave buttons nobody will ever see. `errors`, when given, gets
    Telegram's reason.
    """
    try:
        await _post_announcement(api, flow["chat_id"], _announcement_steps(flow, _vote_result_keyboard(flow_id)))
    except Exception as e:
        log(f"[bot_listener] failed to show the vote results draft: {e}")
        if errors is not None:
            errors.append(str(e))
        return False
    return True


async def send_vote_results_draft(
    api: TelegramBotAPI,
    user: dict,
    poll,
    standings: list,
    admin_chat_id,
    vote_result_flows: dict[str, dict],
    log=print,
) -> None:
    """What vote_web.handle_announce reaches when the vote is closed from the Mini App.

    `user` is whoever closed it, taken from the page's own verified identity rather than
    re-derived some other way, and their user id doubles as the DM chat id -- the draft
    goes to the person who pressed the button, in the chat they pressed it from.
    `standings` is poll.tally() IN FULL, best first: the text lists every admitted work, so
    a caller that had already sliced it to a podium could not be un-sliced from here.

    The results record is written here, before a single button has been pressed, so that
    closing the vote is what produces the results -- not announcing them. Отмена then
    genuinely means "don't post", not "throw the week away".
    """
    chat_id = user.get("id")
    if chat_id is None or not standings:
        return

    # A poll with no hashtag of its own is the weekly contest, whose header is dictated.
    thematic = not getattr(poll, "is_weekly", True)
    text = _vote_results_text(standings, header=voting.results_header(poll) if thematic else None)
    _save_vote_results(poll, standings, text, log=log)

    # One live draft per admin AND poll, plus the usual TTL sweep -- a second "подведи итоги"
    # of the same poll abandons the first draft rather than leaving two sets of buttons
    # that would post the same results twice. Another poll's draft stays: the month's three
    # rounds are closed one after another, and each needs its own Отправить.
    for old_flow_id, old_flow in list(vote_result_flows.items()):
        same_poll = getattr(old_flow.get("poll"), "poll_id", None) == poll.poll_id
        if (
            (old_flow.get("chat_id") == chat_id and same_poll)
            or time.monotonic() - old_flow["created_at"] > VOTE_RESULT_FLOW_TTL_SECONDS
        ):
            vote_result_flows.pop(old_flow_id, None)

    flow_id = uuid.uuid4().hex[:10]
    flow = {
        "chat_id": chat_id,
        "user_id": chat_id,
        "entry": poll.entry,
        # Resolved by the caller while the Telethon session was at hand and carried here so
        # neither the buttons nor the re-verification below ever waits on a chat lookup --
        # the same "store what you'll need" convention vote_chat_flows follows.
        "admin_chat_id": admin_chat_id,
        "poll": poll,
        "standings": standings,
        "text": text,
        "prompt_message_id": None,
        "created_at": time.monotonic(),
    }
    if not await _send_vote_result_draft(api, flow_id, flow, log=log):
        return
    vote_result_flows[flow_id] = flow
    log(
        f"[bot_listener] drafted the results of poll {poll.poll_id} for "
        f"{user.get('username') or chat_id}"
    )


async def handle_vote_result_callback(
    api: TelegramBotAPI,
    callback: dict,
    vote_result_flows: dict[str, dict],
    log=print,
) -> None:
    """Редактировать / Отправить / Отмена under a results draft.

    Отправить posts into the main chat and nowhere else -- there is no destination picker
    here on purpose, unlike "/vote chat": the results of the chat's own contest belong in
    the chat, and asking would only be a button whose answer is always the same.

    The flow is popped on Отмена and on a successful post, but deliberately NOT on a failed
    post: a Bot API hiccup should leave the draft (and its buttons) intact so the admin can
    simply press Отправить again, rather than having to close the vote a second time.
    """
    parsed = _parse_vote_result_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, flow_id = parsed

    flow = vote_result_flows.get(flow_id)
    if flow is None or time.monotonic() - flow["created_at"] > VOTE_RESULT_FLOW_TTL_SECONDS:
        vote_result_flows.pop(flow_id, None)
        await api.answer_callback_query(
            callback["id"], text="Черновик устарел -- подведи итоги заново."
        )
        return
    clicker = callback.get("from") or {}
    if clicker.get("id") != flow.get("user_id"):
        await api.answer_callback_query(callback["id"], text="Эта кнопка не для тебя.")
        return
    # Answered before anything else that talks to Telegram: the admin re-check, the post
    # into the chat and the confirmation back are three round trips, and a button that
    # waits for them sits spinning on the presser's screen for the whole time.
    await api.answer_callback_query(callback["id"])

    async def report(text: str) -> None:
        try:
            await api.send_message(flow["chat_id"], text, parse_mode=None)
        except Exception as e:
            log(f"[bot_listener] failed to report the vote results outcome: {e}")

    if action == "cancel":
        vote_result_flows.pop(flow_id, None)
        await report(
            "Итоги не опубликованы -- в чат ничего не отправлено. "
            "Голосование остаётся закрытым, результаты сохранены."
        )
        return

    # Re-checked against the tapper even though only they can see these buttons, the same
    # belt-and-suspenders check every other confirm flow in this file does -- admin rights
    # can have been taken away between closing the vote and pressing the button.
    if not await _can_manage_chat(api, flow.get("admin_chat_id"), clicker, flow.get("entry")):
        vote_result_flows.pop(flow_id, None)
        await report("Публиковать итоги могут только администраторы.")
        return

    if action == "edit":
        try:
            which = flow["poll"].label() if getattr(flow.get("poll"), "is_monthly", False) else ""
            prompt = await api.send_message(
                flow["chat_id"],
                f"Пришли новый текст итогов{f' «{which}»' if which else ''} ответом на это сообщение. "
                "Форматирование и ссылки сохранятся, можно приложить картинку или альбом; "
                "картинка без подписи прикрепится к нынешнему тексту.",
                parse_mode=None,
                reply_markup={"force_reply": True, "selective": True},
            )
        except Exception as e:
            log(f"[bot_listener] failed to open the vote results editor: {e}")
            await report("Не получилось открыть редактирование -- попробуй ещё раз.")
            return
        flow["prompt_message_id"] = (prompt or {}).get("message_id")
        # The clock restarts: what it measured so far was how long the admin looked at the
        # draft, which says nothing about how long they need to rewrite it.
        flow["created_at"] = time.monotonic()
        return

    target = flow.get("admin_chat_id")
    if target is None:
        await report("Не удалось определить основной чат -- итоги не отправлены.")
        return
    text = flow["text"]
    try:
        # Never scheduled for auto-delete, unlike the stats replies this codebase sweeps
        # away as noise (see schedule_bot_delete) and exactly like the /vote announcement:
        # the week's results are the message people scroll back to, so no sweep path may
        # ever touch them. `posted_steps` makes a retry after a failure carry on after
        # an album that already went out rather than post it twice.
        await _post_announcement(
            api, target, _announcement_steps(flow, None), flow.get("posted_steps", 0),
            on_step=lambda done: flow.__setitem__("posted_steps", done),
        )
    except Exception as e:
        log(f"[bot_listener] failed to post the vote results: {e}")
        await report(f"Не получилось отправить итоги в чат: {e}")
        return

    vote_result_flows.pop(flow_id, None)
    _save_vote_results(flow["poll"], flow["standings"], text, log=log)
    await report("Итоги опубликованы в основном чате.")
    log(
        f"[bot_listener] {clicker.get('username') or clicker.get('id')} posted the results "
        f"of poll {flow['poll'].poll_id} to the main chat"
    )


async def handle_vote_result_text_input(
    api: TelegramBotAPI,
    message: dict,
    vote_result_flows: dict[str, dict],
    log=print,
    background_tasks: set | None = None,
) -> bool:
    """Consumes the force-reply Редактировать opened: the reply becomes the draft and the
    draft is shown again, with the same three buttons, so editing can be repeated as many
    times as the admin likes.

    The reply is text, a picture with a caption, or an album, and replaces the draft --
    except a picture with no caption, which is attached to the text already there. Text
    keeps its formatting and typed Markdown (tg_markdown). An album's pictures arrive one
    message each; the draft is shown once they are in (see _wait_for_album). A draft
    Telegram refuses to show (a bad link, say) is put back the way it was.

    Like handle_vote_chat_text_input this does NOT pop its flow on the reply -- the draft
    has to survive until Отправить or Отмена -- and unlike it, an empty reply is not fatal
    either: the results already exist, so a reply with no text at all re-shows what is
    there rather than throwing the week's announcement away.

    Returns True once this message belonged to a pending draft, so the caller stops
    treating it as ordinary chat input -- same contract as handle_badge_text_input/
    handle_cabinet_text_input/handle_vote_chat_text_input.
    """
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    replied_to = (message.get("reply_to_message") or {}).get("message_id")
    album = message.get("media_group_id")
    found = next(
        (
            (flow_id, flow)
            for flow_id, flow in vote_result_flows.items()
            if flow.get("chat_id") == chat_id
            and flow.get("user_id") == actor.get("id")
            and (
                (flow.get("prompt_message_id") is not None and flow.get("prompt_message_id") == replied_to)
                or (album is not None and flow.get("media_group_id") == album)
            )
            and time.monotonic() - flow["created_at"] <= VOTE_RESULT_FLOW_TTL_SECONDS
        ),
        None,
    )
    if found is None:
        return False
    flow_id, flow = found
    if album is not None and flow.get("media_group_id") == album:
        _add_album_picture(flow, message, log=log)
        return True

    text = (message.get("text") or message.get("caption") or "").strip()
    if text.lower() in ("/cancel", "отмена"):
        vote_result_flows.pop(flow_id, None)
        await api.send_message(
            chat_id,
            "Итоги не опубликованы -- в чат ничего не отправлено. "
            "Голосование остаётся закрытым, результаты сохранены.",
            reply_to_message_id=message["message_id"], parse_mode=None,
        )
        return True
    if not await _can_manage_chat(api, flow.get("admin_chat_id"), actor, flow.get("entry")):
        vote_result_flows.pop(flow_id, None)
        return True  # silently dropped, same as badge_flows -- admin status changed mid-flow

    # Used up: the next Редактировать installs a prompt of its own, so a stale one can
    # never swallow an unrelated reply later in the same DM.
    flow["prompt_message_id"] = None
    flow["created_at"] = time.monotonic()
    if _has_other_media(message):
        await api.send_message(
            chat_id, "Такое не приложить: нужна картинка (фото, не файлом). Итоги не изменились.",
            reply_to_message_id=message["message_id"], parse_mode=None,
        )
        if not await _send_vote_result_draft(api, flow_id, flow, log=log):
            vote_result_flows.pop(flow_id, None)
        return True

    before = {"text": flow.get("text"), "entities": flow.get("entities"), "photos": list(flow.get("photos") or [])}
    new_text, entities, photo = _draft_content(message)
    if new_text:
        flow["text"], flow["entities"] = new_text, entities
    if new_text or photo:
        flow["photos"] = [photo] if photo else []
    for key in ("media_group_id", "album", "album_caption_taken"):
        flow.pop(key, None)
    flow["offered"] = True

    async def show() -> None:
        errors: list[str] = []
        changed = flow.get("text") != before["text"] or list(flow.get("photos") or []) != before["photos"]
        if await _send_vote_result_draft(api, flow_id, flow, log=log, errors=errors):
            if changed:
                flow.pop("posted_steps", None)
                _save_vote_results(flow["poll"], flow["standings"], flow["text"], log=log)
                log(
                    f"[bot_listener] {actor.get('username') or actor.get('id')} rewrote the vote "
                    f"results ({len(flow['text'])} chars, {len(flow.get('photos') or [])} pictures)"
                )
            return
        if not changed:
            vote_result_flows.pop(flow_id, None)
            return
        # Telegram would not take the new version: the draft goes back to the last one
        # that it did, and the admin hears why.
        flow.update(before)
        try:
            await api.send_message(
                chat_id, f"Telegram не принял новый вариант: {errors[0] if errors else 'ошибка'}\n"
                "Итоги остались прежними:",
                reply_to_message_id=message["message_id"], parse_mode=None,
            )
        except Exception as e:  # noqa: BLE001
            log(f"[bot_listener] failed to report the refused results edit: {e}")
        if not await _send_vote_result_draft(api, flow_id, flow, log=log):
            vote_result_flows.pop(flow_id, None)

    if album is not None and photo is not None:
        _start_album(flow, message, photo, caption_taken=bool(new_text))
        _wait_for_album(flow_id, flow, vote_result_flows, show, background_tasks, log=log)
        return True
    await show()
    return True


async def handle_shop_command(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    command_text: str,
    entry: str,
    background_tasks: set,
    log=print,
) -> None:
    """/shop, /coins and /buy <item> [args].

    Every path resolves the requester through stats.resolve_stat_target first, because a
    balance is only meaningful next to the XP it is derived from (see economy.balance)
    and because it is also how somebody who is not tracked yet gets a clear answer rather
    than a zero balance.
    """
    chat_id = message["chat"]["id"]
    reply_to = message["message_id"]
    from_user = message.get("from") or {}
    lowered = command_text.lower()

    async def reply(text: str, parse_mode: str | None = None) -> None:
        try:
            sent = await api.send_message(
                chat_id, text, reply_to_message_id=reply_to, parse_mode=parse_mode
            )
            if sent and "message_id" in sent:
                schedule_bot_delete(
                    api, chat_id, [sent["message_id"]], STATS_DELETE_AFTER, log, background_tasks,
                    trigger_message_id=reply_to,
                )
        except Exception:
            log(f"[bot_listener] failed to answer a shop command:\n{traceback.format_exc()}")

    user, _, _, xp, _ = await stats.resolve_stat_target(
        telethon_client, entry, entry, "",
        from_user.get("username"), _display_name(from_user), tz, log=log,
        requester_id=from_user.get("id"),
    )
    if user is None:
        await reply("Ты ещё не отслеживаешься -- напиши что-нибудь в чат и попробуй снова.")
        return

    if lowered.startswith("/coins"):
        current = economy.balance(entry, user.user_id, xp)
        held = economy.streak_freezes(entry, user.user_id)
        text = f"🪙 У тебя {current:,} монет.".replace(",", ".")
        if held:
            text += f"\n❄️ Заморозок серии: {held}."
        await reply(text + "\n\nМагазин: /shop")
        return

    if lowered.startswith("/shop"):
        await reply(economy.format_shop(entry, user.user_id, xp), parse_mode="HTML")
        return

    # /buy
    argument = command_text[len("/buy") :].strip()
    code, _, extra = argument.partition(" ")
    item = economy.find_item(code)
    if item is None:
        await reply("Не знаю такой товар. Посмотри /shop.")
        return
    if item.code == "title" and not extra.strip():
        await reply(f"Формат: /buy title {item.argument_hint}")
        return

    ok, refusal, remaining = economy.purchase(entry, user.user_id, xp, item)
    if not ok:
        await reply(refusal)
        return

    # The title is stored directly rather than through _deliver_shop_item: it cannot
    # fail, and set_title is what stamps its own purchase cooldown.
    if item.code == "title":
        saved = economy.set_title(entry, user.user_id, extra)
        await reply(
            f"Титул «{saved}» активен {economy.TITLE_DAYS} дней.\n"
            f"🪙 Осталось: {remaining}."
        )
        return

    try:
        delivered_text = await _deliver_shop_item(
            api, telethon_client, cfg, tz, entry, entry, item, user, xp,
            _display_name(from_user), log,
        )
    except Exception:
        log(f"[bot_listener] shop delivery failed for {item.code}:\n{traceback.format_exc()}")
        restored = economy.refund(entry, user.user_id, xp, item.price, item.code)
        await reply(
            f"Не получилось выдать «{item.name}» -- монеты вернул.\n"
            f"🪙 Баланс: {restored}."
        )
        return

    await reply(f"{delivered_text}\n\n🪙 Осталось: {remaining}.")




async def handle_bot_summary_request(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    bot_username: str,
    message: dict,
    background_tasks: set,
    home_chat_ref: str | None,
    log=print,
):
    """Answers one summary enquiry -- ALWAYS in the requester's DM with the bot.

    A summary is long, it is for the person who asked, and a group that produces a dozen a
    day drowns in them. So a request made in a group is answered in that person's DM and
    the group gets one line saying so, with a button that sends the same answer to anyone
    else who wants it (see _post_summary_share_receipt). A request already made in a DM
    is simply answered where it was asked -- same destination, no receipt.

    That makes an unopened DM a hard blocker rather than a degraded case: Telegram won't
    let a bot write first, so there is nowhere to deliver to. It's checked BEFORE any
    OpenAI work for that reason -- see _can_dm.
    """
    chat = message["chat"]
    chat_id = chat["id"]
    message_id = message["message_id"]
    text = _message_content(message)
    sender = message.get("from") or {}
    requester = _display_name(sender)
    chat_title_for_history = chat.get("title") or chat.get("first_name") or "Unknown chat"
    request_dt = datetime.fromtimestamp(message["date"], tz=timezone.utc)

    is_private = chat.get("type") == "private"
    # Where the answer goes. In a DM that is this very chat; from a group it is the
    # requester's own DM, whose chat_id for a private chat IS their user id.
    answer_chat_id = chat_id if is_private else sender.get("id")

    async def respond(
        answer: str, delete_after: int | None = None, record: bool = True, shareable: bool = False,
    ) -> list[int]:
        try:
            sent_ids = await send_long_bot_message(
                api, answer_chat_id, answer,
                # A group request's message_id means nothing in the DM the answer lands
                # in, so there is nothing to reply to there.
                reply_to_message_id=message_id if is_private else None,
            )
        except Exception as e:
            # _can_dm said this DM was reachable, so getting here means something else
            # went wrong -- but from the group's side the outcome is the same: no answer
            # arrived, and saying "отправлено" would be a lie.
            log(f"[bot_listener] failed to deliver the answer to {answer_chat_id}: {e}")
            if not is_private:
                await _post_summary_receipt(
                    api, chat_id, message_id, SUMMARY_DM_CLOSED_TEXT, bot_username,
                    background_tasks, log=log,
                )
            return []
        if record:
            try:
                history.record(chat_title_for_history, requester, text, answer)
            except Exception as e:
                log(f"[bot_listener] failed to record history: {e}")
        if not is_private and shareable:
            await _post_summary_share_receipt(
                api, chat_id, message_id, _shared_summary_text(requester, text, answer),
                sender.get("id"), log=log,
            )
        elif not is_private:
            # Only the short notices (a parse failure, nobody by that name) come here:
            # there is nothing in them worth a "send me too" button.
            await _post_summary_receipt(
                api, chat_id, message_id, SUMMARY_RECEIPT_TEXT, bot_username,
                background_tasks, log=log,
            )
        elif delete_after and sent_ids:
            # Only ever the DM's own short notices (the day limit, say). `delete_after` is
            # meaningless for an answer sent to a group's requester: the group's receipt
            # has its own sweep, and the DM copy is the one thing meant to be kept.
            schedule_bot_delete(
                api, chat_id, sent_ids, delete_after, log, background_tasks,
                trigger_message_id=message_id,
            )
        return sent_ids

    # A DM has no group history of its own -- redirect data fetching to the configured
    # home group, but keep replying/recording history against the DM itself (chat_id,
    # requester above are untouched). See _home_chat_ref.
    if is_private:
        if not home_chat_ref:
            await respond("Не настроен основной чат для личных сообщений -- обратитесь в группе.")
            return
        data_chat_ref = home_chat_ref
    else:
        if not await _can_dm(api, answer_chat_id, log=log):
            await _post_summary_receipt(
                api, chat_id, message_id, SUMMARY_DM_CLOSED_TEXT, bot_username,
                background_tasks, log=log,
            )
            return
        data_chat_ref = chat.get("username") or chat_title_for_history

    mentioned = extract_mentioned_usernames(text, exclude=bot_username)
    ref_date = request_dt.astimezone(tz).date()

    try:
        # to_thread: route_request uses the synchronous OpenAI client, which would
        # otherwise block this whole process's event loop (both this poll loop AND
        # listener.py's Telethon connection share it) for the entire network round trip.
        routed = await asyncio.to_thread(
            route_request,
            api_key=cfg.openai_api_key,
            model=cfg.openai_routing_model,
            text=text,
            reference_date=ref_date,
            mentioned_usernames=mentioned,
            my_username=bot_username,
            requester_username=sender.get("username"),
            requester_name=requester,
        )
    except Exception as e:
        log(f"[bot_listener] intent_v2 routing failed: {e}")
        await respond("Не удалось разобрать запрос.")
        return

    lookback = routed["lookback_hours"] or default_lookback_hours(text, routed, request_dt, tz)
    try:
        start_date, end_date, window_start_dt, window_end_dt, lookback_hours = resolve_time_window(
            routed["start_date"], routed["end_date"], lookback, request_dt, tz, log
        )
    except DayLimitExceeded:
        await respond(DAY_LIMIT_MESSAGE, delete_after=ERROR_DELETE_AFTER, record=False)
        return

    chat_title, messages = await fetch_range_messages_cached(
        client=telethon_client,
        chat_ref=data_chat_ref,
        start_day=start_date,
        end_day=end_date,
        tz=tz,
        log=log,
    )

    if window_start_dt is not None:
        messages = [m for m in messages if window_start_dt <= m.dt_local <= window_end_dt]

    start_date, messages, impression_inactive = await _expand_sparse_impression_history(
        client=telethon_client,
        chat_ref=data_chat_ref,
        tz=tz,
        text=text,
        routed=routed,
        ref_date=ref_date,
        current_start_date=start_date,
        messages=messages,
        log=log,
        log_prefix="[bot_listener]",
    )

    if impression_inactive:
        await respond(f"@{routed['username']} не был активным эти дни")
        return

    focus_user = None
    username_hint = routed["username"]
    requester_aliases = {
        value.strip().lstrip("@").lower()
        for value in (requester, sender.get("username"))
        if value and value.strip()
    }
    if username_hint and username_hint.strip().lstrip("@").lower() in requester_aliases:
        # The router interpreted the original request as being about its author. Use the
        # transcript's display name and verify the identity with Telegram sender_id.
        focus_user = requester
        requester_id = sender.get("id")
        matched = sum(1 for m in messages if requester_id is not None and m.sender_id == requester_id)
        log(f"[bot_listener] focus_user(requester)={focus_user} matched={matched}/{len(messages)}")
    elif username_hint:
        from_explicit_mention = any(username_hint.lower() == m.lower() for m in mentioned)
        if from_explicit_mention:
            focus_user = username_hint
            matched = sum(1 for m in messages if sender_matches(m, focus_user))
            log(f"[bot_listener] focus_user(explicit)={focus_user} matched={matched}/{len(messages)}")
            if matched == 0:
                await respond(f"Сообщений от @{focus_user} за этот период не найдено.")
                return
        else:
            candidates = sorted({c for m in messages for c in (m.sender_username, m.sender_name) if c})
            log(f"[bot_listener] resolving name hint '{username_hint}' against {len(candidates)} candidates")
            try:
                focus_user = await asyncio.to_thread(
                    resolve_name_hint, cfg.openai_api_key, cfg.openai_routing_model, username_hint, candidates
                )
            except ChatSummaryError as e:
                log(f"[bot_listener] name resolution failed: {e}")
                focus_user = None
            if focus_user:
                log(f"[bot_listener] resolved name hint '{username_hint}' -> '{focus_user}'")
            else:
                log(f"[bot_listener] could not resolve name hint '{username_hint}' among participants")
                # The final responder sees the original request and requester identity;
                # let it decide rather than stopping on an uncertain name match.
                focus_user = None

    lines = format_transcript_lines(messages, include_date=(start_date != end_date))
    if window_start_dt is not None:
        label = (
            f"last {_format_hours(lookback_hours)} hours "
            f"({window_start_dt.strftime('%Y-%m-%d %H:%M')} to {window_end_dt.strftime('%Y-%m-%d %H:%M')})"
        )
    else:
        label = period_label(start_date, end_date)

    # to_thread: answer_request can make several SEQUENTIAL blocking OpenAI calls for a
    # long transcript (map-reduce chunking) -- without offloading, each one would freeze
    # the whole process for its entire duration, one after another.
    answer = await asyncio.to_thread(
        answer_request,
        api_key=cfg.openai_api_key,
        model=cfg.openai_model,
        chat_title=chat_title,
        period_label=label,
        lines=lines,
        question=routed["cleaned_question"],
        focus_user=focus_user,
        style="reply",
        original_request=text,
        requester_name=requester,
    )

    await respond(f"{answer}\n\n{COMMANDS_FOOTER}", shareable=True)


def _message_content(message: dict | None) -> str:
    """Best-effort readable content for a Bot API message.

    Direct replies are normally text, but treating captions, stickers, and common media
    as content keeps "reply to the bot" behavior consistent with normal Telegram chat.
    """
    if not message:
        return ""
    text = (message.get("text") or message.get("caption") or "").strip()
    if text:
        return text
    if message.get("sticker"):
        emoji = message["sticker"].get("emoji") or ""
        return f"[Sticker {emoji}]".strip()
    for field, label in (
        ("photo", "[Photo]"),
        ("video", "[Video]"),
        ("animation", "[GIF]"),
        ("voice", "[Voice message]"),
        ("video_note", "[Video note]"),
        ("document", "[File]"),
        ("poll", "[Poll]"),
        ("location", "[Location shared]"),
        ("contact", "[Contact shared]"),
    ):
        if message.get(field):
            return label
    return ""


# ------------------------------------------------------------- banter (banter.py)
#
# Somebody @mentions the bot or says "бот": a few messages later it reads the last few
# messages and answers with one short passive-aggressive line. One Reply to that line gets
# one more answer, then the chat is left alone for a random banter.COOLDOWN_SECONDS.
# Updates are handled one at a time, so the reading and the OpenAI call run as a
# background task: a slow model must not hold up everybody else's commands.

_BANTER = banter.BanterState()
# Reading the history goes through the Telethon session, which can wait indefinitely on a
# connection that is not coming back (see _handle_one_update). Without it the reply is
# still written, from the message alone.
BANTER_HISTORY_TIMEOUT_SECONDS = 15


def _banter_spawn(coroutine, background_tasks: set, name: str | None = None):
    task = asyncio.create_task(coroutine, name=name)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task


def banter_message_seen(chat_id: int, background_tasks: set) -> None:
    """Counts one message from a person in a tracked chat, and sends the banter reply held
    for that chat once enough have gone by. Called for every such message, commands
    included, before anything else looks at it -- so the message that asked for the reply
    is never counted towards its own wait."""
    job = _BANTER.message_seen(chat_id)
    if job is not None:
        job["timer"].cancel()
        _banter_spawn(job["run"](), background_tasks)


async def _banter_deadline(chat_id: int, job: dict, background_tasks: set) -> None:
    """Sends a held reply anyway once banter.MAX_WAIT_SECONDS pass without its messages:
    a background timer, never on the path of any update."""
    await asyncio.sleep(banter.MAX_WAIT_SECONDS)
    if _BANTER.take(chat_id, job):
        _banter_spawn(job["run"](), background_tasks)


def maybe_banter(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    entry: str,
    bot_username: str | None,
    bot_user_id: int,
    background_tasks: set,
    log=print,
) -> bool:
    """Holds a banter reply to this group message if it earns one; True if it did.

    Decided here, synchronously, before anything is awaited: the claim on the chat is what
    keeps two quick mentions from both being answered."""
    sender = message.get("from") or {}
    if sender.get("is_bot") or message.get("via_bot") or message.get("forward_origin"):
        return False
    text = message.get("text") or message.get("caption") or ""
    if text.lstrip().startswith("/"):
        return False  # a command, even one nothing above recognised
    chat_id = message["chat"]["id"]
    replied = message.get("reply_to_message") or {}
    bot_message = None
    if (
        (replied.get("from") or {}).get("id") == bot_user_id
        and _message_content(message)
        and _BANTER.claim_followup(chat_id, replied.get("message_id"))
    ):
        bot_message = _message_content(replied)
    elif not banter.addresses_bot(text, bot_username) or not _BANTER.claim_opening(chat_id):
        return False
    # Held, not sent: it goes out after a few more messages (banter_message_seen) or
    # when the chat stays quiet too long (_banter_deadline), whichever comes first.
    job = {"run": lambda: _send_banter(
        api, telethon_client, cfg, tz, message, entry, bot_message, log=log,
    )}
    _BANTER.wait(chat_id, job)
    job["timer"] = _banter_spawn(
        _banter_deadline(chat_id, job, background_tasks), background_tasks, name="banter-deadline",
    )
    return True


async def _send_banter(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    entry: str,
    bot_message: str | None,
    log=print,
) -> None:
    """Writes and sends one banter reply: the opening one, or with `bot_message` the one
    answer to a Reply to it."""
    chat = message["chat"]
    chat_id = chat["id"]
    lines: list[str] = []
    if telethon_client is not None:
        try:
            recent = await asyncio.wait_for(
                fetch_last_messages(telethon_client, entry, tz, banter.CONTEXT_MESSAGE_COUNT),
                timeout=BANTER_HISTORY_TIMEOUT_SECONDS,
            )
            lines = format_transcript_lines(recent, include_date=False)
        except Exception:
            log(f"[bot_listener] banter is answering without history:\n{traceback.format_exc()}")
    try:
        reply_text = await asyncio.to_thread(
            banter.generate_reply,
            cfg.openai_api_key,
            cfg.openai_model,
            lines,
            _display_name(message.get("from")),
            _message_content(message),
            bot_message,
        )
        sent = await api.send_message(
            chat_id, reply_text, reply_to_message_id=message["message_id"], parse_mode=None,
        )
    except Exception:
        log(f"[bot_listener] banter reply failed:\n{traceback.format_exc()}")
        if bot_message is None:
            _BANTER.failed(chat_id)
        return
    if bot_message is None:
        if sent and "message_id" in sent:
            _BANTER.opened(chat_id, sent["message_id"])
    log(
        f"[bot_listener] banter {'follow-up' if bot_message is not None else 'reply'} in "
        f"'{chat.get('title', chat_id)}': {reply_text!r}"
    )


# ------------------------------------------------------------- the pet game (/arena)
#
# The third game in this bot, and the first one that spends coins on something permanent.
# Its pure halves live outside this file the way cabinet.py's does:
#
#   pets_config.py   every tunable number, and nothing else -- re-balancing is editing
#                    that file and only that file
#   pets.py          state, storage and the wallet (economy.py, NOT a second currency)
#   pets_combat.py   the fight, deterministic given a seeded rng
#   pets_flavor.py   the joke library the fight log is written out of
#   pets_ui.py       every screen, as pure (text, keyboard) functions
#
# What is left here is what can only live here: Telegram I/O, working out who pressed a
# button, and the two flows that need free text or a photo back.
#
# "/arena" is the private setup menu. Public pet interactions use /pet and /duel.
PETS_COMMANDS = ("/arena", "/арена")
# Works in the group as well as the DM -- it is the one screen meant to be shown off, so
# refusing it in front of everybody would defeat the point.
PET_CARD_COMMANDS = ("/pet", "/пет", "/питомец")
# The quest board straight from the ☰ menu, without going through /arena first.
QUESTS_COMMANDS = ("/quests", "/квесты")
QUESTS_DM_ONLY_NOTICE = "Квесты открываются в личке с ботом."
PETS_RENAME_COMMANDS = ("/переименовать", "/rename")
DUEL_COMMANDS = ("/duel", "/дуэль")
TEST_FIGHT_COMMAND = "/testfight"
# Writing to the changelog without a deploy. Admin-only, because the entry it appends is
# permanent and shows up with a red dot for every member of the chat.
ARENA_NEWS_COMMANDS = ("/arenanews", "/аренановости")
# Arena navigation is a persistent DM workspace: the same message is edited while the
# player browses it, so scheduling its original message for deletion would destroy every
# later screen too.  Standalone /pet cards remain temporary notices.
PET_NOTICE_DELETE_AFTER = 3 * 60
GROUP_PETS_DELETE_AFTER = 30
DUEL_TARGET_PROMPT_DELETE_AFTER = GROUP_PETS_DELETE_AFTER
DUEL_TARGET_FLOW_TTL_SECONDS = GROUP_PETS_DELETE_AFTER
DUEL_TARGET_INVALID_DELETE_AFTER = 5
# Same ten-minute window the cabinet flows use, and for the same reason: only naming and
# re-photographing a creature need server-side state at all. Every button carries its own
# owner id, so navigation itself survives a restart.
PETS_FLOW_TTL_SECONDS = 10 * 60
PETS_DM_ONLY_NOTICE = (
    "Приручить и прокачать существо можно в личке бота."
)


async def _pets_context(telethon_client, entry: str, tz, actor: dict, log=print):
    """(user, xp) for whoever is playing, or (None, None) if the chat has never seen them.

    The pet game rides on the same coin ledger as /shop, and economy.balance derives the
    earned half from live XP (see its docstring), so nothing here can be priced without
    first resolving the member -- which is also, conveniently, the check that stops
    somebody who has never written in the chat from farming the arena.
    """
    try:
        user, _, _, xp, _ = await stats.resolve_stat_target(
            telethon_client, entry, entry, "",
            actor.get("username"), _display_name(actor), tz, log=log,
            requester_id=actor.get("id"),
        )
    except Exception:
        log(f"[pets] failed to resolve the player:\n{traceback.format_exc()}")
        return None, None
    if user is None:
        return None, None
    return user, xp


async def _send_pets_view(
    api: TelegramBotAPI, chat_id, rendered, reply_to_message_id=None, message_id=None,
    background_tasks: set | None = None, delete_after: int | None = None, log=print,
):
    """Draw a screen, editing the message the button was on when there is one.

    Editing rather than sending is what keeps the menu to a single message in the DM
    instead of a growing column of near-identical screens. A failed edit is not an error
    worth telling the player about -- Telegram rejects an edit whose text and keyboard are
    both unchanged, which is exactly what pressing "Обновить" twice does.
    """
    text, keyboard = rendered
    if message_id is not None:
        try:
            await api.edit_message_text(
                chat_id, message_id, text, reply_markup=keyboard, parse_mode="HTML",
            )
            return
        except Exception:
            pass
    try:
        sent = await api.send_message(
            chat_id, text, reply_to_message_id=reply_to_message_id,
            reply_markup=keyboard, parse_mode="HTML",
        )
        # `is not None`, not truthiness: background_tasks is the live set of RUNNING
        # tasks, so it is empty almost every time we get here -- testing it for truth
        # silently skipped the cleanup instead of scheduling it.
        if delete_after and background_tasks is not None and sent and "message_id" in sent:
            schedule_bot_delete(
                api, chat_id, [sent["message_id"]], delete_after, log, background_tasks,
                trigger_message_id=reply_to_message_id,
            )
    except Exception:
        log(f"[pets] failed to send a view:\n{traceback.format_exc()}")


def _quest_completion_caption(row: dict) -> str:
    """Build a player-facing receipt that fits Telegram's photo-caption limit."""
    title = str(row.get("title") or row.get("code") or "Квест")
    details = [str(row.get(key) or "").strip()
               for key in ("subject", "technique", "hint", "proof")]
    body = "\n".join(part for part in details if part)
    hashtag = str(row.get("hashtag") or "").strip()
    heading = f"🎉 Отличная работа! Квест «{title}» выполнен и принят."
    paid = row.get("paid") if isinstance(row.get("paid"), dict) else row
    scroll_name = str(paid.get("scroll_name") or "").strip()
    scroll_line = f"\n📜 Открыт свиток: {scroll_name}" if scroll_name else ""
    personal = paid.get("personal_paint_rune") if isinstance(paid.get("personal_paint_rune"), dict) else {}
    personal_target = str((personal.get("rune") or {}).get("target") or "")
    target_names = {
        "weapon": "оружия", "shield": "щита", "boots": "ботинок",
        "amulet": "амулета", "vial": "лечебного пузырька", "scroll": "свитка",
    }
    personal_line = (
        f"\n🎨 Получена персональная руна для {target_names.get(personal_target, personal_target)}: "
        "аватарка из этого фото и +30% к положительным боевым числам. Применить: /arena → Снаряжение."
        if personal.get("granted") and personal_target else ""
    )
    tool = str(paid.get("tool_masterwork") or "")
    if tool in {"pickaxe", "shovel"}:
        tool_line = (
            f"\n🛠 {('Кирка' if tool == 'pickaxe' else 'Лопата')} улучшена: "
            "бесконечные заряды и +50% эффективности."
        )
    elif tool in {"farmer", "miner"}:
        where = "на ферме" if tool == "farmer" else "в карьере"
        tool_line = (
            f"\n🎨 Фигурка {'фермера' if tool == 'farmer' else 'шахтёра'} встала "
            f"{where}: +25% опыта оттуда навсегда. Покрась вторую — и ферма с карьером "
            "заработают одновременно."
        )
    else:
        tool_line = ""
    reward_lines = scroll_line + personal_line + tool_line
    ending = (f"\n\n{hashtag}{reward_lines}\nТак держать! 💪"
              if hashtag else f"{reward_lines}\n\nТак держать! 💪")
    # Telegram counts astral emoji as two UTF-16 units. Staying below the documented
    # 1024-character cap leaves enough headroom for those surrogate pairs.
    available = max(0, 1000 - len(heading) - len(ending) - 2)
    if len(body) > available:
        body = body[:max(0, available - 1)].rstrip() + "…"
    return heading + (f"\n\n{body}" if body else "") + ending


async def _send_quest_completion(api, row: dict, log=print) -> None:
    """Return an accepted work and its assignment to the author in the bot DM."""
    try:
        caption = _quest_completion_caption(row)
        if row.get("photo_file_id"):
            await api.send_photo(
                row["user_id"], row["photo_file_id"], caption=caption, parse_mode=None,
            )
        else:
            await api.send_message(row["user_id"], caption, parse_mode=None)
    except Exception:
        # A player may not have opened the bot's DM. The verdict and reward are already
        # durable, so a blocked notification must never undo acceptance.
        log(f"[pets] failed to send completed quest:\n{traceback.format_exc()}")


async def _send_quest_submission_notifications(
    api, entry: str, submission: dict, webapp_url: str | None, log=print,
) -> None:
    """Alert every delegated quest moderator about a newly queued submission.

    Chat administrators are allowed to review too, but are not a stable notification
    roster.  The quest moderator list is explicitly maintained for this job, so it is
    the complete and intentionally small set that receives these private alerts.
    """
    moderators = quests.moderators(entry)
    if not moderators:
        log(f"[pets] quest submission {submission.get('id')} in '{entry}' has no delegated moderators")
        return
    delivered = []
    for moderator in moderators:
        moderator_id = str(moderator.get("user_id") or "").strip()
        if not moderator_id:
            continue
        text, keyboard = pets_ui.quest_submission_notification_view(
            moderator_id, submission, webapp_url,
        )
        try:
            sent = await api.send_message(
                moderator_id, text, reply_markup=keyboard, parse_mode="HTML",
            )
            if sent and "message_id" in sent:
                delivered.append((moderator_id, sent["message_id"]))
        except Exception:
            # A moderator may not have started the bot yet. Their queue entry remains
            # available in both review surfaces; one unreachable DM cannot block peers.
            log(
                f"[pets] failed to notify quest moderator {moderator_id} about "
                f"submission {submission.get('id')}:\n{traceback.format_exc()}"
            )
    # Remembered so the verdict can come back and strike these through -- see
    # mark_quest_submission_reviewed.
    quests.record_notifications(entry, submission.get("id"), delivered)


async def mark_quest_submission_reviewed(
    api, entry: str, submission: dict, accepted: bool, reviewer_name: str = "", log=print,
) -> None:
    """Show, in both places anybody is looking, that a submission has been dealt with.

    Two audiences, two mechanisms:

      THE CHAT sees a reaction on the original photo. It has to be one of Telegram's fixed
      quick-reaction emoji or setMessageReaction fails silently and nothing appears at all
      -- 👍/👎 are the two safest members of that set (see FIGURINE_ACK_EMOJI's note).

      EVERY MODERATOR sees their own alert rewritten with the outcome and its buttons
      taken away, so the queue does not keep offering work that is already settled. All of
      them, not just whoever pressed: the other alerts are exactly where a duplicate
      review comes from.

    Best-effort throughout. The verdict and its payment are already durable by the time
    this runs, so nothing here may raise its way into undoing them.
    """
    chat_id = submission.get("chat_id")
    message_id = submission.get("message_id")
    if chat_id is not None and message_id is not None:
        await api.set_message_reaction(
            chat_id, message_id, "👍" if accepted else "👎", log=log,
        )
    verdict = "✅ Принято" if accepted else "❌ Отклонено"
    if reviewer_name:
        verdict += f" · {reviewer_name}"
    for row in quests.notifications_for(entry, submission.get("id")):
        try:
            await api.edit_message_text(
                row["chat_id"], row["message_id"],
                f"{verdict}\n\n{pets_ui.quest_submission_summary(submission)}",
                reply_markup=None, parse_mode="HTML",
            )
        except Exception:
            # An edit fails for ordinary reasons (the moderator deleted it, the text is
            # unchanged). The reaction and the payment stand regardless.
            log(
                f"[pets] could not mark quest alert {row.get('message_id')} reviewed:\n"
                f"{traceback.format_exc()}"
            )


async def handle_pets_command(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    message: dict,
    entry: str,
    bot_username: str | None,
    background_tasks: set,
    pets_flows: dict,
    known_chat_ids: dict[str, int] | None = None,
    log=print,
) -> None:
    """"/arena" -- the pet game's menu.

    DM-only, for the same reason /cabinet is: every button on it spends the presser's
    coins, and a menu posted in the group would put one member's wallet in front of 190
    people and offer buttons the other 189 cannot use. The group gets a pointer and a deep
    link instead (a web_app button is private-chat only; a url button is not).
    """
    # Nothing below this line exists without the game modules.
    if await _decline_game_command(api, message, log=log):
        return
    chat = message["chat"]
    chat_id = chat["id"]
    actor = message.get("from") or {}

    if chat.get("type") != "private":
        schedule_bot_delete(
            api, chat_id, [], GROUP_PETS_DELETE_AFTER, log, background_tasks,
            trigger_message_id=message["message_id"],
        )
        try:
            sent = await api.send_message(
                chat_id, PETS_DM_ONLY_NOTICE,
                reply_to_message_id=message["message_id"], parse_mode=None,
                reply_markup=(
                    {"inline_keyboard": [[{
                        "text": "Открыть Арену",
                        "url": f"https://t.me/{bot_username}?start=pets",
                    }]]} if bot_username else None
                ),
            )
            if sent and "message_id" in sent:
                schedule_bot_delete(
                    api, chat_id, [sent["message_id"]], GROUP_PETS_DELETE_AFTER, log,
                    background_tasks,
                )
        except Exception:
            log(f"[pets] failed to point a group at the DM:\n{traceback.format_exc()}")
        return

    quest_admin_chat_id = await _resolve_chat_id(
        telethon_client, entry, known_chat_ids or {}, log=log,
    ) if entry else None
    can_appoint_mods = bool(quest_admin_chat_id) and await _can_manage_chat(
        api, quest_admin_chat_id, actor, entry,
    )
    is_finance_admin = bool(quest_admin_chat_id) and await _is_chat_admin_or_privileged(
        api, quest_admin_chat_id, actor,
    )
    is_quest_mod = can_appoint_mods or quests.is_moderator(
        entry, actor.get("id"), actor.get("username"),
    )

    user, xp = await _pets_context(telethon_client, entry, tz, actor, log=log)
    if user is None:
        try:
            await api.send_message(
                chat_id,
                "Ты ещё не отслеживаешься -- напиши что-нибудь в чат и попробуй снова.",
                reply_to_message_id=message["message_id"], parse_mode=None,
            )
        except Exception:
            pass
        return

    await _send_pets_view(
        api, chat_id,
        pets_ui.main_view(
            entry, user.user_id, xp, webapp_url=_pets_page_url(cfg), quest_mod=is_quest_mod,
            quest_pending=quests.pending_count(entry) if is_quest_mod else 0,
            finance_admin=is_finance_admin,
        ),
        reply_to_message_id=message["message_id"], log=log,
    )


async def handle_quests_command(
    api: TelegramBotAPI,
    cfg,
    message: dict,
    entry: str,
    bot_username: str | None,
    background_tasks: set,
    log=print,
) -> None:
    """"/quests" -- the quest board itself, the screen /arena's «Квесты» button opens.

    DM-only like /arena: the board's buttons belong to one player and the web button is
    private-chat only. The group gets a pointer and a deep link (?start=quests) instead.
    No stats lookup is needed -- the board is keyed on the Telegram id alone -- so this
    opens without the Telethon round trip /arena pays.

    Stays open with the game switched off (GAME_ENABLED=0): painting quests are not the
    game. Only missing quest modules refuse it.
    """
    if not game_available() and await _decline_game_command(api, message, log=log):
        return
    chat = message["chat"]
    chat_id = chat["id"]
    actor = message.get("from") or {}

    if chat.get("type") != "private":
        schedule_bot_delete(
            api, chat_id, [], GROUP_PETS_DELETE_AFTER, log, background_tasks,
            trigger_message_id=message["message_id"],
        )
        try:
            sent = await api.send_message(
                chat_id, QUESTS_DM_ONLY_NOTICE,
                reply_to_message_id=message["message_id"], parse_mode=None,
                reply_markup=(
                    {"inline_keyboard": [[{
                        "text": "📜 Открыть квесты",
                        "url": f"https://t.me/{bot_username}?start=quests",
                    }]]} if bot_username else None
                ),
            )
            if sent and "message_id" in sent:
                schedule_bot_delete(
                    api, chat_id, [sent["message_id"]], GROUP_PETS_DELETE_AFTER, log,
                    background_tasks,
                )
        except Exception:
            log(f"[pets] failed to point a group at the quests DM:\n{traceback.format_exc()}")
        return

    try:
        rendered = pets_ui.quests_view(
            entry, str(actor.get("id")), "paint", webapp_url=_pets_page_url(cfg),
            game_open=game_open(),
        )
    except Exception:
        log(f"[pets] /quests failed:\n{traceback.format_exc()}")
        rendered = pets_ui.notice_view(actor.get("id"), "Что-то сломалось. Попробуй ещё раз: /quests")
    await _send_pets_view(
        api, chat_id, rendered, reply_to_message_id=message["message_id"], log=log,
    )


async def handle_pet_card_command(
    api: TelegramBotAPI,
    telethon_client,
    tz,
    message: dict,
    entry: str,
    command_text: str,
    background_tasks: set,
    bot_username: str | None = None,
    log=print,
) -> None:
    """"/pet" -- the creature's card, with its picture, in a DM or in the group.

    Takes the same target argument /stat does (a @username or a name fragment) and falls
    back to a replied-to message, so "show me yours" works without anybody having to type
    a username exactly.
    """
    # Nothing below this line exists without the game modules.
    if await _decline_game_command(api, message, log=log):
        return
    chat = message["chat"]
    chat_id = chat["id"]
    actor = message.get("from") or {}
    group_chat = chat.get("type") != "private"
    if group_chat:
        schedule_bot_delete(
            api, chat_id, [], GROUP_PETS_DELETE_AFTER, log, background_tasks,
            trigger_message_id=message["message_id"],
        )
    argument = ""
    for spelling in PET_CARD_COMMANDS:
        if command_text.lower().startswith(spelling):
            argument = command_text[len(spelling):].strip()
            break
    replied = (message.get("reply_to_message") or {}).get("from") or {}
    if not argument and replied and not replied.get("is_bot"):
        argument = replied.get("username") or _display_name(replied)

    async def deliver(text: str, photo_file_id: str | None, reply_markup=None) -> None:
        try:
            if photo_file_id:
                sent = await api.send_photo(
                    chat_id, photo_file_id, caption=text,
                    reply_to_message_id=message["message_id"], reply_markup=reply_markup, parse_mode="HTML",
                )
            else:
                sent = await api.send_message(
                    chat_id, text, reply_to_message_id=message["message_id"],
                    reply_markup=reply_markup, parse_mode="HTML",
                )
        except Exception:
            log(f"[pets] failed to send a pet card:\n{traceback.format_exc()}")
            return
        if sent and "message_id" in sent:
            schedule_bot_delete(
                api, chat_id, [sent["message_id"]],
                GROUP_PETS_DELETE_AFTER if group_chat else PET_NOTICE_DELETE_AFTER,
                log, background_tasks,
            )

    try:
        user, _, _, _, _ = await stats.resolve_stat_target(
            telethon_client, entry, entry, argument,
            actor.get("username"), _display_name(actor), tz, log=log,
            requester_id=actor.get("id"),
        )
    except Exception:
        log(f"[pets] failed to resolve a /pet target:\n{traceback.format_exc()}")
        return
    if user is None:
        await deliver("Не нашёл такого участника.", None)
        return

    pet = pets.get_pet(entry, user.user_id)
    if not pet:
        if str(user.user_id) == str(actor.get("id")):
            button = ({"inline_keyboard": [[{
                "text": "Призвать Существо",
                "url": f"https://t.me/{bot_username}?start=pets",
            }]]} if bot_username else None)
            await deliver("У тебя ещё нет существа.", None, button)
        else:
            await deliver(f"У {html.escape(user.display_name)} пока нет существа.", None)
        return
    await deliver(pets_ui.pet_card(entry, user.user_id, pet), pet.get("photo_file_id"))


async def handle_duel_command(
    api: TelegramBotAPI, telethon_client, tz, message: dict, entry: str, command_text: str,
    bot_username: str | None, background_tasks: set, pets_flows: dict | None = None, log=print,
    target_from_followup: bool = False,
) -> None:
    """Run a duel. The challenger alone spends a duel use and cooldown."""
    # Nothing below this line exists without the game modules.
    if await _decline_game_command(api, message, log=log):
        return
    chat = message["chat"]
    chat_id = chat["id"]
    group_chat = chat.get("type") != "private"
    actor = message.get("from") or {}
    if group_chat:
        schedule_bot_delete(
            api, chat_id, [], GROUP_PETS_DELETE_AFTER, log, background_tasks,
            trigger_message_id=message["message_id"],
        )
    argument = command_text.split(maxsplit=1)[1].strip() if len(command_text.split(maxsplit=1)) == 2 else ""
    replied = (message.get("reply_to_message") or {}).get("from") or {}
    if not argument and replied and not replied.get("is_bot"):
        argument = replied.get("username") or _display_name(replied)

    async def notice(
        text: str, summon: bool = False, delete_after: int = DUEL_TARGET_INVALID_DELETE_AFTER,
        trigger_delete_after: int | None = DUEL_TARGET_INVALID_DELETE_AFTER,
    ) -> None:
        markup = None
        if summon and bot_username:
            markup = {"inline_keyboard": [[{
                "text": "Призвать Существо", "url": f"https://t.me/{bot_username}?start=pets",
            }]]}
        sent = await api.send_message(
            chat_id, text, reply_to_message_id=message["message_id"],
            reply_markup=markup, parse_mode="HTML",
        )
        if group_chat and sent and "message_id" in sent:
            schedule_bot_delete(
                api, chat_id, [sent["message_id"]],
                trigger_delete_after if trigger_delete_after is not None else delete_after,
                log, background_tasks,
                trigger_message_id=message["message_id"] if trigger_delete_after is not None else None,
            )

    if not argument:
        username = actor.get("username")
        challenger_name = f"@{username}" if username else html.escape(_display_name(actor))
        prompt = await api.send_message(
            chat_id, f"{challenger_name}, на кого нападаем?",
            reply_to_message_id=message["message_id"], parse_mode="HTML",
        )
        if pets_flows is not None and prompt and "message_id" in prompt:
            pets_flows[uuid.uuid4().hex[:10]] = {
                "awaiting": "duel_target",
                "chat_id": chat_id,
                "user_id": actor.get("id"),
                "entry": entry,
                "command_message_id": message["message_id"],
                "prompt_message_id": prompt["message_id"],
                "created_at": time.monotonic(),
            }
        if group_chat and prompt and "message_id" in prompt:
            schedule_bot_delete(
                api, chat_id, [prompt["message_id"]], DUEL_TARGET_PROMPT_DELETE_AFTER,
                log, background_tasks,
            )
        return
    challenger, xp = await _pets_context(telethon_client, entry, tz, actor, log=log)
    if challenger is None:
        await notice("Ты ещё не отслеживаешься в этом чате.")
        return
    try:
        target, _, _, _, _ = await stats.resolve_stat_target(
            telethon_client, entry, entry, argument,
            actor.get("username"), _display_name(actor), tz, log=log,
        )
    except Exception:
        log(f"[pets] failed to resolve duel target:\n{traceback.format_exc()}")
        await notice(
            "Пользователь не найден." if target_from_followup else "Не удалось найти соперника.",
        )
        return
    if target is None:
        await notice(
            "Пользователь не найден." if target_from_followup else "Не нашёл такого участника.",
        )
        return
    if str(target.user_id) == str(challenger.user_id):
        await notice("С собой дуэлиться нельзя.")
        return
    if not pets.get_pet(entry, challenger.user_id):
        await notice("У тебя ещё нет существа.", summon=True)
        return
    if not pets.get_pet(entry, target.user_id):
        await notice(f"У {html.escape(target.display_name)} пока нет существа.")
        return
    if pets.fights_left(entry, challenger.user_id, pets.today()) <= 0:
        await _pets_run_fight(
            api, chat_id, message["message_id"], entry, challenger.user_id, str(target.user_id),
            xp, log, background_tasks=background_tasks,
            no_fights_to_user_dm=group_chat,
        )
        return
    ok, reason = pets.claim_duel(entry, challenger.user_id, target.user_id)
    if not ok:
        # A stale/repeated duel target is useful feedback, but it must not linger in the
        # group. This applies to both a typed /duel and the force-reply target flow.
        await notice(
            html.escape(reason), delete_after=DUEL_TARGET_INVALID_DELETE_AFTER,
            trigger_delete_after=DUEL_TARGET_INVALID_DELETE_AFTER,
        )
        return
    await _pets_run_fight(
        api, chat_id, message["message_id"], entry, challenger.user_id, str(target.user_id),
        xp, log, background_tasks=background_tasks,
        include_keyboard=False,
        persistent_recipient_ids=(challenger.user_id, target.user_id),
        enforce_arena_target_limit=False,
        attacker_username=actor.get("username"),
    )

def _pets_fighter(entry: str, user_id, pet: dict, vs=None):
    """A pets_combat.Fighter built from EFFECTIVE stats -- purchased levels plus the pet's
    own level plus whatever it is wearing. Combat never reads the store itself, which is
    what lets a fight be replayed from a seed in a test.

    `vs` is the creature on the other side of THIS fight, and passing it is what applies
    Знакомое лицо. Omitted for a mob: there is no history with a mob to be sick of."""
    effective = pets.effective_stats(entry, user_id, vs=vs)
    return pets_combat.Fighter(
        key=str(user_id),
        name=pet.get("name") or "Существо",
        strength=effective.get("strength", 1),
        health=effective.get("health", 1),
        agility=effective.get("agility", 1),
        luck=effective.get("luck", 1),
        armor=effective.get("armor", 0),
        magic=effective.get("magic", 0),
        attack_scaling=pets.combat_weapon_scaling(entry, user_id),
        effects=pets.equipped_combat_effects(entry, user_id),
        level=pet.get("level", 1),
        skills=pets.skill_loadout(entry, user_id),
        personal_enchanted_scrolls=pets.personal_enchanted_scrolls(entry, user_id),
        shield=pets.combat_shield(entry, user_id),
        weapon_enchanted=pets.combat_weapon_enchanted(entry, user_id),
        character_element=(
            pet.get("element") if pet.get("element") in C.CHARACTER_ELEMENTS else None
        ),
    )


def _pets_image_item(pet: dict, slot: str) -> dict | None:
    """Small, serialization-safe equipment receipt for the result-image renderer."""
    code = (pet.get("equipped") or {}).get(slot)
    item = C.find_item(code) if code else None
    if item is None:
        return None
    effect = getattr(item, "effect", None)
    return {
        "name": item.name,
        "rarity": item.rarity,
        "bonuses": dict(item.bonuses),
        "effect": str(effect.get("text") or "") if isinstance(effect, dict) else "",
    }


def _parse_support_amount(raw: str) -> int | None:
    """Dollars out of whatever somebody typed, or None if it was not a number.

    Forgiving about how it is written -- "$20", "20$", "20.5", "20 долларов" all mean the
    same thing to a person -- and strict about the result being a plausible sum, since the
    only thing downstream of it is a message to a human. A rejection re-asks rather than
    guessing, because guessing wrong here puts a number nobody typed in front of the owner.
    """
    text = str(raw or "").strip().replace(",", ".")
    # The sign is inside the match rather than skipped over: reading "-5" as five dollars
    # would put a number in front of the owner that nobody typed.
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if match is None:
        return None
    try:
        value = float(match.group())
    except ValueError:
        return None
    amount = int(value)
    return amount if 1 <= amount <= 100_000 else None


async def _notify_support_owner(
    api: TelegramBotAPI, telethon_client, pledge: dict, known_chat_ids, log=print,
) -> None:
    """Tell the project owner somebody wants to chip in. Best effort, by design.

    A bot cannot open a conversation with someone who has never started it, and the owner
    is resolved from a username rather than a stored id, so this can legitimately fail. It
    is called AFTER the pledge is saved for exactly that reason -- donations.pledges is the
    record, and this is only the tap on the shoulder.
    """
    text = donations.pledge_summary(pledge)
    for username in PRIVILEGED_MANAGEMENT_USERNAMES:
        try:
            entity = await telethon_client.get_entity(username)
            owner_id = getattr(entity, "id", None)
            if owner_id is None:
                continue
            await api.send_message(owner_id, text, parse_mode=None)
            return
        except Exception:
            log(f"[pets] could not deliver a support pledge to @{username}:\n"
                f"{traceback.format_exc()}")
    log(f"[pets] support pledge stored but not delivered: {text.splitlines()[0]}")


async def _pets_start_flow(
    api: TelegramBotAPI, pets_flows: dict, chat_id, user_id, entry: str,
    awaiting: str, prompt_text: str, reply_to_message_id, owner_username: str | None = None,
) -> None:
    prompt = await api.send_message(
        chat_id, prompt_text, reply_to_message_id=reply_to_message_id,
        reply_markup={"force_reply": True, "selective": True}, parse_mode=None,
    )
    flow = {
        "created_at": time.monotonic(),
        "chat_id": chat_id,
        "user_id": user_id,
        "entry": entry,
        "awaiting": awaiting,
        "photo_file_id": None,
        "owner_username": owner_username,
        "prompt_message_id": prompt.get("message_id") if prompt else None,
    }
    pets_flows[uuid.uuid4().hex[:10]] = flow
    return flow


# Buttons that only DRAW a screen, and are therefore safe while the game is paused for an
# update. Kept as an allowlist rather than a list of things to block: a pause should fail
# closed, so an action somebody adds next month is refused until it has been thought about,
# instead of quietly slipping through the one gate meant to hold everything still.
#
# Navigation stays open so a player who opens the menu mid-update reads the notice on a
# working screen rather than meeting a wall of refusals.
# What still works while the game is CLOSED (GAME_ENABLED=0), as opposed to paused.
#
# Far narrower than PAUSE_SAFE_PET_ACTIONS below, and for a different reason: a pause is a
# few minutes during a deploy, so navigation stays open and only writes are held; a close
# is indefinite, so nothing that reads as "come and play" may answer at all. What is left
# is exactly quest moderation, which is not play -- somebody painted a model and is waiting
# to hear whether it counted, and that queue must not stop because the arena did.
#
# `main` is NOT here on purpose. It draws the arena menu -- cage, fights, farm, shop -- and
# a closed game must not advertise itself. A moderator does not need it: their route in is
# the "Проверить в Telegram" button on the alert they were sent, which lands directly on
# the review screen.
QUEST_MODERATION_ACTIONS = frozenset({
    "questreview", "questaccept", "questreject",
    "questmods", "questmodadd", "questmoddel",
    # A dead button on those same screens. Refusing it would answer a tap that asked for
    # nothing with a notice about a game the moderator did not mention.
    "noop",
})

# The painter's side of the same quests, which also stays open with the game switched off:
# the board (painting and real-life tabs only -- see pets_ui.quest_kinds), a quest's brief,
# the finished list and the reroll. The cabinet's «🎯 Квесты на покрас» button opens it.
QUEST_PLAYER_ACTIONS = frozenset({"quests", "questdetail", "questsdone", "questreroll"})
OPEN_WITHOUT_GAME_ACTIONS = QUEST_MODERATION_ACTIONS | QUEST_PLAYER_ACTIONS

PAUSE_SAFE_PET_ACTIONS = frozenset({
    "main", "info", "noop", "pet", "bag", "bagitems", "cage", "farm", "train", "fight",
    "history", "mail", "updates", "leaderboard", "slot", "shopslot", "skills", "skillpick",
    "forge", "weaponforge", "quests", "questdetail", "questsdone", "questmods", "dailybonus",
    "paintrune", "paintrunes", "casino", "ccombos", "cpokerstyles",
    # Reviewing is moderation, not play: it changes quest state but touches nothing a
    # restart can catch mid-write, and holding up the queue during an update helps nobody.
    "questreview", "questaccept", "questreject",
    # The collection is a standing offer and takes no game state at all.
    "support", "supportgive",
})

# What a player may still press while committed to a dungeon run. Everything else bounces
# back to the floor screen: the run is a commitment, and wandering off to the farm or the
# arena in the middle of it is what the gate exists to stop.
#
# Gear and scrolls are the deliberate exception. Every boss states the damage it is weak
# to, and answering that by swapping a weapon, burning a rune or re-slotting a scroll is
# the play the hint invites -- pets.equip and pets.unequip were unblocked for exactly that
# reason, and this set is the other half of it. Without it the «🎒 Снаряжение» button on
# the floor screen bounced off this gate and the change never reached a player at all.
#
# Scrolls are here for the same reason and nothing about them is spent by the swap: a
# scroll is never consumed, and every dungeon fight is simulated from scratch, so moving
# one between slots between two fights refreshes no cooldown and duplicates no charge. It
# only lets somebody standing in front of «Уязвим к огню» act on what they have just read.
#
# The shop and the other modes stay shut: those are trips out of the dungeon, not
# reactions inside it.
PET_ACTIONS_ALLOWED_IN_A_RUN = frozenset({
    "dungeon", "dungeonenter", "dungeonfight", "dungeonrest", "dungeonshop", "dungeonbuy",
    "dungeondescend", "dungeonquit", "dungeonchest",
    # The hand-fought boss. Both halves belong here or the fight would bounce off this
    # gate on its own floor: starting it, and every turn of it afterwards.
    "phoenixstart", "phoenixact", "phoenixauto", "gatekeeperstart", "gatekeeperact",
    "gatekeeperauto",
    # Reading the bag and changing what is worn.
    "bag", "bagitems", "equip", "unequip", "fav",
    # The scroll slots, and the picker screen that stands between them and a scroll.
    "skills", "skillpick", "skillclear", "setskill",
    # The forge, which is where a weapon is enchanted -- and every screen between it and
    # the rune that goes on the blade, so none of them is a button that refuses.
    "forge", "weaponforge", "reforge", "enchantmenu", "runemenu", "enchantrune", "enchant",
    "elementmenu", "elementset",
    "noop",
})


async def handle_pets_callback(
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    callback: dict,
    entry: str | None,
    pets_flows: dict,
    background_tasks: set,
    bot_username: str | None = None,
    known_chat_ids: dict[str, int] | None = None,
    log=print,
) -> None:
    """Every button in the pet menu.

    The tap is answered BEFORE anything that can block. _pets_context goes through
    Telethon to resolve the member, and a Telethon call made before answerCallbackQuery
    leaves the button spinning on the client until it times out -- a bug this codebase has
    already been bitten by once.
    """
    # Nothing below this line exists without the game modules. Note the gate: modules
    # LOADED, not game open -- a closed game still has to answer quest moderators.
    if not game_available() and await _decline_game_callback(api, callback, log=log):
        return
    parsed = pets_ui.parse_callback(callback.get("data"))
    if parsed is None:
        return
    owner_id, action, argument = parsed
    # The close is applied per action rather than at the door, because quest review lives
    # in this same menu and is the one thing GAME_ENABLED=0 is meant to keep (see
    # QUEST_MODERATION_ACTIONS). A no-op while the game is open.
    if (
        action not in OPEN_WITHOUT_GAME_ACTIONS
        and await _decline_game_callback(api, callback, log=log)
    ):
        return
    callback_id = callback.get("id")
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    actor = callback.get("from") or {}
    # Only in a DM: Telegram rejects a web_app button anywhere else, and the whole menu is
    # DM-only anyway (see handle_pets_command) -- checked rather than assumed, because a
    # rejected button would cost the entire redraw, not just the one row.
    pets_webapp_url = (
        _pets_page_url(cfg) if (message.get("chat") or {}).get("type") == "private" else None
    )

    # The owner id rides inside the button, so a forwarded menu cannot be used to spend
    # somebody else's coins.
    if str(actor.get("id")) != str(owner_id):
        await api.answer_callback_query(callback_id, "Это чужая арена.")
        return
    if entry is None:
        await api.answer_callback_query(callback_id, "Основной чат не настроен.")
        return
    if action == "noop":
        await api.answer_callback_query(callback_id, "Уже максимум.")
        return
    paused = maintenance.status()
    if paused["paused"] and action not in PAUSE_SAFE_PET_ACTIONS:
        # Answered on the button itself: the player is mid-tap, and a toast is where they
        # are already looking. The menu behind it is left exactly as it was.
        await api.answer_callback_query(callback_id, paused["notice"][:200])
        return
    no_arena_fights = (
        action in {"search", "attack"}
        and pets.fights_left(entry, owner_id, pets.today()) <= 0
    )
    await api.answer_callback_query(
        callback_id, pets_ui.ARENA_NO_FIGHTS_NOTICE if no_arena_fights else None,
    )

    # "Is this person a chat administrator" is an uncached getChatAdministrators call, so
    # it is made only for the four screens that actually ask -- the menu, which decides
    # whether to draw the moderator button, and the three that manage the list. Every
    # other button (equip, buy, farm, fight) is untouched by it.
    #
    # AFTER answer_callback_query, never before: a blocking call ahead of it leaves the
    # button spinning until the client gives up.
    can_appoint_mods = False
    is_finance_admin = False
    if entry and action in (
        "main", "fightnotify", "questmods", "questmodadd", "questmoddel",
        "questreview", "questaccept", "questreject",
    ):
        quest_admin_chat_id = await _resolve_chat_id(
            telethon_client, entry, known_chat_ids or {}, log=log,
        )
        can_appoint_mods = bool(quest_admin_chat_id) and await _can_manage_chat(
            api, quest_admin_chat_id, actor, entry,
        )
        if action in {"main", "fightnotify"} and quest_admin_chat_id:
            is_finance_admin = await _is_chat_admin_or_privileged(
                api, quest_admin_chat_id, actor,
            )
    is_quest_mod = can_appoint_mods or quests.is_moderator(
        entry, actor.get("id"), actor.get("username"),
    )

    user, xp = await _pets_context(telethon_client, entry, tz, actor, log=log)
    if user is None:
        await _send_pets_view(
            api, chat_id,
            ("Ты ещё не отслеживаешься -- напиши что-нибудь в чат и попробуй снова.",
             {"inline_keyboard": []}),
            message_id=message_id, log=log,
        )
        return
    user_id = user.user_id
    # A run left open when the game was switched off must not pull a painter into the
    # dungeon screen on their way to the quest board.
    if (
        game_open()
        and action not in PET_ACTIONS_ALLOWED_IN_A_RUN
        and pets.is_in_dungeon(entry, user_id)
    ):
        await _pets_toast_and_redraw(
            api, chat_id, message_id,
            "В подземелье можно менять снаряжение и свитки, зачаровывать оружие. "
            "Остальное — после забега.",
            pets_ui.dungeon_view(entry, user_id, xp), log,
        )
        return
    if no_arena_fights:
        # Exhaustion is private player state. Do not resolve or write to the public
        # result chat merely because the tap came from an old opponent card.
        await _send_pets_view(
            api, chat_id, pets_ui.fight_view(entry, user_id, xp),
            message_id=message_id, log=log,
        )
        return

    try:
        if action == "elementmenu":
            await _send_pets_view(
                api, chat_id, pets_ui.character_element_view(entry, user_id),
                message_id=message_id, log=log,
            )
            return
        if action == "elementset":
            ok, note = pets.set_character_element(entry, user_id, argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.main_view(entry, user_id, xp), log,
            )
            return
        # --- the two flows that need something back from the player ------------------
        if action in ("tame", "rename", "photo", "gift", "giftok"):
            if action == "gift" and pets_ui.valuable_item(C.find_item(argument)):
                ok, note, token = pets.begin_item_confirmation(entry, user_id, "gift", argument)
                await _send_pets_view(
                    api, chat_id,
                    pets_ui.item_confirmation_view(entry, user_id, xp, "gift", argument, token)
                    if ok else pets_ui.notice_view(user_id, note),
                    message_id=message_id, log=log,
                )
                return
            if action in ("gift", "giftok"):
                item_code, confirmation_token = (
                    pets_ui.parse_confirmation_argument(argument) if action == "giftok"
                    else (argument, None)
                )
                if not item_code:
                    await _send_pets_view(
                        api, chat_id, pets_ui.notice_view(user_id, "Подтверждение устарело. Начни заново."),
                        message_id=message_id, log=log,
                    )
                    return
                prompt = "Ответь на это сообщение @username получателя."
                if pets.gift_spends_paint(entry, user_id, item_code):
                    prompt += "\n\n" + pets_ui.GIFT_SPENDS_PAINT_NOTE
                gift_flow = await _pets_start_flow(
                    api, pets_flows, chat_id, actor.get("id"), entry, "gift_target",
                    prompt, message_id, actor.get("username"),
                )
                # The item code is server-side only; callbacks remain compact and cannot
                # be replayed by another menu owner.
                gift_flow["item_code"] = item_code
                gift_flow["confirmation_token"] = confirmation_token
                return
            prompts = {
                "tame": (
                    "Пришли фото своей покрашенной работы — картинкой, не файлом. "
                    "Она станет твоим существом и будет участвовать в боях против других игроков."
                ),
                "photo": "Пришли новое фото существа (картинкой, не файлом).",
                "rename": "Ответь на это сообщение новым именем существа.",
            }
            await _pets_start_flow(
                api, pets_flows, chat_id, actor.get("id"), entry,
                "name" if action == "rename" else f"photo_{action}",
                prompts[action], message_id, actor.get("username"),
            )
            return

        # --- supporting the project ----------------------------------------------------
        if action == "supportyes":
            # Only the amount is asked for, and only as a number: this is a note for a
            # conversation, never a payment. Nothing here takes card details, and the
            # prompt says so out loud so nobody types any.
            await _pets_start_flow(
                api, pets_flows, chat_id, actor.get("id"), entry, "support_amount",
                donations.AMOUNT_PROMPT, message_id, actor.get("username"),
            )
            return

        # --- purchases ---------------------------------------------------------------
        if action == "claimlevel":
            ok, note = pets.claim_pet_level(entry, user_id)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.main_view(
                    entry, user_id, xp, webapp_url=pets_webapp_url, quest_mod=is_quest_mod,
                    quest_pending=quests.pending_count(entry) if is_quest_mod else 0,
                    finance_admin=is_finance_admin,
                ), log,
            )
            return
        if action == "buycage":
            ok, note = pets.buy_cage(entry, user_id, xp)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.pet_view(entry, user_id, xp) if argument == "pet"
                else pets_ui.cage_view(entry, user_id, xp), log,
            )
            return
        if action == "upcage":
            ok, note = pets.upgrade_cage(entry, user_id, xp)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.pet_view(entry, user_id, xp) if argument == "pet"
                else pets_ui.cage_view(entry, user_id, xp), log,
            )
            return
        if action == "farmstart":
            # An unparseable/missing argument (a stale button from before this feature, a
            # malformed replay) must not crash the callback -- fall back to the six-hour
            # anchor rather than refusing the tap outright; start_farm still rejects
            # anything outside 1-8 on its own.
            try:
                hours = int(argument)
            except (TypeError, ValueError):
                hours = C.FARM_DURATION_HOURS
            ok, note = pets.start_farm(entry, user_id, hours)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action in ("questmodadd", "questmoddel"):
            # Re-checked here, not trusted from the button: an old keyboard survives a
            # restart and a demotion, and this one hands out a permission.
            if not can_appoint_mods:
                await _send_pets_view(
                    api, chat_id,
                    pets_ui.notice_view(user_id, "Это может только администратор чата."),
                    message_id=message_id, log=log,
                )
                return
            if action == "questmoddel":
                _ok, note = quests.remove_moderator(entry, argument)
                log(f"[pets] quest moderator removed by {user_id}: {argument} -- {note}")
                await _pets_toast_and_redraw(
                    api, chat_id, message_id, note,
                    pets_ui.quest_mods_view(entry, user_id, can_appoint_mods), log,
                )
                return
            await _pets_start_flow(
                api, pets_flows, chat_id, actor.get("id"), entry, "quest_mod_target",
                "Кого сделать модератором квестов? Ответь @username.",
                message_id, owner_username=actor.get("username"),
            )
            return
        if action in ("questreview", "questaccept", "questreject"):
            # The chat menu is a second, full moderation surface. Check the same gate as
            # the web routes instead of trusting that the keyboard once belonged to a mod.
            if not is_quest_mod:
                await _send_pets_view(
                    api, chat_id,
                    pets_ui.notice_view(user_id, "Проверять квесты могут только модераторы."),
                    message_id=message_id, log=log,
                )
                return
            if action == "questreview":
                await _send_pets_view(
                    api, chat_id, pets_ui.quest_review_view(entry, user_id),
                    message_id=message_id, log=log,
                )
                return
            submission = next(
                (row for row in quests.pending(entry) if row.get("id") == argument), None,
            )
            if submission is None:
                await _send_pets_view(
                    api, chat_id, pets_ui.quest_review_view(entry, user_id),
                    message_id=message_id, log=log,
                )
                return
            if action == "questaccept":
                accepted, note, receipt = quests.review(
                    entry, argument, user_id, True,
                    reviewer_name=_display_name(actor),
                )
                if accepted:
                    submission["paid"] = dict(receipt)
                    await _send_quest_completion(api, submission, log)
                    await mark_quest_submission_reviewed(
                        api, entry, submission, True, _display_name(actor), log=log,
                    )
                await _pets_toast_and_redraw(
                    api, chat_id, message_id, note,
                    pets_ui.quest_review_view(entry, user_id), log,
                )
                return
            flow = await _pets_start_flow(
                api, pets_flows, chat_id, actor.get("id"), entry, "quest_reject_reason",
                "Напиши причину отклонения. Она будет отправлена автору в личку бота.",
                message_id, owner_username=actor.get("username"),
            )
            flow["submission_id"] = argument
            return
        if action == "dungeon":
            await _send_pets_view(api, chat_id, pets_ui.dungeon_view(entry, user_id, xp),
                                  message_id=message_id, log=log)
            return
        if action == "dungeonshop":
            await _send_pets_view(api, chat_id,
                                  pets_ui.dungeon_shop_view(entry, user_id, xp),
                                  message_id=message_id, log=log)
            return
        if action in ("dungeonenter", "dungeonrest", "dungeondescend", "dungeonquit",
                      "dungeonfight", "dungeonchest", "dungeonbuy"):
            receipt = None
            if action == "dungeonchest":
                # open / fight / leave, all three redrawn by the same floor view below:
                # a chest is part of the floor it was found on, not a screen of its own.
                choice = str(argument or "").lower()
                if choice == "open":
                    ok, note, receipt = pets.dungeon_chest_open(entry, user_id)
                elif choice == "fight":
                    ok, note, receipt = pets.dungeon_chest_fight(entry, user_id)
                else:
                    ok, note = pets.dungeon_chest_leave(entry, user_id)
            elif action == "dungeonenter":
                ok, note = pets.enter_dungeon(entry, user_id)
            elif action == "dungeonrest":
                ok, note = pets.dungeon_rest(entry, user_id, xp, argument or "full")
            elif action == "dungeonbuy":
                ok, note = pets.dungeon_buy(entry, user_id, xp, argument or "")
            elif action == "dungeondescend":
                ok, note = pets.dungeon_descend(entry, user_id)
            elif action == "dungeonquit":
                ok, note = pets.quit_dungeon(entry, user_id)
            else:
                try:
                    index = int(argument)
                except (TypeError, ValueError):
                    index = 0
                ok, note, receipt = pets.dungeon_fight(entry, user_id, index)
            reward_text = pets_ui.dungeon_reward_text(receipt)
            if reward_text:
                note = f"{note}\n{reward_text}"
            rendered = (
                pets_ui.main_view(
                    entry, user_id, xp, webapp_url=pets_webapp_url, quest_mod=is_quest_mod,
                    quest_pending=quests.pending_count(entry) if is_quest_mod else 0,
                    finance_admin=is_finance_admin,
                )
                if action == "dungeonquit" and ok
                else pets_ui.dungeon_shop_view(entry, user_id, xp)
                if action == "dungeonbuy" else pets_ui.dungeon_view(entry, user_id, xp)
            )
            # A boss is the one dungeon fight worth reading back move by move, and it was
            # the only kind of fight in the game that never sent its log anywhere. Corridor
            # mobs deliberately stay silent: a pack floor is ten kills, and ten transcripts
            # would bury the run rather than document it.
            in_dm = (message.get("chat") or {}).get("type") == "private"
            if await _send_dungeon_boss_log(api, chat_id, entry, user_id, receipt, log) \
                    and in_dm:
                # The log has to sit ABOVE the menu, so the menu is re-sent beneath it
                # rather than edited in place further up the chat. Only in a DM: the log
                # always goes to the player's private chat, and a menu being driven from a
                # group must not be torn down to reorder it against a log it cannot see.
                await _delete_quietly(api, chat_id, message_id)
                message_id = None
            await _pets_toast_and_redraw(api, chat_id, message_id, note, rendered, log)
            return
        if action in ("phoenixstart", "phoenixact", "phoenixauto"):
            if action == "phoenixstart":
                _, note, state = pets.phoenix_start(entry, user_id)
            elif action == "phoenixauto":
                _, note, state = pets.phoenix_auto(entry, user_id)
            else:
                _, note, state = pets.phoenix_action(entry, user_id, argument or "")
            # A win clears the fight out of the run, so the state that came back with the
            # answer is the only copy of the last frame there will ever be -- it is handed
            # to the view rather than looked up again a moment too late. A loss takes the
            # whole run with it, and then the floor screen, which is also the run's
            # receipt, is the honest redraw.
            run_over = not pets.dungeon_status(entry, user_id).get("active")
            rendered = (
                pets_ui.dungeon_view(entry, user_id, xp)
                if state is None or run_over
                else pets_ui.phoenix_view(entry, user_id, xp, state=state)
            )
            # Most turns answer with nothing to say; the screen itself is the answer, and
            # a toast line prepended to it would just be a blank gap.
            if note:
                await _pets_toast_and_redraw(api, chat_id, message_id, note, rendered, log)
            else:
                await _send_pets_view(api, chat_id, rendered, message_id=message_id, log=log)
            return
        if action in ("gatekeeperstart", "gatekeeperact", "gatekeeperauto"):
            if action == "gatekeeperstart":
                _, note, state = pets.gatekeeper_start(entry, user_id)
            elif action == "gatekeeperauto":
                _, note, state = pets.gatekeeper_auto(entry, user_id)
            else:
                _, note, state = pets.gatekeeper_action(entry, user_id, argument or "")
            run_over = not pets.dungeon_status(entry, user_id).get("active")
            rendered = (
                pets_ui.dungeon_view(entry, user_id, xp)
                if state is None or run_over
                else pets_ui.gatekeeper_view(entry, user_id, xp, state=state)
            )
            if note:
                await _pets_toast_and_redraw(api, chat_id, message_id, note, rendered, log)
            else:
                await _send_pets_view(api, chat_id, rendered, message_id=message_id, log=log)
            return
        if action == "mob":
            block = pets.roll_mob(entry, user_id)
            await _send_pets_view(
                api, chat_id, pets_ui.mob_view(entry, user_id, block),
                message_id=message_id, log=log,
            )
            return
        if action == "mobfight":
            code, _, tier = str(argument or "").partition(":")
            block = pets.mob_block(entry, user_id, code, tier)
            if block is None:
                await _send_pets_view(
                    api, chat_id, pets_ui.notice_view(user_id, "Этот моб уже ушёл."),
                    message_id=message_id, log=log,
                )
                return
            mine = pets.get_pet(entry, user_id)
            hero = _pets_fighter(entry, user_id, mine)
            enemy = pets.mob_fighter(block)
            result = pets_combat.simulate(hero, enemy, seed=secrets.randbits(63))
            try:
                reward = pets.record_mob_fight(entry, user_id, block, result)
            except ValueError as e:
                await _send_pets_view(
                    api, chat_id, pets_ui.notice_view(user_id, str(e)),
                    message_id=message_id, log=log,
                )
                return
            report = pets_ui.fight_report(
                result, str(user_id),
                {str(user_id): mine.get("name"), enemy.key: block["name"]}, None,
            )
            log(
                f"[pets] mob {user_id} vs {block['code']} ({block['tier']}): "
                f"{'win' if reward['won'] else 'loss'}, gold {reward['gold']}, "
                f"rubies {reward['rubies']}, drop {reward.get('dropped_item')}"
            )
            await _send_pets_view(
                api, chat_id,
                (pets_ui.mob_result_text(reward, report), pets_ui.mob_result_keyboard(user_id)),
                message_id=message_id, log=log,
            )
            return
        if action == "questreroll":
            raw_kind, _separator, _code = str(argument or "").partition(":")
            kind = pets_ui.quest_kind(raw_kind, game_open())
            ok, note = quests.reroll(entry, user_id, kind=kind)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.quests_view(
                    entry, user_id, kind, webapp_url=pets_webapp_url, game_open=game_open(),
                ), log,
            )
            return
        if action == "farmticket":
            ok, note = pets.use_farm_ticket(entry, user_id)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action == "farmcancel":
            ok, note = pets.cancel_farm(entry, user_id)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action == "upfarm":
            ok, note = pets.upgrade_farm(entry, user_id, xp)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action == "farmup":
            ok, note = pets.upgrade_farm_feature(entry, user_id, xp, argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action == "quarrybuy":
            ok, note = pets.buy_pickaxe(entry, user_id, xp)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action == "paintapply":
            rune_id, separator, raw_index = str(argument or "").partition(",")
            candidates = pets.personal_paint_candidates(entry, user_id, rune_id)
            if not separator or not raw_index.isdecimal() or int(raw_index) >= len(candidates):
                note = "Этот выбор уже устарел. Открой руну заново."
            else:
                ok, note, _receipt = pets.apply_personal_paint_rune(
                    entry, user_id, rune_id, candidates[int(raw_index)]["code"],
                )
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.personal_paint_runes_view(entry, user_id), log,
            )
            return
        if action == "paintremove":
            applied = pets.personal_paint_status(entry, user_id).get("applied", [])
            code = next(
                (row["code"] for row in applied if row.get("rune_id") == str(argument or "")),
                None,
            )
            if code is None:
                note = "Этот покрас уже снят."
            else:
                ok, note = pets.remove_personal_paint_rune(entry, user_id, code)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.personal_paint_runes_view(entry, user_id), log,
            )
            return
        if action == "shovelbuy":
            ok, note = pets.buy_shovel(entry, user_id, xp)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action == "quarrystart":
            ok, note = pets.start_quarry(entry, user_id, argument or C.QUARRY_DURATION_HOURS)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action == "quarrycancel":
            ok, note = pets.cancel_quarry(entry, user_id)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.farm_view(entry, user_id, xp), log
            )
            return
        if action == "meadow":
            # The same button both opens the screen and starts a round: the "Зайти" button
            # on the meadow list and the two shortcuts on the farm screen all carry a size
            # argument, and a bare tap (redrawing an already-open cell, or getting here
            # from elsewhere) carries none. start_meadow itself explains a missing ticket,
            # so nothing here needs to check the wallet first.
            if argument:
                _ok, note = pets.start_meadow(entry, user_id, argument)
                await _pets_toast_and_redraw(
                    api, chat_id, message_id, note, pets_ui.meadow_view(entry, user_id, xp), log
                )
            else:
                await _send_pets_view(
                    api, chat_id, pets_ui.meadow_view(entry, user_id, xp),
                    message_id=message_id, log=log,
                )
            return
        if action == "meadowpick":
            ok, note, _status = pets.pick_meadow_cell(entry, user_id, argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.meadow_view(entry, user_id, xp), log
            )
            return
        if action in ("up", "up10"):
            ok, note, _ = pets.upgrade_stat(
                entry, user_id, xp, argument, times=10 if action == "up10" else 1
            )
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.train_view(entry, user_id, xp), log
            )
            return
        if action == "respec":
            ok, note, _ = pets.respec_stats(entry, user_id, xp)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.train_view(entry, user_id, xp), log
            )
            return
        if action == "buy":
            ok, note = pets.buy_item(entry, user_id, xp, argument)
            slot = pets_ui.slot_of(argument)
            # Redraw the shelf the purchase was made from, not the slot's full catalogue:
            # landing on page one of ~30 drop-only trophies after buying is exactly what
            # made the shop look like it sold nothing but weapons.
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.store_view(entry, user_id, xp) if slot == "weapon"
                else pets_ui.shop_slot_view(entry, user_id, xp, slot), log
            )
            return
        if action == "sell":
            if pets_ui.valuable_item(C.find_item(argument)):
                ok, note, token = pets.begin_item_confirmation(entry, user_id, "sell", argument)
                await _send_pets_view(
                    api, chat_id,
                    pets_ui.item_confirmation_view(entry, user_id, xp, "sell", argument, token)
                    if ok else pets_ui.notice_view(user_id, note),
                    message_id=message_id, log=log,
                )
                return
            ok, note, _ = pets.sell_item(entry, user_id, argument)
            slot = pets_ui.slot_of(argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.bag_items_view(entry, user_id, xp, slot), log
            )
            return
        if action == "sellok":
            item_code, confirmation_token = pets_ui.parse_confirmation_argument(argument)
            if not item_code:
                await _send_pets_view(
                    api, chat_id, pets_ui.notice_view(user_id, "Подтверждение устарело. Начни заново."),
                    message_id=message_id, log=log,
                )
                return
            ok, note, _ = pets.sell_item(entry, user_id, item_code, confirmation_token)
            slot = pets_ui.slot_of(item_code)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.bag_items_view(entry, user_id, xp, slot), log
            )
            return
        if action == "lock":
            ok, note, _ = pets.toggle_item_lock(entry, user_id, argument)
            slot = pets_ui.slot_of(argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.bag_items_view(entry, user_id, xp, slot), log
            )
            return
        if action == "fav":
            ok, note, pinned = pets.toggle_item_favourite(entry, user_id, argument)
            # Redrawn where the player pressed it. Unpinning from the pinned page must
            # stay on that page -- bouncing them into the weapon list to watch the item
            # they just removed is a worse answer than an empty shelf.
            slot = pets.FAVOURITE_SLOT if not pinned and ok else pets_ui.slot_of(argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.bag_items_view(entry, user_id, xp, slot), log
            )
            return
        if action == "store":
            await _send_pets_view(
                api, chat_id, pets_ui.store_view(entry, user_id, xp, argument),
                message_id=message_id, log=log,
            )
            return
        if action == "collection":
            await _send_pets_view(
                api, chat_id, pets_ui.collection_view(entry, user_id, xp, argument),
                message_id=message_id, log=log,
            )
            return
        if action == "equip":
            ok, note = pets.equip(entry, user_id, argument)
            slot = pets_ui.slot_of(argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.bag_items_view(entry, user_id, xp, slot), log
            )
            return
        if action == "unequip":
            ok, note = pets.unequip(entry, user_id, argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.bag_items_view(entry, user_id, xp, argument), log
            )
            return

        # --- the arena ---------------------------------------------------------------
        if action == "search":
            if pets.fights_left(entry, user_id, pets.today()) <= 0:
                await _send_pets_view(
                    api, chat_id, pets_ui.fight_view(entry, user_id, xp),
                    message_id=message_id, log=log,
                )
                return
            current_opponent_id = pets_ui.parse_search_argument(argument)
            opponent_id = pets.find_opponent(
                entry,
                user_id,
                exclude_ids={current_opponent_id} if current_opponent_id else None,
                attackable_only=True,
            )
            if opponent_id is None:
                await _send_pets_view(
                    api, chat_id,
                    pets_ui.notice_view(
                        user_id,
                        "Соперников пока нет: ты единственный, кто завёл существо. "
                        "Позови кого-нибудь в чат.",
                    ),
                    message_id=message_id, log=log,
                )
                return
            await _send_pets_view(
                api, chat_id,
                pets_ui.opponent_view(entry, user_id, opponent_id, xp),
                message_id=message_id, log=log,
            )
            return

        if action == "attack":
            await _pets_run_fight(
                api, chat_id, message_id, entry, user_id, argument, xp, log,
                attacker_username=actor.get("username"),
                background_tasks=background_tasks,
                persistent_recipient_ids=(user_id, argument),
                arena_menu_chat_id=chat_id,
                arena_menu_message_id=message_id,
            )
            return

        if action == "fightnotify":
            enabled = pets.toggle_fight_result_notifications(entry, user_id)
            await _pets_toast_and_redraw(
                api, chat_id, message_id,
                "Уведомления о результатах боёв включены."
                if enabled else "Уведомления о результатах боёв выключены.",
                pets_ui.main_view(
                    entry, user_id, xp, webapp_url=pets_webapp_url, quest_mod=is_quest_mod,
                    quest_pending=quests.pending_count(entry) if is_quest_mod else 0,
                    finance_admin=is_finance_admin,
                ), log,
            )
            return

        if action == "dailybonusclaim":
            # economy owns this ledger entirely -- unlike almost every other purchase in
            # this handler, there is no pets.py wrapper to call, because the whole point of
            # this button is that it works for someone who has never bought a cage.
            claimed, amount, streak = economy.claim_daily_bonus(entry, user_id)
            note = (
                f"🎁 +{amount} монет! Серия — день {streak}."
                if claimed else "Бонус за сегодня уже забран. Заходи завтра."
            )
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.daily_bonus_view(entry, user_id, xp), log
            )
            return
        if action == "newsclaim":
            # Same order as the Mini App route: credit first through the idempotent
            # grant_rubies_once, then record the claim. A crash between the two re-runs a
            # grant that already happened instead of swallowing the reward.
            note = pets_updates.find(entry, argument)
            if note is None or (note.reward_rubies <= 0 and note.reward_tickets <= 0):
                message = "За эту новость награды нет."
            elif argument in pets_updates.claimed_ids(entry, user_id):
                message = "Награда уже получена."
            else:
                source = pets_updates.reward_source(argument, user_id)
                if note.reward_rubies:
                    pets.grant_rubies_once(entry, user_id, note.reward_rubies, source)
                if note.reward_tickets:
                    pets.grant_meadow_tickets_once(
                        entry, user_id, note.reward_tickets, source,
                    )
                pets_updates.mark_claimed(entry, user_id, argument)
                message = "🎁 " + " · ".join(
                    part for part in (
                        f"+{note.reward_rubies} 💎" if note.reward_rubies else "",
                        f"+{note.reward_tickets} 🎫" if note.reward_tickets else "",
                    ) if part
                )
            # Redraw the page the note actually sits on, so the button it was pressed
            # from is the one that turns into «Награда получена».
            page = next(
                (index for index, row in enumerate(reversed(pets_updates.all_updates(entry)))
                 if row.id == argument),
                0,
            )
            await _pets_toast_and_redraw(
                api, chat_id, message_id, message,
                pets_ui.updates_view(entry, user_id, page), log,
            )
            return
        if action == "setskill":
            raw_slot, _, code = str(argument or "").partition(":")
            ok, note = pets.set_skill_slot(entry, user_id, raw_slot, code)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.skills_view(entry, user_id), log
            )
            return
        if action == "bday":
            try:
                receipt = pets.congratulate(entry, user_id)
                note = ("Ты уже поздравил сегодня." if receipt.get("already")
                        else f"Поздравление отправлено. +{receipt['gold']} золота"
                             + (f", +{receipt['xp']} опыта" if receipt.get("xp") else ""))
            except ValueError as e:
                receipt, note = None, str(e)
            # Paid and stored already; a closed DM must not turn this into a failure.
            if receipt and not receipt.get("already"):
                try:
                    await api.send_message(
                        receipt["celebrant"],
                        f"🎂 Вас поздравил {receipt.get('greeter_name') or 'кто-то'} на арене."
                        f"\n\n+{receipt['celebrant_gold']} золота"
                        + (f", +{receipt['celebrant_xp']} опыта" if receipt.get("celebrant_xp") else ""),
                        parse_mode=None,
                    )
                except ChatSummaryError as e:
                    log(f"[pets] birthday DM to {receipt['celebrant']} failed: {e}")
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.fight_view(entry, user_id, xp), log
            )
            return
        if action == "skillclear":
            ok, note = pets.clear_skill_slot(entry, user_id, argument)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.skills_view(entry, user_id), log
            )
            return
        if action == "reforge":
            # «rarity:slot:cursed» -- a recipe is three fields since the cursed ladder
            # started sharing "rare" and "legendary" with the ordinary one. A button drawn
            # before that flag existed only ever carries the first two, and a missing
            # third field is exactly "not cursed", so old messages keep forging what they
            # always forged.
            parts = str(argument or "").split(":")
            rarity = parts[0] if parts else ""
            forge_slot = parts[1] if len(parts) > 1 else ""
            cursed = parts[2] == "1" if len(parts) > 2 else False
            ok, note, _result_code = pets.reforge_items(
                entry, user_id, rarity, forge_slot, cursed=cursed,
            )
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note,
                pets_ui.forge_view(entry, user_id, xp), log,
            )
            return
        if action == "enchantmenu":
            await _send_pets_view(
                api, chat_id, pets_ui.enchant_weapon_view(entry, user_id, argument),
                message_id=message_id, log=log,
            )
            return
        if action == "runemenu":
            await _send_pets_view(
                api, chat_id, pets_ui.rune_enchant_view(entry, user_id),
                message_id=message_id, log=log,
            )
            return
        if action == "enchantrune":
            await _send_pets_view(
                api, chat_id, pets_ui.rune_weapon_view(entry, user_id, argument),
                message_id=message_id, log=log,
            )
            return
        if action == "enchant":
            code, _, element = str(argument or "").partition(":")
            ok, note = pets.enchant_weapon(entry, user_id, code, element)
            await _pets_toast_and_redraw(
                api, chat_id, message_id, note, pets_ui.forge_view(entry, user_id, xp), log,
            )
            return

        if action == "cgame":
            await _send_pets_view(
                api, chat_id, pets_ui.casino_bet_view(entry, user_id, xp, argument),
                message_id=message_id, log=log,
            )
            return

        if action == "cbet":
            game, _, raw_stake = str(argument or "").partition(":")
            stake = casino.valid_stake(raw_stake, game)
            if stake is None or game not in casino.GAMES:
                await _send_pets_view(api, chat_id, pets_ui.casino_view(entry, user_id, xp), message_id=message_id, log=log)
                return
            if game in {"poker", "poker_ai"}:
                result = casino.start_poker(
                    entry, user_id, xp, stake,
                    mode="opponent" if game == "poker_ai" else "classic",
                )
                rendered = pets_ui.casino_poker_view(entry, user_id, xp, result.get("active")) \
                    if result.get("ok") else pets_ui.casino_result_view(entry, user_id, xp, result)
            elif game == "shell":
                rendered = pets_ui.casino_shell_view(entry, user_id, xp, stake)
            elif game == "highlow":
                rendered = pets_ui.casino_highlow_view(entry, user_id, xp, stake)
            else:
                rendered = pets_ui.casino_view(entry, user_id, xp)
            await _send_pets_view(api, chat_id, rendered, message_id=message_id, log=log)
            return

        if action in {"cshell", "chighlow"}:
            raw_stake, _, game_argument = str(argument or "").partition(":")
            stake = casino.valid_stake(raw_stake)
            if action == "cshell":
                result = casino.play_shell(entry, user_id, xp, stake, game_argument)
            else:
                raw_open_card, separator, choice = game_argument.partition(":")
                # Buttons from older messages contain only the choice and keep the old 7.
                open_card = raw_open_card if separator else 7
                choice = choice if separator else raw_open_card
                result = casino.play_highlow(entry, user_id, xp, stake, choice, open_card)
            await _send_pets_view(
                api, chat_id, pets_ui.casino_result_view(entry, user_id, xp, result),
                message_id=message_id, log=log,
            )
            return

        if action == "cpoker":
            raw_raise = str(argument or "")
            raise_by = raw_raise.partition(":")[2] if raw_raise.startswith("raise:") else raw_raise
            result = casino.advance_poker(entry, user_id, xp, raise_by)
            if result.get("active"):
                notice = (
                    f"⚠️ Не хватает {int(result.get('stake', 0) or 0)} монет для этого действия.\n\n"
                    if result.get("error") == "funds" else ""
                )
                rendered = pets_ui.casino_poker_view(entry, user_id, xp, result["active"], notice)
            else:
                rendered = pets_ui.casino_result_view(entry, user_id, xp, result)
            await _send_pets_view(api, chat_id, rendered, message_id=message_id, log=log)
            return

        if action in {"cgoatpick", "cgoat"}:
            # Old Telegram messages can outlive the removed game. Opening either retired
            # button redraws the current lobby; active_game refunds a persisted wager.
            await _send_pets_view(
                api, chat_id, pets_ui.casino_view(entry, user_id, xp),
                message_id=message_id, log=log,
            )
            return

        # --- plain redraws -------------------------------------------------------------
        if action == "updates":
            # Opening the log, rather than merely seeing the menu button, acknowledges
            # the newest release.  Navigation is intentionally the same action so old
            # buttons remain safe across a restart.
            pets_updates.mark_latest_read(entry, user_id)
        views = {
            "main": lambda: pets_ui.main_view(
                entry, user_id, xp, webapp_url=pets_webapp_url, quest_mod=is_quest_mod,
                quest_pending=quests.pending_count(entry) if is_quest_mod else 0,
                finance_admin=is_finance_admin,
            ),
            "questmods": lambda: pets_ui.quest_mods_view(entry, user_id, can_appoint_mods),
            "info": lambda: pets_ui.info_view(user_id),
            "cage": lambda: pets_ui.cage_view(entry, user_id, xp),
            "farm": lambda: pets_ui.farm_view(entry, user_id, xp),
            "train": lambda: pets_ui.train_view(entry, user_id, xp),
            "bag": lambda: pets_ui.bag_view(entry, user_id, xp),
            "paintrunes": lambda: pets_ui.personal_paint_runes_view(entry, user_id),
            "paintrune": lambda: pets_ui.personal_paint_targets_view(
                entry, user_id, argument,
            ),
            "skills": lambda: pets_ui.skills_view(entry, user_id),
            "skillpick": lambda: pets_ui.skill_picker_view(
                entry, user_id, *pets_ui.parse_slot_argument(argument),
            ),
            "forge": lambda: pets_ui.forge_view(entry, user_id, xp),
            "weaponforge": lambda: pets_ui.weapon_forge_view(user_id),
            "fight": lambda: pets_ui.fight_view(entry, user_id, xp),
            "history": lambda: pets_ui.history_view(entry, user_id),
            "support": lambda: pets_ui.support_view(entry, user_id),
            "supportgive": lambda: pets_ui.support_confirm_view(user_id),
            "mail": lambda: pets_ui.mail_view(entry, user_id),
            "updates": lambda: pets_ui.updates_view(
                entry, user_id, int(argument) if argument.isdigit() else 0,
            ),
            "leaderboard": lambda: pets_ui.leaderboard_view(
                entry, user_id, int(argument) if argument.isdigit() else 0,
            ),
            "pet": lambda: pets_ui.pet_view(entry, user_id, xp),
            "slot": lambda: pets_ui.slot_view(
                entry, user_id, xp, *pets_ui.parse_slot_argument(argument),
            ),
            "shopslot": lambda: pets_ui.shop_slot_view(entry, user_id, xp, argument),
            "casino": lambda: pets_ui.casino_view(entry, user_id, xp),
            "ccombos": lambda: pets_ui.casino_combinations_view(user_id, argument),
            "cpokerstyles": lambda: pets_ui.casino_poker_styles_view(user_id),
            "quests": lambda: pets_ui.quests_view(
                entry, user_id, pets_ui.quest_kind(argument, game_open()),
                webapp_url=pets_webapp_url, game_open=game_open(),
            ),
            "questdetail": lambda: pets_ui.quest_detail_view(
                entry, user_id, *(str(argument or "paint:").split(":", 1)),
                webapp_url=pets_webapp_url, game_open=game_open(),
            ),
            "questsdone": lambda: pets_ui.quests_done_view(
                entry, user_id, int(argument) if argument.isdigit() else 1,
                webapp_url=pets_webapp_url, game_open=game_open(),
            ),
            "dailybonus": lambda: pets_ui.daily_bonus_view(entry, user_id, xp),
            "bagitems": lambda: pets_ui.bag_items_view(
                entry, user_id, xp, *pets_ui.parse_slot_argument(argument),
            ),
        }
        render = views.get(action)
        if render is None:
            return
        await _send_pets_view(api, chat_id, render(), message_id=message_id, log=log)
    except Exception:
        log(f"[pets] callback '{action}' failed:\n{traceback.format_exc()}")
        await _send_pets_view(
            api, chat_id,
            pets_ui.notice_view(user_id, "Что-то сломалось. Попробуй ещё раз: /arena"),
            message_id=message_id, log=log,
        )


async def _pets_toast_and_redraw(api, chat_id, message_id, note: str, rendered, log) -> None:
    """A purchase's answer belongs ON the screen it changed, not in a toast that vanishes:
    the note is prepended to the redrawn view so "не хватает 40 монет" is still readable a
    minute later, next to the price that caused it."""
    text, keyboard = rendered
    await _send_pets_view(
        api, chat_id, (f"{html.escape(note)}\n\n{text}", keyboard),
        message_id=message_id, log=log,
    )


def _pets_farm_return_text(receipt: dict) -> str:
    """Format a persistent private notification for a completed (or cancelled) farm trip."""
    name = html.escape(str(receipt.get("pet_name") or "Ваш питомец"))
    gold = int(receipt.get("gold", receipt.get("coins", 0)) or 0)
    experience = int(receipt.get("xp", receipt.get("experience", 0)) or 0)
    hours = int(receipt.get("hours", 0) or 0)
    shift_label = f" ({hours} ч)" if hours else ""
    lines = [f"🌾 Ваш питомец <b>{name}</b> вернулся с фермы{shift_label}!"]
    lines.append(f"Принёс: 🪙 {gold:,} · ✨ {experience} опыта.".replace(",", "."))
    item = receipt.get("item") or receipt.get("item_code") or receipt.get("dropped_item")
    if isinstance(item, dict):
        item_name = item.get("name")
        item_description = item.get("description")
    else:
        found = C.find_item(item) if item else None
        item_name = found.name if found else None
        item_description = found.description if found else None
    if item_name:
        suffix = f" — {html.escape(str(item_description))}" if item_description else ""
        rarity = getattr(found, "rarity", None) if not isinstance(item, dict) else item.get("rarity")
        rarity_icons = {
            "cursed": "♠", "common": "○", "uncommon": "●", "rare": "♦", "legendary": "▲",
        }
        lines.append(
            f"🎁 Нашёл: {rarity_icons.get(rarity, '•')} <b>{html.escape(str(item_name))}</b>{suffix}"
        )
        if receipt.get("auto_equipped"):
            lines.append("⚡ Предмет оказался лучше и был надет автоматически.")
    levels_gained = int(receipt.get("levels_gained", 0) or 0)
    if levels_gained:
        lines.append(f"⬆️ Новый уровень питомца: {receipt.get('level', 1)} (+{levels_gained}).")
    return "\n".join(lines)


async def _pets_deliver_farm_returns(api, entries, log=print) -> None:
    """Settle due runs, then deliver receipt DMs without ever duplicating a payout."""
    for entry in entries:
        try:
            # The core settles each run exactly once.  Notification acknowledgement is
            # separate, so a restart/closed DM merely retries delivery on the next pass.
            pets.settle_completed_farms(entry)
            receipts = pets.pending_farm_notifications(entry)
        except Exception:
            log(f"[pets] farm settlement failed for '{entry}':\n{traceback.format_exc()}")
            continue
        for receipt in receipts:
            if not isinstance(receipt, dict):
                log(f"[pets] ignoring malformed farm receipt for '{entry}': {receipt!r}")
                continue
            owner_id = receipt.get("user_id", receipt.get("owner_id"))
            run_id = receipt.get("run_id")
            if owner_id is None or not run_id:
                log(f"[pets] ignoring farm receipt without owner/run id for '{entry}': {receipt!r}")
                continue
            chat_id = int(owner_id) if str(owner_id).lstrip("-").isdigit() else owner_id
            try:
                # No deletion timer: this is the requested personal completion notice.
                await api.send_message(chat_id, _pets_farm_return_text(receipt), parse_mode="HTML")
            except Exception:
                log(f"[pets] farm return DM to {owner_id} failed; will retry:\n{traceback.format_exc()}")
                continue
            try:
                pets.mark_farm_notified(entry, owner_id, run_id)
            except Exception:
                # It is safe to retry an already sent receipt; settlement remains complete.
                log(f"[pets] could not mark farm return {run_id} delivered:\n{traceback.format_exc()}")


DAILY_CHATTER_MEDALS = ("🥇", "🥈", "🥉")


def _pets_chatter_prize_text(day, paid: list[dict]) -> str:
    """One compact chat announcement for yesterday's three most active talkers.

    `paid` is exactly what economy.daily_chatter_prizes returned -- already ordered by
    place, already carrying only the rows that were newly credited -- so this only has to
    format it, never decide who won.
    """
    lines = [f"🖌 <b>Болтуны у мольберта — {day.strftime('%d.%m')}</b>"]
    for row in paid:
        place = int(row.get("place") or 0)
        medal = DAILY_CHATTER_MEDALS[place - 1] if 1 <= place <= len(DAILY_CHATTER_MEDALS) else "🎖"
        username = row.get("username")
        name = f"@{username}" if username else (row.get("display_name") or "кто-то")
        # XP, not raw messages: the same figure the tree's morning digest reports, so a
        # member who reads both sees one number describing their day rather than two.
        coins = pets_ui._plural(
            int(row.get("amount", 0) or 0), "монета", "монеты", "монет",
        )
        lines.append(
            f"{medal} {html.escape(str(name))} — {int(row.get('xp', 0) or 0)} XP, +{coins}"
        )
    lines.append("Кисть в руки — и защищать место в тройке до завтра.")
    return "\n".join(lines)


async def _pets_announce_daily_chatter_prizes(
    api, telethon_client, entries, known_chat_ids: dict[str, int], tz, log=print,
) -> None:
    """Pay yesterday's top three talkers, chat by chat, and announce it where it happened.

    Mirrors _pets_deliver_farm_returns immediately above: one chat's failure (an
    unresolved chat_id, a blocked send) is logged and skipped rather than taking the whole
    loop -- and therefore every other chat's payout -- down with it.

    Yesterday, never today: a day's XP is only final once the day is over (see
    economy.daily_chatter_prizes). `tz` is the app-wide configured timezone the rest of
    this file already threads through for exactly this "what calendar day is it" question
    -- a naive datetime.now() would drift the cutover away from what /tree and /stat show.

    The chat's words-per-point calibration is resolved here, the same way the tree digest
    resolves it, because it needs the Telethon client that economy.py deliberately has no
    access to. It is cached to disk after the first calibration, so this is a file read on
    every run but the very first.

    economy.daily_chatter_prizes is idempotent per (chat, day) via grant_once, so calling
    this once an hour or once a minute costs nothing extra: a chat already paid for
    yesterday simply returns an empty list and this function does nothing, not even a log
    line, for it.
    """
    yesterday = datetime.now(tz).date() - timedelta(days=1)
    for entry in entries:
        try:
            wpp = await stats.words_per_point(telethon_client, entry, entry, tz, log=log)
            paid = economy.daily_chatter_prizes(entry, yesterday, wpp)
        except Exception:
            log(f"[pets] daily chatter prize payout failed for '{entry}':\n{traceback.format_exc()}")
            continue
        if not paid:
            continue
        try:
            chat_id = await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
            if chat_id is None:
                log(
                    f"[pets] paid daily chatter prizes for '{entry}' but could not resolve "
                    "its chat_id to announce them"
                )
                continue
            await api.send_message(chat_id, _pets_chatter_prize_text(yesterday, paid), parse_mode="HTML")
        except Exception:
            # The grant already landed (grant_once committed before this function was even
            # called) -- a failed announcement is cosmetic and must never be retried in a
            # way that could re-trigger the payout.
            log(f"[pets] failed to announce daily chatter prizes for '{entry}':\n{traceback.format_exc()}")


ARENA_NEWS_USAGE = (
    "Формат: /arenanews заголовок, дальше с новой строки — текст.\n\n"
    "Пример:\n"
    "/arenanews 🌾 Ферма стала быстрее\n"
    "Смена теперь приносит на 20% больше монет.\n\n"
    "Одной строкой тоже можно — она станет заголовком. "
    "Запись попадёт в «📰 Обновления» и покажется всем с красной точкой. "
    "Разметка не поддерживается: текст публикуется как есть."
)


async def handle_arena_news_command(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    entry: str,
    command_text: str,
    home_chat_ref: str | None,
    known_chat_ids: dict[str, int],
    log=print,
) -> None:
    """Append one entry to the arena changelog straight from Telegram.

    The shipped entries in pets_updates.UPDATES need a deploy; this does not, which is the
    whole point -- a balance change announced days after the release that caused it should
    not have to wait for the next one.
    """
    # Nothing below this line exists without the game modules.
    if await _decline_game_command(api, message, log=log):
        return
    source_chat = message["chat"]
    source_chat_id = source_chat["id"]
    actor = message.get("from") or {}

    async def reply(text: str) -> None:
        await api.send_message(
            source_chat_id, text,
            reply_to_message_id=message.get("message_id"), parse_mode=None,
        )

    # Admin rights belong to the game's chat, not to the DM the command may be typed in.
    if source_chat.get("type") == "private":
        destination_chat_id = await _resolve_chat_id(
            telethon_client, entry or home_chat_ref, known_chat_ids, log=log,
        )
    else:
        destination_chat_id = source_chat_id
    if destination_chat_id is None:
        await reply("Не удалось найти основной чат, чтобы проверить права.")
        return
    if not await _is_chat_admin_or_privileged(api, destination_chat_id, actor):
        await reply("Писать в обновления могут только администраторы чата.")
        return

    body = ""
    for spelling in ARENA_NEWS_COMMANDS:
        if command_text.lower().startswith(spelling):
            # Only the ends are stripped: the newline between headline and note is the
            # one piece of structure this command has.
            body = command_text[len(spelling):].strip()
            break
    if not body:
        await reply(ARENA_NEWS_USAGE)
        return
    # First line is the headline, the rest is the note. A one-line message is all
    # headline: that is the shape of most small announcements.
    title, _, text = body.partition("\n")
    try:
        update = pets_updates.add(entry, title, text, author_id=actor.get("id"))
    except ValueError:
        await reply(ARENA_NEWS_USAGE)
        return

    total = len(pets_updates.all_updates(entry))
    log(f"[pets] {actor.get('id')} added arena update {update.id} to '{entry}'")
    await reply(
        f"Опубликовано в «📰 Обновления» ({total}-я запись).\n"
        "Игроки увидят красную точку в меню /arena."
    )


async def handle_test_fight_command(
    api: TelegramBotAPI,
    telethon_client,
    message: dict,
    entry: str,
    home_chat_ref: str | None,
    known_chat_ids: dict[str, int],
    log=print,
) -> None:
    """Post a real combat simulation without changing any game or economy state."""
    # Nothing below this line exists without the game modules.
    if await _decline_game_command(api, message, log=log):
        return
    source_chat = message["chat"]
    source_chat_id = source_chat["id"]
    actor = message.get("from") or {}
    if source_chat.get("type") == "private":
        destination_chat_id = await _resolve_chat_id(
            telethon_client, entry or home_chat_ref, known_chat_ids, log=log,
        )
    else:
        destination_chat_id = source_chat_id

    if destination_chat_id is None:
        await api.send_message(
            source_chat_id, "Не удалось найти основной чат для тестового боя.",
            reply_to_message_id=message.get("message_id"), parse_mode=None,
        )
        return
    if not await _is_chat_admin_or_privileged(api, destination_chat_id, actor):
        await api.send_message(
            source_chat_id, "Тестовый бой доступен только администраторам чата.",
            reply_to_message_id=message.get("message_id"), parse_mode=None,
        )
        return

    attacker_id = actor.get("id")
    attacker = pets.get_pet(entry, attacker_id) if attacker_id is not None else None
    if attacker is None:
        await api.send_message(
            source_chat_id, "Для тестового боя сначала приручи своего питомца.",
            reply_to_message_id=message.get("message_id"), parse_mode=None,
        )
        return
    opponents = [
        row for row in pets.pet_leaderboard(entry)
        if str(row["user_id"]) != str(attacker_id)
    ]
    if not opponents:
        await api.send_message(
            source_chat_id, "Для тестового боя нужен хотя бы один чужой питомец.",
            reply_to_message_id=message.get("message_id"), parse_mode=None,
        )
        return

    defender_row = secrets.SystemRandom().choice(opponents)
    defender_id = defender_row["user_id"]
    defender = pets.get_pet(entry, defender_id)
    if defender is None:
        await api.send_message(
            source_chat_id, "Питомец исчез во время подготовки тестового боя. Попробуй ещё раз.",
            reply_to_message_id=message.get("message_id"), parse_mode=None,
        )
        return

    attacker_fighter = _pets_fighter(entry, attacker_id, attacker, vs=defender_id)
    defender_fighter = _pets_fighter(entry, defender_id, defender, vs=attacker_id)
    result = pets_combat.simulate(
        attacker_fighter, defender_fighter, seed=secrets.randbits(63),
    )
    fight_hp = {
        str(attacker_id): _pets_fight_hp(result, attacker_fighter, defender_fighter),
        str(defender_id): _pets_fight_hp(result, defender_fighter, attacker_fighter),
    }
    names = {
        str(attacker_id): attacker.get("name"),
        str(defender_id): defender.get("name"),
    }
    report = pets_ui.fight_report(result, str(attacker_id), names, None)
    caption = (
        "🧪 <b>Тестовый бой</b>\n"
        f"{html.escape(attacker.get('name') or 'Существо')} → "
        f"{html.escape(defender.get('name') or 'Существо')}\n\n"
        f"{report}\n\n"
        "🚫 Золото, опыт, дроп и количество боёв не изменены."
    )

    image_path = None
    log_path = None
    try:
        image_path = await _pets_render_result_image(
            api, result, entry, attacker_id, defender_id, attacker, defender, log,
            fight_hp=fight_hp,
        )
        log_path = _pets_render_log_image(
            result, attacker_id, defender_id, attacker, defender, log,
        )
        await _pets_send_fight_images(
            api, destination_chat_id, (image_path, log_path), caption,
        )
    except Exception:
        log(f"[pets] failed to send a test fight:\n{traceback.format_exc()}")
        try:
            await api.send_message(destination_chat_id, caption, parse_mode="HTML")
        except Exception:
            log(f"[pets] failed to send a test-fight fallback:\n{traceback.format_exc()}")
            return
    finally:
        for temporary in (image_path, log_path):
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    if source_chat.get("type") == "private" and destination_chat_id != source_chat_id:
        try:
            await api.send_message(
                source_chat_id, "🧪 Тестовый бой отправлен в основной чат.", parse_mode=None,
            )
        except Exception:
            log("[pets] could not confirm the test fight in DM")


async def _pets_run_fight(
    api: TelegramBotAPI, chat_id, message_id, entry: str, user_id, opponent_raw: str,
    xp: int, log, background_tasks: set | None = None,
    include_keyboard: bool = True, persistent_recipient_ids=None,
    enforce_arena_target_limit: bool = True,
    attacker_username: str | None = None, no_fights_to_user_dm: bool = False,
    arena_menu_chat_id=None, arena_menu_message_id=None,
) -> None:
    """One duel, start to finish: simulate, record, print.

    One banked fight is spent inside pets.record_fight, together with the payout, so a
    crash between "fought" and "paid" cannot exist -- there is one write, not two.
    """
    mine = pets.get_pet(entry, user_id)
    opponent_id = (opponent_raw or "").strip()
    theirs = pets.get_pet(entry, opponent_id) if opponent_id else None

    async def redraw_empty_fight_bank() -> None:
        """Keep a last-fight race private instead of leaking a refusal to the group."""
        if arena_menu_chat_id is not None:
            await _send_pets_view(
                api, arena_menu_chat_id, pets_ui.fight_view(entry, user_id, xp),
                message_id=arena_menu_message_id, log=log,
            )
        elif no_fights_to_user_dm:
            await _send_pets_view(
                api, user_id, pets_ui.fight_view(entry, user_id, xp), log=log,
            )
        else:
            await _send_pets_view(
                api, chat_id, pets_ui.fight_view(entry, user_id, xp),
                message_id=message_id, log=log,
            )

    if not mine or not theirs:
        # A card can also become stale when its owner untames their creature. Treat it
        # the same as a spent per-target card: redraw only the private arena menu.
        if arena_menu_chat_id is not None:
            replacement_id = pets.find_opponent(
                entry, user_id, exclude_ids={opponent_id} if opponent_id else None,
                attackable_only=True,
            )
            rendered = (
                pets_ui.opponent_view(entry, user_id, replacement_id, xp)
                if replacement_id is not None else pets_ui.fight_view(entry, user_id, xp)
            )
            await _send_pets_view(
                api, arena_menu_chat_id, rendered,
                message_id=arena_menu_message_id, log=log,
            )
            return
        # Unlike an arena tap, a public /duel has no private menu to redraw. Its stale
        # refusal is deliberately short-lived, including when the target came from the
        # force-reply path.
        if not enforce_arena_target_limit:
            sent = await api.send_message(
                chat_id, "Соперник больше недоступен для дуэли.",
                reply_to_message_id=message_id, parse_mode=None,
            )
            if sent and "message_id" in sent and background_tasks is not None:
                schedule_bot_delete(
                    api, chat_id, [sent["message_id"]], DUEL_TARGET_INVALID_DELETE_AFTER,
                    log, background_tasks, trigger_message_id=message_id,
                )
            return
        await _send_pets_view(
            api, chat_id, pets_ui.fight_view(entry, user_id, xp),
            message_id=message_id, log=log,
        )
        return
    if enforce_arena_target_limit and not pets.can_attack_in_arena(entry, user_id, opponent_id):
        # Cards can go stale between display and tap. Redraw privately with another
        # attackable card; never leak this routine arena refusal into the group where the
        # result would normally be announced.
        if arena_menu_chat_id is not None:
            replacement_id = pets.find_opponent(
                entry, user_id, exclude_ids={opponent_id}, attackable_only=True,
            )
            rendered = (
                pets_ui.opponent_view(entry, user_id, replacement_id, xp)
                if replacement_id is not None else pets_ui.fight_view(entry, user_id, xp)
            )
            await _send_pets_view(
                api, arena_menu_chat_id, rendered,
                message_id=arena_menu_message_id, log=log,
            )
        # The only normal caller here is the arena button. Do not fall back to `chat_id`:
        # it can be the public group selected for fight-result announcements.
        return
    if pets.fights_left(entry, user_id, pets.today()) <= 0:
        # The fight destination can already be the public result chat. Always redraw the
        # original DM arena menu (or send the duellist a DM) when the bank is empty.
        await redraw_empty_fight_bank()
        return

    # Both sides carry their OWN history with the other: farming somebody all morning
    # leaves you shaky against them even in the fight where they hit back.
    attacker_fighter = _pets_fighter(entry, user_id, mine, vs=opponent_id)
    defender_fighter = _pets_fighter(entry, opponent_id, theirs, vs=user_id)
    seed = secrets.randbits(63)
    result = pets_combat.simulate(attacker_fighter, defender_fighter, seed=seed)
    fight_hp = {
        str(user_id): _pets_fight_hp(result, attacker_fighter, defender_fighter),
        str(opponent_id): _pets_fight_hp(result, defender_fighter, attacker_fighter),
    }
    combat_snapshot = {
        "seed": seed,
        "fighters": {
            str(user_id): _pets_fighter_snapshot(attacker_fighter),
            str(opponent_id): _pets_fighter_snapshot(defender_fighter),
        },
    }
    try:
        reward = pets.record_fight(
            entry, user_id, opponent_id, result, pets.today(), attacker_xp=xp,
            combat_snapshot=combat_snapshot,
        )
    except ValueError:
        # record_fight is the authority on spending the bank, and a stale final tap
        # stays entirely in the attacker's private UI.
        await redraw_empty_fight_bank()
        return
    report = pets_ui.fight_report(
        result, str(user_id),
        {str(user_id): mine.get("name"), str(opponent_id): theirs.get("name")},
        reward,
    )
    attacker_username = (attacker_username or mine.get("owner_username") or "").lstrip("@")
    attacker_label = f"@{attacker_username}" if attacker_username else mine.get("owner_name") or "соперник"
    defender_reward = {
        "fight_id": reward.get("fight_id"),
        "draw": reward.get("draw", False),
        "gold": reward.get("opponent_gold", 0),
        "loss_gold": reward.get("opponent_loss_gold", 0),
        "transfer_gold": reward.get("opponent_transfer_gold", 0),
        "loss_rubies": reward.get("opponent_loss_rubies", 0),
        "transfer_rubies": reward.get("opponent_transfer_rubies", 0),
        "consolation_gold": 0,
        "xp": reward.get("opponent_xp", reward.get("xp", 0) if reward.get("draw") else 0),
        "levels_gained": reward.get("opponent_levels_gained", 0),
        "level": reward.get("opponent_level", pets.get_pet(entry, opponent_id).get("level", 1)),
        "dropped_item": reward.get("opponent_dropped_item"),
        "auto_equipped": reward.get("opponent_auto_equipped", False),
    }
    defender_report = (
        f"<b>Вас атаковал {html.escape(attacker_label)}</b>\n\n"
        + pets_ui.fight_report(
            result, str(opponent_id),
            {str(user_id): mine.get("name"), str(opponent_id): theirs.get("name")},
            defender_reward,
        )
    )
    image_path = None
    try:
        image_path = await _pets_render_result_image(
            api, result, entry, user_id, opponent_id, mine, theirs, log, fight_hp=fight_hp,
        )
    except Exception:
        log(f"[pets] failed to render a fight result:\n{traceback.format_exc()}")
    log_path = _pets_render_log_image(result, user_id, opponent_id, mine, theirs, log)

    async def deliver_result(recipient_id, text: str, keyboard=None) -> None:
        """Combat logs, including drops, are private to the two participants."""
        if not pets.fight_result_notifications_enabled(entry, recipient_id):
            return
        try:
            await _pets_send_fight_images(
                api, recipient_id, (image_path, log_path), text,
                reply_markup=keyboard, disable_notification=True,
            )
        except Exception:
            # A bot cannot message a member who has not started it; this must never turn
            # into a public fallback that leaks combat or a reward to the group.
            log(f"[pets] could not deliver private fight result to {recipient_id}")

    try:
        await deliver_result(
            user_id, report, pets_ui.fight_report_keyboard(user_id) if include_keyboard else None,
        )
        # Keyed by str: opponent_id arrives as text while callers can pass integer ids.
        # This preserves one receipt per person, never a second attacker copy.
        by_id: dict[str, int | str] = {}
        for rid in (*(persistent_recipient_ids or ()), opponent_id):
            by_id.setdefault(str(rid), int(rid) if str(rid).lstrip("-").isdigit() else rid)
        for recipient_id in by_id.values():
            if str(recipient_id) == str(user_id):
                continue
            try:
                await deliver_result(
                    recipient_id,
                    defender_report if str(recipient_id) == str(opponent_id) else report,
                )
            except Exception:
                log(f"[pets] could not deliver the duel receipt to {recipient_id}")
    finally:
        for temporary in (image_path, log_path):
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


def _pets_fighter_snapshot(fighter: "pets_combat.Fighter") -> dict:
    # Defined in pets_combat next to the Fighter it records and the simulate() that reads
    # it back, so the writer here and the replay in pets_web cannot drift apart.
    return pets_combat.snapshot(fighter)


def _pets_fight_hp(
    result: "pets_combat.FightResult",
    fighter: "pets_combat.Fighter",
    opponent: "pets_combat.Fighter",
) -> dict[str, int]:
    """Recover one fighter's final HP from the immutable combat transcript.

    The annotations are strings on purpose, here and on _pets_fighter_snapshot: a bare
    annotation is evaluated when the `def` runs, which is while this file is imported,
    so a game module that failed to import (pets_combat is None) used to take the whole
    chat bot down with it instead of only the game.
    """
    maximum = round(pets_combat.derive(fighter, opponent)["max_hp"])
    remaining = maximum
    for round_result in result.rounds:
        remaining = (
            round_result.attacker_hp
            if round_result.attacker == fighter.key
            else round_result.defender_hp
        )
    return {"remaining_hp": max(0, round(remaining)), "max_hp": maximum}


async def _pets_download_media(api, file_id, log) -> bytes | None:
    """Fetch a pet's picture from Telegram. Used by the fight-result renderer and by the
    Mini App's portrait route, so the failure it logs says WHICH picture and WHY -- it used
    to blame "fight-result media" for both, which made a portrait that never loaded look
    like a rendering problem."""
    if not file_id:
        return None
    if not hasattr(api, "download_file"):
        log("[pets] no Bot API client to download media with")
        return None
    try:
        return await api.download_file(file_id)
    except Exception as e:
        log(f"[pets] could not download media {str(file_id)[:16]}…: {e}")
        return None


async def _pets_upload_photo(api, user_id, data: bytes, log=print) -> str | None:
    """Push a picture the Mini App produced to Telegram and report the file_id it minted.

    Telegram assigns a file_id only to a photo it has actually delivered, so the picture
    has to be SENT somewhere -- the owner's own DM, which is both the least intrusive
    destination and a useful receipt ("this is what your creature looks like now").

    Written to a temporary file because send_photo_file takes a path: the Bot API wants
    multipart form data, and the bytes came off an HTTP request rather than off disk.
    """
    if not hasattr(api, "send_photo_file"):
        return None
    handle, temporary = tempfile.mkstemp(suffix=".jpg", prefix="pet-portrait-")
    path = Path(temporary)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        message = await api.send_photo_file(
            user_id, path, caption="Новое фото существа.", disable_notification=True,
        )
        sizes = (message or {}).get("photo") or []
        return sizes[-1]["file_id"] if sizes else None
    except Exception:
        log(f"[pets] could not upload a portrait:\n{traceback.format_exc()}")
        return None
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


async def _pets_owner_avatar(api, user_id, log) -> bytes | None:
    if not hasattr(api, "get_user_profile_photo"):
        return None
    try:
        file_id = await api.get_user_profile_photo(user_id)
    except Exception:
        log("[pets] could not fetch owner avatar")
        return None
    return await _pets_download_media(api, file_id, log)


async def _pets_render_result_image(
    api, result, entry: str, attacker_id, defender_id, attacker: dict, defender: dict, log,
    *, fight_hp: dict[str, dict[str, int]] | None = None,
):
    attacker_stats = pets.effective_stats(entry, attacker_id)
    defender_stats = pets.effective_stats(entry, defender_id)
    pet_a, pet_b, avatar_a, avatar_b = await asyncio.gather(
        _pets_download_media(api, attacker.get("photo_file_id"), log),
        _pets_download_media(api, defender.get("photo_file_id"), log),
        _pets_owner_avatar(api, attacker_id, log),
        _pets_owner_avatar(api, defender_id, log),
    )
    path = pets_image.temporary_result_path()
    try:
        return pets_image.render_fight_result(path, result, {
            "id": str(attacker_id),
            "pet_name": attacker.get("name"),
            "owner_name": attacker.get("owner_name"),
            "stats": attacker_stats,
            "power": pets.power_rating(entry, attacker_id),
            "pet_photo": pet_a,
            "owner_avatar": avatar_a,
            "weapon": _pets_image_item(attacker, "weapon"),
            "amulet": _pets_image_item(attacker, "amulet"),
            "shield": _pets_image_item(attacker, "shield"),
            **((fight_hp or {}).get(str(attacker_id), {})),
        }, {
            "id": str(defender_id),
            "pet_name": defender.get("name"),
            "owner_name": defender.get("owner_name"),
            "stats": defender_stats,
            "power": pets.power_rating(entry, defender_id),
            "pet_photo": pet_b,
            "owner_avatar": avatar_b,
            "weapon": _pets_image_item(defender, "weapon"),
            "amulet": _pets_image_item(defender, "amulet"),
            "shield": _pets_image_item(defender, "shield"),
            **((fight_hp or {}).get(str(defender_id), {})),
        })
    except Exception:
        path.unlink(missing_ok=True)
        raise


def _pets_render_log_image(result, attacker_id, defender_id, attacker: dict, defender: dict, log):
    """Render the round-by-round board, or None when it cannot be drawn.

    Deliberately separate from the result board and never fatal: the transcript is a
    companion picture, so losing it must still leave the result itself deliverable.
    It needs no Telegram media, only the two names, so there is nothing to download.
    """
    path = pets_image.temporary_log_path()
    try:
        return pets_image.render_fight_log(
            path, result,
            {"id": str(attacker_id), "pet_name": attacker.get("name")},
            {"id": str(defender_id), "pet_name": defender.get("name")},
        )
    except Exception:
        path.unlink(missing_ok=True)
        log(f"[pets] failed to render a fight log:\n{traceback.format_exc()}")
        return None


async def _delete_quietly(api, chat_id, message_id) -> None:
    """Remove a screen we are about to re-send lower down. Never fatal: an undeletable
    message (too old, already gone) costs a duplicate menu, not the action behind it."""
    if message_id is None:
        return
    try:
        await api.delete_message(chat_id, message_id)
    except Exception:
        pass


async def _send_dungeon_boss_log(api, chat_id, entry, user_id, receipt, log) -> bool:
    """DM the round-by-round transcript of a boss fight. True when something was sent.

    Addressed to the PLAYER, not to `chat_id`: the pet menu can be driven from a group,
    and a combat log belongs in the same private chat the arena delivers its own to.

    Only a FINISHED boss fight. A reincarnating boss's first death comes back with
    `reincarnated` set and the fight is not over yet, so a transcript there would tell
    half the story and then tell it again.
    """
    receipt = receipt or {}
    encounter = receipt.get("encounter") or {}
    result = receipt.get("result")
    if not encounter.get("boss") or result is None or receipt.get("reincarnated"):
        return False
    mine = pets.get_pet(entry, user_id) or {}
    enemy_name = str(encounter.get("name") or "Босс")
    enemy = receipt.get("enemy")
    enemy_key = str(getattr(enemy, "key", None) or enemy_name)
    caption = f"👑 <b>{html.escape(enemy_name)}</b>\n\n" + pets_ui.fight_report(
        result, str(user_id), {str(user_id): mine.get("name"), enemy_key: enemy_name},
        None,
    )
    # Every step below is best-effort in its own right, and each failure is logged with
    # its traceback rather than swallowed: this shipped once already as a silent no-op,
    # and "the log never arrives" with nothing in the log to say why is unfixable.
    try:
        path = _pets_render_log_image(
            result, user_id, enemy_key, mine, {"name": enemy_name}, log,
        )
    except Exception:
        log(f"[pets] boss log could not be drawn:\n{traceback.format_exc()}")
        path = None
    if path is not None:
        try:
            await _pets_send_fight_images(
                api, user_id, (path,), caption, disable_notification=True,
            )
            return True
        except Exception:
            log(f"[pets] boss log picture failed to send:\n{traceback.format_exc()}")
    # The words on their own. A bot that cannot upload a file can usually still write.
    try:
        await api.send_message(
            user_id, caption, parse_mode="HTML", disable_notification=True,
        )
        return True
    except Exception:
        # A bot cannot message somebody who has never opened it. The floor still redraws.
        log(f"[pets] could not deliver a dungeon boss log to {user_id}:\n"
            f"{traceback.format_exc()}")
        return False


async def _pets_send_fight_images(
    api, chat_id, paths, caption: str, *, reply_markup=None, disable_notification=False,
):
    """Post the result board and its battle log as one album.

    sendMediaGroup carries no reply_markup, so when buttons are needed they follow in
    their own small message -- losing the "another fight" button would break the loop
    the arena runs on.
    """
    paths = [path for path in paths if path is not None]
    if len(paths) > 1 and hasattr(api, "send_media_group_files"):
        await api.send_media_group_files(
            chat_id, paths, caption=caption, parse_mode="HTML",
            disable_notification=disable_notification,
        )
        if reply_markup:
            # Matches the album's own silence: the arena never pings for a fight result.
            await api.send_message(
                chat_id, "Что дальше?", reply_markup=reply_markup, parse_mode="HTML",
                disable_notification=disable_notification,
            )
        return
    if paths:
        await api.send_photo_file(
            chat_id, paths[0], caption=caption, reply_markup=reply_markup,
            parse_mode="HTML", disable_notification=disable_notification,
        )
        return
    await api.send_message(chat_id, caption, reply_markup=reply_markup, parse_mode="HTML")


async def handle_pets_rename_command(
    api: TelegramBotAPI,
    telethon_client,
    tz,
    message: dict,
    entry: str,
    command_text: str,
    log=print,
) -> None:
    """"/переименовать <имя>" -- the typed spelling of the pet menu's rename button.

    Shares pets.rename with the button, so the name rules (length, duplicates, the angle
    brackets that would break the HTML the card is sent with) are enforced in exactly one
    place no matter which way somebody asks.
    """
    # Nothing below this line exists without the game modules.
    if await _decline_game_command(api, message, log=log):
        return
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    argument = ""
    for spelling in PETS_RENAME_COMMANDS:
        if command_text.lower().startswith(spelling):
            argument = command_text[len(spelling):].strip()
            break

    async def reply(text: str) -> None:
        try:
            await api.send_message(
                chat_id, text, reply_to_message_id=message["message_id"], parse_mode=None,
            )
        except Exception:
            log(f"[pets] failed to answer a rename:\n{traceback.format_exc()}")

    if not argument:
        await reply("Формат: /переименовать <новое имя>")
        return
    user, _ = await _pets_context(telethon_client, entry, tz, actor, log=log)
    if user is None:
        await reply("Ты ещё не отслеживаешься -- напиши что-нибудь в чат и попробуй снова.")
        return
    _, note = pets.rename(entry, user.user_id, argument)
    await reply(note)


async def maybe_handle_pets_flow_message(
    api: TelegramBotAPI,
    telethon_client,
    tz,
    message: dict,
    pets_flows: dict,
    bot_username: str | None = None,
    background_tasks: set | None = None,
    known_chat_ids: dict[str, int] | None = None,
    log=print,
) -> bool:
    """The photo or the name a pet flow is waiting for. True when this message was one.

    Matched on the force-reply it answers, exactly as the cabinet and button-builder flows
    are, so two people naming creatures in their own DMs at the same time cannot collide.
    """
    # A flow message is free text: without the game there is no flow to match it to,
    # and False sends it on to the ordinary command router rather than swallowing it.
    if not game_available():
        return False
    chat_id = message["chat"]["id"]
    actor = message.get("from") or {}
    duel_pair = next(
        (
            (flow_id, flow)
            for flow_id, flow in pets_flows.items()
            if flow.get("awaiting") == "duel_target"
            and flow.get("chat_id") == chat_id
            and flow.get("user_id") == actor.get("id")
            and time.monotonic() - flow["created_at"] <= DUEL_TARGET_FLOW_TTL_SECONDS
        ),
        None,
    )
    if duel_pair is not None:
        flow_id, flow = duel_pair
        pets_flows.pop(flow_id, None)
        group_chat = message["chat"].get("type") != "private"
        target = (message.get("text") or "").strip()
        cleanup_ids = [
            flow.get("command_message_id"), flow.get("prompt_message_id"), message.get("message_id"),
        ]
        cleanup_ids = [message_id for message_id in cleanup_ids if message_id is not None]
        if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", target):
            sent = await api.send_message(
                chat_id, "Пользователь не найден.",
                reply_to_message_id=message["message_id"], parse_mode=None,
            )
            if sent and "message_id" in sent:
                cleanup_ids.append(sent["message_id"])
            if group_chat:
                schedule_bot_delete(
                    api, chat_id, cleanup_ids, DUEL_TARGET_INVALID_DELETE_AFTER, log,
                    background_tasks if background_tasks is not None else set(),
                )
            return True

        if group_chat:
            for message_id in cleanup_ids:
                await api.delete_message(chat_id, message_id)
        await handle_duel_command(
            api, telethon_client, tz, message, flow["entry"], f"/duel {target}",
            bot_username, background_tasks if background_tasks is not None else set(),
            pets_flows=pets_flows, log=log, target_from_followup=True,
        )
        return True

    replied_message_id = (message.get("reply_to_message") or {}).get("message_id")
    pair = next(
        (
            (flow_id, flow)
            for flow_id, flow in pets_flows.items()
            if flow.get("chat_id") == chat_id
            and flow.get("user_id") == actor.get("id")
            and flow.get("prompt_message_id") == replied_message_id
            and time.monotonic() - flow["created_at"] <= PETS_FLOW_TTL_SECONDS
        ),
        None,
    )
    if pair is None:
        return False
    flow_id, flow = pair
    entry = flow["entry"]
    raw = (message.get("text") or message.get("caption") or "").strip()
    if raw.lower() in ("/cancel", "отмена"):
        pets_flows.pop(flow_id, None)
        await api.send_message(chat_id, "Отменил.", parse_mode=None)
        return True

    user, xp = await _pets_context(telethon_client, entry, tz, actor, log=log)
    if user is None:
        pets_flows.pop(flow_id, None)
        return True

    awaiting = flow.get("awaiting")
    try:
        if awaiting == "quest_reject_reason":
            if not raw:
                await api.send_message(
                    chat_id, "Напиши причину отклонения или «отмена».", parse_mode=None,
                )
                return True
            # A force-reply may outlive a demotion. Recheck at the only point that
            # changes the submission, just like the web moderation endpoint does.
            mod_chat_id = await _resolve_chat_id(
                telethon_client, entry, known_chat_ids or {}, log=log,
            )
            can_review = bool(mod_chat_id) and await _can_manage_chat(
                api, mod_chat_id, actor, entry,
            )
            can_review = can_review or quests.is_moderator(
                entry, actor.get("id"), actor.get("username"),
            )
            if not can_review:
                pets_flows.pop(flow_id, None)
                await api.send_message(
                    chat_id, "Проверять квесты могут только модераторы.", parse_mode=None,
                )
                return True
            submission_id = str(flow.get("submission_id") or "")
            row = next((item for item in quests.pending(entry) if item.get("id") == submission_id), None)
            pets_flows.pop(flow_id, None)
            if row is None:
                await _send_pets_view(
                    api, chat_id, pets_ui.quest_review_view(entry, user.user_id), log=log,
                )
                return True
            ok, note, _receipt = quests.review(
                entry, submission_id, user.user_id, False,
                reviewer_name=_display_name(actor), note=raw,
            )
            if ok:
                try:
                    await api.send_message(
                        row["user_id"],
                        "🎯 Вам прислали обратную связь по квесту "
                        f"«{row.get('title') or row.get('code')}»:\n\n{raw}",
                        parse_mode=None,
                    )
                except Exception:
                    log(f"[pets] failed to send quest feedback:\n{traceback.format_exc()}")
                await mark_quest_submission_reviewed(
                    api, entry, row, False, _display_name(actor), log=log,
                )
            await _send_pets_view(
                api, chat_id,
                pets_ui.quest_review_view(entry, user.user_id) if ok
                else pets_ui.notice_view(user.user_id, note),
                log=log,
            )
            return True
        if awaiting == "quest_mod_target":
            if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", raw):
                await api.send_message(
                    chat_id, "Нужен @username. Или напиши «отмена».", parse_mode=None,
                )
                return True
            # Re-checked at the moment of the WRITE, not when the prompt was sent: a
            # force-reply survives for as long as the person takes to type, and this is
            # the step that actually grants the permission.
            mod_chat_id = await _resolve_chat_id(
                telethon_client, entry, known_chat_ids or {}, log=log,
            )
            if mod_chat_id is None or not await _can_manage_chat(
                api, mod_chat_id, actor, entry
            ):
                pets_flows.pop(flow_id, None)
                await api.send_message(
                    chat_id, "Это может только администратор чата.", parse_mode=None,
                )
                return True
            try:
                target, _, _, _, _ = await stats.resolve_stat_target(
                    telethon_client, entry, entry, raw,
                    actor.get("username"), _display_name(actor), tz, log=log,
                )
            except Exception:
                target = None
                log(f"[pets] failed to resolve quest moderator:\n{traceback.format_exc()}")
            pets_flows.pop(flow_id, None)
            if target is None:
                await api.send_message(
                    chat_id, "Не нашёл такого участника в статистике чата.", parse_mode=None,
                )
                return True
            _ok, note = quests.add_moderator(
                entry, target.user_id, target.username, target.display_name,
                actor.get("id"), _display_name(actor),
            )
            log(f"[pets] quest moderator added by {actor.get('id')}: {target.user_id} -- {note}")
            await _send_pets_view(
                api, chat_id,
                (html.escape(note) + "\n\n"
                 + pets_ui.quest_mods_view(entry, actor.get("id"), True)[0],
                 pets_ui.quest_mods_view(entry, actor.get("id"), True)[1]),
                log=log,
            )
            return True
        if awaiting == "gift_target":
            if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", raw):
                await api.send_message(chat_id, "Нужен @username получателя.", parse_mode=None)
                return True
            try:
                target, _, _, _, _ = await stats.resolve_stat_target(
                    telethon_client, entry, entry, raw,
                    actor.get("username"), _display_name(actor), tz, log=log,
                )
            except Exception:
                target = None
                log(f"[pets] failed to resolve gift recipient:\n{traceback.format_exc()}")
            pets_flows.pop(flow_id, None)
            if target is None:
                await api.send_message(chat_id, "Получатель не найден.", parse_mode=None)
                return True
            ok, note = pets.gift_item(
                entry, user.user_id, target.user_id, flow.get("item_code"),
                flow.get("confirmation_token"),
            )
            await _send_pets_view(
                api, chat_id,
                pets_ui.bag_view(entry, user.user_id, xp) if ok
                else pets_ui.notice_view(user.user_id, note),
                log=log,
            )
            if ok:
                await api.send_message(chat_id, note, parse_mode=None)
                item = C.find_item(flow.get("item_code"))
                giver_name = f"@{actor.get('username')}" if actor.get("username") else _display_name(actor)
                try:
                    await api.send_message(
                        target.user_id,
                        f"🎁 {giver_name} подарил(а) тебе «{item.name if item else flow.get('item_code')}».",
                        parse_mode=None,
                    )
                except Exception:
                    # Telegram may not allow a DM until the recipient starts the bot;
                    # the completed, atomic transfer must never be rolled back for it.
                    log(f"[pets] failed to notify gift recipient:\n{traceback.format_exc()}")
            return True
        if awaiting == "support_amount":
            amount = _parse_support_amount(raw)
            if amount is None:
                await api.send_message(
                    chat_id,
                    "Нужно число — сколько долларов. Например: 5\n"
                    "Или просто закройте это сообщение, если передумали.",
                    parse_mode=None,
                )
                return True
            pets_flows.pop(flow_id, None)
            pledge = donations.record_pledge(
                entry, user.user_id, amount,
                name=_display_name(actor), username=actor.get("username") or "",
            )
            await api.send_message(chat_id, donations.THANKS, parse_mode=None)
            await _send_pets_view(
                api, chat_id, pets_ui.support_view(entry, user.user_id), log=log,
            )
            # The pledge is already saved, so a failed DM loses nothing: it is stored for
            # the owner to read either way (donations.pledges).
            await _notify_support_owner(api, telethon_client, pledge, known_chat_ids, log=log)
            return True

        if awaiting in ("photo_tame", "photo_photo"):
            photos = message.get("photo") or []
            if not photos:
                await api.send_message(
                    chat_id, "Нужна именно картинка. Пришли фото ещё раз, ответом на тот же вопрос.",
                    parse_mode=None,
                )
                return True
            # The largest size Telegram offers. Only the file_id is stored -- the picture
            # itself stays on Telegram's servers, so a creature costs this bot no disk.
            file_id = photos[-1]["file_id"]
            if awaiting == "photo_photo":
                pets_flows.pop(flow_id, None)
                ok, note = pets.set_photo(entry, user.user_id, file_id)
                await _send_pets_view(
                    api, chat_id, pets_ui.notice_view(user.user_id, note), log=log
                )
                return True
            flow["photo_file_id"] = file_id
            flow["awaiting"] = "name_tame"
            prompt = await api.send_message(
                chat_id, "Отлично. Теперь ответь на это сообщение именем существа.",
                reply_markup={"force_reply": True, "selective": True}, parse_mode=None,
            )
            flow["prompt_message_id"] = prompt.get("message_id") if prompt else None
            return True

        if awaiting in ("name", "name_tame"):
            if not raw:
                await api.send_message(chat_id, "Пустое имя не подойдёт.", parse_mode=None)
                return True
            pets_flows.pop(flow_id, None)
            if awaiting == "name":
                ok, note = pets.rename(entry, user.user_id, raw)
            else:
                ok, note = pets.tame(
                    entry, user.user_id, xp, raw,
                    flow.get("photo_file_id"), _display_name(actor), flow.get("owner_username"),
                )
            await _send_pets_view(
                api, chat_id,
                pets_ui.main_view(entry, user.user_id, xp) if ok
                else pets_ui.notice_view(user.user_id, note),
                log=log,
            )
            if ok:
                await api.send_message(chat_id, note, parse_mode=None)
            return True
    except Exception:
        log(f"[pets] flow step '{awaiting}' failed:\n{traceback.format_exc()}")
        pets_flows.pop(flow_id, None)
        await api.send_message(
            chat_id, "Не получилось. Начни заново: /arena", parse_mode=None,
        )
        return True
    return False


# ------------------------------------------------------------------------- /banuser
#
# The owner's ban. "/banuser @username" -- or a name ("/banuser Courtney Hernandez", for
# the accounts that have no @username at all, which is most spam accounts), or in reply to
# somebody's message (in the DM: in reply to a message forwarded from them), or with a
# numeric id -- removes that person from the main chat (from the group itself when typed
# there) and keeps them out. The bot first shows WHO it found and asks once: a stale or
# mistyped @username banning the wrong person cannot be undone by unbanning, since the
# unbanned person is not put back into the chat. A name that fits several people lists
# them as buttons to pick from. Once the ban lands the chat is told, in one line.
#
# Typed in the group in reply to the person's own message it does not ask: the reply
# points at exactly one account, so nothing can be mistyped. It bans, deletes the
# command and tells the chat.
#
# "/unbanuser" lifts a ban without asking; a name is looked up among the banned.
#
# The owner and the chat's administrators only (_may_ban). Anybody else typing /banuser
# in a group gets a fake ban as a joke (BAN_JOKES); nobody is banned. In the DM they are
# told it is for administrators.


def _is_ban_owner(user: dict | None) -> bool:
    return str((user or {}).get("username") or "").lstrip("@").lower() in BAN_USERNAMES


BAN_REFUSAL = "Эта команда только для администраторов чата."


async def _may_ban(api: TelegramBotAPI, telethon_client, actor: dict, chat: dict,
                   home_chat_ref: str | None, known_chat_ids: dict, log=print) -> bool:
    """Who may /banuser, /unbanuser, /mutebot and /unmutebot: the owner, or an
    administrator of the chat it would act on -- the group it is typed in, or from the DM
    the main chat. The owner first: a string compare, where the rest asks Telegram."""
    if _is_ban_owner(actor):
        return True
    if not actor.get("id"):
        return False
    if chat.get("type") == "private":
        chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref else None
        )
    else:
        chat_id = chat.get("id")
    return chat_id is not None and await _is_chat_admin(api, chat_id, actor["id"])


def _ban_callback_data(action: str, chat_id, user_id) -> str:
    return f"{BAN_CALLBACK_PREFIX}:{action}:{chat_id}:{user_id}"


def _parse_ban_callback(data: str) -> tuple[str, int, int] | None:
    parts = (data or "").split(":")
    if len(parts) != 4 or parts[0] != BAN_CALLBACK_PREFIX or parts[1] not in ("ban", "no", "pick"):
        return None
    try:
        return parts[1], int(parts[2]), int(parts[3])
    except ValueError:
        return None


def _ban_name_key(text: str | None) -> str:
    """A name as compared: case and runs of spaces ignored."""
    return " ".join(str(text or "").casefold().split())


def _ban_label(name: str | None, username: str | None, user_id) -> str:
    """person_label, plus the id when there is no @username: two accounts both called
    "Courtney Hernandez" are told apart only by it."""
    label = bot_users.person_label(name, username, user_id)
    if not username and (name or "").strip():
        label = f"{label} (id {user_id})"
    return label


def _forwarded_sender(message: dict) -> tuple[dict | None, str]:
    """Who a forwarded message came from: (their user, "") when Telegram says, or
    (None, "their name") when their privacy settings hide the account and leave only the
    name. (None, "") for a message that is not a forward from a person."""
    origin = message.get("forward_origin") or {}
    if origin.get("type") == "user" and (origin.get("sender_user") or {}).get("id") is not None:
        return origin["sender_user"], ""
    if origin.get("type") == "hidden_user":
        return None, str(origin.get("sender_user_name") or "").strip()
    legacy = message.get("forward_from") or {}
    if legacy.get("id") is not None:
        return legacy, ""
    return None, str(message.get("forward_sender_name") or "").strip()


async def _find_by_username(telethon_client, entry: str | None, username: str, log=print) -> dict | None:
    """{"id", "name", "username"} of whoever has @username, or None.

    Telegram itself first (the userbot), since a username can move to another account and
    only Telegram knows who holds it NOW; then the people who started the bot; then the
    chat's stats, read in a thread (every recorded day). Exact usernames only: a near
    match is how the wrong person gets banned."""
    wanted = username.lstrip("@").lower()
    if telethon_client is not None:
        try:
            entity = await telethon_client.get_entity(username)
            if getattr(entity, "id", None) is not None and hasattr(entity, "first_name"):
                return {
                    "id": int(entity.id),
                    "name": " ".join(p for p in (entity.first_name, getattr(entity, "last_name", None)) if p),
                    "username": getattr(entity, "username", None) or wanted,
                }
        except Exception as e:  # noqa: BLE001 -- the other sources may still know them
            log(f"[ban] Telegram did not resolve @{wanted}: {e}")
    try:
        for person in await asyncio.to_thread(bot_users.registry().people):
            if person.username and person.username.lstrip("@").lower() == wanted and person.user_id.isdigit():
                return {"id": int(person.user_id), "name": person.name, "username": person.username}
    except Exception as e:  # noqa: BLE001
        log(f"[ban] could not read who started the bot: {e}")
    if entry:
        try:
            users = await asyncio.to_thread(stats.aggregate_all_time, entry)
        except Exception as e:  # noqa: BLE001
            log(f"[ban] could not read the chat's stats: {e}")
            users = {}
        for user in users.values():
            user_id = str(getattr(user, "user_id", "") or "")
            if user.username and user.username.lower() == wanted and user_id.isdigit():
                return {"id": int(user_id), "name": user.display_name, "username": user.username}
    return None


async def _search_chat_members(telethon_client, chat_ref, query: str, banned: bool = False) -> list[dict]:
    """The chat's members -- or, with banned, the people banned from it -- whose first
    name, last name or @username Telegram matches to `query` (the userbot's member search:
    Bot API has none). Bots and deleted accounts left out."""
    chat = await resolve_chat(telethon_client, str(chat_ref))
    if banned:
        from telethon.tl.types import ChannelParticipantsKicked
        members = telethon_client.iter_participants(
            chat, filter=ChannelParticipantsKicked(q=query), limit=BAN_PICK_LIMIT,
        )
    else:
        members = telethon_client.iter_participants(chat, search=query, limit=BAN_PICK_LIMIT)
    found = []
    async for member in members:
        if getattr(member, "bot", False) or getattr(member, "deleted", False):
            continue
        found.append({
            "id": int(member.id),
            "name": " ".join(p for p in (getattr(member, "first_name", None), getattr(member, "last_name", None)) if p),
            "username": getattr(member, "username", None),
        })
    return found


async def _find_by_name(telethon_client, chat_ref, entry: str | None, query: str, banned: bool = False,
                        log=print) -> list[dict]:
    """Everybody a name could mean, most likely first, at most BAN_PICK_LIMIT:
    the chat's members as Telegram has them now (the userbot's search -- the only source
    that knows an account which never wrote a word in the chat, as spam accounts mostly
    don't; with banned, the chat's banned list instead, for /unbanuser); then the people
    who started the bot; then, only if neither knew anyone, the chat's stats (every
    recorded day, read in a thread). Names match as text contained in the name, case
    ignored; the owner picks among them, so a loose match costs one tap and never a ban."""
    wanted = _ban_name_key(query)
    found: dict[int, dict] = {}

    def add(user_id, name, username) -> None:
        if len(found) < BAN_PICK_LIMIT and user_id not in found:
            found[user_id] = {"id": user_id, "name": name or "", "username": username or None}

    if not wanted:
        return []
    if telethon_client is not None and chat_ref:
        try:
            members = await asyncio.wait_for(
                _search_chat_members(telethon_client, chat_ref, query.strip(), banned=banned),
                timeout=CHAT_RESOLVE_TIMEOUT_SECONDS,
            )
        except Exception as e:  # noqa: BLE001 -- the other sources may still know them
            log(f"[ban] member search for {query!r} failed: {e!r}")
            members = []
        for member in members:
            add(member["id"], member["name"], member["username"])
    try:
        for person in await asyncio.to_thread(bot_users.registry().people):
            if person.user_id.isdigit() and wanted in _ban_name_key(person.name):
                add(int(person.user_id), person.name, person.username)
    except Exception as e:  # noqa: BLE001
        log(f"[ban] could not read who started the bot: {e}")
    if entry and not found:
        try:
            users = await asyncio.to_thread(stats.aggregate_all_time, entry)
        except Exception as e:  # noqa: BLE001
            log(f"[ban] could not read the chat's stats: {e}")
            users = {}
        for user in users.values():
            user_id = str(getattr(user, "user_id", "") or "")
            if user_id.isdigit() and wanted in _ban_name_key(user.display_name):
                add(int(user_id), user.display_name, user.username)
    return list(found.values())


async def _ban_question(api: TelegramBotAPI, chat_id, target: dict, where: str, asked: str = "",
                        log=print) -> tuple[str, dict | None]:
    """The text that asks "ban this person?" and its two buttons -- or, for an
    administrator or somebody already banned, the line that says so and no buttons.
    The member as Telegram sees them right now: the current name and @username, and
    whether they can be banned at all."""
    member = {}
    try:
        member = await api.get_chat_member(chat_id, target["id"])
    except Exception as e:  # noqa: BLE001 -- never in the chat is still bannable
        log(f"[ban] getChatMember for {target['id']} failed: {e}")
    user = member.get("user") or {}
    label = _ban_label(
        bot_users.display_name(user) or target.get("name"), user.get("username") or target.get("username"),
        target["id"],
    )
    status = member.get("status")
    if status in ("creator", "administrator"):
        return f"{label} -- администратор чата: администратора бот забанить не может.", None
    if status == "kicked":
        return f"{label}: уже в бане {where}.", None
    note = ""
    if asked and user.get("username") and user["username"].lower() != asked:
        note = f"\n⚠️ Сейчас у этого человека ник @{user['username']}, не @{asked}."
    if status in ("left", None) and not note:
        note = "\nСейчас не в чате -- бан не даст вернуться."
    return (
        f"Забанить {label} {where}? Сообщения останутся.{note}",
        {"inline_keyboard": [[
            {"text": "🚫 Да, забанить", "callback_data": _ban_callback_data("ban", chat_id, target["id"])},
            {"text": "Отмена", "callback_data": _ban_callback_data("no", chat_id, target["id"])},
        ]]},
    )


def _ban_pick_keyboard(chat_id, people: list[dict]) -> dict:
    """One button per person a name could mean, then "Отмена"."""
    rows = []
    for person in people:
        name = (person.get("name") or "").strip()
        if len(name) > 40:
            name = name[:39] + "…"
        handle = f"@{person['username'].lstrip('@')}" if person.get("username") else "без ника"
        text = f"{name} · {handle}" if name else handle
        if not person.get("username"):
            text += f" · id {person['id']}"
        rows.append([{"text": text, "callback_data": _ban_callback_data("pick", chat_id, person["id"])}])
    rows.append([{"text": "Отмена", "callback_data": _ban_callback_data("no", chat_id, 0)}])
    return {"inline_keyboard": rows}


async def _joke_ban(api: TelegramBotAPI, message: dict, command_text: str, log=print) -> None:
    """/banuser in a group from anybody but the owner: a fake ban, as a joke (BAN_JOKES).
    Nobody is banned and nothing is looked up -- the target is whoever they replied to, or
    the words they typed, as typed. With no target at all, or within
    BAN_JOKE_COOLDOWN_SECONDS of their last joke in this chat, silence."""
    chat_id = (message.get("chat") or {}).get("id")
    actor = message.get("from") or {}
    replied = (message.get("reply_to_message") or {}).get("from") or {}
    parts = command_text.split(maxsplit=1)
    target = " ".join(parts[1].split()) if len(parts) > 1 else ""
    if not target and replied.get("id") is not None:
        target = bot_users.display_name(replied) or (f"@{replied['username']}" if replied.get("username") else "")
    if not target:
        return
    if len(target) > 64:
        target = target[:63] + "…"
    now = time.monotonic()
    for key, when in list(_ban_joke_times.items()):
        if now - when >= BAN_JOKE_COOLDOWN_SECONDS:
            del _ban_joke_times[key]
    key = (chat_id, actor.get("id"))
    if key in _ban_joke_times:
        return
    _ban_joke_times[key] = now
    actor_name = bot_users.display_name(actor) or (f"@{actor['username']}" if actor.get("username") else "Кто-то")
    try:
        await api.send_message(
            chat_id, random.choice(BAN_JOKES).format(target=target, actor=actor_name),
            reply_to_message_id=message.get("message_id"), parse_mode=None,
        )
    except Exception as e:  # noqa: BLE001
        log(f"[ban] could not post the joke: {e}")


async def _ban_by_reply(api: TelegramBotAPI, message: dict, chat_id, target: dict, log=print) -> None:
    """/banuser typed in the group in reply to the person's own message: ban at once,
    delete the command, tell the chat. Anything that stops the ban (an administrator,
    somebody already banned, the bot lacking the right) is answered under the command
    instead, which then stays, so the owner sees why."""
    async def reply(text: str) -> None:
        try:
            await api.send_message(chat_id, text, reply_to_message_id=message.get("message_id"), parse_mode=None)
        except Exception as e:  # noqa: BLE001
            log(f"[ban] failed to reply: {e}")

    member = {}
    try:
        member = await api.get_chat_member(chat_id, target["id"])
    except Exception as e:  # noqa: BLE001 -- the reply already says who it is
        log(f"[ban] getChatMember for {target['id']} failed: {e}")
    user = member.get("user") or {}
    name = bot_users.display_name(user) or target.get("name") or ""
    if len(name) > 64:
        name = name[:63] + "…"
    public = bot_users.person_label(name, user.get("username") or target.get("username"), target["id"])
    status = member.get("status")
    if status in ("creator", "administrator"):
        await reply(f"{public} -- администратор чата: администратора бот забанить не может.")
        return
    if status == "kicked":
        await reply(f"{public}: уже в бане в этом чате.")
        return
    try:
        await api.ban_chat_member(chat_id, target["id"])
    except Exception as e:  # noqa: BLE001 -- most often: the bot has no right to ban
        await reply(f"Не получилось забанить: {e}")
        log(f"[ban] banning {target['id']} in {chat_id} failed: {e}")
        return
    log(f"[ban] {(message.get('from') or {}).get('username')} banned {target['id']} in {chat_id} by reply")
    await api.delete_message(chat_id, message.get("message_id"))
    try:
        await api.send_message(chat_id, f"🚫 Бан: {public}", parse_mode=None)
    except Exception as e:  # noqa: BLE001
        log(f"[ban] could not tell {chat_id} about the ban: {e}")


async def _mute_member(api: TelegramBotAPI, chat_id, target: dict, where: str, lift: bool = False,
                       in_chat: bool = False, log=print) -> tuple[bool, str, str]:
    """Mute somebody in chat_id -- or, with lift, unmute them. Returns (done, the line
    for whoever asked, the line for the chat). Not done: an administrator, somebody
    banned, already muted or not muted, Telegram refusing.

    in_chat: whoever asked is in that chat, so the line is for everybody there -- names
    only, never an id, and no "Снять: ..." hint."""
    member = {}
    try:
        member = await api.get_chat_member(chat_id, target["id"])
    except Exception as e:  # noqa: BLE001 -- the target already says who it is
        log(f"[mute] getChatMember for {target['id']} failed: {e}")
    user = member.get("user") or {}
    name = bot_users.display_name(user) or target.get("name") or ""
    if len(name) > 64:
        name = name[:63] + "…"
    username = user.get("username") or target.get("username")
    who = bot_users.person_label(name, username, "") if (name.strip() or username) else ""
    label = (who or "Этот человек") if in_chat else _ban_label(name, username, target["id"])
    hint = "" if in_chat else f" Снять: {UNMUTE_COMMAND} {target['id']}"
    if lift:
        public = f"🔊 Мут снят: {who}" if who else "🔊 Мут снят."
    else:
        public = f"{who}, {MUTE_PHRASE[0].lower()}{MUTE_PHRASE[1:]}" if who else MUTE_PHRASE
    status = member.get("status")
    if status in ("creator", "administrator"):
        return False, f"{label} -- администратор чата: администратора бот замутить не может.", ""
    if status == "kicked":
        return False, f"{label}: в бане {where} -- мут ни к чему.", ""
    if lift and status != "restricted" and status is not None:
        return False, f"{label}: не в муте {where} -- ничего не менял.", ""
    if not lift and status == "restricted" and not any(member.get(p, True) for p in SEND_PERMISSIONS):
        return False, f"{label}: уже в муте {where}.{hint}", ""
    try:
        await api.restrict_chat_member(chat_id, target["id"], muted=not lift)
    except Exception as e:  # noqa: BLE001 -- most often: the bot has no right to restrict
        log(f"[mute] {'unmuting' if lift else 'muting'} {target['id']} in {chat_id} failed: {e}")
        return False, f"Не получилось {'снять мут' if lift else 'замутить'}: {e}", ""
    log(f"[mute] {'unmuted' if lift else 'muted'} {target['id']} in {chat_id}")
    if in_chat:
        return True, public, public
    if lift:
        return True, f"🔊 Мут снят: {label} {where}.", public
    return True, f"🔇 Мут: {label} {where} -- ни сообщений, ни медиа.{hint}", public


async def _delete_with_userbot(api: TelegramBotAPI, telethon_client, chat_id, message_id, what: str,
                               log=print) -> str | None:
    """Delete a message in a group: None when it is gone, else Telegram's reason to the bot.

    The bot first, when it has the right to ("Удаление сообщений" -- a separate switch from
    the right to restrict, so a bot can mute and still not delete). Else the userbot: it can
    delete its own account's messages, and anybody's as an admin of the chat. Both refusals
    are logged with what Telegram said, never swallowed."""
    error = await api.delete_message_or_error(chat_id, message_id)
    if error is None:
        return None
    log(f"[delete] the bot could not delete {what} ({message_id}) in {chat_id}: {error}")
    if telethon_client is not None:
        try:
            chat = await asyncio.wait_for(
                resolve_chat(telethon_client, str(chat_id)), timeout=CHAT_RESOLVE_TIMEOUT_SECONDS,
            )
            affected = await asyncio.wait_for(
                telethon_client.delete_messages(chat, [message_id]), timeout=CHAT_RESOLVE_TIMEOUT_SECONDS,
            )
            if sum(getattr(a, "pts_count", 0) or 0 for a in (affected or [])) > 0:
                log(f"[delete] the userbot deleted {what} ({message_id}) in {chat_id}")
                return None
            log(f"[delete] the userbot deleted nothing either in {chat_id}")
        except Exception as e:  # noqa: BLE001
            log(f"[delete] the userbot could not delete it either: {e!r}")
    return error


async def _tell_no_delete_right(api: TelegramBotAPI, user_id, what: str, error: str, log=print) -> None:
    """In the DM -- never the chat -- why something stayed, and the right that fixes it."""
    if user_id is None:
        return
    try:
        await api.send_message(
            user_id,
            f"Не смог удалить {what} в чате.\n"
            f"Telegram ответил: {error}\n"
            "Дай боту в настройках чата право администратора «Удаление сообщений».",
            parse_mode=None,
        )
    except Exception as e:  # noqa: BLE001 -- they never opened the DM
        log(f"[delete] could not tell {user_id} in the DM: {e}")


async def _delete_owner_command(api: TelegramBotAPI, telethon_client, message: dict, command: str,
                                log=print) -> bool:
    """The owner's /mutebot in the group, deleted (_delete_with_userbot). True when it is
    gone; else the owner is told why in the DM."""
    chat_id, message_id = (message.get("chat") or {}).get("id"), message.get("message_id")
    error = await _delete_with_userbot(api, telethon_client, chat_id, message_id, command, log=log)
    if error is None:
        return True
    await _tell_no_delete_right(api, (message.get("from") or {}).get("id"), f"твою команду {command}", error, log=log)
    return False


async def _mute_in_chat(api: TelegramBotAPI, chat_id, target: dict, lift: bool = False,
                        reply_to: int | None = None, log=print) -> None:
    """/mutebot (or /unmutebot) typed in the group itself, whose command is already gone:
    one line to the chat -- MUTE_PHRASE, or why nothing changed. In reply to the person's
    own message when that is how they were picked, so the chat sees who without a name."""
    done, text, _ = await _mute_member(api, chat_id, target, "в этом чате", lift=lift, in_chat=True, log=log)
    if done and not lift and reply_to is not None:
        text = MUTE_PHRASE
    try:
        await api.send_message(chat_id, text, reply_to_message_id=reply_to, parse_mode=None)
    except Exception as e:  # noqa: BLE001
        log(f"[mute] could not tell {chat_id} about it: {e}")


async def handle_ban_command(api: TelegramBotAPI, telethon_client, message: dict, command_text: str,
                             home_chat_ref: str | None, known_chat_ids: dict, unban: bool = False,
                             mute: bool = False, log=print) -> None:
    """/banuser and /unbanuser -- or, with mute, /mutebot and /unmutebot (unban then
    lifts the mute). The owner and the chat's administrators (_may_ban); anybody else
    typing /banuser in a group gets a fake ban as a joke (the other three: silence), in
    the DM one line.

    A mute needs no confirmation, being undone by one command: it lands as soon as the
    person is known. Only a name that fits several people stops to ask -- by id in the
    DM; in the group, where the command is deleted at once and no id is ever written,
    by asking for a reply or a @username instead."""
    chat = message.get("chat") or {}
    actor = message.get("from") or {}
    private = chat.get("type") == "private"

    async def reply(text: str, reply_markup=None) -> None:
        try:
            await api.send_message(
                chat["id"], text, reply_to_message_id=message.get("message_id"),
                reply_markup=reply_markup, parse_mode=None,
            )
        except Exception as e:  # noqa: BLE001
            log(f"[ban] failed to reply: {e}")

    if not await _may_ban(api, telethon_client, actor, chat, home_chat_ref, known_chat_ids, log=log):
        if private:
            await reply(BAN_REFUSAL)
        elif not unban and not mute:
            await _joke_ban(api, message, command_text, log=log)
        return
    if mute:
        command = UNMUTE_COMMAND if unban else MUTE_COMMAND
    else:
        command = UNBAN_COMMAND if unban else BAN_COMMAND
    # A name is looked up among the banned only to lift a ban: a muted member is a member.
    search_banned = unban and not mute
    if mute and not private:
        # The owner's command goes at once, before anything is looked up: the chat sees
        # the verdict and nothing else.
        await _delete_owner_command(api, telethon_client, message, command, log=log)

    if private:
        chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref else None
        )
        where = "в основном чате"
        if chat_id is None:
            await reply("Не нашёл основной чат -- " + ("некуда мутить." if mute else "некуда банить."))
            return
        # The userbot finds the main chat by its configured reference, which it always
        # can; a bare -100... id it can only while that chat is in its cache.
        member_chat_ref = home_chat_ref
    else:
        chat_id, where = chat["id"], "в этом чате"
        member_chat_ref = str(chat_id)

    target = None
    people: list[dict] | None = None
    name_query = ""
    replied_message = message.get("reply_to_message") or {}
    # A forward's author counts only in the DM, where whoever forwarded it is the owner.
    # In a group the poster is the one to ban, even when what they posted is a forward
    # (spam mostly is: a channel's ad, forwarded).
    forwarded_user, forwarded_name = _forwarded_sender(replied_message) if private else (None, "")
    replied = replied_message.get("from") or {}
    parts = command_text.split(maxsplit=1)
    argument = " ".join(parts[1].split()) if len(parts) > 1 else ""
    asked = ""
    if not argument and forwarded_user is not None and not forwarded_user.get("is_bot"):
        # In reply to a message forwarded from them: the forward's author, never whoever
        # forwarded it (in the DM that is the owner).
        target = {"id": int(forwarded_user["id"]), "name": bot_users.display_name(forwarded_user),
                  "username": forwarded_user.get("username")}
    elif not argument and forwarded_name:
        name_query = forwarded_name
    elif not argument and replied.get("id") is not None and not replied.get("is_bot") and not (
            private and (replied_message.get("forward_origin") or replied_message.get("forward_date"))):
        target = {"id": int(replied["id"]), "name": bot_users.display_name(replied),
                  "username": replied.get("username")}
        if not private and mute:
            await _mute_in_chat(api, chat_id, target, lift=unban,
                                reply_to=replied_message.get("message_id"), log=log)
            return
        if not private and not unban:
            await _ban_by_reply(api, message, chat_id, target, log=log)
            return
    elif argument.isdigit():
        target = {"id": int(argument), "name": "", "username": None}
    elif argument.startswith("@") and _BAN_USERNAME_RE.match(argument):
        # Written as a @username: that exact username and nothing else.
        asked = argument.lstrip("@").lower()
        target = await _find_by_username(telethon_client, home_chat_ref, argument, log=log)
        if target is None:
            await reply(
                f"Не нашёл {argument}. Попробуй по имени ({command} Имя Фамилия), "
                f"ответом на сообщение этого человека или по числовому id: {command} 123456789"
            )
            return
    elif _BAN_USERNAME_RE.match(argument):
        # One word that could be either a @username without the @ or a name: both, and
        # the owner picks when they point at different people.
        asked = argument.lower()
        by_username = await _find_by_username(telethon_client, home_chat_ref, argument, log=log)
        people = [by_username] if by_username else []
        for person in await _find_by_name(telethon_client, member_chat_ref, home_chat_ref, argument,
                                          banned=search_banned, log=log):
            if all(person["id"] != known["id"] for known in people) and len(people) < BAN_PICK_LIMIT:
                people.append(person)
        name_query = argument
    elif argument:
        name_query = argument
    else:
        await reply(
            f"Как пользоваться: {command} @username или {command} Имя Фамилия -- "
            f"или ответом на сообщение человека, или по числовому id: {command} 123456789."
        )
        return

    if target is None:
        if people is None:
            people = await _find_by_name(telethon_client, member_chat_ref, home_chat_ref, name_query,
                                         banned=search_banned, log=log)
        if not people:
            await reply(
                f"Не нашёл «{name_query}» {where}. Попробуй ответом на сообщение этого человека "
                f"или по числовому id: {command} 123456789"
            )
            return
        if len(people) > 1 and not unban and not mute:
            await reply(
                f"По «{name_query}» нашлось несколько человек. Кого забанить {where}?",
                reply_markup=_ban_pick_keyboard(chat_id, people),
            )
            return
        if len(people) > 1 and mute and not private:
            await reply(f"По «{name_query}» нашлось несколько человек -- {command} ответом на сообщение или по @нику.")
            return
        if len(people) > 1:
            listed = "\n".join(
                f"{_ban_label(p['name'], p['username'], p['id'])}: {command} {p['id']}" for p in people
            )
            await reply(f"По «{name_query}» нашлось несколько человек -- выбери по id:\n{listed}")
            return
        target = people[0]
        if asked and (target.get("username") or "").lower() != asked:
            asked = ""  # found by name: no username was typed to compare with

    if mute:
        if not private:
            await _mute_in_chat(api, chat_id, target, lift=unban, log=log)
            return
        done, told, public = await _mute_member(api, chat_id, target, where, lift=unban, log=log)
        if done:
            try:
                await api.send_message(chat_id, public, parse_mode=None)
                told += " Написал об этом в чате."
            except Exception as e:  # noqa: BLE001
                told += f" Написать в чат не получилось: {e}"
                log(f"[mute] could not tell {chat_id} about it: {e}")
        await reply(told)
        return

    if unban:
        member = {}
        try:
            member = await api.get_chat_member(chat_id, target["id"])
        except Exception as e:  # noqa: BLE001
            log(f"[ban] getChatMember for {target['id']} failed: {e}")
        user = member.get("user") or {}
        label = _ban_label(
            bot_users.display_name(user) or target.get("name"), user.get("username") or target.get("username"),
            target["id"],
        )
        try:
            await api.unban_chat_member(chat_id, target["id"])
        except Exception as e:  # noqa: BLE001
            await reply(f"Не получилось разбанить {label}: {e}")
            return
        await reply(
            f"Бан снят: {label} {where}. Вернуться можно по ссылке-приглашению." if member.get("status") == "kicked"
            else f"{label}: не в бане {where} -- ничего не менял."
        )
        log(f"[ban] {actor.get('username')} unbanned {target['id']} in {chat_id}")
        return

    text, markup = await _ban_question(api, chat_id, target, where, asked, log=log)
    await reply(text, reply_markup=markup)


async def handle_ban_callback(api: TelegramBotAPI, callback: dict, log=print) -> None:
    """The buttons under a /banuser message: a person picked from a name search,
    "🚫 Да, забанить" or "Отмена". Taps by the owner or an administrator of the chat the
    ban is for (named in the button) only."""
    parsed = _parse_ban_callback(callback.get("data"))
    if parsed is None:
        await api.answer_callback_query(callback["id"])
        return
    action, chat_id, user_id = parsed
    clicker = callback.get("from") or {}
    if not _is_ban_owner(clicker) and not (
            clicker.get("id") and await _is_chat_admin(api, chat_id, clicker["id"])):
        await api.answer_callback_query(callback["id"], text="Это только для администраторов чата.")
        return
    await api.answer_callback_query(callback["id"])
    message = callback.get("message") or {}
    where_chat, message_id = (message.get("chat") or {}).get("id"), message.get("message_id")
    where = "в этом чате" if where_chat == chat_id else "в основном чате"

    async def finish(text: str, reply_markup=None) -> None:
        try:
            await api.edit_message_text(where_chat, message_id, text, reply_markup=reply_markup, parse_mode=None)
        except Exception as e:  # noqa: BLE001
            log(f"[ban] could not update the question: {e}")

    if action == "no":
        await finish("Бан отменён.")
        return
    if action == "pick":
        text, markup = await _ban_question(
            api, chat_id, {"id": user_id, "name": "", "username": None}, where, log=log,
        )
        await finish(text, markup)
        return

    # Who it is, for the chat's line: as Telegram has them now, else as the question said.
    question = message.get("text") or ""
    who = question.removeprefix("Забанить ").split("?", 1)[0].removesuffix(f" {where}") or f"id {user_id}"
    public = who
    try:
        user = (await api.get_chat_member(chat_id, user_id)).get("user") or {}
        name = bot_users.display_name(user)
        if len(name) > 64:
            name = name[:63] + "…"
        if name or user.get("username"):
            public = bot_users.person_label(name, user.get("username"), user_id)
    except Exception as e:  # noqa: BLE001
        log(f"[ban] getChatMember for {user_id} failed: {e}")
    try:
        await api.ban_chat_member(chat_id, user_id)
    except Exception as e:  # noqa: BLE001 -- most often: the bot has no right to ban
        await finish(f"Не получилось забанить: {e}")
        log(f"[ban] banning {user_id} in {chat_id} failed: {e}")
        return
    log(f"[ban] {clicker.get('username')} banned {user_id} in {chat_id}")
    if where_chat == chat_id:
        # Asked in the chat itself: the answered question is the chat's line.
        await finish(f"🚫 Бан: {public}. Снять: {UNBAN_COMMAND} {user_id}")
        return
    told = "Написал об этом в чате."
    try:
        await api.send_message(chat_id, f"🚫 Бан: {public}", parse_mode=None)
    except Exception as e:  # noqa: BLE001
        told = f"Написать в чат не получилось: {e}"
        log(f"[ban] could not tell {chat_id} about the ban: {e}")
    await finish(f"🚫 Бан: {who} {where}. {told} Снять: {UNBAN_COMMAND} {user_id}")


async def handle_moderator_reaction(api: TelegramBotAPI, cfg, reaction: dict, log=print,
                                    telethon_client=None) -> bool:
    """Delete a message a moderator has just reacted ✍️ to. True when it was deleted.

    Only a reaction that is being ADDED counts -- Telegram sends the full new set, so a
    ✍️ already present in old_reaction means this update is about some other change, and
    taking one away must never delete anything. Only in a tracked chat, so the same tap in
    any other group the bot sits in does nothing. An anonymous admin reacts as the chat
    (no `user` in the update) and cannot be told apart from any other admin, so it is
    ignored.

    Deleted as /mutebot's command is (_delete_with_userbot): by the bot when it has the
    right to, else by the userbot. When neither can, the moderator is told why in the DM.
    """
    user = reaction.get("user") or {}
    username = str(user.get("username") or "").lstrip("@").lower()
    if username not in REACTION_DELETE_USERNAMES:
        return False

    def _emoji(entries) -> set[str]:
        return {
            str(entry.get("emoji") or "")
            for entry in entries or []
            if isinstance(entry, dict) and entry.get("type") == "emoji"
        }

    added = _emoji(reaction.get("new_reaction")) - _emoji(reaction.get("old_reaction"))
    if not added & REACTION_DELETE_EMOJI:
        return False
    chat = reaction.get("chat") or {}
    if _match_allowed_chat(chat, list(getattr(cfg, "listener_allowed_chats", None) or [])) is None:
        return False
    chat_id, message_id = chat.get("id"), reaction.get("message_id")
    if chat_id is None or message_id is None:
        return False
    log(f"[bot_listener] @{username} reacted ✍️ -- deleting message {message_id} in chat {chat_id}")
    error = await _delete_with_userbot(api, telethon_client, chat_id, message_id, "the ✍️ message", log=log)
    if error is not None:
        await _tell_no_delete_right(api, user.get("id"), "сообщение по ✍️", error, log=log)
        return False
    return True


# --- Морской бой ---------------------------------------------------------------------
#
# The rules and every screen are seabattle.py; what is here is Telegram: the invitation
# and its 30-second clock, the buttons, and replacing the field after every shot.
#
# Games live in memory only (run_bot_listener's seabattle_games). A game lasts minutes
# and moves no coins, so a restart costs the players one rematch -- and a button left on
# a field from before it is answered and stripped rather than left to spin.
SEABATTLE_COMMANDS = ("/seabattle", "/морскойбой", "/морской_бой")
# Spelled out rather than read from seabattle, for the same reason as the pet prefix: the
# router must recognise -- and refuse -- a button of a module that failed to import.
SEABATTLE_CALLBACK_PREFIX_LITERAL = "sea"
SEABATTLE_UNAVAILABLE_NOTICE = (
    "Морской бой сейчас недоступен — чиню. Остальные команды чата работают как обычно."
)
SEABATTLE_NOTICE_DELETE_AFTER = 10
# A declined invitation says so for this long before it goes, so the challenger can tell
# a refusal from an invitation that simply ran out.
SEABATTLE_DECLINED_DELETE_AFTER = 10
# Finding a member by display name goes through the Telethon session, which can wait
# indefinitely on a connection that is not coming back (see _handle_one_update).
SEABATTLE_RESOLVE_TIMEOUT_SECONDS = 20
_SEABATTLE_USERNAME = re.compile(r"[A-Za-z0-9_]{4,32}")


def _seabattle_spawn(coroutine, background_tasks: set) -> None:
    task = asyncio.create_task(coroutine)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def _seabattle_opponent(
    telethon_client, tz, message: dict, command_text: str, entry: str | None,
    bot_username: str | None, log=print,
):
    """(Player, None) for whoever the command names, or (None, why not) to say back.

    In order: a member picked from the mention list (a text_mention carries their id even
    without a username), a reply to their message, "@username" as typed, and last a
    display name, which only the chat's tracked members can be found by.
    """
    actor = message.get("from") or {}
    parts = command_text.split(maxsplit=1)
    argument = parts[1].strip() if len(parts) == 2 else ""
    bot_refusal = "С ботом не сыграть — позови живого соперника."
    for entity in message.get("entities") or []:
        user = entity.get("user") if entity.get("type") == "text_mention" else None
        if user and user.get("id") is not None:
            if user.get("is_bot"):
                return None, bot_refusal
            return seabattle.Player(user["id"], _display_name(user), user.get("username")), None
    replied = (message.get("reply_to_message") or {}).get("from") or {}
    if not argument and replied.get("id") is not None:
        if replied.get("is_bot"):
            return None, bot_refusal
        return seabattle.Player(replied["id"], _display_name(replied), replied.get("username")), None
    if not argument:
        return None, (
            "Кого вызываем? Напиши <code>/seabattle @ник</code> "
            "или ответь этой командой на сообщение соперника."
        )
    if argument.startswith("@"):
        username = argument[1:].split()[0] if argument[1:].split() else ""
        if not _SEABATTLE_USERNAME.fullmatch(username):
            return None, "Не понял ник. Напиши так: <code>/seabattle @ник</code>"
        if bot_username and username.casefold() == bot_username.casefold():
            return None, bot_refusal
        return seabattle.Player(None, f"@{username}", username), None
    not_found = (
        f"Не нашёл «{html.escape(argument[:40])}». Укажи @ник "
        "или ответь командой на сообщение соперника."
    )
    if entry is None or telethon_client is None:
        return None, not_found
    try:
        target, _, _, _, _ = await asyncio.wait_for(
            stats.resolve_stat_target(
                telethon_client, entry, entry, argument,
                actor.get("username"), _display_name(actor), tz, log=log,
            ),
            timeout=SEABATTLE_RESOLVE_TIMEOUT_SECONDS,
        )
        user_id = int(target.user_id) if target is not None else None
    except Exception:
        log(f"[seabattle] could not look up an opponent:\n{traceback.format_exc()}")
        return None, not_found
    if user_id is None:
        return None, not_found
    return seabattle.Player(user_id, target.display_name, target.username), None


async def handle_seabattle_command(
    api: TelegramBotAPI, telethon_client, tz, message: dict, command_text: str,
    entry: str | None, games: dict, background_tasks: set,
    bot_username: str | None = None, log=print,
) -> None:
    """"/seabattle @name": post an invitation only that member can accept.

    Nobody accepting within seabattle.INVITE_TTL_SECONDS removes it, and the command with
    it. Every refusal is a short notice that sweeps itself and the command away.
    """
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    group_chat = chat.get("type") != "private"
    actor = message.get("from") or {}
    message_id = message.get("message_id")

    async def notice(text: str) -> None:
        sent = None
        try:
            sent = await api.send_message(
                chat_id, text, reply_to_message_id=message_id, parse_mode="HTML",
            )
        except Exception:
            log(f"[seabattle] could not answer the command:\n{traceback.format_exc()}")
        if group_chat:
            schedule_bot_delete(
                api, chat_id, [sent["message_id"]] if sent and "message_id" in sent else [],
                SEABATTLE_NOTICE_DELETE_AFTER, log, background_tasks,
                trigger_message_id=message_id,
            )

    if not seabattle_available():
        log("[bot_listener] refused /seabattle: the module never loaded:\n" + (SEABATTLE_IMPORT_ERROR or ""))
        await notice(SEABATTLE_UNAVAILABLE_NOTICE)
        return
    if not group_chat:
        await notice("Морской бой играется в общем чате: напиши там <code>/seabattle @ник</code>.")
        return
    if actor.get("id") is None or actor.get("is_bot"):
        return

    opponent, problem = await _seabattle_opponent(
        telethon_client, tz, message, command_text, entry, bot_username, log=log,
    )
    if opponent is None:
        await notice(problem)
        return
    if seabattle.same_person(opponent, actor.get("id"), actor.get("username")):
        await notice("С самим собой не сыграть 🙂")
        return
    if seabattle.busy_game(games, actor.get("id"), actor.get("username")) is not None:
        await notice("Ты уже в партии — сначала доиграй её.")
        return
    if seabattle.busy_game(games, opponent.user_id, opponent.username) is not None:
        await notice(f"<b>{html.escape(opponent.name)}</b> уже играет — позови позже.")
        return

    challenger = seabattle.Player(actor["id"], _display_name(actor), actor.get("username"))
    game = seabattle.new_game(chat_id, challenger, opponent, now=time.monotonic())
    game.command_message_id = message_id
    # Registered before the first await, so a second "/seabattle" typed while this one is
    # still being sent finds both players busy.
    games[game.game_id] = game
    try:
        sent = await api.send_message(
            chat_id, seabattle.invite_text(game),
            reply_markup=seabattle.invite_keyboard(game), parse_mode="HTML",
        )
    except Exception:
        log(f"[seabattle] could not post the invitation:\n{traceback.format_exc()}")
        sent = None
    if not sent or sent.get("message_id") is None:
        games.pop(game.game_id, None)
        game.phase = seabattle.PHASE_FINISHED
        await notice("Приглашение не отправилось. Попробуй ещё раз.")
        return
    game.message_id = sent["message_id"]
    _seabattle_spawn(_seabattle_invite_clock(api, games, game, log=log), background_tasks)


async def _seabattle_delete(api: TelegramBotAPI, chat_id, message_id, log=print) -> None:
    if message_id is None:
        return
    try:
        await api.delete_message(chat_id, message_id)
    except Exception:
        log(f"[seabattle] could not delete message {message_id}:\n{traceback.format_exc()}")


async def _seabattle_invite_clock(api: TelegramBotAPI, games: dict, game, log=print) -> None:
    await asyncio.sleep(seabattle.INVITE_TTL_SECONDS)
    await _seabattle_expire_invite(api, games, game, log=log)


async def _seabattle_expire_invite(api: TelegramBotAPI, games: dict, game, log=print) -> bool:
    """Remove an invitation nobody accepted, and the command that made it. False when it
    was answered first -- accepted, declined -- and there is nothing to remove."""
    if game.phase != seabattle.PHASE_INVITE or games.get(game.game_id) is not game:
        return False
    # Decided before the first await: a press arriving while the deletes are in flight
    # must find the invitation closed, not accept a message that is being deleted.
    game.phase = seabattle.PHASE_FINISHED
    games.pop(game.game_id, None)
    await _seabattle_delete(api, game.chat_id, game.message_id, log=log)
    await _seabattle_delete(api, game.chat_id, game.command_message_id, log=log)
    return True


async def _seabattle_turn_clock(api: TelegramBotAPI, games: dict, game, log=print) -> None:
    """Sleeps until the player on the move has run out of time, re-reading the deadline
    after every wake: each shot moves it, and this one task covers the whole game."""
    while game.phase == seabattle.PHASE_PLAYING and games.get(game.game_id) is game:
        remaining = game.last_move_at + seabattle.TURN_TIMEOUT_SECONDS - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)
            continue
        await _seabattle_time_out(api, games, game, log=log)
        return


async def _seabattle_time_out(api: TelegramBotAPI, games: dict, game, log=print) -> bool:
    if game.phase != seabattle.PHASE_PLAYING or games.get(game.game_id) is not game:
        return False
    seabattle.time_out(game)
    games.pop(game.game_id, None)
    await _seabattle_post(api, game, log=log)
    return True


def _seabattle_screen(game) -> tuple[str, dict]:
    if game.phase == seabattle.PHASE_FINISHED:
        return seabattle.final_text(game), {"inline_keyboard": []}
    return seabattle.board_text(game), seabattle.board_keyboard(game)


async def _seabattle_post(api: TelegramBotAPI, game, log=print) -> None:
    """The game as it now stands, as a NEW message, and the previous one deleted.

    New rather than edited, as asked for: an edit is silent, and a shot that changes
    nothing visible at the bottom of the chat is a turn nobody notices is theirs. Sent
    first and deleted second, so the chat is never without a field.

    If Telegram refuses the new message -- a quick game can run into the group's flood
    limit -- the old one is edited into the new state instead, so a move is never lost.
    """
    text, markup = _seabattle_screen(game)
    old = game.message_id
    sent = None
    try:
        sent = await api.send_message(game.chat_id, text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        log(f"[seabattle] could not post the field:\n{traceback.format_exc()}")
    if sent and sent.get("message_id") is not None:
        game.message_id = sent["message_id"]
        if old is not None and old != game.message_id:
            await _seabattle_delete(api, game.chat_id, old, log=log)
        return
    await _seabattle_redraw(api, game, log=log)


async def _seabattle_redraw(api: TelegramBotAPI, game, log=print) -> None:
    """The same message, edited -- picking a row is not a move."""
    if game.message_id is None:
        return
    text, markup = _seabattle_screen(game)
    try:
        await api.edit_message_text(
            game.chat_id, game.message_id, text, reply_markup=markup, parse_mode="HTML",
        )
    except Exception:
        log(f"[seabattle] could not redraw the field:\n{traceback.format_exc()}")


async def handle_seabattle_callback(
    api: TelegramBotAPI, callback: dict, games: dict, background_tasks: set, log=print,
) -> None:
    """Every Морской бой button.

    Everybody in the group sees the same buttons, so somebody else pressing is the normal
    case: they get a toast on their own screen and nothing changes. Every answer is
    decided from memory and sent before any other Telegram call, so the spinner stops at
    once however slow the field is to replace.
    """
    callback_id = callback.get("id")
    presser = callback.get("from") or {}
    message = callback.get("message") or {}
    message_id = message.get("message_id")

    async def answer(text: str | None = None, alert: bool = False) -> None:
        try:
            await api.answer_callback_query(callback_id, text, show_alert=alert)
        except Exception:
            log(f"[seabattle] could not answer a button:\n{traceback.format_exc()}")

    if not seabattle_available():
        log("[bot_listener] refused a /seabattle button: the module never loaded")
        await answer(SEABATTLE_UNAVAILABLE_NOTICE)
        return
    parsed = seabattle.parse_callback(callback.get("data") or "")
    if parsed is None:
        await answer()
        return
    game_id, seq, action, args = parsed
    game = games.get(game_id)
    if game is None or not seabattle.is_live(game):
        await answer("Эта партия уже закончилась.")
        # A field from before a restart: take away buttons that lead nowhere.
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id is not None and message_id is not None:
            try:
                await api.edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})
            except Exception:
                log(f"[seabattle] could not strip a dead field:\n{traceback.format_exc()}")
        return

    index = seabattle.player_index(game, presser.get("id"), presser.get("username"))
    now = time.monotonic()

    if game.phase == seabattle.PHASE_INVITE:
        if action not in ("acc", "dec"):
            await answer()
            return
        if index is None:
            await answer("Это приглашение не тебе. Позови кого-нибудь сам: /seabattle @ник")
            return
        if action == "dec":
            game.phase = seabattle.PHASE_FINISHED
            games.pop(game.game_id, None)
            await answer("Вызов отменён." if index == 0 else "Вызов отклонён.")
            try:
                await api.edit_message_text(
                    game.chat_id, game.message_id, seabattle.declined_text(game, index),
                    reply_markup={"inline_keyboard": []}, parse_mode="HTML",
                )
            except Exception:
                log(f"[seabattle] could not mark the invitation declined:\n{traceback.format_exc()}")
            schedule_bot_delete(
                api, game.chat_id, [game.message_id] if game.message_id is not None else [],
                SEABATTLE_DECLINED_DELETE_AFTER, log, background_tasks,
                trigger_message_id=game.command_message_id,
            )
            return
        if index == 0:
            await answer("Принять вызов должен соперник.")
            return
        if game.players[1].user_id is None:
            # Invited by @username: from here on they are known by id.
            if seabattle.busy_game(
                games, presser.get("id"), presser.get("username"), exclude=game,
            ) is not None:
                await answer("Сначала доиграй свою партию.")
                return
            game.players[1] = seabattle.Player(
                presser["id"], _display_name(presser), presser.get("username"),
            )
        seabattle.start(game, now=now)
        await answer("Поехали! ⚓")
        await _seabattle_post(api, game, log=log)
        await _seabattle_delete(api, game.chat_id, game.command_message_id, log=log)
        _seabattle_spawn(_seabattle_turn_clock(api, games, game, log=log), background_tasks)
        return

    if index is None:
        await answer("Это чужая партия. Сыграй свою: /seabattle @ник")
        return
    if action == "m":
        await answer(seabattle.fleet_popup(game, index), alert=True)
        return
    if action == "s":
        if not seabattle.request_surrender(game, index, now=now):
            await answer("Точно сдаёшься? Нажми «Сдаться» ещё раз.")
            return
        games.pop(game.game_id, None)
        await answer("Партия окончена.")
        await _seabattle_post(api, game, log=log)
        return
    if action not in ("r", "f", "b"):
        await answer()
        return
    if index != game.turn:
        await answer(f"Сейчас стреляет {game.players[game.turn].name}.")
        return
    if seq != game.shots or message_id != game.message_id:
        await answer("Поле уже обновилось.")
        # The game's own message showing an old field means a replacement never got
        # through to Telegram (see _seabattle_post): bring it up to date.
        if message_id == game.message_id:
            await _seabattle_redraw(api, game, log=log)
        return

    board = seabattle.target_board(game)
    if action == "b":
        game.selected_row = None
        await answer()
        await _seabattle_redraw(api, game, log=log)
        return
    if action == "r":
        row = args[0] if len(args) == 1 and 0 <= args[0] < seabattle.SIZE else None
        if row is None:
            await answer()
            return
        if not board.row_open(row):
            await answer("В этой строке уже всё обстреляно.")
            return
        game.selected_row = row
        await answer()
        await _seabattle_redraw(api, game, log=log)
        return
    # action == "f"
    if len(args) != 2 or not all(0 <= value < seabattle.SIZE for value in args):
        await answer()
        return
    result = seabattle.fire(game, args[0], args[1], now=now)
    if result == seabattle.REPEAT:
        await answer("Сюда уже стреляли — выбери другую клетку.")
        return
    if game.phase == seabattle.PHASE_FINISHED:
        games.pop(game.game_id, None)
        toast = "Победа! 🏆"
    else:
        toast = {
            seabattle.MISS: "Мимо 💦",
            seabattle.HIT: "Попадание! 💥 Стреляй ещё",
            seabattle.SUNK: "Потоплен! 🟥 Стреляй ещё",
        }[result]
    await answer(toast)
    await _seabattle_post(api, game, log=log)


async def _handle_one_update(dispatch, update_id, log=print) -> None:
    """Await one update's handling, and never let it stop the poll loop.

    Updates are processed one at a time, so this is the only thing standing between a
    single stuck handler and a bot that answers nothing at all. That is not hypothetical:
    a Telethon call on a session that cannot connect waits indefinitely instead of
    raising, and it took the whole bot down with it -- the reported symptom being an
    unrelated menu that "stopped opening", long after whatever actually wedged it.

    Losing one update to a timeout is strictly better than losing every update after it.
    """
    try:
        await asyncio.wait_for(dispatch, timeout=UPDATE_HANDLING_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        log(
            f"[bot_listener] update {update_id} took longer than "
            f"{UPDATE_HANDLING_TIMEOUT_SECONDS}s and was abandoned so the bot keeps answering "
            f"-- something it awaited is not coming back"
        )
    except Exception:
        log(f"[bot_listener] unhandled error processing update {update_id}:\n{traceback.format_exc()}")


async def _dispatch_update(
    update: dict,
    api: TelegramBotAPI,
    telethon_client,
    cfg,
    tz,
    bot_username: str | None,
    bot_user_id: int,
    allowed_chats: set[str],
    summary_queue: asyncio.Queue,
    background_tasks: set,
    home_chat_ref: str | None,
    known_chat_ids: dict[str, int],
    badge_flows: dict[str, dict],
    cabinet_flows: dict[str, dict],
    menu_last_sent: dict,
    button_builder_flows: dict[str, dict] | None = None,
    admin_flows: dict[str, dict] | None = None,
    vote_chat_flows: dict[str, dict] | None = None,
    vote_result_flows: dict[str, dict] | None = None,
    pets_flows: dict[str, dict] | None = None,
    tripo_flows: dict[int, dict] | None = None,
    seabattle_games: dict | None = None,
    log=print,
) -> None:
    """Handles one update. Must never let an exception escape to the caller: an unhandled
    error here would crash the whole polling loop (see run_bot_listener), and since
    `offset` only lives in memory, a crash-restart would make Telegram redeliver this same
    still-unconfirmed update to the fresh process -- risking a crash/resend loop that
    looks like the bot spamming the same reply over and over. Every reply sent directly
    in this function is therefore individually try/except-guarded too (matching
    listener.py's pattern), so one failed send (rate limit, transient network error)
    can't take the rest of the process down with it -- run_bot_listener's own try/except
    around this call is strictly a last-resort backstop, not the primary safety net."""
    button_builder_flows = button_builder_flows if button_builder_flows is not None else {}
    admin_flows = admin_flows if admin_flows is not None else {}
    vote_chat_flows = vote_chat_flows if vote_chat_flows is not None else {}
    vote_result_flows = vote_result_flows if vote_result_flows is not None else {}
    pets_flows = pets_flows if pets_flows is not None else {}
    tripo_flows = tripo_flows if tripo_flows is not None else {}
    seabattle_games = seabattle_games if seabattle_games is not None else {}
    reaction = update.get("message_reaction")
    if reaction is not None:
        await handle_moderator_reaction(api, cfg, reaction, log=log, telethon_client=telethon_client)
        return
    member_update = update.get("chat_member")
    if member_update is not None:
        await _note_vote_member_update(cfg, member_update, home_chat_ref, known_chat_ids, log=log)
        return
    my_member_update = update.get("my_chat_member")
    if my_member_update is not None:
        await _note_bot_member_update(my_member_update, log=log)
        return
    callback = update.get("callback_query")
    if callback is not None:
        callback_data = callback.get("data") or ""
        if ((callback.get("message") or {}).get("chat") or {}).get("type") == "private":
            await _note_bot_user(callback.get("from"), log=log)
        if callback_data.startswith(f"{cabinet.CALLBACK_PREFIX}:"):
            await handle_cabinet_callback(
                api, telethon_client, cfg, tz, callback, home_chat_ref, cabinet_flows,
                badge_flows=badge_flows, known_chat_ids=known_chat_ids, log=log,
            )
        elif callback_data.startswith(f"{BADGE_CALLBACK_PREFIX}:"):
            # Resolved here rather than inside: a menu whose flow was lost to a restart is
            # rebuilt from these two, and they are the same pair /badge itself starts from.
            await handle_badge_callback(
                api, callback, badge_flows,
                admin_chat_id=(
                    await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
                    if home_chat_ref else None
                ),
                entry=home_chat_ref,
            )
        elif callback_data.startswith(f"{PLANT_CALLBACK_PREFIX}:"):
            await handle_plant_callback(api, callback, home_chat_ref, log=log)
        elif callback_data.startswith(f"{button_builder.CALLBACK_PREFIX}:"):
            await handle_button_builder_callback(
                api, callback, home_chat_ref, button_builder_flows, log=log
            )
        elif callback_data.startswith(f"{preview.CALLBACK_PREFIX}:"):
            # The chat is resolved inside, AFTER the spinner is stopped -- see the
            # docstring. Doing it here, in the argument list, is what made these hang.
            await handle_preview_callback(
                api, telethon_client, callback, home_chat_ref, known_chat_ids, log=log,
            )
        elif callback_data.startswith(f"{VOTE_CLEAR_CALLBACK_PREFIX}:"):
            await handle_vote_clear_callback(api, cfg, tz, callback, home_chat_ref, log=log)
        elif callback_data.startswith(f"{ARENA_ACTION_CALLBACK_PREFIX}:"):
            await handle_arena_action_callback(
                api, telethon_client, cfg, tz, callback, home_chat_ref, bot_username,
                background_tasks, vote_chat_flows, log=log,
            )
        elif callback_data.startswith(f"{NOMINATIONS_ACTION_CALLBACK_PREFIX}:"):
            await handle_nominations_action_callback(
                api, telethon_client, cfg, tz, callback, home_chat_ref, bot_username,
                background_tasks, log=log,
            )
        elif callback_data.startswith(f"{CURATOR_RATE_CALLBACK_PREFIX}:"):
            await handle_curator_rate_callback(api, callback, home_chat_ref, log=log, telethon_client=telethon_client,
                                               cfg=cfg, known_chat_ids=known_chat_ids)
        elif callback_data.startswith('curator:'):
            actor = callback.get('from') or {}
            message = callback.get('message') or {}
            if callback_data != f"curator:{actor.get('id')}" or (message.get('chat') or {}).get('type') != 'private':
                await api.answer_callback_query(callback['id'], text='Открой свой кабинет в личных сообщениях.')
            else:
                await api.answer_callback_query(callback['id'])
                await handle_curator_command(api, cfg, dict(message, **{'from':actor}), home_chat_ref, bot_username, log)
        elif callback_data.startswith(f"{HALL_THEME_CALLBACK_PREFIX}:"):
            await handle_hall_theme_callback(api, callback, home_chat_ref, log=log)
        elif callback_data.startswith(f"{HALL_ACTION_CALLBACK_PREFIX}:"):
            await handle_hall_action_callback(
                api, telethon_client, cfg, callback, home_chat_ref, bot_username,
                background_tasks, log=log,
            )
        elif callback_data.startswith(f"{VOTE_MONTH_CALLBACK_PREFIX}:"):
            await handle_vote_month_callback(api, telethon_client, cfg, tz, callback, home_chat_ref, log=log)
        elif callback_data.startswith(f"{VOTE_DATE_CALLBACK_PREFIX}:"):
            await handle_vote_date_callback(
                api, telethon_client, cfg, tz, callback, home_chat_ref, bot_username,
                background_tasks, vote_chat_flows, log=log,
            )
        elif callback_data.startswith(f"{VOTE_ACTION_CALLBACK_PREFIX}:"):
            await handle_vote_action_callback(
                api, telethon_client, cfg, tz, callback, home_chat_ref, bot_username,
                background_tasks, vote_chat_flows, log=log,
            )
        elif callback_data.startswith(f"{VOTE_CHAT_DEST_CALLBACK_PREFIX}:"):
            # No chat resolution here either: the draft carries the ids it needs, so
            # choosing a destination never waits on the Telethon session.
            await handle_vote_chat_destination_callback(
                api, cfg, callback, vote_chat_flows, bot_username, log=log,
                background_tasks=background_tasks,
            )
        elif callback_data.startswith(f"{VOTE_ADMINS_CALLBACK_PREFIX}:"):
            await handle_vote_admins_callback(api, callback, vote_chat_flows, log=log)
        elif callback_data.startswith(f"{PETS_CALLBACK_PREFIX_LITERAL}:"):
            # The pet menu. No chat resolution in the argument list: every button carries
            # its owner's id, and the member lookup happens inside, AFTER the spinner is
            # stopped.
            await handle_pets_callback(
                api, telethon_client, cfg, tz, callback,
                _stats_entry_for(callback.get("message", {}).get("chat", {}), None, home_chat_ref),
                pets_flows, background_tasks, bot_username=bot_username,
                known_chat_ids=known_chat_ids, log=log,
            )
        elif callback_data.startswith(f"{admin_menu.CALLBACK_PREFIX}:"):
            # DM-only like the panel itself, so the chat every action is about is the home
            # chat -- the DM the button was pressed in has nothing to manage.
            await handle_admin_callback(
                api, telethon_client, cfg, tz, callback, home_chat_ref, admin_flows,
                bot_username, background_tasks, known_chat_ids, badge_flows,
                button_builder_flows, vote_chat_flows, log=log,
            )
        elif callback_data.startswith(f"{via_cleaner.CALLBACK_PREFIX}:"):
            # The menu is DM-only, so the chat it is about is always the home chat -- the
            # DM this button was pressed in has no chat history of its own to clean.
            await handle_via_cleaner_callback(
                api, telethon_client, callback, home_chat_ref, known_chat_ids, log=log,
            )
        elif callback_data.startswith(f"{VOTE_RESULT_CALLBACK_PREFIX}:"):
            # No chat resolution here either: the draft already carries the main chat's id
            # (resolved when the vote was closed), so pressing Отправить never waits on the
            # Telethon session.
            await handle_vote_result_callback(api, callback, vote_result_flows, log=log)
        elif callback_data.startswith(f"{tripo.CALLBACK_PREFIX}:"):
            await handle_tripo_callback(api, callback, tripo_flows, background_tasks, log=log)
        elif callback_data.startswith(f"{summary_share.CALLBACK_PREFIX}:"):
            await handle_summary_share_callback(api, callback, bot_username, log=log)
        elif callback_data.startswith(f"{BAN_CALLBACK_PREFIX}:"):
            await handle_ban_callback(api, callback, log=log)
        elif callback_data.startswith(f"{SEABATTLE_CALLBACK_PREFIX_LITERAL}:") and seabattle_open():
            # Decided from memory and answered before any other call, so it stays inline:
            # one press at a time is what keeps two quick taps from firing twice.
            await handle_seabattle_callback(
                api, callback, seabattle_games, background_tasks, log=log,
            )
        else:
            # Unrecognized callback_data -- answer it anyway so the tapped button's spinner
            # doesn't hang forever on the client.
            await api.answer_callback_query(callback["id"])
        return

    message = update.get("message")
    if not message:
        return
    if (message.get("chat") or {}).get("type") == "private":
        await _note_bot_user(message.get("from"), log=log)
    message_text = message.get("text") or message.get("caption") or ""

    # Learned regardless of whether this message is a trigger -- this is how
    # known_chat_ids (see run_bot_listener's queue consumers) finds out the Bot-API
    # chat_id for a chat named in LISTENER_ALLOWED_CHATS, since there's no way to look
    # that up on demand (getChat needs an id/username we don't have yet either). Placed
    # before the has_summary early-return so it also learns from ordinary chat
    # messages whenever the bot's privacy mode is off, not just from /summary requests.
    chat = message["chat"]
    matched_entry = _match_allowed_chat(chat, cfg.listener_allowed_chats)
    if matched_entry is not None:
        known_chat_ids[matched_entry] = chat["id"]
        if not (message.get("from") or {}).get("is_bot"):
            banter_message_seen(chat["id"], background_tasks)
        # ViaCleaner's second pair of eyes. listener.py's Telethon session sees every
        # via-message and is the primary observer; this one only sees them while the bot's
        # privacy mode is off, but it keeps the chat clean during the times that session is
        # the half that is down. via_cleaner.remember de-duplicates on (chat, message id),
        # so both observers reporting the same message costs one store read and nothing
        # else, and it is a no-op entirely for a chat with the cleaner switched off.
        # Never our own posts: this bot has no inline mode, so a `via_bot` that is us could
        # only be a Telegram-side surprise, and deleting our own menus would be a bad one.
        via_bot = message.get("via_bot") or {}
        if via_bot and via_bot.get("id") != bot_user_id:
            try:
                # Same shape listener.inline_bot_ref produces, so the two observers write
                # the same label for the same bot: "@name", or the bare id without one.
                username = via_bot.get("username")
                via_cleaner.remember(
                    matched_entry, message["message_id"],
                    via=f"@{username}" if username else str(via_bot.get("id") or ""),
                )
            except Exception:
                log(f"[bot_listener] via_cleaner could not schedule a message:\n{traceback.format_exc()}")
        # The Bot API gives us the reusable file_id that Telethon's user-session update
        # cannot. Preserve it for personal-paint quest rewards before the ordinary
        # command router ignores this non-command group post. quests.py handles either
        # arrival order relative to listener.py's submission record.
        photos = message.get("photo") or []
        if photos and quests.parse_hashtag(message_text) is not None:
            quests.attach_submission_photo(
                matched_entry, chat.get("id"), message.get("message_id"),
                photos[-1].get("file_id"),
            )

    command_text = stats.strip_command_bot_mention(message_text, bot_username)
    start_match = re.match(r"^/start(?:\s+(\S+))?\s*$", command_text, re.IGNORECASE)
    if start_match:
        # Where /stat's "Открыть личный кабинет" link (t.me/<bot>?start=cabinet) and the
        # group /vote buttons' DM links (?start=vote, ?start=vote_admin, ?start=vote_clear,
        # ?start=vote_chat, ?start=vote_image) land, and the natural first thing a new
        # member does anyway.
        # Groups are ignored: a
        # /start there is somebody's fat finger, not a request. Any payload other than the
        # vote ones -- including none at all -- opens the cabinet, matching the old
        # unconditional behavior.
        if chat.get("type") != "private":
            return
        start_payload = (start_match.group(1) or "").lower()
        if start_payload.startswith(summary_share.START_PREFIX):
            await handle_summary_share_start(
                api, message, start_payload[len(summary_share.START_PREFIX):], log=log,
            )
            return
        # The arena's own deep link, from the url button a group /vote2 leaves behind
        # (a web_app button is private-chat only, exactly as for v1). "arena" is still
        # accepted because announcements posted before the command was renamed are still
        # sitting in the group with that payload baked into their button.
        if start_payload == "pets":
            pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
            if pets_entry is not None:
                await handle_pets_command(
                    api, telethon_client, cfg, tz, message, pets_entry, bot_username,
                    background_tasks, pets_flows, known_chat_ids=known_chat_ids, log=log,
                )
            return
        if start_payload == "quests":
            pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
            if pets_entry is not None:
                await handle_quests_command(
                    api, cfg, message, pets_entry, bot_username, background_tasks, log=log,
                )
            return
        if start_payload in ("vote2", "arena"):
            await handle_arena_command(
                api, telethon_client, cfg, tz, message,
                _stats_entry_for(chat, matched_entry, home_chat_ref), bot_username,
                background_tasks, log=log, vote_chat_flows=vote_chat_flows,
            )
            return
        # A ballot from the browser page ("vote-<ids>"; the exact payloads below never
        # carry a dash, so nothing else can be mistaken for one).
        if start_payload.startswith(voting.BALLOT_LINK_PREFIX):
            await handle_vote_link_ballot(
                api, telethon_client, message,
                _stats_entry_for(chat, matched_entry, home_chat_ref), start_payload, log=log,
                member_chat=getattr(cfg, "vote_member_chat", None),
            )
            return
        if start_payload == 'curator' or start_payload.startswith('cw_'):
            await handle_curator_command(api, cfg, message, home_chat_ref, bot_username, log,
                target=start_payload if start_payload.startswith('cw_') else None)
            return
        if start_payload == "hall":
            await handle_hall_command(
                api, telethon_client, cfg, message,
                _stats_entry_for(chat, matched_entry, home_chat_ref), bot_username, log=log,
            )
            return
        if start_payload == "vote3":
            await handle_nominations_command(
                api, telethon_client, cfg, tz, message,
                _stats_entry_for(chat, matched_entry, home_chat_ref), bot_username,
                background_tasks, log=log,
            )
            return
        if start_payload in ("vote", "vote_admin", "vote_clear", "vote_chat", "vote_image"):
            forced_mode = {
                "vote_admin": "moderate", "vote_clear": "clear",
                "vote_chat": "chat", "vote_image": "image",
            }.get(start_payload)
            await handle_vote_command(
                api, telethon_client, cfg, tz, message,
                _stats_entry_for(chat, matched_entry, home_chat_ref), bot_username,
                background_tasks, log=log,
                forced_mode=forced_mode, vote_chat_flows=vote_chat_flows,
            )
            return
        await handle_cabinet_command(api, telethon_client, tz, message, home_chat_ref, log=log)
        return
    if re.match(rf"^{re.escape(CABINET_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        # In a group this would print somebody's balance for everyone and offer buttons
        # that spend their coins, so it points them at the DM instead of refusing.
        if chat.get("type") != "private":
            try:
                sent = await api.send_message(
                    chat["id"], CABINET_DM_ONLY_NOTICE,
                    reply_to_message_id=message["message_id"], parse_mode=None,
                )
                if sent and "message_id" in sent:
                    schedule_bot_delete(
                        api, chat["id"], [sent["message_id"]], STATS_DELETE_AFTER, log, background_tasks,
                        trigger_message_id=message["message_id"],
                    )
            except Exception:
                pass
            return
        await handle_cabinet_command(api, telethon_client, tz, message, home_chat_ref, log=log)
        return
    if re.match(rf"^{re.escape(REPLANT_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_replant_command(
            api, telethon_client, message, home_chat_ref, admin_chat_id, tz, log=log,
        )
        return
    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in PLANT_COMMANDS
    ):
        # Unlike the other management commands this one is NOT DM-only: it was asked for
        # as something an admin types in the chat, in front of everybody, and the reply
        # follows them to wherever they typed it.
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_plant_command(api, message, home_chat_ref, admin_chat_id, log=log)
        return
    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in PLANT_REMINDER_COMMANDS
    ):
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_plant_reminder_command(
            api, message, home_chat_ref, admin_chat_id, log=log
        )
        return
    if re.match(rf"^{re.escape(SEND_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_send_command(
            api, message, command_text, home_chat_ref, admin_chat_id, log=log
        )
        return
    if re.match(rf"^{re.escape(PREVIEW_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        # The chat is NOT resolved here. Resolving goes through the Telethon session, and
        # doing it in the argument list means even the paths that never need it pay for
        # it -- which is how a menu that only writes back to this DM ended up hanging.
        await handle_preview_command(
            api, telethon_client, message, command_text, home_chat_ref, known_chat_ids, log=log,
        )
        return
    if re.match(rf"^{re.escape(BUTTON_BUILDER_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_button_builder_command(
            api, message, home_chat_ref, admin_chat_id, button_builder_flows
        )
        return
    if re.match(rf"^{re.escape(ADMIN_MENU_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_admin_command(api, message, home_chat_ref, admin_chat_id, log=log)
        return
    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in BROADCAST_COMMANDS
    ):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_broadcast_command(
            api, telethon_client, message, home_chat_ref, admin_chat_id, vote_chat_flows, log=log,
        )
        return
    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in VIA_CLEANER_COMMANDS
    ):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_via_cleaner_command(api, message, home_chat_ref, admin_chat_id, log=log)
        return
    if re.match(rf"^{re.escape(tripo.CREDITS_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        await handle_tripo_credits_command(api, message, command_text, log=log)
        return
    if re.match(rf"^{re.escape(tripo.COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        # DM-only: the panel collects photos, and those belong in a conversation with the
        # bot, not in the chat. A photo captioned "/tripo" lands here too.
        if chat.get("type") != "private":
            return
        await handle_tripo_command(api, message, tripo_flows, background_tasks, log=log)
        return
    if re.match(rf"^{re.escape(BADGE_ADMIN_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_badge_admin_command(
            api, telethon_client, message, command_text, home_chat_ref, admin_chat_id, tz, log=log,
        )
        return
    if re.match(r"^/badge(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_badge_command(
            api,
            message,
            home_chat_ref,
            admin_chat_id,
            badge_flows,
        )
        return
    if re.match(rf"^{re.escape(WEEK_WINNER_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_week_winner_command(
            api,
            telethon_client,
            message,
            command_text,
            home_chat_ref,
            admin_chat_id,
            tz,
            log=log,
        )
        return
    ban_match = re.match(rf"^({re.escape(BAN_COMMAND)}|{re.escape(UNBAN_COMMAND)})(?:\s|$)", command_text, re.IGNORECASE)
    if ban_match:
        await handle_ban_command(
            api, telethon_client, message, command_text, home_chat_ref, known_chat_ids,
            unban=ban_match.group(1).lower() == UNBAN_COMMAND, log=log,
        )
        return
    mute_match = re.match(rf"^({re.escape(MUTE_COMMAND)}|{re.escape(UNMUTE_COMMAND)})(?:\s|$)", command_text, re.IGNORECASE)
    if mute_match:
        await handle_ban_command(
            api, telethon_client, message, command_text, home_chat_ref, known_chat_ids,
            unban=mute_match.group(1).lower() == UNMUTE_COMMAND, mute=True, log=log,
        )
        return
    if re.match(rf"^{re.escape(DELETE_POKRAS_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        if chat.get("type") != "private":
            return
        admin_chat_id = (
            await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if home_chat_ref
            else None
        )
        await handle_delete_pokras_command(
            api,
            telethon_client,
            message,
            command_text,
            home_chat_ref,
            admin_chat_id,
            tz,
            log=log,
        )
        return

    # First among the force-reply consumers: an admin panel prompt is the only one that
    # can end in somebody else's handler, and correlating on the prompt's own message id
    # means it claims nothing that was not an answer to it.
    if await handle_admin_text_input(
        api, telethon_client, cfg, tz, message, home_chat_ref, admin_flows,
        bot_username, background_tasks, known_chat_ids, badge_flows,
        button_builder_flows, vote_chat_flows, log=log,
    ):
        return

    if await handle_button_builder_text_input(
        api, message, button_builder_flows, log=log
    ):
        return

    if await handle_cabinet_text_input(
        api, telethon_client, tz, message, cabinet_flows, log=log
    ):
        return

    if await handle_badge_text_input(
        api, telethon_client, message, tz, badge_flows, log=log
    ):
        return

    if await handle_vote_chat_text_input(
        api, cfg, message, vote_chat_flows, log=log, background_tasks=background_tasks,
    ):
        return

    if await handle_vote_result_text_input(
        api, message, vote_result_flows, log=log, background_tasks=background_tasks,
    ):
        return

    # The answer to "/hall конкурсы"'s question: which hashtag a recorded contest had.
    if await handle_hall_theme_reply(api, telethon_client, cfg, message, home_chat_ref, log=log):
        return

    # The answer to the picker's "✏️ Новый хэштег". Recognised by the prompt it replies
    # to, so it claims nothing else -- and it has to come before the command matching
    # below, because the answer is a bare "#аниме", not a command.
    if await handle_vote_hashtag_reply(
        api, telethon_client, cfg, tz, message, home_chat_ref, bot_username,
        background_tasks, vote_chat_flows, log=log,
    ):
        return

    # A picture sent while the /tripo panel is open is one of its views. Ahead of the pet
    # flows, which also take photos: the panel is open only while somebody is using it.
    if await maybe_handle_tripo_photo(api, message, tripo_flows, background_tasks, log=log):
        return

    # Before any command match: a creature's name is free text and could easily be
    # something starting with a slash.
    if await maybe_handle_pets_flow_message(
        api, telethon_client, tz, message, pets_flows,
        bot_username=bot_username, background_tasks=background_tasks,
        known_chat_ids=known_chat_ids, log=log,
    ):
        return

    text_lower = message_text.lower()

    # "/seabattle @name" -- Морской бой. Any group, tracked or not: it reads no chat data,
    # and the tracked chat is only needed to find an opponent named without an @.
    # A background task, because that lookup goes through the Telethon session.
    if seabattle_open() and any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in SEABATTLE_COMMANDS
    ):
        _seabattle_spawn(
            handle_seabattle_command(
                api, telethon_client, tz, message, command_text,
                _stats_entry_for(chat, matched_entry, home_chat_ref), seabattle_games,
                background_tasks, bot_username=bot_username, log=log,
            ),
            background_tasks,
        )
        return

    # Shop and wallet commands (see economy.py). Same chat gating as /stat: they read and
    # spend against a tracked chat's ledger, so there is nothing meaningful to answer for
    # a chat that isn't tracked.
    if cfg.stats_enabled and shop_open() and text_lower.startswith(SHOP_COMMANDS):
        shop_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if shop_entry is None:
            return
        shop_text = stats.strip_command_bot_mention(message_text, bot_username)
        task = asyncio.create_task(
            handle_shop_command(
                api, telethon_client, cfg, tz, message, shop_text, shop_entry,
                background_tasks, log=log,
            )
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    # "/vote2" -- the second voting system. Checked BEFORE /vote so
    # "/vote2" reaches the arena rather than being swallowed by "/vote"'s prefix match and
    # opening v1's ballot with a stray "2" as its argument.
    if re.match(rf"^{re.escape(TEST_FIGHT_COMMAND)}(?:\s|$)", command_text, re.IGNORECASE):
        pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if pets_entry is None:
            return
        await handle_test_fight_command(
            api, telethon_client, message, pets_entry, home_chat_ref, known_chat_ids, log=log,
        )
        return

    # "/arenanews" -- writing to the changelog. Kept next to "/arena" it extends, and
    # ahead of it: the menu's own regex demands whitespace after "/arena" so it cannot
    # swallow this today, but a future spelling added without that guard would.
    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in ARENA_NEWS_COMMANDS
    ):
        pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if pets_entry is None:
            return
        await handle_arena_news_command(
            api, telethon_client, message, pets_entry, command_text, home_chat_ref,
            known_chat_ids, log=log,
        )
        return

    # "/arena" -- the pet game. Nothing to do with ARENA_COMMANDS below, which is the
    # voting system that used to answer to this word and now answers to "/vote2".
    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in PETS_COMMANDS
    ):
        pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if pets_entry is None:
            return
        await handle_pets_command(
            api, telethon_client, cfg, tz, message, pets_entry, bot_username,
            background_tasks, pets_flows, log=log,
        )
        return

    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in QUESTS_COMMANDS
    ):
        pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if pets_entry is None:
            return
        await handle_quests_command(
            api, cfg, message, pets_entry, bot_username, background_tasks, log=log,
        )
        return

    # "/pet" works in the group as well as the DM -- it is the one screen meant to be
    # shown off.
    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in PET_CARD_COMMANDS
    ):
        pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if pets_entry is None:
            return
        await handle_pet_card_command(
            api, telethon_client, tz, message, pets_entry, command_text,
            background_tasks, bot_username=bot_username, log=log,
        )
        return

    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in DUEL_COMMANDS
    ):
        pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if pets_entry is None:
            return
        await handle_duel_command(
            api, telethon_client, tz, message, pets_entry, command_text, bot_username,
            background_tasks, pets_flows=pets_flows, log=log,
        )
        return

    # "/переименовать <имя>" -- the same rename the pet menu's button does, for somebody
    # who would rather type it. DM-only, like the rest of the menu.
    if any(
        re.match(rf"^{re.escape(spelling)}(?:\s|$)", command_text, re.IGNORECASE)
        for spelling in PETS_RENAME_COMMANDS
    ):
        if chat.get("type") != "private":
            return
        pets_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if pets_entry is None:
            return
        await handle_pets_rename_command(
            api, telethon_client, tz, message, pets_entry, command_text, log=log,
        )
        return

    # "/vote3" -- the nominations test. Ahead of VOTE_COMMANDS below, which would otherwise
    # match it by prefix and open v1's ballot with "3" for an argument.
    if any(command_text.lower().startswith(c) for c in NOMINATIONS_COMMANDS):
        nominations_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if nominations_entry is None:
            return
        task = asyncio.create_task(
            handle_nominations_command(
                api, telethon_client, cfg, tz, message, nominations_entry, bot_username,
                background_tasks, log=log,
            )
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    if any(command_text.lower().startswith(c) for c in ARENA_COMMANDS):
        arena_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if arena_entry is None:
            return
        task = asyncio.create_task(
            handle_arena_command(
                api, telethon_client, cfg, tz, message, arena_entry, bot_username,
                background_tasks, log=log, vote_chat_flows=vote_chat_flows,
            )
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    if any(re.match(rf"^{re.escape(c)}(?:\s|$)", command_text, re.IGNORECASE) for c in BACKUP_COMMANDS):
        task = asyncio.create_task(
            handle_backup_command(api, telethon_client, message, home_chat_ref, log=log)
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    if re.match(r'^/(?:curator|куратор)(?:\s|$)', command_text, re.IGNORECASE):
        await handle_curator_command(api, cfg, message,
            _stats_entry_for(chat, matched_entry, home_chat_ref), bot_username, log)
        return

    # "/hall" -- the Hall of Fame (hall_web.py). Matched as a whole word: "/hall" is a
    # prefix of more than one English word.
    if any(re.match(rf"^{re.escape(c)}(?:\s|$)", command_text, re.IGNORECASE) for c in HALL_COMMANDS):
        hall_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if hall_entry is None:
            return
        task = asyncio.create_task(
            handle_hall_command(api, telethon_client, cfg, message, hall_entry, bot_username, log=log)
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    if any(re.match(rf"^{re.escape(c)}(?:\s|$)", command_text, re.IGNORECASE) for c in RATERS_COMMANDS):
        raters_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if raters_entry is None:
            return
        task = asyncio.create_task(handle_raters_command(api, telethon_client, message, raters_entry, log=log))
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    # "/votelog" -- the administrators' vote audit report. Ahead of VOTE_COMMANDS, which
    # would otherwise match it by prefix ("/votelog".startswith("/vote")) and open the
    # ballot. A whole-word match, DM-only and admin-gated inside the handler.
    if any(re.match(rf"^{re.escape(c)}(?:\s|$)", command_text, re.IGNORECASE) for c in VOTELOG_COMMANDS):
        votelog_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if votelog_entry is None:
            return
        task = asyncio.create_task(
            handle_votelog_command(
                api, telethon_client, message, votelog_entry, command_text=command_text, log=log,
            )
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    # "/vote" / "/голосование" -- the weekly-contest voting Mini App (voting.py /
    # vote_web.py). Same chat resolution as the stats commands.
    if any(command_text.lower().startswith(c) for c in VOTE_COMMANDS):
        vote_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if vote_entry is None:
            return
        task = asyncio.create_task(
            handle_vote_command(
                api, telethon_client, cfg, tz, message, vote_entry, bot_username,
                background_tasks, log=log, vote_chat_flows=vote_chat_flows,
            )
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    # "/tree" -- the chat's shared ЕПХ tree (see tree.py). Same chat resolution as the
    # stats commands, so it answers in a DM about the home chat too.
    if cfg.stats_enabled and text_lower.startswith("/tree"):
        tree_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if tree_entry is None:
            return
        task = asyncio.create_task(
            handle_tree_command(
                api, telethon_client, tz, message, tree_entry, background_tasks, log=log
            )
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return

    # "/top today|week|month|all", "/stat [username]" and "/работы [username]" (stats.py)
    # -- plain lookups over already-computed daily files, so they bypass the OpenAI summary
    # queue. Reuses matched_entry from the known_chat_ids learning above rather than
    # re-matching the chat.
    works_arg = stats.parse_works_command(command_text)
    if cfg.stats_enabled and (
        text_lower.startswith("/top") or text_lower.startswith("/stat") or works_arg is not None
    ):
        chat_key = chat["id"]
        # In a DM this resolves to the configured home chat, so /stat and /top work from
        # the published menu instead of reporting themselves unavailable.
        matched_entry = _stats_entry_for(chat, matched_entry, home_chat_ref)
        if matched_entry is None:
            try:
                sent = await api.send_message(
                    chat_key, "Статистика недоступна в этом чате.",
                    reply_to_message_id=message["message_id"], parse_mode=None,
                )
                if sent and "message_id" in sent:
                    schedule_bot_delete(
                        api, chat_key, [sent["message_id"]], STATS_DELETE_AFTER, log, background_tasks,
                        trigger_message_id=message["message_id"],
                    )
            except Exception:
                pass
            return
        # Strips a same-account "@bot_username" mention Telegram tacks onto the command
        # with no space (e.g. "/stat@Trash_Modelist") before parsing the period/username
        # argument -- see strip_command_bot_mention in stats.py.
        stats_text = stats.strip_command_bot_mention(message_text, bot_username)
        try:
            level_announcements = []
            reply_parse_mode = None
            # /работы can need more than one message for a prolific painter; every part
            # self-deletes with the first.
            follow_up_texts: list[str] = []
            if works_arg is not None:
                reply_parse_mode = "HTML"
                from_user = message.get("from") or {}
                user, _, _, _, _ = await stats.resolve_stat_target(
                    telethon_client, matched_entry, matched_entry, works_arg,
                    from_user.get("username"), _display_name(from_user), tz, log=log,
                    requester_id=from_user.get("id"),
                )
                if user:
                    link_username, link_chat_id = await _stat_link_chat(
                        telethon_client, chat, matched_entry, known_chat_ids, log=log
                    )
                    reply_text, *follow_up_texts = stats.format_works(
                        user,
                        stats.figurine_message_links(link_username, link_chat_id, user),
                        stats.work_name_list(matched_entry, user),
                    )
                else:
                    reply_text = "Статистика не найдена -- пользователь ещё не отслеживается."
            elif text_lower.startswith("/top"):
                top_arg = stats_text[len("/top"):].strip()
                # "/top pokras" reads the same way "/stat pokras" always has, so both
                # spellings reach the procrastinator list instead of one of them
                # silently falling through to a leaderboard for "today".
                if stats.is_procrastinator_command(top_arg):
                    reply_text = await stats.format_procrastinators(
                        telethon_client, matched_entry, matched_entry, tz, log=log
                    ) or PROCRASTINATOR_NONE_FOUND_MESSAGE
                else:
                    period = stats.parse_top_argument(top_arg)
                    reply_text = await stats.format_top(
                        telethon_client, matched_entry, matched_entry, period, tz, cfg.stats_top_limit, log=log
                    )
            else:
                arg = stats_text[len("/stat") :].strip()
                if stats.is_procrastinator_command(arg):
                    reply_text = await stats.format_procrastinators(
                        telethon_client, matched_entry, matched_entry, tz, log=log
                    ) or PROCRASTINATOR_NONE_FOUND_MESSAGE
                elif (period := stats.parse_stat_period(arg)):
                    reply_text = await stats.format_top(
                        telethon_client, matched_entry, matched_entry, period, tz, cfg.stats_top_limit, log=log
                    )
                else:
                    from_user = message.get("from") or {}
                    user, rank, total, xp, streak = await stats.resolve_stat_target(
                        telethon_client, matched_entry, matched_entry, arg,
                        from_user.get("username"), _display_name(from_user), tz, log=log,
                        frozen_days_for=economy.streak_freeze_lookup(matched_entry),
                        requester_id=from_user.get("id"),
                    )
                    if user:
                        link_username, link_chat_id = await _stat_link_chat(
                            telethon_client, chat, matched_entry, known_chat_ids, log=log
                        )
                        figurine_links = stats.figurine_message_links(link_username, link_chat_id, user)
                        best_work_link, workplace_link = stats.showcase_message_links(
                            link_username, link_chat_id, user
                        )
                        custom_badges = (
                            stats.custom_badges_for_user(matched_entry, user.user_id)
                            + stats.weekly_winner_badges_for_user(matched_entry, user.user_id)
                        )
                        reply_text = stats.format_stat(
                            user, rank, total, xp, streak, figurine_links, custom_badges,
                            best_work_link=best_work_link, workplace_link=workplace_link,
                            bot_username=bot_username,
                            work_names=stats.work_name_list(matched_entry, user),
                            **economy.stat_extras(matched_entry, user.user_id, xp, user),
                        )
                        reply_parse_mode = "HTML"
                        level_announcements = stats.record_level_observations(
                            matched_entry, [(user, xp)]
                        )
                    else:
                        reply_text = "Статистика не найдена -- пользователь ещё не отслеживается."
            # Direct /stat output is safely HTML-escaped by stats.format_stat so its
            # numbered work links can be clickable. Leaderboards/digests remain plain
            # text because they can contain uncontrolled display names.
            sent_ids = []
            sent = await api.send_message(
                chat_key,
                reply_text,
                reply_to_message_id=message["message_id"],
                parse_mode=reply_parse_mode,
            )
            if sent and "message_id" in sent:
                sent_ids.append(sent["message_id"])
            for follow_up in follow_up_texts:
                sent = await api.send_message(chat_key, follow_up, parse_mode=reply_parse_mode)
                if sent and "message_id" in sent:
                    sent_ids.append(sent["message_id"])
            if sent_ids:
                schedule_bot_delete(
                    api, chat_key, sent_ids, STATS_DELETE_AFTER, log, background_tasks,
                    trigger_message_id=message["message_id"],
                )
            for announcement in level_announcements:
                try:
                    await api.send_message(chat_key, announcement, parse_mode=None)
                except Exception as e:
                    log(f"[bot_listener] failed to send level-up announcement: {e}")
        except Exception:
            log(f"[bot_listener] error handling stats command:\n{traceback.format_exc()}")
            try:
                sent = await api.send_message(
                    chat_key, "Не удалось получить статистику.",
                    reply_to_message_id=message["message_id"], parse_mode=None,
                )
                if sent and "message_id" in sent:
                    schedule_bot_delete(
                        api, chat_key, [sent["message_id"]], STATS_DELETE_AFTER, log, background_tasks,
                        trigger_message_id=message["message_id"],
                    )
            except Exception:
                pass
        return

    # Only when the message OPENS with the command ("/summary ...", or "/summary@thisbot
    # ..." as Telegram spells a command in a group). Quoting it mid-sentence is talking
    # about it, not asking for one, and a summary is an OpenAI call -- see
    # listener.is_summary_command for the whole rule.
    has_summary = is_summary_command(message_text)

    if not has_summary:
        # Nothing above wanted this message. In a tracked group it may still be somebody
        # talking to the bot (banter.py). In a DM that means the person typed something
        # the bot has no specific answer for, so show them what it CAN do rather than
        # saying nothing at all. Other groups fall through silently as before.
        if matched_entry is not None and chat.get("type") != "private":
            maybe_banter(
                api, telethon_client, cfg, tz, message, matched_entry, bot_username,
                bot_user_id, background_tasks, log=log,
            )
            return
        await maybe_send_menu(
            api, telethon_client, tz, message, home_chat_ref,
            cabinet_flows, badge_flows, menu_last_sent,
            button_builder_flows=button_builder_flows, admin_flows=admin_flows, log=log,
        )
        return

    if not _is_chat_allowed(allowed_chats, chat):
        return

    chat_key = chat["id"]
    sender = message.get("from") or {}
    sender_id = sender.get("id")

    is_private = chat.get("type") == "private"
    if is_private and not home_chat_ref:
        # A DM has no group history of its own -- without exactly one chat configured in
        # LISTENER_ALLOWED_CHATS there's no unambiguous default to pull from (see
        # _home_chat_ref), so say so instead of guessing or silently failing later.
        try:
            await api.send_message(
                chat_key, "Не настроен основной чат для личных сообщений -- обратитесь в группе.",
                reply_to_message_id=message["message_id"],
            )
        except Exception as e:
            log(f"[bot_listener] failed to send home-chat-not-configured notice: {e}")
        return

    await api.set_message_reaction(chat_key, message["message_id"], SUMMARY_ACK_EMOJI, log=log)
    await summary_queue.put(message)
    log(
        f"[bot_listener] queued request #{summary_queue.qsize()} from "
        f"'{chat.get('title', chat_key)}': {message_text!r}"
    )


async def _supervise_service_tasks(tasks) -> None:
    """Run long-lived sibling services and always drain them on the way out.

    One crashed loop must not leave the others briefly alive against resources the caller
    is about to tear down, such as the shared Bot API ClientSession.
    """
    running = [asyncio.create_task(task) for task in tasks]
    try:
        await asyncio.gather(*running)
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


async def run_bot_listener(
    bot_token: str,
    cfg,
    tz,
    telethon_client,
    log=print,
    figurine_ack_queue: "asyncio.Queue | None" = None,
    quest_submission_queue: "asyncio.Queue | None" = None,
    stats_digest_queue: "asyncio.Queue | None" = None,
    dismiss_queue: "asyncio.Queue | None" = None,
    file_block_queue: "asyncio.Queue | None" = None,
    quest_refusal_queue: "asyncio.Queue | None" = None,
):
    """Runs until cancelled. Meant to be started as a sibling asyncio task alongside
    listener.py's Telethon client -- both share the same connected `telethon_client` for
    message fetching.

    `figurine_ack_queue`, if given, carries (allowed_chats entry, message_id) pairs put
    there by listener.py's on_message the instant it sees a #япокрасил+photo/video post and
    bumps the counter (stats.record_figurine_live) -- only the reaction itself is done
    here, via the bot account, same bot-account-only rule as every other reply.

    `stats_digest_queue`, if given, carries (allowed_chats entry, text, parse_mode, image
    path or None) tuples -- the image being the tree's current stage picture, posted as a
    photo with the text as its caption. Put there
    every stats.PROCRASTINATOR_DIGEST_INTERVAL_DAYS days by listener.py's
    run_stats_rollover -- the "Топ покрастинаторов" call-out (see
    stats.format_procrastinators) -- sent here as a plain message, same account as
    everything else, and deliberately never scheduled for deletion (unlike the on-demand
    "/stat pokras" reply, which self-deletes like every other /stat or /top reply): this
    is an ambient reminder meant to stay visible in the chat.

    `quest_submission_queue`, if given, carries ``(entry, submission)`` pairs from
    listener.py for posts that passed quests.submit. The bot sends each delegated quest
    moderator a private notification with deep links to web and Telegram review.

    `dismiss_queue`, if given, carries (chat_id, message_id) pairs from listener.py's
    thumbs-up dismiss shortcut (_maybe_dismiss_on_thumbs_up) whenever the reacted-to
    message was sent by this bot account -- that session's Telethon client typically has
    no delete rights over a message it didn't send itself, but this account can always
    delete its OWN messages via the Bot API regardless of admin status, so the deletion
    itself has to happen here.

    `file_block_queue`, if given, carries (allowed_chats entry, message_id, notice text)
    pairs from listener.py's blocked-file check (see BLOCKED_FILE_EXTENSIONS there): an
    archive or 3D model somebody attached in the group. Both halves happen here -- the
    delete, because removing SOMEBODY ELSE's message needs the "delete messages" admin
    right that this bot account normally holds and that session's personal account normally
    doesn't, and the notice, because it's a chat post like every other one. The notice is
    HTML (it may carry a tg://user mention for a sender with no @username) and sweeps
    itself after BLOCKED_FILE_NOTICE_DELETE_AFTER, with no trigger message to take along:
    the file that prompted it is already gone. It is None for the second and later files
    of a single album -- those are still deleted, just not each answered separately.

    `quest_refusal_queue`, if given, carries (allowed_chats entry, message_id, reason) for
    a post that DID carry a quest hashtag and a picture but was turned down -- nearly
    always because that quest is not one of the three the poster currently holds. The
    reason already names the hashtags that would have worked, so it is answered as a reply
    to the post itself and sweeps itself away after QUEST_REFUSAL_NOTICE_DELETE_AFTER.
    Before this existed the refusal was logged and nothing else, which from the poster's
    side is indistinguishable from a broken bot -- so they post the same tag again.

    All queues are left None when run standalone (this module's own main()), which
    just means figurine reactions/digests/dismissals/file blocks never fire, matching
    that listener.py isn't running their detection either in that mode. Commands and
    /summary still work standalone: those come from the bot's own updates."""
    allowed_chats = set(c.lower().lstrip("@") for c in cfg.listener_allowed_chats)
    # Loud at every boot: a history on a disk the next deploy wipes is otherwise found out
    # only by the deploy that wipes it.
    log(f"[bot_listener] keeping votes, photos and the Hall of Fame under {storage.data_dir()}")
    if storage.persistence_warning():
        log(f"[bot_listener] {storage.persistence_warning()}")
    background_tasks: set[asyncio.Task] = set()
    summary_queue: asyncio.Queue = asyncio.Queue()
    # Maps a LISTENER_ALLOWED_CHATS entry to the Bot-API chat_id it corresponds to.
    # Populated passively by _dispatch_update as it observes live updates from that chat
    # (see the comment there) and, on a miss, actively by _resolve_chat_id via the
    # Telethon session -- see that function's docstring for why that's safe to do.
    known_chat_ids: dict[str, int] = {}
    # Short-lived, admin-bound /badge conversations. Definitions and assignments are
    # persisted by stats.py; only the in-progress menu/prompt state lives in memory.
    badge_flows: dict[str, dict] = {}
    # Short-lived /cabinet force-reply steps (setting a title, sending coins). Cabinet
    # *navigation* deliberately keeps no state at all -- every button carries its own
    # owner id -- so only these two text-entry prompts need correlating, and losing them
    # on a restart costs the member one re-press, nothing more.
    cabinet_flows: dict[str, dict] = {}
    # Short-lived /buttons conversations. Published posts and their counters are
    # persisted separately by stats.py; only the unfinished constructor lives here.
    button_builder_flows: dict[str, dict] = {}
    # Short-lived /admin prompts -- the one question an `ask` button asked, and nothing
    # else. Panel navigation keeps no state at all (every button carries its own action
    # id), so a restart costs an administrator a half-typed answer and never a permission.
    admin_flows: dict[str, dict] = {}
    # Short-lived "/vote chat" draft-text prompts. The finished announcement itself is
    # just sent, not persisted anywhere -- losing this on a restart costs the admin one
    # re-press, same as every other force-reply flow here.
    vote_chat_flows: dict[str, dict] = {}
    # Short-lived results drafts, one per admin who has just closed a vote from the Mini
    # App (see send_vote_results_draft). The results THEMSELVES are already on disk by the
    # time an entry appears here -- voting.save_results is called when the draft is
    # produced, not when it is posted -- so losing this on a restart costs the admin their
    # wording and one "подведи итоги" again, never the week's result.
    vote_result_flows: dict[str, dict] = {}
    # Short-lived taming/renaming prompts for the pet game. Everything a creature IS lives
    # on disk (pets.py); only the half-finished "send me a photo, now send me a name"
    # conversation is here, so losing it on a restart costs one re-press.
    pets_flows: dict[str, dict] = {}
    # Open /tripo panels by user id: the photos sent so far and the chosen polygon budget.
    # A restart costs re-sending the photos; a running generation can still be fetched
    # from its message's "Проверить результат" button.
    tripo_flows: dict[int, dict] = {}
    # Морской бой games and open invitations by game id (see seabattle.py). Memory only: a
    # game lasts minutes and moves no coins, so a restart costs one rematch.
    seabattle_games: dict = {}
    # Last time the fallback menu was sent per DM chat_id, so a burst of messages
    # gets one menu rather than one each (see MENU_FALLBACK_COOLDOWN_SECONDS).
    menu_last_sent: dict[int, float] = {}

    home_chat_ref = _home_chat_ref(cfg)
    if home_chat_ref:
        log(f"[bot_listener] home chat for DM requests: '{home_chat_ref}'")
    else:
        log(
            "[bot_listener] no single home chat configured (LISTENER_ALLOWED_CHATS doesn't "
            "name exactly one chat) -- DM requests to this bot will be told to ask in the group instead."
        )

    async with aiohttp.ClientSession() as session:
        api = TelegramBotAPI(bot_token, session)
        me = await api.get_me()
        bot_username = me.get("username")
        await register_bot_menu(api, log=log)
        # london_leads was paid 10,000,000 XP here on every start -- money handed out as
        # chat XP, which put them at the top of /top and /stat and, because the grant
        # came back on the next start, could not even be undone with admin_xp.py. It is
        # now converted once into the 2,000,000 coins it stood for: the wallet keeps its
        # value, the chat's XP and levels go back to measuring the chat. Idempotent.
        for entry in cfg.listener_allowed_chats:
            paid = economy.retire_xp_grant(
                entry, 6755921717, "admin_london_leads_10000000_20260814",
            )
            if paid:
                log(f"[stats] converted london_leads' XP grant into {paid} coins in '{entry}'")
        refunded_cages = pets.refund_legacy_cages(cfg.listener_allowed_chats)
        if refunded_cages:
            log(f"[pets] refunded {refunded_cages} legacy cage purchases")
        refunded_upgrades = pets.refund_cage_upgrades(cfg.listener_allowed_chats)
        if refunded_upgrades:
            log(f"[pets] refunded {refunded_upgrades} cage upgrades")
        retired_hamsterators = pets.retire_hamsterators(cfg.listener_allowed_chats)
        if retired_hamsterators["players"]:
            log(
                f"[pets] retired hamsterators: refunded {retired_hamsterators['gold']} gold "
                f"to {retired_hamsterators['players']} players"
            )
        vaulted_mirror = pets.retire_soul_mirror(cfg.listener_allowed_chats)
        if vaulted_mirror["players"]:
            log(
                f"[pets] vaulted Зеркало души: refunded {vaulted_mirror['gold']} gold to "
                f"{vaulted_mirror['players']} players, returned {vaulted_mirror['runes']} "
                "personal paint runes"
            )
        lost_paints = await asyncio.to_thread(
            pets.restore_lost_personal_paint_runes, cfg.listener_allowed_chats,
        )
        for row in lost_paints["restored"]:
            log(
                f"[pets] returned lost personal paint rune {row['rune_id']} "
                f"({row['target']}) to user {row['user_id']} @{row['username'] or '?'}"
            )
        for row in lost_paints["gifted"]:
            log(
                f"[pets] kept personal paint rune {row['rune_id']} ({row['target']}) of "
                f"user {row['user_id']} @{row['username'] or '?'} spent: it left with a gift"
            )
        closed_farm = await asyncio.to_thread(
            pets.settle_closed_farm, cfg.listener_allowed_chats,
        )
        if closed_farm["farm"] or closed_farm["quarry"]:
            log(
                f"[pets] farm and quarry are closed: paid out {closed_farm['farm']} farm "
                f"and {closed_farm['quarry']} quarry shifts in full"
            )
        if closed_farm["tickets"]:
            log(
                f"[pets] turned {closed_farm['tickets']} held farm tickets of "
                f"{closed_farm['ticket_holders']} players into meadow tickets"
            )
        if lost_paints["unrecoverable"]:
            log(
                f"[pets] {lost_paints['unrecoverable']} lost personal paint runes have no "
                "surviving photo and were not restored"
            )
        scroll_reset = pets.reset_scroll_collections(cfg.listener_allowed_chats)
        if scroll_reset["players"]:
            log(
                f"[pets] scroll reset: took {scroll_reset['scrolls']} unlocked scrolls back "
                f"from {scroll_reset['players']} players; everybody re-earns them as drops"
            )
        refunded_farms = pets.refund_farm_builds(cfg.listener_allowed_chats)
        if refunded_farms:
            log(f"[pets] refunded {refunded_farms} farm builds at {C.FARM_BUILD_REFUND} coins")
        starter_weapons = pets.grant_starter_weapons(cfg.listener_allowed_chats)
        if starter_weapons:
            log(f"[pets] gave {starter_weapons} players a free common weapon")
        dungeon_tickets = pets.grant_dungeon_ticket_gift(cfg.listener_allowed_chats)
        if dungeon_tickets:
            log(f"[pets] gave {dungeon_tickets} players 3 dungeon tickets")
        capped_dungeon_tickets = pets.cap_existing_dungeon_tickets(cfg.listener_allowed_chats)
        if capped_dungeon_tickets["players"]:
            log(
                f"[pets] capped dungeon tickets at 10 for "
                f"{capped_dungeon_tickets['players']} players; removed "
                f"{capped_dungeon_tickets['tickets']} excess tickets"
            )
        nataly_tickets = pets.grant_player_ticket_gift(
            cfg.listener_allowed_chats, 396858669,
            dungeon=5, meadow=15, source="nataly_support_20260825",
        )
        if nataly_tickets["players"]:
            log("[pets] gave Nataly 5 dungeon tickets and 15 meadow tickets")
        ruby_gift = pets.grant_ruby_gift(cfg.listener_allowed_chats)
        if ruby_gift:
            log(f"[pets] gave {ruby_gift} players 10 rubies for the arena/levels update")
        log(
            f"[bot_listener] logged in as @{bot_username or me.get('id')}. Long-polling for messages "
            f"STARTING WITH '{SUMMARY_COMMAND}' (summary) and every other command. FIFO queue delay: "
            f"{cfg.summary_queue_delay_seconds}s. Timezone: {tz}."
        )
        # Whether the 24-hour voting rule can see who joins Папка художников -- in the
        # background, so a slow answer never holds up the polling loop.
        join_watch = asyncio.create_task(_check_vote_join_watch(
            api, getattr(cfg, "vote_member_chat", None), me["id"], log=log,
        ))
        background_tasks.add(join_watch)
        join_watch.add_done_callback(background_tasks.discard)

        async def _poll_loop():
            offset = None
            while True:
                try:
                    updates = await api.get_updates(offset=offset, timeout=POLL_TIMEOUT_SECONDS)
                except ChatSummaryError as e:
                    log(f"[bot_listener] getUpdates failed, retrying in 5s: {e}")
                    await asyncio.sleep(5)
                    continue

                for update in updates:
                    # Offset must advance before processing, not after: if handling this
                    # update throws, Telegram should still consider it delivered on the
                    # next getUpdates call rather than resending the same update forever.
                    offset = update["update_id"] + 1
                    await _handle_one_update(
                        _dispatch_update(
                            update, api, telethon_client, cfg, tz, bot_username, me["id"], allowed_chats,
                            summary_queue, background_tasks, home_chat_ref,
                            known_chat_ids, badge_flows,
                            cabinet_flows, menu_last_sent,
                            button_builder_flows=button_builder_flows, admin_flows=admin_flows,
                            vote_chat_flows=vote_chat_flows,
                            vote_result_flows=vote_result_flows, pets_flows=pets_flows,
                            tripo_flows=tripo_flows, seabattle_games=seabattle_games, log=log,
                        ),
                        update.get("update_id"),
                        log=log,
                    )

        async def _consume_summaries():
            """Processes every accepted summary enquiry in FIFO order. The queue is
            intentionally unbounded: bursts are delayed, never rejected or dropped."""
            last_finished_at: float | None = None
            while True:
                message = await summary_queue.get()
                try:
                    if last_finished_at is not None:
                        elapsed = time.monotonic() - last_finished_at
                        wait_for = max(0.0, cfg.summary_queue_delay_seconds - elapsed)
                        if wait_for:
                            log(
                                f"[bot_listener] waiting {wait_for:.1f}s before next queued request "
                                f"({summary_queue.qsize()} still waiting)"
                            )
                            await asyncio.sleep(wait_for)
                    chat = message["chat"]
                    log(
                        f"[bot_listener] handling queued request in "
                        f"'{chat.get('title', chat['id'])}': {_message_content(message)!r}"
                    )
                    try:
                        await handle_bot_summary_request(
                            api, telethon_client, cfg, tz, bot_username, message,
                            background_tasks, home_chat_ref, log=log,
                        )
                    except Exception:
                        log(f"[bot_listener] error handling queued request:\n{traceback.format_exc()}")
                        sent = None
                        try:
                            sent = await api.send_message(
                                chat["id"], "Что-то пошло не так при генерации сводки.",
                                reply_to_message_id=message["message_id"],
                            )
                        except Exception:
                            pass
                        # Swept on the same clock as the receipt handle_bot_summary_request
                        # would have left (SUMMARY_RECEIPT_DELETE_AFTER): a crash was the
                        # one outcome that still stranded both a notice AND the request in
                        # the group for good. Groups only -- in a DM the exchange is the
                        # person's own and there is no clutter to clear.
                        if chat.get("type") != "private":
                            schedule_bot_delete(
                                api, chat["id"],
                                [sent["message_id"]] if sent and "message_id" in sent else [],
                                SUMMARY_RECEIPT_DELETE_AFTER, log, background_tasks,
                                trigger_message_id=message["message_id"],
                            )
                finally:
                    last_finished_at = time.monotonic()
                    summary_queue.task_done()

        async def _consume_figurine_acks():
            while True:
                entry, message_id = await figurine_ack_queue.get()
                chat_id = await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
                if chat_id is None:
                    log(f"[bot_listener] dropping figurine reaction for '{entry}': could not resolve a chat_id for it")
                    continue
                await api.set_message_reaction(chat_id, message_id, FIGURINE_ACK_EMOJI, log=log)

        async def _consume_quest_submissions():
            while True:
                item = await quest_submission_queue.get()
                try:
                    entry, submission = item
                    if not isinstance(submission, dict):
                        raise ValueError("submission is not a dict")
                except (TypeError, ValueError):
                    log(f"[bot_listener] dropping malformed quest submission item: {item!r}")
                    continue
                try:
                    await _send_quest_submission_notifications(
                        api, entry, submission, _pets_page_url(cfg), log=log,
                    )
                except Exception:
                    log(
                        f"[bot_listener] failed to notify quest moderators for "
                        f"'{entry}':\n{traceback.format_exc()}"
                    )

        async def _consume_file_blocks():
            while True:
                item = await file_block_queue.get()
                # Guarded like _consume_stats_digests: every consumer here shares one
                # asyncio.gather with the poll loop, so an exception escaping this loop
                # takes the whole bot down rather than costing one item.
                try:
                    entry, message_id, notice = item
                except (TypeError, ValueError):
                    log(f"[bot_listener] dropping malformed file-block item: {item!r}")
                    continue
                try:
                    chat_id = await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
                    if chat_id is None:
                        log(f"[bot_listener] dropping file deletion for '{entry}': could not resolve a chat_id for it")
                        continue
                    # api.delete_message is best-effort and swallows its own failure, so
                    # the notice can still go out over a message that survived (no delete
                    # rights, older than 48h) -- better a stated rule than silence.
                    await api.delete_message(chat_id, message_id)
                    # notice is None for the second and later files of one album: every
                    # file goes, the sender is told once (see blocked_album_groups in
                    # listener.py).
                    if notice is not None:
                        sent = await api.send_message(chat_id, notice, parse_mode="HTML")
                        # No trigger_message_id: the message that prompted this notice is
                        # the file, and it has already been deleted above.
                        if sent and "message_id" in sent:
                            schedule_bot_delete(
                                api, chat_id, [sent["message_id"]],
                                BLOCKED_FILE_NOTICE_DELETE_AFTER, log, background_tasks,
                            )
                    log(f"[bot_listener] deleted blocked file {message_id} in '{entry}'")
                except Exception:
                    log(f"[bot_listener] failed to handle a blocked file in '{entry}':\n{traceback.format_exc()}")

        async def _via_cleaner_loop():
            """Deletes via-messages whose delay has run out (see via_cleaner.py).

            Not a queue consumer, and deliberately so: the hand-off between the half that
            SEES a via-message and this half is a file, because the delay routinely
            outlives the process and a queue would drop every pending deletion on each
            deploy. So this loop reads the store, sleeps until the earliest thing in it is
            due, and is woken early by via_cleaner.wake() whenever something new is
            remembered -- which is what makes a chat set to "сразу" actually feel immediate.

            Guarded like every other loop here: they share one asyncio.gather with the poll
            loop, so an escaping exception takes the whole bot down rather than costing one
            pass.
            """
            while True:
                try:
                    await via_cleaner.wait_for_work(via_cleaner.seconds_until_next())
                    ready = via_cleaner.due()
                    handled = []
                    for item in ready:
                        entry = item.get("entry") or ""
                        chat_id = await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
                        if chat_id is None:
                            # Left in the queue rather than counted as done: the message is
                            # still standing. It cannot pile up for ever -- via_cleaner
                            # drops anything Telegram would refuse to delete anyway.
                            log(f"[bot_listener] ViaCleaner cannot resolve a chat_id for '{entry}' yet")
                            continue
                        # Best-effort inside api.delete_message: no rights, already gone,
                        # or too old all fail silently, and none of them is a reason to
                        # keep retrying the same message on every pass.
                        await api.delete_message(chat_id, item["message_id"])
                        handled.append(item)
                    if handled:
                        via_cleaner.settle(handled)
                        log(f"[bot_listener] ViaCleaner deleted {len(handled)} via-message(s)")
                    else:
                        # Still called with nothing handled: settle is where the queue
                        # sheds entries that have aged out of Telegram's delete window.
                        via_cleaner.settle([])
                        if ready:
                            # Everything due was unresolvable, so the store still says
                            # "due now" and the wait above would return instantly.
                            await asyncio.sleep(VIA_CLEANER_STUCK_BACKOFF_SECONDS)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log(f"[bot_listener] ViaCleaner sweep failed:\n{traceback.format_exc()}")
                    await asyncio.sleep(VIA_CLEANER_STUCK_BACKOFF_SECONDS)

        async def _consume_quest_refusals():
            while True:
                item = await quest_refusal_queue.get()
                # Guarded like every other consumer here: they share one asyncio.gather
                # with the poll loop, so an escaping exception takes the bot down.
                try:
                    entry, message_id, reason = item
                except (TypeError, ValueError):
                    log(f"[bot_listener] dropping malformed quest-refusal item: {item!r}")
                    continue
                try:
                    chat_id = await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
                    if chat_id is None:
                        log(f"[bot_listener] dropping quest refusal for '{entry}': no chat_id")
                        continue
                    # As a reply to the post itself, so the person who tagged it sees which
                    # of several photos the bot means, and self-deleting so a busy chat is
                    # not left with a column of these.
                    sent = await api.send_message(
                        chat_id, f"🎯 {reason}",
                        reply_to_message_id=message_id, parse_mode=None,
                    )
                    if sent and "message_id" in sent:
                        # Only this notice is swept. Emphatically NO trigger_message_id:
                        # that would take the post along with it, and the post is somebody's
                        # painted model. Getting the hashtag wrong must not cost them their
                        # photo -- they still want it in the chat, and they will very likely
                        # re-tag it with the right quest.
                        schedule_bot_delete(
                            api, chat_id, [sent["message_id"]],
                            QUEST_REFUSAL_NOTICE_DELETE_AFTER, log, background_tasks,
                        )
                except Exception:
                    log(
                        f"[bot_listener] failed to answer a refused quest in '{entry}':\n"
                        f"{traceback.format_exc()}"
                    )

        async def _consume_stats_digests():
            while True:
                item = await stats_digest_queue.get()
                # Every consumer here runs under the same asyncio.gather as the polling
                # loop, so an exception raised out of one does not merely lose its own
                # item -- it takes the whole listener down. That is exactly what a
                # short item on this queue did in production (ValueError: not enough
                # values to unpack), killing the process for a level-up announcement.
                # The producers are fixed; this makes the loop survive the next one.
                try:
                    entry, text, parse_mode, photo = item
                except (TypeError, ValueError):
                    log(f"[bot_listener] dropping malformed stats digest item: {item!r}")
                    continue
                try:
                    chat_id = await _resolve_chat_id(telethon_client, entry, known_chat_ids, log=log)
                    if chat_id is None:
                        log(f"[bot_listener] dropping stats notification for '{entry}': could not resolve a chat_id for it")
                        continue
                    await send_stats_digest(api, chat_id, entry, text, parse_mode, photo, log=log)
                except Exception:
                    log(f"[bot_listener] failed to send a stats digest for '{entry}':\n{traceback.format_exc()}")

        async def _consume_dismissals():
            while True:
                chat_id, message_id = await dismiss_queue.get()
                # schedule_bot_delete already does the DISMISS_DELETE_AFTER wait via a
                # background task, so this loop isn't blocked from picking up the next
                # dismissal while one is still pending.
                schedule_bot_delete(api, chat_id, [message_id], DISMISS_DELETE_AFTER, log, background_tasks)

        async def _farm_returns_loop():
            """Recover farm completions after every restart and retry closed personal DMs.

            There is no in-memory timer per expedition: persisted timestamps are scanned
            immediately at boot and then once a minute, so downtime only delays a return
            notice and cannot strand it forever.
            """
            while True:
                await _pets_deliver_farm_returns(api, cfg.listener_allowed_chats, log=log)
                await asyncio.sleep(60)

        async def _daily_chatter_prize_loop():
            """Pay and announce yesterday's top three talkers, safe to run on every
            restart and on a tight interval: _pets_announce_daily_chatter_prizes is a
            no-op the moment a chat's payout for yesterday has already gone out (see its
            docstring), so polling hourly costs nothing beyond a cheap empty scan on every
            pass after the first.
            """
            while True:
                await _pets_announce_daily_chatter_prizes(
                    api, telethon_client, cfg.listener_allowed_chats, known_chat_ids, tz, log=log,
                )
                await asyncio.sleep(3600)

        async def _is_vote_admin(user: dict) -> bool:
            """Who may admit nominations, see live counts, and close the vote on the
            voting page -- reuses the same "chat admin or delegate" rule as every other
            moderation surface (_can_manage_chat). Takes the FULL Telegram user dict
            Telegram's signed initData verified, not just the id: _can_manage_chat's
            PRIVILEGED_MANAGEMENT_USERNAMES check needs the username too."""
            if not home_chat_ref:
                return False
            admin_chat_id = await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if admin_chat_id is None:
                return False
            return await _can_manage_chat(api, admin_chat_id, user, home_chat_ref)

        async def _is_vote_stats_admin(user: dict) -> bool:
            """Who may inspect the private subscriber/non-subscriber vote split.

            Unlike normal v1 moderation, delegated badge managers are intentionally
            excluded: this is limited to real chat administrators and Sultan.
            """
            if not home_chat_ref:
                return False
            admin_chat_id = await _resolve_chat_id(
                telethon_client, home_chat_ref, known_chat_ids, log=log,
            )
            if admin_chat_id is None:
                return False
            return await _is_chat_admin_or_privileged(api, admin_chat_id, user)

        async def _is_quest_moderator(user: dict) -> bool:
            """Who may accept or reject a quest submission.

            Three ways in, cheapest first: somebody an admin delegated with «Модераторы
            квестов» (a local file read), the hardcoded delegates (a string compare), and
            finally a chat administrator (a Telegram round trip).

            Wider than _is_vote_admin on purpose. Judging a painting is a different job
            from closing the weekly vote, and it needs a different -- larger -- set of
            people, which is the whole reason the delegated list exists.
            """
            if home_chat_ref and quests.is_moderator(
                home_chat_ref, user.get("id"), user.get("username")
            ):
                return True
            return await _is_vote_admin(user)

        async def _is_economy_admin(user: dict) -> bool:
            """Financial history: real chat admins and hardcoded owners, not delegates."""
            if not home_chat_ref:
                return False
            admin_chat_id = await _resolve_chat_id(
                telethon_client, home_chat_ref, known_chat_ids, log=log,
            )
            if admin_chat_id is None:
                return False
            return await _is_chat_admin_or_privileged(api, admin_chat_id, user)

        async def _is_vote_member(user: dict) -> bool:
            """Plain membership, for v1's subscription statistics (who joined since) and
            the game's page. Whether a ballot counts is _vote_eligibility's question.
            """
            if not home_chat_ref:
                return False
            admin_chat_id = await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
            if admin_chat_id is None:
                log("[bot_listener] /vote membership check: could not resolve the home chat.")
                return False
            user_id = user.get("id")
            if user_id is None:
                return False
            return await _is_chat_member(api, admin_chat_id, user_id)

        # Whose members may vote: Папка художников (VOTE_MEMBER_CHAT), or the home chat
        # itself when that setting is blank.
        vote_member_ref = getattr(cfg, "vote_member_chat", None) or home_chat_ref

        async def _vote_eligibility(user: dict) -> vote_eligibility.Verdict:
            """Who may cast a ballot -- in /vote, the arena and the nominations alike: a
            member of Папка художников for at least a day (see vote_eligibility). Its
            membership half is the snapshot a ballot records, so the ballot itself needs
            no second lookup."""
            return await _vote_verdict(
                api, telethon_client, vote_member_ref, user, known_chat_ids, log=log,
            )

        async def _announce_vote_winner(user: dict, poll, standings: list) -> None:
            """Hands the admin who just closed the vote a DRAFT of the results in their own
            DM -- the results text with Редактировать/Отправить/Отмена under it -- instead
            of announcing anything. Nothing reaches the chat until they press Отправить
            (see send_vote_results_draft and handle_vote_result_callback).

            `user` is whoever closed the vote, taken from the page's own verified identity
            rather than re-deriving "the admin" some other way. `standings` is poll.tally()
            IN FULL, best first: the text lists every admitted work, so slicing it to a
            podium anywhere upstream would silently drop most of the week from the message.

            The main chat is resolved HERE, where the Telethon session is at hand, and
            carried in the flow -- so that pressing Отправить later is a single Bot API
            send with nothing to look up first.
            """
            admin_chat_id = (
                await _resolve_chat_id(telethon_client, home_chat_ref, known_chat_ids, log=log)
                if home_chat_ref
                else None
            )
            # Into the Hall of Fame now, while the poll's photos are certainly still where
            # the poll keeps them -- "очистить" moves them into the archive. Off the event
            # loop (copies, thumbnails) and in the background, so the draft is not kept
            # waiting for the pictures.
            async def _keep_the_closed_vote():
                await asyncio.to_thread(_record_vote_in_hall, poll, standings, log)
                # The website's mirror picks the new contest up now, not at its next minute.
                if site_mirror is not None:
                    site_mirror.wake()
                # Then the zip, so it already holds the contest just recorded.
                if getattr(cfg, "backup_chat_id", None):
                    problem = await _send_history_backup(
                        api, cfg.backup_chat_id, f"после голосования {poll.poll_id}", log=log,
                    )
                    if problem:
                        log(f"[bot_listener] {problem}")

            hall_task = asyncio.create_task(_keep_the_closed_vote())
            background_tasks.add(hall_task)
            hall_task.add_done_callback(background_tasks.discard)
            await send_vote_results_draft(
                api, user, poll, standings, admin_chat_id, vote_result_flows, log=log,
            )

        async def _deliver_vote_board(user: dict, poll, path) -> None:
            """Sends the picture the cropping page just rendered to the administrator who
            pressed "Выгрузить картинку", in their own DM.

            Their Telegram id comes from the page's verified initData, and a DM to a user
            id needs no lookup -- but it does need them to have started the bot, which any
            administrator who has ever used /vote has. A failure here is reported back to
            the page rather than swallowed: the file is on disk either way and the page
            offers a link to it, so "не отправилось" is information, not a dead end.
            """
            await api.send_document_file(
                user["id"], path,
                caption="Итоги голосования одной картинкой. Файлом, чтобы Telegram не сжимал.",
            )

        async def _fetch_vote_avatar(user_id: int) -> bytes | None:
            """Current Telegram avatar for an author shown on the v1 collage."""
            file_id = await api.get_user_profile_photo(user_id)
            return await api.download_file(file_id) if file_id else None

        tasks = [
            _poll_loop(),
            _consume_summaries(),
            _button_counter_refresh_loop(api, home_chat_ref, log=log),
            # Unconditional, unlike the queue consumers below: its work comes off disk, so
            # it also has a restart's worth of overdue deletions to clear on the way up.
            _via_cleaner_loop(),
        ]
        # The vote and the Hall of Fame on strangerhands.com/competition, when the site's
        # address and token are set (site_mirror.py). Avatars through the ballot's own Bot
        # API callable; the chat's @username or id for links to the original posts.
        if site_mirror is not None and home_chat_ref:
            async def _mirror_chat():
                chat_id, username = await _cabinet_chat_ref(
                    telethon_client, home_chat_ref, known_chat_ids, log=log,
                )
                return username, chat_id

            mirror = site_mirror.mirror_from_env(
                home_chat_ref, avatar=_fetch_vote_avatar, chat=_mirror_chat, log=log,
            )
            if mirror is not None:
                tasks.append(mirror.run())
        if hall_available() and telethon_client is not None:
            tasks.append(curator_ingest.sync_loop(telethon_client, cfg.listener_allowed_chats, log))
        if game_open():
            # Both settle and announce the game's own clocks -- farm expeditions coming
            # home, yesterday's chatter prizes. With the game closed there is nothing for
            # them to settle and nobody who could spend what they paid out, so they are
            # left off rather than left spinning: an hourly scan of every tracked chat is
            # not free, and paying prizes into a shut game is worse than not paying them.
            tasks.append(_farm_returns_loop())
            tasks.append(_daily_chatter_prize_loop())
        else:
            log("[bot_listener] the game is closed: farm returns and chatter prizes are off")
        if figurine_ack_queue is not None:
            tasks.append(_consume_figurine_acks())
        if quest_submission_queue is not None:
            tasks.append(_consume_quest_submissions())
        if stats_digest_queue is not None:
            tasks.append(_consume_stats_digests())
        if dismiss_queue is not None:
            tasks.append(_consume_dismissals())
        if file_block_queue is not None:
            tasks.append(_consume_file_blocks())
        if quest_refusal_queue is not None:
            tasks.append(_consume_quest_refusals())
        if cfg.webapp_port:
            # PORT is set by the host (Railway does this automatically for any service
            # with public networking on); off when running locally without it, same as
            # every other optional piece here.
            def _attach_extra(app):
                # The arena rides on the same server, under its own prefix. It reuses
                # the questions that need a Telegram client and shares nothing else
                # -- v1 keeps its own routes, its own storage and its own rules.
                # Each page is mounted only if its own modules loaded. A missing one
                # costs the voting page its routes, not the whole web server -- and the
                # voting page is what /vote runs on.
                if arena_available():
                    arena_web.attach(
                        app, cfg, home_chat_ref or "", _is_vote_admin,
                        eligibility=_vote_eligibility, log=log,
                    )
                # Vote v3 (the nominations test), under the voting page's own admin
                # check. Caught here as well as guarded at import: this runs inside
                # vote_web.create_app, and an exception escaping it would take the server
                # -- and /vote with it -- down, where a missing /vote3 page costs nothing.
                if nominations_available():
                    try:
                        nominations_web.attach(
                            app, cfg, home_chat_ref or "", _is_vote_admin, log=log,
                            avatar=_fetch_vote_avatar, eligibility=_vote_eligibility,
                        )
                    except Exception:  # noqa: BLE001
                        log("[bot_listener] the nominations page (/vote3) was not mounted; "
                            "/vote is unaffected:\n" + traceback.format_exc())
                # The Hall of Fame site, under its own guard for the same reason as v3.
                # Avatars through the same Bot API callable the ballot uses; the chat's
                # @username / id for links to the original posts, resolved on first use.
                if hall_available():
                    async def _hall_chat():
                        chat_id, username = await _cabinet_chat_ref(
                            telethon_client, home_chat_ref, known_chat_ids, log=log,
                        )
                        return username, chat_id

                    try:
                        hall_web.attach(
                            app, home_chat_ref or "", log=log, avatar=_fetch_vote_avatar,
                            chat=_hall_chat, bot_username=bot_username,
                        )
                    except Exception:  # noqa: BLE001
                        log("[bot_listener] the Hall of Fame (/hall) was not mounted; "
                            "/vote is unaffected:\n" + traceback.format_exc())
                # The pet game's own page. It needs one thing the other two don't: the
                # player's live chat XP, because the coin balance is derived from it and
                # nothing in that game can be priced without it. Resolving that needs the
                # Telethon client and the timezone, both of which live out here, so it goes
                # in as a callable exactly like the membership check does.
                async def _resolve_pet_player(user: dict):
                    if not home_chat_ref:
                        return None, None
                    return await _pets_context(telethon_client, home_chat_ref, tz, user, log=log)

                async def _fetch_pet_photo(file_id: str):
                    return await _pets_download_media(api, file_id, log)

                async def _save_pet_photo(user_id, data: bytes):
                    """Bytes from the page -> a Telegram file_id.

                    Sent to the player's own chat with the bot: Telegram only mints a
                    file_id for a picture it has actually delivered somewhere, and the
                    owner's DM is the one place that is not noise -- they get their new
                    portrait back as a receipt.
                    """
                    return await _pets_upload_photo(api, user_id, data, log=log)

                async def _send_quest_feedback(user_id, title: str, note: str):
                    """Deliver a rejection reason where the player will actually see it."""
                    await api.send_message(
                        user_id,
                        "🎯 Вам прислали обратную связь по квесту "
                        f"«{title}»:\n\n{note}",
                        parse_mode=None,
                    )

                async def _send_web_quest_completion(row: dict):
                    await _send_quest_completion(api, row, log)

                async def _send_birthday_greeting(celebrant, greeter_name: str,
                                                  gold: int, xp: int):
                    """Tell the celebrant somebody just wished them a happy birthday.

                    Their own DM, because it is addressed to them personally and the group
                    would get one of these per well-wisher. A bot cannot write to somebody
                    who has never opened its chat, so this may simply fail -- the greeting
                    is already paid and stored by then, and pets_web logs and moves on.
                    """
                    reward = f"\n\n+{gold} золота" + (f", +{xp} опыта" if xp else "")
                    await api.send_message(
                        celebrant,
                        f"🎂 Вас поздравил {greeter_name} на арене." + reward,
                        parse_mode=None,
                    )

                async def _mark_web_quest_reviewed(submission, accepted, reviewer_name):
                    """A verdict reached in the Mini App marks the work dealt with in the
                    chat and in every moderator's alert, exactly as one reached in the bot
                    does -- the two review surfaces must not leave different traces."""
                    await mark_quest_submission_reviewed(
                        api, home_chat_ref or "", submission, accepted, reviewer_name,
                        log=log,
                    )

                async def _send_web_support_pledge(pledge: dict):
                    """A pledge left in the Mini App reaches the owner the same way one
                    left in the bot does -- same message, same best-effort delivery."""
                    await _notify_support_owner(
                        api, telethon_client, pledge, known_chat_ids, log=log,
                    )

                if pets_web is None:
                    log("[bot_listener] the game's Mini App is not being served: "
                        + (GAME_IMPORT_ERROR or _game_down_reason(False)))
                else:
                    pets_web.attach(
                        app, cfg, home_chat_ref or "",
                        is_member=_is_vote_member,
                        # Quest review only -- a WIDER gate than the voting page's, and
                        # deliberately so: reviewing a painting is "does this look like NMM",
                        # which any trusted painter can do, while closing a vote is not.
                        is_admin=_is_quest_moderator,
                        is_economy_admin=_is_economy_admin,
                        resolve_player=_resolve_pet_player,
                        fetch_photo=_fetch_pet_photo, save_photo=_save_pet_photo,
                        quest_feedback=_send_quest_feedback,
                        quest_completion=_send_web_quest_completion,
                        birthday_notify=_send_birthday_greeting,
                        support_notify=_send_web_support_pledge,
                        quest_reviewed=_mark_web_quest_reviewed,
                        log=log,
                    )
                # /poststats too, but only when a token is actually configured -- see
                # config.py's post_stats_access_token docstring for why an unset token
                # means "don't mount the route" rather than "mount it wide open". Unlike
                # the two above, it needs no admin/membership callables: it isn't a
                # Telegram Mini App, and reuses THIS process's already-connected
                # telethon_client rather than opening a session of its own.
                if cfg.post_stats_access_token or cfg.post_stats_scoped_tokens:
                    post_stats_web.attach(app, telethon_client, cfg, log=log)

            tasks.append(
                vote_web.run_web_server(
                    cfg, home_chat_ref or "", _is_vote_admin, cfg.webapp_port,
                    announce=_announce_vote_winner, log=log, is_member=_is_vote_member,
                    eligibility=_vote_eligibility, is_stats_admin=_is_vote_stats_admin,
                    export=_deliver_vote_board, avatar=_fetch_vote_avatar,
                    attach=_attach_extra, bot_username=bot_username,
                )
            )
        else:
            log("[bot_listener] PORT is not set -- the voting page is not being served.")
        await _supervise_service_tasks(tasks)


async def main():
    cfg = load_config()
    if not cfg.telegram_bot_token:
        raise ChatSummaryError("TELEGRAM_BOT_TOKEN is not set -- see .env.example.")
    tz = resolve_tz(None)

    from telethon import TelegramClient

    client = TelegramClient(build_session(cfg), cfg.api_id, cfg.api_hash)
    await client.start()
    try:
        await run_bot_listener(cfg.telegram_bot_token, cfg, tz, client, log=print)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ChatSummaryError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        sys.exit(130)
