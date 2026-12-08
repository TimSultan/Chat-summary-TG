"""The Hall of Fame -- «Доска почёта»: every contest /vote has closed, kept for good, and a
page per artist built from them. The website is hall_web.py.

A CONTEST is one closed v1 poll: the weekly #итогинедели vote, or a thematic contest
collected under its own hashtag (voting.poll_id_for). It is recorded the moment its vote
is closed (record_poll, called from bot_listener) with every admitted work, its place and
its votes, so the chronology shows the whole field and not only the podium.

THE PHOTOS ARE COPIED, the same decision nominations.py made: v1's "очистить" moves a
poll's photos into its archive (they used to be deleted outright), and a hall that pointed
at v1's media would lose every picture the first time anybody started a new week. Where
the copies are hardlinks (same disk) they cost no extra space. Each work's first
photo also gets a square thumbnail, framed the way the administrator framed it for the
board picture (voting.Poll.crops) or filling the square when nobody did -- a gallery of
full-size phone photos would be megabytes per screen.

History from before the hall existed comes in through import_history: the announced
results records under voting/results survive a clear, and so does every closed poll still
on disk, with the photos its clear archived. A week whose photos were deleted (by a clear
from before clears kept them) comes in without them, and works_missing_photos /
attach_photos let the bot fetch them back from the posts in the chat.

The contests run in the channel before the bot existed -- four weeks of #итогинедели and the
"Лучшая работа месяца" rounds, voted in Telegram polls -- live in the repository under
hall_archive/, checked by the administrators, and import_archive writes them in the same
way, never over a contest the hall already has. A monthly round (MONTHLY_HASHTAG) gives
one medal only: its winner takes the round's own (Contest.tier), so the bronze round's
winner is the month's bronze; every medal count goes through Contest.medal_for.

THE LEADERBOARD IS RANKED BY POINTS (Artist.score): a medal is worth a fixed number of them,
one gold as much as two silvers or three bronzes, and every contest entered adds one more,
so taking part counts even without a place. Votes never become points -- one week has
twice another's voters -- they only break a tie.

Storage is DATA_DIR/hall_of_fame/<chat key>/: one JSON file per contest under contests/,
the pictures under media/<contest id>/. Reads go through a cache keyed on the files' own
names, sizes and mtimes, so a page view costs a directory listing rather than a parse of
every contest. Every function here is synchronous and touches the disk: the web layer runs
them in a worker thread, never on the event loop.
"""

import functools
import hashlib
import json
import math
import os
import re
import shutil
import threading
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import voting

DATA_DIR = Path(os.getenv("DATA_DIR", "."))
# Its own tree, beside voting/ and nominations/ rather than inside either: the hall must
# outlive both systems' clears.
HALL_DIR = DATA_DIR / "hall_of_fame"

# A square cover per work: three across a phone at 3x density is about this many pixels.
THUMB_SIDE = 480
# The whole photo, uncropped, for the artist page's two-column mosaic: one column of a
# phone at 3x density, or of a wide screen at 1.5x. Any height up to four widths (a tall
# comic page stays readable), never enlarged. Made the first time it is asked for
# (preview_file), so it costs nothing for a photo nobody opens.
PREVIEW_PREFIX = "w_"
PREVIEW_WIDTH = 800
PREVIEW_MAX_HEIGHT = 4 * PREVIEW_WIDTH
# Decoding a big photo is the memory peak of this process: a page of fresh works asks for
# all its previews at once, and at most this many are made side by side.
_PREVIEW_SLOTS = threading.BoundedSemaphore(2)
THUMB_PREFIX = "t_"
THUMB_QUALITY = 82
# Behind a letterboxed crop -- the board picture's thumbnail colour (vote_image.THUMB_BG).
THUMB_BACKGROUND = (26, 37, 50)
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")

# The badge the weekly contest's winner earns. A thematic contest's winner earns the
# contest's own badge, or voting.DEFAULT_THEME_BADGE when it was given none.
WEEKLY_BADGE = "🏆"

# "Работа месяца": three rounds a month (bronze, silver, gold) that re-ran the weeks'
# third, second and first places. Each round crowns one winner with the round's own medal
# (Contest.tier), so they are neither weekly contests nor thematic ones. The bot runs them
# itself now (vote_monthly.py); the ones from before it are in the archive.
MONTHLY_HASHTAG = voting.MONTHLY_HASHTAG

# The contests run in the channel before the bot existed (albums and Telegram polls),
# checked by the administrators and kept in the repository: import_archive writes them in.
ARCHIVE_DIR = Path(__file__).resolve().parent / "hall_archive"
MEDAL_TIERS = voting.MEDAL_TIERS

# The leaderboard's points, agreed with the administrators. One gold = two silvers = three
# bronzes. The month's medals are worth half as much again: its rounds are run between the
# weeks' own medallists. Every contest an artist entered adds PARTICIPATION_POINTS, once
# however many of their works it had -- otherwise more posts would mean more points.
MEDAL_POINTS = {1: 12, 2: 6, 3: 4}
MONTHLY_MEDAL_POINTS = {1: 18, 2: 9, 3: 6}
PARTICIPATION_POINTS = 1


def medal_points(medal: int, monthly: bool) -> int:
    """What `medal` (1 gold, 2 silver, 3 bronze) is worth on the leaderboard."""
    return (MONTHLY_MEDAL_POINTS if monthly else MEDAL_POINTS)[medal]


def _hall_dir() -> Path:
    """Indirection purely for tests, like voting._voting_dir."""
    return HALL_DIR


def _archive_dir() -> Path:
    """Indirection purely for tests."""
    return ARCHIVE_DIR


def _key(entry: str) -> str:
    normalized = unicodedata.normalize("NFKC", entry or "").strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def contests_dir(entry: str) -> Path:
    return _hall_dir() / _key(entry) / "contests"


def contest_path(entry: str, contest_id: str) -> Path:
    return contests_dir(entry) / f"{contest_id}.json"


def media_dir(entry: str, contest_id: str) -> Path:
    return _hall_dir() / _key(entry) / "media" / contest_id


def _int_or_none(value) -> int | None:
    try:
        return None if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        return None


def _clean_crop(raw) -> dict | None:
    """Three finite numbers with a positive size, or None -- a nonsense crop costs a cover
    its framing, never the record (voting._clean_crops' rule)."""
    if not isinstance(raw, dict):
        return None
    try:
        x, y, size = float(raw["x"]), float(raw["y"]), float(raw["size"])
    except (KeyError, TypeError, ValueError):
        return None
    if not all(map(math.isfinite, (x, y, size))) or size <= 0:
        return None
    return {"x": x, "y": y, "size": size}


def author_key(author_id, author_name: str) -> str:
    """Who a work is by, as one token for a URL: the Telegram id when there is one (a name
    changes, an id does not), else a hash of the name for a post whose sender was hidden."""
    if _int_or_none(author_id) is not None:
        return str(_int_or_none(author_id))
    name = unicodedata.normalize("NFKC", author_name or "").strip().lower()
    return "n" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]


# ------------------------------------------------------------------------------ records


@dataclass
class Work:
    entry_id: str
    place: int
    votes: int
    author_id: int | None
    author_name: str
    author_username: str | None = None
    text: str = ""
    posted_at: str = ""
    message_id: int = 0
    photos: list[str] = field(default_factory=list)   # under media_dir(entry, contest_id)
    thumb: str | None = None                          # the first photo's square cover
    # How the administrator framed the first photo (voting.Poll.crops), kept so a cover
    # drawn again later -- for a photo fetched back from the chat -- is framed the same.
    crop: dict | None = None

    @property
    def key(self) -> str:
        return author_key(self.author_id, self.author_name)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Work":
        return cls(
            entry_id=str(raw.get("entry_id") or ""),
            place=int(raw.get("place") or 0),
            votes=int(raw.get("votes") or 0),
            author_id=_int_or_none(raw.get("author_id")),
            author_name=str(raw.get("author_name") or "Unknown"),
            author_username=raw.get("author_username") or None,
            text=str(raw.get("text") or ""),
            posted_at=str(raw.get("posted_at") or ""),
            message_id=int(raw.get("message_id") or 0),
            photos=[str(name) for name in raw.get("photos") or [] if _SAFE_NAME.match(str(name))],
            thumb=(str(raw["thumb"]) if raw.get("thumb") and _SAFE_NAME.match(str(raw["thumb"])) else None),
            crop=_clean_crop(raw.get("crop")),
        )


@dataclass
class Contest:
    contest_id: str          # the poll id it was recorded from
    entry: str
    hashtag: str = voting.CONTEST_HASHTAG
    title: str = ""
    badge: str = ""
    created_at: str = ""
    closed_at: str = ""
    voters: int = 0
    works: list[Work] = field(default_factory=list)   # in place order
    # 0 for an ordinary contest, whose first three places take gold, silver and bronze.
    # 1, 2 or 3 for a round whose WINNER alone takes that medal -- the monthly bronze
    # round's winner is the month's bronze, not a gold.
    tier: int = 0

    @property
    def is_weekly(self) -> bool:
        return voting.is_weekly_hashtag(self.hashtag)

    @property
    def is_monthly(self) -> bool:
        return self.hashtag == MONTHLY_HASHTAG

    def label(self) -> str:
        return voting.contest_title(self.hashtag, self.title)

    def winner_badge(self) -> str:
        if self.is_weekly:
            return WEEKLY_BADGE
        return self.badge or voting.DEFAULT_THEME_BADGE

    def winner(self) -> Work | None:
        """First place, provided anybody voted for it -- a contest nobody voted in has a
        field but no winner, the same rule voting.close_and_announce applies."""
        if self.works and self.works[0].votes > 0:
            return self.works[0]
        return None

    def podium(self) -> list[Work]:
        """The works that took a medal, best first."""
        if self.tier:
            winner = self.winner()
            return [winner] if winner else []
        return [work for work in self.works[:3] if work.votes > 0]

    def medal_for(self, work: Work) -> int | None:
        """The medal `work` took here -- 1 gold, 2 silver, 3 bronze -- or None. Every count
        of medals (the leaderboard, an artist's tiles, the cards) goes through this."""
        if not any(placed is work for placed in self.podium()):
            return None
        return self.tier or work.place

    def on_podium(self, work: Work) -> bool:
        return self.medal_for(work) is not None

    def week(self) -> str:
        """The ISO week the poll id names ("2026-W41"), whatever slug follows it."""
        match = re.match(r"^\d{4}-W\d{2}", self.contest_id)
        return match.group(0) if match else ""

    def when(self) -> str:
        return self.closed_at or self.created_at

    def to_dict(self) -> dict:
        return {
            "contest_id": self.contest_id,
            "entry": self.entry,
            "hashtag": self.hashtag,
            "title": self.title,
            "badge": self.badge,
            "created_at": self.created_at,
            "closed_at": self.closed_at,
            "voters": self.voters,
            "tier": self.tier,
            "works": [work.to_dict() for work in self.works],
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Contest":
        works = [Work.from_dict(item) for item in raw.get("works") or [] if isinstance(item, dict)]
        works.sort(key=lambda work: work.place)
        return cls(
            contest_id=str(raw.get("contest_id") or ""),
            entry=str(raw.get("entry") or ""),
            hashtag=voting.normalize_hashtag(raw.get("hashtag")) or voting.CONTEST_HASHTAG,
            title=str(raw.get("title") or ""),
            badge=str(raw.get("badge") or ""),
            created_at=str(raw.get("created_at") or ""),
            closed_at=str(raw.get("closed_at") or ""),
            voters=int(raw.get("voters") or 0),
            works=works,
            tier=_tier(raw.get("tier")),
        )


def _tier(value) -> int:
    return voting.clean_tier(value)


def _poll_tier(hashtag: str, tier) -> int:
    """The medal a recorded poll crowns its winner with: only a monthly round has one."""
    return _tier(tier) if hashtag == MONTHLY_HASHTAG else 0


# One writer at a time: recording runs in worker threads (the close of a vote, an import),
# and two of them writing the same contest must not interleave their photo copies.
_write_lock = threading.Lock()


def save_contest(contest: Contest) -> Path:
    path = contest_path(contest.entry, contest.contest_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(contest.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def load_contest(entry: str, contest_id: str) -> Contest | None:
    if not _SAFE_NAME.match(contest_id or ""):
        return None
    path = contest_path(entry, contest_id)
    if not path.exists():
        return None
    try:
        return Contest.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return None


# ------------------------------------------------------------------------ photos


def _copy_photos(names: list[str], sources: list[Path], target: Path) -> list[str]:
    """The names that are now in `target`: taken from the first of `sources` that has
    them, or already there from an earlier recording. A photo that is nowhere is simply
    not part of the record (import_photos_from_chat can still fetch it from the post).

    A hardlink where the disk allows one, a copy where it does not: a collected photo is
    written once and never rewritten, so sharing its bytes with the poll's own file is
    safe, and it means the hall costs no second copy of every picture."""
    present = []
    for name in names:
        if not _SAFE_NAME.match(name or ""):
            continue
        destination = target / name
        if not destination.exists():
            origin = next((source / name for source in sources if (source / name).is_file()), None)
            if origin is None:
                continue
            try:
                target.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(origin, destination)
                except OSError:
                    shutil.copy2(origin, destination)
            except OSError:
                continue  # one unreadable photo costs that work a picture, not the record
        present.append(name)
    return present


def _square(image, crop: dict | None, side: int):
    """`image` as a side x side square: through the administrator's crop (a square in the
    photo's own pixels that may hang off its edges -- see voting.Poll.crops) when there is
    one, otherwise filling the square from the centre."""
    from PIL import Image, ImageOps

    if not crop:
        return ImageOps.fit(image, (side, side), Image.LANCZOS)
    x, y, size = float(crop["x"]), float(crop["y"]), float(crop["size"])
    scale = side / size
    square = Image.new("RGB", (side, side), THUMB_BACKGROUND)
    left, top = max(0, math.floor(x)), max(0, math.floor(y))
    right, bottom = min(image.width, math.ceil(x + size)), min(image.height, math.ceil(y + size))
    if right <= left or bottom <= top:
        return square
    region = image.crop((left, top, right, bottom))
    region = region.resize((max(1, round(region.width * scale)), max(1, round(region.height * scale))),
                           Image.LANCZOS)
    square.paste(region, (round((left - x) * scale), round((top - y) * scale)))
    return square


def _make_thumb(directory: Path, name: str, crop: dict | None) -> str | None:
    """Writes the square cover for photo `name` and returns its file name, or None when the
    photo cannot be read -- the page then shows the photo itself."""
    try:
        from PIL import Image, ImageOps

        with Image.open(directory / name) as opened:
            # Rotation first, as the browser and the board renderer both do: a crop is in
            # the coordinates of the photo the way it is SHOWN.
            rotated = (ImageOps.exif_transpose(opened) or opened).convert("RGB")
            thumb = _square(rotated, crop, THUMB_SIDE)
        thumb_name = THUMB_PREFIX + name
        temporary = directory / (thumb_name + ".tmp")
        thumb.save(temporary, "JPEG", quality=THUMB_QUALITY, optimize=True)
        temporary.replace(directory / thumb_name)
        return thumb_name
    except Exception:  # noqa: BLE001 -- a broken photo must not cost the contest its record
        return None


# --------------------------------------------------------------------------- recording


def _record(
    entry: str, contest_id: str, standings: list, *, hashtag: str, title: str, badge: str,
    created_at: str, closed_at: str, voters: int, sources: list[Path], crops: dict, tier: int = 0,
) -> Contest:
    target = media_dir(entry, contest_id)
    works = []
    for place, (work, votes) in enumerate(standings, start=1):
        photos = _copy_photos(list(work.media), sources, target)
        crop = _clean_crop(crops.get(work.entry_id))
        thumb = _make_thumb(target, photos[0], crop) if photos else None
        works.append(Work(
            entry_id=str(work.entry_id), place=place, votes=int(votes),
            author_id=work.author_id, author_name=work.author_name,
            author_username=work.author_username, text=work.text, posted_at=work.posted_at,
            message_id=int(work.message_id or 0), photos=photos, thumb=thumb, crop=crop,
        ))
    contest = Contest(
        contest_id=contest_id, entry=entry, hashtag=hashtag, title=title, badge=badge,
        created_at=created_at, closed_at=closed_at, voters=voters, works=works, tier=tier,
    )
    save_contest(contest)
    return contest


def record_poll(poll: "voting.Poll", standings: list | None = None, closed_at: str | None = None) -> Contest:
    """Writes `poll` into the hall as a finished contest and returns the record.

    `standings` is poll.tally() -- every admitted work, best first -- and is taken as given
    so the hall shows exactly the board that was announced. Recording the same poll again
    (a vote re-closed after an admission changed) replaces its record: the newer close is
    the truth, as it is for voting.save_results. Photos already copied are kept, so a
    re-record after "очистить" does not lose them."""
    standings = poll.tally() if standings is None else standings
    with _write_lock:
        return _record(
            poll.entry, poll.poll_id, standings,
            hashtag=poll.hashtag, title=poll.title, badge=poll.badge,
            created_at=poll.created_at,
            closed_at=closed_at or datetime.now(timezone.utc).isoformat(),
            voters=len(poll.votes),
            sources=voting.photo_dirs(poll.entry, poll.poll_id), crops=poll.crops,
            tier=_poll_tier(poll.hashtag, poll.tier),
        )


def import_history(entry: str) -> dict:
    """Brings every contest the hall does not have yet in from /vote's own records, and
    says how many: {"added", "known", "without_photos"}.

    Two sources. The announced results records (voting.save_results), which a clear keeps;
    and closed polls still on disk that were never announced through the bot. A contest
    already in the hall is never overwritten from here -- its record is newer than any
    file this reads.

    Photos come from the poll's live media directory or the one its clear archived
    (voting.photo_dirs). A week whose photos were deleted outright comes in without them,
    counted in `without_photos`; the bot then fetches them back from the chat
    (bot_listener._restore_hall_photos)."""
    added = known = without_photos = 0
    with _write_lock:
        recorded = {path.stem for path in contests_dir(entry).glob("*.json")} if contests_dir(entry).exists() else set()
        for poll_id in voting.results_poll_ids(entry):
            if poll_id in recorded:
                known += 1
                continue
            record = voting.load_results(entry, poll_id)
            if not record or not _SAFE_NAME.match(poll_id):
                continue
            poll = voting.load_poll(entry, poll_id) or voting.load_archived_poll(entry, poll_id)
            by_id = {work.entry_id: work for work in poll.entries} if poll else {}
            standings = []
            for row in record.get("standings") or []:
                if not isinstance(row, dict):
                    continue
                entry_id = str(row.get("entry_id") or "")
                live = by_id.get(entry_id)
                standings.append((voting.Entry(
                    entry_id=entry_id,
                    message_id=int(row.get("message_id") or (live.message_id if live else 0) or 0),
                    author_id=_int_or_none(row.get("author_id")),
                    author_name=row.get("author_name") or "Unknown",
                    author_username=row.get("author_username"),
                    text=row.get("text") or "",
                    media=list(row.get("media") or []),
                    posted_at=row.get("posted_at") or (live.posted_at if live else ""),
                ), int(row.get("votes") or 0)))
            if not standings:
                continue
            hashtag = (voting.normalize_hashtag(record.get("hashtag"))
                       or (poll.hashtag if poll else voting.CONTEST_HASHTAG))
            contest = _record(
                entry, poll_id, standings,
                hashtag=hashtag,
                title=record.get("title") or (poll.title if poll else ""),
                badge=record.get("badge") or (poll.badge if poll else ""),
                created_at=record.get("created_at") or (poll.created_at if poll else ""),
                closed_at=record.get("announced_at") or "",
                voters=int(record.get("voters") or 0),
                sources=voting.photo_dirs(entry, poll_id), crops=poll.crops if poll else {},
                tier=_poll_tier(hashtag, record.get("tier") or (poll.tier if poll else 0)),
            )
            recorded.add(poll_id)
            added += 1
            if not any(work.photos for work in contest.works):
                without_photos += 1
        for poll_id in voting.poll_ids(entry):
            if poll_id in recorded:
                continue
            poll = voting.load_poll(entry, poll_id)
            if poll is None or poll.open or not poll.winner_entry_id or not _SAFE_NAME.match(poll_id):
                continue
            _record(
                entry, poll_id, poll.tally(), hashtag=poll.hashtag, title=poll.title,
                badge=poll.badge, created_at=poll.created_at, closed_at=poll.created_at,
                voters=len(poll.votes), sources=voting.photo_dirs(entry, poll_id), crops=poll.crops,
                tier=_poll_tier(poll.hashtag, poll.tier),
            )
            recorded.add(poll_id)
            added += 1
    return {"added": added, "known": known, "without_photos": without_photos}


def load_archive(directory: Path | None = None) -> list[dict]:
    """The contests in hall_archive/contests.json, as written there: each with its works
    in the order its Telegram poll listed them. [] when there is no archive."""
    path = (directory or _archive_dir()) / "contests.json"
    if not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [item for item in raw.get("contests") or [] if isinstance(item, dict)]


def archive_standings(record: dict) -> list[tuple["voting.Entry", int]]:
    """One archived contest's works, best first. A tie keeps the poll's own order -- the
    order the works were shown in -- which is what the bot's tally does with post order."""
    rows = [row for row in record.get("works") or [] if isinstance(row, dict)]
    ranked = sorted(enumerate(rows), key=lambda pair: (-int(pair[1].get("votes") or 0), pair[0]))
    standings = []
    for _, row in ranked:
        photo = str(row.get("photo") or "")
        standings.append((voting.Entry(
            entry_id=str(row.get("entry_id") or ""),
            message_id=int(row.get("message_id") or 0),
            author_id=_int_or_none(row.get("author_id")),
            author_name=str(row.get("author_name") or "Unknown"),
            author_username=row.get("author_username") or None,
            text=str(row.get("text") or ""),
            media=[photo] if _SAFE_NAME.match(photo) else [],
            posted_at=str(row.get("posted_at") or ""),
        ), int(row.get("votes") or 0)))
    return standings


def import_archive(entry: str, directory: Path | None = None) -> dict:
    """Writes in every archived contest (hall_archive/) the hall does not have yet, and
    says how many: {"added", "known", "works_without_photos"}. Like import_history it
    never overwrites a contest already in the hall, so running it again changes nothing.

    The photos are the album pictures the channel's vote showed, kept beside the records.
    A work without one but with the message id of its post in the chat is fetched back
    from there by the bot afterwards (works_missing_photos), as any other hall work is."""
    directory = directory or _archive_dir()
    added = known = works_without_photos = 0
    with _write_lock:
        recorded = {path.stem for path in contests_dir(entry).glob("*.json")} if contests_dir(entry).exists() else set()
        for record in load_archive(directory):
            contest_id = str(record.get("contest_id") or "")
            if not _SAFE_NAME.match(contest_id):
                continue
            if contest_id in recorded:
                known += 1
                continue
            standings = archive_standings(record)
            if not standings:
                continue
            contest = _record(
                entry, contest_id, standings,
                hashtag=voting.normalize_hashtag(record.get("hashtag")) or voting.CONTEST_HASHTAG,
                title=str(record.get("title") or ""), badge=str(record.get("badge") or ""),
                created_at=str(record.get("created_at") or ""), closed_at=str(record.get("closed_at") or ""),
                voters=int(record.get("voters") or 0),
                sources=[directory / "media" / contest_id], crops={}, tier=_tier(record.get("tier")),
            )
            recorded.add(contest_id)
            added += 1
            works_without_photos += sum(1 for work in contest.works if not work.photos)
    return {"added": added, "known": known, "works_without_photos": works_without_photos}


def works_missing_photos(entry: str) -> list[tuple[str, str, int]]:
    """(contest id, entry id, message id) of every work in the hall with no picture --
    a week whose photos were deleted before the hall kept copies. The message id is the
    post's first message, which is what an entry id is (voting.Entry), so a record made
    before message ids were stored still points at its post."""
    missing = []
    for contest in snapshot(entry).contests:
        for work in contest.works:
            if work.photos:
                continue
            message_id = work.message_id or (int(work.entry_id) if work.entry_id.isdigit() else 0)
            if message_id:
                missing.append((contest.contest_id, work.entry_id, message_id))
    return missing


def attach_photos(entry: str, contest_id: str, entry_id: str, names: list[str]) -> bool:
    """Puts photos fetched back from the chat (already in media_dir) into a work's record,
    with a fresh cover. Returns whether the work now has a picture."""
    with _write_lock:
        contest = load_contest(entry, contest_id)
        if contest is None:
            return False
        work = next((w for w in contest.works if w.entry_id == str(entry_id)), None)
        if work is None:
            return False
        directory = media_dir(entry, contest_id)
        present = [name for name in names if _SAFE_NAME.match(name or "") and (directory / name).is_file()]
        if not present:
            return False
        work.photos = present
        work.thumb = _make_thumb(directory, present[0], work.crop)
        save_contest(contest)
        return True


def relabel_contest(entry: str, contest_id: str, hashtag, title: str = "", badge: str = "") -> Contest | None:
    """Says what a recorded contest was, after the fact: its hashtag, title and winner's
    badge -- a week recorded as "Итоги недели" that was really a thematic contest (or the
    other way round). Returns the contest as it now is, or None when there is no such
    contest. The weekly hashtag clears the title and badge: that contest has fixed ones."""
    tag = voting.normalize_hashtag(hashtag) or voting.CONTEST_HASHTAG
    with _write_lock:
        contest = load_contest(entry, contest_id)
        if contest is None:
            return None
        contest.hashtag = tag
        weekly = tag == voting.CONTEST_HASHTAG
        contest.title = "" if weekly else (title or "")[:voting.THEME_TITLE_MAX_LENGTH].strip()
        contest.badge = "" if weekly else (badge or "")[:voting.THEME_BADGE_MAX_LENGTH].strip()
        if tag != MONTHLY_HASHTAG:
            contest.tier = 0   # only a monthly round crowns a single medal
        save_contest(contest)
        return contest


# ------------------------------------------------------------------------------ reading


@dataclass(frozen=True)
class MedalLine:
    """One kind of medal in an artist's points: the contests' golds, the month's golds..."""
    medal: int        # 1 gold, 2 silver, 3 bronze
    monthly: bool
    count: int

    @property
    def each(self) -> int:
        return medal_points(self.medal, self.monthly)

    @property
    def points(self) -> int:
        return self.count * self.each


@dataclass(frozen=True)
class Score:
    """An artist's leaderboard points and what they are made of."""
    medals: tuple[MedalLine, ...]   # gold first; the month's before the contests' of a kind
    contests: int                    # contests entered, each counted once

    @property
    def participation(self) -> int:
        return self.contests * PARTICIPATION_POINTS

    @property
    def points(self) -> int:
        return sum(line.points for line in self.medals) + self.participation


@dataclass
class Artist:
    key: str
    author_id: int | None
    name: str
    username: str | None
    # (contest, work), newest contest first.
    entries: list[tuple[Contest, Work]] = field(default_factory=list)

    @property
    def wins(self) -> list[Contest]:
        return [contest for contest, work in self.entries if contest.winner() is work]

    @property
    def podiums(self) -> int:
        return sum(1 for contest, work in self.entries if contest.on_podium(work))

    def medals(self, medal: int) -> int:
        """How many times this artist took `medal` (1 gold, 2 silver, 3 bronze) -- by
        Contest.medal_for: a nought earns no medal whatever its place, and a monthly
        round's winner takes the round's own medal."""
        return sum(1 for contest, work in self.entries if contest.medal_for(work) == medal)

    @property
    def total_votes(self) -> int:
        return sum(work.votes for _, work in self.entries)

    def best_place(self) -> int | None:
        """The best medal taken (1 is gold), or None for an artist without one."""
        medals = [contest.medal_for(work) for contest, work in self.entries if contest.on_podium(work)]
        return min(medals) if medals else None

    def score(self) -> Score:
        """The leaderboard's points, in one pass over the entries: every medal by
        medal_points, and PARTICIPATION_POINTS once per contest entered -- two works in
        one contest are one participation, though each keeps its own medal."""
        counts: dict[tuple[int, bool], int] = {}
        contests = set()
        for contest, work in self.entries:
            contests.add(contest.contest_id)
            medal = contest.medal_for(work)
            if medal is not None:
                kind = (medal, contest.is_monthly)
                counts[kind] = counts.get(kind, 0) + 1
        order = sorted(counts, key=lambda kind: (kind[0], not kind[1]))
        return Score(medals=tuple(MedalLine(medal, monthly, counts[(medal, monthly)]) for medal, monthly in order),
                     contests=len(contests))


@dataclass
class Hall:
    contests: list[Contest]            # newest first
    artists: list[Artist]              # the leaderboard's order
    by_key: dict[str, Artist]
    by_id: dict[str, Contest]


def _rank(artist: Artist) -> tuple:
    """Points (Artist.score); between equal points golds, then silvers, then bronzes, then
    votes, then works entered."""
    return (-artist.score().points, -artist.medals(1), -artist.medals(2), -artist.medals(3),
            -artist.total_votes, -len(artist.entries), artist.name.lower())


def build_hall(contests: list[Contest]) -> Hall:
    """Everything the site shows, from the contests alone. Pure, so it can be tested
    without a disk; snapshot() caches its result."""
    ordered = sorted(contests, key=lambda c: (c.when(), c.contest_id), reverse=True)
    by_key: dict[str, Artist] = {}
    for contest in ordered:
        for work in contest.works:
            artist = by_key.get(work.key)
            if artist is None:
                # Newest contest first, so the name and @tag shown are the current ones.
                artist = by_key[work.key] = Artist(
                    key=work.key, author_id=work.author_id, name=work.author_name,
                    username=work.author_username,
                )
            artist.entries.append((contest, work))
    artists = sorted(by_key.values(), key=_rank)
    return Hall(contests=ordered, artists=artists, by_key=by_key,
                by_id={contest.contest_id: contest for contest in ordered})


_cache: dict[str, tuple[tuple, Hall]] = {}
_cache_lock = threading.Lock()


def snapshot(entry: str) -> Hall:
    """The hall as it is on disk now, parsed only when a contest file has changed since
    the last call. Callers must treat the result as read-only: it is shared."""
    directory = contests_dir(entry)
    files = []
    if directory.exists():
        for path in directory.glob("*.json"):
            try:
                stat = path.stat()
            except OSError:
                continue  # replaced between the listing and the stat; the next call sees it
            files.append((path.name, stat.st_mtime_ns, stat.st_size))
    signature = (str(directory), tuple(sorted(files)))
    with _cache_lock:
        cached = _cache.get(entry)
        if cached is not None and cached[0] == signature:
            return cached[1]
    contests = []
    for name, _, _ in signature[1]:
        try:
            contests.append(Contest.from_dict(json.loads((directory / name).read_text(encoding="utf-8"))))
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            continue  # one corrupt record must not take the whole hall down
    hall = build_hall(contests)
    with _cache_lock:
        _cache[entry] = (signature, hall)
    return hall


def make_preview(directory: Path, name: str) -> str | None:
    """Writes the uncropped preview of photo `name` (PREVIEW_PREFIX + name) and returns its
    file name, or None when the photo cannot be read -- the page then shows the cover."""
    try:
        from PIL import Image, ImageOps

        with _PREVIEW_SLOTS:
            with Image.open(directory / name) as opened:
                # A JPEG decodes straight at a fraction of its size: far less memory and time.
                opened.draft("RGB", (PREVIEW_WIDTH * 2, PREVIEW_MAX_HEIGHT * 2))
                image = (ImageOps.exif_transpose(opened) or opened).convert("RGB")
            image.thumbnail((PREVIEW_WIDTH, PREVIEW_MAX_HEIGHT), Image.LANCZOS)
            preview_name = PREVIEW_PREFIX + name
            # Its own temporary name per thread: two requests for one new preview must not
            # write into the same file.
            temporary = directory / f"{preview_name}.{threading.get_ident()}.tmp"
            image.save(temporary, "JPEG", quality=THUMB_QUALITY, optimize=True, progressive=True)
            temporary.replace(directory / preview_name)
        return preview_name
    except Exception:  # noqa: BLE001 -- a broken photo costs its preview, nothing else
        return None


def preview_file(entry: str, contest_id: str, name: str) -> Path | None:
    """media_file, and for a preview name (PREVIEW_PREFIX + a photo's name) that is not
    made yet, makes it from the photo first. None when there is no such photo."""
    path = media_file(entry, contest_id, name)
    if path is not None or not name.startswith(PREVIEW_PREFIX):
        return path
    source = name[len(PREVIEW_PREFIX):]
    if source.startswith((PREVIEW_PREFIX, THUMB_PREFIX)) or media_file(entry, contest_id, source) is None:
        return None
    if make_preview(media_dir(entry, contest_id), source) is None:
        return None
    return media_file(entry, contest_id, name)


def photo_size(path: Path) -> tuple[int, int] | None:
    """(width, height) of a photo as it is shown -- EXIF rotation applied -- read from its
    header only, and remembered per file version. None when it cannot be read."""
    try:
        version = path.stat().st_mtime_ns
    except OSError:
        return None
    return _photo_size(str(path), version)


@functools.lru_cache(maxsize=8192)
def _photo_size(path: str, version: int) -> tuple[int, int] | None:
    try:
        from PIL import Image

        with Image.open(path) as opened:
            width, height = opened.size
            orientation = opened.getexif().get(0x0112)
    except Exception:  # noqa: BLE001
        return None
    return (height, width) if orientation in (5, 6, 7, 8) else (width, height)


def media_file(entry: str, contest_id: str, name: str) -> Path | None:
    """The picture file for a URL, or None -- strict names AND a containment check, the
    same two-step guard as vote_web.handle_media."""
    if not _SAFE_NAME.match(contest_id or "") or not _SAFE_NAME.match(name or ""):
        return None
    directory = media_dir(entry, contest_id)
    path = (directory / name).resolve()
    if not str(path).startswith(str(directory.resolve()) + os.sep) or not path.is_file():
        return None
    return path
