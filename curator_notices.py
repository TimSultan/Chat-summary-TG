"""One opt-in, restart-safe announcement to the current curator roster.

CURATOR_CABINET_NOTICE=2026-12-01 authorizes this campaign. Freeze its recipients on
first execution and claim each send durably before contacting Telegram. A lost response
stays uncertain, rather than sending somebody a duplicate on the next deployment.
"""

import asyncio
import json
from html import escape

import bot_users
import curator
import stats

CAMPAIGN = 'curator-cabinet-2026-12-01'
ACTIVATION = '2026-12-01'


def message(bot_username):
    link = f'https://t.me/{bot_username}?start=curator'
    return (
        '🎖 <b>Вы получили значок куратора!</b>\n\n'
        'Теперь вы можете оценивать работы участников с тегом <b>#япокрасил</b>. '
        'В кабинет уже добавлены работы с 23 ноября.\n\n'
        '<b>Оценивать не обязательно</b>, но ваше мнение поможет авторам получить '
        'заслуженное признание, а сообществу — отметить сильные работы. '
        'Можно оценить одну работу или несколько — сколько удобно, без обязательств и дедлайнов.\n\n'
        'Выберите медаль и подтвердите оценку — следующая работа откроется автоматически.\n\n'
        f'<a href="{escape(link, quote=True)}">Открыть кабинет куратора через бота</a>\n\n'
        'Спасибо, что делитесь своим опытом и поддерживаете других художников! 🖌'
    )


def _prepare(entry):
    with curator.database(entry) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS curator_notices (
            campaign TEXT NOT NULL, user_id TEXT NOT NULL, state TEXT NOT NULL,
            message_id INTEGER, error TEXT, PRIMARY KEY(campaign,user_id))''')
        db.execute('BEGIN IMMEDIATE')
        key = 'notice_roster:' + CAMPAIGN
        if db.execute('SELECT 1 FROM meta WHERE key=?', (key,)).fetchone() is None:
            roster = sorted(uid for uid in stats.curator_ids(entry) if uid.isdecimal() and int(uid)>0)
            db.executemany('INSERT INTO curator_notices VALUES (?,?,?,NULL,NULL)',
                           [(CAMPAIGN, uid, 'pending') for uid in roster])
            db.execute('INSERT INTO meta VALUES (?,?)', (key, json.dumps(roster)))
        return [r[0] for r in db.execute('SELECT user_id FROM curator_notices WHERE campaign=? AND state=?',
                                        (CAMPAIGN, 'pending'))]


def _claim(entry, user_id):
    with curator.database(entry) as db:
        return db.execute('UPDATE curator_notices SET state=? WHERE campaign=? AND user_id=? AND state=?',
                          ('sending', CAMPAIGN, user_id, 'pending')).rowcount == 1


def _record(entry, user_id, state, message_id=None, error=None):
    with curator.database(entry) as db:
        db.execute('UPDATE curator_notices SET state=?,message_id=?,error=? WHERE campaign=? AND user_id=?',
                   (state, message_id, error, CAMPAIGN, user_id))


def summary(entry):
    with curator.database(entry) as db:
        return {r[0]: r[1] for r in db.execute('SELECT state,COUNT(*) FROM curator_notices WHERE campaign=? GROUP BY state',
                                              (CAMPAIGN,))}


async def send(api, entry, public_url, bot_username, *, log=print, interval=None):
    if not entry or not public_url or not public_url.startswith('https://') or not bot_username:
        raise ValueError('Curator announcement needs the chat, HTTPS Mini App URL and bot username')
    recipients = await asyncio.to_thread(_prepare, entry)
    text = message(bot_username)
    keyboard = {'inline_keyboard': [[{'text':'🎖 Оценить работы',
                                      'web_app':{'url':public_url.rstrip('/')+'/hall#/curator'}}]]}

    async def deliver_one(user_id):
        if not await asyncio.to_thread(_claim, entry, user_id):
            return  # Another worker already claimed it; final totals come from the journal.
        try:
            result = await api.send_message(int(user_id), text, parse_mode='HTML', reply_markup=keyboard)
        except asyncio.CancelledError:
            raise  # A claimed send is uncertain after cancellation; do not duplicate it.
        except Exception as exc:
            state = bot_users.outcome_for_error(exc) or 'uncertain'
            if bot_users.retry_after(exc) is not None:
                state = 'pending'  # Explicit rate-limit rejection is safe to retry.
            detail = f'{type(exc).__name__}:{getattr(exc, "error_code", "")}'
            await asyncio.to_thread(_record, entry, user_id, state, error=detail)
            raise
        await asyncio.to_thread(_record, entry, user_id, 'sent', message_id=result.get('message_id'))

    await bot_users.deliver(recipients, deliver_one, interval=interval)
    counts = await asyncio.to_thread(summary, entry)
    log('[curator_notice] ' + CAMPAIGN + ' ' + json.dumps(counts, sort_keys=True))
    return counts
