"""hall_web.py -- the Hall of Fame site at /hall, mounted on the voting server.

Public and read-only. Each screen gets only what it draws; the disk is read in a worker
thread; pictures and avatars are served only for what is actually in the hall.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hall_of_fame
import hall_web
import vote_web
import voting
from tests.async_case import AsyncTestCase

CHAT = "Chat"
P = hall_web.ROUTE_PREFIX


def _contest(contest_id, rows, hashtag=voting.CONTEST_HASHTAG, title="", badge="", when="2026-10-01"):
    """rows: (entry id, author id, name, votes), in place order -- each with one photo."""
    return hall_of_fame.Contest(
        contest_id=contest_id, entry=CHAT, hashtag=hashtag, title=title, badge=badge,
        closed_at=f"{when}T18:00:00+00:00", voters=12,
        works=[hall_of_fame.Work(entry_id=e, place=i, votes=v, author_id=a, author_name=n,
                                 author_username=f"user{a}" if a else None, text=f"работа {e}",
                                 message_id=int(e), photos=[f"{e}_0.jpg", f"{e}_1.jpg"], thumb=f"t_{e}_0.jpg")
               for i, (e, a, n, v) in enumerate(rows, start=1)],
    )


class HallApiTests(AsyncTestCase):
    async def asyncSetUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        root = Path(self._temporary.name)
        self._patchers = [
            patch("voting._voting_dir", return_value=root / "voting"),
            patch("hall_of_fame._hall_dir", return_value=root / "hall"),
        ]
        for patcher in self._patchers:
            patcher.start()
        hall_of_fame._cache.clear()

        for contest in (
            _contest("2026-W39", [("1", 1, "Аня", 5), ("2", 2, "Боря", 3), ("3", 3, "Вера", 0)], when="2026-09-27"),
            _contest("2026-W40", [("4", 1, "Аня", 7), ("5", 2, "Боря", 6)], when="2026-10-04"),
            _contest("2026-W40-abcdef", [("6", 2, "Боря", 4), ("7", 1, "Аня", 1)],
                     hashtag="#аниме", title="Лучший аниме-покрас", badge="🌸", when="2026-10-05"),
            _contest("2026-W41", [("8", 3, "Вера", 0)], when="2026-10-06"),   # nobody voted
        ):
            hall_of_fame.save_contest(contest)
            media = hall_of_fame.media_dir(CHAT, contest.contest_id)
            media.mkdir(parents=True, exist_ok=True)
            for work in contest.works:
                for name in work.photos + [work.thumb]:
                    (media / name).write_bytes(b"jpeg")

        self.avatar_requests = []
        self.avatar_fails = set()

        async def avatar(user_id):
            self.avatar_requests.append(user_id)
            if user_id in self.avatar_fails:
                raise RuntimeError("telegram is down")
            return b"face" if user_id != 2 else None

        self.chat_lookups = 0

        async def chat():
            self.chat_lookups += 1
            return "echx_chat", -1001234

        app = vote_web.create_app(
            SimpleNamespace(telegram_bot_token="x"), CHAT, lambda user: False, log=lambda *_: None,
            attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None, avatar=avatar, chat=chat,
                                             bot_username="echx_bot"),
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        for patcher in self._patchers:
            patcher.stop()
        hall_of_fame._cache.clear()
        self._temporary.cleanup()

    async def _json(self, path, status=200):
        response = await self.client.get(P + path)
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    # ---- screens ------------------------------------------------------------------------

    async def test_the_front_page_has_the_winners_the_best_artists_and_the_themes(self):
        data = await self._json("/api/overview")
        self.assertEqual(data["stats"], {"contests": 4, "works": 8, "artists": 3, "themes": 1})
        # Newest first, and a contest nobody voted in has no winner to show.
        self.assertEqual([c["id"] for c in data["latest"]], ["2026-W40-abcdef", "2026-W40", "2026-W39"])
        self.assertEqual(data["latest"][0]["winner"]["author"]["name"], "Боря")
        self.assertEqual([a["name"] for a in data["artists"]], ["Аня", "Боря", "Вера"])
        self.assertEqual([c["title"] for c in data["themes"]], ["Лучший аниме-покрас"])
        self.assertEqual(data["bot"], "echx_bot")
        # The front page carries podiums, never a contest's whole field or its captions.
        for contest in data["latest"]:
            self.assertNotIn("entries", contest)
            for work in contest["podium"]:
                self.assertNotIn("text", work)
                self.assertNotIn("photos", work)

    async def test_the_chronology_lists_every_contest_with_its_podium(self):
        data = await self._json("/api/contests")
        self.assertEqual([c["id"] for c in data["contests"]],
                         ["2026-W41", "2026-W40-abcdef", "2026-W40", "2026-W39"])
        first = data["contests"][-1]
        self.assertEqual([w["place"] for w in first["podium"]], [1, 2])  # third had no votes
        self.assertEqual((first["works"], first["voters"], first["week"], first["badge"]), (3, 12, "2026-W39", "🏆"))
        self.assertEqual(data["contests"][1]["badge"], "🌸")
        self.assertIsNone(data["contests"][0]["winner"])

    async def test_a_contest_page_has_every_work_with_its_photos_and_post(self):
        data = (await self._json("/api/contests/2026-W39"))["contest"]
        self.assertEqual([w["id"] for w in data["entries"]], ["1", "2", "3"])
        work = data["entries"][0]
        self.assertEqual(work["photos"], [f"{P}/media/2026-W39/1_0.jpg", f"{P}/media/2026-W39/1_1.jpg"])
        self.assertEqual(work["thumb"], f"{P}/media/2026-W39/t_1_0.jpg")
        self.assertEqual(work["post_url"], "https://t.me/echx_chat/1")
        self.assertEqual(work["author"]["avatar"], f"{P}/avatar/1")
        self.assertEqual(work["author"]["telegram"], "https://t.me/user1")
        self.assertTrue(work["winner"])
        # Where the chat is is asked of the bot once, not per request.
        await self._json("/api/contests/2026-W40")
        await self._json("/api/artists/1")
        self.assertEqual(self.chat_lookups, 1)

    async def test_an_unknown_contest_or_artist_is_a_404(self):
        await self._json("/api/contests/2026-W01", status=404)
        await self._json("/api/artists/999", status=404)
        for path in ("/api/contests/..%2f..", "/api/artists/../x", "/api/artists/abc"):
            with self.subTest(path=path):
                response = await self.client.get(P + path)
                self.assertEqual(response.status, 404)

    async def test_an_artist_page_has_every_work_and_every_badge(self):
        data = (await self._json("/api/artists/1"))["artist"]
        self.assertEqual((data["rank"], data["wins"], data["podiums"], data["works"], data["votes"]), (1, 2, 3, 3, 13))
        self.assertEqual((data["gold"], data["silver"], data["bronze"]), (2, 1, 0))
        self.assertEqual([w["contest"] for w in data["entries"]], ["2026-W40-abcdef", "2026-W40", "2026-W39"])
        self.assertEqual(data["entries"][0]["contest_title"], "Лучший аниме-покрас")
        self.assertEqual(data["badges"], [
            {"badge": "🏆", "title": "Итоги недели", "weekly": True, "kind": "weekly", "count": 2,
             "contests": ["2026-W40", "2026-W39"]},
        ])
        boria = (await self._json("/api/artists/2"))["artist"]
        self.assertEqual([(b["badge"], b["title"], b["count"]) for b in boria["badges"]],
                         [("🌸", "Лучший аниме-покрас", 1)])

    async def test_an_artist_page_shows_how_the_points_add_up(self):
        data = (await self._json("/api/artists/1"))["artist"]
        # Two golds and a silver, and three contests entered.
        self.assertEqual(data["points"], 2 * 12 + 6 + 3)
        self.assertEqual(data["score"], {
            "points": 33,
            "medals": [{"medal": 1, "monthly": False, "count": 2, "each": 12, "points": 24},
                       {"medal": 2, "monthly": False, "count": 1, "each": 6, "points": 6}],
            "contests": 3,
            "participation": 3,
        })
        # Вера never took a medal -- a nought third, a contest nobody voted in -- and still scores.
        vera = (await self._json("/api/artists/3"))["artist"]
        self.assertEqual((vera["points"], vera["score"]["medals"], vera["score"]["contests"]), (2, [], 2))

    async def test_the_artist_list_is_the_whole_leaderboard(self):
        data = await self._json("/api/artists")
        self.assertEqual([(a["rank"], a["key"], a["points"]) for a in data["artists"]],
                         [(1, "1", 33), (2, "2", 27), (3, "3", 2)])
        # The rows draw the points, not their breakdown: that is the artist page's.
        for artist in data["artists"]:
            self.assertNotIn("entries", artist)
            self.assertNotIn("score", artist)
        self.assertEqual(data["scoring"], {"medal": [12, 6, 4], "monthly": [18, 9, 6], "participation": 1})

    async def test_the_front_page_explains_the_points(self):
        data = await self._json("/api/overview")
        self.assertEqual(data["scoring"], hall_web.scoring_rules())
        self.assertEqual([a["points"] for a in data["artists"]], [33, 27, 2])
        self.assertNotIn("score", data["artists"][0])

    # ---- pictures -------------------------------------------------------------------------

    async def test_photos_are_served_and_nothing_outside_the_hall_is(self):
        response = await self.client.get(f"{P}/media/2026-W39/1_0.jpg")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), b"jpeg")
        voting._voting_dir().mkdir(parents=True, exist_ok=True)
        (voting._voting_dir() / "secret.json").write_text("{}")
        for path in ("/media/2026-W39/..%2F..%2F..%2Fvoting%2Fsecret.json", "/media/2026-W39/none.jpg",
                     "/media/..%2F/1_0.jpg"):
            with self.subTest(path=path):
                self.assertEqual((await self.client.get(P + path)).status, 404)

    async def test_an_avatar_is_served_only_for_somebody_in_the_hall_and_cached(self):
        first = await self.client.get(f"{P}/avatar/1")
        self.assertEqual((first.status, await first.read()), (200, b"face"))
        await self.client.get(f"{P}/avatar/1")
        self.assertEqual(self.avatar_requests, [1])
        self.assertEqual((await self.client.get(f"{P}/avatar/777")).status, 404)   # not in the hall
        self.assertEqual(self.avatar_requests, [1])
        self.assertEqual((await self.client.get(f"{P}/avatar/2")).status, 404)     # has no photo

    async def test_a_failed_avatar_fetch_is_retried_next_time(self):
        self.avatar_fails.add(3)
        self.assertEqual((await self.client.get(f"{P}/avatar/3")).status, 503)
        self.avatar_fails.clear()
        self.assertEqual((await self.client.get(f"{P}/avatar/3")).status, 200)
        self.assertEqual(self.avatar_requests, [3, 3])

    # ---- the page -------------------------------------------------------------------------

    async def test_the_page_is_served_with_its_prefix(self):
        response = await self.client.get(P)
        self.assertEqual(response.status, 200)
        page = await response.text()
        self.assertIn(f'const PREFIX = "{P}"', page)
        self.assertNotIn("__PREFIX__", page)
        self.assertNotIn("__BRAND__", page)

    async def test_a_stalled_hall_read_does_not_hold_up_the_ballot(self):
        """The hall is read on a worker thread: a snapshot stuck on a slow disk costs that
        one request, never the event loop the ballots are served from."""
        reached, release = threading.Event(), threading.Event()
        original = hall_of_fame.snapshot

        def stalled(entry):
            reached.set()
            release.wait(5)
            return original(entry)

        with patch("hall_of_fame.snapshot", stalled):
            stuck = asyncio.ensure_future(self.client.get(f"{P}/api/overview"))
            try:
                self.assertTrue(await asyncio.to_thread(reached.wait, 5))
                other = await asyncio.wait_for(self.client.get(f"{vote_web.ROUTE_PREFIX}/api/public"), timeout=5)
                self.assertEqual(other.status, 200)
                self.assertFalse(stuck.done())
            finally:
                release.set()
            self.assertEqual((await asyncio.wait_for(stuck, timeout=5)).status, 200)


class EmptyHallTests(AsyncTestCase):
    async def test_an_empty_hall_answers_with_nothing_rather_than_failing(self):
        with tempfile.TemporaryDirectory() as root, \
                patch("hall_of_fame._hall_dir", return_value=Path(root) / "hall"):
            hall_of_fame._cache.clear()
            app = vote_web.create_app(SimpleNamespace(telegram_bot_token="x"), CHAT, lambda u: False,
                                      log=lambda *_: None,
                                      attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None))
            async with TestClient(TestServer(app)) as client:
                data = await (await client.get(f"{P}/api/overview")).json()
                self.assertEqual(data["stats"], {"contests": 0, "works": 0, "artists": 0, "themes": 0})
                self.assertEqual((data["latest"], data["artists"], data["themes"]), ([], [], []))
                contests = await (await client.get(f"{P}/api/contests")).json()
                self.assertEqual(contests, {"contests": []})
            hall_of_fame._cache.clear()


class PostLinkTests(unittest.TestCase):
    def test_a_private_supergroup_links_by_its_number_and_a_basic_group_not_at_all(self):
        async def run(answer):
            app = {hall_web._CHAT_CACHE_KEY: {}, hall_web._LOG_KEY: lambda *_: None}

            async def chat():
                return answer

            app[hall_web._CHAT_KEY] = chat
            return await hall_web._link_base(SimpleNamespace(app=app))

        self.assertEqual(asyncio.run(run(("echx", None))), "https://t.me/echx")
        self.assertEqual(asyncio.run(run((None, -1001234))), "https://t.me/c/1234")
        self.assertIsNone(asyncio.run(run((None, -1234))))


class HeroPhotoTests(unittest.TestCase):
    """The latest winner is shown whole: a tall miniature photo cut to a fixed frame lost
    its top and bottom on the front page."""

    def test_the_winners_photo_is_never_cropped_to_a_frame(self):
        page = hall_web.PAGE_HTML
        rule = re.search(r"\.heroPic img\.main \{([^}]*)\}", page).group(1)
        self.assertNotIn("object-fit: cover", rule)
        self.assertIn("max-width: 100%", rule)
        self.assertIn("height: auto", rule)
        hero = re.search(r"\.heroPic \{([^}]*)\}", page).group(1)
        self.assertNotIn("aspect-ratio", hero)
        # The full photo, not the square cover cut from it.
        self.assertIn("const heroPhoto = win.photo || win.thumb;", page)

    def test_the_podium_sits_under_the_winner_not_at_the_bottom_of_the_card(self):
        page = hall_web.PAGE_HTML
        self.assertNotIn("margin-top: auto", re.search(r"\.podiumMini \{([^}]*)\}", page).group(1))
        self.assertIn("align-self: start", re.search(r"\.heroInfo \{([^}]*)\}", page).group(1))


class LeaderboardLayoutTests(unittest.TestCase):
    def test_rows_can_shrink_to_a_narrow_phone(self):
        """A grid column is as wide as its longest name unless told otherwise, and on a
        360px phone that pushed the bronze column off the screen."""
        for name in ("board", "timeline", "podiumMini"):
            with self.subTest(name=name):
                rule = re.search(rf"\.{name} \{{([^}}]*)\}}", hall_web.PAGE_HTML).group(1)
                self.assertIn("minmax(0, 1fr)", rule)

    def test_the_latest_winner_fits_a_phone_whatever_the_podium_names(self):
        """The same for the front page's winner: one long name on the podium made the
        photo and its card wider than the phone, and the overflow was cut off at the edge."""
        wide, narrow = re.findall(r"\.hero \{([^}]*)\}", hall_web.PAGE_HTML)
        self.assertIn("grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr)", wide)
        self.assertIn("grid-template-columns: minmax(0, 1fr)", narrow)

    def test_every_row_shows_all_three_medals(self):
        for medal in ('medalCount(medal(1), artist.gold', 'medalCount(medal(2), artist.silver', 'medalCount(medal(3), artist.bronze'):
            self.assertIn(medal, hall_web.PAGE_HTML)

    def test_every_row_shows_its_points_and_the_boards_explain_them(self):
        page = hall_web.PAGE_HTML
        row = page[page.index("function artistRow"):page.index("function contestMeta")]
        self.assertIn("artist.points", row)
        self.assertIn("scoringHint(data.scoring)", page[page.index("async function screenHome"):page.index("function themesTeaser")])
        self.assertIn("scoringHint(data.scoring)", page[page.index("async function screenArtists"):page.index("async function screenArtist(")])
        self.assertIn("scoreBreakdown(artist.score)", page[page.index("async function screenArtist("):page.index("async function screenThemes")])


class MonthlyRoundPayloadTests(unittest.TestCase):
    """A monthly round is its own kind: not counted among the thematic contests, and its
    winner shown with the round's medal, which the page draws instead of the place's."""

    def setUp(self):
        week = _contest("2026-W27", [("1", 1, "Аня", 9), ("2", 2, "Боря", 5)], when="2026-07-08")
        bronze = _contest("2026-07-bronze", [("3", 2, "Боря", 28), ("4", 1, "Аня", 17)],
                          hashtag=hall_of_fame.MONTHLY_HASHTAG, title="Работа месяца · июль · Бронза",
                          badge="🥉", when="2026-08-01")
        bronze.tier = 3
        self.hall = hall_of_fame.build_hall([week, bronze])

    def test_it_is_neither_weekly_nor_thematic(self):
        overview = hall_web.overview_payload(self.hall, P)
        self.assertEqual(overview["stats"]["themes"], 0)
        self.assertEqual(overview["themes"], [])
        kinds = {c["id"]: c["kind"] for c in hall_web.contests_payload(self.hall, P)["contests"]}
        self.assertEqual(kinds, {"2026-W27": "weekly", "2026-07-bronze": "monthly"})

    def test_its_winner_alone_takes_the_rounds_medal(self):
        (summary,) = [c for c in hall_web.contests_payload(self.hall, P)["contests"] if c["id"] == "2026-07-bronze"]
        self.assertEqual([(w["author"]["name"], w["place"], w["medal"]) for w in summary["podium"]], [("Боря", 1, 3)])
        # The card still shows the round's places, not one lonely winner beside empty slots.
        self.assertEqual([(w["author"]["name"], w["place"], w["medal"]) for w in summary["top"]],
                         [("Боря", 1, 3), ("Аня", 2, None)])
        for work in summary["top"]:
            self.assertNotIn("text", work)
            self.assertNotIn("photos", work)
        entries = hall_web.contest_payload(self.hall, P, "2026-07-bronze", None)["contest"]["entries"]
        self.assertEqual([(w["medal"], w["podium"]) for w in entries], [(3, True), (None, False)])
        week = hall_web.contest_payload(self.hall, P, "2026-W27", None)["contest"]["entries"]
        self.assertEqual([w["medal"] for w in week], [1, 2])

    def test_the_medal_table_and_badges_follow_it(self):
        borya = hall_web.artist_payload(self.hall, P, "2", None)["artist"]
        self.assertEqual((borya["gold"], borya["silver"], borya["bronze"]), (0, 1, 1))
        self.assertEqual([(b["badge"], b["title"], b["kind"]) for b in borya["badges"]],
                         [("🥉", "Работа месяца · июль · Бронза", "monthly")])
        anya = hall_web.artist_payload(self.hall, P, "1", None)["artist"]
        self.assertEqual((anya["gold"], anya["silver"], anya["bronze"]), (1, 0, 0))   # 2nd in the round: nothing

    def test_the_months_bronze_is_scored_as_the_months(self):
        borya = hall_web.artist_payload(self.hall, P, "2", None)["artist"]["score"]
        self.assertEqual([(m["medal"], m["monthly"], m["each"]) for m in borya["medals"]], [(2, False, 6), (3, True, 6)])
        self.assertEqual(borya["points"], 6 + 6 + 2)


class PageScriptSyntaxTests(unittest.TestCase):
    """One broken literal and the page opens blank while every route still answers 200."""

    def test_router_separates_telegram_launch_parameters_from_paths(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        source = hall_web.PAGE_HTML.split('function routePath() {', 1)[1].split('const ROUTES =', 1)[0]
        script = r'''
const assert=require('node:assert/strict');
const location={hash:''};
''' + '\nfunction routePath() {' + source + r'''
const target='curator/cw_0123456789abcdef_-9223372036854775808';
for (const [hash,path] of [
  ['#/'+target,target],
  ['#/'+target+'?tgWebAppData=query_id%3Dtest%26user%3D%7B%7D&tgWebAppVersion=8.0',target],
  ['#tgWebAppData=query_id%3Dtest&tgWebAppVersion=8.0',''],
  ['#/contest/week?tgWebAppData=query_id%3Dtest','contest/week'],
  ['#/'+target+'=tampered',target+'=tampered'],
  ['#/'+target+'%3Ftampered?tgWebAppData=query_id%3Dtest',target+'?tampered']
]) {
  location.hash=hash;
  assert.equal(routePath(),path);
}
'''
        result = subprocess.run([node, '-e', script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_private_requests_report_network_and_invalid_response_errors(self):
        node=shutil.which('node')
        if not node:
            self.skipTest('node is not available')
        source=hall_web.PAGE_HTML.split('async function curatorRequest(',1)[1].split('\nasync function screenRated()',1)[0]
        script=r'''const assert=require('node:assert/strict');
const PREFIX='/hall',NEEDS_TELEGRAM='Откройте доску почёта через кнопку в Telegram-боте.';
let fetch,signed='signed';
const initData=()=>signed;
'''+ '\nasync function curatorRequest('+source+r'''
(async()=>{
  // A browser has no signed user: the private screens answer at once, with no request
  // and nothing to wait for (telegram.org's script may never arrive).
  signed='';let calls=0;
  fetch=async()=>{calls++;return {ok:true,json:async()=>({works:[]})};};
  await assert.rejects(curatorRequest('profile'),/Откройте доску почёта через кнопку в Telegram-боте/);
  await assert.rejects(curatorRequest('queue'),/Откройте доску почёта через кнопку в Telegram-боте/);
  assert.equal(calls,0);
  await curatorRequest('gallery?month=2026-12');
  assert.equal(calls,1);
  signed='signed';
  fetch=async()=>{throw Error('Failed to fetch');};
  await assert.rejects(curatorRequest('profile'),/Нет соединения с сервером/);
  fetch=async()=>({ok:false,status:500,json:async()=>{throw Error('Unexpected token');}});
  await assert.rejects(curatorRequest('profile'),/Не удалось получить данные/);
  fetch=async()=>({ok:false,status:401,json:async()=>({error:'no initData'})});
  await assert.rejects(curatorRequest('profile'),/Откройте доску почёта через кнопку в Telegram-боте/);
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result=subprocess.run([node,'-e',script],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_profile_ui_reuses_post_state_blocks_double_submit_and_preserves_errors(self):
        node=shutil.which('node')
        if not node:
            self.skipTest('node is not available')
        source=hall_web.PAGE_HTML.split('async function screenProfile() {',1)[1].split('\nasync function screenCurator(',1)[0]
        script=r'''
const assert=require('node:assert/strict');
class Element {
  constructor(tag,attrs,children) {this.tag=tag;Object.assign(this,attrs);this.children=children.flat(Infinity);}
  replaceChildren(...children) {this.children=children.map(x=>x instanceof Element?x:String(x));}
  querySelectorAll(tags) {return this.children.filter(x=>x instanceof Element).flatMap(x=>[...(tags.split(',').includes(x.tag)?[x]:[]),...x.querySelectorAll(tags)]);}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs,children.filter(x=>x!==null && x!==false));
// The public artist page, with the owner's tools under each portfolio card.
let pages=[];
const artistPage=(artist,tools)=>{pages.push([artist,tools]);return [h('section',{},artist.painted.map(w=>h('article',{},w.title,tools(w))))];};
const emptyState=t=>h('p',{},t),initData=()=>'signed';
const BRAND='Test',BOT='bot',document={},window={confirm:()=>true},responses=new Map();
const data=title=>({title_max_length:60,artist:{name:'Author',painted:[{id:'100',title}],entries:[]}});
let calls=[],results=[data('')];
const curatorRequest=async(path,body)=>{calls.push([path,body]);return await results.shift();};
// The photo viewer, which shows these tools, follows each change (afterOwnerEdit).
const edits=[],afterOwnerEdit=(work,next,action)=>edits.push([work.id,action,next.artist.painted[0].title]);
const flush=()=>new Promise(resolve=>setImmediate(resolve));
'''+'\nasync function screenProfile() {'+source+r'''
(async()=>{
  const nodes=await screenProfile(),root=h('main',{},nodes),holder=nodes[0];
  assert.equal(nodes.length,1);
  assert.equal(pages.length,1);
  assert.equal(typeof pages[0][1],'function');   // the owner's page carries the tools
  assert.equal(root.querySelectorAll('details').length,1);
  assert(!holder.children.includes('null'));
  root.querySelectorAll('input')[0].value='<b>Title</b>';
  let resolve;
  results=[new Promise(r=>resolve=r)];
  const form=root.querySelectorAll('form')[0];
  form.onsubmit({preventDefault(){}});
  form.onsubmit({preventDefault(){}});
  assert.equal(calls.length,2);
  assert(root.querySelectorAll('button,input').every(x=>x.disabled));
  resolve(data('<b>Title</b>'));await flush();
  assert.equal(calls.length,2); // GET + one POST, with no refresh request
  assert.equal(pages.length,2); // redrawn from the POST's own answer
  assert.deepEqual(edits,[['100','rename','<b>Title</b>']]);  // and the viewer told
  assert(!holder.children.includes('null'));
  assert(root.querySelectorAll('button,input').every(x=>!x.disabled));
  results=[Promise.resolve().then(()=>{throw Error('Save failed');})];
  root.querySelectorAll('input')[0].value='Keep input';
  root.querySelectorAll('form')[0].onsubmit({preventDefault(){}});await flush();
  assert.equal(root.querySelectorAll('input')[0].value,'Keep input');
  assert.equal(root.querySelectorAll('p').find(x=>x.role==='alert').textContent,'Save failed');
  assert(root.querySelectorAll('button,input').every(x=>!x.disabled));
  window.confirm=()=>false;
  root.querySelectorAll('button').find(x=>x.children.includes('Удалить работу')).onclick();
  assert.equal(calls.length,3); // cancel sends nothing
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result=subprocess.run([node,'-e',script],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_curator_target_ui_uses_post_state_and_clears_initial_link(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        source = hall_web.PAGE_HTML.split('async function screenCurator(target) {',1)[1].split('\nasync function screenThemes()',1)[0]
        script = r'''
const assert=require('node:assert/strict');
class Element {
  constructor(tag,attrs,children) { this.tag=tag; this.style={}; this.value=''; Object.assign(this,attrs); this.children=children.flat(Infinity).filter(x=>x!==null); }
  append(child) { this.children.push(child); }
  replaceChildren(...children) { this.children=children.flat(Infinity); }
  setAttribute(key,value) { this[key]=value; }
  querySelector(tag) { return this.querySelectorAll(tag)[0]; }
  querySelectorAll(tag) { return this.children.filter(x=>x instanceof Element).flatMap(x=>[...(x.tag===tag?[x]:[]),...x.querySelectorAll(tag)]); }
  addEventListener() {}
  scrollIntoView() {}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs,children);
const avatar=()=>null,dayLabel=()=>'',curatorRules=()=>null,emptyState=text=>h('p',{},text),initData=()=>'signed',telegramOnly=()=>null,drawComments=()=>{},commentForm=()=>h('form',{}),reactionRow=()=>h('div',{class:'lbReacts'}),requestAnimationFrame=fn=>fn();
const MEDAL_NAMES={1:'Золото',2:'Серебро',3:'Бронза'},medal=p=>['','🥇','🥈','🥉'][p]||'';
const document={},BRAND='test',responses=new Map(),location={pathname:'/hall',search:''};
let current='',visited=[],replaced='',calls=[],results=[];
const history={state:null,replaceState:(s,t,url)=>replaced=url};
const curatorRequest=async(path,body)=>{ calls.push([path,body]); return results.shift(); };
const work=id=>({id,author:{name:'Artist',key:'100'},photos:['photo.jpg'],posted_at:'2026-12-01'});
''' + '\nasync function screenCurator(target) {' + source + r'''
(async()=>{
  results=[{pending:null,work:work('target'),target_state:'ready'},{pending:1,work:work('next')}];
  let nodes=await screenCurator('cw_token');
  let root=h('main',{},nodes);
  // The medals, the comment field and both buttons share the one bar pinned to the bottom.
  let bar=root.querySelectorAll('section').find(x=>x.class==='reviewRating');
  assert.equal(bar.querySelectorAll('button').filter(x=>x['data-level']!==undefined).length,4);
  const byClass=(el,name)=>el.querySelectorAll('button').find(x=>(x.class||'').split(' ').includes(name));
  const stay=byClass(bar,'confirmStay'), next=byClass(bar,'confirmNext');
  assert.equal(stay.children.join(''),'Подтвердить');
  assert.equal(next.children.join(''),'Подтвердить и дальше');
  assert(stay.disabled && next.disabled);
  bar.querySelectorAll('button').find(x=>x['data-level']===8).onclick();
  assert(!stay.disabled && !next.disabled);
  // The comment field goes with the medal, in the one request; «…и дальше» opens the next.
  const note=bar.querySelectorAll('textarea')[0];
  note.value='Красиво'; note.oninput();
  // The reader had swiped this work to its last photo; the next one starts on its first.
  root.querySelectorAll('div').find(x=>x.class==='reviewPhotos').scrollLeft=800;
  await next.onclick();
  assert.deepEqual(calls,[['queue?target=cw_token',undefined],['queue',{work_id:'target',level:8,comment:{text:'Красиво',anonymous:false}}]]);
  const strip=h('main',{},nodes).querySelectorAll('div').find(x=>x.class==='reviewPhotos');
  assert.equal(strip.scrollLeft,0);
  strip.scrollLeft=500; strip.children[0].onload();     // a photo arriving puts it back on the first
  assert.equal(strip.scrollLeft,0);
  assert.equal(replaced,'/hall#/curator');
  assert.equal(current,'curator');
  // «Подтвердить» keeps the work: its reactions and a comment form, then «Следующая работа».
  calls=[];
  results=[{pending:3,work:work('next'),target_state:'rated',level:6,comments:{count:0,comments:[]},reactions:{reactions:[],mine:null}},
           {pending:3,work:work('third')}];
  root=h('main',{},nodes);
  bar=root.querySelectorAll('section').find(x=>x.class==='reviewRating');
  bar.querySelectorAll('button').find(x=>x['data-level']===6).onclick();
  await byClass(bar,'confirmStay').onclick();
  assert.deepEqual(calls,[['queue',{work_id:'next',level:6,stay:true}]]);
  bar=root.querySelectorAll('section').find(x=>x.class==='reviewRating');
  assert(JSON.stringify(bar.children).includes('"✅ Оценка сохранена: ","🥈"," Серебро"'));
  assert.equal(bar.querySelectorAll('form').length,1);
  assert(root.querySelectorAll('div').some(x=>x.class==='lbReacts'));
  const onward=bar.querySelectorAll('button').find(x=>x.children.includes('Следующая работа →'));
  await onward.onclick();
  assert.deepEqual(calls[1],['queue',undefined]);
  // Not a member of Папка художников: the reason and the way in, no medals.
  calls=[];
  results=[{pending:2,work:work('blocked'),rate_block:'Голосовать могут только участники',join_url:'https://t.me/papkahudojnicov'}];
  root=h('main',{},await screenCurator());
  const blockedBar=root.querySelectorAll('section').find(x=>x.class==='reviewRating');
  assert(!blockedBar.querySelectorAll('button').some(x=>x['data-level']!==undefined));
  assert(JSON.stringify(blockedBar.children).includes('Голосовать могут только участники'));
  assert(blockedBar.querySelectorAll('a').some(x=>x.href==='https://t.me/papkahudojnicov'));
  for (const state of ['self','rated','unavailable']) {
    calls=[];replaced='';
    results=[{pending:null,work:state==='unavailable'?null:work('target'),target_state:state}, {pending:0,work:null}];
    root=h('main',{},await screenCurator('cw_token'));
    assert(!root.querySelectorAll('button').some(x=>(x.class||'').includes('confirmStay')));
    await root.querySelectorAll('button').find(x=>x.children.includes('К остальным работам')).onclick();
    assert.deepEqual(calls,[['queue?target=cw_token',undefined],['queue',undefined]]);
    assert.equal(replaced,'/hall#/curator');
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result = subprocess.run([node, '-e', script],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_the_hall_opens_on_the_readers_profile_in_telegram_and_on_the_hall_in_a_browser(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        launch = hall_web.PAGE_HTML.split('// ------------------------------------------------------------------- launch', 1)[1].split("// Telegram's script defines WebApp", 1)[0]
        router = hall_web.PAGE_HTML.split('// ------------------------------------------------------------------- router', 1)[1].split('// ------------------------------------------------------------------- lightbox', 1)[0]
        script = r"""
const assert=require('node:assert/strict');
const [hash, expected] = JSON.parse(process.argv[1]);
const location={hash, search:''};
// No telegram.org script at all: whatever it would know comes from the fragment.
const window={scrollY:0,scrollTo(){}}, scrolls=new Map();
let back='unset';
const tg=()=>({BackButton:{show(){back='shown';},hide(){back='hidden';}}});
const links=['profile','hall','contests'].map(r=>({dataset:{r},on:false,classList:{toggle(_,v){this.owner.on=v;}},scrollIntoView(){}}));
links.forEach(l=>l.classList.owner=l);
const document={querySelectorAll:()=>links};
let shown=null;
const app={replaceChildren(...nodes){shown=nodes.join('');}}, h=(tag,attrs,text)=>text;
const screenProfile=()=>'profile-screen',screenHome=()=>'hall-screen',screenRated=()=>'',screenCurator=()=>'',screenTalk=()=>'',
  screenContests=()=>'',screenContest=()=>'',screenArtists=()=>'',screenArtist=()=>'',screenThemes=()=>'';
""" + launch + router + r"""
route().then(()=>{
  assert.equal(shown, expected.screen);
  assert.equal(links.find(l=>l.on).dataset.r, expected.nav);
  assert.equal(back, 'hidden');               // the screen it opens on has nowhere to go back to
  assert.equal(isLanding('profile'), expected.screen==='profile-screen');
}).catch(e=>{console.error(e);process.exitCode=1;});
"""
        signed = 'query_id%3Dq%26user%3D%257B%2522id%2522%253A7%257D%26hash%3Dabc'
        for hash, expected in [
            (f'#tgWebAppData={signed}&tgWebAppVersion=8.0&tgWebAppPlatform=ios', {'screen': 'profile-screen', 'nav': 'profile'}),
            ('', {'screen': 'hall-screen', 'nav': 'hall'}),
            ('#/', {'screen': 'hall-screen', 'nav': 'hall'}),
        ]:
            with self.subTest(hash=hash[:20]):
                result = subprocess.run([node, '-e', script, json.dumps([hash, expected])],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_my_profile_is_the_first_tab_and_the_hall_keeps_its_own(self):
        nav = re.search(r'<nav class="nav" id="nav">(.*?)</nav>', hall_web.PAGE_HTML, re.S).group(1)
        self.assertEqual(re.findall(r'data-r="([a-z]*)"', nav)[:3], ['profile', 'talk', 'hall'])
        self.assertIn('href="#/hall"', nav)
        self.assertIn('class="brand" href="#/hall"', hall_web.PAGE_HTML)

    def test_the_next_work_cannot_open_halfway_down(self):
        """The next work's photos loading made the page grow under the reader, and the
        browser's scroll anchoring then kept the old position: the work opened halfway down.
        The strip has a fixed height and the card is not an anchor."""
        self.assertIn('.reviewHolder {scroll-margin-top:8px;overflow-anchor:none}', hall_web.PAGE_HTML)
        strip = re.search(r'\.reviewPhotos \{([^}]*)\}', hall_web.PAGE_HTML).group(1)
        self.assertIn('height:min(58vh,640px)', strip)
        self.assertIn('@media(max-width:640px) {.reviewPhotos {height:46vh}}', hall_web.PAGE_HTML)
        card = hall_web.PAGE_HTML.split('async function screenCurator(target) {', 1)[1].split('async function screenThemes()', 1)[0]
        self.assertIn('if (!stay) showCardTop();', card)
        self.assertNotIn('scrollIntoView', card)

    def test_the_medal_bar_can_stick(self):
        """overflow-x: hidden on <body> made it a scroll container that never scrolls, so
        nothing inside could ever stick -- the medal bar scrolled away with the photo."""
        self.assertIn('@supports (overflow-x: clip) { html, body { overflow-x: clip; } }', hall_web.PAGE_HTML)
        rule = re.search(r'\.reviewRating \{([^}]*)\}', hall_web.PAGE_HTML).group(1)
        self.assertIn('position:sticky', rule)
        self.assertIn('bottom:0', rule)

    def test_the_page_is_valid_javascript(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not available to parse the page")
        scripts = re.findall(r"<script>(.*?)</script>", hall_web.PAGE_HTML, re.S)
        self.assertEqual(len(scripts), 1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
            handle.write(scripts[0].replace("__PREFIX__", P).replace("__BRAND__", "ЕЧХ"))
            path = handle.name
        try:
            result = subprocess.run([node, "--check", path], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            os.unlink(path)


def _image(width, height, orientation=None, color="teal"):
    import io
    from PIL import Image

    stream = io.BytesIO()
    image = Image.new("RGB", (width, height), color)
    if orientation:
        exif = Image.Exif()
        exif[0x0112] = orientation
        image.save(stream, format="JPEG", exif=exif)
    else:
        image.save(stream, format="JPEG")
    return stream.getvalue()


class PortfolioMosaicTests(AsyncTestCase):
    """The artist page's portfolio: a two-column mosaic of whole works -- each with an
    uncropped preview, made on its first request, and its proportions in the payload."""

    async def asyncSetUp(self):
        import curator

        self._temporary = tempfile.TemporaryDirectory()
        root = Path(self._temporary.name)
        self._patchers = [
            patch("voting._voting_dir", return_value=root / "voting"),
            patch("hall_of_fame._hall_dir", return_value=root / "hall"),
            patch("stats._stats_dir", return_value=root / "stats"),
        ]
        for patcher in self._patchers:
            patcher.start()
        hall_of_fame._cache.clear()
        hall_of_fame._photo_size.cache_clear()
        curator.initialize(CHAT)
        for work_id, image in (("100", _image(300, 900)), ("101", _image(2000, 1000)),
                               ("102", _image(400, 200, orientation=6))):
            curator.add_work(CHAT, work_id=work_id, author_id=100, name="Аня", username="anya",
                             text="#япокрасил", posted_at=f"2026-11-0{int(work_id) - 99}T12:00:00+00:00",
                             message_id=int(work_id), images=[(f"c_{work_id}.jpg", image)])
        self.media = hall_of_fame.media_dir(CHAT, "curator")
        # Portfolio work 100's own post won a weekly contest; 101's took no medal.
        contest = hall_of_fame.Contest(
            contest_id="2026-W45", entry=CHAT, hashtag=voting.CONTEST_HASHTAG, closed_at="2026-11-08T18:00:00+00:00",
            voters=9, works=[
                hall_of_fame.Work(entry_id="100", place=1, votes=6, author_id=100, author_name="Аня",
                                  author_username="anya", message_id=100, photos=["e_100.jpg"]),
                hall_of_fame.Work(entry_id="300", place=2, votes=3, author_id=3, author_name="Вера",
                                  message_id=300, photos=["e_300.jpg"]),
                hall_of_fame.Work(entry_id="101", place=4, votes=0, author_id=100, author_name="Аня",
                                  author_username="anya", message_id=101, photos=["e_101.jpg"]),
            ])
        hall_of_fame.save_contest(contest)
        contest_media = hall_of_fame.media_dir(CHAT, "2026-W45")
        contest_media.mkdir(parents=True, exist_ok=True)
        for name in ("e_100.jpg", "e_300.jpg", "e_101.jpg"):
            (contest_media / name).write_bytes(_image(600, 400))
        hall_of_fame._cache.clear()
        app = vote_web.create_app(
            SimpleNamespace(telegram_bot_token="x"), CHAT, lambda user: False, log=lambda *_: None,
            attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None),
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        for patcher in self._patchers:
            patcher.stop()
        hall_of_fame._cache.clear()
        self._temporary.cleanup()

    def _artist(self):
        return hall_web.artist_payload(hall_of_fame.snapshot(CHAT), P, "100", None, entry=CHAT)["artist"]

    def _painted(self):
        return {w["id"]: w for w in self._artist()["painted"]}

    def test_a_portfolio_work_whose_post_took_a_medal_says_so(self):
        painted = self._painted()
        self.assertEqual(painted["100"]["win"], {"medal": 1, "place": 1, "weekly": True,
                                                 "title": hall_of_fame.snapshot(CHAT).contests[0].label()})
        self.assertNotIn("win", painted["101"])          # fourth place is no win
        self.assertFalse([w for w in painted.values() if "message_id" in w])
        # The client's page calls the weekly contest what a stranger would.
        share = hall_web.share_payload(hall_of_fame.snapshot(CHAT), P, "100", CHAT)["artist"]
        won = next(w for w in share["painted"] if w["id"] == "100")
        self.assertEqual(won["win"]["title"], hall_web.CLIENT_WEEKLY_TITLE)

    def test_contest_works_get_their_uncropped_preview_too(self):
        entries = {w["id"]: w for w in self._artist()["entries"]}
        self.assertEqual(entries["100"]["preview"], f"{P}/media/2026-W45/w_e_100.jpg")
        self.assertEqual((entries["100"]["w"], entries["100"]["h"]), (600, 400))
        self.assertEqual((entries["100"]["place"], entries["100"]["votes"], entries["100"]["medal"]), (1, 6, 1))

    def test_the_comments_inbox_carries_no_post_ids(self):
        works = hall_web.inbox_payload(hall_of_fame.snapshot(CHAT), P, 100, None, CHAT)["works"]
        self.assertFalse([w for w in works.values() if "message_id" in w])

    def test_each_portfolio_work_carries_its_uncropped_preview_and_proportions(self):
        painted = self._painted()
        self.assertEqual(painted["100"]["preview"], f"{P}/media/curator/w_c_100.jpg")
        self.assertEqual((painted["100"]["w"], painted["100"]["h"]), (300, 900))
        self.assertEqual((painted["101"]["w"], painted["101"]["h"]), (2000, 1000))
        # As shown: a photo its camera stored sideways is reported upright.
        self.assertEqual((painted["102"]["w"], painted["102"]["h"]), (200, 400))
        # Nothing is made until somebody asks for it.
        self.assertFalse(list(self.media.glob("w_*")))

    def test_the_other_galleries_get_no_previews(self):
        import curator

        works = curator.gallery(CHAT, P, None, month="all")["works"] + curator.gallery(CHAT, P, None, author=100)["works"]
        self.assertTrue(works)
        self.assertFalse([w for w in works if "preview" in w or "w" in w])

    async def test_a_preview_is_the_whole_photo_made_once_on_its_first_request(self):
        from io import BytesIO
        from PIL import Image

        sizes = {}
        for name in ("w_c_100.jpg", "w_c_101.jpg", "w_c_102.jpg"):
            response = await self.client.get(f"{P}/media/curator/{name}")
            self.assertEqual(response.status, 200)
            sizes[name] = Image.open(BytesIO(await response.read())).size
        self.assertEqual(sizes, {
            "w_c_100.jpg": (300, 900),    # never enlarged, never cropped to a square
            "w_c_101.jpg": (800, 400),    # down to PREVIEW_WIDTH, proportions kept
            "w_c_102.jpg": (200, 400),    # turned upright
        })
        made = (self.media / "w_c_101.jpg").stat().st_mtime_ns
        self.assertEqual((await self.client.get(f"{P}/media/curator/w_c_101.jpg")).status, 200)
        self.assertEqual((self.media / "w_c_101.jpg").stat().st_mtime_ns, made)
        self.assertFalse(list(self.media.glob("*.tmp")))

    async def test_only_a_preview_of_an_existing_photo_is_made(self):
        for name in ("w_missing.jpg", "w_w_c_100.jpg", "w_t_c_100.jpg", "w_..jpg"):
            self.assertEqual((await self.client.get(f"{P}/media/curator/{name}")).status, 404, name)
        self.assertFalse(list(self.media.glob("w_*")))


class MosaicLayoutScriptTests(unittest.TestCase):
    def test_tiles_go_to_the_shorter_column_whole_and_without_a_frame(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        source = hall_web.PAGE_HTML.split('function mosaic(works, {tools, sub} = {}) {', 1)[1].split('\nfunction curatorRules() {', 1)[0]
        script = r'''
const assert=require('node:assert/strict');
class Element {
  constructor(tag,attrs,children){this.tag=tag;this.attrs=attrs||{};this.children=children.flat(Infinity);this.listeners={};}
  append(...c){this.children.push(...c.filter(x=>x!==null&&x!==undefined));}
  addEventListener(type,fn){this.listeners[type]=fn;}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs,children.filter(x=>x!==null&&x!==undefined&&x!==false));
const picture=()=>h('div',{class:'noPic'});
const talkBadge=()=>null, reactBadge=()=>null, opened=[], openLightbox=(...a)=>opened.push(a);
const medal=p=>p===1?'🥇':p===2?'🥈':p===3?'🥉':'';
const plural=(n,a,b,c)=>{const m=n%10,t=n%100;return `${n} ${m===1&&t!==11?a:m>=2&&m<=4&&(t<12||t>14)?b:c}`;};
const votesLabel=n=>plural(n,'голос','голоса','голосов');
let SHARE='';
''' + '\nfunction mosaic(works, {tools, sub} = {}) {' + source + r'''
const work=(id,w,h,extra)=>Object.assign({id,curator_work:true,ratings:2,author:{name:'A'},thumb:`t_${id}`,preview:`w_${id}`,w,h},extra);
const text=el=>el.children.map(c=>c instanceof Element?text(c):String(c)).join('');
const caption=tile=>tile.children[0].children.find(c=>c.attrs.class==='mcap').children.map(c=>[c.attrs.class,text(c)]);
const works=[work('tall',100,300),work('a',100,100),work('b',100,100),work('c',100,100),work('d',100,100)];
const [left,right]=mosaic(works);
assert.equal(left.attrs.class,'mcol');
const ids=col=>col.children.map(t=>t.children[0].children[0].attrs.src);
assert.deepEqual(ids(left),['w_tall','w_d']);       // the tall one fills the left column...
assert.deepEqual(ids(right),['w_a','w_b','w_c']);  // ...as three squares fill the right
const pic=left.children[0].children[0];
assert.equal(left.children[0].tag,'figure');
assert.equal(pic.attrs.class,'mpic');
assert.equal(pic.attrs.style,'aspect-ratio:100/300');
// At the bottom edge: the title, the contest medal its post took, the score and the votes.
const rated=mosaic([work('r',4,5,{title:'Дракон',rating:{score:8.4,medal:1,ratings:7},
  win:{medal:1,place:1,title:'Конкурс недели'}})])[0].children[0];
assert.deepEqual(caption(rated),[['mt','Дракон'],['mw','🥇 1 место · Конкурс недели'],['ms','🥇 8.4 · 7 голосов']]);
assert.deepEqual(caption(mosaic([work('u',1,1)])[0].children[0]),[['ms','2 из 5 голосов']]);
// A contest work: its contest, its medal and place, its votes; off the podium, just the place.
const sub=w=>`🏆 ${w.contest_title}`;
const gold=mosaic([work('g',1,1,{curator_work:false,place:1,medal:1,votes:12,contest_title:'Итоги'})],{sub})[0].children[0];
assert.deepEqual(caption(gold),[['mt','🏆 Итоги'],['mw','🥇 1 место'],['ms','12 голосов']]);
const fourth=mosaic([work('f',1,1,{curator_work:false,place:4,medal:null,votes:1,contest_title:'Итоги'})],{sub})[0].children[0];
assert.deepEqual(caption(fourth),[['mt','🏆 Итоги'],['ms','4 место · 1 голос']]);
const img=rated.children[0].children[0];
img.listeners.error();
assert.equal(img.src,'t_r');
// The owner's edit block is not under the tile: the photo viewer gets it, opened from the tile.
const tools=w=>h('details',{class:'ownerEdit'});
const owned=mosaic([work('o',1,1)],{tools})[0].children[0];
assert.equal(owned.children.length,1);
owned.children[0].attrs.onclick();
assert.equal(opened.at(-1)[2],tools);
mosaic([work('p',1,1)])[0].children[0].children[0].attrs.onclick();
assert.equal(opened.at(-1)[2],undefined);
// No proportions known: no fixed shape, and still the tile.
assert.equal(mosaic([work('x')])[0].children[0].children[0].attrs.style,null);
'''
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_medals_are_medals_again_and_bananas_are_one_switch_away(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        page = hall_web.PAGE_HTML
        start = page.index('const BANANAS = false;')
        end = page.index('\n}\n', page.index('function medal(place) {')) + 3
        prelude = r'''
const assert=require('node:assert/strict');
const h=(tag,attrs,...children)=>({tag,attrs,children});
'''
        script = prelude + page[start:end] + r'''
assert.deepEqual([1,2,3].map(medal),['🥇','🥈','🥉']);
assert.deepEqual(MEDAL_NAMES,{1:'Золото',2:'Серебро',3:'Бронза'});
assert.equal(medal(4),'');
assert.equal(medal(null),'');
'''
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        # The bananas are still there behind the switch.
        bananas = prelude + page[start:end].replace('const BANANAS = false;', 'const BANANAS = true;') + r'''
assert.deepEqual([1,2,3].map(p=>[medal(p).attrs.class,medal(p).children.join(''),medal(p).attrs['aria-label']]),[
  ['banana b1','🍌','Золотой банан'],['banana b2','🍌','Серебряный банан'],['banana b3','🍌','Бронзовый банан']]);
'''
        result = subprocess.run([node, '-e', bananas], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Every medal goes through medal(): none is written out, and none sits in a string.
        body = page[page.index('<script'):]
        for emoji in ('🥇', '🥈', '🥉'):
            self.assertEqual(body.count(emoji), 1, emoji)          # MEDAL_EMOJI alone
        self.assertNotIn('${medal(', page)
        self.assertNotIn('/ 10', body)

    def test_the_owner_edits_a_work_from_the_photo_viewer(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        page = hall_web.PAGE_HTML
        show = page[page.index('function showWork(index) {'):page.index('\n// Whether the reader is one of')]
        self.assertIn('lbTools && work.curator_work ? lbTools(work) : null', show)
        after = page[page.index('function afterOwnerEdit('):page.index('\nfunction closeLightbox(')]
        script = r'''
const assert=require('node:assert/strict');
let lbOpen=true,lbIndex=0,shown=[],closed=[];
const work={id:'7',title:'Старое'},other={id:'8',title:'Другое'};
let lbList=[work];
const showWork=i=>shown.push([i,lbList[i].title]),closeLightbox=f=>{closed.push(f);lbOpen=false;};
''' + after + r'''
afterOwnerEdit(work,{artist:{painted:[{id:'7',title:'Новое'}]}},'rename');
assert.deepEqual(shown,[[0,'Новое']]);
afterOwnerEdit(other,{artist:{painted:[]}},'delete');     // not the work on screen: nothing
assert.deepEqual(closed,[]);
afterOwnerEdit(work,{artist:{painted:[]}},'delete');
assert.deepEqual(closed,[false]);
afterOwnerEdit(work,{artist:{painted:[]}},'delete');      // already closed: nothing more
assert.deepEqual(closed,[false]);
'''
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_artist_pages_draw_the_portfolio_as_the_mosaic(self):
        for start, end in (('function artistPage(artist, ownerTools) {', '\nfunction ratingLabel('),
                           ('function clientPortfolio(artist) {', '\nasync function screenShare(')):
            body = hall_web.PAGE_HTML.split(start, 1)[1].split(end, 1)[0]
            self.assertEqual(body.count('h("div", {class: "mosaic"})'), 2)   # the portfolio and the contests
            self.assertIn('mosaic(works', body)
            self.assertIn('mosaic(contest', body)
            self.assertNotIn('paintedCard(', body)
            self.assertNotIn('workCard(', body)


if __name__ == "__main__":
    unittest.main()
