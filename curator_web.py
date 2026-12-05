"""Work-rating and personal portfolio endpoints mounted inside the existing Hall / Telegram voting application."""

import asyncio
import re
import time

from aiohttp import web

import curator
import vote_eligibility
import work_comments


# A subscriber found allowed is not asked about again for this long: rating a run of
# works should not cost a Telegram round trip per medal. Refusals are never kept, so
# somebody who has just joined is let in on their next try.
ALLOWED_FOR = 600


def attach(app, entry, prefix, link_base):
    allowed_until = {}

    async def rating_block(request, user):
        """None when this person may rate works; otherwise what they are told. The rule is
        the weekly vote's: a member of Папка художников for at least a day."""
        from vote_web import _ELIGIBILITY_KEY
        if allowed_until.get(user['id'], 0) > time.monotonic():
            return None
        check = request.app.get(_ELIGIBILITY_KEY)
        if check is None:
            return None
        try:
            verdict = await check(user)
        except Exception:
            return 'Не получилось проверить, состоите ли вы в Папке художников. Попробуйте ещё раз чуть позже.'
        if verdict.can_vote:
            allowed_until[user['id']] = time.monotonic() + ALLOWED_FOR
            return None
        return verdict.message()

    async def respond(request, operation, private=False):
        started = time.perf_counter()
        def build():
            try:
                payload, status = operation(), 200
            except PermissionError as exc:
                payload, status = {'error': str(exc)}, 403
            except ValueError as exc:
                payload, status = {'error': str(exc)}, 400
            return web.json_response(payload, status=status, headers={
                'Cache-Control': 'no-store' if private or status != 200 else 'public, max-age=30',
                'Server-Timing': f'curator;dur={(time.perf_counter()-started)*1000:.1f}',
            })
        return await asyncio.to_thread(build)

    async def gallery(request):
        month = request.query.get('month')
        if month and month != curator.ALL_TIME and not re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])', month):
            raise web.HTTPBadRequest()
        sort = request.query.get('sort', 'new')
        if sort not in curator.SORTS:
            raise web.HTTPBadRequest()
        link = await link_base(request)
        return await respond(request, lambda: curator.gallery(entry, prefix, link, month, sort=sort))

    async def top(request):
        return await respond(request, lambda: {'artists': curator.top_artists(entry, prefix),
                                               'min_works': curator.RATING_MIN_WORKS,
                                               'best_works': curator.RATING_BEST_WORKS})

    async def queue(request):
        from vote_web import _authenticate
        body = None
        if request.method == 'POST':
            try:
                body = await request.json()
            except (ValueError, UnicodeDecodeError):
                raise web.HTTPBadRequest()
            if not isinstance(body, dict):
                raise web.HTTPBadRequest()
        user = await _authenticate(request, body)
        block = await rating_block(request, user)
        if block and body is not None and 'level' in body:
            # Refused before anything is written: neither the medal nor its comment.
            return web.json_response({'error': block, 'join_url': vote_eligibility.JOIN_URL}, status=403,
                                     headers={'Cache-Control': 'no-store'})
        link = await link_base(request)
        vote = (str(body.get('work_id', '')), body.get('level')) if body is not None else None
        target = request.query.get('target') if body is None else None
        note = body.get('comment') if body is not None else None

        def rate():
            # A comment typed on the rating card goes with the medal, in this one request:
            # posted first, so a comment refused (too long, too many) records nothing and
            # the card stays as it was; a repeat after a failed vote is posted only once.
            if note is not None:
                if not isinstance(note, dict):
                    raise ValueError('Некорректный комментарий.')
                if isinstance(note.get('text'), str) and note['text'].strip():
                    work_comments.add(entry, 'p' + vote[0], user, note['text'], note.get('anonymous', False), base=prefix)
            data = curator.queue(entry, user['id'], prefix, link, vote, target,
                                 stay=body is not None and body.get('stay') is True)
            if block and data.get('work'):
                data.update(rate_block=block, join_url=vote_eligibility.JOIN_URL)
            return data
        return await respond(request, rate, private=True)

    async def preferences(request):
        from vote_web import _authenticate
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise web.HTTPBadRequest()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        user = await _authenticate(request, body)

        def save():
            curator.set_hidden(entry, user['id'], body.get('hidden'))
            return {'hidden': body['hidden']}
        return await respond(request, save, private=True)

    async def profile(request):
        from vote_web import _authenticate
        import hall_web
        import hall_of_fame
        body = None
        if request.method == 'POST':
            try:
                body = await request.json()
            except (ValueError, UnicodeDecodeError):
                raise web.HTTPBadRequest()
            if not isinstance(body, dict):
                raise web.HTTPBadRequest()
        user = await _authenticate(request, body)
        link = await link_base(request)

        def build():
            if body is not None:
                curator.manage_work(entry, user['id'], str(body.get('work_id', '')),
                                    body.get('action'), body.get('title'))
            data = hall_web.owner_payload(hall_of_fame.snapshot(entry), prefix, user, link, entry)
            data['owner'] = True
            data['title_max_length'] = curator.stats.WORK_NAME_MAX_CHARS
            return data
        return await respond(request, build, private=True)

    # Deleting a work is for the chat's real administrators and the owner -- the vote
    # statistics' gate (is_stats_admin), not the wider one that also lets delegates in.
    async def is_admin(request, user):
        from vote_web import _IS_STATS_ADMIN_KEY
        check = request.app.get(_IS_STATS_ADMIN_KEY)
        try:
            return bool(check and await check(user))
        except Exception:
            return False

    async def admin(request):
        from vote_web import _authenticate
        user = await _authenticate(request)
        allowed = await is_admin(request, user)
        return await respond(request, lambda: {'admin': allowed}, private=True)

    async def admin_delete(request):
        from vote_web import _authenticate
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise web.HTTPBadRequest()
        if not isinstance(body, dict) or not isinstance(body.get('work_id'), str):
            raise web.HTTPBadRequest()
        user = await _authenticate(request, body)
        if not await is_admin(request, user):
            return web.json_response({'error': 'Удалять чужие работы могут только администраторы чата.'}, status=403,
                                     headers={'Cache-Control': 'no-store'})
        return await respond(request, lambda: {'deleted': curator.admin_delete(entry, user, body['work_id']),
                                               'work_id': body['work_id']}, private=True)

    app.add_routes([
        web.get(prefix + '/api/curator/admin', admin),
        web.post(prefix + '/api/curator/admin/delete', admin_delete),
        web.get(prefix + '/api/curator/profile', profile),
        web.post(prefix + '/api/curator/profile', profile),
        web.get(prefix + '/api/curator/gallery', gallery),
        web.get(prefix + '/api/curator/top', top),
        web.get(prefix + '/api/curator/queue', queue),
        web.post(prefix + '/api/curator/queue', queue),
        web.post(prefix + '/api/curator/preferences', preferences),
    ])
