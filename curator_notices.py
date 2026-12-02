"""Retired invitation campaign. Legacy callers are inert; delivery history is kept."""

import curator

CAMPAIGN = 'curator-cabinet-2026-12-01'
ACTIVATION = '2026-12-01'


def message(bot_username):
    return 'Оценить работы #япокрасил можно в доске почёта.'


def _prepare(entry):
    # Retired campaign. Preserve its journal, never create recipients or deliveries.
    return []


def _claim(entry, user_id):
    return False


def _record(entry, user_id, state, message_id=None, error=None):
    return None


def summary(entry):
    with curator.database(entry) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='curator_notices'").fetchone():
            return {}
        return {r[0]: r[1] for r in db.execute('SELECT state,COUNT(*) FROM curator_notices WHERE campaign=? GROUP BY state',
                                              (CAMPAIGN,))}


async def send(api, entry, public_url, bot_username, *, log=print, interval=None):
    # Old callers and environment flags cannot reactivate role invitations.
    return {}
