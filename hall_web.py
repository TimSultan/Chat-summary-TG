"""The Hall of Fame website -- «Доска почёта» -- mounted on the voting server at /hall.

A public contest archive with a separate, signed curator Mini App. Contest screens
need no initData or admin mode. What the contest archive shows is what the chat already
saw announced -- the closed contests (hall_of_fame.py), who took part with which work,
the places and the votes -- arranged four ways: the hall itself (the latest winners, the
best artists, the thematic contests), the chronology of every contest, the list of
artists, and one page per artist with every work they entered and every badge they won.

One page, five screens, chosen by the URL's #fragment; each screen asks for exactly the
data it draws (/api/overview, /api/contests, /api/contests/<id>, /api/artists,
/api/artists/<key>), so the front page never carries the whole archive. Every request
reads the hall through hall_of_fame.snapshot in a worker thread, together with building
its response: this event loop also serves the ballots.

Pictures are served from the hall's own copies. Avatars are fetched through the bot (the
same callable the ballot uses) and only for somebody who is actually in the hall -- the
route is not a way to look up any Telegram user's face.
"""

import asyncio
import json
import os
import re
import time
from typing import Awaitable, Callable

from aiohttp import web

import hall_of_fame
import curator
import curator_web
import comments_web
import stats
import voting
import work_comments
import work_reactions

ROUTE_PREFIX = "/hall"
# The community's name, in the page title and its header.
HALL_BRAND = os.getenv("HALL_BRAND", "ЕЧХ")

_ENTRY_KEY = web.AppKey("hall_entry", str)
_PREFIX_KEY = web.AppKey("hall_prefix", str)
_LOG_KEY = web.AppKey("hall_log", Callable[..., None])
_AVATAR_KEY = web.AppKey("hall_avatar", Callable[[int], Awaitable[bytes | None]])
_AVATAR_CACHE_KEY = web.AppKey("hall_avatar_cache", dict)
# Async, returns (chat @username or None, marked chat id or None): where the works were
# posted, for a "открыть пост" link. Resolved once and kept -- see _link_base.
_CHAT_KEY = web.AppKey("hall_chat", Callable[[], Awaitable[tuple]])
_CHAT_CACHE_KEY = web.AppKey("hall_chat_cache", dict)
_BOT_KEY = web.AppKey("hall_bot", str)

# How many of each the front page shows; the rest is one tap away on its own screen.
OVERVIEW_WINNERS = 12
OVERVIEW_ARTISTS = 10

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_ARTIST_KEY = re.compile(r"^(?:\d{1,20}|n[0-9a-f]{10})$")


# ----------------------------------------------------------------------------- payloads


def _photo_url(base: str, contest: hall_of_fame.Contest, name: str | None) -> str | None:
    return f"{base}/media/{contest.contest_id}/{name}" if name else None


def _author(base: str, author_id, name: str, username: str | None) -> dict:
    handle = str(username or "").lstrip("@")
    return {
        "key": hall_of_fame.author_key(author_id, name),
        "name": name,
        "username": handle or None,
        "avatar": f"{base}/avatar/{author_id}" if author_id is not None else None,
        "telegram": f"https://t.me/{handle}" if re.fullmatch(r"[A-Za-z0-9_]{3,}", handle) else None,
    }


def _post_url(link_base: str | None, message_id: int) -> str | None:
    return f"{link_base}/{message_id}" if link_base and message_id else None


def _work_brief(base: str, contest: hall_of_fame.Contest, work: hall_of_fame.Work) -> dict:
    first = work.photos[0] if work.photos else None
    return {
        "id": work.entry_id,
        "contest": contest.contest_id,
        "place": work.place,
        "votes": work.votes,
        "winner": contest.winner() is work,
        "podium": contest.on_podium(work),
        # Which medal, not just whether: a monthly round's winner takes the round's own
        # (hall_of_fame.Contest.medal_for), so the place alone cannot say.
        "medal": contest.medal_for(work),
        "author": _author(base, work.author_id, work.author_name, work.author_username),
        "comment_key": f"c{contest.contest_id}:{work.entry_id}",
        "thumb": _photo_url(base, contest, work.thumb or first),
        "photo": _photo_url(base, contest, first),
    }


def _work_full(base: str, contest: hall_of_fame.Contest, work: hall_of_fame.Work,
               link_base: str | None) -> dict:
    payload = _work_brief(base, contest, work)
    payload.update({
        "photos": [_photo_url(base, contest, name) for name in work.photos],
        "text": work.text,
        "posted_at": work.posted_at,
        "post_url": _post_url(link_base, work.message_id),
    })
    return payload


def _kind(contest: hall_of_fame.Contest) -> str:
    if contest.is_weekly:
        return "weekly"
    return "monthly" if contest.is_monthly else "theme"


def _contest_summary(base: str, contest: hall_of_fame.Contest) -> dict:
    winner = contest.winner()
    return {
        "id": contest.contest_id,
        "title": contest.label(),
        "hashtag": contest.hashtag,
        "weekly": contest.is_weekly,
        "kind": _kind(contest),
        "badge": contest.winner_badge(),
        "week": contest.week(),
        "closed_at": contest.when(),
        "voters": contest.voters,
        "works": len(contest.works),
        "podium": [_work_brief(base, contest, work) for work in contest.podium()],
        # The first three places, medal or not: a monthly round's medal goes to its winner
        # alone, yet its card still shows who came second and third.
        "top": [_work_brief(base, contest, work) for work in contest.works[:3] if work.votes > 0],
        "winner": _work_brief(base, contest, winner) if winner else None,
    }


def _badges(artist: hall_of_fame.Artist) -> list[dict]:
    """One pill per kind of win: every weekly win is the same 🏆 with a count, each
    thematic contest is its own badge -- that is the achievement the contest promised."""
    grouped: dict[tuple, dict] = {}
    for contest in artist.wins:
        title = voting.WEEKLY_CONTEST_TITLE if contest.is_weekly else contest.label()
        key = (contest.winner_badge(), title)
        badge = grouped.setdefault(key, {
            "badge": key[0], "title": title, "weekly": contest.is_weekly, "kind": _kind(contest),
            "count": 0, "contests": [],
        })
        badge["count"] += 1
        badge["contests"].append(contest.contest_id)
    # Thematic badges first: each is a one-off, the weekly cup is a tally.
    return sorted(grouped.values(), key=lambda b: (b["weekly"], -b["count"], b["title"]))


def scoring_rules() -> dict:
    """What each medal and each contest entered is worth, gold first, for the page's
    explanation of the leaderboard -- the numbers live in hall_of_fame alone."""
    return {
        "medal": [hall_of_fame.medal_points(medal, False) for medal in hall_of_fame.MEDAL_TIERS],
        "monthly": [hall_of_fame.medal_points(medal, True) for medal in hall_of_fame.MEDAL_TIERS],
        "participation": hall_of_fame.PARTICIPATION_POINTS,
    }


def _score(score: hall_of_fame.Score) -> dict:
    """How an artist's points add up, line by line, for their own page."""
    return {
        "points": score.points,
        "medals": [{"medal": line.medal, "monthly": line.monthly, "count": line.count,
                    "each": line.each, "points": line.points} for line in score.medals],
        "contests": score.contests,
        "participation": score.participation,
    }


def _artist_summary(base: str, artist: hall_of_fame.Artist, rank: int, curator_keys=None) -> dict:
    newest_contest, newest_work = artist.entries[0]
    best = next(((c, w) for c, w in artist.entries if c.winner() is w), None) or (newest_contest, newest_work)
    payload = _author(base, artist.author_id, artist.name, artist.username)
    payload.update({
        "rank": rank,
        "curator": False,
        # What the leaderboard is ranked by (hall_of_fame._rank); the medals break a tie.
        "points": artist.score().points,
        "works": len(artist.entries),
        "wins": len(artist.wins),
        "podiums": artist.podiums,
        "gold": artist.medals(1),
        "silver": artist.medals(2),
        "bronze": artist.medals(3),
        "votes": artist.total_votes,
        "best_place": artist.best_place(),
        "badges": _badges(artist),
        "cover": _photo_url(base, best[0], best[1].thumb or (best[1].photos[0] if best[1].photos else None)),
    })
    return payload


def overview_payload(hall: hall_of_fame.Hall, base: str, bot: str = "") -> dict:
    winners = [c for c in hall.contests if c.winner() is not None]
    curator_keys = stats.curator_ids(hall.contests[0].entry, hall) if hall.contests else set()
    return {
        "brand": HALL_BRAND,
        "bot": bot or None,
        "stats": {
            "contests": len(hall.contests),
            "works": sum(len(c.works) for c in hall.contests),
            "artists": len(hall.artists),
            "themes": sum(1 for c in hall.contests if _kind(c) == "theme"),
        },
        "latest": [_contest_summary(base, c) for c in winners[:OVERVIEW_WINNERS]],
        "artists": [_artist_summary(base, a, rank, curator_keys) for rank, a in enumerate(hall.artists[:OVERVIEW_ARTISTS], start=1)],
        "scoring": scoring_rules(),
        "themes": [_contest_summary(base, c) for c in hall.contests if _kind(c) == "theme"],
    }


def contests_payload(hall: hall_of_fame.Hall, base: str) -> dict:
    return {"contests": [_contest_summary(base, c) for c in hall.contests]}


def contest_payload(hall: hall_of_fame.Hall, base: str, contest_id: str, link_base: str | None) -> dict | None:
    contest = hall.by_id.get(contest_id)
    if contest is None:
        return None
    payload = _contest_summary(base, contest)
    payload["entries"] = _with_comment_counts(contest.entry, [_work_full(base, contest, work, link_base) for work in contest.works])
    return {"contest": payload}


def _with_comment_counts(entry: str, works: list[dict]) -> list[dict]:
    """Adds each contest work's comment count and reactions (one read of the store)."""
    talk, react = curator.social_for(entry, [w["comment_key"] for w in works])
    for work in works:
        work["comments"] = talk.get(work["comment_key"], 0)
        work["reactions"] = react.get(work["comment_key"], [])
    return works


def artists_payload(hall: hall_of_fame.Hall, base: str, entry: str = '') -> dict:
    entry = entry or (hall.contests[0].entry if hall.contests else '')
    curator_keys = stats.curator_ids(entry, hall)
    return {"artists": [_artist_summary(base, a, rank, curator_keys) for rank, a in enumerate(hall.artists, start=1)],
            "scoring": scoring_rules(),
            "painters": [dict(a, curator=a['key'] in curator_keys) for a in curator.painters(entry, base) if a['key'] not in hall.by_key]}


def _portfolio_artist(author: dict, painted: list, is_curator: bool) -> dict:
    """An artist with no contest entries, in the shape of a contest artist's page: every
    contest figure is zero, so one page draws both."""
    return dict(author, rank=None, curator=is_curator, points=0, works=0, wins=0, podiums=0,
                gold=0, silver=0, bronze=0, votes=0, badges=[],
                score=dict(points=0, medals=[], contests=0, participation=0),
                entries=[], painted=painted, curator_score=curator.artist_score(painted))


def _contest_wins(artist: hall_of_fame.Artist) -> dict[int, dict]:
    """{post's message id: the best medal it took}, over the artist's contest works -- for
    the portfolio work that is the same post. Only a medal (1-3) counts as a win."""
    wins: dict[int, dict] = {}
    for contest, work in artist.entries:
        medal = contest.medal_for(work)
        if not medal or not work.message_id:
            continue
        if work.message_id not in wins or medal < wins[work.message_id]["medal"]:
            wins[work.message_id] = {"medal": medal, "place": work.place, "title": contest.label(),
                                     "weekly": contest.is_weekly}
    return wins


def _for_mosaic(entry: str, base: str, works: list[dict], wins: dict | None = None) -> list[dict]:
    """Works for the artist page's mosaic -- the portfolio's and the contest ones: each with
    `preview`, its first photo whole and uncropped (made on its first request, see
    hall_of_fame.preview_file), and that photo's `w` and `h`, so the page places every tile
    and keeps its space before it loads. A portfolio work that is a post which took a contest
    medal gets `win` (_contest_wins). Only on the artist pages: the other galleries draw
    square covers and get none of it."""
    for work in works:
        message_id = work.pop("message_id", None)
        if wins and message_id in wins:
            work["win"] = dict(wins[message_id])
        photos = work.get("photos") or []
        if not photos:
            continue
        contest_id, name = photos[0].rsplit("/", 2)[-2:]
        work["preview"] = f"{base}/media/{contest_id}/{hall_of_fame.PREVIEW_PREFIX}{name}"
        size = hall_of_fame.photo_size(hall_of_fame.media_dir(entry, contest_id) / name)
        if size:
            work["w"], work["h"] = size
    return works


def artist_payload(hall: hall_of_fame.Hall, base: str, key: str, link_base: str | None,
                   entry: str = '') -> dict | None:
    artist = hall.by_key.get(key)
    if artist is None:
        portfolio = curator.gallery(entry, base, link_base, author=int(key)) if key.isdigit() else {'works': []}
        if not portfolio['works']:
            return None
        newest = portfolio['works'][0]['author']
        painted = _for_mosaic(entry, base, portfolio['works'])
        return {'artist': _portfolio_artist(newest, painted, curator.is_curator(entry, int(key), hall))}
    rank = hall.artists.index(artist) + 1
    entry = artist.entries[0][0].entry
    payload = _artist_summary(base, artist, rank, stats.curator_ids(entry, hall))
    payload["score"] = _score(artist.score())
    payload["entries"] = _for_mosaic(entry, base, _with_comment_counts(entry, [
        dict(_work_full(base, contest, work, link_base),
             contest_title=contest.label(), contest_week=contest.week(),
             contest_weekly=contest.is_weekly, contest_badge=contest.winner_badge(),
             contest_works=len(contest.works))
        for contest, work in artist.entries
    ]))
    painted = curator.gallery(entry, base, link_base, author=artist.author_id)['works'] if artist.author_id is not None else []
    payload['painted'] = _for_mosaic(entry, base, painted, _contest_wins(artist))
    payload['curator_score'] = curator.artist_score(painted)
    return {"artist": payload}


def owner_payload(hall: hall_of_fame.Hall, base: str, user: dict, link_base: str | None,
                  entry: str) -> dict:
    """«Мой профиль»: exactly the artist page anybody sees at #/artist/<id>, for the signed-in
    user -- and, before their first work or contest, the same page with nothing in it yet."""
    data = artist_payload(hall, base, str(user['id']), link_base, entry)
    if data is None:
        name = ' '.join(str(user.get(k) or '') for k in ('first_name', 'last_name')).strip() or 'Мой профиль'
        author = _author(base, user['id'], name, user.get('username'))
        author['avatar'] = None   # /avatar serves only somebody with a work in the hall
        data = {'artist': _portfolio_artist(author, [], False)}
    return data


def inbox_payload(hall: hall_of_fame.Hall, base: str, user_id, link_base: str | None, entry: str) -> dict:
    """«Комментарии»: what other people wrote under the signed-in user's works -- their
    contest works and their portfolio -- newest first. Each comment names its work by key;
    `works` holds only the works those comments are under, each as the photo viewer
    draws it, so the page opens one straight onto its comments."""
    works = {}
    artist = hall.by_key.get(str(user_id))
    for contest, work in (artist.entries if artist else []):
        payload = dict(_work_full(base, contest, work, link_base), contest_title=contest.label(),
                       contest_week=contest.week(), contest_badge=contest.winner_badge())
        works[payload["comment_key"]] = payload
    for work in curator.gallery(entry, base, link_base, author=int(user_id))["works"]:
        work.pop("message_id", None)
        works[work["comment_key"]] = work
    count, comments = work_comments.received(entry, user_id, works, base)
    under = {comment["work"] for comment in comments}
    return {"count": count, "comments": comments, "works": {k: w for k, w in works.items() if k in under}}


_SHARE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{8,32}$")


_HASHTAG = re.compile(r"(?<![\w#])#[^\s#]+")
# The chat's own name for its weekly contest means nothing to a stranger.
CLIENT_WEEKLY_TITLE = "Конкурс недели"
CLIENT_WEEKLY_BADGE = "Победа в конкурсе недели"


def _without_hashtags(text: str) -> str:
    lines = (" ".join(_HASHTAG.sub("", line).split()) for line in (text or "").splitlines())
    return "\n".join(line for line in lines if line)


def share_payload(hall: hall_of_fame.Hall, base: str, key: str, entry: str) -> dict | None:
    """The artist page for a client (/p/<token>): the same works, medals and ratings, and
    one way out only -- the artist's Telegram contact. No post links, no comments or
    reactions (their keys go, so the photo viewer offers neither), no hashtags in the
    captions, and the weekly contest called what a stranger would call it."""
    data = artist_payload(hall, base, key, None, entry)
    if data is None:
        return None
    artist = data["artist"]
    artist.pop("curator", None)
    for badge in artist.get("badges", []):
        if badge.get("weekly"):
            badge["title"] = CLIENT_WEEKLY_BADGE
    for work in artist.get("painted", []) + artist.get("entries", []):
        for field in ("comment_key", "comments", "reactions", "post_url"):
            work.pop(field, None)
        work["author"] = {"key": work["author"]["key"], "name": work["author"]["name"], "avatar": work["author"].get("avatar")}
        if work.get("text"):
            work["text"] = _without_hashtags(work["text"])
        if work.get("contest_weekly") or work.get("contest_title") == voting.WEEKLY_CONTEST_TITLE:
            work["contest_title"] = CLIENT_WEEKLY_TITLE
        win = work.get("win")
        if win and (win.get("weekly") or win.get("title") == voting.WEEKLY_CONTEST_TITLE):
            win["title"] = CLIENT_WEEKLY_TITLE
    return data


def _public_base(request: web.Request) -> str:
    """Where links to this site point: WEBAPP_PUBLIC_URL when it is set, else this request's
    own address."""
    from vote_web import _CFG_KEY
    configured = getattr(request.app.get(_CFG_KEY), "webapp_public_url", None)
    return (configured or f"{request.scheme}://{request.host}").rstrip("/")


# ----------------------------------------------------------------------------- handlers


async def _link_base(request: web.Request) -> str | None:
    """'https://t.me/<chat>' or 'https://t.me/c/<id>' for links to the original posts.

    Asked of the bot once and kept: the chat does not move, and resolving it is a Telegram
    round trip. A failure is not kept, so a later request can still find it. A basic group
    (no -100 id) and a private chat have no link form, and the page simply shows none."""
    cache = request.app[_CHAT_CACHE_KEY]
    if "base" not in cache:
        try:
            username, chat_id = await request.app[_CHAT_KEY]()
        except Exception as e:
            request.app[_LOG_KEY](f"[hall] could not resolve the chat for post links: {e}")
            return None
        if username:
            cache["base"] = f"https://t.me/{str(username).lstrip('@')}"
        elif chat_id is not None and str(chat_id).startswith("-100"):
            cache["base"] = f"https://t.me/c/{str(chat_id)[4:]}"
        else:
            cache["base"] = None
    return cache["base"]


async def _serve(request: web.Request, build, needs_link: bool = False) -> web.Response:
    """Runs `build(hall, base, link_base)` -- the snapshot read and the payload together --
    in a worker thread, and answers 404 when it returns None."""
    entry = request.app[_ENTRY_KEY]
    base = request.app[_PREFIX_KEY]
    link_base = await _link_base(request) if needs_link else None

    def work():
        started = time.perf_counter()
        payload = build(hall_of_fame.snapshot(entry), base, link_base)
        response = web.json_response(payload if payload is not None else {"error": "не найдено"},
                                     status=200 if payload is not None else 404,
                                     headers={"Cache-Control": "public, max-age=60"})
        response.headers['Server-Timing'] = f'hall;dur={(time.perf_counter()-started)*1000:.1f}'
        return response
    return await asyncio.to_thread(work)


async def handle_overview(request: web.Request) -> web.Response:
    bot = request.app[_BOT_KEY]
    return await _serve(request, lambda hall, base, _: overview_payload(hall, base, bot))


async def handle_contests(request: web.Request) -> web.Response:
    return await _serve(request, lambda hall, base, _: contests_payload(hall, base))


async def handle_contest(request: web.Request) -> web.Response:
    contest_id = request.match_info["contest_id"]
    if not _SAFE_NAME.match(contest_id or ""):
        raise web.HTTPNotFound()
    return await _serve(
        request, lambda hall, base, link: contest_payload(hall, base, contest_id, link), needs_link=True,
    )


async def handle_artists(request: web.Request) -> web.Response:
    return await _serve(request, lambda hall, base, _: artists_payload(hall, base, request.app[_ENTRY_KEY]))


async def handle_artist(request: web.Request) -> web.Response:
    key = request.match_info["key"]
    if not _ARTIST_KEY.match(key or ""):
        raise web.HTTPNotFound()
    return await _serve(request, lambda hall, base, link: artist_payload(
        hall, base, key, link, entry=request.app[_ENTRY_KEY]), needs_link=True)


async def handle_media(request: web.Request) -> web.Response:
    # preview_file: an uncropped preview for the artist page's mosaic is made here, in the
    # worker thread, the first time it is asked for.
    path = await asyncio.to_thread(hall_of_fame.preview_file,
        request.app[_ENTRY_KEY], request.match_info["contest_id"], request.match_info["name"],
    )
    if path is None:
        raise web.HTTPNotFound()
    # A week: a recorded photo never changes under its name (a re-record copies only what
    # is missing), and the thumbnails are rewritten under the same name only on a re-close.
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})


async def handle_avatar(request: web.Request) -> web.Response:
    """An artist's current Telegram avatar -- only for somebody who is in the hall. Found
    photos and "has no photo" are cached for the process; a failed fetch is not, so the
    next page view can retry it."""
    raw = request.match_info["user_id"]
    if not raw.isdigit():
        raise web.HTTPNotFound()
    user_id = int(raw)
    cache = request.app[_AVATAR_CACHE_KEY]
    if user_id not in cache:
        entry = request.app[_ENTRY_KEY]
        def is_known():
            if str(user_id) in hall_of_fame.snapshot(entry).by_key:
                return True
            with curator.database(entry) as db:
                # A portfolio author, or somebody who signed a comment with their name --
                # never an anonymous one: the id is all an anonymous comment hides.
                return db.execute('''SELECT 1 FROM works WHERE author_id=? UNION ALL
                    SELECT 1 FROM comments WHERE user_id=? AND anonymous=0 AND deleted_at IS NULL LIMIT 1''',
                    (user_id, user_id)).fetchone() is not None
        known = await asyncio.to_thread(is_known)
        if not known:
            raise web.HTTPNotFound()
        try:
            avatar = await request.app[_AVATAR_KEY](user_id)
        except Exception as e:
            request.app[_LOG_KEY](f"[hall] could not fetch avatar for {user_id}: {e}")
            raise web.HTTPServiceUnavailable()
        cache[user_id] = bytes(avatar) if avatar else None
    if not cache[user_id]:
        raise web.HTTPNotFound()
    return web.Response(body=cache[user_id], content_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


async def handle_share_link(request: web.Request) -> web.Response:
    """«Поделиться портфолио»: the artist's lasting link, made on the first ask."""
    key = request.query.get("artist", "")
    if not _ARTIST_KEY.match(key):
        raise web.HTTPNotFound()
    entry, base = request.app[_ENTRY_KEY], request.app[_PREFIX_KEY]
    public = _public_base(request)

    def work():
        started = time.perf_counter()
        data = artist_payload(hall_of_fame.snapshot(entry), base, key, None, entry)
        if data is None:
            return web.json_response({"error": "не найдено"}, status=404)
        # By @username when the artist has one nobody else's link holds; a token otherwise.
        name = curator.share_name(entry, key, data["artist"].get("username"))
        path = f"/@{name}" if name else f"/p/{curator.share_token(entry, key)}"
        return web.json_response({"path": path, "url": public + path}, headers={
            "Cache-Control": "no-store", "Server-Timing": f"hall;dur={(time.perf_counter()-started)*1000:.1f}"})
    return await asyncio.to_thread(work)


def _share_ref(raw: str) -> str | None:
    """A link's reference as the page sends it: a token, or "@username"."""
    if raw.startswith("@"):
        return raw if curator.USERNAME.match(raw[1:]) else None
    return raw if _SHARE_TOKEN.match(raw) else None


async def handle_share_data(request: web.Request) -> web.Response:
    ref = _share_ref(request.match_info["token"])
    if ref is None:
        raise web.HTTPNotFound()
    entry = request.app[_ENTRY_KEY]

    def build(hall, base, _):
        key = curator.share_artist(entry, ref)
        if key is None and ref.startswith("@"):
            # A contest artist whose portfolio link was never made: by their username now.
            key = next((a.key for a in hall.artists if (a.username or "").lower() == ref[1:].lower()), None)
        return share_payload(hall, base, key, entry) if key else None
    return await _serve(request, build)


async def handle_share_page(request: web.Request) -> web.Response:
    """/p/<token>: the client's page. Reached at another address than WEBAPP_PUBLIC_URL --
    the one a link was made under, before the site moved -- it sends the visitor on to the
    same path there, so a shared link keeps working through a change of domain (as long as
    the old address still reaches this server)."""
    name = request.match_info.get("name")
    ref = _share_ref("@" + name if name is not None else request.match_info["token"])
    if ref is None:
        raise web.HTTPNotFound()
    public = _public_base(request)
    if not public.endswith("://" + request.host):
        raise web.HTTPMovedPermanently(public + request.raw_path)
    return web.Response(text=_page(request, ref), content_type="text/html")


def _page(request: web.Request, share: str = "") -> str:
    bot = request.app[_BOT_KEY]
    bot = bot if re.fullmatch(r'[A-Za-z0-9_]+', bot) else ''
    return (PAGE_HTML.replace("__PREFIX__", request.app[_PREFIX_KEY]).replace("__BRAND__", HALL_BRAND)
            .replace('__BOT__', bot).replace('__SHARE__', share)
            .replace("__REACTIONS__", json.dumps(work_reactions.REACTIONS, ensure_ascii=False)))


async def handle_page(request: web.Request) -> web.Response:
    return web.Response(text=_page(request), content_type="text/html")


def attach(app: web.Application, entry: str, log=print, route_prefix: str = ROUTE_PREFIX,
           avatar=None, chat=None, bot_username: str | None = None) -> web.Application:
    """Adds the site to the application vote_web.create_app builds, under its own AppKeys
    (hall_*). `avatar` takes an author id and returns photo bytes or None; `chat` is an
    async callable returning (chat @username, marked chat id) for links to the original
    posts. Either may be left out: the page then shows initials and no post links."""
    async def _no_avatar(user_id):
        return None

    async def _no_chat():
        return None, None

    prefix = route_prefix.rstrip("/")
    app[_ENTRY_KEY] = entry
    app[_PREFIX_KEY] = prefix
    app[_LOG_KEY] = log
    app[_AVATAR_KEY] = avatar or _no_avatar
    app[_AVATAR_CACHE_KEY] = {}
    app[_CHAT_KEY] = chat or _no_chat
    app[_CHAT_CACHE_KEY] = {}
    app[_BOT_KEY] = (bot_username or "").lstrip("@")
    curator_web.attach(app, entry, prefix, _link_base)
    comments_web.attach(app, entry, prefix, _link_base)
    app.add_routes([
        web.get(prefix, handle_page),
        web.get(f"{prefix}/", handle_page),
        web.get(f"{prefix}/api/overview", handle_overview),
        web.get(f"{prefix}/api/contests", handle_contests),
        web.get(prefix + "/api/contests/{contest_id}", handle_contest),
        web.get(f"{prefix}/api/artists", handle_artists),
        web.get(prefix + "/api/artists/{key}", handle_artist),
        web.get(prefix + "/media/{contest_id}/{name}", handle_media),
        web.get(prefix + "/avatar/{user_id}", handle_avatar),
        web.get(prefix + "/api/share/link", handle_share_link),
        web.get(prefix + "/api/share/{token}", handle_share_data),
        web.get("/p/{token}", handle_share_page),
        web.get("/@{name}", handle_share_page),
    ])
    log(f"[hall] mounted at {prefix}")
    return app


PAGE_HTML = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
<title>Доска почёта · __BRAND__</title>
<script id="tgsdk" src="https://telegram.org/js/telegram-web-app.js" async></script>
<style>
  /* v1's navy, pinned dark for v1's reason -- miniatures read against it -- plus the
     three medal colours, which are what a hall of fame is made of. */
  :root {
    color-scheme: dark;
    --bg: #121a23;
    --surface: #17212b;
    --card: #1e2a37;
    --card-hi: #243242;
    --line: rgba(255,255,255,.08);
    --fg: #f3f5f7;
    --muted: #8d9cab;
    --accent: #3390ec;
    --gold: #f2c14e;
    --gold-soft: rgba(242,193,78,.14);
    --silver: #c3ccd6;
    --bronze: #d6905f;
    --radius: 16px;
    --shadow: 0 10px 30px rgba(0,0,0,.35);
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  [hidden] { display: none !important; }
  /* clip, not hidden: hidden made <body> a scroll container that never scrolls, and every
     position: sticky inside it -- the rating screen's medal bar -- never stuck. */
  html, body { overflow-x: hidden; }
  @supports (overflow-x: clip) { html, body { overflow-x: clip; } }
  body {
    margin: 0; background: var(--bg); color: var(--fg);
    font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", sans-serif;
  }
  a { color: inherit; text-decoration: none; }
  button { font: inherit; color: inherit; cursor: pointer; }
  img { display: block; }
  .wrap { max-width: 1120px; margin: 0 auto; padding: 0 16px; }

  /* ------------------------------------------------------------------ top bar */
  /* Scrolls away with the page, as it always has in practice (see overflow-x above): on a
     phone its two rows would otherwise take the room the medal bar needs. */
  .top { position: relative; z-index: 20; background: rgba(18,26,35,.94);
         border-bottom: 1px solid var(--line); backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px); }
  .topInner { display: flex; align-items: center; gap: 14px; height: 56px; }
  .brand { display: flex; align-items: center; gap: 9px; font-weight: 800; letter-spacing: .01em; white-space: nowrap; }
  .brand .cup { font-size: 22px; }
  .brand small { color: var(--muted); font-weight: 600; }
  .nav { display: flex; gap: 4px; overflow-x: auto; scrollbar-width: none; margin-left: auto; }
  .nav::-webkit-scrollbar { display: none; }
  .nav a { padding: 7px 12px; border-radius: 999px; color: var(--muted); font-weight: 600; font-size: 14px; white-space: nowrap; }
  .nav a.on { background: var(--card-hi); color: var(--fg); }
  @media (max-width: 640px) {
    .topInner { height: auto; flex-wrap: wrap; padding: 10px 0 8px; gap: 6px; }
    .nav { margin-left: -6px; width: calc(100% + 12px); }
  }

  /* main.wrap, not main: .wrap's own padding would otherwise win and drop these. */
  main.wrap { padding-top: 26px; padding-bottom: 64px; min-height: 70vh; }
  h1 { font-size: clamp(26px, 5vw, 40px); line-height: 1.12; margin: 0 0 8px; letter-spacing: -.01em; }
  h2 { font-size: 21px; margin: 0; letter-spacing: -.005em; }
  .lead { color: var(--muted); max-width: 640px; margin: 0; }
  .section { margin-top: 38px; }
  .sectionHead { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin-bottom: 14px; }
  .more { color: var(--accent); font-weight: 600; font-size: 14px; white-space: nowrap; }
  .ownerEdit { border-top: 1px solid var(--line); padding: 8px 10px; font-size: 13px; }
  .ownerEdit summary { cursor: pointer; color: var(--accent); font-weight: 600; min-height: 28px; display: flex; align-items: center; }
  .ownerEdit form { display: grid; gap: 8px; margin-top: 6px; }
  .ownerEdit input { width: 100%; min-width: 0; min-height: 40px; padding: 8px 10px; border-radius: 10px;
                     border: 1px solid var(--line); background: var(--bg); color: var(--fg); font: inherit; }
  .ownerEdit .chips { margin-top: 0; gap: 6px; }
  .ownerEdit button { min-height: 36px; }
  .ownerEdit .error:empty { display: none; }
  .workTitle { margin: 10px 14px; overflow-wrap: anywhere; }
  .muted { color: var(--muted); }
  .chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }
  .chip { display: inline-flex; align-items: center; gap: 6px; padding: 6px 12px; border-radius: 999px;
          background: var(--card); border: 1px solid var(--line); font-size: 13px; font-weight: 600; }
  .chip b { font-size: 15px; }
  button.chip { border-color: var(--line); }
  button.chip.on, a.chip.on { background: var(--fg); color: var(--bg); }
  .subTabs { margin: 4px 0 14px; }
  .ratedControls { margin-top: 14px; align-items: center; }
  .profileSort { margin-top: 18px; align-items: center; }
  .shareBox { margin-top: 14px; }
  .sharePanel { margin-top: 10px; display: grid; gap: 8px; max-width: 560px; }
  .sharePanel .search { max-width: none; }
  .sharePanel .chips { margin-top: 0; }
  .shareMode #nav { display: none; }
  .shareMode .brand { cursor: default; }
  .shareMode .card .foot .sub { white-space: normal; }
  .contactRow { margin-top: 16px; }
  .contactRow .contact { color: var(--accent); max-width: 100%; overflow-wrap: anywhere; }
  .profile.clientProfile { flex-wrap: nowrap; }
  .clientScore { line-height: 1.35; }
  .clientTiles { grid-template-columns: repeat(4, 1fr); margin-top: 0; }
  @media (max-width: 720px) { .clientTiles { grid-template-columns: repeat(2, 1fr); } }
  .row .nums .score10 b { color: var(--gold); }
  .tag { display: inline-block; padding: 1px 8px; border-radius: 999px; background: var(--card-hi); color: var(--muted);
         font-size: 12px; font-weight: 600; }

  /* ------------------------------------------------------------------ avatars */
  .ava { position: relative; flex: none; border-radius: 50%; overflow: hidden; display: inline-flex;
         align-items: center; justify-content: center; font-weight: 700; color: #fff; }
  .ava img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .ava.s { width: 28px; height: 28px; font-size: 12px; }
  .ava.m { width: 44px; height: 44px; font-size: 17px; }
  .ava.l { width: 96px; height: 96px; font-size: 36px; box-shadow: 0 0 0 4px var(--bg), 0 0 0 6px var(--gold); }

  /* ------------------------------------------------------------------ hero winner */
  /* minmax(0, ...), as on the leaderboard: a bare 1fr column is as wide as the longest name
     on the podium, and on a phone that pushed the photo and the card off the screen. */
  .hero { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr); gap: 18px; margin-top: 22px; }
  @media (max-width: 760px) { .hero { grid-template-columns: minmax(0, 1fr); } }
  /* The winner's whole photo, never cropped: a miniature shot tall is as much the winner as
     one shot wide. It keeps its own proportions, up to a height a screen can hold, and the
     room left at its sides is a blurred copy of the same photo rather than a bare frame. */
  .heroPic { position: relative; border-radius: var(--radius); overflow: hidden; background: var(--card);
             box-shadow: var(--shadow); cursor: zoom-in; min-height: 220px;
             display: flex; align-items: center; justify-content: center; }
  .heroPic .blur { position: absolute; inset: -30px; background-size: cover; background-position: center;
                   filter: blur(28px) brightness(.5); }
  .heroPic img.main { position: relative; display: block; width: auto; height: auto;
                      max-width: 100%; max-height: min(78vh, 760px); }
  .heroPic .noPic { aspect-ratio: 4 / 3; }
  .heroPic .ribbon { position: absolute; left: 14px; top: 14px; background: var(--gold); color: #2a1e00;
                     padding: 5px 12px; border-radius: 999px; font-weight: 800; font-size: 13px; }
  .heroInfo { background: linear-gradient(160deg, rgba(242,193,78,.16), rgba(242,193,78,0) 55%), var(--card);
              border-radius: var(--radius); padding: 22px; display: flex; flex-direction: column; gap: 14px;
              border: 1px solid rgba(242,193,78,.22);
              /* As tall as what it says, not as the photo beside it: a tall photo used to
                 stretch it and leave the podium stranded at the bottom of an empty card. */
              align-self: start; overflow-wrap: anywhere; }
  .heroWho { display: flex; align-items: center; gap: 14px; }
  .heroWho > div { min-width: 0; }
  .heroWho .name { font-size: 22px; font-weight: 800; line-height: 1.2; }
  .heroMeta { color: var(--muted); font-size: 14px; }
  .podiumMini { display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; }
  .pmRow { display: flex; align-items: center; gap: 10px; padding: 8px; border-radius: 12px; background: rgba(255,255,255,.04); }
  .pmRow img.th { width: 44px; height: 44px; border-radius: 9px; object-fit: cover; background: var(--card-hi); }
  .pmRow .who { flex: 1; min-width: 0; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .pmRow .v { color: var(--muted); font-size: 13px; white-space: nowrap; }

  /* ------------------------------------------------------------------ cards */
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(168px, 1fr)); gap: 14px; }
  @media (max-width: 420px) { .grid { grid-template-columns: repeat(2, 1fr); gap: 10px; } }
  .card { position: relative; background: var(--card); border-radius: var(--radius); overflow: hidden;
          border: 1px solid var(--line); transition: transform .15s, border-color .15s; display: flex; flex-direction: column; }
  .card:hover { transform: translateY(-2px); border-color: rgba(255,255,255,.18); }
  .card .pic { position: relative; aspect-ratio: 1; background: var(--card-hi); cursor: zoom-in; }
  .card .pic img { width: 100%; height: 100%; object-fit: cover; }
  .card .noPic { width: 100%; height: 100%; display: flex; align-items: center; justify-content: center;
                 color: var(--muted); font-size: 12px; text-align: center; padding: 10px; }
  .place { position: absolute; left: 8px; top: 8px; min-width: 30px; height: 30px; padding: 0 8px; border-radius: 999px;
           display: inline-flex; align-items: center; justify-content: center; font-weight: 800; font-size: 14px;
           background: rgba(0,0,0,.62); color: #fff; }
  .place.p1 { background: var(--gold); color: #2a1e00; }
  .place.p2 { background: var(--silver); color: #1d242c; }
  .place.p3 { background: var(--bronze); color: #2b1608; }
  .votes { padding: 10px 12px 8px; min-width: 0; }
  /* One line in a two-column phone grid: the medal and «9.57». */
  .votes .ratingMain { display: flex; align-items: baseline; flex-wrap: nowrap; gap: 6px; color: var(--fg);
                       font-size: 26px; line-height: 1.15; white-space: nowrap; }
  .votes .ratingMain b { font-weight: 800; }
  .votes .ratingMain .ratingMedal { font-size: 24px; line-height: 1; }
  .votes .ratingMain .ratingScale { font-size: 15px; font-weight: 600; color: var(--muted); }
  @media (max-width: 360px) {   /* a 320px phone's card: the medal and «8.64» still on one line */
    .votes .ratingMain { font-size: 21px; gap: 4px; }
    .votes .ratingMain .ratingMedal { font-size: 19px; }
    .votes .ratingMain .ratingScale { font-size: 13px; }
  }
  /* A contest card's vote count, on its photo: in the flow it ran over the author line. */
  .card .pic .votesBadge { position: absolute; right: 8px; bottom: 8px; padding: 2px 8px; border-radius: 999px;
                           background: rgba(0,0,0,.62); color: #fff; font-size: 12px; font-weight: 700; }
  .votes .ratingCount { margin-top: 3px; color: var(--muted); font-size: 12px; line-height: 1.35; }
  .votes .ratingStatus { color: var(--muted); font-size: 13px; line-height: 1.35; overflow-wrap: anywhere; }
  .card .foot { display: flex; align-items: center; gap: 8px; padding: 10px; min-width: 0; }
  .card .foot .txt { min-width: 0; flex: 1; }
  .card .foot .n { font-weight: 700; font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .card .foot .sub { color: var(--muted); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .card.win { border-color: rgba(242,193,78,.45); }

  /* ------------------------------------------------------------------ mosaic */
  /* An artist's portfolio: two columns of whole works -- no frame, no crop. mosaic()
     puts each tile in the shorter column; a tile keeps its photo's proportions (w, h)
     before the photo arrives, so nothing jumps while the page loads. */
  .mosaic { display: flex; align-items: flex-start; gap: 10px; margin-top: 14px; }
  .mosaic .mcol { flex: 1 1 0; min-width: 0; display: flex; flex-direction: column; gap: 10px; }
  @media (max-width: 420px) { .mosaic, .mosaic .mcol { gap: 6px; } }
  .mtile { margin: 0; }
  .mpic { position: relative; border-radius: 10px; overflow: hidden; background: var(--card-hi); cursor: zoom-in; }
  .mpic img { display: block; width: 100%; height: auto; transition: transform .35s ease; }
  @media (hover: hover) { .mpic:hover img { transform: scale(1.025); } }
  .mpic .noPic { aspect-ratio: 1; display: flex; align-items: center; justify-content: center;
                 color: var(--muted); font-size: 12px; text-align: center; padding: 10px; }
  .mpic .reacts { top: 8px; bottom: auto; }
  /* The tile's bottom edge: title, a contest medal, then the score and the votes. */
  .mcap { position: absolute; left: 0; right: 0; bottom: 0; display: flex; flex-direction: column; gap: 1px;
          padding: 22px 10px 8px; background: linear-gradient(transparent, rgba(0,0,0,.72)); color: #fff;
          pointer-events: none; text-shadow: 0 1px 2px rgba(0,0,0,.55); }
  .mcap > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; line-height: 1.3; }
  .mcap .mt { font-size: 13px; font-weight: 700; }
  .mcap .mw { font-size: 12px; font-weight: 700; color: #ffd66b; }
  .mcap .ms { font-size: 12px; font-weight: 600; color: rgba(255,255,255,.88); }
  .mcap .ms b { font-size: 16px; font-weight: 800; color: #fff; }
  .mcap .ms b .banana { font-size: 1.15em; }
  @media (max-width: 360px) { .mcap { padding: 18px 8px 6px; } .mcap .ms b { font-size: 15px; } }

  /* For now (BANANAS) the medals are bananas: the one 🍌, tinted gold, silver or bronze. */
  .banana { display: inline-block; line-height: 1; font-style: normal; }
  .banana.b1 { filter: saturate(1.5) drop-shadow(0 0 2px rgba(255,196,0,.75)); }
  .banana.b2 { filter: grayscale(1) brightness(1.15) contrast(1.1); }
  .banana.b3 { filter: sepia(1) saturate(5) hue-rotate(-40deg) brightness(.62) contrast(1.3); }

  /* ------------------------------------------------------------------ leaderboard */
  /* minmax(0, 1fr): a grid column is otherwise as wide as its longest name, and on a
     narrow phone that pushed the medal columns off the screen. */
  .board { display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; }
  .row { display: flex; align-items: center; gap: 12px; padding: 10px 12px; background: var(--card);
         border-radius: 14px; border: 1px solid var(--line); }
  .row:hover { border-color: rgba(255,255,255,.18); }
  .row .rk { width: 26px; text-align: center; font-weight: 800; color: var(--muted); }
  .row .rk.r1 { color: var(--gold); } .row .rk.r2 { color: var(--silver); } .row .rk.r3 { color: var(--bronze); }
  .row .who { flex: 1; min-width: 0; }
  .row .who .n { font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .row .who .b { font-size: 13px; color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .row .nums { display: flex; gap: 14px; text-align: center; font-size: 12px; color: var(--muted); }
  .row .nums b { display: block; color: var(--fg); font-size: 16px; }
  .row .nums .medal { min-width: 26px; }
  .row .nums .medal.none { opacity: .35; }
  .row .nums .pts { min-width: 34px; }
  .row .nums .pts b { color: var(--gold); }
  /* The points column took the name's room on a 360px phone; tighter spacing gives it back. */
  @media (max-width: 420px) {
    .row { gap: 8px; padding: 10px; }
    .row .rk { width: 20px; }
    .row .ava.m { width: 36px; height: 36px; font-size: 15px; }
    .row .nums { gap: 8px; }
  }
  .hint { color: var(--muted); font-size: 13px; margin: 10px 0 0; max-width: 640px; }
  @media (max-width: 520px) { .row .nums .opt { display: none; } }
  .row img.cov { width: 48px; height: 48px; border-radius: 10px; object-fit: cover; background: var(--card-hi); }
  @media (max-width: 420px) { .row img.cov { display: none; } }

  /* ------------------------------------------------------------------ chronology */
  .timeline { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; }
  .contest { background: var(--card); border-radius: var(--radius); border: 1px solid var(--line); padding: 16px; }
  .contest:hover { border-color: rgba(255,255,255,.18); }
  .cHead { display: flex; align-items: flex-start; gap: 12px; }
  .cHead .em { font-size: 28px; line-height: 1; }
  .cHead .t { font-weight: 800; font-size: 17px; }
  .cHead .m { color: var(--muted); font-size: 13px; }
  /* The whole header is the link; on a phone the words only crowd the title. */
  @media (max-width: 520px) { .cHead .more { display: none; } }
  .pod { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-top: 14px; }
  .pod .slot { position: relative; border-radius: 12px; overflow: hidden; background: var(--card-hi); aspect-ratio: 1; }
  .pod .slot img { width: 100%; height: 100%; object-fit: cover; }
  .pod .slot .cap { position: absolute; left: 0; right: 0; bottom: 0; padding: 18px 8px 7px; font-size: 12px; font-weight: 700;
                    background: linear-gradient(transparent, rgba(0,0,0,.78)); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .monthHead { color: var(--muted); font-size: 13px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; margin: 22px 0 -2px; }

  /* ------------------------------------------------------------------ profile */
  .profile { display: flex; align-items: center; gap: 20px; flex-wrap: wrap; margin-top: 8px; }
  .profile > div { min-width: 0; overflow-wrap: anywhere; }
  .profile .n { font-size: clamp(24px, 4.5vw, 34px); font-weight: 800; line-height: 1.15; }
  .profile .u { color: var(--accent); font-weight: 600; }
  .tiles { display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px; margin-top: 22px; }
  @media (max-width: 720px) { .tiles { grid-template-columns: repeat(3, 1fr); } }
  @media (max-width: 420px) { .tiles { grid-template-columns: repeat(2, 1fr); } }
  .tile { background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 12px 14px; }
  .tile b { display: block; font-size: 24px; line-height: 1.2; }
  .tile span { color: var(--muted); font-size: 13px; }
  .score { background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 6px 14px; max-width: 520px; }
  .score .line { display: flex; justify-content: space-between; gap: 12px; padding: 8px 0; border-bottom: 1px solid var(--line); }
  .score .line:last-child { border-bottom: 0; }
  .score .line .each { color: var(--muted); font-size: 13px; }
  .score .line.total b { color: var(--gold); }
  .badges { display: flex; flex-wrap: wrap; gap: 8px; }
  .badge { display: inline-flex; align-items: center; gap: 8px; padding: 8px 14px 8px 10px; border-radius: 999px;
           background: var(--gold-soft); border: 1px solid rgba(242,193,78,.35); font-weight: 700; font-size: 14px; }
  .badge .e { font-size: 20px; line-height: 1; }
  .badge .x { color: var(--gold); }

  /* ------------------------------------------------------------------ themes */
  .explain { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; margin-top: 16px; }
  .step { background: var(--card); border: 1px solid var(--line); border-radius: var(--radius); padding: 16px; }
  .step .e { font-size: 26px; }
  .step h3 { margin: 6px 0 4px; font-size: 16px; }
  .step p { margin: 0; color: var(--muted); font-size: 14px; }
  .quote { margin-top: 16px; padding: 16px 18px; border-left: 3px solid var(--gold); background: var(--card); border-radius: 0 14px 14px 0; }
  .slogan { margin-top: 18px; font-weight: 800; font-size: 18px; line-height: 1.4; }

  .empty { text-align: center; padding: 48px 16px; color: var(--muted); background: var(--card); border-radius: var(--radius);
           border: 1px dashed rgba(255,255,255,.14); }
  .empty .e { font-size: 40px; }
  .search { width: 100%; max-width: 360px; padding: 10px 14px; border-radius: 12px; border: 1px solid var(--line);
            background: var(--card); color: var(--fg); font: inherit; }
  .search:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
  .error { color: #ff8a80; }
  .openInTelegram { display: inline-flex; width: auto; align-items: center; justify-content: center; padding: 12px 22px; margin-top: 6px; color: #fff; }
  .skeleton { height: 220px; border-radius: var(--radius); background: linear-gradient(90deg, var(--card), var(--card-hi), var(--card));
              background-size: 200% 100%; animation: sk 1.2s infinite; }
  @keyframes sk { to { background-position: -200% 0; } }
  footer { border-top: 1px solid var(--line); padding: 22px 0 40px; color: var(--muted); font-size: 13px; }
  footer a { color: var(--accent); }

  /* ------------------------------------------------------------------ lightbox */
  .lb { position: fixed; inset: 0; z-index: 50; background: #05080c; display: flex; flex-direction: column; }
  .lbTop { display: flex; align-items: center; gap: 10px; padding: 10px 12px; padding-top: max(10px, env(safe-area-inset-top)); }
  .lbTop .count { color: var(--muted); font-size: 13px; margin-left: auto; min-width: 0;
                  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  /* «Пост ↗» and an administrator's «🗑» up here: down below they squeezed the caption. */
  .lbActions { display: flex; gap: 8px; flex: none; }
  .lbActions:empty { display: none; }
  .lbBtn { width: 42px; height: 42px; border-radius: 50%; border: none; background: rgba(255,255,255,.1); font-size: 20px;
           display: inline-flex; align-items: center; justify-content: center; }
  /* pan-x: the strip swipes sideways and the page never pinch-zooms -- the viewer's own
     zoom (see "zoom" in the script) handles pinches, as Android's WebView would not. */
  .lbStrip { flex: 1; min-height: 0; display: flex; overflow-x: auto; scroll-snap-type: x mandatory; scrollbar-width: none;
             touch-action: pan-x; }
  .lbStrip.zoomed, .lbStrip.pinching { overflow: hidden; touch-action: none; }
  .lbStrip::-webkit-scrollbar { display: none; }
  .lbStrip .ph { flex: none; width: 100%; height: 100%; scroll-snap-align: center; display: flex; align-items: center; justify-content: center; padding: 0 8px; }
  .lbStrip .ph img { max-width: 100%; max-height: 100%; object-fit: contain; border-radius: 6px;
                     transform-origin: 0 0; user-select: none; -webkit-user-select: none; -webkit-user-drag: none; }
  .lbStrip .ph img.zooming { transition: transform .2s ease; }
  .lbStrip.zoomed .ph img { cursor: grab; }
  .lbNav { position: absolute; top: 50%; transform: translateY(-50%); }
  .lbNav.prev { left: 10px; } .lbNav.next { right: 10px; }
  @media (hover: none) { .lbNav { display: none; } }
  .lbInfo { padding: 12px 16px; padding-bottom: max(14px, env(safe-area-inset-bottom)); display: flex; gap: 12px; align-items: center;
            border-top: 1px solid var(--line); background: rgba(18,26,35,.9); }
  .lbInfo .txt { flex: 1; min-width: 0; }
  .lbInfo .n { font-weight: 700; }
  .lbInfo .sub { color: var(--muted); font-size: 13px; }
  .lbInfo .cap { font-size: 13px; margin-top: 4px; max-height: 3.2em; overflow: auto; }
  .lb .go { flex: none; padding: 8px 12px; border-radius: 10px; background: var(--card-hi); font-size: 13px; font-weight: 700; }
  .lb button.go { border: 0; }
  .lb .adminDelete { background: rgba(255,138,128,.16); color: #ff8a80; }
  /* Three rows under the photo: reactions, who and what, and the comment field. */
  .lbInfo { flex-direction: column; align-items: stretch; gap: 10px; }
  .lbWho { display: flex; align-items: center; gap: 12px; min-width: 0; }
  .lbWho .txt { flex: 1; min-width: 0; }
  .lbTalkRow { display: flex; gap: 8px; align-items: flex-end; }
  .lbTalkRow textarea { flex: 1; min-width: 0; min-height: 40px; max-height: 120px; resize: none; padding: 9px 12px;
                        border-radius: 12px; border: 1px solid var(--line); background: var(--bg); color: var(--fg);
                        font: inherit; font-size: 16px; }
  .lbTalkRow textarea:focus { outline: 2px solid var(--accent); outline-offset: 0; }
  .lbSend { flex: none; width: 44px; height: 40px; border: 0; border-radius: 12px; background: var(--accent); color: #fff; font-size: 18px; }
  .lbSend:disabled { opacity: .5; }
  .lbTalkMeta { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 4px; }
  .lbTalkMeta .anonToggle { flex: none; min-height: 28px; font-size: 13px; }
  .lbTalkMeta .talkLink { margin-left: auto; color: var(--accent); text-decoration: none; font-size: 13px; font-weight: 600; }
  .lbTalk .error { margin: 6px 0 0; font-size: 13px; }
  .lbTalk .error:empty { display: none; }

  /* ------------------------------------------------------------------ reactions */
  .lbReacts { flex-basis: 100%; display: flex; flex-wrap: wrap; gap: 6px; }
  .react { display: inline-flex; align-items: center; gap: 5px; min-height: 32px; padding: 3px 11px; border-radius: 999px;
           border: 1px solid var(--line); background: var(--card-hi); color: var(--fg); font-size: 14px; font-weight: 700; }
  .react .e { font-size: 17px; line-height: 1; }
  .react.mine { background: var(--accent); border-color: var(--accent); color: #fff; }
  .react.add { color: var(--muted); font-weight: 600; }
  .react:disabled { opacity: .6; }
  .lbReacts .error { flex-basis: 100%; margin: 0; font-size: 13px; }
  .reactGrid { display: grid; grid-template-columns: repeat(auto-fill, minmax(46px, 1fr)); gap: 4px; overflow: auto;
               padding: 4px 12px max(14px, env(safe-area-inset-bottom)); }
  .reactGrid button { height: 46px; border: 0; border-radius: 12px; background: none; font-size: 27px; line-height: 1; }
  .reactGrid button:hover, .reactGrid button.mine { background: var(--card-hi); }
  .reacts { position: absolute; left: 8px; bottom: 8px; padding: 2px 8px; border-radius: 999px; background: rgba(0,0,0,.62);
            color: #fff; font-size: 12px; font-weight: 700; pointer-events: none; }

  /* ------------------------------------------------------------------ comments */
  .lbSheet { position: fixed; left: 50%; bottom: 0; transform: translateX(-50%); width: min(100%, 640px);
             max-height: min(64%, 640px); z-index: 60; display: flex; flex-direction: column; background: var(--surface);
             border: 1px solid var(--line); border-bottom: 0; border-radius: 18px 18px 0 0; box-shadow: 0 -10px 30px rgba(0,0,0,.45); }
  .sheetHead { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 12px 6px 16px; }
  .sheetHead .lbBtn { width: 36px; height: 36px; font-size: 16px; }
  .sheetList { flex: 1; min-height: 72px; overflow: auto; padding: 0 16px 6px; overscroll-behavior: contain; }
  .sheetList > .muted { margin: 10px 0; }
  .comment { display: flex; gap: 10px; padding: 9px 0; border-bottom: 1px solid var(--line); }
  .comment:last-child { border-bottom: 0; }
  .comment .body { flex: 1; min-width: 0; }
  .comment .meta { display: flex; align-items: baseline; flex-wrap: wrap; gap: 2px 8px; font-size: 13px; color: var(--muted); }
  .comment .meta .n { font-weight: 700; color: var(--fg); }
  .comment .text { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14px; margin-top: 1px; }
  .ava.anon { background: #3a4654; }
  .linkBtn { border: 0; background: none; padding: 0; color: var(--muted); font-size: 12px; text-decoration: underline; }
  .sheetForm { border-top: 1px solid var(--line); padding: 10px 12px max(12px, env(safe-area-inset-bottom)); display: grid; gap: 8px; }
  .sheetForm > .muted { margin: 0; font-size: 14px; }
  .sheetForm textarea { width: 100%; min-height: 44px; max-height: 140px; resize: none; padding: 10px 12px; border-radius: 12px;
                        border: 1px solid var(--line); background: var(--bg); color: var(--fg); font: inherit;
                        font-size: 16px; /* below 16px an iPhone zooms the page on focus */ }
  .sheetForm textarea:focus { outline: 2px solid var(--accent); outline-offset: 0; }
  .sheetRow { display: flex; align-items: center; gap: 12px; }
  .anonToggle { flex: 1; display: flex; align-items: center; gap: 8px; color: var(--muted); font-size: 14px; min-height: 40px; }
  .anonToggle input { width: 18px; height: 18px; margin: 0; accent-color: var(--accent); }
  .sheetSend { width: auto; min-height: 40px; padding: 8px 18px; }
  .sheetForm .error:empty { display: none; }
  .sheetForm .error { margin: 0; font-size: 14px; }
  .inbox { display: grid; gap: 10px; margin-top: 18px; max-width: 760px; }
  .inboxItem { display: flex; gap: 12px; padding: 10px; background: var(--card); border: 1px solid var(--line); border-radius: 14px; }
  .inboxItem.fresh { border-color: rgba(51,144,236,.6); }
  .inboxThumb { flex: none; width: 72px; height: 72px; padding: 0; border: 0; border-radius: 10px; overflow: hidden;
                background: var(--card-hi); cursor: zoom-in; }
  .inboxThumb img { width: 100%; height: 100%; object-fit: cover; }
  .inboxThumb .noPic { height: 100%; display: flex; align-items: center; justify-content: center; font-size: 10px; color: var(--muted); }
  .inboxBody { flex: 1; min-width: 0; }
  .inboxWork { display: block; max-width: 100%; padding: 0; border: 0; background: none; color: var(--accent); font-weight: 600;
               font-size: 13px; text-align: left; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .inboxBody .meta { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 8px; font-size: 13px; color: var(--muted); margin-top: 2px; }
  .inboxBody .meta b { color: var(--fg); }
  .inboxBody .text { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14px; margin-top: 2px;
                     display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
  .tag.fresh { background: var(--accent); color: #fff; }
  .talk { position: absolute; right: 8px; top: 8px; border: 0; padding: 3px 9px; border-radius: 999px;
          background: rgba(0,0,0,.62); color: #fff; font-size: 12px; font-weight: 700; }
  .ratingPanel {background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px}
  .reviewHead {display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px}
  .reviewHead h1 {margin:0}
  .reviewHead .chip {margin:0}
  /* overflow-anchor: none -- the browser must not scroll the page to keep something in view
     while the next work's photos load: that is how a work opened halfway down. */
  .reviewHolder {scroll-margin-top:8px;overflow-anchor:none}
  .reviewWork {max-width:860px;margin:12px auto 0;min-width:0;padding:12px}
  .reviewIdentity {display:flex;align-items:center;gap:10px;margin-bottom:10px;min-width:0}
  .reviewAuthorDetails {flex:1;min-width:0;display:flex;flex-direction:column;line-height:1.25}
  .reviewAuthorDetails > * {overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .reviewAuthorDetails .muted {font-size:13px}
  .reviewPost {flex:none;font-size:13px}
  .reviewWork .workTitle {margin:0 0 8px;font-size:16px}
  .reviewPhotoBox {position:relative}
  .photoCount {position:absolute;right:8px;top:8px;padding:2px 8px;border-radius:999px;background:rgba(0,0,0,.6);
               font-size:12px;font-weight:700;pointer-events:none}
  /* A fixed height: the card is as tall before its photos load as after, so nothing moves. */
  .reviewPhotos {display:flex;width:100%;height:min(58vh,640px);overflow:auto;scroll-snap-type:x mandatory;border-radius:12px;background:var(--bg);scrollbar-width:none}
  .reviewPhotos::-webkit-scrollbar {display:none}
  .reviewPhotos img {width:100%;height:100%;flex:0 0 100%;object-fit:contain;scroll-snap-align:start;cursor:zoom-in}
  .ratingCaption {white-space:pre-wrap;overflow-wrap:anywhere;color:var(--muted);margin:8px 0 0;font-size:14px}
  .ratingCaption.clamp {display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;cursor:pointer}
  /* Pinned to the bottom of the screen while the work above it scrolls. */
  .reviewRating {position:sticky;bottom:0;z-index:5;margin:10px -12px -12px;padding:8px 12px calc(10px + env(safe-area-inset-bottom));
                 background:rgba(30,42,55,.96);border-top:1px solid var(--line);border-radius:0 0 16px 16px;
                 backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px)}
  .reviewRating > p {margin:0 0 8px}
  .reviewCriteria {margin:4px 0 0;font-size:13px}
  .ratingChoices {display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;margin:0 0 8px}
  .ratingChoices button {min-height:52px;border-radius:12px;background:var(--bg);border:2px solid transparent;padding:4px 2px;
                         display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1px;font-size:12px;line-height:1.2}
  .ratingChoices button .e {font-size:20px;line-height:1}
  .ratingChoices button[aria-pressed=true] {border-color:var(--gold);background:var(--gold-soft)}
  .confirmRating {width:100%;min-height:46px;padding:10px;border:0;border-radius:12px;background:var(--accent);font-weight:700}
  .confirmRating:disabled {opacity:.4;cursor:default}
  .reviewRating .error:empty {display:none}
  .reviewTalk {margin-top:12px;border-top:1px solid var(--line);padding-top:10px}
  .reviewTalk h3 {margin:0 0 2px;font-size:15px}
  .reviewTalk .sheetForm {padding:10px 0 0;border-top:0}
  .reviewTalk .error:empty {display:none}
  .reviewTalkList > .muted {margin:4px 0;font-size:14px}
  .moreComments {margin:6px 0 2px}
  .reviewNoteRow {display:flex;align-items:flex-start;gap:8px;margin:0 0 8px}
  .reviewNote {flex:1;min-width:0;min-height:40px;max-height:110px;resize:none;padding:9px 11px;border-radius:12px;
               border:1px solid var(--line);background:var(--bg);color:var(--fg);font:inherit;font-size:16px}
  .reviewNote:focus {outline:2px solid var(--accent);outline-offset:0}
  .reviewAnon {flex:none;min-height:40px;font-size:13px}
  .confirmRow {display:grid;grid-template-columns:auto minmax(0,1fr);gap:8px}
  .confirmRow .confirmRating {padding:10px;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  /* A 320px screen cannot hold both labels side by side: one above the other there. */
  @media(max-width:359px) {.confirmRow {grid-template-columns:minmax(0,1fr)}}
  .confirmStay {background:var(--card-hi);border:1px solid rgba(255,255,255,.12)}
  .reviewReacts {margin-top:10px}
  .reviewReacts .lbReacts {gap:6px}
  .reviewVerdict {font-weight:700;margin:0 0 8px}
  .joinLink {display:block;text-align:center;margin-bottom:8px;color:#fff}
  .reviewRating .sheetForm {padding:0 0 8px;border-top:0}
  @media(max-width:640px) {.reviewPhotos {height:46vh}}
</style>
</head>
<body>
<header class="top">
  <div class="wrap topInner">
    <a class="brand" href="#/hall"><span class="cup">🏆</span> Доска почёта <small>__BRAND__</small></a>
    <nav class="nav" id="nav">
      <a href="#/profile" data-r="profile">Мой профиль</a>
      <a href="#/talk" data-r="talk">Комментарии</a>
      <a href="#/hall" data-r="hall">Зал славы</a>
      <a href="#/contests" data-r="contests">Хронология</a>
      <a href="#/artists" data-r="artists">Художники</a>
      <a href="#/rated" data-r="rated">Оценки работ</a>
      <a href="#/curator" data-r="curator">Оценить работы</a>
      <a href="#/themes" data-r="themes">Тематические конкурсы</a>
    </nav>
  </div>
</header>
<main class="wrap" id="app"><div class="skeleton"></div></main>
<footer class="wrap" id="footer">Доска почёта __BRAND__ — все итоги, работы и победители конкурсов чата.</footer>

<div class="lb" id="lb" hidden>
  <div class="lbTop">
    <button class="lbBtn" id="lbClose" aria-label="Закрыть">✕</button>
    <span class="count" id="lbCount"></span>
    <span class="lbActions" id="lbActions"></span>
  </div>
  <div class="lbStrip" id="lbStrip"></div>
  <button class="lbBtn lbNav prev" id="lbPrev" aria-label="Предыдущее фото">‹</button>
  <button class="lbBtn lbNav next" id="lbNext" aria-label="Следующее фото">›</button>
  <div class="lbInfo" id="lbInfo"></div>
</div>
<div class="lbSheet" id="lbSheet" hidden></div>

<script>
"use strict";
const PREFIX = "__PREFIX__";
const BRAND = "__BRAND__";
const BOT = "__BOT__";
// A client's portfolio page (/p/<token>): this artist's works, medals and ratings, and no
// way anywhere else -- no menu, no links. Empty on every other page.
const SHARE = "__SHARE__";
const REACTIONS = __REACTIONS__;   // Telegram's set, 🍌 first (work_reactions.REACTIONS)
const app = document.getElementById("app");
const responses = new Map();      // url -> parsed JSON: back and forth costs nothing
const scrolls = new Map();        // route -> scrollY, restored when the route is shown again
// ------------------------------------------------------------------- launch
// Telegram hands a Mini App its signed launch data in the URL's #fragment ("#tgWebAppData=..."
// or "#/profile?tgWebAppData=..."). Read here, at once, and kept for this tab: waiting for
// telegram.org's script instead left the private screens loading forever wherever that
// script is slow or blocked, and a fragment changed before it ran lost the data for good.
const LAUNCH_DATA = (() => {
  const hash = location.hash.replace(/^#/, "");
  let data = "";
  for (const source of [hash.slice(hash.indexOf("?") + 1), location.search.slice(1)]) {
    data = data || new URLSearchParams(source).get("tgWebAppData") || "";
  }
  try {
    if (data) sessionStorage.setItem("hall_init_data", data);
    else data = sessionStorage.getItem("hall_init_data") || "";
  } catch (e) { /* storage blocked: this load's fragment is all there is */ }
  return data;
})();
function initData() {
  const webApp = window.Telegram && window.Telegram.WebApp;
  return (webApp && webApp.initData) || LAUNCH_DATA;
}
// Opened from the bot: the hall opens on the reader's own profile. A browser has nobody
// signed in, so it opens on the hall itself.
const IN_TELEGRAM = !!initData();
const NEEDS_TELEGRAM = "Откройте доску почёта через кнопку в Telegram-боте.";
// Telegram's script defines WebApp in any browser; only inside Telegram is the platform known.
const tg = () => {
  const webApp = window.Telegram && window.Telegram.WebApp;
  return webApp && webApp.platform && webApp.platform !== "unknown" ? webApp : null;
};

// ------------------------------------------------------------------- helpers
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

function plural(n, one, few, many) {
  const t2 = Math.abs(n) % 100, t1 = Math.abs(n) % 10;
  if (t2 >= 11 && t2 <= 14) return `${n} ${many}`;
  if (t1 === 1) return `${n} ${one}`;
  if (t1 >= 2 && t1 <= 4) return `${n} ${few}`;
  return `${n} ${many}`;
}
const votesLabel = (n) => plural(n, "голос", "голоса", "голосов");
const pointsLabel = (n) => plural(n, "очко", "очка", "очков");
const worksLabel = (n) => plural(n, "работа", "работы", "работ");

const MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
                "сентябрь", "октябрь", "ноябрь", "декабрь"];
const MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
                    "сентября", "октября", "ноября", "декабря"];
function parseDate(iso) { const d = iso ? new Date(iso) : null; return d && !isNaN(d) ? d : null; }
function dayLabel(iso) {
  const d = parseDate(iso);
  return d ? `${d.getDate()} ${MONTHS_GEN[d.getMonth()]} ${d.getFullYear()}` : "";
}
function weekLabel(week) {
  const m = /^(\d{4})-W(\d{2})$/.exec(week || "");
  return m ? `${+m[2]}-я неделя ${m[1]}` : "";
}

const HUES = [210, 340, 28, 160, 265, 190, 8, 120];
function avatar(author, size) {
  const name = (author && author.name) || "?";
  const letter = (Array.from(name.trim())[0] || "?").toUpperCase();
  let hash = 0;
  for (const ch of name) hash = (hash * 31 + ch.codePointAt(0)) >>> 0;
  const el = h("span", {class: `ava ${size}`, style: `background: hsl(${HUES[hash % HUES.length]} 45% 42%)`}, letter);
  if (author && author.avatar) {
    const img = h("img", {src: author.avatar, alt: "", loading: "lazy"});
    img.addEventListener("error", () => img.remove());
    el.append(img);
  }
  return el;
}

function picture(url, alt) {
  return url ? h("img", {src: url, alt: alt || "", loading: "lazy"}) : h("div", {class: "noPic"}, "фото не сохранилось");
}
// For now the medals are bananas -- golden, silver and bronze (.banana): false brings
// the medal emoji back. Every medal on the site is drawn by medal() and named by MEDAL_NAMES.
const BANANAS = true;
const MEDAL_EMOJI = {1: "🥇", 2: "🥈", 3: "🥉"};
const MEDAL_NAMES = BANANAS ? {1: "Золотой банан", 2: "Серебряный банан", 3: "Бронзовый банан"}
  : {1: "Золото", 2: "Серебро", 3: "Бронза"};
// An element, not text: a medal goes in as a child, never inside a template string.
function medal(place) {
  if (!MEDAL_EMOJI[place]) return "";
  return BANANAS ? h("span", {class: `banana b${place}`, role: "img", "aria-label": MEDAL_NAMES[place]}, "🍌")
    : MEDAL_EMOJI[place];
}

async function load(path) {
  const url = PREFIX + "/api" + path;
  if (responses.has(url)) return responses.get(url);
  const response = await fetch(url, {cache:'no-store'});
  if (!response.ok) throw new Error(response.status === 404 ? "Такой страницы нет." : "Не получилось загрузить.");
  const data = await response.json();
  responses.set(url, data);
  return data;
}

function section(title, moreHref, moreText, ...body) {
  return h("section", {class: "section"},
    h("div", {class: "sectionHead"}, h("h2", {}, title), moreHref ? h("a", {class: "more", href: moreHref}, moreText) : null),
    ...body);
}

// A private tab opened as a bare website (a plain link, Telegram's in-app browser): there
// is nobody signed in, so instead of an error, the one tap that opens it in Telegram.
function telegramOnly(what = "Эта вкладка открывается в Telegram.") {
  return h("div", {class: "empty"}, h("div", {class: "e"}, "📲"),
    h("p", {}, `${what} Сейчас доска открыта как обычный сайт — Telegram не сообщает ему, кто вы.`),
    BOT ? h("a", {class: "confirmRating openInTelegram", href: `https://t.me/${BOT}?start=hall`}, "Открыть в Telegram") : null);
}

function emptyState(text) {
  return h("div", {class: "empty"}, h("div", {class: "e"}, "🖼"), h("p", {}, text));
}

// ------------------------------------------------------------------- pieces
function workCard(work, sub, list, index) {
  if (work.curator_work) return paintedCard(work, list, index);
  const placeClass = work.medal ? `place p${work.medal}` : "place";
  return h("div", {class: "card" + (work.winner ? " win" : "")},
    h("div", {class: "pic", onclick: () => openLightbox(list, index)},
      picture(work.thumb, work.author.name),
      h("span", {class: placeClass}, work.medal ? [medal(work.medal), ` ${work.place}`] : `#${work.place}`),
      h("span", {class: "votesBadge"}, votesLabel(work.votes)),
      talkBadge(list, index), reactBadge(work)),
    SHARE ? h("div", {class: "foot"}, h("div", {class: "txt"}, sub ? h("div", {class: "sub"}, sub) : null))
      : h("a", {class: "foot", href: `#/artist/${work.author.key}`},
          avatar(work.author, "s"),
          h("div", {class: "txt"}, h("div", {class: "n"}, work.author.name), sub ? h("div", {class: "sub"}, sub) : null)));
}

function badgePills(badges) {
  if (!badges || !badges.length) return null;
  return h("div", {class: "badges"}, badges.map((b) =>
    h("span", {class: "badge", title: b.weekly ? "Победы в итогах недели"
                                     : b.kind === "monthly" ? "Лучшая работа месяца" : "Победа в тематическом конкурсе"},
      h("span", {class: "e"}, b.badge), b.title, b.count > 1 ? h("span", {class: "x"}, `×${b.count}`) : null)));
}

function badgeLine(badges) {
  return (badges || []).map((b) => b.badge + (b.count > 1 ? `×${b.count}` : "")).join(" ");
}

// One column of the medal table; a medal not won is dimmed rather than left out, so the
// columns line up down the leaderboard.
function medalCount(emoji, count, title) {
  return h("div", {class: count ? "medal" : "medal none", title: `${title}: ${count}`},
    h("b", {}, count), emoji);
}

// How the leaderboard is counted, from the server's own numbers (hall_web.scoring_rules).
function scoringHint(rules) {
  if (!rules) return null;
  const [g, s, b] = rules.medal, [mg, ms, mb] = rules.monthly;
  return h("p", {class: "hint"},
    "Очки: ", medal(1), ` ${g} · `, medal(2), ` ${s} · `, medal(3), ` ${b}, в «Работе месяца» — ${mg} · ${ms} · ${mb}; `
    + `+${rules.participation} за каждый конкурс, в котором художник участвовал. `
    + "При равенстве очков выше тот, у кого больше золота, потом серебра, бронзы, голосов.");
}

// An artist's points, line by line: each kind of medal, then taking part, then the total.
function scoreBreakdown(score) {
  const line = (label, each, points) => h("div", {class: "line"},
    h("span", {}, label, each ? h("span", {class: "each"}, ` · по ${each}`) : null), h("b", {}, `+${points}`));
  return h("div", {class: "score"},
    score.medals.map((m) => line([medal(m.medal), ` ${MEDAL_NAMES[m.medal]}${m.monthly ? " месяца" : ""} × ${m.count}`], m.each, m.points)),
    score.contests ? line(`🎨 Участие в ${plural(score.contests, "конкурсе", "конкурсах", "конкурсах")}`, null, score.participation) : null,
    h("div", {class: "line total"}, h("span", {}, "Итого"), h("b", {}, pointsLabel(score.points))));
}

function artistRow(artist) {
  const rk = artist.rank <= 3 ? `rk r${artist.rank}` : "rk";
  return h("a", {class: "row", href: `#/artist/${artist.key}`},
    h("span", {class: rk}, artist.rank),
    avatar(artist, "m"),
    h("div", {class: "who"},
      h("div", {class: "n"}, artist.name),
      h("div", {class: "b"}, badgeLine(artist.badges) || (artist.username ? "@" + artist.username : worksLabel(artist.works)))),
    h("div", {class: "nums"},
      h("div", {class: "pts", title: `Очки: ${artist.points}`}, h("b", {}, artist.points), pointsLabel(artist.points).replace(/^\d+ /, "")),
      medalCount(medal(1), artist.gold, MEDAL_NAMES[1].toLowerCase()),
      medalCount(medal(2), artist.silver, MEDAL_NAMES[2].toLowerCase()),
      medalCount(medal(3), artist.bronze, MEDAL_NAMES[3].toLowerCase()),
      h("div", {class: "opt"}, h("b", {}, artist.works), "работ")),
    artist.cover ? h("img", {class: "cov", src: artist.cover, alt: "", loading: "lazy"}) : null);
}

function contestMeta(contest) {
  return [weekLabel(contest.week) || dayLabel(contest.closed_at), worksLabel(contest.works),
          contest.voters ? plural(contest.voters, "голосующий", "голосующих", "голосующих") : null]
    .filter(Boolean).join(" · ");
}

// The first three places as the card's three slots. A place without a medal (second
// and third in a monthly round) shows its number instead.
function placeMark(work) {
  return work.medal ? h("span", {class: `place p${work.medal}`}, medal(work.medal)) : h("span", {class: "place"}, `#${work.place}`);
}

function contestBlock(contest) {
  const top = contest.top || contest.podium;
  const slots = [1, 2, 3].map((place) => {
    const work = top.find((w) => w.place === place);
    return h("a", {class: "slot", href: work ? `#/artist/${work.author.key}` : `#/contest/${contest.id}`},
      work ? picture(work.thumb, work.author.name) : null,
      work ? placeMark(work) : null,
      work ? h("span", {class: "cap"}, work.author.name) : null);
  });
  return h("article", {class: "contest"},
    h("a", {class: "cHead", href: `#/contest/${contest.id}`},
      h("span", {class: "em"}, contest.badge),
      h("div", {style: "flex:1;min-width:0"},
        h("div", {class: "t"}, contest.title, " ", contest.weekly ? null : h("span", {class: "tag"}, contest.hashtag)),
        h("div", {class: "m"}, contestMeta(contest))),
      h("span", {class: "more"}, "Все работы →")),
    top.length ? h("div", {class: "pod"}, slots) : h("p", {class: "muted"}, "В этом конкурсе никто не набрал голосов."));
}

// ------------------------------------------------------------------- screens
async function screenHome() {
  const data = await load("/overview");
  document.title = `Доска почёта · ${BRAND}`;
  const nodes = [
    h("h1", {}, "Доска почёта"),
    h("p", {class: "lead"}, `Все итоги конкурсов ${BRAND}: победители, их работы и вся хронология — от первой недели до сегодняшней.`),
    h('a', {class:'chip',href:'#/rated'}, '🎖 Оценки работ · #япокрасил'),
    h("div", {class: "chips"},
      h("span", {class: "chip"}, h("b", {}, data.stats.contests), plural(data.stats.contests, "конкурс", "конкурса", "конкурсов").replace(/^\d+ /, "")),
      h("span", {class: "chip"}, h("b", {}, data.stats.works), plural(data.stats.works, "работа", "работы", "работ").replace(/^\d+ /, "")),
      h("span", {class: "chip"}, h("b", {}, data.stats.artists), plural(data.stats.artists, "художник", "художника", "художников").replace(/^\d+ /, "")),
      data.stats.themes ? h("span", {class: "chip"}, h("b", {}, data.stats.themes), "тематических") : null),
  ];
  if (!data.latest.length) {
    nodes.push(h("div", {class: "section"}, emptyState(
      "Доска почёта пока пуста: первый победитель появится здесь, как только закроется голосование.")));
    nodes.push(themesTeaser());
    return nodes;
  }
  const top = data.latest[0];
  const win = top.winner;
  const heroPhoto = win.photo || win.thumb;   // the full photo: the square cover would crop it
  nodes.push(h("div", {class: "hero"},
    h("div", {class: "heroPic", onclick: () => openContestWinner(top)},
      heroPhoto ? h("div", {class: "blur", style: `background-image: url("${heroPhoto}")`}) : null,
      heroPhoto ? h("img", {class: "main", src: heroPhoto, alt: win.author.name}) : picture(null),
      h("span", {class: "ribbon"}, `${top.badge} Последний победитель`)),
    h("div", {class: "heroInfo"},
      h("a", {class: "heroWho", href: `#/artist/${win.author.key}`},
        avatar(win.author, "m"),
        h("div", {}, h("div", {class: "name"}, win.author.name),
          win.author.username ? h("div", {class: "heroMeta"}, "@" + win.author.username) : null)),
      h("a", {href: `#/contest/${top.id}`},
        h("div", {style: "font-weight:700"}, `${top.title} `, top.weekly ? null : h("span", {class: "tag"}, top.hashtag)),
        h("div", {class: "heroMeta"}, `${contestMeta(top)} · ${votesLabel(win.votes)} у победителя`)),
      h("div", {class: "podiumMini"}, (top.top || top.podium).map((w) =>
        h("a", {class: "pmRow", href: `#/artist/${w.author.key}`},
          w.medal ? h("span", {style: "font-size:20px"}, medal(w.medal))
            : h("span", {class: "muted", style: "font-weight:700"}, `#${w.place}`),
          w.thumb ? h("img", {class: "th", src: w.thumb, alt: "", loading: "lazy"}) : null,
          h("span", {class: "who"}, w.author.name),
          h("span", {class: "v"}, votesLabel(w.votes))))))));

  const winners = data.latest.map((c) => c.winner);
  nodes.push(section("Зал славы", "#/contests", "Вся хронология →",
    h("div", {class: "grid"}, data.latest.map((c, i) =>
      workCard(c.winner, `${c.badge} ${c.title}${c.week ? " · " + weekLabel(c.week) : ""}`, winners, i)))));
  if (data.artists.length) {
    nodes.push(section("Лучшие художники", "#/artists", "Все художники →",
      h("div", {class: "board"}, data.artists.map(artistRow)), scoringHint(data.scoring)));
  }
  nodes.push(themesTeaser(data.themes));
  return nodes;
}

function themesTeaser(themes) {
  const list = (themes || []).filter((c) => c.winner);
  return section("Тематические конкурсы", "#/themes", "Как это работает →",
    h("p", {class: "lead"}, "Помимо любимых всеми #итогинедели — конкурсы на тему: аниме-покрас, миниатюра 32 мм, скульпт, новички. "
      + "Победитель получает тематический значок-ачивку — он появляется в его профиле здесь."),
    list.length ? h("div", {class: "grid", style: "margin-top:14px"}, list.map((c, i) =>
      workCard(c.winner, `${c.badge} ${c.title}`, list.map((x) => x.winner), i))) : null);
}

async function screenContests() {
  const data = await load("/contests");
  document.title = `Хронология · ${BRAND}`;
  let filter = "all";
  const holder = h("div", {class: "timeline"});
  const chips = h("div", {class: "chips"});
  const draw = () => {
    const kinds = [["all", "Все"], ["weekly", "Итоги недели"], ["monthly", "Итоги месяца"], ["theme", "Тематические"]]
      .filter(([key]) => key === "all" || data.contests.some((c) => c.kind === key));
    chips.replaceChildren(...kinds.map(([key, label]) =>
      h("button", {class: "chip" + (filter === key ? " on" : ""), onclick: () => { filter = key; draw(); }}, label)));
    const shown = data.contests.filter((c) => filter === "all" || c.kind === filter);
    const nodes = [];
    let month = "";
    for (const contest of shown) {
      const d = parseDate(contest.closed_at);
      const label = d ? `${MONTHS[d.getMonth()]} ${d.getFullYear()}` : "";
      if (label && label !== month) { month = label; nodes.push(h("div", {class: "monthHead"}, label)); }
      nodes.push(contestBlock(contest));
    }
    holder.replaceChildren(...(nodes.length ? nodes : [emptyState("Здесь пока ничего нет.")]));
  };
  draw();
  return [h("h1", {}, "Хронология итогов"),
          h("p", {class: "lead"}, "Каждый закрытый конкурс — с призёрами и всеми работами, от новых к старым."),
          chips, h("div", {class: "section", style: "margin-top:18px"}, holder)];
}

async function screenContest(id) {
  const {contest} = await load(`/contests/${encodeURIComponent(id)}`);
  document.title = `${contest.title} · ${BRAND}`;
  return [
    h("a", {class: "more", href: "#/contests"}, "← Хронология"),
    h("h1", {style: "margin-top:10px"}, `${contest.badge} ${contest.title}`),
    h("p", {class: "lead"}, contest.weekly ? null : h("span", {class: "tag"}, contest.hashtag), " ", contestMeta(contest),
      contest.closed_at ? ` · итоги ${dayLabel(contest.closed_at)}` : ""),
    section(contest.podium.length ? "Призёры и все работы" : "Все работы", null, null,
      h("div", {class: "grid"}, contest.entries.map((w, i) =>
        workCard(w, w.author.username ? "@" + w.author.username : votesLabel(w.votes), contest.entries, i)))),
  ];
}

// «Художники» has two boards: contest points (#/artists) and the average rating of rated
// #япокрасил works (#/artists/rating). Links, so «назад» moves between them.
function artistTabs(byRating) {
  return h("div", {class: "chips subTabs"},
    h("a", {class: "chip" + (byRating ? "" : " on"), href: "#/artists"}, "По очкам конкурсов"),
    h("a", {class: "chip" + (byRating ? " on" : ""), href: "#/artists/rating"}, "По оценкам работ"));
}

function topRow(artist) {
  const rk = artist.place <= 3 ? `rk r${artist.place}` : "rk";
  return h("a", {class: "row", href: `#/artist/${artist.key}`},
    h("span", {class: rk}, artist.place),
    avatar(artist, "m"),
    h("div", {class: "who"},
      h("div", {class: "n"}, artist.name),
      h("div", {class: "b"}, `${artist.rank} · ${ratedWorks(artist)}`)),
    h("div", {class: "nums"}, h("div", {class: "pts score10"}, h("b", {}, String(artist.score)), "из 10")));
}

async function screenTopRated() {
  const data = await load("/curator/top");
  document.title = `Художники по оценкам работ · ${BRAND}`;
  const ranked = data.artists.map((a, i) => ({...a, place: i + 1}));
  const board = h("div", {class: "board"});
  const draw = (needle) => {
    const q = (needle || "").trim().toLowerCase().replace(/^@/, "");
    const shown = ranked.filter((a) => !q || a.name.toLowerCase().includes(q) || (a.username || "").toLowerCase().includes(q));
    board.replaceChildren(...(shown.length ? shown.map(topRow)
      : [emptyState(ranked.length ? "Никого не нашлось."
        : `Пока ни у кого нет ${plural(data.min_works, "оценённой работы", "оценённых работ", "оценённых работ")}.`)]));
  };
  draw("");
  return [h("h1", {}, "Художники"), artistTabs(true),
    h("p", {class: "lead"}, `Рейт художника — средняя оценка его ${data.best_works} лучших работ #япокрасил. Он появляется, когда оценены хотя бы ${data.min_works} работы (работа оценена, когда у неё пять оценок). При равном рейте выше тот, у кого больше оценённых работ.`),
    h("p", {class: "hint"}, "Звания: начинающий, художник (4+), эксперт (6+), мастер (8+). Конкурсные очки здесь не учитываются."),
    h("div", {class: "section", style: "margin-top:18px"},
      h("input", {class: "search", type: "search", placeholder: "Найти по имени или @нику", oninput: (e) => draw(e.target.value)}),
      h("div", {style: "height:14px"}), board)];
}

async function screenArtists(view) {
  if (view === "rating") return screenTopRated();
  const data = await load("/artists");
  document.title = `Художники · ${BRAND}`;
  const board = h("div", {class: "board"});
  const portfolios = h('div',{class:'board'});
  const draw = (needle) => {
    const q = (needle || "").trim().toLowerCase().replace(/^@/, "");
    const shown = data.artists.filter((a) => !q || a.name.toLowerCase().includes(q) || (a.username || "").toLowerCase().includes(q));
    board.replaceChildren(...(shown.length ? shown.map(artistRow) : [emptyState("Никого не нашлось.")]));
    portfolios.replaceChildren(...(data.painters || []).filter(a=>!q || a.name.toLowerCase().includes(q) || (a.username || '').toLowerCase().includes(q)).map(a=>
      h('a',{class:'row',href:`#/artist/${a.key}`},avatar(a,'m'),h('div',{class:'who'},h('div',{class:'n'},a.name),h('div',{class:'b'},worksLabel(a.works))))));
  };
  draw("");
  return [h("h1", {}, "Художники"), artistTabs(false),
          h("p", {class: "lead"}, "Все, кто участвовал в конкурсах, — по очкам за медали и за участие."),
          scoringHint(data.scoring),
          h("div", {class: "section", style: "margin-top:18px"},
            h("input", {class: "search", type: "search", placeholder: "Найти по имени или @нику", oninput: (e) => draw(e.target.value)}),
            h("div", {style: "height:14px"}), board),
          (data.painters || []).length ? section('Портфолио #япокрасил',null,null,portfolios) : null];
}

async function screenArtist(key) {
  const {artist} = await load(`/artists/${encodeURIComponent(key)}`);
  document.title = `${artist.name} · ${BRAND}`;
  return [h("a", {class: "more", href: "#/artists"}, "← Художники"), ...artistPage(artist)];
}

// The order of a profile's works: «Последние» (as they came) or «По рейтингу» -- for the
// portfolio the score, for contest works the place, then the votes. One choice for both
// grids, shared with «Оценки работ» and remembered on this device (RATED_SORT).
const workScore = (w) => (w.rating ? w.rating.score : -1);   // unrated last, newest first among them
const byPlace = (a, b) => (a.place - b.place) || (b.votes - a.votes);

// «🔗 Поделиться портфолио»: the artist's lasting link (/p/<token>, hall_web) to send to
// a client -- copied, shared, sent in Telegram or opened.
function shareButton(artist) {
  const panel = h("div", {class: "sharePanel", hidden: true});
  const button = h("button", {class: "chip shareButton", type: "button", onclick: async () => {
    button.disabled = true;
    try {
      const {url} = await load(`/share/link?artist=${encodeURIComponent(artist.key)}`);
      const field = h("input", {class: "search", readonly: true, value: url, "aria-label": "Ссылка на портфолио",
        onclick: (e) => e.target.select()});
      const copy = h("button", {class: "chip", type: "button", onclick: async () => {
        try { await navigator.clipboard.writeText(url); copy.textContent = "Скопировано ✓"; }
        catch (e) { field.select(); }
      }}, "Скопировать");
      const telegram = tg();
      panel.replaceChildren(field, h("div", {class: "chips"}, copy,
        navigator.share ? h("button", {class: "chip", type: "button",
          onclick: () => navigator.share({title: `${artist.name} — портфолио`, url}).catch(() => {})}, "Поделиться…") : null,
        telegram && telegram.openTelegramLink ? h("button", {class: "chip", type: "button", onclick: () =>
          telegram.openTelegramLink(`https://t.me/share/url?url=${encodeURIComponent(url)}&text=${encodeURIComponent(`Портфолио: ${artist.name}`)}`)},
          "Отправить в Telegram") : null,
        h("a", {class: "chip", href: url, target: "_blank", rel: "noopener"}, "Открыть ↗")));
    } catch (e) { panel.replaceChildren(h("p", {class: "error"}, e.message)); }
    panel.hidden = false;
    button.disabled = false;
  }}, "🔗 Поделиться портфолио");
  return h("div", {class: "shareBox"}, button, panel);
}

// The client's page (/p/<token>): the artist's own work first, then the community's
// contests -- in words a stranger to the chat understands: no hashtags, no points, no chat
// jargon, the best work first. The one way out is the artist's Telegram contact.
function clientPortfolio(artist) {
  const entries = artist.entries || [], painted = artist.painted || [];
  let sort = "rating";
  const paintedGrid = h("div", {class: "mosaic"});
  const entriesGrid = h("div", {class: "mosaic"});
  const draw = () => {
    const works = sort === "rating" ? [...painted].sort((a, b) => workScore(b) - workScore(a)) : painted;
    paintedGrid.replaceChildren(...mosaic(works));
    const contest = sort === "rating" ? [...entries].sort(byPlace) : entries;
    entriesGrid.replaceChildren(...mosaic(contest, {sub: (w) =>
      `${w.contest_title}${w.contest_week ? " · " + weekLabel(w.contest_week) : ""}`}));
  };
  draw();
  const score = artist.curator_score;
  const tile = (value, label) => h("div", {class: "tile"}, h("b", {}, value), h("span", {}, label));
  return [
    h("div", {class: "profile clientProfile", style: "margin-top:14px"},
      avatar(artist, "l"),
      h("div", {},
        h("div", {class: "n"}, artist.name),
        artist.rank ? h("div", {class: "muted", style: "margin-top:4px"}, `${artist.rank}-е место среди художников ${BRAND}`) : null)),
    // Under the name, not beside it: a long @tag would push the name below the photo.
    artist.telegram ? h("div", {class: "contactRow"}, h("a", {class: "chip contact", href: artist.telegram, target: "_blank", rel: "noopener"},
      `✈️ Написать в Telegram · @${artist.username}`)) : null,
    score ? h("p", {class: "chip clientScore"}, score.counted && score.counted < score.works
      ? `⭐ Средняя оценка ${score.counted} лучших работ: ${score.score} из 10 · уровень «${score.rank}»`
      : `⭐ Средняя оценка работ: ${score.score} из 10 · ${plural(score.works, "работа", "работы", "работ")} · уровень «${score.rank}»`) : null,
    painted.length + entries.length > 1 ? sortChips(sort, (value) => { sort = value; draw(); }, false, ["Новые", "Лучшие"], "Сначала:") : null,
    painted.length ? section("Работы", null, null,
      h("p", {class: "lead"}, "Каждую работу оценивают художники сообщества: мастерство, подача, идея и общее впечатление."),
      paintedGrid) : null,
    entries.length || artist.badges.length ? section(`Конкурсы ${BRAND}`, null, null,
      h("p", {class: "lead"}, "В конкурсах победителей выбирают голосованием участники сообщества."),
      entries.length ? h("div", {class: "tiles clientTiles"},
        tile([medal(1), ` ${artist.gold}`], "первые места"), tile([medal(2), ` ${artist.silver}`], "вторые места"),
        tile([medal(3), ` ${artist.bronze}`], "третьи места"), tile(String(artist.works), "работ на конкурсах")) : null,
      artist.badges.length ? h("div", {style: "margin-top:14px"}, badgePills(artist.badges)) : null,
      entries.length ? entriesGrid : null) : null,
  ];
}

async function screenShare() {
  app.replaceChildren(h("p", {class: "muted", role: "status"}, "Загрузка портфолио…"));
  try {
    const {artist} = await load(`/share/${encodeURIComponent(SHARE)}`);
    document.title = `${artist.name} — портфолио`;
    app.replaceChildren(...clientPortfolio(artist).filter(Boolean));
  } catch (e) {
    app.replaceChildren(emptyState(e.message === "Такой страницы нет." ? "Ссылка на портфолио недействительна." : e.message));
  }
}

// «14 оценённых работ, в рейте 10 лучших»: how many rated works, and how many the rating counts.
function ratedWorks(score) {
  const all = plural(score.works, "оценённая работа", "оценённые работы", "оценённых работ");
  return score.counted && score.counted < score.works ? `${all}, в рейте ${score.counted} лучших` : all;
}

function profileSort() {
  try { return localStorage.getItem(RATED_SORT) === "rating" ? "rating" : "new"; } catch (e) { return "new"; }
}

function sortChips(current, onChange, remember = true, labels = ["Последние", "По рейтингу"], caption = "Работы:") {
  const ORDERS = [["new", labels[0]], ["rating", labels[1]]];
  const buttons = ORDERS.map(([value, label]) =>
    h("button", {class: "chip" + (value === current ? " on" : ""), type: "button", "aria-pressed": String(value === current),
      onclick: () => {
        if (value === current) return;
        current = value;
        if (remember) try { localStorage.setItem(RATED_SORT, value); } catch (e) { /* this visit only */ }
        buttons.forEach((b, i) => { b.classList.toggle("on", ORDERS[i][0] === value); b.setAttribute("aria-pressed", String(ORDERS[i][0] === value)); });
        onChange(value);
      }}, label));
  return h("div", {class: "chips profileSort"}, h("span", {class: "muted"}, caption), ...buttons);
}

// One artist page for both doors to it: #/artist/<key> and «Мой профиль». `ownerTools`,
// given only on the owner's own page, is the edit block the photo viewer shows for each of
// their portfolio works.
function artistPage(artist, ownerTools) {
  const entries = artist.entries || [], painted = artist.painted || [];
  const rank = artist.rank ? `${artist.rank}-е место среди художников` : "Портфолио художника";
  let sort = profileSort();
  const paintedGrid = h("div", {class: "mosaic"});
  const entriesGrid = h("div", {class: "mosaic"});
  const draw = () => {
    const works = sort === "rating" ? [...painted].sort((a, b) => workScore(b) - workScore(a)) : painted;
    paintedGrid.replaceChildren(...mosaic(works, {tools: ownerTools}));
    const contest = sort === "rating" ? [...entries].sort(byPlace) : entries;
    entriesGrid.replaceChildren(...mosaic(contest, {sub: (w) =>
      `${w.contest_badge} ${w.contest_title}${w.contest_week ? " · " + weekLabel(w.contest_week) : ""}`}));
  };
  draw();
  return [
    h("div", {class: "profile", style: "margin-top:14px"},
      avatar(artist, "l"),
      h("div", {},
        h("div", {class: "n"}, artist.name),
        artist.telegram ? h("a", {class: "u", href: artist.telegram, target: "_blank", rel: "noopener"}, "@" + artist.username)
          : artist.username ? h("div", {class: "u"}, "@" + artist.username) : null,
        h("div", {class: "muted", style: "margin-top:4px"}, ownerTools ? `${rank} · это вы` : rank))),
    artist.curator_score ? h('p',{class:'chip'}, `🎨 ${artist.curator_score.rank} · ${artist.curator_score.score} · ${ratedWorks(artist.curator_score)}`) : null,
    painted.length + entries.length ? shareButton(artist) : null,
    painted.length + entries.length > 1 ? sortChips(sort, (value) => { sort = value; draw(); }) : null,
    painted.length || ownerTools ? section('Портфолио #япокрасил', '#/rated', 'Оценки работ',
      h('p',{class:'lead'},'Оценки и медали этого раздела не добавляют конкурсные очки.'),
      ownerTools && painted.length ? h('p',{class:'hint'},'Откройте работу и нажмите «Изменить»: название и удаление меняют запись на сайте. Пост в Telegram и итоги конкурсов остаются.') : null,
      painted.length ? paintedGrid
        : emptyState('Портфолио пока пусто. Опубликуйте оригинальную работу с изображениями и тегом #япокрасил в чате. После фоновой синхронизации она появится здесь.')) : null,
    h("div", {class: "tiles"},
      h("div", {class: "tile"}, h("b", {}, artist.points), h("span", {}, pointsLabel(artist.points).replace(/^\d+ /, "") + " в рейтинге")),
      h("div", {class: "tile"}, h("b", {}, medal(1), ` ${artist.gold}`), h("span", {}, `${MEDAL_NAMES[1].toLowerCase()} — 1 место`)),
      h("div", {class: "tile"}, h("b", {}, medal(2), ` ${artist.silver}`), h("span", {}, `${MEDAL_NAMES[2].toLowerCase()} — 2 место`)),
      h("div", {class: "tile"}, h("b", {}, medal(3), ` ${artist.bronze}`), h("span", {}, `${MEDAL_NAMES[3].toLowerCase()} — 3 место`)),
      h("div", {class: "tile"}, h("b", {}, artist.works), h("span", {}, "работ в конкурсах")),
      h("div", {class: "tile"}, h("b", {}, artist.votes), h("span", {}, "голосов всего"))),
    artist.score && artist.score.contests ? section("Как набраны очки", null, null, scoreBreakdown(artist.score)) : null,
    artist.badges.length ? section("Значки и ачивки", null, null, badgePills(artist.badges)) : null,
    entries.length ? section("Работы", null, null, entriesGrid) : null,
  ];
}

function ratingLabel(work) {
  if (!work.rating) return h('div',{class:'ratingStatus'},SHARE ? 'Пока без оценки'
    : work.historical ? 'Из архива · без оценки' : `${work.ratings} из 5 оценок`);
  const r = work.rating;
  return h('div',{},
    h('div',{class:'ratingMain'},
      h('span',{class:'ratingMedal','aria-hidden':'true'},r.medal ? medal(r.medal) : '🎨'),
      h('b',{},String(r.score))),
    h('div',{class:'ratingCount'},`${r.ratings} ${plural(r.ratings,'оценка','оценки','оценок').replace(/^\d+ /,'')}`));
}

function paintedCard(work, list, index) {
  return h('article',{class:'card'},
    h('div',{class:'pic',onclick:()=>openLightbox(list,index)},picture(work.thumb,work.author.name),talkBadge(list,index),reactBadge(work)),
    work.title ? h('h3',{class:'workTitle'},work.title) : null,
    h('div',{class:'votes'},ratingLabel(work)),
    SHARE ? h('div',{class:'foot'},h('div',{class:'txt'},h('div',{class:'sub'},dayLabel(work.posted_at))))
      : h('a',{class:'foot',href:`#/artist/${work.author.key}`},avatar(work.author,'s'),
          h('div',{class:'txt'},h('div',{class:'n'},work.author.name),h('div',{class:'sub'},dayLabel(work.posted_at)))));
}

// An artist's works as a mosaic (.mosaic): two columns of whole works, each tile put in
// the shorter column so the order still reads left to right, top down. A tile is the
// uncropped preview at its own proportions -- the square cover only if the preview fails --
// with its result over its lower edge (mosaicCaption). `tools(work)`, on the owner's page,
// is the edit block the photo viewer shows for the work; `sub(work)` names a contest
// work's contest.
function mosaic(works, {tools, sub} = {}) {
  const columns = [h('div',{class:'mcol'}), h('div',{class:'mcol'})];
  const heights = [0, 0];
  works.forEach((work, index) => {
    const column = heights[0] <= heights[1] ? 0 : 1;
    // In column widths: the photo and the gap.
    heights[column] += (work.w && work.h ? work.h / work.w : 1) + 0.04;
    columns[column].append(mosaicTile(work, works, index, tools, sub));
  });
  return columns;
}

function mosaicTile(work, list, index, tools, sub) {
  const src = work.preview || work.thumb;
  let img = null;
  if (src) {
    img = h('img',{src,alt:work.title || work.author.name,loading:'lazy',decoding:'async'});
    if (work.preview && work.thumb) img.addEventListener('error', () => { img.src = work.thumb; }, {once:true});
  }
  const pic = h('div',{class:'mpic',style:work.w && work.h ? `aspect-ratio:${work.w}/${work.h}` : null,
      onclick:()=>openLightbox(list,index,tools)},
    img || picture(null), talkBadge(list,index,tools), reactBadge(work), mosaicCaption(work, sub));
  return h('figure',{class:'mtile'},pic);
}

// What a tile says at its bottom edge. A portfolio work: its title, the contest medal its
// post took (`win`), then «<medal> 8.4 · 7 голосов» -- or «2 из 5 голосов» toward a score. A
// contest work: its contest, its medal and place, then its votes.
function mosaicCaption(work, sub) {
  const line = (cls, ...text) => h('span',{class:cls},...text);
  if (!work.curator_work) {
    const contest = sub ? sub(work) : '';
    return h('div',{class:'mcap'},
      contest ? line('mt',contest) : null,
      work.medal ? line('mw',medal(work.medal),` ${work.place} место`) : null,
      line('ms',work.medal ? '' : `${work.place} место · `,h('b',{},String(work.votes)),
        ' ' + votesLabel(work.votes).replace(/^\d+ /,'')));
  }
  const r = work.rating, win = work.win;
  return h('div',{class:'mcap'},
    work.title ? line('mt',work.title) : null,
    win ? line('mw',medal(win.medal),` ${win.place} место · ${win.title}`) : null,
    r ? line('ms',h('b',{},r.medal ? medal(r.medal) : '🎨',` ${r.score}`),' · ' + votesLabel(r.ratings))
      : line('ms',SHARE ? 'Пока без оценки' : work.historical ? 'Из архива · без оценки'
        : `${work.ratings} из 5 голосов`));
}

function curatorRules() {
  return h('details',{class:'ratingPanel',style:'margin-top:18px'},h('summary',{},'Как работают оценки и медали'),
    h('p',{},'Оценивать работы могут участники Папки художников, которые состоят в ней не меньше суток, — на доске и кнопками в чате. Каждый голосует за работу один раз; свои работы оценивать нельзя. В очередь входят подходящие оригинальные #япокрасил с изображениями за всё время, от новых к старым.'),
    h('p',{},'Оценивайте мастерство, подачу, творческую идею и общее впечатление. Уровни: без медали — 0, бронза — 4, серебро — 6, золото — 8. После 5 подтверждённых оценок результат публикуется; последующие оценки его пересчитывают. От 10 оценок одна самая низкая исключается, если отличается от остальных.'),
    h('p',{},'Реакции и комментарии к исходному посту добавляют до 2 баллов — одного уровня медали. Бонус = минимум из 2 и числа реакций и комментариев / (5 + 2 × средняя оценка). Для высокой оценки бонус набрать сложнее. Пороги медалей: бронза 4+, серебро 6+, золото 8+. Активность обновляется в фоне каждые 5 минут.'),
    h('p',{},'Рейт художника в профиле — средняя оценка его 10 лучших оценённых работ; он появляется от 3 оценённых работ. Звания: начинающий, художник (4+), эксперт (6+), мастер (8+). Эти медали и звания считаются отдельно от итогов недели и месяца.'),
    h('a',{href:'https://www.puttyandpaint.com/info/scores-and-ranks',target:'_blank',rel:'noopener',class:'more'},'Вдохновлено Putty & Paint'));
}

async function curatorRequest(path, body) {
  // Only the gallery is public; everything else needs a signed Telegram user, and without
  // one there is nothing to ask the server (and nothing to wait for).
  const signed = initData();
  if (!signed && !path.startsWith('gallery')) throw new Error(NEEDS_TELEGRAM);
  const response = await fetch(PREFIX+'/api/curator/'+path, {
    method:body ? 'POST':'GET', headers:{'Content-Type':'application/json','X-Telegram-Init-Data':signed},
    body:body ? JSON.stringify({...body,init_data:signed}):undefined, cache:'no-store'}).catch(()=>{
      throw new Error('Нет соединения с сервером. Повторите попытку.');
    });
  let data;
  try { data = await response.json(); }
  catch(e) { throw new Error('Не удалось получить данные. Повторите попытку.'); }
  if (!response.ok) throw new Error(response.status===401 ? NEEDS_TELEGRAM : (data.error || 'Не удалось загрузить данные.'));
  return data;
}

// «Оценки работ»: a month or «Всё время», «Последние» or «По рейтингу». The order is
// remembered on this device; the period starts at this month each visit.
const RATED_SORT = "hall_rated_sort";

async function screenRated() {
  let sort = "new";
  try { if (localStorage.getItem(RATED_SORT) === "rating") sort = "rating"; } catch (e) { /* the default, then */ }
  const asked = new URLSearchParams(location.search).get("month");
  const query = (month) => "gallery?" + [month ? "month=" + encodeURIComponent(month) : "", "sort=" + sort].filter(Boolean).join("&");
  const data = await curatorRequest(query(asked));
  const holder = h("div", {class: "grid", style: "margin-top:18px"});
  const note = h("p", {class: "hint"});
  const picker = h("select", {class: "chip", "aria-label": "Период"},
    h("option", {value: "all", selected: data.month === "all"}, "Всё время"),
    data.months.map((month) => h("option", {value: month, selected: month === data.month}, month)));
  const ORDERS = [["new", "Последние"], ["rating", "По рейтингу"]];
  const orders = ORDERS.map(([value, label]) =>
    h("button", {class: "chip" + (value === sort ? " on" : ""), type: "button", "aria-pressed": String(value === sort),
      onclick: () => {
        if (sort === value) return;
        sort = value;
        try { localStorage.setItem(RATED_SORT, value); } catch (e) { /* this visit only */ }
        orders.forEach((b, i) => { b.classList.toggle("on", ORDERS[i][0] === value); b.setAttribute("aria-pressed", String(ORDERS[i][0] === value)); });
        refresh();
      }}, label));
  let version = 0;
  const draw = (d) => {
    holder.replaceChildren(...(d.works.length ? d.works.map((w, i) => paintedCard(w, d.works, i))
      : [emptyState(d.month === "all" ? "Пока нет работ с пятью оценками." : "За этот месяц пока нет работ с пятью оценками.")]));
    note.textContent = d.total > d.works.length
      ? `Показаны ${d.works.length} ${d.sort === "rating" ? "лучших" : "последних"} из ${d.total}. Остальные — по месяцам.` : "";
  };
  async function refresh() {
    const v = ++version;
    holder.replaceChildren(h("p", {class: "muted", role: "status"}, "Загрузка оценок…"));
    note.textContent = "";
    try { const d = await curatorRequest(query(picker.value)); if (v === version) draw(d); }
    catch (e) { if (v === version) holder.replaceChildren(emptyState(e.message), h("button", {class: "chip", onclick: refresh}, "Повторить")); }
  }
  picker.addEventListener("change", refresh);
  draw(data);
  document.title = `Оценки работ · ${BRAND}`;
  return [h("h1", {}, "Оценки работ"),
    h("p", {class: "lead"}, "Работы #япокрасил с опубликованными оценками участников — за месяц или за всё время, последние или лучшие."),
    h("div", {class: "chips ratedControls"}, picker, ...orders), note, holder, curatorRules()];
}

async function screenProfile() {
  document.title = `Мой профиль · ${BRAND}`;
  const holder=h('div',{'aria-live':'polite'});
  let busy=false;
  // The edit block for one of the owner's portfolio works, in the photo viewer; folded
  // until asked for.
  const ownerTools = data => work => {
    const input=h('input',{type:'text',value:work.title || '',maxlength:data.title_max_length,
      'aria-label':'Название работы',placeholder:'Без названия'});
    const error=h('p',{class:'error',role:'alert'});
    const save=h('button',{class:'chip',type:'submit'},'Сохранить');
    const remove=h('button',{class:'chip',type:'button',onclick:()=>mutate('delete')},'Удалить работу');
    async function mutate(action) {
      if (busy) return;
      if (action==='delete' && !window.confirm('Удалить работу с сайта? Пост в Telegram останется. Восстановить запись синхронизацией нельзя.')) return;
      busy=true; error.textContent='';
      [input,save,remove].forEach(el=>el.disabled=true);
      save.textContent=action==='rename' ? 'Сохранение…' : 'Сохранить';
      remove.textContent=action==='delete' ? 'Удаление…' : 'Удалить работу';
      try {
        const next=await curatorRequest('profile',{action,work_id:work.id,title:input.value});
        responses.clear(); draw(next); afterOwnerEdit(work,next,action);
      } catch(e) { error.textContent=e.message; }
      finally {
        busy=false; [input,save,remove].forEach(el=>el.disabled=false);
        save.textContent='Сохранить';remove.textContent='Удалить работу';
      }
    }
    return h('details',{class:'ownerEdit'},h('summary',{},'✏️ Изменить'),
      h('form',{onsubmit:e=>{e.preventDefault();mutate('rename');}},input,h('div',{class:'chips'},save,remove),error));
  };
  function draw(data) {
    holder.replaceChildren(...artistPage(data.artist, ownerTools(data)).filter(Boolean));
  }
  async function reload() {
    if (!initData()) { holder.replaceChildren(telegramOnly()); return; }
    holder.replaceChildren(h('p',{class:'muted'},'Загрузка профиля…'));
    try { draw(await curatorRequest('profile')); }
    catch(e) { holder.replaceChildren(emptyState(e.message),
      ...(initData() ? [h('button',{class:'chip',onclick:reload},'Повторить')] : []),
      ...(BOT ? [h('a',{class:'chip',href:`https://t.me/${BOT}?start=hall`},'Открыть Telegram-бота')] : [])); }
  }
  await reload();
  return [holder];
}

async function screenCurator(target) {
  document.title = `Оценить работы · ${BRAND}`;
  // [level, medal place (0: none), name]; the icon is drawn each time -- an element goes in one place only.
  const MEDALS = [[0,0,'Без медали'],[4,3,MEDAL_NAMES[3]],[6,2,MEDAL_NAMES[2]],[8,1,MEDAL_NAMES[1]]];
  const medalIcon = (place) => place ? medal(place) : '🎨';
  const holder = h('div',{class:'reviewHolder','aria-live':'polite'});
  const pending = h('span',{class:'chip reviewPending',hidden:true});
  function clearTarget() {
    target=null;
    history.replaceState(history.state,'',location.pathname+location.search+'#/curator');
    current='curator';
    if (visited.length) visited[visited.length-1]='curator';
  }
  const others=(label='К остальным работам',cls='chip')=>{
    const button=h('button',{class:cls,type:'button',onclick:async()=>{
      button.disabled=true;
      try { const next=await curatorRequest('queue'); clearTarget(); draw(next); }
      catch(e) { holder.replaceChildren(emptyState(e.message),others()); }
    }},label);
    return button;
  };
  function draw(data) {
    pending.hidden = !data.work;
    pending.textContent = data.pending===null ? 'Работа по ссылке' : `Ожидают оценки: ${data.pending}`;
    if (!data.work) {
      holder.replaceChildren(emptyState(data.target_state==='unavailable' ? 'Работа не найдена или недоступна для оценки.' : 'Спасибо за оценку. Больше работ на оценку нет.'),...(data.target_state ? [others()] : []));
      return;
    }
    const work=data.work;
    // The card arrives with its reactions and comments (and the reader's own reaction):
    // nothing more to ask before showing them.
    if (data.reactions) { work.reactions=data.reactions.reactions; work.my_reaction=data.reactions.mine; }
    let selected=null, confirming=false;
    // The medals, the comment field and the two buttons stay pinned to the bottom of the
    // screen while the photos scroll under them: nobody should scroll to vote.
    const choices=h('div',{class:'ratingChoices',role:'group','aria-label':'Выберите медаль'});
    const error=h('p',{class:'error',role:'alert'});
    const note=h('textarea',{class:'reviewNote',rows:'1',maxlength:'1000',placeholder:'Комментарий…',
      'aria-label':'Комментарий к работе',oninput:()=>{
        note.style.height='auto'; note.style.height=Math.min(note.scrollHeight+2,110)+'px';
      }});
    const anonymous=h('input',{type:'checkbox'});
    // «Подтвердить» keeps this work on screen for a comment or a reaction afterwards;
    // «Подтвердить и дальше» opens the next one. Neither scrolls the page.
    async function confirm(stay) {
      if (confirming || selected===null) return;
      confirming=true; error.textContent='';
      const buttons=[...choices.querySelectorAll('button'),stayButton,nextButton];
      buttons.forEach(b=>b.disabled=true);
      (stay ? stayButton : nextButton).textContent='Сохранение…';
      const body={work_id:work.id,level:selected};
      if (note.value.trim()) body.comment={text:note.value,anonymous:anonymous.checked===true};
      if (stay) body.stay=true;
      try {
        const next=await curatorRequest('queue',body);
        clearTarget(); responses.clear(); draw(next);
        if (!stay) showCardTop();
      } catch(e) {
        error.textContent=e.message;
        buttons.forEach(b=>b.disabled=false);
        stayButton.textContent='Подтвердить'; nextButton.textContent='Подтвердить и дальше';
      }
      finally { confirming=false; }
    }
    const stayButton=h('button',{class:'confirmRating confirmStay',type:'button',disabled:true,onclick:()=>confirm(true)},'Подтвердить');
    const nextButton=h('button',{class:'confirmRating confirmNext',type:'button',disabled:true,onclick:()=>confirm(false)},'Подтвердить и дальше');
    for (const [level,place,name] of MEDALS) {
      const button=h('button',{type:'button','aria-pressed':'false','data-level':level,onclick:()=>{
        selected=level;
        choices.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));
        stayButton.disabled=false; nextButton.disabled=false;
      }},h('span',{class:'e','aria-hidden':'true'},medalIcon(place)),h('span',{},name));
      choices.append(button);
    }
    // The work's comments, right on the card -- no button to open them.
    const decided=data.target_state==='self' || data.target_state==='rated';
    // Not (yet) a member of Папка художников: why, the way to join, and a fresh check.
    const blocked=!decided && data.rate_block;
    const talk={work,inline:true,limit:5,list:h('div',{class:'reviewTalkList'}),title:h('h3',{},'Комментарии'),
      error:h('p',{class:'error',role:'alert'})};
    drawComments(talk,data.comments || {count:0,comments:[]});
    const count=h('span',{class:'photoCount'},work.photos.length>1 ? `1 / ${work.photos.length}` : '');
    // Every work opens on its first photo: set again as each picture loads, because a
    // browser may re-snap the strip while they arrive -- until the reader swipes it.
    let swiped=false;
    const toFirst=()=>{ if (!swiped) photos.scrollLeft=0; };
    const photos=h('div',{class:'reviewPhotos'},work.photos.map(url=>h('img',{src:url,alt:work.author.name,onload:toFirst,
      onclick:()=>openLightbox([work],0)})));
    photos.addEventListener('touchstart',()=>{ swiped=true; },{passive:true});
    photos.addEventListener('wheel',()=>{ swiped=true; },{passive:true});
    photos.addEventListener('scroll',()=>{
      const page=Math.round(photos.scrollLeft/(photos.clientWidth || 1))+1;
      count.textContent=`${Math.min(page,work.photos.length)} / ${work.photos.length}`;
    },{passive:true});
    const caption=work.text ? h('p',{class:'ratingCaption clamp',title:'Показать текст целиком',onclick:()=>caption.classList.toggle('clamp')},work.text) : null;
    const handle=work.author.username ? '@'+work.author.username : '';
    const medal=MEDALS.find(([level])=>level===data.level);
    const verdict=data.target_state==='self' ? 'Это ваша работа — её оценивать нельзя.'
      : medal ? ['✅ Оценка сохранена: ',medalIcon(medal[1]),` ${medal[2]}`] : '✅ Вы уже оценили эту работу.';
    card=h('article',{class:'ratingPanel reviewWork'},
        h('header',{class:'reviewIdentity'},
          h('a',{href:work.author.telegram || `#/artist/${work.author.key}`,
            target:work.author.telegram ? '_blank' : null,rel:work.author.telegram ? 'noopener' : null,
            'aria-label':`Профиль ${work.author.name}`},avatar(work.author,'s')),
          h('div',{class:'reviewAuthorDetails'},h('b',{},work.author.name),
            h('span',{class:'muted'},[handle,dayLabel(work.posted_at)].filter(Boolean).join(' · '))),
          work.post_url ? h('a',{class:'more reviewPost',href:work.post_url,target:'_blank',rel:'noopener'},'Пост ↗') : null),
        work.title ? h('h3',{class:'workTitle'},work.title) : null,
        h('div',{class:'reviewPhotoBox'},photos,work.photos.length>1 ? count : null),
        caption,
        h('div',{class:'reviewReacts'},reactionRow(work)),
        h('section',{class:'reviewTalk'},talk.title,talk.list,decided || blocked ? null : talk.error),
        blocked
          ? h('section',{class:'reviewRating'},h('p',{class:'reviewVerdict'},data.rate_block),
              h('a',{class:'confirmRating joinLink',href:data.join_url,target:'_blank',rel:'noopener'},'Вступить в Папку художников'),
              commentForm(talk),others('Я вступил — проверить снова'))
          : decided
          // Rated (just now, or before): the bar is for a comment and the way on.
          ? h('section',{class:'reviewRating'},h('p',{class:'reviewVerdict'},verdict),commentForm(talk),
              others(data.target_state==='rated' && data.pending!==null ? 'Следующая работа →' : 'К остальным работам','confirmRating confirmNext'))
          : h('section',{class:'reviewRating'},
              choices,
              h('div',{class:'reviewNoteRow'},note,h('label',{class:'anonToggle reviewAnon',title:'Имя и аватар не будут показаны никому'},anonymous,'Анонимно')),
              h('div',{class:'confirmRow'},stayButton,nextButton),error));
    holder.replaceChildren(card);
    toFirst(); requestAnimationFrame(toFirst);
  }
  // «Подтвердить и дальше» opens the next work from its start: if the reader had scrolled
  // down to the comments, the new card's top -- its first photo -- comes back on screen.
  // Nothing moves when it is already there, and «Подтвердить» never moves the page.
  let card=null;
  function showCardTop() {
    if (!card || !card.getBoundingClientRect) return;
    const top=card.getBoundingClientRect().top;
    if (top<0) window.scrollTo(0,window.scrollY+top-12);
  }
  if (!initData()) holder.replaceChildren(telegramOnly());
  else {
    try { draw(await curatorRequest('queue'+(target ? '?target='+encodeURIComponent(target) : ''))); }
    catch(e) { holder.replaceChildren(emptyState(e.message),...(target ? [others()] : [])); }
  }
  return [h('div',{class:'reviewHead'},h('h1',{},'Оценить работы'),pending),
    h('p',{class:'muted reviewCriteria'},'Мастерство · подача · идея · впечатление'),holder,curatorRules()];
}

async function screenThemes() {
  document.title = `Тематические конкурсы · ${BRAND}`;
  const data = await load("/overview");
  const steps = [
    ["🗳", "Тему выбирает сообщество", "Вы предлагаете варианты — голосуем — выбираем следующую тему."],
    ["🎨", "Кидаете работу под тему", "С хэштегом конкурса. Красить новую не обязательно: подойдёт та самая минька из шкафа, которой вы гордитесь, — хоть пятилетней давности."],
    ["✅", "Голосуем за победителя", "Работы собираются в голосование в боте, как #итогинедели."],
    ["🏅", "Победителю — значок-ачивка", "Тематический значок появляется в профиле художника здесь, на Доске почёта."],
  ];
  const levels = [
    ["🌱", "Новичок?", "Есть конкурс для новичков."],
    ["🖌", "Покрасчик?", "Есть темы для покраса: аниме-покрас, миниатюра 32 мм и не только."],
    ["🗿", "Скульптор?", "Для вас тоже будет отдельный конкурс."],
  ];
  const themes = data.themes || [];
  return [
    h("h1", {}, "Тематические конкурсы"),
    h("p", {class: "lead"}, "Любимые всеми #итогинедели остаются как есть, а сверху — ещё одна движуха: конкурсы на тему, "
      + "где каждый может показать себя в своей специализации."),
    h("div", {class: "explain"}, steps.map(([e, t, p]) => h("div", {class: "step"}, h("div", {class: "e"}, e), h("h3", {}, t), h("p", {}, p)))),
    section("Участвовать можно на любом уровне", null, null,
      h("div", {class: "explain", style: "margin-top:0"}, levels.map(([e, t, p]) => h("div", {class: "step"}, h("div", {class: "e"}, e), h("h3", {}, t), h("p", {}, p))))),
    h("div", {class: "quote"}, "Примеры тем: лучший аниме-покрас · лучшая миниатюра 32 мм · лучший скульпт · лучший новичок · и ещё куча всего. "
      + "На старте — раз в неделю; дальше подстроим формат по активности."),
    themes.length
      ? section("Прошедшие конкурсы", "#/contests", "Вся хронология →", h("div", {class: "timeline"}, themes.map(contestBlock)))
      : section("Прошедшие конкурсы", null, null, emptyState("Первый тематический конкурс ещё впереди — тему выберем вместе 👀")),
    h("div", {class: "slogan"}, `${BRAND}, дальше — больше. Дальше — круче. Дальше — сильнее. 🔥`),
  ];
}

// ------------------------------------------------------------------- router
function routePath() {
  // Telegram appends ?tgWebAppData=... to an existing fragment path. Those
  // launch parameters belong to the SDK, never to the work token or navigation.
  // Split before decoding: escaped question marks inside a path stay path data.
  const path = location.hash.replace(/^#\/?/, "").split("?", 1)[0];
  return /^tgWebApp\w*=/.test(path) ? "" : decodeURIComponent(path);
}

const ROUTES = [
  [/^$/, IN_TELEGRAM ? () => screenProfile() : screenHome, IN_TELEGRAM ? "profile" : "hall"],
  [/^profile$/, () => screenProfile(), "profile"],
  [/^talk$/, screenTalk, "talk"],
  [/^hall$/, screenHome, "hall"],
  [/^rated$/, screenRated, "rated"],
  [/^curator(?:\/([^/]+))?$/, screenCurator, "curator"],
  [/^contests$/, screenContests, "contests"],
  [/^contest\/([A-Za-z0-9_.-]+)$/, screenContest, "contests"],
  [/^artists(?:\/(rating))?$/, screenArtists, "artists"],
  [/^artist\/([0-9a-z]+)$/, screenArtist, "artists"],
  [/^themes$/, screenThemes, "themes"],
];
let current = null;
const visited = [];   // the screens this visit has been through, for Telegram's back button
// The screen the app opens on, where Telegram's back button closes rather than goes back.
const isLanding = (path) => !path || (IN_TELEGRAM && path === "profile");

async function route() {
  const path = routePath();
  if (visited.length > 1 && visited[visited.length - 2] === path) visited.pop();
  else if (visited[visited.length - 1] !== path) visited.push(path);
  if (current !== null) scrolls.set(current, window.scrollY);
  current = path;
  const match = ROUTES.map(([re, fn, nav]) => [re.exec(path), fn, nav]).find(([m]) => m) || [[""], ROUTES[0][1], ROUTES[0][2]];
  const [m, fn, nav] = match;
  for (const link of document.querySelectorAll("#nav a")) {
    link.classList.toggle("on", link.dataset.r === nav);
    if (link.dataset.r === nav) link.scrollIntoView({block:"nearest",inline:"nearest"});
  }
  const telegram = tg();
  if (telegram && telegram.BackButton) isLanding(path) ? telegram.BackButton.hide() : telegram.BackButton.show();
  if (nav === "profile") app.replaceChildren(h("p", {class:"muted",role:"status"}, "Загрузка профиля…"));
  try {
    const nodes = await fn(...m.slice(1));
    if (current !== path) return;  // the reader moved on while this was loading
    app.replaceChildren(...[].concat(nodes).filter(Boolean));
  } catch (e) {
    if (current !== path) return;
    app.replaceChildren(h("div", {class: "empty"}, h("div", {class: "e"}, "😕"), h("p", {class: "error"}, e.message || "Ошибка."),
      h("a", {class: "more", href: "#/"}, "На главную")));
  }
  window.scrollTo(0, scrolls.get(path) || 0);
}

// ------------------------------------------------------------------- lightbox
const lb = document.getElementById("lb");
const strip = document.getElementById("lbStrip");
let lbList = [], lbIndex = 0, lbOpen = false, afterClose = null;
// The owner's edit block for a portfolio work (screenProfile's ownerTools), when the viewer
// was opened from their own profile; null everywhere else.
let lbTools = null;

function openContestWinner(contest) { openLightbox([contest.winner], 0); }

function openLightbox(list, index, tools = null) {
  lbList = list; lbIndex = index; lbTools = tools;
  // Shown before the work is drawn: a scroll position set on the hidden strip was ignored,
  // the browser then restored the previous work's, and a work opened on whichever photo
  // the last one had been left at -- the middle or the end instead of the first.
  lb.hidden = false;
  showWork(index);
  document.body.style.overflow = "hidden";
  if (!lbOpen) { lbOpen = true; history.pushState({lightbox: true}, "", location.href); }
  const telegram = tg();
  if (telegram && telegram.BackButton) telegram.BackButton.show();
  verticalSwipes(false);
}

// Telegram (7.7+) closes a Mini App on a downward swipe; in the viewer that swipe is the
// reader moving a zoomed photo, so it is switched off while the viewer is open.
function verticalSwipes(on) {
  const telegram = tg();
  try {
    if (telegram && telegram.isVersionAtLeast && telegram.isVersionAtLeast("7.7")) {
      on ? telegram.enableVerticalSwipes() : telegram.disableVerticalSwipes();
    }
  } catch (e) { /* an older client: nothing to switch */ }
}

// The viewer after the owner renamed or deleted the work it shows (screenProfile, which
// has already redrawn the page beneath): a deleted work closes it, a renamed one shows the
// new title.
function afterOwnerEdit(work, next, action) {
  if (!lbOpen || lbList[lbIndex] !== work) return;
  if (action === "delete") { closeLightbox(false); return; }
  const fresh = ((next.artist || {}).painted || []).find((w) => w.id === work.id);
  if (fresh) { work.title = fresh.title; showWork(lbIndex); }
}

function closeLightbox(fromHistory) {
  if (!lbOpen) return;
  lbOpen = false;
  zoomReset(false);
  strip.scrollLeft = 0;
  lb.hidden = true;
  document.body.style.overflow = "";
  strip.replaceChildren();
  closeComments();
  if (!fromHistory) history.back();
  verticalSwipes(true);
  const telegram = tg();
  if (telegram && telegram.BackButton && isLanding(routePath())) telegram.BackButton.hide();
}

function showWork(index) {
  closeComments();
  zoomReset(false);
  lbIndex = (index + lbList.length) % lbList.length;
  const work = lbList[lbIndex];
  const photos = (work.photos && work.photos.length) ? work.photos : [work.photo || work.thumb].filter(Boolean);
  strip.replaceChildren(...photos.map((url) => h("div", {class: "ph"}, h("img", {src: url, alt: work.author.name, draggable: "false"}))));
  strip.scrollLeft = 0;
  requestAnimationFrame(() => { if (lbList[lbIndex] === work && zoom.scale === 1) strip.scrollLeft = 0; });
  document.getElementById("lbCount").textContent =
    (lbList.length > 1 ? `Работа ${lbIndex + 1} из ${lbList.length}` : "") + (photos.length > 1 ? ` · ${photos.length} фото` : "");
  const where = work.curator_work ? ratingLabel(work) : [work.contest_title,
    work.medal ? [medal(work.medal), ` ${work.place} место`] : `${work.place} место`, votesLabel(work.votes)]
    .filter(Boolean).flatMap((part, i) => i ? [" · ", part] : [part]);
  const reacts = work.comment_key ? reactionRow(work) : null;
  document.getElementById("lbInfo").replaceChildren(...[
    reacts,
    h("div", {class: "lbWho"},
      avatar(work.author, "m"),
      h("div", {class: "txt"},
        SHARE ? h("span", {class: "n"}, work.author.name) : h("a", {class: "n", href: `#/artist/${work.author.key}`, onclick: (e) => {
          // Closed through history first, so the photo's own history entry is gone before the
          // profile's is added -- otherwise "back" from the profile lands on nothing.
          e.preventDefault(); afterClose = `#/artist/${work.author.key}`; closeLightbox(false);
        }}, work.author.name),
        h("div", {class: "sub"}, where),
        work.title ? h("div", {class: "n"}, work.title) : null,
        work.text ? h("div", {class: "cap"}, work.text) : null)),
    lbTools && work.curator_work ? lbTools(work) : null,
    work.comment_key ? inlineTalk(work) : null].filter(Boolean));
  const actions = document.getElementById("lbActions");
  actions.replaceChildren(...[work.post_url ? h("a", {class: "go", href: work.post_url, target: "_blank", rel: "noopener"}, "Пост ↗") : null].filter(Boolean));
  if (!SHARE && work.curator_work && initData()) {
    // An administrator also gets «🗑» for a #япокрасил work.
    isAdmin().then((yes) => {
      if (yes && lbList[lbIndex] === work && !actions.querySelector(".adminDelete")) actions.append(adminDeleteButton(work));
    });
  }
  if (reacts && initData() && work.my_reaction === undefined) {
    // Which one is yours: the counts came with the page, this alone needs the reader.
    const version = ++reactVersion;
    apiRequest("/api/reactions?work=" + encodeURIComponent(work.comment_key)).then((data) => {
      work.reactions = data.reactions; work.my_reaction = data.mine;
      if (version === reactVersion && reacts.isConnected) drawReactions(reacts, work);
    }).catch(() => { /* the counts already shown stay */ });
  }
  const many = lbList.length > 1 || photos.length > 1;
  document.getElementById("lbPrev").hidden = !many;
  document.getElementById("lbNext").hidden = !many;
}

// Whether the reader is one of the chat's administrators (or the owner), asked once per
// visit; a browser has nobody to ask about.
let adminAnswer = null;
function isAdmin() {
  if (!initData()) return Promise.resolve(false);
  if (!adminAnswer) adminAnswer = curatorRequest("admin").then((d) => !!d.admin).catch(() => { adminAnswer = null; return false; });
  return adminAnswer;
}

function adminDeleteButton(work) {
  const button = h("button", {class: "go adminDelete", type: "button", onclick: async () => {
    const what = work.title ? `«${work.title}»` : "эту работу";
    if (!window.confirm(`Удалить ${what} (${work.author.name}) с сайта? Она исчезнет из портфолио, оценок и статистики. Пост в Telegram и итоги конкурсов останутся.`)) return;
    button.disabled = true;
    try {
      await curatorRequest("admin/delete", {work_id: work.id});
      responses.clear();
      closeLightbox(false);
      route();   // the screen behind, without the work
    } catch (e) { window.alert(e.message); button.disabled = false; }
  }}, "🗑");
  button.setAttribute("aria-label", "Удалить работу");
  button.title = "Удалить работу";
  return button;
}

function step(direction) {
  // Through the photos of this work first, then on to the next work.
  zoomReset(false);
  const width = strip.clientWidth || 1;
  const page = Math.round(strip.scrollLeft / width);
  const pages = strip.children.length;
  if (page + direction >= 0 && page + direction < pages) strip.scrollTo({left: (page + direction) * width, behavior: "smooth"});
  else if (lbList.length > 1) showWork(lbIndex + direction);
}

// ------------------------------------------------------------------- zoom
// Pinch, double tap and drag on the viewer's photo, done by the page itself: Telegram's
// Android WebView has page zoom switched off, so a pinch there did nothing. The photo is
// scaled with a transform from its top-left corner (x, y: its shift, in pixels); while it
// is zoomed the strip stops scrolling, so one finger moves the photo instead of the work.
const MAX_ZOOM = 5, TAP_ZOOM = 2.5;
const zoom = {img: null, base: null, scale: 1, x: 0, y: 0, pinch: null, pan: null, drag: null, tap: null, touch: null};

function currentPhoto() {
  const cell = strip.children[Math.round(strip.scrollLeft / (strip.clientWidth || 1))];
  return cell ? cell.querySelector("img") : null;
}

function zoomApply(animate) {
  const img = zoom.img;
  if (!img) return;
  img.classList.toggle("zooming", !!animate);
  img.style.transform = zoom.scale > 1 ? `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.scale})` : "";
  strip.classList.toggle("zoomed", zoom.scale > 1);
}

function zoomReset(animate) {
  zoom.scale = 1; zoom.x = 0; zoom.y = 0;
  zoomApply(animate);
  zoom.img = null; zoom.base = null; zoom.pinch = null; zoom.pan = null; zoom.drag = null;
  strip.classList.remove("zoomed", "pinching");
}

// Which photo, and where it sits unzoomed (layout ignores transforms, so that stays put).
function zoomOn(img) {
  if (!img) return false;
  if (zoom.img !== img) { zoomReset(false); zoom.img = img; }
  if (zoom.scale === 1) zoom.base = img.getBoundingClientRect();
  return zoom.base.width > 0;
}

// No empty margin inside the screen: a photo smaller than the screen is centred, a larger
// one keeps its edges at or beyond the screen's.
function clampZoom() {
  const b = zoom.base, box = strip.getBoundingClientRect();
  const axis = (shift, start, size, from, to) => size <= to - from ? (from + to - size) / 2 - start
    : Math.min(from - start, Math.max(to - size - start, shift));
  zoom.x = axis(zoom.x, b.left, b.width * zoom.scale, box.left, box.right);
  zoom.y = axis(zoom.y, b.top, b.height * zoom.scale, box.top, box.bottom);
}

// Scale to `scale`, keeping the point of the photo that was under (fromX, fromY) at
// scale `from` and shift (x0, y0) under (toX, toY).
function zoomTo(scale, from, x0, y0, fromX, fromY, toX, toY, animate) {
  const b = zoom.base;
  const lx = (fromX - b.left - x0) / from, ly = (fromY - b.top - y0) / from;
  zoom.scale = Math.min(MAX_ZOOM, Math.max(1, scale));
  zoom.x = toX - b.left - lx * zoom.scale;
  zoom.y = toY - b.top - ly * zoom.scale;
  clampZoom();
  zoomApply(animate);
}

function toggleZoomAt(x, y) {
  if (zoom.scale > 1) { zoomReset(true); return; }
  if (!zoomOn(currentPhoto())) return;
  zoomTo(TAP_ZOOM, 1, 0, 0, x, y, x, y, true);
}

const touchDistance = (a, b) => Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
strip.addEventListener("touchstart", (e) => {
  if (e.touches.length === 2) {
    if (!zoomOn(currentPhoto())) return;
    const [a, b] = e.touches;
    strip.classList.add("pinching");
    zoom.pan = null; zoom.touch = null;
    zoom.pinch = {d: touchDistance(a, b) || 1, s: zoom.scale, x: zoom.x, y: zoom.y,
                  cx: (a.clientX + b.clientX) / 2, cy: (a.clientY + b.clientY) / 2};
    e.preventDefault();
  } else if (e.touches.length === 1) {
    const t = e.touches[0];
    zoom.touch = {x: t.clientX, y: t.clientY, moved: false};
    if (zoom.scale > 1) zoom.pan = {x: zoom.x - t.clientX, y: zoom.y - t.clientY};
  }
}, {passive: false});

strip.addEventListener("touchmove", (e) => {
  if (zoom.touch && e.touches.length === 1) {
    const t = e.touches[0];
    if (Math.hypot(t.clientX - zoom.touch.x, t.clientY - zoom.touch.y) > 10) zoom.touch.moved = true;
  }
  if (zoom.pinch && e.touches.length >= 2) {
    const [a, b] = e.touches, p = zoom.pinch;
    zoomTo(p.s * touchDistance(a, b) / p.d, p.s, p.x, p.y, p.cx, p.cy,
           (a.clientX + b.clientX) / 2, (a.clientY + b.clientY) / 2, false);
    e.preventDefault();
  } else if (zoom.pan && e.touches.length === 1) {
    const t = e.touches[0];
    zoom.x = zoom.pan.x + t.clientX; zoom.y = zoom.pan.y + t.clientY;
    clampZoom(); zoomApply(false);
    e.preventDefault();
  }
}, {passive: false});

strip.addEventListener("touchend", (e) => {
  if (zoom.pinch) {
    if (e.touches.length >= 2) return;
    zoom.pinch = null;
    strip.classList.remove("pinching");
    if (zoom.scale < 1.05) zoomReset(true);
    else if (e.touches.length === 1) { const t = e.touches[0]; zoom.pan = {x: zoom.x - t.clientX, y: zoom.y - t.clientY}; }
    zoom.tap = null;
    return;
  }
  if (e.touches.length) return;
  zoom.pan = null;
  const touch = zoom.touch;
  zoom.touch = null;
  if (!touch || touch.moved || e.changedTouches.length !== 1) { zoom.tap = null; return; }
  // A double tap zooms in where it lands, or back out.
  const t = e.changedTouches[0], now = Date.now(), last = zoom.tap;
  if (last && now - last.t < 320 && Math.hypot(t.clientX - last.x, t.clientY - last.y) < 40) {
    zoom.tap = null;
    e.preventDefault();   // no click after it: that would close the viewer
    toggleZoomAt(t.clientX, t.clientY);
  } else {
    zoom.tap = {t: now, x: t.clientX, y: t.clientY};
  }
}, {passive: false});
strip.addEventListener("touchcancel", () => {
  zoom.pinch = null; zoom.pan = null; zoom.touch = null;
  strip.classList.remove("pinching");
  if (zoom.scale < 1.05) zoomReset(false);
});

// A mouse: double click, ctrl + wheel (a trackpad's pinch), and dragging a zoomed photo.
strip.addEventListener("dblclick", (e) => {
  if (e.target.tagName !== "IMG") return;
  e.preventDefault();
  toggleZoomAt(e.clientX, e.clientY);
});
strip.addEventListener("wheel", (e) => {
  if (!e.ctrlKey) return;
  e.preventDefault();
  if (!zoomOn(currentPhoto())) return;
  zoomTo(zoom.scale * Math.exp(-e.deltaY * 0.01), zoom.scale, zoom.x, zoom.y, e.clientX, e.clientY, e.clientX, e.clientY, false);
  if (zoom.scale <= 1) zoomReset(false);
}, {passive: false});
strip.addEventListener("mousedown", (e) => {
  if (zoom.scale > 1 && e.button === 0) { zoom.drag = {x: zoom.x - e.clientX, y: zoom.y - e.clientY}; e.preventDefault(); }
});
window.addEventListener("mousemove", (e) => {
  if (!zoom.drag) return;
  zoom.x = zoom.drag.x + e.clientX; zoom.y = zoom.drag.y + e.clientY;
  clampZoom(); zoomApply(false);
});
window.addEventListener("mouseup", () => { zoom.drag = null; });
window.addEventListener("resize", () => { if (zoom.scale > 1) zoomReset(false); });

document.getElementById("lbClose").addEventListener("click", () => closeLightbox(false));
document.getElementById("lbPrev").addEventListener("click", () => step(-1));
document.getElementById("lbNext").addEventListener("click", () => step(1));
strip.addEventListener("click", (e) => {
  if (zoom.scale > 1) return;   // a tap on a zoomed photo is not "close"
  if (e.target === strip || e.target.classList.contains("ph")) closeLightbox(false);
});
document.addEventListener("keydown", (e) => {
  if (!lbOpen) { if (e.key === "Escape" && !sheet.hidden) closeComments(); return; }
  // Typing a comment: the arrows move the caret, not to the next work.
  if (e.target && /^(TEXTAREA|INPUT)$/.test(e.target.tagName)) { if (e.key === "Escape") closeComments(); return; }
  if (e.key === "Escape") sheet.hidden ? closeLightbox(false) : closeComments();
  else if (e.key === "ArrowLeft") step(-1);
  else if (e.key === "ArrowRight") step(1);
});
window.addEventListener("popstate", () => {
  if (lbOpen) closeLightbox(true);
  if (afterClose) { const target = afterClose; afterClose = null; location.hash = target; }
});
window.addEventListener("hashchange", () => { if (lbOpen) closeLightbox(true); closeComments(); if (!SHARE) route(); });

// ------------------------------------------------------------------- comments
// A sheet over the photo viewer. Anybody reads; a Telegram user writes. «Анонимно» starts
// off every time the sheet opens: a comment carries its author's name unless they say no.
const sheet = document.getElementById("lbSheet");
let sheetVersion = 0, sending = false;

function talkBadge(list, index, tools = null) {
  const work = list[index];
  if (!work || !work.comment_key || !work.comments) return null;
  return h("button", {class: "talk", type: "button", "aria-label": `Комментарии: ${work.comments}`, onclick: (e) => {
    e.stopPropagation(); openLightbox(list, index, tools); openComments(work);
  }}, `💬 ${work.comments}`);
}

function whenLabel(iso) {
  const d = parseDate(iso);
  if (!d) return "";
  const time = `${d.getHours()}:${String(d.getMinutes()).padStart(2, "0")}`;
  const today = new Date();
  if (d.toDateString() === today.toDateString()) return `сегодня, ${time}`;
  return `${d.getDate()} ${MONTHS_GEN[d.getMonth()]}${d.getFullYear() !== today.getFullYear() ? " " + d.getFullYear() : ""}, ${time}`;
}

const commentsRequest = (path, body) => apiRequest("/api/comments" + path, body);

async function apiRequest(path, body) {
  const signed = initData();
  if (body && !signed) throw new Error(NEEDS_TELEGRAM);
  const response = await fetch(PREFIX + path, {
    method: body ? "POST" : "GET", headers: {"Content-Type": "application/json", "X-Telegram-Init-Data": signed},
    body: body ? JSON.stringify({...body, init_data: signed}) : undefined, cache: "no-store"}).catch(() => {
      throw new Error("Нет соединения с сервером. Повторите попытку.");
    });
  let data;
  try { data = await response.json(); }
  catch (e) { throw new Error("Не удалось получить данные. Повторите попытку."); }
  if (!response.ok) throw new Error(response.status === 401 ? NEEDS_TELEGRAM : (data.error || "Не удалось загрузить комментарии."));
  return data;
}

// Under the photo, the comment field itself -- no «Обсудить» to tap first. Sending opens
// the work's comments, drawn from the answer (nothing asked twice); «💬 Комментарии · N»
// opens them without writing. A browser, with nobody signed in, only reads.
function inlineTalk(work) {
  const link = h("button", {class: "linkBtn talkLink", type: "button", hidden: !work.comments,
    onclick: () => openComments(work)}, `💬 Комментарии · ${work.comments || 0}`);
  if (!initData()) return work.comments ? h("div", {class: "lbTalk lbTalkMeta"}, link) : null;
  const text = h("textarea", {rows: "1", maxlength: "1000", placeholder: "Написать комментарий…", "aria-label": "Комментарий",
    oninput: () => { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight + 2, 120) + "px"; }});
  const anonymous = h("input", {type: "checkbox"});
  const error = h("p", {class: "error", role: "alert"});
  const send = h("button", {class: "lbSend", type: "submit", "aria-label": "Отправить комментарий"}, "➤");
  let busy = false;
  return h("form", {class: "lbTalk", onsubmit: async (e) => {
    e.preventDefault();
    if (busy || !text.value.trim()) return;
    busy = true; send.disabled = true; error.textContent = "";
    try {
      const data = await commentsRequest("", {work: work.comment_key, text: text.value, anonymous: anonymous.checked === true});
      responses.clear();   // the cards' counts are stale now
      text.value = ""; text.style.height = "";
      work.comments = data.count;
      if (lbList[lbIndex] === work) openComments(work, data);
    } catch (err) { error.textContent = err.message; }
    finally { busy = false; send.disabled = false; }
  }},
    h("div", {class: "lbTalkRow"}, text, send),
    h("div", {class: "lbTalkMeta"}, h("label", {class: "anonToggle", title: "Имя и аватар не будут показаны никому"}, anonymous, "Анонимно"), link),
    error);
}

function closeComments() {
  sheetVersion++;
  sending = false;
  if (!sheet) return;
  sheet.hidden = true;
  sheet.replaceChildren();
}

function openComments(work, answer) {
  if (!work.comment_key) return;
  closeComments();
  const ctx = {work, version: sheetVersion,
    list: h("div", {class: "sheetList", "aria-live": "polite"}, h("p", {class: "muted"}, "Загрузка комментариев…")),
    title: h("b", {}, "Комментарии"), error: h("p", {class: "error", role: "alert"})};
  sheet.replaceChildren(
    h("div", {class: "sheetHead"}, ctx.title,
      h("button", {class: "lbBtn", type: "button", "aria-label": "Закрыть комментарии", onclick: closeComments}, "✕")),
    ctx.list, commentForm(ctx));
  sheet.hidden = false;
  if (answer) { drawComments(ctx, answer); return; }   // just posted: the answer is the list
  commentsRequest("?work=" + encodeURIComponent(work.comment_key))
    .then((data) => { if (liveComments(ctx)) drawComments(ctx, data); })
    .catch((e) => {
      if (ctx.version !== sheetVersion) return;
      ctx.list.replaceChildren(h("p", {class: "error"}, e.message),
        h("button", {class: "chip", type: "button", onclick: () => openComments(work)}, "Повторить"));
    });
}

// A comment list is either the viewer's sheet or drawn inline (the rating card), which
// outlives the sheet's version and shows only the newest few until asked for all.
const liveComments = (ctx) => ctx.inline || ctx.version === sheetVersion;

function drawComments(ctx, data) {
  ctx.work.comments = data.count;
  const link = document.querySelector("#lbInfo .talkLink");
  if (link && lbList[lbIndex] === ctx.work) { link.textContent = `💬 Комментарии · ${data.count}`; link.hidden = !data.count; }
  ctx.title.textContent = data.count ? `Комментарии · ${data.count}` : "Комментарии";
  const shown = ctx.limit && data.comments.length > ctx.limit ? data.comments.slice(-ctx.limit) : data.comments;
  ctx.list.replaceChildren(...(shown.length ? [
      shown.length < data.comments.length ? h("button", {class: "linkBtn moreComments", type: "button",
        onclick: () => { ctx.limit = 0; drawComments(ctx, data); }}, `Показать все (${data.comments.length})`) : null,
      ...shown.map((c) => commentItem(ctx, c))].filter(Boolean)
    : [h("p", {class: "muted"}, ctx.inline ? "Комментариев пока нет." : "Комментариев пока нет — напишите первый.")]));
  if (!ctx.inline) ctx.list.scrollTop = ctx.list.scrollHeight;
}

function commentItem(ctx, c) {
  const a = c.author;
  const name = a.anonymous ? (c.mine ? "Аноним (вы)" : "Аноним") : a.name;
  const who = a.telegram ? h("a", {class: "n", href: a.telegram, target: "_blank", rel: "noopener"}, name) : h("span", {class: "n"}, name);
  const remove = c.can_delete ? h("button", {class: "linkBtn", type: "button", onclick: async () => {
    if (!window.confirm(c.mine ? "Удалить ваш комментарий?" : "Удалить чужой комментарий как администратор?")) return;
    remove.disabled = true; ctx.error.textContent = "";
    try {
      const data = await commentsRequest("/delete", {work: ctx.work.comment_key, id: c.id});
      responses.clear();   // the cards' counts are stale now
      if (liveComments(ctx)) drawComments(ctx, data);
    } catch (e) { ctx.error.textContent = e.message; remove.disabled = false; }
  }}, "Удалить") : null;
  return h("div", {class: "comment"},
    a.anonymous ? h("span", {class: "ava s anon"}, "?") : avatar(a, "s"),
    h("div", {class: "body"}, h("div", {class: "meta"}, who, h("span", {}, whenLabel(c.created_at)), remove),
      h("div", {class: "text"}, c.text)));
}

function commentForm(ctx) {
  if (!initData()) {
    return h("div", {class: "sheetForm"}, h("p", {class: "muted"}, "Писать комментарии можно из Telegram — откройте доску через бота."),
      BOT ? h("a", {class: "chip", href: `https://t.me/${BOT}?start=hall`, target: "_blank", rel: "noopener"}, "Открыть бота") : null);
  }
  const text = h("textarea", {rows: "1", maxlength: "1000", placeholder: "Написать комментарий…", "aria-label": "Комментарий",
    oninput: () => { text.style.height = "auto"; text.style.height = Math.min(text.scrollHeight + 2, 140) + "px"; }});
  const anonymous = h("input", {type: "checkbox"});
  const send = h("button", {class: "confirmRating sheetSend", type: "submit"}, "Отправить");
  return h("form", {class: "sheetForm", onsubmit: async (e) => {
    e.preventDefault();
    if (sending || !text.value.trim()) return;
    sending = true; send.disabled = true; ctx.error.textContent = "";
    try {
      const data = await commentsRequest("", {work: ctx.work.comment_key, text: text.value, anonymous: anonymous.checked === true});
      responses.clear();   // the cards' counts are stale now
      if (!liveComments(ctx)) return;
      text.value = ""; text.style.height = "";
      drawComments(ctx, data);
    } catch (err) { ctx.error.textContent = err.message; }
    finally { sending = false; send.disabled = false; }
  }}, text,
    h("div", {class: "sheetRow"},
      h("label", {class: "anonToggle", title: "Имя и аватар не будут показаны никому"}, anonymous, "Анонимно"), send),
    ctx.error);
}

// ------------------------------------------------------------------- reactions
// As in a Telegram chat: chips with counts under the photo, yours highlighted. A tap on
// yours takes it back, a tap on another gives that one instead (one each, as without
// Premium); «🙂+» opens the whole set, 🍌 first.
let reactVersion = 0, reacting = false;

function reactBadge(work) {
  const given = (work && work.reactions) || [];
  if (!given.length) return null;
  const total = given.reduce((sum, r) => sum + r.count, 0);
  return h("span", {class: "reacts", "aria-label": `Реакций: ${total}`}, `${given.slice(0, 3).map((r) => r.emoji).join("")} ${total}`);
}

function reactionRow(work) {
  const row = h("div", {class: "lbReacts"});
  drawReactions(row, work);
  return row;
}

function drawReactions(row, work, error) {
  const mine = work.my_reaction || null;
  row.replaceChildren(...[
    ...(work.reactions || []).map((r) => h("button", {class: "react" + (r.emoji === mine ? " mine" : ""), type: "button",
      "aria-pressed": String(r.emoji === mine), "aria-label": `${r.emoji} ${r.count}`, onclick: () => giveReaction(work, r.emoji, row)},
      h("span", {class: "e"}, r.emoji), h("span", {}, String(r.count)))),
    h("button", {class: "react add", type: "button", "aria-label": "Поставить реакцию", onclick: () => openReactionPicker(work, row)}, "🙂+"),
    error ? h("p", {class: "error", role: "alert"}, error) : null,
  ].filter(Boolean));
}

async function giveReaction(work, emoji, row) {
  if (!initData()) { openTelegramOnlySheet("Реакции", "Реакции ставят в Telegram."); return; }
  if (reacting) return;
  reacting = true;
  row.querySelectorAll("button").forEach((b) => { b.disabled = true; });
  let error = null;
  try {
    const data = await apiRequest("/api/reactions", {work: work.comment_key, emoji});
    work.reactions = data.reactions; work.my_reaction = data.mine;
    responses.clear();   // the cards' badges are stale now
  } catch (e) { error = e.message; }
  finally {
    reacting = false;
    if (row.isConnected) drawReactions(row, work, error);
  }
}

function openTelegramOnlySheet(title, what) {
  closeComments();
  sheet.replaceChildren(
    h("div", {class: "sheetHead"}, h("b", {}, title),
      h("button", {class: "lbBtn", type: "button", "aria-label": "Закрыть", onclick: closeComments}, "✕")),
    h("div", {class: "sheetList"}, telegramOnly(what)));
  sheet.hidden = false;
}

function openReactionPicker(work, row) {
  if (!initData()) { openTelegramOnlySheet("Реакции", "Реакции ставят в Telegram."); return; }
  closeComments();
  sheet.replaceChildren(
    h("div", {class: "sheetHead"}, h("b", {}, "Реакция"),
      h("button", {class: "lbBtn", type: "button", "aria-label": "Закрыть", onclick: closeComments}, "✕")),
    h("div", {class: "reactGrid", role: "group", "aria-label": "Реакции"}, REACTIONS.map((emoji) =>
      h("button", {type: "button", class: emoji === work.my_reaction ? "mine" : null, "aria-label": emoji,
        onclick: () => { closeComments(); giveReaction(work, emoji, row); }}, emoji))));
  sheet.hidden = false;
}

// «Комментарии»: what other people wrote under the reader's works, newest first. A tap on
// a work opens it in the photo viewer with its comments, ready for an answer. What is new
// since the last visit is marked; that is remembered per device only.
const TALK_SEEN = "hall_talk_seen";

function workLabel(work) {
  if (work.title) return work.title;
  if (work.curator_work) return `#япокрасил · ${dayLabel(work.posted_at)}`;
  return [work.contest_badge, work.contest_title, work.contest_week ? weekLabel(work.contest_week) : ""].filter(Boolean).join(" ");
}

function inboxItem(c, work, list, fresh) {
  const open = () => { openLightbox(list, list.indexOf(work)); openComments(work); };
  const label = workLabel(work);
  return h("article", {class: "inboxItem" + (fresh ? " fresh" : "")},
    h("button", {class: "inboxThumb", type: "button", "aria-label": `Открыть работу: ${label}`, onclick: open}, picture(work.thumb, label)),
    h("div", {class: "inboxBody"},
      h("button", {class: "inboxWork", type: "button", onclick: open}, label),
      h("div", {class: "meta"}, h("b", {}, c.author.anonymous ? "Аноним" : c.author.name), h("span", {}, whenLabel(c.created_at)),
        fresh ? h("span", {class: "tag fresh"}, "новый") : null,
        work.post_url ? h("a", {class: "more", href: work.post_url, target: "_blank", rel: "noopener"}, "Пост ↗") : null),
      h("div", {class: "text"}, c.text)));
}

async function screenTalk() {
  document.title = `Комментарии · ${BRAND}`;
  const holder = h("div", {"aria-live": "polite"});
  function draw(data) {
    const list = [...new Set(data.comments.map((c) => c.work))].map((key) => data.works[key]).filter(Boolean);
    let seen = null;
    try { seen = localStorage.getItem(TALK_SEEN); } catch (e) { /* private mode: nothing is marked */ }
    const items = data.comments.filter((c) => data.works[c.work])
      .map((c) => inboxItem(c, data.works[c.work], list, seen !== null && c.id > +seen));
    holder.replaceChildren(...[
      items.length ? h("div", {class: "inbox"}, items)
        : emptyState("Под вашими работами пока нет комментариев. Они появятся здесь, как только кто-нибудь напишет."),
      data.count > data.comments.length ? h("p", {class: "hint"}, `Показаны последние ${data.comments.length} из ${data.count}.`) : null,
    ].filter(Boolean));
    try { if (data.comments.length) localStorage.setItem(TALK_SEEN, String(Math.max(+seen || 0, data.comments[0].id))); }
    catch (e) { /* not remembered: everything stays unmarked */ }
  }
  async function reload() {
    if (!initData()) { holder.replaceChildren(telegramOnly()); return; }
    holder.replaceChildren(h("p", {class: "muted"}, "Загрузка комментариев…"));
    try {
      draw(await commentsRequest("/mine"));
    } catch (e) {
      holder.replaceChildren(emptyState(e.message),
        ...(initData() ? [h("button", {class: "chip", onclick: reload}, "Повторить")] : []),
        ...(BOT ? [h("a", {class: "chip", href: `https://t.me/${BOT}?start=hall`}, "Открыть Telegram-бота")] : []));
    }
  }
  await reload();
  return [h("h1", {}, "Комментарии к моим работам"),
    h("p", {class: "lead"}, "Что пишут под вашими работами. Нажмите на работу, чтобы открыть её и ответить."), holder];
}

// ------------------------------------------------------------------- boot
// As soon as Telegram's script is in -- not on window "load", which also waits for every
// picture on the page. The page never waits for it: everything but these calls works without.
function bootTelegram() {
  const telegram = tg();
  if (!telegram) return;
  try {
    telegram.ready();
    telegram.expand();
    // Opened straight onto an inner page there is no screen of ours to go back to, and
    // history.back() would do nothing -- so that case goes to the front page instead.
    if (telegram.BackButton) telegram.BackButton.onClick(() => {
      if (lbOpen || visited.length > 1) history.back(); else location.hash = "#/";
    });
    if (!isLanding(routePath()) && telegram.BackButton) telegram.BackButton.show();
  } catch (e) { /* an old client without these is still a browser */ }
}
if (window.Telegram && window.Telegram.WebApp) bootTelegram();
else document.getElementById("tgsdk").addEventListener("load", bootTelegram);
if (SHARE) {
  document.body.classList.add("shareMode");
  const brand = document.querySelector(".brand");
  brand.removeAttribute("href");
  brand.replaceChildren(h("span", {class: "cup"}, "🎨"), " Портфолио");
  document.getElementById("footer").textContent = `Портфолио художника · ${BRAND}`;
  screenShare();
} else {
  if (BOT) {
    document.getElementById("footer").replaceChildren(
      `Доска почёта ${BRAND}. Голосование и конкурсы — в боте `,
      h("a", {href: `https://t.me/${BOT}?start=vote`, target: "_blank", rel: "noopener"}, "@" + BOT), ".");
  }
  route();
}
</script>
</body>
</html>
"""
