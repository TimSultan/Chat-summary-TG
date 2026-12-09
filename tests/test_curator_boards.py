"""«Оценки работ» sorted by date or rating, for a month or all time, and the «Художники»
board by the average rating of rated #япокрасил works."""

import json
import re
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

import curator
import hall_web
import vote_web
from tests.async_case import AsyncTestCase
from tests.test_curator import CHAT, Store
from tests.test_vote_web import BOT_TOKEN


class Boards(Store):
    def rated(self, work_id, author, posted, levels):
        """A work with these five (or more) votes, so its rating is published."""
        # A colour of its own: the same picture from the same author is one work (a repost).
        n = int(work_id)   # far-apart colours: close ones come out of JPEG as the same picture
        self.add(work_id, author=author, posted=posted, color=(n * 37 % 256, n * 91 % 256, n * 53 % 256))
        for voter, level in enumerate(levels, start=500):
            curator.queue(CHAT, voter, vote=(work_id, level))

    def setup_boards(self):
        self.setup_store()
        self.rated('201', 30, '2026-10-01T12:00:00+00:00', [8, 8, 8, 6, 6])   # 7.2
        self.rated('202', 40, '2026-10-02T12:00:00+00:00', [6, 6, 4, 4, 4])   # 4.8
        self.rated('203', 40, '2026-11-03T12:00:00+00:00', [8, 8, 8, 8, 8])   # 8.0
        self.rated('204', 50, '2026-11-04T12:00:00+00:00', [8, 8, 8, 8, 8])   # 8.0
        self.add('205', author=60, posted='2026-11-05T12:00:00+00:00', color='green')   # unrated


class GalleryOrderTests(Boards, unittest.TestCase):
    def setUp(self):
        self.setup_boards()

    def ids(self, **kwargs):
        return [w['id'] for w in curator.gallery(CHAT, **kwargs)['works']]

    def test_a_month_newest_first_or_best_first(self):
        self.assertEqual(self.ids(month='2026-11'), ['204', '203'])
        # Equal scores keep the newest first.
        self.assertEqual(self.ids(month='2026-11', sort='rating'), ['204', '203'])
        self.assertEqual(self.ids(month='2026-10', sort='rating'), ['201', '202'])

    def test_all_time_takes_every_rated_month(self):
        self.assertEqual(self.ids(month='all'), ['204', '203', '202', '201'])
        self.assertEqual(self.ids(month='all', sort='rating'), ['204', '203', '201', '202'])
        data = curator.gallery(CHAT, month='all')
        self.assertEqual((data['month'], data['total']), ('all', 4))
        self.assertNotIn('all', data['months'])

    def test_all_time_sends_only_the_first_few(self):
        with patch.object(curator, 'ALL_TIME_LIMIT', 2):
            data = curator.gallery(CHAT, month='all', sort='rating')
        self.assertEqual(([w['id'] for w in data['works']], data['total']), (['204', '203'], 4))

    def test_a_portfolio_is_still_every_work_of_its_author(self):
        self.assertEqual(self.ids(author=40), ['203', '202'])
        self.assertEqual(self.ids(author=60), ['205'])


class TopArtistTests(Boards, unittest.TestCase):
    """Ranking rules, with the minimum lowered to one so that small fixtures rank."""

    def setUp(self):
        self.setup_boards()
        minimum = patch.object(curator, 'RATING_MIN_WORKS', 1)
        minimum.start()
        self.addCleanup(minimum.stop)

    def test_ranked_by_average_then_by_rated_works(self):
        top = curator.top_artists(CHAT)
        self.assertEqual([(a['key'], a['score'], a['works'], a['rank']) for a in top], [
            ('50', 8.0, 1, 'Мастер'), ('30', 7.2, 1, 'Эксперт'), ('40', 6.4, 2, 'Эксперт')])
        self.assertEqual(top[0]['avatar'], '/hall/avatar/50')
        # The same average a profile shows.
        self.assertEqual(curator.artist_score(curator.gallery(CHAT, author=40)['works'])['score'], 6.4)

    def test_a_tie_goes_to_more_rated_works(self):
        self.rated('206', 50, '2026-11-06T12:00:00+00:00', [8, 8, 8, 8, 8])
        self.rated('207', 70, '2026-11-07T12:00:00+00:00', [8, 8, 8, 8, 8])
        self.assertEqual([a['key'] for a in curator.top_artists(CHAT)][:2], ['50', '70'])

    def test_unrated_works_and_painters_are_left_out(self):
        self.assertNotIn('60', [a['key'] for a in curator.top_artists(CHAT)])

    def test_one_read_of_the_store(self):
        with patch('curator.database', wraps=curator.database) as connections:
            curator.top_artists(CHAT)
            self.assertEqual(connections.call_count, 1)


class TopMinimumTests(Boards, unittest.TestCase):
    def setUp(self):
        self.setup_boards()

    def test_only_painters_with_three_rated_works_are_on_the_board(self):
        self.assertEqual(curator.TOP_MIN_WORKS, 3)
        self.assertEqual(curator.top_artists(CHAT), [])          # one or two rated works each
        self.rated('206', 40, '2026-11-06T12:00:00+00:00', [8, 8, 8, 8, 8])
        top = curator.top_artists(CHAT)
        self.assertEqual([(a['key'], a['works'], a['score']) for a in top], [('40', 3, 6.93)])
        # An unrated work does not count towards the three.
        self.add('207', author=30, posted='2026-11-07T12:00:00+00:00', color='blue')
        self.add('208', author=30, posted='2026-11-08T12:00:00+00:00', color='yellow')
        self.assertEqual([a['key'] for a in curator.top_artists(CHAT)], ['40'])


class BestTenRatingTests(unittest.TestCase):
    """An artist's rating is their best ten works: from three rated works, the best ten counted."""

    def test_no_rating_under_three_rated_works(self):
        self.assertIsNone(curator.artist_average([9.0, 8.0]))
        self.assertEqual(curator.artist_average([9.0, 8.0, 7.0]), (8.0, 3))

    def test_only_the_best_ten_count(self):
        scores = [9.0] * 10 + [2.0, 1.0]                  # two weak early works
        self.assertEqual(curator.artist_average(scores), (9.0, 10))
        self.assertEqual(curator.artist_average([5.0] * 7), (5.0, 7))

    def test_a_profile_says_how_many_count(self):
        works = [{'rating': {'score': s}} for s in [9.0] * 10 + [1.0, 1.0]] + [{'rating': None}]
        self.assertEqual(curator.artist_score(works), {'score': 9.0, 'rank': 'Мастер', 'works': 12, 'counted': 10})
        self.assertIsNone(curator.artist_score(works[:2]))


class BestTenBoardTests(Boards, unittest.TestCase):
    def setUp(self):
        self.setup_boards()

    def test_the_board_ranks_by_the_best_ten_too(self):
        # Artist 40: two works (4.8, 8.0) and eleven more at 8.0 -- the 4.8 falls outside the ten.
        for i in range(11):
            self.rated(str(400 + i), 40, f'2026-11-{10 + i:02d}T12:00:00+00:00', [8, 8, 8, 8, 8])
        top = {a['key']: a for a in curator.top_artists(CHAT)}
        self.assertEqual((top['40']['score'], top['40']['works'], top['40']['counted']), (8.0, 13, 10))


class BoardApiTests(Boards, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_boards()
        app = vote_web.create_app(SimpleNamespace(telegram_bot_token=BOT_TOKEN), CHAT, lambda u: False,
            log=lambda *_: None, attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_the_gallery_takes_a_period_and_an_order(self):
        response = await self.client.get('/hall/api/curator/gallery?month=all&sort=rating')
        self.assertEqual(response.status, 200)
        self.assertIn('Server-Timing', response.headers)
        data = await response.json()
        self.assertEqual(([w['id'] for w in data['works']], data['sort']), (['204', '203', '201', '202'], 'rating'))
        for query in ['sort=best', 'month=al', 'month=2026-13', 'month=all&sort=']:
            response = await self.client.get('/hall/api/curator/gallery?' + query)
            self.assertEqual(response.status, 400, query)

    async def test_the_top_board_is_public_and_says_its_minimum(self):
        self.rated('206', 40, '2026-11-06T12:00:00+00:00', [8, 8, 8, 8, 8])
        response = await self.client.get('/hall/api/curator/top')
        self.assertEqual(response.status, 200)
        self.assertIn('Server-Timing', response.headers)
        data = await response.json()
        self.assertEqual(([a['key'] for a in data['artists']], data['min_works']), (['40'], 3))


class BoardPageTests(unittest.TestCase):
    def test_the_artists_screen_has_both_boards_as_links(self):
        self.assertIn('[/^artists(?:\\/(rating))?$/, screenArtists, "artists"]', hall_web.PAGE_HTML)
        self.assertIn('href: "#/artists/rating"', hall_web.PAGE_HTML)

    def test_the_rated_screen_asks_for_its_order_and_remembers_it(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        source = hall_web.PAGE_HTML.split('const RATED_SORT = "hall_rated_sort";', 1)[1].split('\nasync function screenProfile()', 1)[0]
        script = r'''
const assert=require('node:assert/strict');
class Element {
  constructor(tag,attrs,children) {this.tag=tag;this.value='';this.listeners={};this.cls=new Set((attrs.class||'').split(' '));
    Object.assign(this,attrs);this.children=children.flat(Infinity).filter(x=>x!==null&&x!==false&&x!==undefined);
    this.classList={toggle:(c,on)=>on?this.cls.add(c):this.cls.delete(c)};}
  replaceChildren(...c) {this.children=c.flat(Infinity);}
  setAttribute(k,v) {this[k]=v;}
  addEventListener(type,fn) {this.listeners[type]=fn;}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs||{},children);
const store={};const localStorage={getItem:k=>k in store?store[k]:null,setItem:(k,v)=>{store[k]=v;}};
const location={search:''},document={},BRAND='b',paintedCard=w=>h('article',{},w.id),emptyState=t=>h('p',{},t),curatorRules=()=>null;
let calls=[];
const curatorRequest=async(path)=>{calls.push(path);return {month:'2026-12',months:['2026-12','2026-11'],sort:'new',total:1,works:[{id:'1'}]};};
const RATED_SORT="hall_rated_sort";
''' + source + r'''
(async()=>{
  let nodes=await screenRated();
  assert.deepEqual(calls,['gallery?sort=new']);
  const controls=nodes.find(x=>x.class==='chips ratedControls');
  const [picker,latest,best]=controls.children;
  assert.equal(picker.children[0].value,'all');                 // «Всё время» first
  picker.value='2026-12';                                      // what a real <select> reads from its selected option
  best.onclick(); await new Promise(r=>setImmediate(r));
  picker.value='all'; await picker.listeners.change();
  assert.deepEqual(calls.slice(1),['gallery?month=2026-12&sort=rating','gallery?month=all&sort=rating']);
  assert.equal(store.hall_rated_sort,'rating');
  assert(best.cls.has('on') && !latest.cls.has('on'));
  calls=[]; await screenRated();
  assert.deepEqual(calls,['gallery?sort=rating']);              // remembered on this device
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


    def test_a_profile_sorts_both_grids_by_date_or_rating(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        source = hall_web.PAGE_HTML.split('const workScore = ', 1)[1].split('\nfunction ratingLabel(work) {', 1)[0]
        script = r"""
const assert=require('node:assert/strict');
class Element {
  constructor(tag,attrs,children) {this.tag=tag;this.cls=new Set((attrs.class||'').split(' '));Object.assign(this,attrs);
    this.children=children.flat(Infinity).filter(x=>x!==null&&x!==false&&x!==undefined);
    this.classList={toggle:(c,on)=>on?this.cls.add(c):this.cls.delete(c)};}
  replaceChildren(...c) {this.children=c.flat(Infinity);}
  append(c) {this.children.push(c);}
  setAttribute(k,v) {this[k]=v;}
  find(test) {return [this,...this.children.filter(x=>x instanceof Element).flatMap(x=>x.findAll(test))].find(test);}
  findAll(test) {return [...(test(this)?[this]:[]),...this.children.filter(x=>x instanceof Element).flatMap(x=>x.findAll(test))];}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs||{},children);
const store={};const localStorage={getItem:k=>k in store?store[k]:null,setItem:(k,v)=>{store[k]=v;}};
const RATED_SORT='hall_rated_sort';
const MEDAL_NAMES={1:'Золотой банан',2:'Серебряный банан',3:'Бронзовый банан'},medal=p=>['','🥇','🥈','🥉'][p]||'';
const avatar=()=>null,section=(t,a,b,...body)=>h('section',{title:t},body),emptyState=t=>h('p',{},t),scoreBreakdown=()=>null,
  badgePills=()=>null,weekLabel=()=>'',pointsLabel=n=>n+' очков',plural=(n,a,b,c)=>n+' '+c;
// The mosaic's own layout is MosaicLayoutScriptTests' (test_hall_web); here, its order.
const mosaic=(works)=>works.map(w=>h('article',{id:w.id}));
const workCard=(w)=>h('article',{id:w.id});
const workScore = """ + source + r"""
const artist={name:'A',rank:1,points:0,gold:0,silver:0,bronze:0,works:3,votes:0,badges:[],score:{contests:0},
  painted:[{id:'new-unrated',rating:null},{id:'mid',rating:{score:6}},{id:'old-best',rating:{score:9}},{id:'older-unrated',rating:null}],
  entries:[{id:'third',place:3,votes:2},{id:'first',place:1,votes:9},{id:'second-few',place:2,votes:1},{id:'second-many',place:2,votes:5}]};
const ids=(root,title)=>root.find(x=>x.tag==='section'&&x.title===title).findAll(x=>x.tag==='article').map(x=>x.id);
let root=h('main',{},artistPage(artist));
assert.deepEqual(ids(root,'Портфолио #япокрасил'),['new-unrated','mid','old-best','older-unrated']);
assert.deepEqual(ids(root,'Работы'),['third','first','second-few','second-many']);
root.find(x=>x.tag==='button'&&x.children.includes('По рейтингу')).onclick();
assert.deepEqual(ids(root,'Портфолио #япокрасил'),['old-best','mid','new-unrated','older-unrated']);
assert.deepEqual(ids(root,'Работы'),['first','second-many','second-few','third']);
assert.equal(store.hall_rated_sort,'rating');
root=h('main',{},artistPage(artist));                   // remembered: the next profile opens sorted
assert.deepEqual(ids(root,'Портфолио #япокрасил'),['old-best','mid','new-unrated','older-unrated']);
assert(!h('main',{},artistPage({...artist,painted:[artist.painted[0]],entries:[]})).find(x=>(x.class||'').includes('profileSort')));
"""
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

if __name__ == '__main__':
    unittest.main()
