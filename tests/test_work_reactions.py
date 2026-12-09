"""Reactions under works (work_reactions.py), the photo viewer's zoom, and its first photo.

Reactions are Telegram's: one per person per work, 🍌 first. The viewer opens every work
on its first photo, and zooms by itself, since Telegram's Android WebView will not.
"""

import asyncio
import json
import re
import shutil
import subprocess
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

import curator
import hall_of_fame as hall
import hall_web
import vote_web
import work_reactions
from tests.async_case import AsyncTestCase
from tests.test_curator import CHAT, Store
from tests.test_vote_web import BOT_TOKEN, _init_data

PATH = '/hall/api/reactions'
PAINTED = 'p100'
CONTEST = 'cweek:3'


class ReactionApiTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()
        self.add()
        app = vote_web.create_app(SimpleNamespace(telegram_bot_token=BOT_TOKEN), CHAT, lambda u: False,
            log=lambda *_: None, attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def react(self, user, emoji, work=PAINTED, status=200):
        response = await self.client.post(PATH, json={'init_data': _init_data(user), 'work': work, 'emoji': emoji})
        data = await response.json()
        self.assertEqual(response.status, status, data)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertIn('Server-Timing', response.headers)
        return data

    async def read(self, work=PAINTED, user=None, status=200):
        headers = {'X-Telegram-Init-Data': _init_data(user)} if user else {}
        response = await self.client.get(PATH, params={'work': work}, headers=headers)
        self.assertEqual(response.status, status)
        return await response.json()

    async def test_banana_comes_first_and_the_page_gets_the_same_set(self):
        self.assertEqual(work_reactions.REACTIONS[0], '🍌')
        self.assertEqual(len(set(work_reactions.REACTIONS)), len(work_reactions.REACTIONS))
        page = await (await self.client.get('/hall')).text()
        injected = json.loads(re.search(r'const REACTIONS = (\[.*?\]);', page).group(1))
        self.assertEqual(injected, work_reactions.REACTIONS)

    async def test_one_reaction_each_given_swapped_and_taken_back(self):
        await self.react(5, '🔥')
        await self.react(6, '🔥')
        data = await self.react(7, '🍌')
        self.assertEqual(data['reactions'], [{'emoji': '🔥', 'count': 2}, {'emoji': '🍌', 'count': 1}])
        self.assertEqual(data['mine'], '🍌')
        data = await self.react(7, '🔥')                     # another one replaces yours
        self.assertEqual((data['reactions'], data['mine']), ([{'emoji': '🔥', 'count': 3}], '🔥'))
        data = await self.react(7, '🔥')                     # yours again takes it back
        self.assertEqual((data['reactions'], data['mine']), ([{'emoji': '🔥', 'count': 2}], None))
        await self.react(5, None)                            # None takes back whatever
        self.assertEqual((await self.read())['reactions'], [{'emoji': '🔥', 'count': 1}])

    async def test_anybody_sees_the_counts_and_a_signed_reader_sees_theirs(self):
        await self.react(5, '❤️', work=CONTEST)
        public = await self.read(CONTEST)
        self.assertEqual((public['reactions'], public['mine']), ([{'emoji': '❤️', 'count': 1}], None))
        self.assertEqual((await self.read(CONTEST, user=5))['mine'], '❤️')

    async def test_only_a_signed_user_reacts_and_only_from_the_set(self):
        for body in [{'work': PAINTED, 'emoji': '🍌'}, {'init_data': _init_data(5) + 'x', 'work': PAINTED, 'emoji': '🍌'}]:
            response = await self.client.post(PATH, json=body)
            self.assertEqual(response.status, 401)
        for emoji in ['🦖', 'banana', 42, '']:
            await self.react(5, emoji, status=400)
        await self.react(5, '🍌', work='p999', status=404)
        await self.react(5, '🍌', work='../x', status=400)
        await self.read('cweek:999', status=404)
        self.assertEqual((await self.read())['reactions'], [])

    async def test_works_carry_their_reactions_to_the_cards(self):
        await self.react(5, '🍌')
        await self.react(6, '🍌')
        await self.react(5, '🔥', work=CONTEST)
        self.assertEqual(curator.gallery(CHAT, author=100)['works'][0]['reactions'], [{'emoji': '🍌', 'count': 2}])
        snapshot = hall.snapshot(CHAT)
        entries = hall_web.contest_payload(snapshot, '/hall', 'week', None)['contest']['entries']
        self.assertEqual({w['comment_key']: w['reactions'] for w in entries}[CONTEST], [{'emoji': '🔥', 'count': 1}])
        artist = hall_web.artist_payload(snapshot, '/hall', '3', None, CHAT)['artist']['entries']
        self.assertEqual(artist[0]['reactions'], [{'emoji': '🔥', 'count': 1}])

    async def test_each_request_and_page_reads_the_store_once(self):
        with patch('curator.database', wraps=curator.database) as connections:
            await self.read()
            await self.react(5, '🍌')
            self.assertEqual(connections.call_count, 2)
        with patch('curator.database', wraps=curator.database) as connections:
            hall_web.contest_payload(hall.snapshot(CHAT), '/hall', 'week', None)   # comments and reactions together
            curator.gallery(CHAT, author=100)
            self.assertEqual(connections.call_count, 2)

    async def test_a_stalled_reaction_does_not_hold_up_other_requests(self):
        entered, release = threading.Event(), threading.Event()
        loop_thread = threading.get_ident()
        original = work_reactions.react

        def stalled(*args, **kwargs):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            entered.set()
            if not release.wait(5):
                raise RuntimeError('worker was not released')
            return original(*args, **kwargs)

        with patch('work_reactions.react', side_effect=stalled):
            reacting = asyncio.create_task(self.client.post(PATH, json={
                'init_data': _init_data(5), 'work': PAINTED, 'emoji': '🍌'}))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                response = await asyncio.wait_for(self.client.get('/hall'), 5)
                self.assertEqual(response.status, 200)
                self.assertFalse(reacting.done())
            finally:
                release.set()
                response = await reacting
            self.assertEqual(response.status, 200)


class ReactionStoreMigrationTests(Store, unittest.TestCase):
    def setUp(self):
        self.setup_store()
        self.add()

    def test_a_store_from_before_reactions_gains_them(self):
        with curator.database(CHAT) as db:
            db.executescript('DROP TABLE reactions; PRAGMA user_version=2;')
        self.assertEqual(work_reactions.react(CHAT, PAINTED, 5, '🍌')['mine'], '🍌')
        with curator.database(CHAT) as db:
            self.assertGreaterEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)


class ViewerScriptTests(unittest.TestCase):
    def node(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        return node

    def test_a_work_opens_on_its_first_photo(self):
        """showWork resets the strip to the first photo; on a hidden strip that was ignored
        and the browser restored the previous work's photo instead."""
        body = hall_web.PAGE_HTML.split('function openLightbox(list, index, tools = null) {', 1)[1].split('\n}', 1)[0]
        self.assertLess(body.index('lb.hidden = false'), body.index('showWork(index)'))
        self.assertIn('strip.scrollLeft = 0;', hall_web.PAGE_HTML.split('function showWork(index) {', 1)[1].split('\n}', 1)[0])

    def test_pinch_double_tap_and_drag_zoom_the_photo(self):
        source = hall_web.PAGE_HTML.split('// ------------------------------------------------------------------- zoom', 1)[1] \
            .split('document.getElementById("lbClose")', 1)[0]
        script = r'''
const assert=require('node:assert/strict');
const handlers={};
const classes=new Set();
const img={style:{},classList:{toggle(){}},getBoundingClientRect:()=>({left:0,top:100,right:400,bottom:600,width:400,height:500})};
const strip={scrollLeft:0,clientWidth:400,children:[{querySelector:()=>img}],
  classList:{add:(...c)=>c.forEach(x=>classes.add(x)),remove:(...c)=>c.forEach(x=>classes.delete(x)),toggle:(c,on)=>on?classes.add(c):classes.delete(c)},
  getBoundingClientRect:()=>({left:0,top:0,right:400,bottom:700,width:400,height:700}),
  addEventListener:(type,fn)=>{handlers[type]=fn;}};
const window={addEventListener(){}};
let prevented=0;
const ev=(touches,changed)=>({touches,changedTouches:changed||touches,preventDefault(){prevented++;}});
const t=(x,y)=>({clientX:x,clientY:y});
''' + source + r'''
const scale=()=>zoom.scale;
// Two fingers spreading: zoomed in, and the browser is kept out of it.
handlers.touchstart(ev([t(150,350),t(250,350)]));
for (let i=1;i<=5;i++) handlers.touchmove(ev([t(150-i*20,350),t(250+i*20,350)]));
handlers.touchend(ev([],[t(50,350)]));
assert(scale()>2.5 && scale()<=MAX_ZOOM, 'pinch zooms: '+scale());
assert(prevented>=6);
assert(classes.has('zoomed') && !classes.has('pinching'));
assert(/scale\(/.test(img.style.transform));
// One finger now moves the photo, never past its edges.
const before=zoom.x;
handlers.touchstart(ev([t(200,350)]));
handlers.touchmove(ev([t(5000,350)]));
handlers.touchend(ev([],[t(5000,350)]));
assert(zoom.x>before && zoom.x<=0, 'drag stays within the photo: '+zoom.x);
// A double tap zooms back out.
for (let k=0;k<2;k++) { handlers.touchstart(ev([t(200,350)])); handlers.touchend(ev([],[t(200,350)])); }
assert.equal(scale(),1);
assert.equal(img.style.transform,'');
assert(!classes.has('zoomed'));
// Unzoomed, one finger is left to the browser: the strip swipes to the next photo.
prevented=0;
handlers.touchstart(ev([t(300,350)]));
handlers.touchmove(ev([t(100,350)]));
handlers.touchend(ev([],[t(100,350)]));
assert.equal(prevented,0);
assert.equal(scale(),1);
// And a double tap zooms in where it lands.
for (let k=0;k<2;k++) { handlers.touchstart(ev([t(100,300)])); handlers.touchend(ev([],[t(100,300)])); }
assert.equal(scale(),TAP_ZOOM);
'''
        result = subprocess.run([self.node(), '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_strip_never_lets_the_page_pinch_zoom_instead(self):
        rule = re.search(r'\.lbStrip \{([^}]*)\}', hall_web.PAGE_HTML).group(1)
        self.assertIn('touch-action: pan-x', rule)
        self.assertIn('.lbStrip.zoomed, .lbStrip.pinching { overflow: hidden; touch-action: none; }', hall_web.PAGE_HTML)


if __name__ == '__main__':
    unittest.main()
