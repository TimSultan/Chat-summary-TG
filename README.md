# Chat Summary TG

Reads all messages from a specific Telegram chat you're a member of, for a specific day,
and produces a markdown digest of the main topics discussed that day — grouping a whole
back-and-forth (even if 20 people piled on) into one entry with its key points and
conclusion, if the conversation reached one. Small talk, spam, and low-content threads
are filtered out.

Logs into Telegram as **you** (via [Telethon](https://docs.telethon.dev)), not a bot, so it
can read history of any chat you're already in — including messages from before the tool
existed.

## Setup

1. Install dependencies:

   ```
   pip install -r requirements.txt
   ```

2. Get Telegram API credentials from https://my.telegram.org/apps (log in with your phone
   number, create an app, copy the `api_id` and `api_hash`).

3. Get an OpenAI API key from https://platform.openai.com/api-keys.

4. Copy `.env.example` to `.env` and fill in `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and
   `OPENAI_API_KEY`.

## First run / login

The first time you run the tool it will ask for your phone number, then a login code sent
to your Telegram app, and your 2FA password if you have one set. This creates a local
session file (named by `TELEGRAM_SESSION` in `.env`, default `tg_summary_session.session`)
so you won't have to log in again. **Keep that file private** — it's equivalent to being
logged into your account.

## Usage: desktop window (`gui.py`)

```
python gui.py
```

A small window with a model picker on top and three tabs:
- **Model** dropdown — pick from `RECOMMENDED_MODELS` in `config.py` (editable, so you
  can type any future model string too). Applies to both tabs below.
- **Generate Summary** — fill in chat / date / optional user filter / optional timezone,
  click Generate. Progress and errors show in the log pane at the bottom; "Open Output
  Folder" opens the saved `.md` once it's done.
- **Live Listener** — Start/Stop the mention-triggered auto-reply bot (see below) without
  a terminal.
- **History** — every question the listener has answered: who asked, in which chat,
  when, and a preview of the question. Double-click a row (or "Open Answer") to open the
  full answer in its own file rather than cramming it into the list. Refreshes every 5
  seconds while the window is open.

First use pops up plain dialog boxes for the phone number / login code / 2FA password
instead of a terminal prompt. The Generate Summary and Listener tabs share one Telegram
session, so only one can run at a time.

## Usage: CLI digest (`main.py`)

```
python main.py --chat "My Group" --date 2026-07-08
python main.py --chat @some_channel --date yesterday
python main.py --chat -1001234567890 --date today --tz Europe/Istanbul

# date ranges
python main.py --chat "My Group" --date 2026-07-01:2026-07-08
python main.py --chat "My Group" --date last7days

# what did one person talk about?
python main.py --chat "My Group" --date last7days --user @some_user
```

- `--chat` — the chat's `@username`, numeric ID, or a substring of its title (if
  ambiguous, the tool lists all matching chat titles so you can be more specific).
- `--date` — `YYYY-MM-DD`, a `YYYY-MM-DD:YYYY-MM-DD` range, `today`, `yesterday`,
  `last7days`, or `last30days` (default: `today`).
- `--user` — restrict the summary to what one participant discussed (matched by
  `@username` or a substring of their display name). The full transcript is still used
  for context, but the summary only covers topics that person raised or actively took
  part in.
- `--tz` — IANA timezone for defining calendar days, e.g. `Europe/Istanbul` (default:
  your system's local timezone).
- `--model` — override the model from `.env` for this run (e.g. `gpt-5.4-mini`,
  `gpt-5.5`, `gpt-5.4-nano` -- see model choice below).
- `--output-dir` — where to write the markdown file (default: `output/`).
- `--force` — ignore the cached transcript and re-fetch every day fresh from Telegram
  -- see caching below.

Output is saved to `output/<chat title>[_user]_<date(s)>.md`.

## Usage: live command-triggered replies (`listener.py`)

Run `python listener.py` and leave it running (a terminal, `screen`/`tmux` session, or a
background service). While it's running, any message in an allowed chat containing the
trigger keyword (default `/summary`) gets a themed summary reply — sent as **you**, in
that chat. Works like a slash-command: no @mention or reply-to-you needed, from anyone,
including yourself:

```
/summary что обсуждали сегодня
  -> replies with today's chat topics, in Russian

/summary сообщения @some_user за сегодня
  -> replies with what @some_user talked about today
```

The listener never re-triggers on its own generated replies (tracked by message ID),
even though a reply's text will often contain the trigger keyword itself.

The rest of the request text is parsed by the LLM (mixed languages, relative dates like
"сегодня" / "вчера", and an optional target user are all handled), so past the trigger
keyword itself there's no fixed syntax — phrase it naturally.

**Anti-spam behavior:**
- **One specific day only** — a request spanning more than one day (e.g. "this week",
  "last 7 days") is refused with a short notice ("Сводка выдается Только за 1 конкретный
  день и юзера") instead of being processed, regardless of whether it's a whole-chat or
  per-user question. This applies to the listener only -- `main.py`/`gui.py` still
  support date ranges for your own generated reports.
- **FIFO queue instead of cooldown rejection** — every accepted summary enquiry is
  retained and answered in arrival order. The first starts immediately; after one
  enquiry finishes, the worker waits `SUMMARY_QUEUE_DELAY_SECONDS` (default 20) before
  starting the next. Bursts are delayed rather than discarded.
- **Impression fallback** — a request containing `впечатление` about one person, with no
  explicit date, starts with today. If that person has fewer than 15 matching messages
  today, yesterday is prepended and the impression uses both Moscow calendar days.
  If the combined two-day total is still below 15, the bot replies that the user was not
  active during those days instead of asking the model to invent an impression. Explicit
  periods such as `сегодня` or `за вчера` are always respected as written.

**Before running this against real chats**, set `LISTENER_ALLOWED_CHATS` in `.env` to a
comma-separated allowlist of chats (by `@username`, exact title, or numeric ID). Without
it, the listener will respond to *anyone* who mentions you in *any* chat you're in,
spending your OpenAI budget on their requests — fine for a private group with people you
trust, risky in a large/public one.

### Self-deleting replies take the command with them

On-demand replies clean themselves up so a chat for posting work doesn't turn into a
scrollback of lookups. **The command that asked for the reply is deleted along with it**,
at the same moment — a reply disappearing on its own would otherwise leave the `/stat`
line behind, quoting an answer that no longer exists.

The timers (`listener.py`, top of file):

| constant | delay | applies to |
| --- | --- | --- |
| `STATS_DELETE_AFTER` | 300 s (5 min) | `/top`, `/stat`, `/tree`, `/shop`, `/coins`, `/buy`, and their error notices |
| `ERROR_DELETE_AFTER` | 10 s | short rejection notices, such as the one-day limit |
| `BLOCKED_FILE_NOTICE_DELETE_AFTER` | 30 s | the "files only in DMs" notice left after a deleted attachment |
| `DISMISS_DELETE_AFTER` | 1 s | a 👍 on something the bot sent — a "get rid of this" tap |

Two things are deliberately left out of the sweep:

- **Scheduled posts never self-delete** — the 10:00 morning digest, the planting
  announcement, and level-up announcements stay in the chat. They are the standing record;
  a test in `tests/test_tree.py` guards this.
- **Dismissals pass no command** — a 👍 reaction is not a message of the user's, so there
  is nothing to take with it, and guessing would delete something unrelated.

Deleting someone else's message needs delete rights, so **the bot has to be an admin** in
the chat for the command half of the sweep to work. Without them, `deleteMessage` fails,
`bot_api.delete_message` swallows the error, and the bot removes only its own reply —
exactly the old behavior, never a crashed handler.

### Archives and 3D models are deleted on sight

The chat is for finished work, not for passing files around, so an attachment whose
filename ends in `.zip`, `.7z`, `.rar`, `.stl`, `.obj` or `.glb`
(`BLOCKED_FILE_EXTENSIONS`, top of `listener.py`) is deleted the moment it arrives, and
the bot posts one line naming the sender:

> @user, пересылка файлов разрешена только в личке. Спасибо за понимание.

Details worth knowing:

- **The notice self-deletes after 30 seconds** (`BLOCKED_FILE_NOTICE_DELETE_AFTER`) —
  long enough for the sender to read why their file went, short enough that the rule
  doesn't pile up in the chat one copy at a time. It takes no command with it the way
  `/stat` replies do: the message that prompted it is the file, already deleted.
- **Groups named in `LISTENER_ALLOWED_CHATS` only.** Never in a DM (the notice tells
  people to use one), and never in some other chat your account happens to be in.
- **One notice per album.** Ten `.stl` files dragged in at once arrive as ten messages;
  all ten go, the sender is told once.
- **Filename, not mime type.** Telegram hands most of these over as a generic
  `application/octet-stream`, so the name carried on the document is the only thing that
  tells a `.stl` from any other blob. Compressed photos and videos have no filename at all
  and can never match, so a `#япокрасил` post is untouched.
- **The bot must be an admin with delete rights.** Your personal session is the one that
  sees every message and spots the file, but the delete and the notice are handed to the
  bot account (`file_block_queue`), same split as the figurine reactions. Without
  those rights `deleteMessage` fails silently and only the notice appears.

`tests/test_blocked_files.py` pins which attachments match and how the sender is
addressed (an `@username` when there is one, a `tg://user` mention link when there isn't).

### ✍️ deletes a message, for the moderator

When **@sultan_kembayev** reacts **✍️** to any message in a chat named in
`LISTENER_ALLOWED_CHATS`, the bot deletes that message (`handle_moderator_reaction`). Who
may do it is `REACTION_DELETE_USERNAMES`, kept separate from the badge-menu delegates on
purpose — deleting anybody's message is its own power.

- Only **adding** ✍️ counts. Telegram resends the whole reaction set on every change, so a
  ✍️ that was already there, or one being taken away, deletes nothing.
- Nobody else's ✍️, and no other emoji, ever deletes anything. An anonymous admin reacts
  as the chat rather than as a person, so it is ignored too.
- It runs on the bot account: the bot must be an **admin with delete rights**, because
  Telegram only sends reaction updates (`message_reaction`, requested in `getUpdates`'
  `allowed_updates`) to a bot that administers the chat. Telegram also refuses to let a bot
  delete messages older than 48 hours; that failure is swallowed like every other delete.
- Deleting a `#япокрасил` post this way does not take its figurine credit back — use
  `/deletepokras` for that, as before.

### Banning somebody (`/banuser`)

`/banuser @username` is the owner's alone (`BAN_USERNAMES`, `sultan_kembayev`); anybody
else gets silence in a group and one line in the DM. Typed in the DM it bans from the main
chat, typed in a group it bans from that group. Instead of a @username it takes a name
(`/banuser Courtney Hernandez`, for accounts with no @username — most spam accounts), a
reply to the person's message (in the DM: a reply to a message forwarded from them; when
their privacy hides the account, the forward's name is searched), or their numeric id.
A @username is looked up exactly — Telegram via the userbot first, then the people who
started the bot, then the chat's stats. A name is searched among the chat's members via the
userbot (the only source that knows an account that never wrote in the chat), then the
people who started the bot, then the stats; one word without `@` is tried both ways. When
a name fits several people the bot lists them as buttons (`без ника · id …` for those
without a @username) and asks about the one picked. The bot then asks once, «Забанить Имя
(@ник) в основном чате?», with the name and @username as Telegram has them now, warning when
that @username is no longer the one typed. An administrator, or somebody already banned, is
said so rather than asked about. Once the ban lands the chat gets one line, «🚫 Бан: Имя».

**In reply, in the group, it does not ask:** `/banuser` as a reply to the person's own
message bans at once, deletes the command and posts «🚫 Бан: Имя» in the chat. If the ban
cannot happen (an administrator, already banned, the bot lacks the right) the bot answers
under the command and leaves it in place.

The ban keeps their messages (`revoke_messages` off: it would delete every work they
posted). `/unbanuser` (same targets; a name is searched among the chat's banned) lifts a
ban without asking and never kicks a current member.

Anybody else typing `/banuser` in a group (in reply, or with a name) gets a fake ban as a
joke — one of `BAN_JOKES` at random, bans nobody, at most one per person per chat a minute.
The bot needs the **ban users** admin right in that chat.

### The bot talks back (`banter.py`)

In a chat named in `LISTENER_ALLOWED_CHATS`, a message that @mentions the bot or says
«бот» as a word (бота, боту, ботом, ботяра…; never «работа», «робот» or «ботинок») gets
one short, rude, passive-aggressive reply under it. Swearing is allowed; emoji are not
(the prompt forbids them and the code strips any that slip through). Hits on looks,
health, money, nationality, religion or orientation stay off-limits.

- **Not at once:** the reply waits for a random 2–5 more messages in the chat
  (`banter.WAIT_MESSAGES`; any message from a person counts, commands too, bots do not).
  A chat that goes quiet gets it anyway after 10 minutes (`banter.MAX_WAIT_SECONDS`).
  Only then does the bot read the last 20 messages (`banter.CONTEXT_MESSAGE_COUNT`,
  straight from Telegram through the userbot), so the reply is about what is being said.
- **One answer back:** the first Telegram Reply to that line gets one more line, after
  the same kind of wait: the bot's last word. A second reply, or a reply to the last word,
  gets nothing.
- **Then quiet:** an exchange starts a cooldown for that chat of a random 2 to 5 hours
  (`banter.COOLDOWN_SECONDS`); mentions during it are ignored. When the reply could not
  be written (OpenAI or Telegram failed), the next mention may try again after a minute.
- Forwards, other bots and posts sent via a bot never trigger it, and neither do commands.
- It needs the bot's privacy mode off, like everything else that reads ordinary group
  messages. The cooldown and the waiting reply live in memory, so a restart starts every
  chat afresh.
- It runs as a background task: writing the reply never holds up other commands. If the
  userbot cannot read the history within 15 seconds, the reply is written from the
  message alone.

### Turning the game off (`GAME_ENABLED`)

The pet game and the chat share one process, so the game's code sits in the chat's memory
whether or not anybody plays. `GAME_ENABLED` closes the game without deleting a line of it,
and **quests keep running in full**.

```
GAME_ENABLED=0     # on the host, then restart
```

It defaults to **on**, because the default here is the deployment's business rather than
the repository's — the same call `STATS_ENABLED` makes. Nothing touches the stores, so
switching back returns every creature, coin, ticket and scroll exactly where its owner
left it.

What it costs and what it saves, measured with `tracemalloc` against this tree:

| | Python objects held |
|---|---|
| everything loaded | ~91 MB |
| `GAME_ENABLED=0` | ~74 MB |

Effectively **all** of that difference is `pets_web.py`, which builds the Mini App's entire
HTML/CSS/JS as module-level strings. Nothing else is worth skipping: `pets`, `pets_combat`,
`pets_dungeon` and the catalogues are pulled in by `quests` regardless, and `casino` and
`pets_updates` come free with `pets_ui`. So the switch does exactly one structural thing —
it does not import `pets_web` — and everything else it does is behaviour.

What still works with the game closed:

- **Quest submission.** A painted post with `#quest_…` is recorded exactly as before.
- **Moderator alerts.** They still arrive; the «🖥 Проверить в вебе» button is simply not
  offered, because nothing is serving that route. «📲 Проверить в Telegram» stays.
- **Review, accept, reject, and the moderator list** — `QUEST_MODERATION_ACTIONS` in
  `bot_listener.py` is the exact allow-list, and it is deliberately much narrower than the
  pause's `PAUSE_SAFE_PET_ACTIONS`: a pause lasts a deploy and keeps navigation open, a
  close is indefinite and must not advertise a game nobody can open.
- **Farm tickets and painting scrolls** are still granted for `#япокрасил` posts. They cost
  one small write, and dropping them would quietly rob everybody who paints while the game
  is shut.

What stops:

- `/arena`, `/pet`, `/duel`, `/testfight`, `/arenanews` and every play button answer
  «Арена сейчас закрыта. Квесты работают как обычно…» — a different message from the
  «чиню» one a genuinely broken game gives, because one is a decision and the other is a
  bug (`GAME_CLOSED_NOTICE` vs `GAME_UNAVAILABLE_NOTICE`).
- The Mini App is not served at all.
- The farm-returns and daily-chatter-prize loops do not run — there is nothing to settle
  and nobody who could spend what they paid out.

Two things it deliberately does **not** touch: the weekly `#итогинедели` vote (`/vote`,
`/vote2`) is a separate feature behind its own guard, and none of the stored progress is
altered, so switching it back on returns everybody's creature, gold and tickets untouched.

`tests/test_game_switch.py` pins the saving itself (in a fresh interpreter — a module
cannot be un-imported) and the promise that came with it: quest moderation survives.

### `/admin` — every management command in one panel

The management commands are deliberately missing from Telegram's ☰ menu: publishing
`/badge` and `/deletepokras` to all 190 members invites a wave of «нужны права
администратора». The cost of that is that they are invisible to the people who *are*
allowed to use them. `/admin` (`admin_menu.py`) is the other half — unadvertised,
DM-only, and gated on being an administrator of the home chat or a hardcoded delegate
(`PRIVILEGED_MANAGEMENT_USERNAMES`).

```
/admin
```

> 🛠 **Панель администратора**
>
> **Рассылка** — `/broadcast` · `/vote люди`
> **Чат и посты** — `/send` · `/preview` · `/buttons` · `/viacleaner`
> **Голосования** — `/vote` · `/vote2` · `/vote3` · `/backup` · `/votelog` · `/raters`
> **Участники** — `/badge` · `/badgeadmin` · `/weekwinner` · `/deletepokras` · `/banuser` · `/unbanuser`
> **Дерево** — `/plant` · `/plantreminder` · `/replant`
> **Игра** — `/arenanews`

Details worth knowing:

- **«🛠 Админка» opens it from the screens an admin already looks at**: the bottom of an
  administrator's `/vote` panel, and the personal cabinet (`/start`, `/cabinet`, any
  unrecognised DM) of the owner and of every chat administrator the bot has seen in an
  administrator list since its last restart (`_SEEN_CHAT_ADMIN_IDS`: drawing the button
  costs no Telegram call, so a fresh restart shows it to the owner only until the first
  admin check). It sends the panel as a **new** message, leaving the `/vote` status or the
  balance where it was, and a refusal is a new message too — never a redraw of the screen
  the button sat on.

- **It is an index, not a new permission.** Every button ends in the very handler the
  typed command runs, and that handler checks the same rights again on its own. Nothing
  here has its own copy of «post to the chat», which is what keeps the panel from
  drifting from the commands within two releases.
- **The legend names every command in full**, not just the buttons. These all still work
  typed, and an admin who learns the spelling here stops needing the panel — a better
  outcome than a panel nobody can work without.
- **Three kinds of button, and the kind is not a style choice.**
  - `open` presses straight through, and is reserved for actions whose whole effect is a
    screen in the admin's own DM. A misclick costs them one message on their own screen.
  - `ask` sends a force-reply and runs the command with whatever comes back — `/send`,
    `/weekwinner`, `/deletepokras`, `/banuser`, `/unbanuser`, `/arenanews`. The prompt is consumed once, so a second
    reply to it cannot post to the chat twice.
  - `confirm` asks «точно?» first. Everything that writes into the group or resets
    something shared is one of these: `/plant`, `/plantreminder`, `/replant`. One stray tap
    may not post an invitation to 190 people or start the tree over.
- **Adding an action is one entry** in `admin_menu.ACTIONS` plus one branch in
  `bot_listener._run_admin_action`; `tests/test_admin_menu.py` fails if you add the first
  without the second, and asserts by name which actions must stay behind a confirmation.

`tests/test_admin_menu.py` pins the catalogue, the gate, that an `open` button reaches its
handler, that a `confirm` button does *not* on the first press, and that an `ask` prompt is
answered exactly once and only by the person it was asked of.

### ViaCleaner — inline-bot posts are swept up after a delay

A message posted through an inline bot — the ones Telegram labels **«via @…»** — is useful
for about as long as it takes to look at it, and a chat that collects them stops being
readable to anybody scrolling back. ViaCleaner (`via_cleaner.py`) leaves each one standing
for a set time and then deletes it.

Settings live in a menu, in the bot's DM:

```
/viacleaner          (or /via)
```

> 🧹 **ViaCleaner**
>
> Удаляет сообщения, отправленные через инлайн-ботов — те, что помечены «via …». Обычные
> сообщения, ответы и пересылки не трогает.
>
> Чат: **Единый Чат Художников**
> Сейчас: **включён**
> Удаляет через: **5 минут**
>
> ⏹ Выключить · ⏱ Задержка: 5 минут

Details worth knowing:

- **It is off until somebody turns it on.** A bot that silently starts deleting messages
  the day it is deployed is a bot that gets removed from the chat.
- **The delay is the feature.** Deleting instantly reads as censorship — the person who
  sent it never sees their own result. «Сразу» is on the menu (`DELAY_CHOICES`: сразу,
  1 минута, 5 минут, 15 минут, 1 час, 3 часа, 24 часа) but the default is five minutes.
- **DM-only, administrators only**, like `/badge` and `/badgeadmin`. The menu is not
  published in the ☰ menu for the same reason those aren't.
- **Pending deletions survive a restart.** They live in `via_cleaner.json` on the
  persistent volume, not in an in-memory timer — a deploy is exactly when a batch of them
  is most likely to be waiting, and losing those would mean via-messages surviving for
  ever purely because they were lucky about their timing.
- **Two observers, one queue.** Your personal session sees every via-message; the bot sees
  them too whenever its privacy mode is off. Both call `via_cleaner.remember`, which
  de-duplicates on (chat, message id), so one of the two halves being down doesn't stop
  the cleaning. The deletion itself is always the bot's.
- **The bot must be an admin with delete rights** — `deleteMessage` fails silently
  without them, and the menu says so while the cleaner is on.
- **Switching it off cancels what was already queued**, and shortening the delay re-times
  it. Somebody who turns this off is asking for messages to stop disappearing, not for a
  few more to go five minutes later.
- **Anything Telegram will no longer delete is given up on.** Past roughly 48 hours
  (`PENDING_EXPIRY_SECONDS`) there is nothing to retry, so the entry is dropped instead of
  failing on every sweep for ever.

`tests/test_via_cleaner.py` pins the detection (and, more importantly, that an ordinary
message never matches), that a scheduled deletion survives a restart and is never queued
twice, and that every button in the menu changes what it says it changes.

### XP, levels, coins, and badges

`/top today|week|month|year|all` ranks tracked members by XP. The existing activity
formula is unchanged; only its user-facing name changed from points to XP. `/top week`
also shows the member with the largest positive XP change compared with the preceding
seven-day window.

**Chat XP belongs to the chat.** It is computed only from what members write and post
(`stats.UserStats.xp`), and nothing in the game writes to it: coins are *derived* from XP
(`economy.balance`), never the other way round, and a payment is made in coins
(`economy.grant_once`, `admin_grant.py --gold`). XP handed out as money puts the recipient
at the top of `/top` and `/stat` and cannot be told apart from XP somebody earned. One such
grant — 10,000,000 XP to london_leads, re-applied on every start so even `admin_xp.py`
could not make its removal stick — is converted once at start-up into the 2,000,000 coins it
stood for (`economy.retire_xp_grant`, idempotent, never pays twice). `admin_xp.py` remains
the tool for any other grant; the resource panel's "XP сервера" is for correcting a total,
not for paying people.

A bare `/stat` finds the requester by their **Telegram id** first, then by @username, then by
display name (an exact match before a partial one), so a member without a username is never
shown somebody else's card because their name happens to be part of it.

`/stat [username]` shows all-time XP plus three **independent** progression tracks. They
were split apart deliberately: a single ladder gated on XP *and* figurines at once meant
a member who chatted constantly but painted nothing, and a member who painted constantly
but rarely posted, were both frozen at the bottom forever. Now everybody always has at
least one bar moving.

**🧩 Уровень — chat level.** Scored on **all-time XP** and **never reset**, with no figurine
requirement. A `25 × n^1.6` curve with **no top**. A progress bar shows position inside the
current level **without** printing the target, so the old "don't reveal the next requirement"
rule still holds. Rank, coins and the level all read the same all-time XP number.

Seventeen names (`CHAT_LEVEL_TIERS`). Every five levels up to 40, where newcomers need
frequent milestones, then in widening bands:

| from level | name | from level | name |
|---|---|---|---|
| 1 | 🌱 Новенький | 46 | 🏛️ Столп чата |
| 6 | 💬 Болтун | 58 | 📜 Летописец |
| 11 | 🗣️ Голос чата | 72 | 🧙 Аксакал |
| 16 | 📣 Заводила | 90 | 🐉 Древний дух чата |
| 21 | 🎙️ Старожил | 112 | 🌌 Живая история |
| 26 | 🔥 Душа чата | 140 | 👑 Патриарх ЕПХ |
| 31 | ⚡ Легенда общения | 175 | 🗿 Монумент ЕПХ |
| 36 | 🌟 Хранитель чата | 220 | 🌋 Титан чата |
| | | 280 | ♾️ Вечный |

The names used to stop at 🌟 Хранитель чата (level 36), which the top 5% of members reached
in about two and a half months — after that the whole core of the chat read the same name
for good. Measured on this chat's rates, the level after a given time is:

| | 1 month | 3 months | 6 months | 1 year | 2 years | 3 years |
|---|---|---|---|---|---|---|
| busiest (299 XP/day) | 39 | 78 | 121 | 188 | 290 | 374 |
| p95 (103) | 20 | 40 | 62 | 96 | 149 | 192 |
| p90 (68) | 15 | 31 | 47 | 74 | 115 | 148 |
| p75 (12) | 5 | 10 | 16 | 25 | 38 | 50 |
| median (2.8) | 2 | 4 | 6 | 10 | 15 | 20 |

so the busiest member reaches ♾️ Вечный in about two years and a p95 member in about five,
while everyone keeps passing a new name every few months. The first eight bands are exactly
what they were, so nobody's name went down when the rest were added.

The level used to be scored on a calendar-quarter **season**. The first quarter boundary
(1 October 2026) dropped every member back to level 1–3 overnight with nothing in the chat
explaining why — a level that silently falls reads as broken, and it was reported exactly
that way. Seasons were removed rather than announced: the first forty levels cost what they
always did (the p95 member, ~103 XP/day, reaches level 40 in about three months), so
switching to all-time XP lowered nobody, and with no cap the most active members keep
moving instead of freezing at the top; each level costs a little more than the last, so
the climb slows down on its own.

Only a **tier** change (every five levels) is tracked as a milestone, not each level, and
chat-level promotions are not announced at all (see below).

**🎨 Звание — painter rank.** Gated on figurines alone. The original seven stop at 50, which
a steady painter reaches within a year; six more continue in wider steps so the top is a
career rather than a season. The first seven are unchanged, so nobody's rank went down — a
painter already past 75 is announced once, the next time their rank is observed:

- 🩶 Серый новичок — 0 figurines
- ⚪ Ученик грунта — 3
- 🖌️ Подмастерье кисти — 5
- 💨 Укротитель аэрографа — 10
- 💧 Повелитель проливок — 20
- 🏛️ Мастер витрины — 35
- 👑 Легенда покраса — 50
- ✨ Магистр лессировок — 75
- 🪞 Чародей NMM — 100
- 🔆 Заклинатель свечения — 150
- 🏆 Гроссмейстер кисти — 200
- 🐉 Живой классик — 300
- ♾️ Бессмертная кисть — 500

**Репутация — standing.** Tiers: Пока тихо → 🌿 Замеченный → 👏 Уважаемый → 🤝 Опора чата →
🏅 Легенда сообщества. Three inputs:

| source | rate |
| --- | --- |
| weekly contest win | **10** each |
| administrator-awarded custom badge | **5** each |
| automatic badge **level** held | **1** each, capped at **19** |

The first two are peer-granted and cannot be moved by posting — that is the anti-grind
core, and it still is. The third is the one self-earned input, added so a member nobody
has handed anything yet still has a reputation that moves. **Nothing from the game counts.**

There used to be a fourth input, a point per 20 coins *received* from another member.
Member transfers existed for one afternoon in July 2026; from 26 August the arena wrote the
5% it takes from a duel's loser into the same `received` field, so the point quietly became
"coins won in fights". One win over a rich player was worth thousands of reputation, which
is why a few arena regulars sat far above everybody else. The input is gone; the coins stay
in the winner's balance.

A badge is worth **one point per level**: `📅 Завсегдатай 3` is three points, `💬 Собеседник 5`
five. Those levels never run out, so the medal total is capped at **19**
(`REPUTATION_MEDAL_LEVEL_CAP`), one short of two contest wins — grinding can never outrank
being valued by the chat.

Custom badges and contest wins are **excluded** from the per-level count: they already
score 5 and 10, and adding a point would pay twice for one medal.

Reputation is **derived, never stored** (`economy.reputation_for`) — it is recomputed from
the badge/contest/ledger stores on every `/stat`. Changing a rate therefore updates
everybody at once on deploy, with no migration or backfill step.

A promotion on either the chat level or the painter rank is announced once, tracked per
track so progress on one never suppresses the other. The stored level state from before
the split is discarded rather than compared against, which silently re-baselines every
existing member — otherwise the rollout would announce a promotion for the whole chat at
once.

### ЕПХ Дерево — the chat's shared progression

One tree the whole chat grows together (`tree.py`). Unlike every other ladder here it is
not per-member: all XP earned in the chat pools into a single height, so a quiet member's
few points move the same tree as the loudest member's. It is the one score nobody
competes on.

Calibrated against the chat's own measured output rather than guessed — over a 34-day
window the whole chat produced **~3,600 XP/day**. At 200 XP per millimetre and a 20 m
ceiling that is ~18 mm a day, and the final stage lands just under three years out:

| | after | stage |
|---|---|---|
| 1 day | 1.8 cm | 🌰 Семечко |
| 1 month | 54 cm | 🪴 Саженец |
| 1 year | 6.6 m | 🍃 Крепкое дерево |
| 2 years | 13.1 m | 🦉 Дерево с дуплом |
| **3 years** | **19.7 m** | **👑 Легендарное Древо ЕПХ** |

Thirteen stages, set in **height** rather than XP so the names line up with a tree
somebody can picture. Height is capped at the top: XP accrues forever, and without the cap
the tree would silently grow past its own last name.

#### Planting it: the ceremony

`/посадить_семечко` — or `/plant`, see below — posts an invitation to the chat and starts
collecting presses on the button under it. The next 10:00 post names everyone who pressed,
plants the tree, and hands each of them the **🌱 Основатель** badge. Administrators only,
and it works from the chat itself as well as from the bot's DM; only the acknowledgement
follows the admin back to wherever they typed it.

Two spellings for one action because Telegram only treats `[a-zA-Z0-9_]` after a slash as
a command: `/посадить_семечко` is never highlighted, never autocompletes, cannot be
registered in the menu, and — if the bot's privacy mode is ever turned back on — would not
reach the bot in a group at all. `/plant` always works. The Cyrillic spelling is kept
because it reads far better in the chat.

Members take part by **pressing a button**, not by reacting. A reaction was the original
design and had to go: Telegram only accepts its own fixed quick-reaction set
([core.telegram.org/api/reactions](https://core.telegram.org/api/reactions)), which
contains no 🌳, 🌱 or 🌿 at all — 🎄, a new year tree, is the only tree in it, and anything
outside the set fails silently with no other symptom. A button carries any emoji, reports
exactly who pressed it, and needs no Telethon session to read. Presses are answered as a
toast on the presser's own screen, so 190 members tapping a button cannot become 190
messages in the chat.

Nothing is pinned or unpinned. The admin pins the invitation by hand, which is why the bot
never asks for `can_pin_messages` — and why nothing has to remember to unpin at 10:00.

If **nobody** pressed by 10:00 the tree is deliberately *not* planted and the ceremony
stays open for another day: opening the whole thing on an empty roll call would be worse
than waiting for a better one. While a ceremony is open `/tree` answers "Посадка открыта"
rather than a meaningless "0 мм".

The guest list goes through the stats directory because the two halves live in different
processes — presses arrive at `bot_listener.py`, the 10:00 post is built by `listener.py`.
Each planter's display name is stored **at press time** rather than looked up later: the
roll call has to name members who have never written a word in the chat, and those are
exactly the ones no stats file knows about.

The founder badge lives in the custom-badge store rather than among the automatic badges,
because nothing about it can be recomputed from a member's stats — it records a single
afternoon, and afterwards there is no way to earn it again. That also puts it in the
`✨ Уникальные значки` line of `/stat`, which is where a thing you cannot earn
belongs. It is exempt from `MAX_CUSTOM_BADGES`, so a chat that had already filled its badge
budget still plants its tree with something to show for it.

`/replant` (DM, administrators only) posts the planting announcement to the chat and
starts the tree over from today. It exists because the planting date lives in the stats
directory, which on a deployed host is a volume nothing else here can reach — without a
command there is no way to re-run the opening post at all. Both halves happen together on
purpose: re-posting "сегодня мы посадили семечко" while the tree is already a metre tall
would be a lie, and re-planting without posting would silently zero the chat's progress.
The reset only happens once the announcement has actually landed, and it marks that day
as already greeted — the announcement *is* that morning's post, so without this the 10:00
loop would follow it with an ordinary zero-growth digest.

Neither the planting post nor the morning digest is ever scheduled for deletion — they
stay in the chat. Only `/tree` and the other on-demand stats replies self-delete.

The tree's height is measured **from its planting day forward**, not from the chat's whole
history. That is what makes "сегодня мы посадили семечко" true: this chat had months of
tracked activity before the tree existed, and counting it would plant a seed already a
metre tall. It also means the three-year horizon starts when the tree does.

The very first morning post plants it instead of reporting on it. No numbers, because on
that day a height of "0 мм" would undercut the moment — and, deliberately, **no mention of
how many stages there are or how long it takes**. Same rule `/stat` already follows by not
printing the next level's threshold: "thirteen stages and three years" turns an open-ended
thing the chat is growing into a progress bar with a visible end. The table above is
engineering documentation; none of it is ever said in the chat.

```text
🌱 Сегодня мы все вместе посадили семечко.

Из него вырастет могучее дерево ЕПХ — одно на весь чат, общее.
...
🌳 Давайте растить его вместе и радоваться каждому новому шагу.
```

Every morning at **10:00 Moscow** (`TREE_DIGEST_HOUR`, pinned to `Europe/Moscow` rather
than the app timezone — the deployment's own zone is a hosting detail that could move):

```text
🪴 Доброе утро, ЕПХ-чане!

Вчера наше дерево подросло на 20 мм.
Сейчас оно на стадии 🪴 Саженец. Высота — 61,2 см.
До следующей стадии «Молодая поросль» — 38,8 см.

Особенно помогли дереву вырасти:
@nalumurrr — 423 XP
@citrusssska — 383 XP
@Cloververona — 326 XP

Идея на день
Стабильный профиль принтера стоит сохранить прежде, чем экспериментировать дальше.
```

`/tree` answers the same question on demand, in a group or a DM:

```text
🌳 Высота нашего дерева ЕПХ — 61,2 см.
Сейчас оно на стадии 🪴 Саженец.
До следующей стадии «Молодая поросль» — 38,8 см.

Каждое сообщение, ответ и показанная работа помогают ему расти.
```

`/tree` reports the same three things as the morning post — total height, yesterday's
growth, and yesterday's top three — through the same `_contributor_lines`, so the two
cannot drift apart. It uses the **live** total, today included, because it answers "how
are we doing right now"; the morning post stays on the recorded-only total, since a total
that had jumped by an unexplained amount would contradict the growth figure right above
it. The two can therefore differ slightly, by design. The reply self-deletes like every other
stats reply; the standing announcement of the tree is the 10:00 post.

The morning post reports **yesterday**, a closed and recorded day: at 10:00 today's own numbers are
three hours old and would make the growth figure meaningless. The loop also checks once
on startup, so a process that was down at 10:00 still posts when it returns — a per-chat
marker keeps that from double-posting. That startup check does nothing before the hour
itself: without the guard, deploying at 05:00 would plant the tree at 05:00 rather than
at the 10:00 it was promised for.

`DAILY_ADVICE` holds **120** lines covering painting, 3D printing, creative work,
curiosity, being inspired and inspiring others, not drowning in a backlog, being social
online and in person, time outdoors, and the workbench itself. Picked **by date**, not at
random, so everybody sees the same line on the same morning and a restart cannot change it
halfway through — 120 entries means no repeat for four months.

The greeting carries the **current stage's** emoji rather than a fixed 🌳: for the first
months of a three-year climb a mature tree at the top of the post quietly contradicts the
"🌰 Семечко" two lines below it.

#### One picture per stage

The morning post goes out as a **photo with the text as its caption** whenever the current
stage has a picture in `assets/tree_stages/`. The file name is the stage's slug from
`TREE_STAGES` (`01_seed`, `02_sprout`, … `13_legendary`), the extension any of `.png`,
`.jpg`, `.jpeg`, `.webp`, and the match is case-insensitive — a file saved as `SEED.JPG`
resolves on Windows and would silently miss on the Linux host. Uploading them is a manual
job; `assets/tree_stages/README.md` is the list.

Every part of this is optional and every failure degrades to the post that was there
before: no file for the current stage, a caption over Telegram's 1024-character limit, or
an upload Telegram rejects, and the day's post goes out as plain text. What is *not*
allowed to be silent is a missing file — the startup log names every slug with nothing
behind it, and `/preview stages` lists all thirteen with ✅/⬜ against what actually
reached the deployment.

The digest queue carries a parse mode and an optional image path alongside the text: the
tree post is HTML (and escapes names itself), the procrastinator call-out stays plain text
(it embeds raw display names). Sending either with the other's mode would print tags
verbatim or have Telegram reject the message.

The picture is uploaded fresh each morning (`sendPhoto` as multipart form data, not a
`file_id`): these files ship with the code and Telegram has never seen them, and once a
day a few hundred kilobytes is not worth a file_id cache that would have to survive a
redeploy that changed the picture.

### `/preview` — looking at a scheduled post before the chat does

`preview.py`. The tree posts were the only ones nobody could see in advance: the morning
digest fires from a scheduler, the planting happens once in the lifetime of the chat, and
the nobody-turned-up variant needs a roll call nobody signed up for to reproduce. `/preview`
in the bot's DM (a hidden, unadvertised command) renders a curated set from fixed sample
data.

Without an argument it draws exactly seven buttons: **Приглашение**, **Перекличка в
10:00**, **Утренний пост**, **Обычный**, **Значок**, **Картинки стадий** and **Отправить
тест**. `/preview rollcall` sends the roll call directly. The DM previews are
**pure** — fixed sample cast, fixed numbers, no stats store, no clock beyond the day
passed in — and every builder calls the same formatter the scheduler calls, so a preview
cannot drift from the real thing. `/stat`, `/top`, `/shop` and the cabinet are already
one command away.

**Картинки стадий** is the one preview that reads the disk: it lists all thirteen stages
with ✅/⬜ for whether that stage's picture is uploaded. Deliberately not pure, because a
folder on somebody's laptop cannot answer the only question worth asking here — whether the
file made it into the running deployment. **Утренний пост** likewise arrives as a photo
once the sample stage's picture exists, so an upload can be looked at before 10:00 rather
than after.

`/preview test_button` is the exception: it posts a neutral **Тестовый текст** with a
**Нажмите сюда** button to the real chat. Each member who presses is persisted once in a
test-only list; it never opens a planting, changes the tree, or awards a badge. The DM
receipt has **📋 Опубликовать список нажавших**, which posts the current names to the
group, and **🗑 Удалить из чата**, which removes the test and closes its list. Sending a
new test starts a fresh list.

Sample planting buttons in the DM carry their own callback payload, separate from both
the menu's post-to-the-chat action and the recording test button. Pressing a visual sample
still just says "это тест": it neither posts anything nor adds the presser to a list.

### `/buttons` — posts with up to five live counters

`/buttons` is an administrator-only constructor in the bot's DM. It asks for the message
text, lets the administrator choose **from one to five buttons**, asks for each button's label,
and then offers an optional photo. The final preview has **✅ Отправить в чат** and, once
published, that control becomes **🗑 Удалить из чата**.

Each member can make **one choice per post**. Repeated taps — on the same button or a
different one — do not change any counter. The post is edited in place at most once every
**three seconds**, so a busy burst produces one counter refresh rather than one Telegram
edit per person. Photo posts use the same cycle by editing their caption. Published post
state, including who already voted, lives on the data volume, so buttons continue
counting correctly after a restart; only an unfinished constructor is discarded.

#### Inline buttons must answer before they work

Every callback handler answers `answerCallbackQuery` **first**, before anything that can
block, and reports refusals and errors as a DM instead of a toast. That is a fair trade for
a button that always responds.

The rule exists because the preview buttons once didn't. They resolved the group chat
before answering, and resolving goes through the Telethon session whenever `known_chat_ids`
misses — which is every press in a DM until the bot has seen a live group message. A
Telethon session that cannot connect **does not raise; it waits**, retrying underneath,
with no timeout anywhere. The handler sat on that await, `answerCallbackQuery` was never
reached, and the button stayed lit up forever with nothing in the log to explain it.

Every interactive Telethon call is now bounded by `CHAT_RESOLVE_TIMEOUT_SECONDS` (10 s —
longer than a healthy resolve, shorter than a member's patience), so a sick session degrades
to a message rather than a hang. `_resolve_chat_id` already returned `None` on failure, so a
timeout fits its existing contract exactly.

### `/poker` — a table for up to ten, run by the «Диллер»

Техасский холдем in the group chat (`poker.py`). One table per chat at a time, opened with
`/poker` (or `/покер`) by a member holding the **🃏 Диллер** badge. Nobody else can open
one, and Telegram administrator status alone is not enough.

The badge is created by the **bot itself** at startup with a fixed id (`dealer`), the same
way `ensure_founder_badge` handles the planting badge and exempt from `MAX_CUSTOM_BADGES`
for the same reason — a chat that had filled its badge budget would otherwise have a
`/poker` nobody in it could ever use. An administrator therefore only has to *give* it
(`/badgeadmin` → 🎁 Выдать значок), never invent it. Holding it is checked by that id **or**
by name (`диллер`/`дилер`, case-insensitive), so a chat that hand-made its own badge before
this existed keeps working.

The table posts **🃏 Кто играет?** with a join button. Each press seats one member and
edits the message to add them to the list; pressing again answers "ты уже за столом" and
seats nobody twice. **▶️ Начать игру** works only for the member who opened *this* table.

Chips are **session chips**: everybody starts on 1000, blinds are 10/20, and nothing here
reads or writes `economy.py`. No hand can move a real coin balance, which is what makes it
safe to abandon a table mid-hand. They vanish when the table closes.

Betting is **fixed-limit** — one bet size per street — so every decision is a button and
nobody types a number into a group chat. The keyboard is contextual and shows the amounts:

```text
Ход: @nalumurrr — до колла 20

[ Колл 20 ]  [ Ставка 40 ]
[ Ва-банк 980 ]  [ Пас ]
[ 🛑 Завершить стол ]
```

Check replaces call when there is nothing to call, and a raise that would take the whole
stack is offered as **Ва-банк** instead, so no two buttons ever mean the same thing.

Hole cards go to each player's **DM**, which is why joining is what checks that the bot can
write to them: a member who has never pressed Start is told to, and is not seated. Finding
that out at the deal instead would mean somebody sitting through a hand blind.

Everybody sees everybody's buttons — Telegram has no per-viewer keyboards in a group — so
the wrong person pressing is the normal case, not an error case. It is answered with a
toast on that person's own screen (*"Сейчас ход: @X"*, *"Эта раздача уже сыграна"*) and
changes nothing at all. Every action button carries its hand number and street, so a press
on a scrolled-back message is recognised and refused rather than applied to the current
hand.

Each street gets its **own message** rather than one edited all hand: an edit is silent,
and a flop that arrives without anything appearing in the chat is a flop nobody notices is
their turn at. The finished street's buttons are taken away (`editMessageReplyMarkup`,
buttons only — never the text). After the showdown the dealer gets **🔄 Следующая раздача**
and **🛑 Завершить стол**; players who ran out of chips leave before the next deal, and the
next-hand button disappears once fewer than two remain.

**Side pots are real.** An all-in wins only what it covered, a folded player's chips stay
in the pot, an uncalled bet comes back to whoever made it, and a split pot's odd chip goes
to the first winner left of the button. The property test that matters most plays 25 whole
random hands at four unequal stacks and asserts that chips are conserved: a bug in the pot
maths is a bug that invents or destroys somebody's chips.

Table state lives on the data volume, so a redeploy mid-hand does not eat the session. The
dealer can always close the table, and so can a chat administrator — without that escape
hatch a dealer who went to bed would wedge the chat's only table forever. `/poker стоп`
(also `закрыть`, `stop`, `close`) does the same from the command line, because the button
that normally closes a table lives on a message that yesterday's table has long scrolled
past.

#### Where poker breaks the answer-first rule

Two poker callbacks do a Telegram round trip *before* `answerCallbackQuery`, because each
needs the result to decide what the toast should say. **Я в игре** writes the "ты за столом"
DM to check reachability — the answer decides whether the presser is seated at all. **🛑
Завершить стол** asks for the administrator list, but only when the presser is *not* the
table's dealer, so the ordinary case still answers straight from local state.

Both are bounded Bot API calls with an HTTP timeout, not the unbounded Telethon resolve that
made the rule necessary: the spinner can be slow, but it cannot hang forever. Every other
poker button decides from disk and answers immediately.

### `/seabattle` — Морской бой between two members

Classic battleship on a 10×10 field, played on one message in the group (`seabattle.py`
for the rules and screens, `handle_seabattle_*` in `bot_listener.py` for Telegram). Also
spelled `/морскойбой` and `/морской_бой`; it works in any group the bot is in and reads no
chat data.

**The invitation.** `/seabattle @ник` names the opponent — so does answering somebody's
message with a bare `/seabattle`, picking them from the mention list, or a display name
the chat's statistics know. The bot posts **⚓ Принять бой / ✖ Отказ**; only the named
member can accept, the challenger can withdraw, and anybody else pressing gets a toast.
Nobody answering within **30 seconds** deletes the invitation and the command. A member
already in a game or an open invitation cannot start or accept another.

**The game.** On acceptance both fleets are placed at random — one 4-deck, two 3-deck,
three 2-deck, four 1-deck, no two ships touching even at a corner — and a coin toss picks
who fires first. The message shows the field being fired at: only what the shooter
already knows is drawn, so an unhit ship is water like any other.

```text
⚓ Морской бой · Аня ⚔️ Борис
🌊 Поле: Борис

~ 1️⃣2️⃣3️⃣4️⃣5️⃣6️⃣7️⃣8️⃣9️⃣🔟
А 🟦⚪🟦🔥🟦🟦🟦🟦🟦🟦
…
🚢 ▰▰▰▰ ▰▰▰ ▰▰▰ ▰▰ ▰▰ ▰▰ ▰ ▰ ▱ ▱

💦 Борис → В10: мимо
🎯 Ход: Аня — выбери строку
```

Telegram allows at most 8 buttons in a row and 100 in a keyboard, so a 10×10 grid of
buttons cannot exist; the field is an emoji grid and a shot is **two taps** — a row
letter, then a cell (`Д1`…`Д10`, already-known cells shown as their mark). Picking the row
only edits the message and lights the row up in 🟨. **Every shot posts a new message and
deletes the old one**, with whose turn it is at the bottom; the shooter's name is a
mention only when the turn has just passed to them. A hit earns another shot, a miss
passes the turn, and sinking a ship marks the water around it.

**🚢 Мой флот** shows the presser their own ships and the opponent's shots in a popup only
they see (BMP-only symbols, so it fits the 200-character alert). **🏳 Сдаться** needs a
second press within 5 seconds. Whoever is on the move and does nothing for **3 minutes**
loses. The final message names the winner, counts both sides' shots and reveals the
winner's fleet.

Every field button carries the shot count it was drawn at, so a press on an older field is
refused instead of firing at the wrong board. If Telegram refuses the new message — a quick
game can reach a group's flood limit — the old one is edited instead, so a move is never
lost. Games live in memory: a restart ends them, and a button on a field from before it is
answered and has its keyboard taken away.

### `/vote` — voting on the week's #итогинедели posts

A mobile-first voting page (`voting.py`, `vote_web.py`) opened as a **Telegram Mini App**
— a real web page that loads inside Telegram itself, identifying the viewer without a
login. In a group every subcommand's button is a plain link rather than a Mini App button,
since Telegram only allows the latter in a private chat — either straight into the Mini
App via a Direct Link (`VOTE_MINIAPP_SHORT_NAME`, see `/vote chat` below) or into the
bot's DM, where the real Mini App button is waiting. Either way it is opening the page
inside Telegram that gets a signed identity to vote with.

**Who may vote:** only a member of **Папка художников** (`VOTE_MEMBER_CHAT`,
`@papkahudojnicov` by default — not the tracked chat) who joined it **at least 24 hours
ago** (`vote_eligibility.py`), in every vote the bot runs — `/vote` in the Mini App and
through its browser link, the arena and the nominations. Current membership comes from the
Bot API's `getChatMember`. The join date comes from the bot itself: Telegram tells an
administrator bot about every join and leave (`chat_member` updates), and the bot writes
the recent joins down (`voting/joins/`, kept two days). Somebody with no join written down
was a member before the bot started watching, and may vote. So the bot has to be an
**administrator** of Папка художников — it already is, if it posts the vote announcements
to a channel; the startup log says either "watching who joins … the 24-hour voting rule is
on" or a ⚠️ that only membership is being checked. Administrators skip the join-date half.
A membership that cannot be checked refuses the ballot with "попробуйте позже" rather than
letting it through, and logs why. The page says up front why somebody cannot vote yet, and
roughly how many hours are left. (Reading the member list through the Telethon account was
the first version: a channel shows its subscribers to its administrators only, so every
member came back unverifiable.)

Somebody who is not a member gets a **"Вступить в Папку художников"** button right under
that notice (and Telegram's own popup with the same button when they tap a work). No API
joins a chat on a user's behalf, so the button opens Папка художников inside Telegram
(`Telegram.WebApp.openTelegramLink`), where joining is its own one tap; the Mini App stays
open behind it, and when the voter comes back (`activated`, or `visibilitychange` on older
clients) the page asks `/vote/api/eligibility` again and says "Готово, вы в Папке
художников!" with the hours left to wait. The arena and the nominations offer the same
button; the browser link's DM reply carries it as an inline button.

Six distinct things live behind `/vote` (or `/голосование`), kept apart rather than one
page that changes shape depending on who opens it:

- **Bare `/vote`** opens the actual ballot, for **everyone including an administrator** —
  an admin is never forced into moderation just to cast their own vote. For an
  administrator specifically, it's also a status/control panel: current standings (how
  many voted, the top 3 so far) and a button per command — the written-out list of the same
  commands used to sit above them and is gone, since every line of it was a slower way to
  press the button underneath. "Открыть голосование"/"Модерация" open the Mini App directly, while
  "Собрать заявки"/"Объявление"/"Картинка итогов"/"Очистить" run the exact
  same code path as typing the
  command (`handle_vote_action_callback` builds a synthetic message and hands it straight
  to `handle_vote_command`, admin/DM check and all, rather than duplicating any of it).

  On the page itself, tapping a thumbnail opens the **reel** — every work in one continuous
  scroll, full width, starting at the one that was tapped — and tapping a photo there goes
  back to the grid, at the entry that was being read. Each photo also carries a **⛶ button
  that opens the lens**: that one photo, full screen, with pinch, double-tap and
  drag-to-pan, capped at 8× fit. The gestures are handled by hand (`touch-action: none`,
  pointer events) rather than left to the browser, because **Telegram's Android WebView
  does not offer the page pinch-zoom that iOS does** — which is why only Android users
  reported the pictures as impossible to examine (2026-08-10). A button rather than a
  gesture on the photo: double-tap is the reflex, and a tap on a photo already means
  "close the reel". Same ⛶ and the same reasoning as the arena's duel view
  (`arena_web.py`), so the bot's two voting systems agree on what "look closer" looks like.
  Telegram's back arrow steps out of the lens first and the reel second.
- **`/vote собрать`** (DM, administrators only) scans the **previous and the current
  contest week** for `#итогинедели` posts — Monday 00:00 a week ago through now
  (`VOTE_COLLECT_WEEKS = 2`) — and adds any that aren't already in the current week's
  poll. Everything it finds arrives **pending** and goes to moderation; nothing reaches
  voters until an administrator admits it.

  **Both weeks in one pass.** The vote is run around the turn of the week: on a Monday the
  works are all in the week just ended, on a Sunday in the week still running. It used to
  be one button per week, each into that week's own poll, which made the moderator guess
  which week a work was in. Now the moderator sees both weeks and admits what belongs. The
  flip side: a work that was already in last week's poll can be found again — it comes in
  pending, and last week's poll keeps its own admissions and votes.

  **Two buttons, differing only in where the scan stops.** "Собрать все заявки"
  (`/vote собрать`) reads the whole two-week window every time. "Добавить новые"
  (`/vote добавить`) stops at the newest work the poll already has, which is quick but
  only right when the poll was filled from the same window: on 2026-09-27 this week's poll
  held two works from the old one-week collect, the first two-week collect stopped at them,
  and nothing from last week came in. Neither re-downloads a work already collected
  (`voting.collect_entries`, `stop_at_known`). The old "За прошлую неделю" button on
  status messages sent before the change runs the full collect.
  Collecting also makes the poll it collected **the newest** (`voting.make_current`),
  which is how `latest_poll` breaks a tie — without it an older unmoderated poll still on
  disk could outrank the one just filled.

  **Which week the page opens is a rank, not a timestamp** (`voting.latest_poll`,
  `_ballot_rank`): a poll with **admitted** works outranks one that is merely collected,
  which outranks an **empty** one; `created_at` only breaks ties inside a rank. Both of
  the weaker kinds get written routinely — collecting a week nobody posted in still saves
  that week's file — and on a Monday that is the normal state of the week in progress. The
  rank is what stops a collect from taking the page away from a vote that is running: on
  2026-08-10 last week's poll was open with 15 admitted works and 34 ballots cast when a
  routine collect found one new nomination, and that single pending work moved the
  ballot to a poll with nothing admitted in it. No vote was lost (each week's are in its
  own file), but the ballot showed no candidates until the ordering was fixed. The
  consequence to know about: while a vote is running, a week you collect **stays behind
  it** — the collect reply says so outright — and takes the page once that vote is
  announced or cleared. There is no week picker; one contest is live at a time.

  **A closed vote is no longer a ballot.** It shares its rank with a collected-but-
  unmoderated poll, so whichever is newer has the page: a finished vote keeps showing its
  result until something is collected after it, and then that takes over. Before, a
  closed vote kept the page until somebody cleared — and clearing archives every poll,
  the one just collected along with it. A vote that is still open keeps the page as before.

  **Which hashtag.** The picker's first screen names the hashtag it will read —
  `#итогинедели` unless changed — with a "🏷 Хэштег" button: the weekly tag, every
  thematic contest's tag collected before (newest first, `voting.load_themes`), and
  "✏️ Новый хэштег", answered by replying to the bot's question. The answer may carry the
  winner's badge and the contest's title too: `#аниме 🌸 Лучший аниме-покрас`. It can all
  be typed instead: `/vote собрать #аниме 🌸 Лучший аниме-покрас 28.09 05.10` (tag, optional
  badge, optional title, optional dates — without dates the calendar opens for that tag).
  A tag picked once is remembered, with its title and badge, in `voting/themes/`, outside
  the glob `latest_poll` reads.

  **Each hashtag has its own poll for the week** (`voting.poll_id_for`): `2026-W41` stays
  the weekly contest's, and a theme's is `2026-W41-<six hex>`, a hash of the tag because
  poll ids go into file names and photo URLs. So a thematic contest collected beside the
  weekly vote never touches that vote's works, ballots, results record or board picture —
  all of them are keyed by poll id. The poll carries `hashtag`, `title` and `badge`; the
  status panel names a thematic contest, its announcement is headed "Результаты конкурса
  «…»" (the weekly wording is unchanged), and "Добавить новые" tops up whichever contest
  the page is showing, with that contest's tag.

  **Starting a new week carries last week's field over**, minus its top 3: the podium has
  had its week, everything below it runs again, and the reply says how many came across.
  Only works that were **admitted** last week are carried (un-admitting is the only way to
  drop a post from a poll, and a carry-over that ignored it would undo that decision every
  week), and only a top-three place that actually scored retires — a week nobody voted in
  has no podium, so its whole field returns rather than three works being dropped for
  sorting first among the noughts. Carried works arrive **already admitted**, since a human
  admitted them once already; new nominations still start pending, so the moderation screen
  still shows exactly what nobody has ruled on. Their framing (`crops`) and the ballot's
  settings (`max_choices`, `allow_revote`) come too; last week's votes, winner and closed
  flag do not. Their photos are **copied** into the new poll's media directory — the page
  and the export both address a photo as `<poll id>/<file name>`, so a file left behind
  would render as a 404 on every carried card, and copying means clearing either week
  leaves the other intact. This happens only when the week's poll does not exist yet:
  re-collecting a week already under way must not resurrect what the moderator has since
  un-admitted. `voting.CARRY_OVER_SKIP_TOP` is the 3.
- **`/vote перенос`** (DM, administrators only, also the "🔁 Что перенесётся с прошлой
  недели" button) shows what that carry-over *would* bring across — last week's poll, the
  podium that retires with its vote counts, the works that return, and whether the
  carry-over would fire at all (it won't if this week's poll already exists). It is
  strictly a read: no poll is created, nothing is saved, no photo is copied. Checking what
  will happen must not be a way of making it happen, which is also what makes it safe to
  press on a live week. Already-known
  entries are left alone entirely — no re-fetch, no re-resolving who posted them, no
  re-downloading their photos — so re-collecting a poll that already has a dozen entries
  costs only whatever's actually new, and never re-touches what's already been admitted
  or voted on. The tradeoff: a post that gets deleted from the chat after being collected
  stays in the poll (nothing re-checks it) — un-admitting it by hand in
  `/vote выбрать` is the way to drop it.
- **`/vote выбрать`** (DM, administrators only) opens the moderation screen: every
  nomination (not just admitted ones), an "допустить" toggle instead of a vote button, a
  live count **and a proportional bar, relative to the current leader** on each card, and
  the buttons that close the vote or clear it entirely (below). Nothing is shown to
  ordinary voters -- or to an admin on the plain ballot -- until this has admitted it, so
  an unmoderated poll shows an empty page rather than everything anyone posted.
- **`/vote картинка`** (DM, administrators only, also the "🖼 Картинка итогов" button in
  the admin menu) renders the standings as **one tall picture** (`vote_image.py`, Pillow)
  and sends it back as a **file**. Deliberately the same board the Mini App shows — same
  colours, same three columns, same square thumbnail with the author's name and @tag under
  it, ranked by votes with the count in the corner — minus the vote button, which would be
  a lie about what a picture can do. Two rules it does not share with the page: the photo
  is **fitted** into its square rather than cropped to fill it (on the page a crop is a
  link to the full picture; here there is no tap, so an automatic crop would be all anyone
  ever sees) — framing a work by hand is what the cropping page below is for — and there is
  exactly one image however many works there are, it just gets longer, a row at a time.
  `/vote картинка 4` (and the "4 в ряд" button next to it) renders the same board four
  across: the cards keep their size and the picture gets wider, rather than the works
  getting smaller, which is the only reason to want the wider board. 2–6 columns are
  accepted and each non-default count is written to its own file, so rendering three-across
  and then four-across leaves you holding both. Sent as a document, not a photo, because Telegram re-encodes photos and
  refuses anything past 10000px of width+height or a 20:1 side ratio, which a long board
  hits; the file is also kept on disk under `voting/exports/` either way. Only **admitted**
  entries are drawn (it renders `poll.tally()`, the same ranking the page and the
  announcement text use, never re-sorted here). Rendering runs in a worker thread —
  decoding and scaling every photo in the poll is seconds of CPU that would otherwise stall
  every other chat the bot is serving. Fonts: the Docker image installs `fonts-dejavu-core`
  since `python:*-slim` ships none and Pillow has no Cyrillic face of its own;
  `VOTE_IMAGE_FONT`/`VOTE_IMAGE_FONT_BOLD` override the lookup on a host that keeps its
  fonts elsewhere.
- **The "✂️ Кадрировать" button** (DM, administrators only) opens a second Mini App page,
  `/vote/board` (`vote_web.BOARD_HTML`), for framing each work before the export. It shows
  the export's own board — same three columns, same square thumbnails, ranked by votes —
  and tapping any card opens a big editor where the photo is **dragged to pan and pinched
  (or wheel/slider) to zoom** inside its square, with thirds drawn over it. The grid behind
  is the live preview: what is on screen is what renders. Per card there is "Вписать"
  (fit whole, letterboxed) and "Заполнить" (fill the square, i.e. the ballot's own
  `object-fit: cover`), plus "Все: вписать"/"Все: заполнить" for the whole board and a
  3/4 column switch that re-lays the preview exactly as the export will. Then "Выгрузить
  картинку" renders it, sends the file to the admin's DM and offers a link to it.

  A crop is stored (`voting.Poll.crops`) as **a square in the photo's own pixel
  coordinates**, taken after the EXIF rotation both the browser and Pillow apply — that is
  the only reason the page and the renderer agree on what was framed. The square is allowed
  to hang off the edge of the photo, which is how "fit the whole thing" is expressed as a
  crop rather than as a second mode: one representation, one renderer, and a work nobody
  framed renders exactly as it did before cropping existed. Framing survives a
  `/vote собрать` re-collect for the same reason admitting does — it is work somebody did by
  hand. Names get one more pass before they are drawn: the board is rendered with a single
  font and no fallback chain, so emoji and the "fancy" Unicode alphabets people set as
  Telegram names would come out as hollow `.notdef` boxes. `vote_image.legible` NFKC-
  normalises first (𝓐𝓷𝓷𝓪 → Anna, a rescue rather than a deletion) and then drops whatever
  the loaded font genuinely has no glyph for, detected by comparing each character's
  bitmap against the one an unassigned codepoint draws. A name left with nothing promotes
  the `@tag` to its line rather than printing a blank card.
- **`/vote месяц`** (DM, administrators only, also the "🏅 Итоги месяца" button in the
  admin menu) builds «Лучшая работа месяца»: **three separate votes** — 🥉 бронза between
  every week's third place, 🥈 серебро between the second places, 🥇 золото between the
  winners (`vote_monthly.py`). The works, their photos, the administrator's framing, the
  authors and captions all come from the weeks' records in the Hall of Fame, so nothing is
  read from the chat again and a week cleared from `/vote` still counts. A week belongs to
  the month of the Sunday its vote was held on -- the earlier of the Sunday nearest the
  vote's last collect and the Sunday of the week its id names, since each can only read late
  (a vote first collected on Monday carries next week's id; a Thursday top-up moves the
  collect time); a week of the month before comes in
  too when it ended after that month's rounds began — September's rounds were run on
  22 September, so the week of 27 September goes into October's. The screen opens on the
  month just ended until the 15th and on the current month after it, offers both, lists
  the weeks with their medallists as tick buttons, and only "🏅 Создать голосования"
  writes anything (`/vote месяц 10.2026` opens a given month). Every work is admitted, the
  vote is open and takes **one choice**, as the channel's own monthly polls did (the
  moderation screen can change both). The two ballot settings (`max_choices`,
  `allow_revote`) are **the month's, not the round's**: saving them on any round's tab
  writes them into all three (`voting.ballot_rule_polls`), and at startup a month whose
  open rounds disagree gets its strictest settings in every round (`voting.align_month_rules`)
  -- before this, turning re-voting off on the bronze tab left silver and gold open to it.
  Admitting and closing stay per round. **All three are on the page at once**
  (`voting.page_polls`): three tabs, 🥉 Бронза · 🥈 Серебро · 🥇 Золото, each in its
  medal's colour, which the page's accent takes on while that round is open. The Mini App
  gets every round in one `/api/poll` response, so switching is instant; a first vote in a
  round moves the voter on to the next round they have still to vote in, and after the last
  a "Готово" card says so (a changed vote stays put). Every write names its round
  (`poll_id` in the body) and is refused with 404 if that poll is not on the page, so a tab
  left open can never vote in some other poll. In moderation each tab is moderated and
  closed on its own ("Подвести итоги: 🥉 бронза"), each with its own results draft (a
  draft is replaced only by another close of the same poll). **The week's own vote stays
  on the page** as a fourth tab, 🏆 Неделя, while the rounds run -- the month's rounds and
  the weekly vote fall in the same days, and neither may push the other off; moderation
  also shows a week collected but not yet admitted there. Auto-advance only follows a
  one-choice round, never the week, where one tap is not the whole ballot. Once every round
  is closed the page is what it always was. The
  browser page has the same tabs and builds **one** `/start vote-…` link carrying a choice
  from every round; the bot sorts each work back into its round and records each ballot
  under that round's own rules. "/vote картинка" draws the month as **one** picture — the
  month's title, then a section per round under a heading in its medal's colour, each
  ranked by its own votes (`vote_image.render_month_image`) — and the cropping page
  switches rounds with `?poll=`. Each round is an ordinary poll under `#итогимесяца` (ids like `2026-10-bronze`,
  the same as the archived rounds), so announcing, the board picture and the results draft
  work as for any vote; its winner takes the round's own medal in the Hall of Fame
  (`Poll.tier` → `Contest.tier`). Pressing the button again rebuilds only rounds nobody has
  voted in yet — that is how a late week gets in — and never touches one with votes.
- **`/vote очистить`** (DM, administrators only) takes every poll off the page --
  entries, votes, admitted flags, photos, settings -- behind a tap-to-confirm inline
  button. The next `/vote собрать` then starts a genuinely fresh poll rather than
  resetting the old one in place. The moderation screen has the same action as a button
  ("🗑 Очистить голосование"), also behind its own confirmation. **Nothing is deleted**:
  each poll file and its photos move into `voting/archive/` together (see "Keeping the
  history" below). The photos used to be deleted here, and the moderation screen's
  button deleted the poll file too.
- **`/vote chat`** (DM, administrators only) drafts an announcement: asks for the text via
  a force-reply (same convention as every other short text prompt in this bot -- badge
  creation, cabinet's title/coin entry), and then, instead of sending it anywhere
  immediately, asks **where it goes** — "В чат" (the tracked chat itself), "В Папку
  художников" (`VOTE_ANNOUNCE_EXTRA_CHAT`, `@papkahudojnicov` by default), "В оба", or
  "Отмена". That question is the reason this is the one force-reply flow in the bot that
  keeps its entry alive past the reply: the drafted text has to survive in memory
  (`vote_chat_flows`, same 10-minute TTL, restarted when the destination question is
  asked) until a button is pressed, and is dropped only once the announcement is posted or
  cancelled. Each destination is posted to independently, so a bot that has been kicked
  out of one group still gets the announcement into the other, and the reply back to the
  admin names what went where and what failed with the Telegram error attached. The posted
  announcement is **never scheduled for auto-delete** — unlike the stats replies this
  codebase otherwise sweeps away as noise, the whole point of it is to still be there
  tomorrow. Leaving `VOTE_ANNOUNCE_EXTRA_CHAT` blank simply removes the second and third
  buttons rather than offering a destination that could not work.

  The reply can be **text, a picture with a caption, or an album** (up to 10 pictures),
  and the formatting comes along: bold, spoilers and hidden links the admin's app put on
  the text are kept as entities, and Markdown typed out by hand (`[текст](ссылка)`,
  `**жирный**`, `__курсив__`, `~~зачёркнутый~~`, `||спойлер||`, `` `код` ``) is converted
  (`tg_markdown.py`) — reading only the bare text used to drop every hidden link's address.
  Before the destination question the bot posts a **preview**: the announcement itself,
  exactly as it will go out, so a link that did not come out shows up in the DM rather than
  in the group; one Telegram refuses ends the draft with Telegram's reason. A picture
  carries its caption and the button in one message (past the 1024-character caption limit
  the text follows it as its own message); an album cannot carry a button, so the pictures
  go first and the text with the button right after them. An album's pictures reach the
  bot one message each, so the first waits 1.5 s in a background task for the rest. The
  results draft's "Редактировать" takes the same kinds of reply; there a picture without a
  caption is attached to the results text already in the draft.

  The button on that posted announcement is a plain `url`, not a `web_app` one: Telegram
  accepts a Mini App button only in a private chat and rejects one posted to a group. With
  `VOTE_MINIAPP_SHORT_NAME` set (BotFather's `/newapp` Direct Link Mini App short name)
  that url is `https://t.me/<bot>/<short name>?startapp=vote`, which opens the Mini App
  from the group in place; without it the url falls back to the `?start=vote` deep link
  into the DM, where the real `web_app` button is waiting one tap away. The same rule
  governs the button a bare `/vote` leaves in a group.

  One more destination, "📬 Всем в личку (N)", sends the same text to everybody who has
  the bot started, each in their own DM -- with a `web_app` button this time, since every
  one of those is a private chat. It asks once more ("✅ Да, разослать") before anything
  goes out, then runs in the background at 20 messages a second (waiting out Telegram's
  "Too Many Requests" when it comes), rewriting one progress message as it goes, and ends
  with how many arrived, who turned out to have blocked the bot, and any other failure.
  One mailing or check at a time.
- **`/broadcast`** (`/рассылка`; DM, real chat administrators and the owner only — not
  badge delegates; «📬 Рассылка» in `/admin`) is the same draft without the vote button:
  anything at all through the bot. Text with its formatting, a picture or an album, as
  above; then «🔗 Добавить кнопки» / «➡️ Без кнопок». Buttons are typed one row per line,
  `|` between buttons in a row (`broadcast.py`, at most 8 rows of 3):

  ```
  Сайт - https://example.com
  Канал - https://t.me/channel | Бот - @some_bot
  ```

  `@username` and a bare `t.me/…` become links, `[текст](ссылка)` works too, and a line
  that does not parse asks again with what was wrong instead of dropping the text. Link
  buttons only: a callback button would need a handler that outlives the draft, and a
  `web_app` one is refused in a group. Pictures with neither text nor buttons go out as the
  album alone. Then the preview and the same destinations — the chat, the second group,
  both, or «📬 Всем в личку (N)» with its extra confirmation and background mailing.
- **`/vote люди`** (DM, administrators only, the "👥 Кто активировал бота" button) lists
  who has the bot started and who blocked it. Telegram gives a bot no such list, so the
  bot keeps one (`bot_users.py`, `DATA_DIR/bot_users/users.json`): anything somebody does
  in the DM puts them on it, a `my_chat_member` update says when they block or unblock
  it, and every mailing records what came back. **`/vote проверить`** ("🔍 Проверить всех
  из чата") finds the people who started the bot before the list existed: it asks
  Telegram about everybody the stats have seen in the chat and everybody who ever voted,
  with `sendChatAction` -- which sends nothing, but fails for anyone who never pressed
  Start or has blocked the bot, and says which. Muting is invisible to a bot (Telegram
  reports nothing and a muted chat accepts messages as usual), so the list says so rather
  than guessing. A list too long for one message arrives as a `.txt` file.
- **`/vote админам`** (DM, administrators only, typed -- it has no panel button) sends a plain
  note to the other administrators -- text, or a picture with or without a caption. The
  admin's own message is what goes out (`copyMessage`), so formatting survives; it is
  first copied back as a preview with "✅ Отправить (N)" / "Отмена" and the names of who
  gets it: the tracked chat's administrators (people, not bots) and `/badgeadmin`
  managers, less the sender. The report names anybody it did not reach and why -- most
  often an administrator who never pressed Start.

Which of these opens is decided server-side by a `?mode=admin` marker on the page's own
URL, checked against a real admin lookup on every request (`handle_poll`) -- not by trusting
whichever button the client happened to tap, so the moderation payload (full entry list,
per-entry counts) is never sent to anyone who isn't actually an administrator, however
they ask for it.

**One ballot per person**: the page authenticates via Telegram's signed `initData`
(`voting.verify_init_data`) — an HMAC over the payload Telegram itself attached when it
opened the Mini App, keyed off the bot token — so a vote is tied to a real Telegram user
id the server verified itself, not a cookie or an unauthenticated form. Voting again
replaces the previous ballot rather than adding to it. Who counts as an administrator here
is the same `_can_manage_chat` rule everything else in the bot uses: a Telegram admin of
the tracked chat, a `/badgeadmin`-delegated manager, or a hardcoded name in
`PRIVILEGED_MANAGEMENT_USERNAMES`.

**Closing the vote** (admin-only, "Закрыть голосование и объявить победителя") picks the
top-voted admitted entry (`voting.close_and_announce` — refuses if nothing has any votes
yet) and sends the **top 3** — name, vote count, medal emoji each, plus the winner's photo
and their post's own text — as a message. For now that message goes to whoever closed the
vote, in their own DM with the bot, not into the group; posting the announcement into the
chat itself is a manual copy-paste away until that's wired up directly. The poll records
who won (`Poll.winner_entry_id`) independently of whether the message actually sent, so a
delivery hiccup never loses the result, and re-closing (say, after adjusting which entries
are admitted) recomputes rather than refusing.

**Ballot settings**, set from the moderation screen alongside admitting entries: how many
entries one ballot may name (`max_choices`, unlimited by default) and whether resubmitting
replaces a previous ballot (`allow_revote`, on by default). Both are enforced server-side
in `vote_web.handle_ballot` — a ballot over the cap is rejected outright (400) rather than
silently truncated, and once `allow_revote` is off, a second ballot from the same person is
refused (409) instead of overwriting their first. The page reflects both: it blocks picking
past the cap client-side too (so the rejection is never the first the voter hears of it),
and shows "голос зафиксирован" instead of a vote button once a locked ballot is in.

Requires `WEBAPP_PUBLIC_URL` (a real `https://` domain — Telegram refuses to open a Mini
App over plain http) and, on a host with no persistent disk by default, `DATA_DIR` on a
Volume — see both in `.env.example`. Without `WEBAPP_PUBLIC_URL` set, `/vote` explains
that the voting page isn't configured instead of offering a button that wouldn't open.
Two optional settings shape where announcements go and how their button opens:
`VOTE_ANNOUNCE_EXTRA_CHAT` (the second group `/vote chat` may post to, `@papkahudojnicov`
by default — an `@username` is all Telegram's `sendMessage` needs, so no numeric id lookup
is involved) and `VOTE_MINIAPP_SHORT_NAME` (BotFather's `/newapp` short name, which has to
be created by hand once, pointing at `WEBAPP_PUBLIC_URL` + `/vote`).

### `/hall` — Доска почёта, the Hall of Fame

A website (`hall_of_fame.py`, `hall_web.py`, mounted at `/hall` on the voting server) for
everything the contests have decided: every closed `/vote` contest — the weekly one and the
thematic ones — with its whole field, places and votes; a page per artist with their avatar,
every work they entered and every badge they won. Screens are picked by the URL's
`#fragment`. «Мой профиль» is the first tab, and the app opened from the bot (no fragment)
lands on it; in a plain browser, where nobody is signed in, `/hall` lands on «Зал славы»
(`#/hall`).

- **Зал славы** (`#/hall`) — the latest winner large, with the podium beside it; the recent winners
  as a gallery; the best artists, ranked by points (below); the thematic contests and how
  they work.
- **Хронология** — every contest newest first, grouped by month, with its podium; one tap
  opens all its works. Filters: all, итоги недели, тематические.
- **Художники** — the whole leaderboard, searchable by name or @tag; a second board,
  «По оценкам работ» (`#/artists/rating`, `GET /hall/api/curator/top`), ranks painters by their
  rating (the profile's «🎨 Мастер · 8.42 / 10»), more rated works first on a tie. A painter's
  rating is the average of their best `curator.RATING_BEST_WORKS` (10) rated `#япокрасил`
  works — "your rating is your best ten" — so weaker early works stop dragging it down once
  ten better ones exist. It appears only from `curator.RATING_MIN_WORKS` (3) rated works:
  under that the profile shows no rating and the painter is not on the board. With more
  than ten rated works the profile and the board say «13 оценённых работ, в рейте 10 лучших»;
  the API carries `works` (all rated) and `counted` (those in the average). Contest points
  play no part there.
- **Профиль художника** — «Работы: Последние / По рейтингу» orders both its grids (the portfolio
  by score, unrated last; contest works by place, then votes) — the same remembered choice as
  «Оценки работ», sorted in the page with no new request. The portfolio is a two-column
  mosaic of whole works — no frame, no crop — each tile in the shorter column. Its picture is
  an uncropped preview (`w_<photo>`, at most 800 px wide, made on its first request, at most
  two at a time); the artist payloads alone carry it with the photo's `w`/`h`, so every tile
  keeps its shape before it loads. Each tile's bottom edge says its title, the contest medal its
  post took (`win`, matched by message id), and «🥇 8.4 / 10 · 7 голосов» (or «2 из 5 голосов»).
  The contest works are the same mosaic: contest, medal and place, votes. The client page
  (`/p/<token>`) draws both the same way. On «Мой профиль» a tile carries no edit block: the
  photo viewer shows «✏️ Изменить» for the owner's portfolio work it opens. The medals are
  🥇🥈🥉 again (`BANANAS` in the page, now `false`; `true` makes every medal on the site a
  golden, silver or bronze banana), and a work's score is shown without «/ 10». Then avatar, @tag (a link to Telegram), points / 🥇 gold / 🥈 silver / 🥉 bronze /
  works / votes, how the points add up, the badges (each weekly win is the same 🏆 with a count; each thematic contest is
  its own badge — the one the administrator gave it when collecting, 🏅 if none), and every
  work they entered.

**The leaderboard's points** (`hall_of_fame.MEDAL_POINTS`, `MONTHLY_MEDAL_POINTS`,
`PARTICIPATION_POINTS`). One gold is worth two silvers or three bronzes:

| | 🥇 | 🥈 | 🥉 |
|---|---|---|---|
| #итогинедели and thematic contests | 12 | 6 | 4 |
| «Работа месяца» rounds | 18 | 9 | 6 |

Every contest an artist entered adds **+1**, once however many works they put into it, so
taking part counts even without a place; each medal still counts. A place with no votes
earns no medal, only the point for taking part. Votes never become points (one week has
twice another's voters); between equal points the artist with more golds, then silvers,
then bronzes, then votes ranks higher. The points are counted from the stored results on
every read, so past contests are scored the same way.

Tapping a work opens it full screen with all its photos, its caption, its place and a link
to the original post in the chat (`t.me/<chat>/<id>`, or `t.me/c/…` for a private
supergroup — the chat is resolved through the bot once and kept). Esc, a tap beside the
photo or the phone's back button closes it. Opened inside Telegram, the page uses the Mini
App back button; in an ordinary browser it is an ordinary site.

**Recorded when a vote closes.** Closing a `/vote` contest (the moderation screen's "Закрыть
голосование") writes it into the hall in a worker thread, in the background, before the
results draft reaches the administrator — while the photos are still certainly on disk.
**The photos are copied**, the same decision `/vote3` made: "очистить" moves a poll's
photos into its archive, and a hall that pointed at them would go blank the first time
anybody started a new week. Where the disk allows, the copy is a hardlink, so a picture
costs its bytes once however many places keep it. Each work's first photo also gets a 480×480 cover, framed the way the administrator
framed it on the cropping page (`Poll.crops`), or filling the square when nobody did — a
gallery of full-size phone photos would be megabytes per screen. Re-closing a vote replaces
its record (the newer close is the truth, as for the results record) and keeps the photos
already copied. A hall that fails to record is logged and costs nothing else: the vote is
closed and its results draft is sent either way.

**History.** `/hall импорт` (DM, administrators; also the "📥 Перенести историю итогов"
button under `/hall`) brings in every announced week the hall does not have yet, from the
results records under `voting/results/` — which a clear keeps — and every closed poll still
on disk, taking the photos from the poll's live or archived directory. It never overwrites a
contest the hall already has. **Then it fetches back from the chat** every hall photo still
missing on disk — a week whose photos were deleted by a clear before clears kept them, or a
disk that was lost: every work is a post, and the hall knows its message id
(`voting.download_post_photos`, the collect's own file names, one post at a time so
Telegram does not throttle the session). Only a work whose post was deleted from the chat
stays without a picture; the reply says how many.

**Saying what a contest was, after the fact.** A week recorded as "Итоги недели" that was
really a thematic contest (week 40 was `#МассПокрас`) is renamed from the bot: `/hall
конкурсы` (DM, administrators; also "✏️ Хэштег и название конкурса" under `/hall`) lists the
contests as buttons, and the reply to a tap is the hashtag with an optional badge and title
— `#МассПокрас 🎨 МассПокрас` — or `#итогинедели` to make it weekly again. Typed in one go:
`/hall тема 2026-W40 #МассПокрас 🎨 МассПокрас`. A bare tag titles the contest as the tag was
typed. It rewrites the contest in the hall, the results record it would be imported from
again (`voting.relabel_results`), so the name survives a re-import, and remembers the theme
for the next `/vote собрать`.

**`/hall`** itself (also `/зал`, `/доска`, and in both command menus) answers with the hall.
In the DM every button opens the Mini App — the hall, «Мой профиль», «💬 Комментарии», «🎖 Оценки
работ», «Оценить работы» — and none is a plain link: a plain link opens the site in Telegram's
in-app browser, where Telegram tells it nobody's identity and the private tabs cannot work.
In a group (no web_app buttons there) the button is the `?start=hall` deep link into that DM,
with the address in the text for a quick look. Opened as a bare website anyway, a private tab
shows one «Открыть в Telegram» button. The administrator's bare `/vote` panel has a
"🏆 Доска почёта" button too.

**Contest screens are public and read-only.** There is nothing to vote with and nothing a voter must not see:
only closed contests are in it, and the chat saw their results announced. Each screen asks
for exactly what it draws (`/hall/api/overview`, `/contests`, `/contests/<id>`, `/artists`,
`/artists/<key>`), so the front page never carries the archive. Every read goes through
`hall_of_fame.snapshot` in a worker thread, which parses the contest files only when one has
changed (keyed on their names, sizes and mtimes). Avatars come through the bot (the same
callable the ballot uses) and only for somebody in the hall, cached for the process; a
failed fetch is retried on the next view. The page carries `noindex`, so search engines
leave members' names alone. `HALL_BRAND` (default `ЕЧХ`) is the community's name in the
header. Storage: `DATA_DIR/hall_of_fame/<chat key>/contests/*.json` and `media/<contest id>/`.

### Mirrored on strangerhands.com — `/competition`

The vote and the Hall of Fame also appear on the Stranger Hands website, in English and in
that site's own design: **/competition** (the vote on now, or a month's three rounds),
**/competition/hall** (the Hall of Fame and every contest) and **/competition/artists** (the
leaderboard and a page per painter). `site_mirror.py` runs beside the voting server and,
once a minute, looks at what the voting page shows (`voting.page_polls`) and at the Hall of
Fame (`hall_of_fame.snapshot`). When either has changed since the last push that went
through, it sends it: first asks the site which photos it lacks, uploads those one per
request (base64, under their SHA-256, so nothing is ever sent twice), then posts the records
naming photos by hash. Closing a vote also wakes it at once (`site_mirror.wake()` after the
hall records the contest). A vote opening, a work admitted, a vote closed or a week cleared
reaches the site within the minute; an idle week costs a directory listing.

What leaves the bot is what the public browser page and the hall already show: the admitted
works, captions, names, @tags, avatars, places and votes of closed contests, and how many
people have voted in an open one. **No ballot, no count of a vote still open, and no Telegram
user id**: a painter is named on the site by a salted hash of the hall's author key
(`site_mirror.artist_id`), stable across renames. Links to the original posts go along when
the chat can be resolved.

The website translates the names, titles and captions itself (and transliterates a name
while it waits). Voting there is for its registered members and locked for now; ballots are
still cast here, in Telegram. A failed push is retried with a back-off up to 15 minutes and
never touches the rest of the bot.

Configure with `STRANGERHANDS_MIRROR_URL` (`https://strangerhands.com`) and
`STRANGERHANDS_MIRROR_TOKEN` (the site's `COMPETITION_SYNC_TOKEN`); either blank and the
mirror is off. Tests: `tests/test_site_mirror.py`.

### Work ratings and personal portfolios for `#япокрасил`

**Оценить работы** (`/hall#/curator`) — and the medal buttons in the chat — are for members
of Папка художников of at least a day, the weekly vote's rule (`vote_eligibility`), signed in
with verified Telegram initData. Anybody else sees why, a «Вступить в Папку художников» link
and «Я вступил — проверить снова»; their medal (and a comment sent with it) is refused before
anything is written. A member found allowed is not asked again for ten minutes; a refusal is
never kept. Comments and reactions stay open to every signed user. The four medals and the confirm button sit in one bar pinned
to the bottom of the screen, so a long queue never needs scrolling to vote. The page reads
initData from Telegram's launch fragment itself and never waits for telegram.org's script:
where that script is slow or blocked, the private screens used to load forever. **Оценки работ** (`/hall#/rated`) shows published
results for a month or «Всё время» (`?month=all`: the newest or best `curator.ALL_TIME_LIMIT`, 120),
«Последние» or «По рейтингу» (`?sort=new|rating`; the choice is remembered per device). The retired role, automatic top-15 designation, system badge and invitation
campaign are disabled. `CURATOR_VOTING_OPEN` and `CURATOR_CABINET_NOTICE` no longer
restrict access or trigger messages. Existing SQLite votes, callback IDs, `/curator`,
its old Russian alias, `start=curator`, and work links remain compatible.

- **Мой профиль** (`/hall#/profile`) identifies its owner exclusively from signed initData,
  including users without contest history. It is the same page as the public
  `#/artist/<id>` (`hall_web.owner_payload` returns `artist_payload` unchanged), plus a
  folded «Изменить» block under each owned painting. Outside Telegram it explains how to open the
  app through the bot. An empty portfolio explains how to submit an original image post.
  Each owned painting has a title field and a confirmed delete action. Titles use the
  cabinet's message-keyed names (`stats.set_work_name`), allow an empty name to reset,
  normalize whitespace and enforce `WORK_NAME_MAX_CHARS`; the UI renders names as text.
  Mutations return the refreshed profile directly without a follow-up GET. Buttons are
  disabled while saving; failures preserve the input and allow retry.
- **Administrators delete any work** — the chat's real administrators and the owner (the vote
  statistics' gate, `is_stats_admin`; delegates are left out). In the photo viewer a
  #япокрасил work shows them «🗑 Удалить» (`GET /hall/api/curator/admin` says who sees it,
  asked once per visit; `POST /hall/api/curator/admin/delete {work_id}` deletes). It is the
  author's own deletion below (`curator.admin_delete`), with the administrator named in the
  tombstone. Contest works are not affected.
- Deletion removes the website entry, its painting score and its contribution to stats
  using the existing `stats.delete_figurine_submission` tombstone semantics. It does
  **not** delete the Telegram post or alter completed contest snapshots, points or medals.
  The SQLite row and its votes remain for audit and fingerprint deduplication. Queue,
  gallery, profiles and importer all consult the same tombstones, including deletions
  made through the bot. Reimport and media repair cannot restore a deleted entry or
  overwrite its title. The shared JSON mutations are serialized and atomically replaced.
- Original image posts with the exact `#япокрасил` tag are eligible **for all dates**.
  Albums count once, with a caption on any photo; image documents are supported.
  Forwards, other tags, and byte-identical reposts by the same author create no extra
  entry. The queue sorts by original timestamp newest first, with descending work ID
  for ties, and excludes the voter's own, deleted and already rated works.
- Startup performs an idempotent, transactional bulk eligibility migration. The versioned
  `all-history-v1` backfill marker requests a full historical scan even if an old sync
  cursor has advanced past missing posts. Completion is recorded only after success;
  interrupted passes safely replay already known posts without downloading their media
  again. Existing votes and publication timestamps survive, including when an earlier
  original is discovered after a repost. Historical import and media repair never send
  acceptance replies or award XP. The importer runs in the background independently of
  HTTP requests. Current-month community activity refreshes every five minutes.
- A newly accepted live work receives one **«Работа принята.»** reply with **«Оценить работу»**.
  Its `https://t.me/<bot>?start=cw_<chat hash>_<work id>` link opens that exact work after
  authentication. The Mini App retains `/hall#/curator/<payload>` through Telegram launch
  parameters. Old raw-entry hashes remain accepted for the configured chat; new links use
  the normalized Hall store identity. Self-rated, already rated and unavailable targets
  show an explicit button to the remaining queue. Confirming a rating renders the next
  painting from that same POST response. Receipt intent and delivery claims persist;
  ambiguous deliveries are never automatically resent.

A confirmed suggestion is 0 (no medal), 4 (bronze), 6 (silver), or 8 (gold). Five votes
publish the result; later votes recalculate it. From ten votes, one uniquely lowest
outlier is omitted. Community reactions and comments add at most two points:
`min(2, engagement / (5 + 2 * average))`. Medal thresholds are 4/6/8. This independent
formula is inspired by [Putty & Paint](https://www.puttyandpaint.com/info/scores-and-ranks),
which does not publish its formula. Profiles average published painting scores and show
ranks at 4/6/8 separately from contest results. The gallery defaults to the current UTC
month of the original post, with earlier months selectable.

Authors cannot hide results. Legacy `hidden=1` preferences are ignored; the old signed
preferences API rejects `hidden=true` and accepts `false` as a write-free compatibility
operation. Individual votes and voter identities remain private; the voting screen does
not disclose other participants' scores before confirmation.

Internal storage paths remain `DATA_DIR/hall_of_fame/<chat key>/curator.sqlite3` and
`media/curator/`; `/backup` includes a consistent SQLite snapshot. `storage.py` continues
to select the same persistent data root. Database, JSON, image and complete response
assembly operations run in `asyncio.to_thread`, with `Server-Timing` preserved and no
store writes on normal initialized reads. `/hall импорт` can repair missing photos.

Run the focused regression modules (the repository has no separate pytest configuration):

```sh
python -m unittest tests.test_curator tests.test_hall_web tests.test_hall_command tests.test_hall_of_fame tests.test_curator_notices tests.test_stats_gamification tests.test_cabinet -q
python -m pytest tests/test_curator.py tests/test_hall_web.py tests/test_hall_command.py tests/test_hall_of_fame.py tests/test_curator_notices.py tests/test_stats_gamification.py tests/test_cabinet.py -q
```

Deployment: restart the bot/importer and web processes with this code and their existing
shared persistent `DATA_DIR`. The background importer applies the migration and restores
older history automatically; do not manually edit or clear production databases. No
external service or account changes are required.

### «Поделиться портфолио» — a page for clients

Every artist page (and «Мой профиль») has «🔗 Поделиться портфолио»: it shows the artist's
lasting link with «Скопировать», «Поделиться…» (the phone's share sheet), «Отправить в Telegram»
(inside the Mini App) and «Открыть ↗». The link carries the artist's Telegram username —
`/@SeemannP` (`curator.share_name`, the `share_names` table, schema version 5). The name is
kept when the link is made, so it still opens the same artist after they change their
username; `/@name` that was never shared opens whoever goes by it now. An artist without a
username, or whose name another artist's link already holds, gets `/p/<token>`: one random
token per artist (`curator.share_token`, the `shares` table, schema version 4). Both are
stored rather than derived from a secret or the address, so they stay the same for good.

`/p/<token>` is the hall page in its client mode (`clientPortfolio`), worded for somebody who
has never seen the chat: «🎨 Портфолио» in the header (not the hall), the artist with
«N-е место среди художников ЕЧХ» and «✈️ Написать в Telegram» — the page's one way out — then
«⭐ Средняя оценка работ», «Сначала: Новые / Лучшие» (best first by default, not remembered),
«Работы» with how the ratings and medals work, and «Конкурсы ЕЧХ»: first/second/third places,
wins and contest works. No hashtags (in headings or captions), no points, no «Как набраны
очки», no menu, no links to other pages or posts, no comments or reactions; the author is not
repeated on every card. Its data (`GET /hall/api/share/<token>`, `hall_web.share_payload`)
drops post links, comment and reaction keys and caption hashtags, and calls the weekly
contest «Конкурс недели».

**A change of domain.** Links are made under `WEBAPP_PUBLIC_URL`. A `/@name` or `/p/<token>` request that
arrives at any other address — the one a link was made under before the site moved — is
sent on (301) to the same path at `WEBAPP_PUBLIC_URL`. So after moving to a new domain, set
`WEBAPP_PUBLIC_URL` to it and keep the old address pointing at this server (Railway keeps its
`*.up.railway.app` address alongside a custom domain): every link already sent keeps working.

### Rating straight from the chat

Under the bot's «Работа принята.» reply to a new `#япокрасил` post, beneath «Оценить работу»,
are four medal buttons (🎨 Без медали · 🥉 Бронза · 🥈 Серебро · 🥇 Золото). Only a member of Папка
художников of at least a day may use them (`_vote_verdict`; anybody else gets the refusal in
the popup). A press is a vote by
the rating card's rules (`curator.rate_from_chat`: once, never changed, not one's own work,
only an eligible work; the fifth publishes the rating). The rater alone sees a dialog with «OK» —
«Спасибо, ваш голос учтён.», or «Ваш голос уже учтён.» — never which medal; the chat sees only
the message's «Оценили: N чел.», updated on each new vote (it counts card votes too, as of the
latest press). Works received before this have no buttons.

### Comments under works

Every work on the hall — a `#япокрасил` portfolio work and every contest work — has
comments (`work_comments.py`, `comments_web.py`). In the photo viewer the comment field sits
right under the photo — no button to open first — with «Анонимно» and «💬 Комментарии · N»
(the whole list, in a sheet over the photo). Sending opens that list, drawn from the answer.
«Пост ↗» and an administrator's «🗑» sit in the viewer's top bar. A card with comments shows
«💬 N» and opens straight onto them; a browser, with nobody signed in, only reads. Anybody reads; writing needs signed Telegram initData, the same rule as rating.

- A comment is signed with the author's Telegram name by default. «Анонимно» (off each
  time the sheet opens) shows «Аноним» instead: no name, @tag, avatar or id leaves the
  server for anybody, administrators included, and `/hall/avatar/<id>` serves only
  people with a work or a signed comment. The id is stored so that the author can still
  delete it and the hourly limit still counts it.
- The author deletes their comment outright; a chat administrator (the vote's
  `is_admin`, cached five minutes) can delete any, which keeps the row hidden with
  `deleted_by`.
- Up to 1000 characters, whitespace tidied; the same text twice within a minute posts
  once; 30 comments per person per hour.
- **On the «Оценить работы» card** the work's reactions and comments are shown right under its
  photos (the newest five comments, «Показать все» for the rest), and the comment field with
  «Анонимно» sits in the pinned bar beside the medals, above two buttons in one row:
  «Подтвердить» saves and keeps the work on screen (`stay: true`: the answer is the same work,
  `target_state: rated`, its level, comments, reactions and the reader's own) for a reaction
  or another comment, then «Следующая работа →»; «Подтвердить и дальше» saves and answers with
  the next work. The queue POST takes an optional `comment: {text, anonymous}`, posted first
  (a refused comment records no medal). The page never scrolls by itself.
- **Комментарии** (`/hall#/talk`, the second tab) lists what other people wrote under the
  signed-in user's own works — portfolio and contest — newest first (the latest 200), each
  with the work's preview and name; a tap opens the work in the viewer with its comments.
  The author's own replies are left out. What arrived since the last visit is marked
  «новый» (remembered per device in `localStorage`). `GET /hall/api/comments/mine`.
- Stored in `curator.sqlite3` (`comments`, schema version 2), keyed `p<work id>` or
  `c<contest id>:<entry id>`. Every answer carries the work's fresh comments, so the page
  never asks again; all store work runs in a worker thread.

### Reactions and the photo viewer

Every work that takes comments also takes **reactions**, as in a Telegram chat
(`work_reactions.py`): Telegram's free set with 🍌 first, one per person per work. Chips
with counts sit above the author line in the photo viewer, yours highlighted; a tap on
yours takes it back, a tap on another swaps to it, «🙂+» opens the whole set. Cards show
the top three and the total. Anybody sees the counts; reacting needs signed initData
(`GET`/`POST /hall/api/reactions`). Stored in `curator.sqlite3` (`reactions`, schema
version 3); the work payloads carry each work's summary from the same read as its comment
count.

The **photo viewer** opens every work on its first photo (it is shown before the work is
drawn: a scroll reset on the hidden strip was ignored and the previous work's photo came
back). It **zooms by itself** — pinch, double tap, drag; double click, ctrl + wheel and
drag with a mouse — because Telegram's Android WebView has page zoom switched off. The strip
is `touch-action: pan-x`, so the page never pinch-zooms instead, and while a photo is zoomed
the strip stops scrolling, so one finger moves the photo. Telegram's swipe-down-to-close
(7.7+) is off while the viewer is open.

### `/raters` — how the participants rate works (administrators only)

`/raters` (or `/оценщики`), in the DM with the bot, for a real administrator of the chat or
the owner — the gate of `/backup` and `/votelog`; elsewhere it says it is DM-only, and to
anybody else that it is for administrators. It is not in the command menus. The answer
(`rater_report.py` over `curator.voter_stats`, one read of the store, in a worker thread):

- a summary: how many people rated, how many ratings, the overall average medal level
  (🎨 0 · 🥉 4 · 🥈 6 · 🥇 8);
- **⚠️ Ставят одно и то же**: everyone with at least `curator.OUTLIER_MIN_VOTES` (10)
  ratings of which `OUTLIER_SAME_SHARE` (90%) or more are one medal;
- every rater, most ratings first: count, average, the split by medal and «к остальным» —
  how much higher (+) or lower (−) they rate than the other raters of the same works;
- a CSV with every number.

People are named from the bot's user list, then from portfolio authors and signed
comments (never anonymous ones); anyone else shows as «id N».

### Keeping the history — votes, entrants and photos are never lost

Every contest's record — who voted for what, who took part with which work, how it ended,
and the photos — is kept for good. Four layers:

- **Nothing in the bot deletes it.** Every clear — `/vote`, `/vote2`, `/vote3`, and the
  moderation screens' clear buttons — moves the record and its photos into that system's
  `archive/` together (`archive_store.move_to_archive`; a second clear of the same week is
  kept beside the first, time-stamped). A `/vote собрать` for narrower dates, which removes
  the works posted outside them, first saves the poll as it was into
  `voting/archive/snapshots/`. The archives are invisible to the pages and to the vote
  statistics, which count each week once.
- **Photos come back from the chat.** A work is a post, so a Hall of Fame photo missing on
  disk is downloaded again from it (`/hall импорт`, see above).
- **The disk survives a deploy.** Everything lives under `DATA_DIR`, and on Railway the
  working directory is rebuilt on every deploy. With a Volume attached and `DATA_DIR`
  unset, the bot uses the Volume by itself (`storage.use_railway_volume`, called first
  thing by both entrypoints, before any module reads `DATA_DIR`). When the history is on a
  disk the next deploy would wipe — Railway with no Volume, or `DATA_DIR` outside it — the
  startup log says so, and so do an administrator's `/vote` panel, `/hall` and `/backup`.
- **A copy off the server.** `/backup` (DM; real chat administrators and the owner, not
  delegates — it holds every ballot, the vote-statistics screen's gate for the same reason)
  sends a zip of every JSON record (plus the work-rating SQLite database) under `voting/`, `arena/`, `nominations/` and
  `hall_of_fame/` (`backup.py`). With `BACKUP_CHAT_ID` set, one is posted there after every
  closed vote too, once the Hall of Fame has recorded it. The photos stay out — they would
  pass Telegram's 50 MB upload limit within months, and they are in the chat. The zip's
  paths are `DATA_DIR`'s own, so restoring is unzipping it into `DATA_DIR`; the last ten are
  also kept in `DATA_DIR/backups/`.

### `/vote2` — the second voting system (v2), running beside the first

A **separate** system, not a replacement: `/vote` keeps working exactly as it did, and both
can run in the same week. Instead of a grid where you tick favourites, the arena shows
**two works at a time** and asks which is better — ten duels per voter by default.
`arena_core.py` (pure logic), `arena.py` (storage and session rules), `arena_web.py` (its
own Mini App at the `/arena` route, mounted onto the same server v1 uses via
`create_app(..., attach=...)`).

There is **no "Ничья" button**: it made not choosing the easiest answer on the screen, and a
ballot of ties says nothing. A tie is still a legal *pick* — `record_pick` accepts `TIE` and
`compute_standings` scores it half a point each — because ballots cast while the button
existed name it, and refusing it now would make an old ballot unreadable rather than merely
old.

The logic is a Python port of the reference implementation in [`import/`](import/) — same
pairing, same ranking, same rules — with one substitution: that module identifies a voter
by an invite code, and Telegram already knows who everybody is, so **the Telegram user id
is the code**. There are no codes to hand out or lose.

**Ranking is Bradley-Terry**, fitted by MM iteration and reported on the chess scale (1500
is the field average, +400 ≈ ten times more likely to win). A win counts for more when the
opponent is strong, so the table can rank two works that were never shown against each
other, and every row carries a **margin** — roughly one standard error. `/vote2 итоги` says
outright when first and second are not separated by more than noise, because a rating
without its error bar invites reading a 12-point gap as a result. The fit is
**order-independent by construction**: it refits from the whole vote table every time, so
the same votes in any order give identical output (there is a test; incremental Elo would
break it). Pairing deals in **rounds**, so exposure stays even — an under-exposed work gets
a misleadingly wide margin. `adaptive` mode instead seeds each pair on the work with the
widest error bar and matches it against a similar rating, keeping 30% random as a
corrective and falling back to pure random for the first 15 ballots, when the ratings are
still mostly prior.

Session rules, all enforced in `arena.py`: **one voter, one ballot, for ever**; a finished
ballot **never** reopens; re-entering **resumes** with the same pairs and picks rather than
re-dealing (or a voter could re-roll until they liked their matchups); a submit for any
position other than the one the server has is **returned unchanged**, so a double tap, a
retry or a stale tab cannot count twice.

A mistap is **taken back with «← Назад»**, as many times as needed, all the way to the first
pair — `undo_pick` drops the last entry of the picks list and `position` is derived from its
length, so there is no incremental state to unwind (the fit is order-independent anyway).
The one pair that cannot be taken back is the one that *finished* the ballot: an undo that
reopened a closed ballot would be a reopen under another name.

In the duel itself a work is shown as **all of its photos**, not just the first: a snap
scroller with a count, dots and arrows, and a **⛶ zoom** that opens the picture full screen
with pinch, double-tap and drag-to-pan. The gestures are handled by hand rather than left to
the browser — native pinch and native scroll-snap want opposite `touch-action` values, and an
unhandled pinch inside a Mini App drags the whole app down instead of magnifying anything.
Choosing is still **one tap on the work**; a tap is measured from `pointerdown` (the same
rule `vote_web.py`'s reel uses) so a swipe through the photos never casts a vote.

Somebody who opens the arena again after finishing is told **«Вы уже проголосовали»** rather
than being sent to a refused session, and gets the **top of the table** — picture, name,
rating — from `GET /arena/api/top`. That route is deliberately separate from the
administrators-only `/api/standings` and opens only once *your own* ballot is closed: a
running ranking in front of an unfinished voter is exactly the bias the pairing exists to
avoid, but behind a closed ballot it can no longer reach any of their picks.

Commands mirror `/vote` so knowing one is knowing the other — `/vote2` (duels, plus a
status panel for an administrator), `/vote2 выбрать` (moderation: admit works, pairs per
voter, pairing mode, open/closed), `/vote2 собрать` (scan `#итогинедели` into the arena's
**own** store and media), `/vote2 chat` (draft an announcement for the group), `/vote2 итоги`
(the table), `/vote2 очистить` (delete the arena and nothing else). `/голосование2` is
accepted too.

**This used to be `/arena`,** and that word now belongs to the pet game below. The voting
system underneath is unchanged — only re-spelled. Announcements already sitting in the
group carry a `?start=arena` deep link, so that payload still opens *this*: a button in a
message must not start opening a different feature than the text around it describes.

**What a plain voter sees is one button.** Bare `/vote2` in a DM gives an administrator the
status panel — standings, «Открыть арену», «Модерация», «Собрать», «Взять из v1»,
«Объявление», «Рейтинг», «Очистить» — and gives everybody else «Открыть арену» and nothing
else: no callback buttons, no `?mode=admin` link, not even the top three from the status
block (which is exactly what the Mini App withholds until you have finished voting). The
admin actions are refused twice over anyway — each callback is bound to the one user id it
was built for, and the command it replays re-checks admin status — but a button that only
ever answers "не для тебя" reads as a permission the reader has, so it is not shown at all.
Administrator here means a Telegram admin of the home chat, a runtime delegate, or a
`PRIVILEGED_MANAGEMENT_USERNAMES` name, the same gate the rest of this file uses. In a
group, everybody (administrators included) gets the same `?start=arena` deep link, since a
`web_app` button is private-chat only.

`/vote2 chat` reuses **v1's announcement composer** rather than growing a second one: the
draft is parked in the same `vote_chat_flows` dict, tagged `system: "arena"`, and only the
button on the finished post differs (`_announce_button`). One pending draft per admin across
both systems — they share the force-reply convention, so two live drafts would both be
waiting on a reply and the wrong one could swallow it. An untagged flow still means v1. The
arena's button is always the `?start=arena` deep link and never `VOTE_MINIAPP_SHORT_NAME`: a
Direct Link short name is registered against one url in BotFather, and that one is v1's page.

**What the two systems share is a process, a port, the admin/membership checks and the
announcement composer.**
Separate directory (`DATA_DIR/arena`), separate files, separate photos, separate
moderation, separate commands. `/vote2 импорт` is the only bridge and it runs one way, on
demand, **by copying**: it takes the works v1 has *admitted* into the arena (with their
photos), leaves v1's poll untouched, and they arrive **unadmitted** — this system moderates
for itself, and inheriting an admit decision made for a different vote is exactly the quiet
coupling that turns two systems into one. Clearing either one leaves the other whole;
there are tests for both directions.

### `/arena` — the pet game

> **Two interfaces, one game.** The chat menu (`pets_ui.py`, inline buttons) and the
> **Mini App** (`pets_web.py`, a real page — see "The pet game as a Mini App" below) drive
> exactly the same `pets.py` state through the same functions. Neither is a copy of the
> other's layout, and nothing is playable in only one of them except taming and changing
> the pet's photo, which need a Telegram photo and therefore stay in the chat.

A creature you buy, name, dress and level up, and send at other people's creatures. The
third game in the bot and the first one that spends coins on something **permanent** —
which is also why it exists: `economy.py` notes that with one rentable title as the only
drain, balances only ever grew. This is the sink.

**It spends the same coins `/stat` and `/shop` show, not a second currency.** That is the
whole reason chat activity funds the game rather than sitting beside it.

The loop is: buy a **клетка** (100), **приручить** a creature by sending a photo and a name
(50), spend coins on **Сила / Здоровье / Ловкость / Удача / Магия** (no ceiling; the
cost curve is the only limit), buy **оружие,
амулет, перчатки, сапоги**, build the **Ферма**, then fight. Opponents are drawn uniformly from every attackable
pet, with unlimited rerolls and no level or combat-power window. A win starts at 5–10 coins
and 100 pet XP, then moves from 75% for farming a pet 3+ levels below to 125% for beating
one 3+ levels above. An attacker who is 7+ levels above the target is stopped by the guard
instead: the attempt is spent, the attacker gets 5 pet XP, and no combat, gold, debit or
drop occurs. **A non-draw loss transfers 5% of the loser's current coins and diamonds to
the winner**, with no debt. Each creature level
gives **+1 to every stat**, on top of whatever was bought.

The equipment catalogue contains **exactly 500 unique weapons** plus the other slot gear:
75 cursed, 250 common, 120 uncommon, 50 rare and 5 legendary. Each weapon code has at most
one owner in the entire chat; unequipped items can be gifted to another tracked pet or sold
back for a modest amount. Shared shop stock, arena drops and legendary pity all skip codes
already held by anyone in the chat. The daily storefront shows 10 rotating non-cursed
weapons with rarity filters. Cursed weapons only drop in the arena. The collection shows
only chat-wide discoveries and their current owner, never the
catalogue's total size or unknown placeholders. Items can be locked; rare and legendary sales/gifts require
a one-time server confirmation, while gifts require pet level 3 and have a 24-hour sender
cooldown plus an ID/code/timestamp audit trail.
Arena drops automatically fill an empty equipment slot or replace a weaker item in the
same slot; the previous item stays in the bag. Fight-result images show each pet's weapon,
rarity and icon-based bonuses directly under HP, followed by the equipped amulet and its
passive effect, with dividers separating equipment from the base-stat receipt.
The arena keeps an append-only changelog behind the 📰 Обновления button, which shows a red
dot until a member opens it. Entries shipped in `pets_updates.UPDATES` need a deploy;
administrators can append one from Telegram instead with `/arenanews` (or `/аренановости`),
which works in the group or the bot DM and takes a headline on the first line and an
optional body on the rest. Those entries are stored per chat, always sort after the shipped
ones, and are escaped rather than rendered as HTML, so typed markup cannot break the send.
Publishing one restores the red dot for everybody. The command is deliberately absent from
the registered Telegram command menu, like the other admin-only commands.
Chat administrators also get a private `Денежный аудит` Mini App button. It selects any
tracked user and graphs the last 24 hours, 3 days or 7 days hour-by-hour, stacked by quest,
casino, PvP, PvE, farm, sales, bonuses and other ledger sources. Gross credits, debits and
net change are separate (especially for casino stakes), with the raw reasons below the
graph. The rolling audit depth is 50,000 operations. Coins derived directly from chat XP
are labelled separately because the legacy XP balance has no per-transaction timestamps.
Administrators can use `/testfight` from the group or the bot DM to pit their pet against
a random existing opponent in the main chat. It runs the normal combat and result-image
pipeline but deliberately records no fight, XP, gold, drop, loss debit or banked-fight use;
the public caption labels it as a test and the message is sent with notifications enabled.
Weapon names use familiar household junk and concrete origins such as «с Авито», «из
гаража» and «на синей изоленте», with one-line descriptions; storefront entries are
separated by blank lines for quick scanning.
The shop's amulet/gloves/boots tabs open that slot's shop shelf — only the items actually
on sale, unpaginated, each with a buy button — rather than the slot's full catalogue. The
catalogue (`slot_view`, reachable from the shelf) mixes ~30 drop-only trophies with the two
purchasable items and sorts owned gear first, so which page the buy button landed on
depended on how much the player already owned; that is what made the shop look like it
sold nothing but weapons.
Shop weapon prices are tied to combat value rather than catalogue position: commons cost
10–20 coins, uncommon weapons roughly 50–70, and the five shop rares 130–155.
Every daily storefront injects an unowned 10-coin starter weapon when its normal rotation
has none, so the six-hour REFERENCE level-1 farm shift (14 coins) always buys one on its
own; a shorter shift pays less and may need a repeat trip or the hourly passive income to
top it up first. Higher rarities remain long-term goals, while resale stays at a low 20%
(rounded down, including below five coins for the starter tier).
The purchasable accessories in the four non-weapon slots (amulet, gloves, boots and the
new shield slot) price the same way -- previously hand-picked numbers up to 1,100 coins
that predated `shop_price_for_bonuses` and never followed the weapon rebalance. Three
shields are permanent shop stock; another seven are arena/farm drops.
Rarity weights make a legendary about 0.94% of weapon drops; if an unowned legendary has
not appeared for 500 eligible wins, the next win guarantees one. Aggregate-only economy
telemetry tracks passive minting, sales, gifts, arena gold and drops.

The accessory drop catalogue adds 30 amulets, 30 boots and 30 gloves. Boots and gloves
use ordinary stat trade-offs; every amulet has a separate machine-readable passive shown
in the equipment UI and replayed deterministically from the fight seed. Passives cover
opening, attack, defence, healing and comeback hooks. Two legendary utility effects act
at settlement: Collector raises the item-drop chance from 8% to 10%, while Survivor
keeps 30% of the normal loss penalty. All 90 additions are drop-only. They share the
existing 8% item roll without replacing the five-weapon legendary pity pool.

Every current pet also carries a live four-scroll loadout: three regular magic/skill
scrolls and a fourth ultimate that can resolve at most once per fight. The loadout is
chosen from the editable 30+10 table in `pets_scroll_catalog.py` and can be changed in
both Telegram and the Mini App. Live arena and mob fights automatically choose between
normal attacks, Defend and off-cooldown scrolls. Defend reduces the next incoming hit;
an equipped shield can add its own barrier, reflection, heal, cleanse or other hook.
Skill-enabled pets receive a small Strength-based HP addition and a larger action cap;
fighters restored from old snapshots remain on the original HP and ten-attack rules so
stored replays stay deterministic.

At startup, the one-time `unique_weapons_202608` migration removes «Швабра на изоленте»
(`w003`) from every old inventory and grants each former owner 100 coins. Other historic
duplicate weapon codes are reduced to one copy, preferring an equipped copy and refunding
the removed copy at purchase price (shop) or resale value (drop).

The **Farm** sends a pet away for a player-chosen **1-8 hour** shift, picked from eight
buttons (four per row) when the run is started. While it is away the pet cannot start a
fight of its own -- but, unlike before, it is no longer immune to attack: any other player
can still find and fight it, same as any other pet. Its 10 levels yield 14–33 coins and
50–95 pet XP at the six-hour reference length; a shorter shift pays a bit less per hour
(0.85x at 1 h), a longer one a bit more (1.15x at 8 h), on top of scaling linearly with the
hours chosen. The item-find chance also scales with hours, from 0.5% at 1 h up to 6% at
8 h (6 h stays at the original 3%), and RARITY now scales with hours too: only 7-8 h shifts
can roll a legendary, and -- now that loot is rolled at settlement rather than reserved up
front -- a farm find can be a weapon, subject to the same chat-wide one-copy rule as every
other weapon. A well improves coins, a sprinkler improves XP, garden beds raise the base
find chance by +5 points at every length, and a tractor improves both rewards; none of them
change how long a shift takes, since that is now the player's choice. A run can also be
recalled early for a "❌ Забрать сейчас" button, which pays only for whole hours actually
worked (a cancel under one hour pays nothing) at THAT shorter length's rate -- quitting
early costs the long-run bonus, it does not just prorate it. Level and building bonuses are
snapshotted when a shift starts (so buying an upgrade mid-shift only affects the next trip),
while gold/XP/loot are rolled once, deterministically, at settlement -- reproducibly on a
retry -- and settled once after restarts, then announced persistently in the owner's bot DM.
The same 10 Farm levels now also passively bank 1–5 coins per complete hour with 24–480
coins of storage. Collection is lazy (opening an arena balance screen settles it), but the
checkpoint and credit share one atomic ledger write, so a retry or restart cannot pay the
same hour twice. The retired separate passive facility is removed from the menu; its old
upgrade costs are refunded once in full at startup.

**Everyone starts with room for 5 fights.** The bank gains **one fight every hour** until
it reaches that capacity. The cage adds up to 4 spaces, every two Farm levels add one (up
to 5), and each qualifying `#япокрасил` adds one space for the next seven calendar days.
Ordinary message volume never changes this. Telegram replays do not duplicate a painting
buff, and `/deletepokras` removes it. The arena always shows the current bank, its maximum
and the countdown to the next +1 fight; when full, it says so instead of showing a reset.

`/pet` prints the card — photo, level, stats, gear, fights and wins — and works **in the
group as well as the DM**, since it is the one screen meant to be shown off. `/arena` itself
is DM-only: every button on it spends the presser's coins, and a menu posted in the group
would put one member's wallet in front of 190 people.

Opponent cards show the creature and combat stats but deliberately omit its computed power
rating. Fight results use the full uncropped pet images and put a red/grey `remaining / max
HP` bar directly below each one, so the margin of victory is visible without reading the
combat transcript.

**The fight is the point, and the fight is written out.** Every blow is a line from a bank
of ~240 variants — dodges where the creature is distracted by a butterfly, crits it did not
see coming, blocks the armour ate. Those lines are the deliverable, so they carry two rules
the tests enforce: **no emoji** (the persona voice), and **no grammatical gender** — names
are user-supplied, so every template is written to read correctly whatever it is handed.
Numerals are the same trap: `92 очков` is wrong Russian, so a damage figure may only be
followed by a word that does not decline.

The maths lives in **one file**, `pets_config.py`, and nothing is duplicated out of it:

```text
cost(L -> L+1) = round(STAT_COST_BASE * L ** STAT_COST_EXPONENT)   # 1 coin -> 189
HP             = BASE_HP     + health   * HP_PER_POINT   * dominance
damage         = BASE_DAMAGE + strength * DAMAGE_PER_POINT * dominance
dodge/crit/armor = MAX * stat / (stat + K)                          # saturating, never 100%
```

Saturating curves rather than linear ones, because a linear chance either does nothing at
level 5 or hits 100% long before level 80. The **dominance bonus** is the asked-for rule: a
stat 30% above the opponent's gives 30% more — compared per stat, once, at the start, and
applied **only to the stat-derived part**, since `BASE_HP` and `BASE_DAMAGE` are a floor
everybody gets rather than a reward for out-scaling somebody.

Tuned against the chat's **measured** earn rate, so three stats to level 80 (~20,700 coins)
is ~5.5 months for a p75 member and ~2 for the chat's busiest — and 15 for somebody who
never writes. Fights land at **~20 blows, ten a side, at every level**: measured medians
10/10/10 at levels 1/40/80. Holding that flat is why `HP_PER_POINT` (19) so far outruns
`DAMAGE_PER_POINT` (2.2) — dodge and crit both grow with level, so HP has to grow faster
than damage just to keep the length constant.

The 500 weapons live as deterministic immutable data in `pets_weapon_catalog.py`; combat
and trade plumbing remain in the existing pet modules. Retuning the economy is still
editing constants and catalogue data rather than changing the fight engine.
**[`PETS_BALANCE.md`](PETS_BALANCE.md)** has the full tables, the reasoning, and the honest
list of what is still wrong.

Split the way `cabinet.py` and `poker.py` already are: `pets_config.py` (numbers),
`pets.py` (state, storage, wallet), `pets_combat.py` (the fight, deterministic given a
seed), `pets_flavor.py` (the jokes), `pets_ui.py` (every screen as a pure
`(text, keyboard)`), `pets_web.py` (the Mini App), and only Telegram I/O in
`bot_listener.py`.

#### The pet game as a Mini App (`pets_web.py`)

Mounted at **`/pets`** on the same aiohttp server the voting page runs (`_attach_extra` in
`run_bot_listener`), opened by the **🎮 Открыть игру** button at the top of `/arena` in a
DM. It is a *client*, not a transcription of the button menu — the button layout is shaped
by what a Telegram message can do, and none of those constraints apply to a page:

| The chat menu does this… | …because | The page does this |
|---|---|---|
| one screen at a time, always back through the hub | a message is one message | six tabs — Герой / Сумка / Лавка / Арена / Ферма / Ещё — with a pinned HUD carrying coins, fights and the XP bar |
| three separate screens per equipment slot (`shop_slot_view`, `bag_items_view`, `slot_view`) | a keyboard cannot filter | one bag, filtered by slot and rarity, sorted by either |
| 6–20 rows a page, everywhere | a keyboard is small | scrolling lists |
| one opponent per tap, rerolled blind | one message to draw in | the whole field, sorted by how close each is to your power |
| a verdict and two rendered PNGs | a chat cannot animate | the fight **plays out** — HP bars and blows in the order they landed |
| gift by typing an exact `@username` | no picker exists in a keyboard | pick the recipient from a list |
| two shops behind different buttons | they were built at different times | one shop, tabbed by slot |

**One state call, one action endpoint.** `GET /api/state` returns everything a screen
draws, and *every* mutation (`POST /api/action`) returns the same payload freshly computed
— so the client holds no model of the rules and no screen can drift out of step with the
server. `POST /api/attack` runs `pets_combat.simulate` + `pets.record_fight` exactly as the
bot does and hands back the rounds to replay.

**Item art is a placeholder, by design.** `GET /pets/img/<code>.svg` serves a real file
from `DATA_DIR/pets/items/<code>.png|webp|jpg` when one exists, and otherwise generates a
**210×210** SVG keyed on the item's own code — rarity colour, slot glyph, a stable speckle
pattern, so an item looks the same everywhere and can be learned by sight before any art
exists. Dropping files into that directory replaces placeholders with no code change.
There are 596 items, which is why they are generated rather than shipped. The tile is
**always square** (`aspect-ratio: 1`) whatever the source turns out to be, and the name
under it **wraps instead of being clipped** — an item you cannot read the name of is not
one you can choose between.

**Pet photos.** A pet's picture lives on Telegram's servers as a `file_id` and nowhere
else, so the page cannot point an `<img>` at it. `GET /pets/img/pet/<user id>.jpg` fetches
it through the Bot API **once per file_id**, stores it under `DATA_DIR/pets/portraits/`
(named after a hash of the id, so a new photo is a new URL and the cache never needs
invalidating) and serves it from disk thereafter. A pet with no photo, an unknown id, or a
download that fails all return a **coloured placeholder with the creature's initial**,
keyed on its id so the colour is stable — a roster of opponents has to render even when one
picture is missing. Portraits appear in the HUD, the hero paperdoll, every arena opponent
and the ranking.

**Framing is a rectangle, not a cut.** Tapping the portrait opens a cropper — drag to pan,
pinch or slider to zoom — and what is saved is `{x, y, size}` in the photo's own pixels
(`pets.set_portrait_crop`), applied as CSS. Identical model and formula to the vote board's
cropper (`vote_web.applyFrame`), deliberately: the picture is re-rendered from a `file_id`
every time, so pixels cut here could never be un-cut. A crop may hang off the photo's edge —
that is how "show the whole thing, letterboxed" is expressed, and why this cannot be
`object-fit`. Changing the photo **clears** the crop; a square that centred one figurine
would land anywhere on the next.

**Changing the photo works from the page.** A Mini App *can* produce a picture — a file
input and a canvas is all it takes; what it cannot produce is a `file_id`. So the page
re-encodes the pick to ≤1280px and POSTs the bytes to `/api/portrait`, which decodes them
through Pillow (proving they are an image, dropping EXIF, bounding the size) **before**
handing them to Telegram as a photo sent to the owner's own chat — the one destination that
is not noise, and doubles as their receipt. The id Telegram mints is what gets stored, so
the chat menu's pet card shows exactly what the page does. That route reads its body off
the stream against its own 8 MB ceiling rather than through `request.read()`: the
application-wide `client_max_size` is 1 MB, and an ordinary phone photo is two or three
times that.

**Quests: the board and «Выполненные».** The board (`GET /api/quests`) lists only what is
still to do. A quest leaves it as soon as a moderator accepts it and is never dealt again:
painting, rune and arena quests are once ever (a cooldown of 0, see
`quests._cooldown_until`, which `submit` already enforced), and a real-life quest comes
back only after its own cooldown. Finished quests have a page of their own: the
**✅ Выполненные квесты** button at the top of the tab opens `GET /api/quests/done`
(`quests.completed`), one card per quest with the day it was accepted, what it paid and a
link to the post that proved it. In Telegram it is the **✅ Выполненные** button under the
board (`pets_ui.quests_done_view`). `/quests` (or `/квесты`) opens the board straight from
the ☰ menu; like `/arena` it is DM-only, so in a group it answers with a link to the DM
(`?start=quests`). Every Telegram quest screen starts with **🌐 Открыть в вебе**, which opens
the Mini App on the same screen (`?view=quests`, `?view=questsdone`). The list is read from
the per-player `done` map, so the
chat-wide caps on history and submissions never drop a card. Arena paints are rune quests
in the catalogue but live on the `gear` board, so every board lookup goes through
`quests._board_kind`.

**What is deliberately not there:** taming (it needs a photo *and* a name in one flow, and
the chat already has it), and casino/quests, which are stubs in `pets_ui.py` too — absent
rather than reproduced as dead ends.

Authentication, mounting and the "pictures need no header" exception are vote_web's,
unchanged. The one dependency it cannot supply itself is the player's live chat XP (the
coin balance derives from it) — injected as a `resolve_player` callable, the same way
`is_member` is.

### Coins, the shop, and anti-farming

Coins are a **real ledger** (`economy.py`), not the derived `xp // 10` display they used
to be. The earned half is still derived, and only what cannot be derived is stored:

```text
balance = coins_for_xp(xp) + bonus + received - spent
```

That means existing members were grandfathered automatically — on the first run `spent`
is 0 for everyone, so the opening balance is exactly the number `/stat` had been showing
all along. No migration script had to be right once. Balance is clamped at zero, because
`/deletepokras` can remove 200 XP (20 coins) that may already have been spent.

Commands (any tracked chat):

- `/coins` — balance and banked streak freezes
- `/shop` — catalogue, marked ✅ affordable / 🔒 too expensive / ⏳ on cooldown
- `/buy title <текст>` — purchase

Administrator commands, none of them advertised in the menu:

| command | where | what |
|---|---|---|
| `/посадить_семечко`, `/plant` | chat or DM | open the planting ceremony |
| `/preview [id]` | DM | look at a scheduled post before the chat does |
| `/buttons` | DM | build a post with 1–5 buttons and live tap counters |
| `/replant` | DM | re-post the planting announcement, start the tree over |
| `/badgeadmin [-] @user` | DM | delegate custom-badge rights |
| `/badge` | DM | create, award and remove custom badges |
| `/weekwinner`, `/deletepokras` | DM | weekly winner badge; remove a figurine credit |
| `/работы [@user]`, `/works [@user]` | chat or DM | every `#япокрасил` work, numbered like `/stat` |

### Menu button and the fallback menu

The bot publishes its command list to Telegram at startup (`setMyCommands`), so the
client shows a tappable ☰ **Menu** next to the input field and nobody has to know a
command exists. `/arena` is first in both scopes and `/quests` right below it. DMs then get
`/cabinet /stat /works /top /shop /tree /vote /pet`; groups then get `/stat /works /top /shop
/tree /vote /pet /duel`.
`/works` is the menu spelling of `/работы`, for the same reason as `/plant`. Wallet actions
belong in the DM where a balance isn't public,
and `/cabinet` is absent from the group menu on purpose — it only works in a DM, so a
group button for it would just answer "напиши мне в личку".

The two aliases are spelled without a space because Telegram only accepts `[a-z0-9_]` in
a registered command name: **`/top all` cannot be a menu entry at all**. Both spellings
work when typed — `/top all` = `/topall`, `/top pokras` = `/toppokras` = `/stat pokras`.
The procrastinator list is capped at `PROCRASTINATOR_LIST_SIZE` (10) names, on demand and
in the automatic digest alike: it is a public call-out, and past about ten names it stops
reading as a nudge and starts reading as a wall. Admin-only commands — `/badge`, `/weekwinner`, `/deletepokras`,
`/badgeadmin`, `/replant`, `/preview`, `/buttons`, and the two planting spellings — are deliberately
**not** advertised: putting them in front of all 190 members would invite a wave of "нужны
права администратора". Registration is best-effort: the bot starts fine without a menu.

Because `_match_allowed_chat` never matches a private chat, `/stat`, `/top`, `/shop` and
`/coins` used to be silent no-ops in a DM. They now fall back to the configured home chat
(`_stats_entry_for`), the same way `/cabinet` and the summary pipeline already did — a
published menu must not contain commands that do nothing where it is published.

**Any unhandled DM gets the menu back.** After every specific handler has declined —
commands, summary keywords, both force-reply flows — a private message
the bot has no answer for is replied to with the cabinet menu instead of silence. It never
fires in a group, stays quiet while somebody is mid-way through a force-reply step
(another member's pending flow doesn't mute you), and a burst of messages produces one
menu rather than one each (`MENU_FALLBACK_COOLDOWN_SECONDS`, 60s; set 0 to answer every
message). Somebody the stats don't know yet gets a short welcome instead of six buttons
leading to six empty screens.

### Личный кабинет (`/cabinet`)

`/cabinet` in the bot's DM opens a button-driven personal cabinet (`cabinet.py`). Sent in
a group it just points the member at the DM — it shows one person's balance and offers
buttons that spend their coins, neither of which belongs in a group.

```text
👤 Личный кабинет

Леонид Уросов

🧩 🗣️ Голос чата 15  ▓▓▓▓▓▓▓▓▓░
🪙 Монеты: 841
📈 Место в рейтинге: 4 из 191
🔥 Серия: 6 дней
❄️ Заморозок в запасе: 1

[📊 Статистика] [🏪 Магазин]
[🎨 Мои работы] [🏅 Значки]
[✏️ Титул]      [💸 Перевод]
[🔄 Обновить]
```

Sections navigate **in place** by editing the same message (`editMessageText`), so the DM
never fills up with dead menus, and every leaf screen carries a ◀️ Назад button. Buying
from the shop is one tap; the two actions that need free text — setting a title, sending
coins — open a force-reply prompt and only debit once the reply arrives.

- 📊 **Статистика** — the exact `/stat` card the group sees, so the cabinet never becomes
  a second, subtly different source of truth
- 🏪 **Магазин** — one button per item, with the same ✅/🔒/⏳ marks
- 🎨 **Мои работы** — showcase links plus **every** `#япокрасил` work, one per line, 30 to
  a page with ⬅️ Новее / Старее ➡️ buttons (the page rides in the button, so it survives a
  restart like everything else here).
  ✏️ Переименовать renames one by position (`3 Дредноут`, up to 32 chars; a bare number
  clears it). 🗑 Удалить removes one of your own, behind a confirmation — it writes a
  permanent tombstone, costs 200 XP and a figurine, and can drop a level or painter rank with
  it, so it is never a single tap. Both the name and the confirm button carry the work's
  **message_id**, not its position: deleting compacts the numbering, so a position could
  point at a different work by the time the second tap arrives. The confirm handler also
  checks the message_id belongs to that member, so a hand-crafted callback cannot delete
  somebody else's work.
- 🏅 **Значки** — admin-granted badges in their own section **first** (split on
  `Badge.custom`, since those are the only ones somebody chose to give you), then earned
  ones, then how the two levelled badges are earned, then `📦 Открыто: N из M`: the 17
  chat-level names, the 13 painting ranks, the two automatic badges (once each — their
  levels never run out), and however many custom badges the chat has defined.
- ✏️ **Титул** — the one force-reply purchase flow

Each button carries its owner's user id inside its `callback_data`, so a forwarded menu is
inert (`Это чужой кабинет.`) and navigation keeps working across a process restart —
unlike the admin `/badge` flows, only the two text-entry prompts hold server-side state.
Views are rendered as HTML with every user-controlled string escaped.

**Render cost.** A button press must not wait on Telegram. Two caches keep it cheap:

- `_CABINET_CHAT_REF_CACHE` — the group's chat id and `@username`, needed only to build
  `t.me` links, resolved once per process instead of twice per press. A failed resolution
  is not cached, so a transient outage doesn't permanently break links.
- `_CABINET_CONTEXT_CACHE` — the resolved member, XP and rank, for
  `CABINET_CONTEXT_TTL_SECONDS` (45s) per person. The underlying `resolve_stat_target`
  re-reads every recorded day file (~70 ms at 60 days × 190 members) and can refetch
  today's transcript from Telegram, which is far too much to repeat per tap.

Balances, titles and streak freezes are deliberately **not** cached — every view reads
them straight from the ledger, so a purchase shows up immediately rather than 45 seconds
later. Screens with no links (main, shop, title, send, badges) resolve no chat entity at
all; only Статистика and Мои работы do.

The shop sells one thing:

| Item | Price | Effect |
|---|---|---|
| `title` Свой титул | 400 | Custom title under your name in `/stat` and the cabinet, 30 days |

The work critique and the streak freeze were removed from the catalogue; their delivery
code and the freeze machinery are left in place, so re-listing either is adding one
`ShopItem` back — the same "disabled, not removed" convention the XP cooldown already
follows.

Member-to-member transfers were removed too. **That took the economy's only always-on
sink with it**: transfers used to burn 10% of every gift, and now the sole drain is a
400-coin title every 30 days against ~1,000 coins a month for an active member. Balances
will grow. `received` is still read by `balance()`; it is now where the arena puts the
share it takes from a duel's loser, and it is money only — reputation no longer reads it.

If delivery of a purchase fails the coins are refunded, so a debit and its effect are
never left half-applied.

**Note on reach:** because coins track XP, the economy is only meaningful for roughly the
top quarter of the chat. The median member earns ~3 coins/week and will not realistically
buy anything. That is a property of the curve, not the prices.

**Anti-farming.** Per-day ceilings on the scored counters — 1,500 words, 25 media, 100
replies — applied when a day is *computed*, so they never reach back and reprice an
already-recorded day. Measured against 1,579 real person-days these bite 30, 67 and 48
days respectively, all genuine outliers (the worst real day was 11,025 words from one
person). `messages`, `chars`, active days and the hour histogram are never capped, since
they describe what actually happened.

A per-message XP cooldown is implemented but **ships disabled** (`XP_MESSAGE_COOLDOWN_
SECONDS = 0`). Measured against this chat's own 62k cached messages, the standard 30–60s
advice suppressed 42–50% of all media, because painters post several angles of one model
back to back — it is an XP cut aimed at the most engaged members, not an anti-farming
measure. Setting the constant non-zero re-enables it.

The activity block stays compact and uses dot-separated thousands:

```text
🛠️ Рабочее место: ссылка
💎 Моя лучшая: ссылка
Фигурок: 12 (#япокрасил)
Активных дней: 96 (🔥 Серия: 11 дней)
💬 Сообщений: 1.842 (19.2 в день)
```

The streak note is hidden when the current streak is zero.

A `#япокрасил` post counts only when the member **sent it themselves**. A forwarded message
carries the original caption, hashtag included, so it earns no figurine, XP, coins, farm
ticket or scroll — whether it is somebody else's work or the member's own post from a
channel (`telegram_fetch.is_forwarded`). The live counter (`listener.is_figurine_post`) and
the day's recount from the transcript (`stats.compute_day_stats`) both refuse it; the
forward still counts as an ordinary message. Telegram gives no sign of a forward sent with
"hide sender name", so that one still reads as an original.

The two showcase lines link straight to the person's own post and sit immediately above
`Фигурок:`:

- `💎 Моя лучшая` — `#моялучшая`
- `🛠️ Рабочее место` — `#рабочееместо` or `#рабочее_место`; Telegram treats `_` as part
  of a hashtag, so both spellings are matched separately

Both require an attached photo or video, exactly like `#япокрасил`, so a text-only
message that merely mentions the tag never becomes somebody's link. Each line is omitted
entirely when that person has no such post. Only the **newest** post of each tag is
linked, since both describe a current state that a later post supersedes — the full
history is still stored, so that display choice can be changed later without a re-scan.
Neither tag awards XP or a badge, and neither is covered by `/deletepokras` (that command
remains specific to `#япокрасил` figurine credit).
Both links ride on the figurine line, named for what they are (`🛠️ Рабочее место`,
`💎 Моя лучшая`).

`/stat` is deliberately **compact** — it is posted into a busy group, where a reply that
fills the screen pushes the conversation away. One line per fact, related facts sharing a
line (XP and coins; active days and streak; messages and favourite hour), each badge group
on one line, and only the **10 newest works** (`STAT_WORKS_SHOWN`). With more than ten, a
last line points at the rest: `📂 Все 34: /работы @user`.

A new **painting rank** is announced once:

```text
@user получил новое звание «⚪ Ученик грунта»! 🎉🎊🥳
```

Chat levels are tracked but deliberately **not** announced: they are frequent, they come
from the same handful of people, and the level is always visible in `/stat` and the
cabinet. The watermark is still maintained, so restoring the announcement is two lines and
needs no migration.

The last observed level is persisted per chat, so a promotion is announced only once
across `/stat` calls and process restarts. Existing users are silently baselined when
this feature is first deployed; only later promotions generate announcements. Level
checks run during `/stat` and the daily stats rollover.

There are exactly **two automatic badges**, each with levels that never run out:

- 📅 **Завсегдатай N** — a level for every **30 active days** (days with at least one message)
- 💬 **Собеседник N** — a level for every **1,000 messages**

There used to be a dozen (five painting steps, message steps, streaks, night shifts,
gambling, a gallery, `#янепидор`, weekly-contest participation). After a few months nearly
every regular held most of them, so the block took half of `/stat` while telling nobody
anything — and the painting steps repeated the painter rank two lines above. Day files
still record every counter those badges read, so bringing one back is a display change,
not a re-scan.

Custom badges are rendered **first**, on their own `✨ Уникальные значки` line, above the
automatic ones — they are the only badges somebody chose to give this person. The split is on
`Badge.custom`, so a weekly-contest win (assigned by an administrator, but *won*) stays
with the earned ones.

The last line of `/stat` is a `t.me/<bot>?start=cabinet` deep link — one tap opens the
member's cabinet instead of dropping them into an empty DM where they would still have to
know a command. `/start` (with or without the payload) opens the cabinet too. The link is
omitted entirely when no bot username is available.

Badges appear near the end of `/stat`, immediately before the newest works. Every work is a
compact clickable entry (newest first), showing `номер. Название` once it has been named in
the cabinet and a bare number until then. The number always stays visible even for a named
work: `/deletepokras` takes it as its argument, so replacing it with a name would leave an
administrator nothing to point at.

**`/работы [@user]`** (or `/works`, the spelling the menu can hold) lists **every** tracked
work in the same compact form and numbering, split across as many messages as Telegram's
4,096-character limit needs, and self-deletes like `/stat`. Nothing is ever trimmed from the
history — `/stat` just shows less of it. In a DM the links still point into the group (a
private chat has no `t.me/c/` address; building them from the DM used to leave `/stat` in a
DM with no works at all).

A post recorded live without a message id cannot be linked, so it takes **no number
anywhere** (`stats.numbered_figurine_posts`) — `/stat`, `/работы`, the cabinet and
`/deletepokras` all skip it the same way, so one number always names one work.

Custom badges are created and awarded with `/badge` in a private chat with the bot.

Who may do that: Telegram administrators of the home chat, the hardcoded delegates in
`PRIVILEGED_MANAGEMENT_USERNAMES`, and anybody an administrator delegates at runtime:

```text
/badgeadmin              list current delegates
/badgeadmin @username    grant
/badgeadmin - @username  revoke
```

`/badgeadmin` is administrators-only and DM-only — a delegate can award badges, but not
appoint further delegates. A delegate sees a **🛠️ Выдать значок участнику** button in
their `/cabinet`, which opens the same `/badge` menu rather than a second implementation.
That button decides only what is *drawn*; the callback re-verifies permission before
acting, so a menu left open after a revoke cannot still hand out badges.

`/badge` itself: The bot shows these inline options:

- **Создать значок** asks for `<emoji> <name>`, for example `🎯 Меткий глаз`. What counts
  as an emoji is the character's Unicode **category** (`So`), plus the keycap and
  variation-selector marks — not a hand-written list of blocks, which is what refused
  `⭐ Майор` (U+2B50 sits outside every range that list named, as do ⌛, ⏰ and ⭕).
  `Sm` (`+`, `=`) deliberately does not qualify on its own, so a missing emoji is still
  caught.
- **Выдать значок** shows the chat's saved custom badges, then asks for the recipients.
- **🤫 Выдать без уведомления** is the same award with **no group announcement**. A
  separate button rather than a toggle on the menu: a toggle carries a state the
  administrator has to read back before tapping, and misreading it publishes something
  that was meant to stay quiet. The administrator's own DM confirmation is never
  silenced — it is the only thing telling them the award landed — and it ends with
  `Без объявления в чате.` so the choice is visible after the fact.
- **Забрать у участника** takes one badge from one member, leaving the definition alone.
  Not announced in the group: an award is good news worth sharing, having one taken away
  is not something to publish about somebody.
- **Удалить значок совсем** deletes the definition *and* every assignment of it, behind a
  confirmation that spells out how many members currently hold it. Assignments are
  cleared rather than left dangling — a leftover would be invisible but would still count
  towards somebody's collection total and would come back if the id were reused.

**Every screen below the menu has ◀️ Назад** — the same label the pet game and the cabinet
use, so every menu in the bot gets out the same way. It returns to the root menu *and*
forgets what the abandoned step had gathered (selected badge, the quiet flag), so backing
out of Выдать and into Удалить cannot act on what the previous step chose. The
irreversible delete confirmation carries it too: leaving `🗑 Да, удалить` as the only
button meant the only way *not* to delete was to ignore the message. On the steps that ask
for **text** the way back is the word `назад` rather than a button, because Telegram allows
one `reply_markup` per message and a force-reply cannot also carry an inline keyboard; the
prompt says so. `отмена` still drops the flow entirely — `назад` keeps it.

Custom definitions and assignments are persisted per chat under the existing stats
cache. Awarding the same badge to the same member twice is idempotent.

**Several recipients at once.** The recipient prompt accepts a list separated by commas,
semicolons or newlines — `@one, @two` or one name per line, up to 30 at a time:

```text
@one, @two
Алексей Белявский
```

Spaces are deliberately **not** a separator: plenty of members are tracked under a
two-word display name, and splitting on whitespace would go looking for people who do not
exist. Repeats are dropped, both by spelling (`@user` / `user`) and after resolution, so
naming the same person twice awards once and counts once.

Names that resolve to nobody do not discard the rest — the ones that were found are
awarded and the failures are listed back (`Не нашёл в статистике: @ghost`). Only when
*nothing* matched does the flow re-prompt instead of awarding.

A **new** award is announced in the group chat, once, however many people it went to:

```text
@user получил уникальный значок: 🎯 Меткий глаз
@one, @two, Алексей Белявский получили уникальный значок: 🎯 Меткий глаз
```

Only on a genuinely new award — re-running the flow must not post it again, and eight
recipients must not mean eight posts. Recipients are named by `@username` so they are
actually notified, falling back to their display name when they have none. Best-effort:
the badge is already recorded by the time this sends, so a failed announcement costs the
message, never the badge. The menu and its
force-reply steps expire after ten minutes and remain bound to the administrator who
opened them. The bot verifies that the person using the DM menu is still an
administrator of the configured home chat. The explicitly delegated
`@sultan_kembayev` account has the same DM-management permission without requiring
group administrator status. `/badge` is silently ignored in groups.

The weekly winner is assigned separately by a chat administrator in the bot's private
chat, using the contest's sequence number rather than the calendar week:

```text
/weekwinner 1 @username
```

Only one winner can occupy each numbered week. Repeating the same assignment is
idempotent; trying to give that week to somebody else is refused. `/stat` displays
`🏆 Победитель Недельного Конкурса ×N`, where N is that person's number of winning weeks.
`/weekwinner` is silently ignored in groups.

If a counted `#япокрасил` Telegram post was deleted, an administrator can remove its
stale work link and figurine credit from the bot's private chat:

```text
/deletepokras @username 1
```

The final argument is the clickable work number shown in `/stat` or `/работы`; number 1
is the newest work. Removing it also removes one figurine and its 200 XP, then the remaining
work numbers are compacted. A persistent tombstone prevents a stale transcript cache
from restoring the deleted submission. `/deletepokras` is silently ignored in groups.

On startup, the normal recent-day stats catch-up backfills the new hashtag fields from
the raw transcript cache without recomputing or changing anybody's historical XP. That
scan covers the last 30 days (`HASHTAG_BADGE_BACKFILL_DAYS`) and only revisits days that
already have stats. Anything older than the window keeps whatever it was recorded with —
a hashtag introduced before then is only tracked from the window's start onward.

## Model choice

`config.py` defines `RECOMMENDED_MODELS`, curated as of July 2026: `gpt-5.4-mini`
(default -- fast, cheap, a big step up from the old `gpt-4o-mini`), `gpt-5.5` (flagship,
best quality, similar latency to 5.4), `gpt-5.4-nano` (fastest/cheapest, fine for quiet
chats), plus `gpt-5`/`gpt-5-mini`/`gpt-5-nano` and the legacy `gpt-4o`/`gpt-4o-mini`.
Set `OPENAI_MODEL` in `.env`, pass `--model` on the CLI, or pick from the GUI's dropdown
(which also accepts typing in anything not on the list, for whenever this list goes
stale).

## Caching: the raw transcript, not the answer

The application timezone comes from `APP_TIMEZONE` and defaults to `Europe/Moscow`,
independently of the host machine's timezone. New caches are stored below a
timezone-specific subdirectory (for example `cache/transcripts/Europe_Moscow/`), so
pre-existing caches made with London calendar-day boundaries are not overwritten or
mixed into Moscow days.

What's expensive and reusable is *reading the chat* -- what's cheap and always-fresh is
*answering a specific question about it*. So the tool caches per calendar day, per chat,
the raw fetched transcript (under `cache/transcripts/`), not the generated summary:

- A day that's fully in the past can't gain new messages, so once fetched it's cached
  indefinitely.
- Today (the day still in progress) is cached for 30 minutes (`transcript_cache.py`'s
  `TODAY_TTL_SECONDS`). A request within that window reuses the saved transcript; past
  it, the day is re-fetched and the file updated before answering.
- Every request -- "summary of today", "what did Anzhelika talk about today", asked five
  minutes apart by different people -- always gets its own fresh OpenAI call, just
  against a transcript that's often already on disk instead of freshly pulled from
  Telegram.

`--force` (CLI) / "Force refresh" (GUI checkbox) bypasses the cache and re-fetches every
day in the requested range regardless of freshness. The listener always uses the cache
when available; delete files under `cache/transcripts/` to force specific days to
refresh.

## Asking about a specific person, even if you don't @mention them

`/summary situation with Anzhelika` (no `@mention` of Anzhelika, possibly misspelled
or transliterated) still works: the LLM first notes it's a person-reference it couldn't
resolve to an exact username, then -- once the day's transcript is in hand -- a second
pass matches that name against the chat's actual participants (handles misspellings,
nicknames, and script transliteration, e.g. "Anzhelika" for a Cyrillic "Анжелика") and
scopes the summary to topics that person was involved in, including ones others
discussed *about* them without them posting.

The router receives the requester's username and display name, which lets it understand
first-person requests such as `/summary расскажи обо мне` without a rigid phrase list.
The final answering model also receives the exact original Telegram message—not only the
router's cleaned interpretation—and is told to prioritize the user's actual wording and
treat first-person pronouns relative to that sender. When the router selects the
requester, the listener confirms that identity using Telegram's numeric sender ID.

## Deploying the listener to Railway

Only `listener.py` runs on a server -- `gui.py` needs a display, and `main.py` is a
one-off you'd normally run locally. Railway can't do interactive phone/code logins, so
generate a portable session first:

1. **Locally**, with `.env` filled in: `python generate_session_string.py` (log in
   interactively, once) -- or if you already have a working local session file
   (`tg_summary_session.session` from an earlier `main.py`/`gui.py` login),
   `python convert_existing_session.py` instead, which skips the phone/code step
   entirely. Either way it prints a session string. (`debug_login.py` exists to
   diagnose a "no code received" problem, if that happens.)
2. Push this repo to GitHub (or use the Railway CLI to deploy without GitHub -- see
   below), then in Railway: **New Project → Deploy from GitHub repo** (or **Empty
   Project**, then `railway login && railway link && railway up` from this directory
   with the [Railway CLI](https://docs.railway.app/guides/cli), if you don't want to use
   GitHub). Railway will pick up the `Dockerfile` automatically (`railway.json` pins it
   explicitly).
3. In the Railway service's **Variables** tab, set everything from `.env.example`:
   `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SESSION_STRING` (the string from
   step 1 -- leave `TELEGRAM_SESSION` unset, it's not used when this is set),
   `OPENAI_API_KEY`, `OPENAI_MODEL`, `LISTENER_ALLOWED_CHATS` (**set this** -- see the
   warning above), `SUMMARY_QUEUE_DELAY_SECONDS`,
   `TELEGRAM_BOT_TOKEN` (if replies should come from a bot account instead of this one --
   see above).
4. Deploy. Check the Railway logs for `[listener] logged in as @...` to confirm it's
   running.

**Persistence is optional -- the listener works fine without it.** Without any
persistent disk, the transcript cache and Q&A history just reset to empty on every
redeploy/restart (a minor efficiency loss, not a functional break); the Telegram session
itself never needs one, since `TELEGRAM_SESSION_STRING` is just an env var. If you want
the cache/history to survive restarts: add a Railway **Volume** (not a Bucket -- a Bucket
is S3-style object storage and this app just writes plain files, so it doesn't apply),
mount it at any path (e.g. `/data`), and set `DATA_DIR=/data` in the service's Variables.

**Cost note:** this is a long-running worker (not a request-driven web service), so it
runs continuously and bills for uptime accordingly -- check Railway's current pricing
before leaving it deployed indefinitely.

## Notes

- Very active chats/ranges are automatically split into chunks, pre-summarized in parts,
  then merged into one final themed summary so topics that span chunks still get combined
  into a single entry.
- Media messages (photos, videos, stickers, voice notes, etc.) are included as tags like
  `[Photo]` so they factor into topic detection, but their content isn't analyzed.
- Anonymous/admin-posted messages are attributed to the channel/group name Telegram gives
  them, since Telegram doesn't expose the real sender in that case.
- The listener doesn't require a Telegram `@username` on your account -- triggering
  doesn't need @mentions at all anymore. Without one, it just logs a warning and skips a
  couple of minor "never target myself" safety checks in name resolution.
- Every question the listener answers (and its full answer) is recorded under `history/`
  (`history.py`) -- one small index file plus one file per answer. The GUI's History tab
  reads this; it's also there if you'd rather grep the files directly.
- **👍 to delete.** Reacting with a thumbs-up (from your own account) on any message the
  bot or your account sent -- a summary, a `/stat`/`/top` reply, whatever -- deletes
  it almost immediately, as a one-tap cleanup shortcut. It never touches other people's
  messages, even though your account may have delete rights over the whole chat.
