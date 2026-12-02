"""Comment endpoints mounted on the Hall (work_comments.py holds the rules and the store).

GET  <prefix>/api/comments?work=<key>   anybody; with initData, also which are yours
GET  <prefix>/api/comments/mine         initData: comments under your own works
POST <prefix>/api/comments              {init_data, work, text, anonymous}
POST <prefix>/api/comments/delete       {init_data, work, id}
GET  <prefix>/api/reactions?work=<key>  anybody; with initData, also which one is yours
POST <prefix>/api/reactions             {init_data, work, emoji}: give, swap or take back

Every answer is the work's comments as they now stand, so the page never asks again.
The SQLite and file work runs in one worker thread per request: this event loop also
serves the ballots.
"""

import asyncio
import time

from aiohttp import web

import work_comments
import work_reactions

# "Is this person a chat administrator" is a Telegram round trip; a moderator's delete
# buttons can wait a few minutes for a change of rights.
MODERATOR_TTL = 300


def attach(app: web.Application, entry: str, prefix: str, link_base=None) -> None:
    moderators: dict[int, tuple[float, bool]] = {}

    async def is_moderator(request, user) -> bool:
        from vote_web import _IS_ADMIN_KEY
        check = request.app.get(_IS_ADMIN_KEY)
        if check is None:
            return False
        cached = moderators.get(user["id"])
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            allowed = bool(await check(user))
        except Exception:
            return False   # not kept: the next request asks again
        moderators[user["id"]] = (time.monotonic() + MODERATOR_TTL, allowed)
        return allowed

    async def respond(operation):
        started = time.perf_counter()

        def build():
            try:
                payload, status = operation(), 200
            except PermissionError as exc:
                payload, status = {"error": str(exc)}, 403
            except LookupError as exc:
                payload, status = {"error": str(exc.args[0] if exc.args else "Не найдено.")}, 404
            except ValueError as exc:
                payload, status = {"error": str(exc)}, 400
            return web.json_response(payload, status=status, headers={
                "Cache-Control": "no-store",
                "Server-Timing": f"comments;dur={(time.perf_counter() - started) * 1000:.1f}",
            })
        return await asyncio.to_thread(build)

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise web.HTTPBadRequest()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        return body

    async def read(request):
        from vote_web import _authenticate
        user = None
        if request.headers.get("X-Telegram-Init-Data"):
            try:
                user = await _authenticate(request)
            except web.HTTPUnauthorized:
                user = None   # an expired launch still reads, as anybody would
        moderator = await is_moderator(request, user) if user else False
        key = request.query.get("work", "")
        return await respond(lambda: work_comments.listing(
            entry, key, user["id"] if user else None, moderator, prefix))

    async def post(request):
        from vote_web import _authenticate
        body = await body_of(request)
        user = await _authenticate(request, body)
        moderator = await is_moderator(request, user)
        return await respond(lambda: work_comments.add(
            entry, body.get("work"), user, body.get("text"), body.get("anonymous", False), moderator, prefix))

    async def delete(request):
        from vote_web import _authenticate
        body = await body_of(request)
        user = await _authenticate(request, body)
        moderator = await is_moderator(request, user)
        return await respond(lambda: work_comments.delete(
            entry, body.get("work"), body.get("id"), user["id"], moderator, prefix))

    async def mine(request):
        from vote_web import _authenticate
        import hall_of_fame
        import hall_web
        user = await _authenticate(request)
        link = await link_base(request) if link_base else None
        return await respond(lambda: hall_web.inbox_payload(
            hall_of_fame.snapshot(entry), prefix, user["id"], link, entry))

    async def reactions(request):
        from vote_web import _authenticate
        user = None
        if request.headers.get("X-Telegram-Init-Data"):
            try:
                user = await _authenticate(request)
            except web.HTTPUnauthorized:
                user = None
        key = request.query.get("work", "")
        return await respond(lambda: work_reactions.state(entry, key, user["id"] if user else None))

    async def react(request):
        from vote_web import _authenticate
        body = await body_of(request)
        user = await _authenticate(request, body)
        return await respond(lambda: work_reactions.react(entry, body.get("work"), user["id"], body.get("emoji")))

    app.add_routes([
        web.get(prefix + "/api/reactions", reactions),
        web.post(prefix + "/api/reactions", react),
        web.get(prefix + "/api/comments/mine", mine),
        web.get(prefix + "/api/comments", read),
        web.post(prefix + "/api/comments", post),
        web.post(prefix + "/api/comments/delete", delete),
    ])
