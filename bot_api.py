"""Thin async wrapper around Telegram's Bot HTTP API (https://core.telegram.org/bots/api)
-- used by bot_listener.py to run a bot account alongside the Telethon user session that
listener.py drives. Deliberately minimal: just the handful of methods bot_listener.py
needs (getMe, getUpdates via long polling, message/photo/document send and edit, deleteMessage,
setMessageReaction, sendChatAction, answerCallbackQuery, getChatAdministrators,
getChatMember), not a full SDK.

Confirmation flows (cabinet, badges, shop, etc.) use inline-keyboard buttons +
callback_query rather than reactions (like the Telethon listener uses for its own
confirmations): receiving *other users'* reactions via getUpdates (message_reaction
updates) requires the bot to be a chat admin, while callback_query from the bot's own
inline keyboard requires no special rights at all.
"""

import json
import mimetypes
from pathlib import Path

import aiohttp

from errors import ChatSummaryError

# Telegram's own cap on a photo caption (sendPhoto, "0-1024 characters after entities
# parsing"). A caption one character over is rejected outright, so a caller with a longer
# text sends it as a plain message instead of losing the post.
CAPTION_LIMIT = 1024

# Everything a chat member can send (Bot API ChatPermissions): a mute takes all of it.
SEND_PERMISSIONS = (
    "can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos",
    "can_send_videos", "can_send_video_notes", "can_send_voice_notes", "can_send_polls",
    "can_send_other_messages", "can_add_web_page_previews",
)
# The rest of ChatPermissions, which a mute leaves to the chat's defaults.
_OTHER_PERMISSIONS = ("can_change_info", "can_invite_users", "can_pin_messages", "can_manage_topics")


def _api_error(method: str, data: dict) -> ChatSummaryError:
    """The error for a call Telegram refused. Carries Telegram's error_code and, for a
    "Too Many Requests", its retry_after in seconds -- what a mailing to many people
    (bot_users.deliver) needs in order to wait instead of losing everybody after the limit.
    The message stays exactly what it always was, so nothing that reads it changes."""
    error = ChatSummaryError(f"Telegram Bot API {method} failed: {data.get('description', data)}")
    error.error_code = data.get("error_code")
    error.retry_after = (data.get("parameters") or {}).get("retry_after")
    return error


class TelegramBotAPI:
    def __init__(self, token: str, session: aiohttp.ClientSession):
        if not token or not token.strip():
            raise ChatSummaryError("Telegram bot token is missing.")
        self._base_url = f"https://api.telegram.org/bot{token}"
        self._file_base_url = f"https://api.telegram.org/file/bot{token}"
        self._session = session

    async def _call(self, method: str, _http_timeout: float = 20.0, **params) -> object:
        params = {k: v for k, v in params.items() if v is not None}
        try:
            async with self._session.post(
                f"{self._base_url}/{method}", json=params, timeout=aiohttp.ClientTimeout(total=_http_timeout)
            ) as resp:
                data = await resp.json()
        except aiohttp.ClientError as e:
            raise ChatSummaryError(f"Telegram Bot API request failed ({method}): {e}") from e

        if not data.get("ok"):
            raise _api_error(method, data)
        return data["result"]

    async def _upload(self, method: str, form: aiohttp.FormData, _http_timeout: float = 60.0) -> object:
        """_call's twin for multipart requests -- same error handling, same result
        unwrapping. Separate because Telegram takes a file only as form data, never as
        JSON, and because an upload deserves a longer timeout than an API call."""
        try:
            async with self._session.post(
                f"{self._base_url}/{method}", data=form, timeout=aiohttp.ClientTimeout(total=_http_timeout)
            ) as resp:
                data = await resp.json()
        except aiohttp.ClientError as e:
            raise ChatSummaryError(f"Telegram Bot API upload failed ({method}): {e}") from e

        if not data.get("ok"):
            raise _api_error(method, data)
        return data["result"]

    async def get_me(self) -> dict:
        return await self._call("getMe")

    async def get_chat_administrators(self, chat_id) -> list[dict]:
        return await self._call("getChatAdministrators", chat_id=chat_id)

    async def get_chat_member(self, chat_id, user_id: int) -> dict:
        return await self._call("getChatMember", chat_id=chat_id, user_id=user_id)

    async def ban_chat_member(self, chat_id, user_id: int) -> None:
        """Remove somebody from a group and keep them out (bot_listener's /banuser). Their
        messages stay: revoke_messages would also wipe every work they ever posted."""
        await self._call("banChatMember", chat_id=chat_id, user_id=user_id, revoke_messages=False)

    async def unban_chat_member(self, chat_id, user_id: int) -> None:
        """Lift a ban. only_if_banned, so that this never kicks out somebody who is in the
        chat right now -- which is what a bare unbanChatMember does to a current member."""
        await self._call("unbanChatMember", chat_id=chat_id, user_id=user_id, only_if_banned=True)

    async def restrict_chat_member(self, chat_id, user_id: int, muted: bool) -> None:
        """Mute somebody (bot_listener's /mutebot): no text and no media of any kind, until
        lifted -- they stay in the chat and keep reading. muted=False lifts it.

        Every right not about sending is passed as True, and so is every right on a lift:
        a member's restriction can only take rights away from the chat's defaults, so True
        means "the chat's default", which is how the Bot API lifts a restriction."""
        permissions = {name: True for name in _OTHER_PERMISSIONS}
        permissions.update({name: not muted for name in SEND_PERMISSIONS})
        await self._call(
            "restrictChatMember", chat_id=chat_id, user_id=user_id,
            permissions=permissions, use_independent_chat_permissions=True,
        )

    async def get_user_profile_photo(self, user_id) -> str | None:
        """The largest available profile-photo file id, if Telegram exposes one to the bot."""
        photos = await self._call("getUserProfilePhotos", user_id=user_id, limit=1)
        groups = photos.get("photos") if isinstance(photos, dict) else None
        if not groups or not groups[0]:
            return None
        return groups[0][-1].get("file_id")

    async def download_file(self, file_id: str) -> bytes:
        """Fetch a Bot API file by id for server-side composition into a new image."""
        meta = await self._call("getFile", file_id=file_id)
        file_path = meta.get("file_path") if isinstance(meta, dict) else None
        if not file_path:
            raise ChatSummaryError("Telegram did not return a file path")
        try:
            async with self._session.get(
                f"{self._file_base_url}/{file_path}",
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                resp.raise_for_status()
                return await resp.read()
        except aiohttp.ClientError as e:
            raise ChatSummaryError(f"Telegram file download failed: {e}") from e

    async def get_updates(self, offset: int | None = None, timeout: int = 30) -> list[dict]:
        # HTTP read timeout must exceed Telegram's own long-poll `timeout` param below, or
        # every poll would spuriously time out client-side right as Telegram is about to
        # respond.
        return await self._call(
            "getUpdates",
            _http_timeout=timeout + 10,
            offset=offset,
            timeout=timeout,
            # message_reaction is never delivered unless asked for by name, and only in a
            # chat where the bot is an administrator -- it carries the moderator's ✍️
            # delete (see bot_listener.handle_moderator_reaction). chat_member is the same
            # kind: joins and leaves, which the voting rule's 24 hours are measured from
            # (see vote_eligibility.JoinLog). my_chat_member is somebody blocking or
            # unblocking the bot in their DM -- the "заблокировали" of the /vote panel's
            # list of who has the bot started (see bot_users.py).
            allowed_updates=[
                "message", "callback_query", "message_reaction", "chat_member", "my_chat_member",
            ],
        )

    async def send_message(
        self,
        chat_id,
        text: str,
        reply_to_message_id: int | None = None,
        reply_markup: dict | None = None,
        parse_mode: str | None = "Markdown",
        disable_notification: bool = False,
        entities: list[dict] | None = None,
    ) -> dict:
        # parse_mode=None (plain text) is for callers echoing uncontrolled text (e.g.
        # someone's display name) straight into the message -- Telegram's legacy
        # Markdown mode rejects the WHOLE message outright if _/*/`/[ don't balance
        # (e.g. exactly one underscore in a name), which a real username can easily
        # trigger by accident. Nothing about that text is meant as formatting, so there's
        # no reason to risk the parse at all for those callers.
        params = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": reply_markup,
        }
        if entities:
            # The formatting as a list of entities (an administrator's own message, see
            # tg_markdown) instead of markup to parse -- Telegram takes one or the other.
            params["entities"] = entities
            params["parse_mode"] = None
        if disable_notification:
            params["disable_notification"] = True
        if reply_to_message_id is not None:
            params["reply_parameters"] = {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
        return await self._call("sendMessage", **params)

    async def copy_message(
        self, chat_id, from_chat_id, message_id: int, reply_markup: dict | None = None,
    ) -> dict:
        """Send a copy of an existing message -- text with its formatting, a picture with
        its caption -- without the "Переслано от" header a forward would carry. How a
        note an administrator wrote in the DM reaches the other administrators exactly as
        they wrote it (see bot_listener's "/vote админам"). Returns the new MessageId."""
        return await self._call(
            "copyMessage", chat_id=chat_id, from_chat_id=from_chat_id, message_id=message_id,
            reply_markup=reply_markup,
        )

    async def send_photo(
        self,
        chat_id,
        photo: str,
        caption: str | None,
        reply_to_message_id: int | None = None,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
        caption_entities: list[dict] | None = None,
    ) -> dict:
        """Send a Telegram photo file_id with an optional caption and inline keyboard.
        `caption_entities` carries the caption's formatting instead of `parse_mode`."""
        params = {
            "chat_id": chat_id,
            "photo": photo,
            "caption": caption or None,
            "parse_mode": None if caption_entities else parse_mode,
            "caption_entities": caption_entities or None,
            "reply_markup": reply_markup,
        }
        if reply_to_message_id is not None:
            params["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": True,
            }
        return await self._call("sendPhoto", **params)

    async def send_media_group(self, chat_id, media: list[dict]) -> list[dict]:
        """Post pictures Telegram already has (InputMediaPhoto items with file_ids) as
        ONE album. Like send_media_group_files, it takes no reply_markup: a caller that
        needs a button sends it in a message of its own."""
        return await self._call("sendMediaGroup", chat_id=chat_id, media=media)

    async def send_photo_file(
        self,
        chat_id,
        path,
        caption: str | None = None,
        reply_to_message_id: int | None = None,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
        disable_notification: bool = False,
    ) -> dict:
        """Upload a picture from disk and post it with an optional caption.

        send_photo's counterpart for files Telegram has never seen: that one takes a
        file_id or a URL, which the stage pictures (committed alongside the code, never
        posted before) have neither of. Read into memory in one go -- these are a few
        hundred kilobytes, sent once a day.
        """
        path = Path(path)
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        if caption:
            form.add_field("caption", caption)
        if parse_mode:
            form.add_field("parse_mode", parse_mode)
        if reply_markup:
            form.add_field("reply_markup", json.dumps(reply_markup))
        if reply_to_message_id is not None:
            form.add_field("reply_parameters", json.dumps(
                {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
            ))
        if disable_notification:
            form.add_field("disable_notification", "true")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        form.add_field("photo", path.read_bytes(), filename=path.name, content_type=content_type)
        return await self._upload("sendPhoto", form)

    async def send_media_group_files(
        self,
        chat_id,
        paths,
        caption: str | None = None,
        parse_mode: str | None = None,
        disable_notification: bool = False,
    ) -> dict:
        """Upload several pictures from disk as ONE album message.

        The arena posts a result board and its battle log together; two sendPhoto calls
        would arrive as two separate messages that Telegram is free to interleave with
        anything else. An album keeps them in one bubble, in order.

        The caption goes on the first photo, which is how Telegram shows an album's
        caption. Note that sendMediaGroup accepts no reply_markup at all -- a caller that
        needs buttons has to send them separately.
        """
        paths = [Path(path) for path in paths]
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        if disable_notification:
            form.add_field("disable_notification", "true")
        media = []
        for index, path in enumerate(paths):
            attachment = f"file{index}"
            item = {"type": "photo", "media": f"attach://{attachment}"}
            if index == 0 and caption:
                item["caption"] = caption
                if parse_mode:
                    item["parse_mode"] = parse_mode
            media.append(item)
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            form.add_field(
                attachment, path.read_bytes(), filename=path.name, content_type=content_type,
            )
        form.add_field("media", json.dumps(media))
        return await self._upload("sendMediaGroup", form)

    async def send_document_file(
        self,
        chat_id,
        path,
        caption: str | None = None,
        reply_to_message_id: int | None = None,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
    ) -> dict:
        """Upload a file from disk as a DOCUMENT, not a photo.

        sendPhoto is the wrong door for the vote board (vote_image.py): Telegram
        re-encodes a photo, caps it at 10000px of width plus height, and refuses a side
        ratio past 20:1 -- all three of which a one-column-per-three-works board of a
        whole contest walks straight into as it gets longer. A document arrives byte for
        byte and has none of those limits, which is also what makes it worth saving.

        The longer upload timeout is the point of not reusing _call: these are megabytes,
        not a JSON message.
        """
        path = Path(path)
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        if caption:
            form.add_field("caption", caption)
        if parse_mode:
            form.add_field("parse_mode", parse_mode)
        if reply_markup:
            form.add_field("reply_markup", json.dumps(reply_markup))
        if reply_to_message_id is not None:
            form.add_field("reply_parameters", json.dumps(
                {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
            ))
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        form.add_field("document", path.read_bytes(), filename=path.name, content_type=content_type)
        return await self._upload("sendDocument", form, _http_timeout=180.0)

    async def set_my_commands(self, commands: list[dict], scope: dict | None = None) -> None:
        """Populate the client's own ☰ Menu button next to the input field.

        This is what makes the bot usable without anybody memorising a command: Telegram
        renders the list as a tappable menu. Registered per scope, so the group list can
        stay short while the DM list carries the full set.

        Best-effort -- a failure here leaves the bot fully functional, just without the
        menu, which is never worth refusing to start over.
        """
        try:
            await self._call("setMyCommands", commands=commands, scope=scope)
        except ChatSummaryError as e:
            raise ChatSummaryError(f"setMyCommands failed: {e}") from e

    async def edit_message_text(
        self,
        chat_id,
        message_id: int,
        text: str,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
    ) -> None:
        """Replace an already-sent message in place -- how the cabinet menu navigates
        between sections without leaving a trail of dead menus in the DM.

        Telegram rejects an edit whose text AND markup both match what is already there
        ("message is not modified"). That is an expected outcome of double-tapping a
        button, not a failure, so it is swallowed like the other best-effort calls here.
        """
        try:
            await self._call(
                "editMessageText",
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=parse_mode,
                link_preview_options={"is_disabled": True},
                reply_markup=reply_markup,
            )
        except ChatSummaryError as e:
            if "not modified" not in str(e).lower():
                raise

    async def edit_message_reply_markup(
        self, chat_id, message_id: int, reply_markup: dict | None = None
    ) -> None:
        """Change only a message's buttons, leaving its text alone.

        What takes a finished round's keyboard away without having to reproduce the text
        it was attached to -- reproducing it is how an edit turns into a rewrite that
        loses whatever the message actually said. Pass {"inline_keyboard": []} to remove
        the keyboard: an omitted reply_markup means "leave it as it is".
        """
        try:
            await self._call(
                "editMessageReplyMarkup",
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=reply_markup if reply_markup is not None else {"inline_keyboard": []},
            )
        except ChatSummaryError as e:
            if "not modified" not in str(e).lower():
                raise

    async def edit_message_caption(
        self,
        chat_id,
        message_id: int,
        caption: str,
        reply_markup: dict | None = None,
        parse_mode: str | None = None,
    ) -> None:
        """Replace a photo caption while keeping its image and inline keyboard."""
        try:
            await self._call(
                "editMessageCaption",
                chat_id=chat_id,
                message_id=message_id,
                caption=caption,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
        except ChatSummaryError as e:
            if "not modified" not in str(e).lower():
                raise

    async def delete_message(self, chat_id, message_id: int) -> None:
        try:
            await self._call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except ChatSummaryError:
            pass  # best-effort: already deleted, too old (>48h), or lacking rights

    async def delete_message_or_error(self, chat_id, message_id: int) -> str | None:
        """delete_message that says why it failed: None when deleted, else Telegram's
        reason -- for a caller that must not fail silently (bot_listener's /mutebot)."""
        try:
            await self._call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except ChatSummaryError as e:
            return str(e)
        return None

    async def send_chat_action(self, chat_id, action: str = "typing") -> None:
        """Shows the "typing…" indicator -- and, deliberately, is the one call here that
        does NOT swallow its error. It doubles as a free reachability probe: Telegram
        forbids a bot from opening a conversation, so this fails with a 403 for anyone who
        has never pressed Start, without sending them anything if they have."""
        await self._call("sendChatAction", chat_id=chat_id, action=action)

    async def set_message_reaction(self, chat_id, message_id: int, emoji: str, log=print) -> None:
        try:
            await self._call(
                "setMessageReaction", chat_id=chat_id, message_id=message_id,
                reaction=[{"type": "emoji", "emoji": emoji}],
            )
        except ChatSummaryError as e:
            # Best-effort ack -- never worth failing the request over -- but still
            # logged: a wrong/non-standard emoji (Telegram only accepts a specific set
            # of "quick reaction" emoji, see core.telegram.org/api/reactions) fails
            # exactly like this, silently, with no other symptom at all.
            log(f"[bot_api] setMessageReaction({emoji!r}) failed for chat {chat_id}, message {message_id}: {e}")

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, url: str | None = None,
        show_alert: bool = False,
    ) -> None:
        """`url` may be a t.me/<bot>?start=<payload> link: Telegram then opens the bot's
        DM with a Start button, which is the only way to reach somebody who has never
        started the bot -- it cannot write to them first.

        `show_alert` turns the toast into a dialog that stays until dismissed: the one way
        to show a person something private in a group, since only the presser sees it."""
        try:
            await self._call(
                "answerCallbackQuery", callback_query_id=callback_query_id, text=text, url=url,
                show_alert=True if show_alert else None,
            )
        except ChatSummaryError:
            pass  # best-effort: just stops the client-side loading spinner
