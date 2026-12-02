"""Comments under the hall's works: the #япокрасил portfolio and every contest work.

Anybody can read them; writing needs a signed Telegram user (the same rule as rating a
work). A comment can be anonymous: then the site never shows, or sends, who wrote it --
the author's id is kept only so that its author can still delete it and the hourly limit
still counts it. Its author deletes it outright; a chat administrator's deletion keeps the
row (hidden) for the record.

A work is named by its comment key: "p<id>" for a portfolio work (curator.sqlite3's
works.id) and "c<contest id>:<entry id>" for a contest work (hall_of_fame's JSON). The
comments live in curator.sqlite3 either way. Every function here blocks on SQLite and the
hall's files; call each whole operation in a worker thread.
"""

import re
from datetime import datetime, timedelta, timezone

import curator
import hall_of_fame as hall

MAX_CHARS = 1000
SHOWN = 300          # the newest this many are sent; older ones are only counted
HOURLY_LIMIT = 60    # comments one person may post in an hour, across all works (a busy rating session included)
ANONYMOUS_NAME = "Аноним"
_KEY = re.compile(r"^(?:p-?\d{1,20}|c[A-Za-z0-9_.-]{1,80}:[A-Za-z0-9_.-]{1,40})$")


def check_key(key) -> str:
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValueError("Неизвестная работа.")
    return key


def _exists(db, entry: str, key: str) -> bool:
    if key[0] == "p":
        return db.execute("SELECT 1 FROM works WHERE id=? AND NOT is_deleted(message_id)",
                          (key[1:],)).fetchone() is not None
    contest_id, entry_id = key[1:].split(":", 1)
    contest = hall.snapshot(entry).by_id.get(contest_id)
    return contest is not None and any(work.entry_id == entry_id for work in contest.works)


def _comment(row, viewer_id, moderator: bool, base: str) -> dict:
    mine = viewer_id is not None and row["user_id"] == int(viewer_id)
    if row["anonymous"]:
        author = {"name": ANONYMOUS_NAME, "anonymous": True}
    else:
        username = str(row["username"] or "").lstrip("@")
        author = {"name": row["name"], "anonymous": False, "username": username or None,
                  "telegram": f"https://t.me/{username}" if re.fullmatch(r"[A-Za-z0-9_]{3,}", username) else None,
                  "avatar": f"{base}/avatar/{row['user_id']}"}
    return {"id": row["id"], "text": row["text"], "created_at": row["created_at"],
            "author": author, "mine": mine, "can_delete": mine or moderator}


def _listing(db, key: str, viewer_id, moderator: bool, base: str) -> dict:
    # One query as a rule: the newest SHOWN + 1 say both what to send and, unless there
    # are more than SHOWN, how many there are.
    rows = db.execute("SELECT * FROM comments WHERE work=? AND deleted_at IS NULL ORDER BY id DESC LIMIT ?",
                      (key, SHOWN + 1)).fetchall()
    count = len(rows) if len(rows) <= SHOWN else db.execute(
        "SELECT COUNT(*) FROM comments WHERE work=? AND deleted_at IS NULL", (key,)).fetchone()[0]
    rows = rows[:SHOWN][::-1]
    return {"work": key, "count": count, "max_chars": MAX_CHARS, "moderator": moderator,
            "comments": [_comment(row, viewer_id, moderator, base) for row in rows]}


def listing(entry: str, key, viewer_id=None, moderator: bool = False, base: str = "/hall") -> dict:
    key = check_key(key)
    with curator.database(entry) as db:
        if not _exists(db, entry, key):
            raise LookupError("Работа не найдена.")
        return _listing(db, key, viewer_id, moderator, base)


def _clean(text) -> str:
    if not isinstance(text, str):
        raise ValueError("Напишите комментарий текстом.")
    lines = [" ".join(line.split()) for line in text.strip().splitlines()]
    clean = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not clean:
        raise ValueError("Комментарий пустой.")
    if len(clean) > MAX_CHARS:
        raise ValueError(f"Комментарий длиннее {MAX_CHARS} символов.")
    if any(ord(ch) < 32 and ch != "\n" for ch in clean):
        raise ValueError("В комментарии есть недопустимые символы.")
    return clean


def add(entry: str, key, user: dict, text, anonymous, moderator: bool = False, base: str = "/hall") -> dict:
    """Posts one comment and returns the work's comments as they now stand. A double tap
    (the same text on the same work within a minute) is posted once."""
    key = check_key(key)
    if type(anonymous) is not bool:
        raise ValueError("Некорректная настройка анонимности.")
    clean = _clean(text)
    user_id = int(user["id"])
    if not curator.can_vote(entry, user_id):
        raise PermissionError("Комментировать можно из Telegram.")
    name = " ".join(str(user.get(k) or "") for k in ("first_name", "last_name")).strip()
    username = str(user.get("username") or "").lstrip("@") or None
    name = name or (f"@{username}" if username else "Участник")
    now = datetime.now(timezone.utc)
    with curator.database(entry, write=True) as db:
        if not _exists(db, entry, key):
            raise LookupError("Работа не найдена.")
        repeat = db.execute("""SELECT 1 FROM comments WHERE work=? AND user_id=? AND text=?
                               AND deleted_at IS NULL AND created_at>?""",
                            (key, user_id, clean, (now - timedelta(minutes=1)).isoformat())).fetchone()
        if not repeat:
            recent = db.execute("SELECT COUNT(*) FROM comments WHERE user_id=? AND created_at>?",
                                (user_id, (now - timedelta(hours=1)).isoformat())).fetchone()[0]
            if recent >= HOURLY_LIMIT:
                raise ValueError("Слишком много комментариев за час. Попробуйте позже.")
            db.execute("""INSERT INTO comments (work,user_id,name,username,anonymous,text,created_at)
                          VALUES (?,?,?,?,?,?,?)""",
                       (key, user_id, name, username, int(anonymous), clean, now.isoformat()))
        return _listing(db, key, user_id, moderator, base)


def delete(entry: str, key, comment_id, user_id, moderator: bool = False, base: str = "/hall") -> dict:
    key = check_key(key)
    if type(comment_id) is not int:
        raise ValueError("Неизвестный комментарий.")
    with curator.database(entry, write=True) as db:
        row = db.execute("SELECT user_id FROM comments WHERE id=? AND work=? AND deleted_at IS NULL",
                         (comment_id, key)).fetchone()
        if row is None:
            raise LookupError("Комментарий уже удалён.")
        if row["user_id"] == int(user_id):
            db.execute("DELETE FROM comments WHERE id=?", (comment_id,))
        elif moderator:
            db.execute("UPDATE comments SET deleted_at=?, deleted_by=? WHERE id=?",
                       (curator.now(), int(user_id), comment_id))
        else:
            raise PermissionError("Удалять можно только свои комментарии.")
        return _listing(db, key, user_id, moderator, base)


INBOX = 200   # the newest this many comments under one person's works are sent


def received(entry: str, user_id, keys, base: str = "/hall") -> tuple[int, list[dict]]:
    """Comments other people left under the given works (one person's own), newest
    first: (how many there are, the newest INBOX of them, each with its work's key)."""
    keys = sorted(set(keys))
    if not keys or not (hall._hall_dir() / hall._key(entry) / "curator.sqlite3").exists():
        return 0, []
    user_id = int(user_id)
    where = "deleted_at IS NULL AND user_id!=? AND work IN (%s)" % ",".join("?" * len(keys))
    with curator.database(entry) as db:
        count = db.execute("SELECT COUNT(*) FROM comments WHERE " + where, (user_id, *keys)).fetchone()[0]
        rows = db.execute("SELECT * FROM comments WHERE " + where + " ORDER BY id DESC LIMIT ?",
                          (user_id, *keys, INBOX)).fetchall()
    return count, [dict(_comment(row, user_id, False, base), work=row["work"]) for row in rows]
