"""Reactions under the hall's works, as in a Telegram chat: one per person per work, from
Telegram's own set -- with 🍌 first. Anybody sees the counts; a signed Telegram user
reacts. Tapping the reaction you gave takes it back; another one replaces it.

Works are named by the same comment keys as work_comments.py, and the reactions live in
curator.sqlite3 beside the comments. Blocking; call each whole operation in a worker
thread.
"""

from datetime import datetime, timezone

import curator
import work_comments

# Telegram's free reactions, in its order, but 🍌 first: the chat's own favourite.
REACTIONS = [
    "🍌", "👍", "👎", "❤️", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱", "🤬", "😢", "🎉", "🤩",
    "🤮", "💩", "🙏", "👌", "🕊️", "🤡", "🥱", "🥴", "😍", "🐳", "❤️‍🔥", "🌚", "🌭", "💯", "🤣",
    "⚡", "🏆", "💔", "🤨", "😐", "🍓", "🍾", "💋", "🖕", "😈", "😴", "😭", "🤓", "👻", "👨‍💻",
    "👀", "🎃", "🙈", "😇", "😨", "🤝", "✍️", "🤗", "🫡", "🎅", "🎄", "☃️", "💅", "🤪", "🗿",
    "🆒", "💘", "🙉", "🦄", "😘", "💊", "🙊", "😎", "👾", "🤷‍♂️", "🤷", "🤷‍♀️", "😡",
]
_ALLOWED = frozenset(REACTIONS)


def _state(db, key: str, viewer_id) -> dict:
    """The work's reactions, the most given first, and the reader's own -- in one query."""
    rows = db.execute("""SELECT emoji, COUNT(*) AS n, MIN(created_at) AS first, MAX(user_id=?) AS mine
                         FROM reactions WHERE work=? GROUP BY emoji ORDER BY n DESC, first""",
                      (int(viewer_id) if viewer_id is not None else 0, key)).fetchall()
    return {"work": key, "reactions": [{"emoji": r["emoji"], "count": r["n"]} for r in rows],
            "mine": next((r["emoji"] for r in rows if r["mine"]), None)}


def state(entry: str, key, viewer_id=None) -> dict:
    key = work_comments.check_key(key)
    with curator.database(entry) as db:
        if not work_comments._exists(db, entry, key):
            raise LookupError("Работа не найдена.")
        return _state(db, key, viewer_id)


def react(entry: str, key, user_id, emoji) -> dict:
    """Gives `emoji`, or takes it back when it is already the one given; None takes back
    whatever was given. Returns the work's reactions as they now stand."""
    key = work_comments.check_key(key)
    if emoji is not None and emoji not in _ALLOWED:
        raise ValueError("Такой реакции нет.")
    user_id = int(user_id)
    if not curator.can_vote(entry, user_id):
        raise PermissionError("Реакции ставят из Telegram.")
    with curator.database(entry, write=True) as db:
        if not work_comments._exists(db, entry, key):
            raise LookupError("Работа не найдена.")
        row = db.execute("SELECT emoji FROM reactions WHERE work=? AND user_id=?", (key, user_id)).fetchone()
        if emoji is None or (row and row["emoji"] == emoji):
            db.execute("DELETE FROM reactions WHERE work=? AND user_id=?", (key, user_id))
        else:
            db.execute("""INSERT INTO reactions (work, user_id, emoji, created_at) VALUES (?,?,?,?)
                          ON CONFLICT(work, user_id) DO UPDATE SET emoji=excluded.emoji, created_at=excluded.created_at""",
                       (key, user_id, emoji, datetime.now(timezone.utc).isoformat()))
        return _state(db, key, user_id)
