"""Work-rating and personal portfolio endpoints mounted inside the existing Hall / Telegram voting application."""

import asyncio
import re
import time

from aiohttp import web

import curator


def attach(app, entry, prefix, link_base):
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
        if month and not re.fullmatch(r'\d{4}-(?:0[1-9]|1[0-2])', month):
            raise web.HTTPBadRequest()
        link = await link_base(request)
        return await respond(request, lambda: curator.gallery(entry, prefix, link, month))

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
        link = await link_base(request)
        vote = (str(body.get('work_id', '')), body.get('level')) if body is not None else None
        target = request.query.get('target') if body is None else None
        return await respond(request, lambda: curator.queue(entry, user['id'], prefix, link, vote, target), private=True)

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
            data = hall_web.artist_payload(hall_of_fame.snapshot(entry), prefix, str(user['id']), link, entry)
            if data is None:
                name = ' '.join(str(user.get(k) or '') for k in ('first_name', 'last_name')).strip() or 'Мой профиль'
                data = {'artist': dict(key=str(user['id']), name=name, username=user.get('username'),
                                      avatar=None, painted=[], entries=[], badges=[], points=0)}
            data['owner'] = True
            data['title_max_length'] = curator.stats.WORK_NAME_MAX_CHARS
            return data
        return await respond(request, build, private=True)

    app.add_routes([
        web.get(prefix + '/api/curator/profile', profile),
        web.post(prefix + '/api/curator/profile', profile),
        web.get(prefix + '/api/curator/gallery', gallery),
        web.get(prefix + '/api/curator/queue', queue),
        web.post(prefix + '/api/curator/queue', queue),
        web.post(prefix + '/api/curator/preferences', preferences),
    ])
