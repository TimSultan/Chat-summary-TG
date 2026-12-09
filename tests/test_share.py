"""«Поделиться портфолио»: a lasting /p/<token> link to an artist's page made for a client --
their works, medals and ratings, best first, and no way anywhere else."""

import re
import shutil
import subprocess
import unittest
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

import curator
import hall_web
import vote_web
from tests.async_case import AsyncTestCase
from tests.test_curator import CHAT, Store
from tests.test_vote_web import BOT_TOKEN


class ShareTokenTests(Store, unittest.TestCase):
    def setUp(self):
        self.setup_store()

    def test_one_lasting_token_per_artist(self):
        first = curator.share_token(CHAT, '100')
        self.assertRegex(first, r'^[A-Za-z0-9_-]{8,32}$')
        self.assertEqual(curator.share_token(CHAT, '100'), first)
        self.assertNotEqual(curator.share_token(CHAT, '3'), first)
        self.assertEqual(curator.share_artist(CHAT, first), '100')
        self.assertIsNone(curator.share_artist(CHAT, 'unknown-token'))

    def test_a_store_from_before_sharing_gains_it(self):
        with curator.database(CHAT) as db:
            db.executescript('DROP TABLE shares; PRAGMA user_version=3;')
        token = curator.share_token(CHAT, '100')
        with curator.database(CHAT) as db:
            self.assertGreaterEqual(db.execute('PRAGMA user_version').fetchone()[0], 4)
        self.assertEqual(curator.share_artist(CHAT, token), '100')


class ShareApiTests(Store, AsyncTestCase):
    PUBLIC = None

    async def asyncSetUp(self):
        self.setup_store()
        self.add()                                       # a portfolio work by 100
        cfg = SimpleNamespace(telegram_bot_token=BOT_TOKEN, webapp_public_url=self.PUBLIC)
        app = vote_web.create_app(cfg, CHAT, lambda u: False, log=lambda *_: None,
                                  attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None, bot_username='echx_bot'))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def link(self, artist, status=200):
        response = await self.client.get('/hall/api/share/link', params={'artist': artist})
        self.assertEqual(response.status, status)
        return await response.json() if status == 200 else None

    async def test_the_link_is_made_once_and_kept(self):
        first = await self.link('100')
        self.assertEqual(first['path'], '/@user100')                       # the artist's Telegram username
        self.assertTrue(first['url'].endswith(first['path']))
        self.assertTrue(first['url'].startswith('http://127.0.0.1:'))   # no public address set: this one
        self.assertEqual(await self.link('100'), first)
        # No username (this contest artist has none): a token instead.
        self.assertRegex((await self.link('3'))['path'], r'^/p/[A-Za-z0-9_-]{8,32}$')
        await self.link('999', status=404)
        await self.link('../x', status=404)

    async def test_a_username_link_outlives_a_new_username(self):
        self.assertEqual((await self.link('100'))['path'], '/@user100')
        with curator.database(CHAT) as db:
            db.execute("UPDATE works SET username='renamed100'")
        for ref in ['@user100', '@renamed100', '@USER100']:
            response = await self.client.get(f'/hall/api/share/{ref}')
            self.assertEqual(response.status, 200, ref)
            self.assertEqual((await response.json())['artist']['key'], '100')

    async def test_a_name_another_artists_link_holds_is_not_taken(self):
        self.assertEqual(curator.share_name(CHAT, '100', 'user100'), 'user100')
        self.assertIsNone(curator.share_name(CHAT, '555', '@USER100'))
        self.assertIsNone(curator.share_name(CHAT, '555', 'bad name'))
        self.assertIsNone(curator.share_name(CHAT, '555', None))

    async def test_a_contest_artist_is_found_by_their_username_now(self):
        import hall_of_fame as hall
        hall.save_contest(hall.Contest('later', CHAT, works=[hall.Work('90', 1, 5, 50, 'Contester', author_username='contester')]))
        hall._cache.clear()
        response = await self.client.get('/hall/api/share/@contester')
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['artist']['name'], 'Contester')
        response = await self.client.get('/hall/api/share/@nobody_at_all')
        self.assertEqual(response.status, 404)

    async def test_the_client_gets_the_works_and_only_the_telegram_contact(self):
        token = (await self.link('3'))['path'].rsplit('/', 1)[1]
        response = await self.client.get(f'/hall/api/share/{token}')
        self.assertEqual(response.status, 200)
        self.assertIn('Server-Timing', response.headers)
        artist = (await response.json())['artist']
        self.assertNotIn('curator', artist)
        works = artist['entries'] + artist['painted']
        self.assertTrue(works)
        for work in works:
            for field in ('comment_key', 'comments', 'reactions', 'post_url'):
                self.assertNotIn(field, work)
            self.assertEqual(set(work['author']), {'key', 'name', 'avatar'})
        self.assertIn('badges', artist)
        # The chat's names mean nothing to a client: the weekly contest is called what it is.
        self.assertTrue(all(w['contest_title'] == hall_web.CLIENT_WEEKLY_TITLE for w in artist['entries']))
        response = await self.client.get('/hall/api/share/unknowntoken1')
        self.assertEqual(response.status, 404)
        # The artist's Telegram contact stays: the one way out of the page.
        token = (await self.link('100'))['path'].rsplit('/', 1)[1]
        artist = (await (await self.client.get(f'/hall/api/share/{token}')).json())['artist']
        self.assertEqual((artist['username'], artist['telegram']), ('user100', 'https://t.me/user100'))

    async def test_the_page_is_the_hall_in_its_client_mode(self):
        path = (await self.link('100'))['path']
        response = await self.client.get(path)
        self.assertEqual(response.status, 200)
        page = await response.text()
        self.assertIn(f'const SHARE = "{path.rsplit("/", 1)[1]}";', page)
        hall = await (await self.client.get('/hall')).text()
        self.assertIn('const SHARE = "";', hall)
        for bad in ['/p/bad', '/@ab', '/@bad-name']:
            response = await self.client.get(bad)
            self.assertEqual(response.status, 404, bad)


class ClientWordingTests(unittest.TestCase):
    def test_hashtags_leave_the_captions(self):
        self.assertEqual(hall_web._without_hashtags('#япокрасил Новая работа #wip\n#тег\nГотово! Цена#1 остаётся'),
                         'Новая работа\nГотово! Цена#1 остаётся')


class ShareAfterMovingTests(ShareApiTests):
    """With WEBAPP_PUBLIC_URL set, links are made under it, and a link made under an old
    address is sent on to the same path at the new one."""
    PUBLIC = 'https://portfolio.example'

    async def test_links_use_the_public_address(self):
        link = await self.link('100')
        self.assertEqual(link['url'], 'https://portfolio.example' + link['path'])

    async def test_an_old_address_sends_the_visitor_on(self):
        path = (await self.link('100'))['path']
        response = await self.client.get(path, allow_redirects=False, headers={'Host': 'old-name.up.railway.app'})
        self.assertEqual(response.status, 301)
        self.assertEqual(response.headers['Location'], 'https://portfolio.example' + path)
        response = await self.client.get(path, allow_redirects=False, headers={'Host': 'portfolio.example'})
        self.assertEqual(response.status, 200)

    # The parent's checks of the page run at the request's own host, which is not the
    # public one here: they are covered above.
    async def test_the_page_is_the_hall_in_its_client_mode(self):
        pass

    async def test_the_link_is_made_once_and_kept(self):
        pass


class SharePageScriptTests(unittest.TestCase):
    def test_the_client_page_shows_the_best_first_and_only_the_contact_link(self):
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
  findAll(test) {return [...(test(this)?[this]:[]),...this.children.filter(x=>x instanceof Element).flatMap(x=>x.findAll(test))];}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs||{},children);
const store={hall_rated_sort:'new'};const localStorage={getItem:k=>k in store?store[k]:null,setItem:(k,v)=>{store[k]=v;}};
const RATED_SORT='hall_rated_sort',SHARE='token123',BRAND='ЕЧХ';
const MEDAL_NAMES={1:'Золотой банан',2:'Серебряный банан',3:'Бронзовый банан'},medal=p=>['','🥇','🥈','🥉'][p]||'';
const avatar=()=>null,section=(t,a,b,...body)=>h('section',{title:t,more:a},body),emptyState=t=>h('p',{},t),scoreBreakdown=()=>h('div',{},'score'),
  badgePills=()=>h('div',{},'badges'),weekLabel=()=>'',pointsLabel=n=>n+' очков',plural=(n,a,b,c)=>n+' '+c;
// The mosaic's own layout is MosaicLayoutScriptTests' (test_hall_web); here, its order.
const mosaic=(works)=>works.map(w=>h('article',{id:w.id})),workCard=(w)=>h('article',{id:w.id});
const workScore = """ + source + r"""
const artist={name:'A',rank:11,points:5,gold:1,silver:0,bronze:0,works:2,votes:3,badges:[{}],score:{contests:2},
  username:'artist',telegram:'https://t.me/artist',curator_score:{score:8.97,works:3,rank:'Мастер'},
  painted:[{id:'new',rating:{score:5}},{id:'best',rating:{score:9}}],entries:[{id:'c2',place:2,votes:1},{id:'c1',place:1,votes:3}]};
const client=h('main',{},clientPortfolio(artist));
const text=JSON.stringify(client);
assert(!client.findAll(x=>x.tag==='section').some(x=>x.title==='Как набраны очки'));
assert(!client.findAll(x=>(x.class||'').includes('shareBox')).length);            // no share button for the client
const links=client.findAll(x=>x.tag==='a');
assert.deepEqual(links.map(a=>a.href),['https://t.me/artist']);                    // the one way out: the contact
assert(!client.findAll(x=>x.tag==='section').some(x=>x.more));                     // no "Оценки работ" link
assert(text.includes('11-е место среди художников ЕЧХ'));
assert(!/#япокрасил|Доска почёта|очк|Медаль —/.test(text));                         // no hashtag, no hall, no points, no rules
const ids=(root,title)=>root.findAll(x=>x.tag==='section'&&x.title===title)[0].findAll(x=>x.tag==='article').map(x=>x.id);
assert.deepEqual(ids(client,'Работы'),['best','new']);                              // the best first, whatever was stored
assert.deepEqual(ids(client,'Конкурсы ЕЧХ'),['c1','c2']);
client.findAll(x=>x.tag==='button'&&x.children.includes('Новые'))[0].onclick();
assert.deepEqual(ids(client,'Работы'),['new','best']);
assert.equal(store.hall_rated_sort,'new');                                         // a client's choice is not kept
const own=h('main',{},artistPage(artist));
assert(own.findAll(x=>x.tag==='section').some(x=>x.title==='Как набраны очки'));
assert.equal(own.findAll(x=>(x.class||'').includes('shareBox')).length,1);
"""
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_client_page_has_no_menu_and_no_router(self):
        page = hall_web.PAGE_HTML
        self.assertIn('.shareMode #nav { display: none; }', page)
        boot = page.split('if (SHARE) {\n  document.body.classList.add("shareMode");', 1)[1].split('\n}', 1)[0]
        self.assertIn('removeAttribute("href")', boot)
        self.assertIn('screenShare();', boot)
        self.assertIn('if (!SHARE) route();', page)
        self.assertIn('SHARE ? h("div", {class: "foot"}', page)     # contest cards: no link, no repeated author
        self.assertIn("SHARE ? h('div',{class:'foot'}", page)      # portfolio cards: the date only
        self.assertIn('brand.replaceChildren(h("span", {class: "cup"}, "🎨"), " Портфолио");', boot)


if __name__ == '__main__':
    unittest.main()
