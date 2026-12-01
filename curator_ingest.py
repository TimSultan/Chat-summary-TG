"""Telegram ingestion, shared by live posts and resumable historical portfolio import."""

import asyncio
import re
from datetime import datetime, timezone

import curator
from telegram_fetch import is_forwarded, is_image_message, sender_display_name

TAG = re.compile(r'(?<!\w)#япокрасил(?!\w)', re.I)


async def import_post(client, entity, entry, message, log=print):
    if message is None or is_forwarded(message):
        return False
    group = [message]
    grouped_id = getattr(message, 'grouped_id', None)
    if grouped_id:
        nearby = await client.get_messages(entity, ids=list(range(max(1, message.id - 9), message.id + 10)))
        group = sorted([m for m in nearby if m and getattr(m, 'grouped_id', None) == grouped_id], key=lambda m: m.id)
    if not group or not any(TAG.search(m.raw_text or '') for m in group):
        return False
    if any(is_forwarded(m) for m in group):
        return False
    head = group[0]
    sender = await head.get_sender()
    author_id = head.sender_id
    if author_id is None or author_id <= 0:
        return False
    engagement = sum(sum(getattr(r, 'count', 0) for r in getattr(getattr(m, 'reactions', None), 'results', []) or [])
                     + (getattr(getattr(m, 'replies', None), 'replies', 0) or 0) for m in group)
    if await asyncio.to_thread(curator.known_work, entry, str(grouped_id or head.id), engagement,
                               sum(is_image_message(m) for m in group)):
        return False
    images = []
    for index, msg in enumerate(group):
        if not is_image_message(msg):
            continue
        # Network is async, disk writes and thumbnail generation are a single worker unit.
        data = await client.download_media(msg, file=bytes)
        if not data:
            raise RuntimeError(f'Could not download work image {msg.id}; sync will retry')
        images.append((f'c_{head.id}_{index}.jpg', data))
    return await asyncio.to_thread(
        curator.add_work, entry, work_id=str(grouped_id or head.id), author_id=author_id,
        name=sender_display_name(sender), username=getattr(sender, 'username', None),
        text='\n'.join(m.raw_text for m in group if m.raw_text),
        posted_at=head.date.astimezone(timezone.utc).isoformat(), message_id=head.id,
        images=images, engagement=engagement,
    )


async def sync(client, entry, log=print):
    """Backfill all old posts once, then scan since the last successful sync on restart.
    A pending eligibility extension also re-scans its earlier boundary, even when the
    normal import cursor has advanced. A failed pass does not acknowledge the backfill.
    """
    from telegram_fetch import resolve_chat
    entity = await resolve_chat(client, entry)
    await asyncio.to_thread(curator.initialize, entry)
    scan_started = curator.now()

    def cursor():
        with curator.database(entry) as db:
            metadata = dict(db.execute('SELECT key,value FROM meta'))
            since = metadata.get('rating_backfill_since')
            pending = since and metadata.get('rating_backfill_completed_since') != since
            previous = metadata.get('synced_at')
            if previous and pending:
                previous = min(datetime.fromisoformat(previous), datetime.fromisoformat(since)).isoformat()
            return previous, since if pending else None

    previous, backfill_since = await asyncio.to_thread(cursor)
    cutoff = datetime.fromisoformat(previous) if previous else None
    seen = set()
    count = 0
    # Telegram search returns the caption-bearing message of an album.
    async for message in client.iter_messages(entity, search='#япокрасил'):
        if cutoff and message.date < cutoff:
            break
        key = message.grouped_id or message.id
        if key in seen:
            continue
        seen.add(key)
        count += bool(await import_post(client, entity, entry, message, log))

    def finish():
        with curator.database(entry) as db:
            db.execute("INSERT INTO meta VALUES ('synced_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (scan_started,))
            if backfill_since:
                db.execute("INSERT INTO meta VALUES ('rating_backfill_completed_since',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (backfill_since,))
                eligible = db.execute('SELECT COUNT(*) FROM works WHERE eligible=1').fetchone()[0]
                promoted = db.execute("SELECT value FROM meta WHERE key='rating_backfill_promoted'").fetchone()[0]
                return eligible, int(promoted)

    backfill_result = await asyncio.to_thread(finish)
    if backfill_result is not None:
        eligible, promoted = backfill_result
        log(f'[curator] {entry}: rating backfill complete since {backfill_since}; '
            f'eligible={eligible}, previously imported promoted={promoted}, newly imported={count}')
    else:
        log(f'[curator] {entry}: imported {count} works')

    def recent():
        with curator.database(entry) as db:
            return [r[0] for r in db.execute('SELECT message_id FROM works WHERE month=?', (curator.now()[:7],))]
    ids = await asyncio.to_thread(recent)
    for offset in range(0, len(ids), 100):
        for message in await client.get_messages(entity, ids=ids[offset:offset+100]):
            if message:
                await import_post(client, entity, entry, message, log)


async def sync_loop(client, entries, log=print):
    for entry in entries:
        await asyncio.to_thread(curator.initialize, entry)
    while True:
        for entry in entries:
            try:
                await sync(client, entry, log)
            except Exception as exc:
                log(f'[curator] sync failed for {entry}: {exc}')
        # Background recovery, never a request or replay delay. Also refresh community
        # counts for this month's works, including votes on older messages.
        await asyncio.sleep(300)
