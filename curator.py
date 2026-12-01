"""Independent #япокрасил portfolio and curator medals. All functions do blocking work;
call the complete operation in a worker thread. SQLite transactions make confirmations
idempotent across tabs and restarts; contest records and their points are never changed.
"""

import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import hall_of_fame as hall
import stats
from app_time import resolve_timezone

MIN_VOTES = 5
CURATORS = stats.CURATOR_TOP
LEVELS = {0: "Без медали", 4: "Бронза", 6: "Серебро", 8: "Золото"}
# Requested on 2026-12-01: include the previous calendar week as well as new posts.
# Keep this date fixed across restarts; a rolling cutoff would strand unrated works.
RATING_BACKFILL_DATE = '2026-11-23'


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def database(entry):
    root = hall._hall_dir() / hall._key(entry)
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "curator.sqlite3", timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA foreign_keys=ON')
        if db.execute('PRAGMA user_version').fetchone()[0] == 0:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS works (
                id TEXT PRIMARY KEY, author_id INTEGER NOT NULL, name TEXT NOT NULL,
                username TEXT, text TEXT NOT NULL, posted_at TEXT NOT NULL,
                month TEXT NOT NULL, message_id INTEGER NOT NULL, photos TEXT NOT NULL,
                thumb TEXT, fingerprint TEXT NOT NULL, eligible INTEGER NOT NULL,
                engagement INTEGER NOT NULL DEFAULT 0, published_at TEXT,
                UNIQUE(author_id, fingerprint));
            CREATE TABLE IF NOT EXISTS votes (
                work_id TEXT NOT NULL REFERENCES works(id), user_id INTEGER NOT NULL,
                level INTEGER NOT NULL CHECK(level IN (0,4,6,8)), created_at TEXT NOT NULL,
                PRIMARY KEY(work_id,user_id));
            CREATE TABLE IF NOT EXISTS preferences (
                user_id INTEGER PRIMARY KEY, hidden INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS works_author ON works(author_id);
            CREATE INDEX IF NOT EXISTS works_month ON works(month, published_at);
            """)
            db.execute("INSERT OR IGNORE INTO meta VALUES ('started_at', ?)", (now(),))
            db.execute('PRAGMA user_version=1')
            db.commit()
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def initialize(entry):
    stats.ensure_curator_badge(entry)
    with database(entry) as db:
        db.execute('BEGIN IMMEDIATE')
        started = db.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()[0]
        requested = datetime.fromisoformat(RATING_BACKFILL_DATE).replace(tzinfo=resolve_timezone()).astimezone(timezone.utc).isoformat()
        metadata = dict(db.execute("SELECT key,value FROM meta WHERE key IN ('rating_started_at','rating_backfill_since')"))
        if metadata.get('rating_backfill_since') != requested:
            # One transaction and one bulk UPDATE, including works already imported as
            # historical. Extend eligibility only; never reset votes or publication.
            floor = min(datetime.fromisoformat(metadata.get('rating_started_at', started)),
                        datetime.fromisoformat(requested)).astimezone(timezone.utc).isoformat()
            promoted = db.execute('''UPDATE works SET eligible=1
                WHERE eligible=0 AND julianday(posted_at)>=julianday(?)''', (floor,)).rowcount
            db.executemany('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', [
                ('rating_started_at', floor), ('rating_backfill_since', requested),
                ('rating_backfill_promoted', str(promoted)),
            ])
        return started


def _rating_started_at(db):
    row = db.execute("SELECT value FROM meta WHERE key='rating_started_at'").fetchone()
    return datetime.fromisoformat(row[0] if row else db.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()[0])


def known_work(entry, work_id, engagement, image_count):
    """Refresh community activity without downloading known albums on every scan."""
    with database(entry) as db:
        row = db.execute('SELECT photos FROM works WHERE id=?', (work_id,)).fetchone()
        if not row:
            return False
        db.execute('UPDATE works SET engagement=? WHERE id=?', (max(0, engagement), work_id))
        photos = json.loads(row[0])
        return len(photos) == image_count and all((hall.media_dir(entry, 'curator') / p).is_file() for p in photos)


def missing_media(entry):
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return []
    with database(entry) as db:
        return [r['message_id'] for r in db.execute('SELECT message_id,photos FROM works')
                if any(not (hall.media_dir(entry, 'curator') / p).is_file() for p in json.loads(r['photos']))]


def is_curator(entry, user_id, snapshot=None):
    return str(user_id) in stats.curator_ids(entry, snapshot)


def can_vote(entry, user_id):
    """Voting permission for an authenticated Telegram user, separate from the badge.

    Open by default. Read at each access check; changing a deployment's environment
    requires restarting its processes. Never use this for role display or notices.
    """
    if not str(user_id).isdecimal() or int(user_id) <= 0:
        return False
    flag = os.getenv('CURATOR_VOTING_OPEN', '1').strip().lower()
    return flag in ('', '1', 'true', 'yes', 'on') or is_curator(entry, user_id)


def work_token(entry, work_id):
    """Chat-scoped Telegram start payload (under Telegram's 64-character limit)."""
    # Scope to the same normalized identity as the Hall database, not its display
    # spelling. Ingestion, /start and the web app must all address the same store.
    return 'cw_' + hall._key(entry) + '_' + str(work_id)


def token_work_id(entry, token):
    if not isinstance(token, str) or not re.fullmatch(r'cw_[a-f0-9]{16}_-?[0-9]{1,20}', token):
        raise ValueError('Ссылка на работу недействительна.')
    work_id = token.rsplit('_', 1)[1]
    legacy = 'cw_' + hashlib.sha256(str(entry).encode()).hexdigest()[:16] + '_' + work_id
    if token not in (work_token(entry, work_id), legacy):
        raise ValueError('Эта работа недоступна в этом чате.')
    return work_id


def mark_live_work(entry, work_id):
    """Register live intent before racing the background importer. Existing works
    (including media repairs) never acquire a new receipt. Keep pending intent on crash.
    """
    with database(entry) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''INSERT OR IGNORE INTO meta(key,value)
            SELECT ?, 'pending' WHERE NOT EXISTS (SELECT 1 FROM works WHERE id=?)''',
            ('receipt:' + work_id, work_id))


def claim_receipt(entry, work_id):
    with database(entry) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT message_id FROM works WHERE id=?', (work_id,)).fetchone()
        if row and db.execute("UPDATE meta SET value='sending' WHERE key=? AND value='pending'",
                              ('receipt:' + work_id,)).rowcount == 1:
            return row[0]


def record_receipt(entry, work_id, state):
    with database(entry) as db:
        db.execute('UPDATE meta SET value=? WHERE key=?', (state, 'receipt:' + work_id))


def add_work(entry, *, work_id, author_id, name, username, text, posted_at,
             message_id, images, engagement=0):
    """One album is one work. Replays and byte-identical reposts never create a new vote.
    images are (filename, bytes), downloaded asynchronously by curator_ingest.
    Works before the persisted rating cutoff remain in portfolios outside the queue.
    """
    if not images or author_id is None:
        return False
    fingerprint = hashlib.sha256(b"".join(sorted(hashlib.sha256(b).digest() for _, b in images))).hexdigest()
    with database(entry) as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute("SELECT id,posted_at,eligible FROM works WHERE id=? OR (author_id=? AND fingerprint=?)",
                              (work_id, author_id, fingerprint)).fetchone()
        if existing:
            if existing[0] != work_id:
                # Backfill may encounter the original after its fresh repost. Keep
                # the earliest post and remove accidental queue eligibility/medals.
                date = datetime.fromisoformat(posted_at)
                if date < datetime.fromisoformat(existing['posted_at']):
                    eligible = date >= _rating_started_at(db)
                    db.execute('UPDATE works SET posted_at=?,month=?,message_id=?,eligible=?,engagement=? WHERE id=?',
                               (posted_at,date.strftime('%Y-%m'),message_id,int(eligible),engagement,existing[0]))
                    if not eligible:
                        db.execute('DELETE FROM votes WHERE work_id=?', (existing[0],))
                        db.execute('UPDATE works SET published_at=NULL WHERE id=?', (existing[0],))
                return False
            db.execute("UPDATE works SET engagement=? WHERE id=?", (max(0, engagement), existing[0]))
            old = db.execute('SELECT photos,thumb FROM works WHERE id=?', (work_id,)).fetchone()
            directory = hall.media_dir(entry, 'curator')
            old_names = json.loads(old['photos'])
            if len(old_names) >= len(images) and all((directory / p).is_file() for p in old_names):
                return False
            # A live album can arrive in several updates. Add later photos without
            # changing eligibility, identity or already confirmed votes.
            directory.mkdir(parents=True, exist_ok=True)
            for filename, data in images:
                if not hall._SAFE_NAME.fullmatch(filename):
                    raise ValueError('Invalid media name')
                (directory / filename).write_bytes(data)
            db.execute('UPDATE works SET photos=?,fingerprint=? WHERE id=?',
                       (json.dumps([n for n, _ in images]), fingerprint, work_id))
            if not old['thumb'] or not (directory / old['thumb']).is_file():
                thumb = hall._make_thumb(directory, images[0][0], None)
                db.execute('UPDATE works SET thumb=? WHERE id=?', (thumb, work_id))
            return False
        date = datetime.fromisoformat(posted_at)
        eligible = date >= _rating_started_at(db)
        directory = hall.media_dir(entry, 'curator')
        directory.mkdir(parents=True, exist_ok=True)
        names = []
        for filename, data in images:
            if not hall._SAFE_NAME.fullmatch(filename):
                raise ValueError('Invalid media name')
            (directory / filename).write_bytes(data)
            names.append(filename)
        thumb = hall._make_thumb(directory, names[0], None)
        db.execute("""INSERT INTO works
            (id,author_id,name,username,text,posted_at,month,message_id,photos,thumb,fingerprint,eligible,engagement)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (work_id, author_id, name, username, text, posted_at, date.strftime('%Y-%m'),
             message_id, json.dumps(names), thumb, fingerprint, int(eligible), max(0, engagement)))
        return True


def result(levels, engagement=0):
    """Medal suggestions form the base. At ten votes discard one lowest outlier.
    Community boost is capped at two points (one medal), harder for a higher base.
    The formula is ours, documented publicly; P&P does not publish its formula.
    """
    if len(levels) < MIN_VOTES:
        return None
    values = sorted(levels)
    if len(values) >= 10 and values[0] < values[1]:
        values = values[1:]
    base = sum(values) / len(values)
    boost = min(2, max(0, engagement) / (5 + 2 * base))
    score = min(10, base + boost)
    medal = 1 if score >= 8 else 2 if score >= 6 else 3 if score >= 4 else 0
    return dict(score=round(score, 2), base=round(base, 2), boost=round(boost, 2),
                medal=medal, ratings=len(levels))


def _payload(row, votes, base, link, hidden=False, full=False):
    photos = json.loads(row['photos'])
    rating = result(votes, row['engagement'])
    username = (row['username'] or '').lstrip('@')
    work = dict(id=row['id'], curator_work=True, author=dict(
        key=str(row['author_id']), name=row['name'], username=username or None,
        telegram=f'https://t.me/{username}' if re.fullmatch(r'[A-Za-z0-9_]{3,}', username) else None,
        avatar=f"{base}/avatar/{row['author_id']}"), posted_at=row['posted_at'],
        month=row['month'], thumb=f"{base}/media/curator/{row['thumb'] or photos[0]}",
        rating=None if hidden else rating, rating_hidden=hidden, ratings=len(votes),
        historical=not bool(row['eligible']),
        post_url=f"{link}/{row['message_id']}" if link else None)
    if full:
        work.update(text=row['text'], photos=[f'{base}/media/curator/{p}' for p in photos])
    return work


def _votes(db, condition, parameters):
    votes = {}
    for row in db.execute('SELECT v.work_id,v.level FROM votes v JOIN works w ON w.id=v.work_id WHERE ' + condition, parameters):
        votes.setdefault(row[0], []).append(row[1])
    return votes


def _queue(db, user_id, base, link):
    condition = '''FROM works w WHERE eligible=1 AND author_id!=?
        AND NOT EXISTS (SELECT 1 FROM votes v WHERE v.work_id=w.id AND v.user_id=?)
        '''
    pending = db.execute('SELECT COUNT(*) ' + condition, (user_id, user_id)).fetchone()[0]
    row = db.execute('SELECT * ' + condition + ' ORDER BY posted_at,id LIMIT 1', (user_id, user_id)).fetchone()
    # No other curators' scores are disclosed while deciding: avoid anchoring.
    work = _payload(row, [], base, link, full=True) if row else None
    return dict(pending=pending, work=work)


def queue(entry, user_id, base='/hall', link=None, vote=None, target=None):
    if not can_vote(entry, user_id):
        raise PermissionError('Оценивать работы могут кураторы: топ-15 холла и участники со значком «Куратор».')
    with database(entry) as db:
        if vote is not None:
            work_id, level = vote
            if type(level) is not int or level not in LEVELS:
                raise ValueError('Выбери уровень медали.')
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM works WHERE id=?', (work_id,)).fetchone()
            if row is None or not row['eligible']:
                raise ValueError('Эта работа недоступна для оценки.')
            if row['author_id'] == int(user_id):
                raise PermissionError('Свою работу оценить нельзя.')
            existing = db.execute('SELECT level FROM votes WHERE work_id=? AND user_id=?',
                                  (work_id, user_id)).fetchone()
            if existing and existing[0] != level:
                raise ValueError('Оценка уже подтверждена в другой вкладке.')
            db.execute('INSERT OR IGNORE INTO votes VALUES (?,?,?,?)', (work_id, user_id, level, now()))
            count = db.execute('SELECT COUNT(*) FROM votes WHERE work_id=?', (work_id,)).fetchone()[0]
            if count >= MIN_VOTES:
                db.execute('UPDATE works SET published_at=COALESCE(published_at,?) WHERE id=?', (now(), work_id))
        if target is not None and vote is None:
            work_id = token_work_id(entry, target)
            row = db.execute('SELECT * FROM works WHERE id=?', (work_id,)).fetchone()
            if row is None or not row['eligible']:
                return dict(pending=0, work=None, target_state='unavailable')
            state = 'ready'
            if row['author_id'] == int(user_id):
                state = 'self'
            elif db.execute('SELECT 1 FROM votes WHERE work_id=? AND user_id=?', (work_id, user_id)).fetchone():
                state = 'rated'
            # Select the target directly, never materialize/search the ordinary queue.
            return dict(pending=None, work=_payload(row, [], base, link, full=True), target_state=state)
        return _queue(db, user_id, base, link)


def button(entry, user_id):
    if not can_vote(entry, user_id):
        return None
    with database(entry) as db:
        count = db.execute('''SELECT COUNT(*) FROM works w WHERE eligible=1 AND author_id!=?
            AND NOT EXISTS (SELECT 1 FROM votes v WHERE v.work_id=w.id AND v.user_id=?)''',
            (user_id, user_id)).fetchone()[0]
    return {'text': f'🎖 Оценка Куратора ({count})', 'callback_data': f'curator:{user_id}'}


def gallery(entry, base='/hall', link=None, month=None, author=None):
    month = month or now()[:7]
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return dict(month=month, months=[month], works=[], minimum=MIN_VOTES)
    with database(entry) as db:
        hidden = {r[0] for r in db.execute('SELECT user_id FROM preferences WHERE hidden=1')}
        months = [r[0] for r in db.execute('SELECT DISTINCT month FROM works WHERE published_at IS NOT NULL ORDER BY month DESC')]
        if month not in months:
            months = sorted(set(months + [month]), reverse=True)
        if author is not None:
            condition, parameters = 'w.author_id=?', (author,)
        else:
            condition, parameters = 'w.month=? AND w.published_at IS NOT NULL', (month,)
        rows = db.execute('SELECT w.* FROM works w WHERE ' + condition + ' ORDER BY posted_at DESC', parameters).fetchall()
        votes = _votes(db, condition, parameters)
        works = [_payload(r, votes.get(r['id'], []), base, link, r['author_id'] in hidden, full=True) for r in rows]
        return dict(month=month, months=months, works=works, minimum=MIN_VOTES)


def artist_score(works):
    rated = [w['rating']['score'] for w in works if w['rating']]
    if not rated:
        return None
    score = sum(rated) / len(rated)
    rank = 'Мастер' if score >= 8 else 'Эксперт' if score >= 6 else 'Художник' if score >= 4 else 'Начинающий'
    return dict(score=round(score, 2), rank=rank, works=len(rated))


def painters(entry, base='/hall'):
    """Discoverable portfolios for artists who have never entered a contest."""
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return []
    with database(entry) as db:
        rows = db.execute('''SELECT author_id,name,username,COUNT(*) AS works,MAX(posted_at)
            FROM works GROUP BY author_id ORDER BY name COLLATE NOCASE''')
        return [dict(key=str(r['author_id']), name=r['name'], username=r['username'],
                     works=r['works'], avatar=f"{base}/avatar/{r['author_id']}") for r in rows]


def set_hidden(entry, user_id, hidden):
    if type(hidden) is not bool:
        raise ValueError('Некорректная настройка.')
    with database(entry) as db:
        db.execute('INSERT INTO preferences VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET hidden=excluded.hidden',
                   (user_id, int(hidden)))
