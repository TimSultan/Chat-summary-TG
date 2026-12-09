"""Independent #япокрасил portfolio and work ratings. All functions do blocking work;
call the complete operation in a worker thread. SQLite transactions make confirmations
idempotent across tabs and restarts; contest records and their points are never changed.
"""

import hashlib
import secrets
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import hall_of_fame as hall
import stats

MIN_VOTES = 5
CURATORS = stats.CURATOR_TOP
LEVELS = {0: "Без медали", 4: "Бронза", 6: "Серебро", 8: "Золото"}
# Versioned full-history migration; no date boundary for valid image posts.
RATING_BACKFILL_DATE = '1970-01-01'


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def database(entry, *, write=False):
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
        if db.execute('PRAGMA user_version').fetchone()[0] < 2:
            # Comments under any work on the hall (work_comments.py). `work` is the
            # work's comment key, not a foreign key: contest works live in JSON, not here.
            db.executescript("""
            CREATE TABLE IF NOT EXISTS comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT, work TEXT NOT NULL,
                user_id INTEGER NOT NULL, name TEXT NOT NULL, username TEXT,
                anonymous INTEGER NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL,
                deleted_at TEXT, deleted_by INTEGER);
            CREATE INDEX IF NOT EXISTS comments_work ON comments(work, id);
            CREATE INDEX IF NOT EXISTS comments_user ON comments(user_id, created_at);
            PRAGMA user_version=2;
            """)
        if db.execute('PRAGMA user_version').fetchone()[0] < 3:
            # Reactions under any work (work_reactions.py): one per person per work, as
            # in a Telegram chat without Premium.
            db.executescript("""
            CREATE TABLE IF NOT EXISTS reactions (
                work TEXT NOT NULL, user_id INTEGER NOT NULL, emoji TEXT NOT NULL,
                created_at TEXT NOT NULL, PRIMARY KEY (work, user_id));
            PRAGMA user_version=3;
            """)
        if db.execute('PRAGMA user_version').fetchone()[0] < 4:
            # «Поделиться портфолио»: one stable random token per artist (hall_web's /p/<token>).
            # Stored, not derived from a secret or the address, so a link outlives both.
            db.executescript("""
            CREATE TABLE IF NOT EXISTS shares (
                token TEXT PRIMARY KEY, artist TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
            PRAGMA user_version=4;
            """)
        if db.execute('PRAGMA user_version').fetchone()[0] < 5:
            # A portfolio link by @username (/@name): the name it was made with, kept, so the
            # link still opens the same artist after they change their username.
            db.executescript("""
            CREATE TABLE IF NOT EXISTS share_names (
                name TEXT PRIMARY KEY, artist TEXT NOT NULL, created_at TEXT NOT NULL);
            PRAGMA user_version=5;
            """)
        # Writers acquire SQLite's lock before reading the shared tombstones, so a
        # mutation waiting behind a deletion cannot validate against an old snapshot.
        if write:
            db.execute('BEGIN IMMEDIATE')
        deleted = stats._load_deleted_figurines(entry)['posts']
        db.create_function('is_deleted', 1, lambda message_id: str(message_id) in deleted)
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def initialize(entry):
    with database(entry, write=True) as db:
        started = db.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()[0]
        marker = 'all-history-v1'
        previous = db.execute("SELECT value FROM meta WHERE key='rating_backfill_since'").fetchone()
        if not previous or previous[0] != marker:
            promoted = db.execute('UPDATE works SET eligible=1 WHERE eligible=0').rowcount
            db.executemany('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', [
                ('rating_started_at', '1970-01-01T00:00:00+00:00'),
                ('rating_backfill_since', marker), ('rating_backfill_promoted', str(promoted)),
            ])
        return started


def _rating_started_at(db):
    row = db.execute("SELECT value FROM meta WHERE key='rating_started_at'").fetchone()
    return datetime.fromisoformat(row[0] if row else db.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()[0])


def known_work(entry, work_id, engagement, image_count):
    """Refresh community activity without downloading known albums on every scan."""
    with database(entry) as db:
        row = db.execute('SELECT photos,is_deleted(message_id) AS deleted FROM works WHERE id=?', (work_id,)).fetchone()
        if not row:
            return False
        if row['deleted']:
            return True
        db.execute('UPDATE works SET engagement=? WHERE id=?', (max(0, engagement), work_id))
        photos = json.loads(row[0])
        return len(photos) == image_count and all((hall.media_dir(entry, 'curator') / p).is_file() for p in photos)


def missing_media(entry):
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return []
    with database(entry) as db:
        return [r['message_id'] for r in db.execute('SELECT message_id,photos FROM works WHERE NOT is_deleted(message_id)')
                if any(not (hall.media_dir(entry, 'curator') / p).is_file() for p in json.loads(r['photos']))]


def is_curator(entry, user_id, snapshot=None):
    return str(user_id) in stats.curator_ids(entry, snapshot)


def can_vote(entry, user_id):
    """Any signed Telegram user passes here; legacy deployment flags are ignored. Rating
    itself is for members of Папка художников of at least a day -- the weekly vote's rule,
    checked by the callers that can ask Telegram (curator_web, bot_listener)."""
    return str(user_id).isdecimal() and int(user_id) > 0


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
    with database(entry, write=True) as db:
        db.execute('''INSERT OR IGNORE INTO meta(key,value)
            SELECT ?, 'pending' WHERE NOT EXISTS (SELECT 1 FROM works WHERE id=?)''',
            ('receipt:' + work_id, work_id))


def claim_receipt(entry, work_id):
    with database(entry, write=True) as db:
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
    All valid historical works are eligible; imported data never grants XP.
    """
    if not images or author_id is None:
        return False
    fingerprint = hashlib.sha256(b"".join(sorted(hashlib.sha256(b).digest() for _, b in images))).hexdigest()
    with database(entry, write=True) as db:
        existing = db.execute("SELECT id,posted_at,eligible,message_id,is_deleted(message_id) AS deleted FROM works WHERE id=? OR (author_id=? AND fingerprint=?)",
                              (work_id, author_id, fingerprint)).fetchone()
        if db.execute('SELECT is_deleted(?)', (message_id,)).fetchone()[0] or (existing and existing['deleted']):
            return False
        if existing:
            if existing[0] != work_id:
                # Backfill may encounter the original after its fresh repost. Keep
                # the earliest post without changing votes or published results.
                date = datetime.fromisoformat(posted_at)
                if date < datetime.fromisoformat(existing['posted_at']):
                    eligible = True
                    old_title = stats.work_names_for_user(entry, author_id).get(str(existing['message_id']))
                    if old_title is not None:
                        stats.set_work_name(entry, author_id, message_id, old_title)
                    db.execute('UPDATE works SET posted_at=?,month=?,message_id=?,eligible=?,engagement=? WHERE id=?',
                               (posted_at,date.strftime('%Y-%m'),message_id,int(eligible),engagement,existing[0]))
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
        eligible = True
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


def _payload(row, votes, base, link, hidden=False, full=False, titles=None):
    photos = json.loads(row['photos'])
    rating = result(votes, row['engagement'])
    username = (row['username'] or '').lstrip('@')
    work = dict(id=row['id'], curator_work=True, comment_key='p' + str(row['id']), author=dict(
        key=str(row['author_id']), name=row['name'], username=username or None,
        telegram=f'https://t.me/{username}' if re.fullmatch(r'[A-Za-z0-9_]{3,}', username) else None,
        avatar=f"{base}/avatar/{row['author_id']}"), posted_at=row['posted_at'],
        month=row['month'], thumb=f"{base}/media/curator/{row['thumb'] or photos[0]}",
        title=((titles or {}).get(str(row['author_id'])) or {}).get(str(row['message_id']), ''),
        rating=rating if row['published_at'] else None, ratings=len(votes),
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


_PENDING = '''FROM works w WHERE eligible=1 AND NOT is_deleted(message_id) AND author_id!=?
    AND NOT EXISTS (SELECT 1 FROM votes v WHERE v.work_id=w.id AND v.user_id=?)
    '''


def _queue(db, user_id, base, link, titles):
    pending = db.execute('SELECT COUNT(*) ' + _PENDING, (user_id, user_id)).fetchone()[0]
    row = db.execute('SELECT * ' + _PENDING + ' ORDER BY julianday(posted_at) DESC,id DESC LIMIT 1', (user_id, user_id)).fetchone()
    # No other participants' scores are disclosed while deciding: avoid anchoring.
    work = _payload(row, [], base, link, full=True, titles=titles) if row else None
    data = dict(pending=pending, work=work)
    if work is not None:
        data.update(_social(db, work, user_id, base))
    return data


def _social(db, work, user_id, base):
    """The work's comments and reactions (with the reader's own), shown on the rating card
    itself: rate, comment, react, next -- without another request."""
    import work_comments, work_reactions   # here, not at the top: both import this module
    return dict(comments=work_comments._listing(db, work['comment_key'], user_id, False, base),
                reactions=work_reactions._state(db, work['comment_key'], user_id))


def queue(entry, user_id, base='/hall', link=None, vote=None, target=None, stay=False):
    """The reader's next work to rate; with `vote`, records it first. `stay` (the card's
    «Подтвердить», not «…и дальше») answers with the work just rated instead of the next
    one, so its comments and reactions can follow the medal."""
    if not can_vote(entry, user_id):
        raise PermissionError('Откройте оценивание через Telegram.')
    titles = stats._load_work_names(entry)['users']
    with database(entry, write=vote is not None) as db:
        if vote is not None:
            work_id, level = vote
            if type(level) is not int or level not in LEVELS:
                raise ValueError('Выбери уровень медали.')
            row = db.execute('SELECT * FROM works WHERE id=? AND NOT is_deleted(message_id)', (work_id,)).fetchone()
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
            if stay:
                pending = db.execute('SELECT COUNT(*) ' + _PENDING, (user_id, user_id)).fetchone()[0]
                work = _payload(row, [], base, link, full=True, titles=titles)
                return dict(pending=pending, work=work, target_state='rated', level=level,
                            **_social(db, work, user_id, base))
        if target is not None and vote is None:
            work_id = token_work_id(entry, target)
            row = db.execute('SELECT * FROM works WHERE id=? AND NOT is_deleted(message_id)', (work_id,)).fetchone()
            if row is None or not row['eligible']:
                return dict(pending=0, work=None, target_state='unavailable')
            state = 'ready'
            if row['author_id'] == int(user_id):
                state = 'self'
            elif db.execute('SELECT 1 FROM votes WHERE work_id=? AND user_id=?', (work_id, user_id)).fetchone():
                state = 'rated'
            # Select the target directly, never materialize/search the ordinary queue.
            work = _payload(row, [], base, link, full=True, titles=titles)
            return dict(pending=None, work=work, target_state=state, **_social(db, work, user_id, base))
        return _queue(db, user_id, base, link, titles)


RATE_CALLBACK_PREFIX = 'crate'


def rate_buttons(work_id):
    """The four medals under the chat's «Работа принята.», two to a row: whole words fit."""
    medal = lambda level, label: {'text': label, 'callback_data': f'{RATE_CALLBACK_PREFIX}:{work_id}:{level}'}
    return [[medal(0, '🎨 Без медали'), medal(4, '🥉 Бронза')],
            [medal(6, '🥈 Серебро'), medal(8, '🥇 Золото')]]


def rate_from_chat(entry, user_id, work_id, level):
    """One medal from the chat's buttons, by the rating card's rules: once per person
    (a vote is never changed), never one's own work, only an eligible work. Returns
    ('recorded' or 'already', how many have rated the work now)."""
    if not can_vote(entry, user_id):
        raise PermissionError('Оценивать можно из Telegram.')
    if type(level) is not int or level not in LEVELS:
        raise ValueError('Такой медали нет.')
    with database(entry, write=True) as db:
        row = db.execute('SELECT author_id, eligible FROM works WHERE id=? AND NOT is_deleted(message_id)',
                         (work_id,)).fetchone()
        if row is None or not row['eligible']:
            raise ValueError('Эта работа недоступна для оценки.')
        if row['author_id'] == int(user_id):
            raise PermissionError('Свою работу оценивать нельзя.')
        state = 'already'
        if not db.execute('SELECT 1 FROM votes WHERE work_id=? AND user_id=?', (work_id, user_id)).fetchone():
            db.execute('INSERT INTO votes VALUES (?,?,?,?)', (work_id, user_id, level, now()))
            state = 'recorded'
        count = db.execute('SELECT COUNT(*) FROM votes WHERE work_id=?', (work_id,)).fetchone()[0]
        if state == 'recorded' and count >= MIN_VOTES:
            db.execute('UPDATE works SET published_at=COALESCE(published_at,?) WHERE id=?', (now(), work_id))
        return state, count


def share_token(entry, artist_key):
    """The artist's portfolio link token -- made the first time it is asked for, the same
    one every time after."""
    with database(entry, write=True) as db:
        row = db.execute('SELECT token FROM shares WHERE artist=?', (artist_key,)).fetchone()
        if row:
            return row[0]
        while True:
            token = secrets.token_urlsafe(8)
            if not db.execute('SELECT 1 FROM shares WHERE token=?', (token,)).fetchone():
                break
        db.execute('INSERT INTO shares VALUES (?,?,?)', (token, artist_key, now()))
        return token


USERNAME = re.compile(r'^[A-Za-z0-9_]{3,32}$')


def share_name(entry, artist_key, username):
    """Keeps @username as the artist's portfolio link name and returns it -- or None when
    there is no usable username, or another artist's link already uses that name (then the
    link is /p/<token>)."""
    name = str(username or '').lstrip('@')
    if not USERNAME.match(name):
        return None
    with database(entry, write=True) as db:
        row = db.execute('SELECT artist FROM share_names WHERE name=?', (name.lower(),)).fetchone()
        if row:
            return name if row[0] == artist_key else None
        db.execute('INSERT INTO share_names VALUES (?,?,?)', (name.lower(), artist_key, now()))
        return name


def share_artist(entry, ref):
    """Whose portfolio a link opens: `ref` is a token, or "@name" -- a name a link was made
    with (kept through a later change of username), or failing that the portfolio author who
    goes by it now. None when nobody."""
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return None
    with database(entry) as db:
        if ref.startswith('@'):
            name = ref[1:].lower()
            row = db.execute('SELECT artist FROM share_names WHERE name=?', (name,)).fetchone() or db.execute(
                'SELECT CAST(author_id AS TEXT) FROM works WHERE lower(username)=? AND NOT is_deleted(message_id) '
                'ORDER BY julianday(posted_at) DESC LIMIT 1', (name,)).fetchone()
        else:
            row = db.execute('SELECT artist FROM shares WHERE token=?', (ref,)).fetchone()
        return row[0] if row else None


def button(entry, user_id):
    if not can_vote(entry, user_id):
        return None
    with database(entry) as db:
        count = db.execute('''SELECT COUNT(*) FROM works w WHERE eligible=1 AND NOT is_deleted(message_id) AND author_id!=?
            AND NOT EXISTS (SELECT 1 FROM votes v WHERE v.work_id=w.id AND v.user_id=?)''',
            (user_id, user_id)).fetchone()[0]
    return {'text': f'🎖 Оценить работы ({count})', 'callback_data': f'curator:{user_id}'}


ALL_TIME = 'all'
ALL_TIME_LIMIT = 120   # «Всё время» sends the newest or the best this many, not the archive
SORTS = ('new', 'rating')


def gallery(entry, base='/hall', link=None, month=None, author=None, sort='new'):
    """Published works of one month -- or of all time (month 'all', the first
    ALL_TIME_LIMIT) -- newest first, or with sort 'rating' the highest score first. With
    `author`, every work of that author, published or not (their portfolio)."""
    month = month or now()[:7]
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return dict(month=month, months=[] if month == ALL_TIME else [month], works=[], minimum=MIN_VOTES,
                    sort=sort, total=0)
    with database(entry) as db:
        titles = stats._load_work_names(entry)['users']
        months = [r[0] for r in db.execute('SELECT DISTINCT month FROM works WHERE published_at IS NOT NULL AND NOT is_deleted(message_id) ORDER BY month DESC')]
        if month not in months and month != ALL_TIME:
            months = sorted(set(months + [month]), reverse=True)
        if author is not None:
            condition, parameters = 'NOT is_deleted(w.message_id) AND w.author_id=?', (author,)
        elif month == ALL_TIME:
            condition, parameters = 'NOT is_deleted(w.message_id) AND w.published_at IS NOT NULL', ()
        else:
            condition, parameters = 'NOT is_deleted(w.message_id) AND w.month=? AND w.published_at IS NOT NULL', (month,)
        rows = db.execute('SELECT w.* FROM works w WHERE ' + condition + ' ORDER BY julianday(posted_at) DESC,id DESC', parameters).fetchall()
        votes = _votes(db, condition, parameters)
        keys = ['p' + str(r['id']) for r in rows]
        talk, react = comment_counts(db, keys), reaction_summary(db, keys)
        # A portfolio also names each work's post, so the artist page can tell which of
        # them took a contest medal (hall_web._for_mosaic, which then drops it).
        works = [dict(_payload(r, votes.get(r['id'], []), base, link, full=True, titles=titles),
                      comments=talk.get('p' + str(r['id']), 0), reactions=react.get('p' + str(r['id']), []),
                      **({'message_id': r['message_id']} if author is not None else {}))
                 for r in rows]
    if sort == 'rating':
        # Stable: among equal scores the newest stays first.
        works.sort(key=lambda w: w['rating']['score'] if w['rating'] else -1, reverse=True)
    total = len(works)
    if month == ALL_TIME and author is None:
        works = works[:ALL_TIME_LIMIT]
    return dict(month=month, months=months, works=works, minimum=MIN_VOTES, sort=sort, total=total)


def comment_counts(db, keys):
    """{comment key: live comments} for the given works, through an open connection."""
    keys, counts = sorted(set(keys)), {}
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        counts.update({row[0]: row[1] for row in db.execute(
            'SELECT work, COUNT(*) FROM comments WHERE deleted_at IS NULL AND work IN (%s) GROUP BY work'
            % ','.join('?' * len(chunk)), chunk)})
    return counts


def reaction_summary(db, keys):
    """{comment key: [{emoji, count}, ...]} -- the most given first, then the earliest."""
    keys, summary = sorted(set(keys)), {}
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        for row in db.execute(
                'SELECT work, emoji, COUNT(*) AS n, MIN(created_at) AS first FROM reactions WHERE work IN (%s) '
                'GROUP BY work, emoji ORDER BY work, n DESC, first' % ','.join('?' * len(chunk)), chunk):
            summary.setdefault(row['work'], []).append({'emoji': row['emoji'], 'count': row['n']})
    return summary


def social_for(entry, keys):
    """(comment counts, reaction summaries) for these works, opening the store once -- and
    not at all when there is none yet."""
    if not keys or not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return {}, {}
    with database(entry) as db:
        return comment_counts(db, keys), reaction_summary(db, keys)


def rank_label(score):
    return 'Мастер' if score >= 8 else 'Эксперт' if score >= 6 else 'Художник' if score >= 4 else 'Начинающий'


RATING_MIN_WORKS = 3     # rated works before an artist has a rating at all: one lucky work is no average
RATING_BEST_WORKS = 10   # an artist's rating is the average of their best this many -- "your best ten"
TOP_MIN_WORKS = RATING_MIN_WORKS   # the board shows exactly the artists who have a rating


def artist_average(scores):
    """(average, how many counted) for an artist's rated works: the best RATING_BEST_WORKS
    of them, so a run of early or experimental works does not drag the rating down. None
    under RATING_MIN_WORKS."""
    if len(scores) < RATING_MIN_WORKS:
        return None
    best = sorted(scores, reverse=True)[:RATING_BEST_WORKS]
    return sum(best) / len(best), len(best)


def artist_score(works):
    """The artist's rating for their profile, from their works' payloads (artist_average)."""
    rated = [w['rating']['score'] for w in works if w['rating']]
    average = artist_average(rated)
    if average is None:
        return None
    score, counted = average
    return dict(score=round(score, 2), rank=rank_label(score), works=len(rated), counted=counted)


def top_artists(entry, base='/hall'):
    """Painters with a rating (artist_average: from RATING_MIN_WORKS rated works, the best
    RATING_BEST_WORKS counted) -- the same as each profile's «🎨 Мастер · 8.42 / 10" -- the
    highest first, then the one with more rated works, then by name. One read of the store."""
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return []
    condition = 'NOT is_deleted(w.message_id) AND w.published_at IS NOT NULL'
    with database(entry) as db:
        rows = db.execute('SELECT w.id, w.author_id, w.name, w.username, w.engagement FROM works w WHERE ' + condition
                          + ' ORDER BY julianday(w.posted_at) DESC, w.id DESC').fetchall()
        votes = _votes(db, condition, ())
    artists = {}
    for row in rows:
        rating = result(votes.get(row['id'], []), row['engagement'])
        if rating is not None:
            # The newest work comes first, so the name and @tag are the latest ones.
            artists.setdefault(row['author_id'], (row, []))[1].append(rating['score'])
    ranked = []
    for author_id, (row, scores) in artists.items():
        average = artist_average(scores)
        if average is None:
            continue
        score, counted = average
        username = (row['username'] or '').lstrip('@')
        ranked.append(dict(key=str(author_id), name=row['name'], username=username or None,
                           telegram=f'https://t.me/{username}' if re.fullmatch(r'[A-Za-z0-9_]{3,}', username) else None,
                           avatar=f'{base}/avatar/{author_id}', score=round(score, 2), rank=rank_label(score),
                           works=len(scores), counted=counted))
    ranked.sort(key=lambda a: (-a['score'], -a['works'], a['name'].lower()))
    return ranked


OUTLIER_MIN_VOTES = 10     # below this, a run of the same medal says little
OUTLIER_SAME_SHARE = 0.9   # this share of one medal or more is "always the same"


def voter_stats(entry):
    """How each person rates works, from every confirmed vote: how many, their average
    medal level (0 · 4 · 6 · 8), how many of each, the share of their most used one, and
    how far they sit from the other voters on the same works (their level minus the
    others' average there, averaged over the works someone else rated too). `same` marks
    the ones who give one medal almost always (OUTLIER_*). Most votes first. One read."""
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return []
    with database(entry) as db:
        rows = db.execute('SELECT work_id, user_id, level FROM votes').fetchall()
    by_work = {}
    for row in rows:
        by_work.setdefault(row['work_id'], []).append((row['user_id'], row['level']))
    voters = {}
    for given in by_work.values():
        total = sum(level for _, level in given)
        for user_id, level in given:
            voter = voters.setdefault(user_id, {'levels': {level: 0 for level in LEVELS}, 'gaps': []})
            voter['levels'][level] += 1
            if len(given) > 1:
                voter['gaps'].append(level - (total - level) / (len(given) - 1))
    result = []
    for user_id, voter in voters.items():
        votes = sum(voter['levels'].values())
        top = max(voter['levels'], key=lambda level: (voter['levels'][level], level))
        share = voter['levels'][top] / votes
        result.append(dict(
            user_id=user_id, votes=votes,
            average=round(sum(level * n for level, n in voter['levels'].items()) / votes, 2),
            levels=dict(voter['levels']), top=top, top_share=round(share, 3),
            bias=round(sum(voter['gaps']) / len(voter['gaps']), 2) if voter['gaps'] else None,
            same=votes >= OUTLIER_MIN_VOTES and share >= OUTLIER_SAME_SHARE))
    result.sort(key=lambda v: (-v['votes'], v['user_id']))
    return result


def known_names(entry):
    """{user id: (name, @tag)} from the portfolio's authors and from signed comments (never
    an anonymous one) -- a fallback for naming voters. The newest spelling wins."""
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return {}
    with database(entry) as db:
        names = {r['user_id']: (r['name'], r['username']) for r in db.execute(
            'SELECT user_id, name, username FROM comments WHERE anonymous=0 ORDER BY id')}
        names.update({r['author_id']: (r['name'], r['username']) for r in db.execute(
            'SELECT author_id, name, username FROM works ORDER BY julianday(posted_at)')})
        return names


def painters(entry, base='/hall'):
    """Discoverable portfolios for artists who have never entered a contest."""
    if not (hall._hall_dir() / hall._key(entry) / 'curator.sqlite3').exists():
        return []
    with database(entry) as db:
        rows = db.execute('''SELECT author_id,name,username,COUNT(*) AS works,MAX(posted_at)
            FROM works WHERE NOT is_deleted(message_id) GROUP BY author_id ORDER BY name COLLATE NOCASE''')
        return [dict(key=str(r['author_id']), name=r['name'], username=r['username'],
                     works=r['works'], avatar=f"{base}/avatar/{r['author_id']}") for r in rows]


def set_hidden(entry, user_id, hidden):
    if type(hidden) is not bool:
        raise ValueError('Некорректная настройка.')
    if hidden:
        raise ValueError('Скрытие результатов отключено.')
    # Compatibility endpoint: do not write obsolete preferences.


def admin_delete(entry, admin, work_id):
    """An administrator takes a #япокрасил work off the site -- spam, somebody else's
    picture, not a painting at all. The same tombstone as an author deleting their own
    (manage_work): the site entry, its rating and its share of the stats go; the Telegram
    post, the votes (for the record) and every contest result stay. The tombstone names
    the administrator. Returns False when the work was already deleted."""
    with database(entry, write=True) as db:
        row = db.execute('SELECT author_id, message_id FROM works WHERE id=?', (work_id,)).fetchone()
        if row is None:
            raise ValueError('Работа не найдена.')
        name = (' '.join(str(admin.get(k) or '') for k in ('first_name', 'last_name')).strip()
                or (admin.get('username') and '@' + str(admin['username']).lstrip('@')) or 'администратор')
        return stats.delete_figurine_submission(entry, row['author_id'], row['message_id'], admin['id'], name)


def manage_work(entry, user_id, work_id, action, title=None):
    """Use the cabinet's message-keyed names and durable deletion tombstones.

    Keep the SQLite row and votes for deduplication and audit. Contest snapshots and
    the original Telegram post are untouched. The write lock serializes web mutations.
    """
    with database(entry, write=True) as db:
        row = db.execute('SELECT * FROM works WHERE id=?', (work_id,)).fetchone()
        if row is None:
            raise ValueError('Работа не найдена.')
        if row['author_id'] != int(user_id):
            raise PermissionError('Изменять можно только свои работы.')
        if action == 'delete':
            stats.delete_figurine_submission(entry, user_id, row['message_id'], user_id, row['name'])
        elif action == 'rename':
            if not isinstance(title, str):
                raise ValueError('Введите название текстом.')
            clean = ' '.join(title.split())
            if len(clean) > stats.WORK_NAME_MAX_CHARS or any(ord(c) < 32 for c in clean):
                raise ValueError(f'Название должно содержать не больше {stats.WORK_NAME_MAX_CHARS} символов.')
            if db.execute('SELECT is_deleted(?)', (row['message_id'],)).fetchone()[0]:
                raise ValueError('Работа удалена.')
            stats.set_work_name(entry, user_id, row['message_id'], clean)
        else:
            raise ValueError('Неизвестное действие.')
