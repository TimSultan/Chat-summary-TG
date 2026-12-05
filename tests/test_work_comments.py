"""Comments under the hall's works (work_comments.py, comments_web.py).

Readable by anybody, written by a signed Telegram user, signed by name unless the author
ticks «анонимно» -- and then nothing on the site gives the author away.
"""

import asyncio
import json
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
import work_comments
from tests.async_case import AsyncTestCase
from tests.test_curator import CHAT, Store
from tests.test_vote_web import BOT_TOKEN, _init_data

PATH = '/hall/api/comments'
PAINTED = 'p100'
CONTEST = 'cweek:3'          # Artist 3's entry in the fixture's contest
ADMIN = 77


class CommentApiTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()
        self.add()
        self.admin_checks = 0

        async def is_admin(user):
            self.admin_checks += 1
            return user['id'] == ADMIN

        app = vote_web.create_app(SimpleNamespace(telegram_bot_token=BOT_TOKEN), CHAT, is_admin,
            log=lambda *_: None, attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def post(self, user, text='Отличная работа', work=PAINTED, status=200, username='voter', **extra):
        response = await self.client.post(PATH, json={'init_data': _init_data(user, username), 'work': work,
                                                       'text': text, **extra})
        data = await response.json()
        self.assertEqual(response.status, status, data)
        return data

    async def read(self, work=PAINTED, user=None, status=200):
        headers = {'X-Telegram-Init-Data': _init_data(user)} if user else {}
        response = await self.client.get(PATH, params={'work': work}, headers=headers)
        self.assertEqual(response.status, status)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertIn('Server-Timing', response.headers)
        return await response.json()

    async def test_anybody_reads_and_only_a_signed_user_writes(self):
        self.assertEqual((await self.read())['comments'], [])
        for body in [{'work': PAINTED, 'text': 'x'}, {'init_data': _init_data(5) + 'forged', 'work': PAINTED, 'text': 'x'}]:
            response = await self.client.post(PATH, json=body)
            self.assertEqual(response.status, 401)
        for work in [PAINTED, CONTEST]:
            data = await self.post(5, 'Привет', work=work)
            self.assertEqual(data['count'], 1)
        public = await self.read(CONTEST)
        self.assertEqual([c['text'] for c in public['comments']], ['Привет'])
        self.assertFalse(public['comments'][0]['mine'])
        self.assertFalse(public['comments'][0]['can_delete'])

    async def test_a_comment_is_signed_unless_its_author_asks_otherwise(self):
        data = await self.post(5, 'С именем', username='named_one')
        author = data['comments'][0]['author']
        self.assertFalse(author['anonymous'])
        self.assertEqual((author['name'], author['username']), ('V', 'named_one'))
        self.assertEqual(author['avatar'], '/hall/avatar/5')

    async def test_an_anonymous_comment_gives_nobody_its_author(self):
        await self.post(4242, 'Тайное мнение', anonymous=True, username='secret_poster')
        for viewer in [None, 6, ADMIN]:
            data = await self.read(user=viewer)
            comment = data['comments'][0]
            self.assertEqual(comment['author'], {'name': work_comments.ANONYMOUS_NAME, 'anonymous': True})
            self.assertNotIn('secret_poster', json.dumps(data))
            self.assertNotIn('/avatar/4242', json.dumps(data))
        mine = (await self.read(user=4242))['comments'][0]
        self.assertTrue(mine['mine'])
        self.assertTrue(mine['can_delete'])
        # Nor does the avatar route: it serves only people with a signed comment or a work.
        response = await self.client.get('/hall/avatar/4242')
        self.assertEqual(response.status, 404)

    async def test_bad_input_is_refused_and_nothing_is_stored(self):
        for extra in [{'text': ''}, {'text': '   \n '}, {'text': 'я' * (work_comments.MAX_CHARS + 1)},
                      {'text': 'bad\x00text'}, {'text': 42}, {'anonymous': 'yes'}, {'work': 'p999'},
                      {'work': 'nonsense'}, {'work': 'cweek:999'}]:
            body = {'init_data': _init_data(5), 'work': PAINTED, 'text': 'ok', **extra}
            response = await self.client.post(PATH, json=body)
            self.assertIn(response.status, (400, 404), extra)
        response = await self.client.post(PATH, json=[])
        self.assertEqual(response.status, 400)
        await self.read('p999', status=404)
        await self.read('../etc', status=400)
        self.assertEqual((await self.read())['count'], 0)

    async def test_text_is_tidied_and_a_double_tap_posts_once(self):
        data = await self.post(5, '  Очень   круто\n\n\n\nправда  ')
        self.assertEqual(data['comments'][0]['text'], 'Очень круто\n\nправда')
        data = await self.post(5, 'Очень круто\n\nправда')
        self.assertEqual(data['count'], 1)

    async def test_one_person_cannot_flood(self):
        with patch.object(work_comments, 'HOURLY_LIMIT', 3):
            for n in range(3):
                await self.post(5, f'Комментарий {n}')
            data = await self.post(5, 'Ещё один', status=400)
        self.assertIn('Слишком много', data['error'])

    async def test_authors_delete_their_own_and_administrators_any(self):
        own = (await self.post(5, 'Мой'))['comments'][0]['id']
        other = (await self.post(6, 'Чужой'))['comments'][-1]['id']
        body = lambda user, cid: {'init_data': _init_data(user), 'work': PAINTED, 'id': cid}
        response = await self.client.post(PATH + '/delete', json=body(5, other))
        self.assertEqual(response.status, 403)
        response = await self.client.post(PATH + '/delete', json=body(5, own))
        self.assertEqual(response.status, 200)
        self.assertEqual([c['text'] for c in (await response.json())['comments']], ['Чужой'])
        admin_view = await self.read(user=ADMIN)
        self.assertTrue(admin_view['moderator'])
        self.assertTrue(admin_view['comments'][0]['can_delete'])
        response = await self.client.post(PATH + '/delete', json=body(ADMIN, other))
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['count'], 0)
        with curator.database(CHAT) as db:
            rows = db.execute('SELECT id, deleted_by FROM comments').fetchall()
        # The author's own deletion removes the row; a moderator's keeps it, hidden.
        self.assertEqual([(r['id'], r['deleted_by']) for r in rows], [(other, ADMIN)])
        response = await self.client.post(PATH + '/delete', json=body(ADMIN, other))
        self.assertEqual(response.status, 404)

    async def test_the_administrator_check_is_asked_once_per_person_for_a_while(self):
        for _ in range(3):
            await self.read(user=ADMIN)
        await self.read()   # nobody signed in: nothing to ask
        self.assertEqual(self.admin_checks, 1)

    async def test_works_carry_their_comment_counts(self):
        await self.post(5, 'Раз')
        await self.post(6, 'Два')
        await self.post(5, 'К конкурсной', work=CONTEST)
        gallery = curator.gallery(CHAT, author=100)['works']
        self.assertEqual([(w['comment_key'], w['comments']) for w in gallery], [(PAINTED, 2)])
        snapshot = hall.snapshot(CHAT)
        contest = hall_web.contest_payload(snapshot, '/hall', 'week', None)['contest']['entries']
        self.assertEqual({w['comment_key']: w['comments'] for w in contest}[CONTEST], 1)
        artist = hall_web.artist_payload(snapshot, '/hall', '3', None, CHAT)['artist']['entries']
        self.assertEqual([(w['comment_key'], w['comments']) for w in artist], [(CONTEST, 1)])

    async def test_each_request_opens_the_store_once(self):
        with patch('curator.database', wraps=curator.database) as connections:
            await self.read()
            self.assertEqual(connections.call_count, 1)
            await self.post(5, 'Один раз')
            self.assertEqual(connections.call_count, 2)
        with patch('curator.database', wraps=curator.database) as connections:
            hall_web.contest_payload(hall.snapshot(CHAT), '/hall', 'week', None)
            self.assertEqual(connections.call_count, 1)

    async def test_a_stalled_comment_write_does_not_hold_up_other_requests(self):
        entered, release = threading.Event(), threading.Event()
        loop_thread = threading.get_ident()
        original = work_comments.add

        def stalled(*args, **kwargs):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            entered.set()
            if not release.wait(5):
                raise RuntimeError('worker was not released')
            return original(*args, **kwargs)

        with patch('work_comments.add', side_effect=stalled):
            writing = asyncio.create_task(self.client.post(PATH, json={
                'init_data': _init_data(5), 'work': PAINTED, 'text': 'Медленно'}))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                response = await asyncio.wait_for(self.client.get('/hall'), 5)
                self.assertEqual(response.status, 200)
                self.assertFalse(writing.done())
            finally:
                release.set()
                response = await writing
            self.assertEqual(response.status, 200)


class CommentInboxTests(CommentApiTests):
    """«Комментарии»: what others wrote under the signed-in user's own works."""

    async def inbox(self, user, status=200):
        response = await self.client.get(PATH + '/mine', headers={'X-Telegram-Init-Data': _init_data(user)})
        self.assertEqual(response.status, status)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertIn('Server-Timing', response.headers)
        return await response.json()

    async def test_it_needs_a_signed_user(self):
        for headers in [{}, {'X-Telegram-Init-Data': _init_data(100) + 'forged'}]:
            response = await self.client.get(PATH + '/mine', headers=headers)
            self.assertEqual(response.status, 401)

    async def test_it_lists_others_comments_under_my_works_only_newest_first(self):
        self.add('101', author=200, color='blue')
        await self.post(5, 'Под моей')
        await self.post(6, 'Анонимно под моей', anonymous=True, username='hidden_six')
        await self.post(100, 'Мой ответ')                 # the author's own: not news to them
        await self.post(5, 'Под чужой', work='p101')
        data = await self.inbox(100)
        self.assertEqual(data['count'], 2)
        self.assertEqual([c['text'] for c in data['comments']], ['Анонимно под моей', 'Под моей'])
        self.assertEqual({c['work'] for c in data['comments']}, {PAINTED})
        # Only the works the comments are under, each ready for the photo viewer.
        self.assertEqual(list(data['works']), [PAINTED])
        work = data['works'][PAINTED]
        self.assertTrue(work['thumb'])
        self.assertTrue(work['photos'])
        self.assertEqual(work['comment_key'], PAINTED)
        self.assertEqual(data['comments'][0]['author'], {'name': work_comments.ANONYMOUS_NAME, 'anonymous': True})
        self.assertNotIn('hidden_six', json.dumps(data))
        self.assertEqual((await self.inbox(200))['count'], 1)
        self.assertEqual(await self.inbox(999), {'count': 0, 'comments': [], 'works': {}})

    async def test_contest_works_are_mine_too(self):
        await self.post(5, 'Под конкурсной', work=CONTEST)
        data = await self.inbox(3)
        self.assertEqual([c['work'] for c in data['comments']], [CONTEST])
        self.assertIn('contest_title', data['works'][CONTEST])

    async def test_a_deleted_work_takes_its_comments_with_it(self):
        await self.post(5, 'Под моей')
        curator.manage_work(CHAT, 100, '100', 'delete')
        self.assertEqual((await self.inbox(100))['count'], 0)

    async def test_it_reads_the_store_a_bounded_number_of_times(self):
        for n in range(5):
            await self.post(5 + n, f'Комментарий {n}')
        with patch('curator.database', wraps=curator.database) as connections:
            await self.inbox(100)
            self.assertEqual(connections.call_count, 2)   # the portfolio, then the comments


class RateAndCommentTests(CommentApiTests):
    """«Оценить работы»: the card shows the work's comments, and a comment typed in its bar
    goes with the medal -- rate, write, one tap, the next work."""

    async def queue(self, user, body=None, status=200):
        if body is None:
            response = await self.client.get('/hall/api/curator/queue', headers={'X-Telegram-Init-Data': _init_data(user)})
        else:
            response = await self.client.post('/hall/api/curator/queue', json={'init_data': _init_data(user), **body})
        data = await response.json()
        self.assertEqual(response.status, status, data)
        return data

    def votes(self):
        with curator.database(CHAT) as db:
            return db.execute('SELECT COUNT(*) FROM votes').fetchone()[0]

    async def test_the_card_carries_the_works_comments(self):
        await self.post(6, 'Под этой работой')
        await self.post(7, 'Тайно', anonymous=True, username='hidden_seven')
        data = await self.queue(5)
        self.assertEqual(data['work']['id'], '100')
        self.assertEqual([c['text'] for c in data['comments']['comments']], ['Под этой работой', 'Тайно'])
        self.assertNotIn('hidden_seven', json.dumps(data))
        self.assertNotIn('comments', await self.queue(100))   # nothing left for the author to rate

    async def test_the_medal_and_the_comment_go_together_and_the_next_work_comes_back(self):
        self.add('101', author=101, color='blue')
        first = await self.queue(5)
        other = 'p101' if first['work']['id'] == '100' else 'p100'
        await self.post(6, 'Под следующей', work=other)
        data = await self.queue(5, {'work_id': first['work']['id'], 'level': 8,
                                    'comment': {'text': 'Чисто сделано', 'anonymous': True}})
        self.assertEqual(self.votes(), 1)
        posted = (await self.read('p' + first['work']['id'], user=5))['comments']
        self.assertEqual([(c['text'], c['author']['anonymous'], c['mine']) for c in posted], [('Чисто сделано', True, True)])
        # The next work arrives with its own comments: no second request.
        self.assertNotEqual(data['work']['id'], first['work']['id'])
        self.assertEqual([c['text'] for c in data['comments']['comments']], ['Под следующей'])

    async def test_confirm_and_stay_answers_with_the_same_work_for_a_comment_and_a_reaction(self):
        self.add('101', author=101, color='blue')
        first = await self.queue(5)
        key = 'p' + first['work']['id']
        await self.client.post('/hall/api/reactions', json={'init_data': _init_data(6), 'work': key, 'emoji': '🔥'})
        data = await self.queue(5, {'work_id': first['work']['id'], 'level': 6, 'stay': True,
                                    'comment': {'text': 'Сначала оценка'}})
        self.assertEqual((data['work']['id'], data['target_state'], data['level']), (first['work']['id'], 'rated', 6))
        self.assertEqual(data['pending'], first['pending'] - 1)
        self.assertEqual([c['text'] for c in data['comments']['comments']], ['Сначала оценка'])
        self.assertEqual(data['reactions'], {'work': key, 'reactions': [{'emoji': '🔥', 'count': 1}], 'mine': None})
        self.assertEqual(self.votes(), 1)
        # Then a reaction and the next work, as the card's buttons would.
        await self.client.post('/hall/api/reactions', json={'init_data': _init_data(5), 'work': key, 'emoji': '🍌'})
        following = await self.queue(5)
        self.assertNotEqual(following['work']['id'], first['work']['id'])
        self.assertEqual(following['reactions']['mine'], None)
        for stay in ['yes', 1]:          # only a real true keeps the work
            answer = await self.queue(7, {'work_id': '100', 'level': 4, 'stay': stay})
            self.assertNotIn('target_state', answer)

    async def test_a_medal_without_a_comment_posts_none(self):
        await self.queue(5, {'work_id': '100', 'level': 6, 'comment': {'text': '   ', 'anonymous': False}})
        await self.queue(6, {'work_id': '100', 'level': 6})
        self.assertEqual(self.votes(), 2)
        self.assertEqual((await self.read())['count'], 0)

    async def test_a_refused_comment_records_no_medal(self):
        for comment in [{'text': 'я' * (work_comments.MAX_CHARS + 1)}, {'text': 'ok', 'anonymous': 'yes'}, 'не словарь']:
            await self.queue(5, {'work_id': '100', 'level': 8, 'comment': comment}, status=400)
        with patch.object(work_comments, 'HOURLY_LIMIT', 0):
            await self.queue(5, {'work_id': '100', 'level': 8, 'comment': {'text': 'Много'}}, status=400)
        self.assertEqual(self.votes(), 0)
        self.assertEqual((await self.read())['count'], 0)

    async def test_the_card_reads_the_store_a_bounded_number_of_times(self):
        self.add('101', author=101, color='blue')
        with patch('curator.database', wraps=curator.database) as connections:
            await self.queue(5)
            self.assertEqual(connections.call_count, 1)             # the work and its comments together
            await self.queue(5, {'work_id': '100', 'level': 8, 'comment': {'text': 'Да'}})
            self.assertEqual(connections.call_count, 3)             # + the comment, + the vote and the next card


class CommentStoreMigrationTests(Store, unittest.TestCase):
    def setUp(self):
        self.setup_store()
        self.add()

    def test_a_store_from_before_comments_gains_them_and_keeps_its_works(self):
        with curator.database(CHAT) as db:
            db.executescript('DROP TABLE comments; PRAGMA user_version=1;')
        data = work_comments.add(CHAT, PAINTED, {'id': 5, 'first_name': 'V'}, 'Первый', False)
        self.assertEqual(data['count'], 1)
        with curator.database(CHAT) as db:
            self.assertGreaterEqual(db.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM works').fetchone()[0], 1)


class CommentSheetScriptTests(unittest.TestCase):
    def test_posting_draws_from_the_answer_and_starts_signed(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        page = hall_web.PAGE_HTML
        source = page.split('// ------------------------------------------------------------------- comments', 1)[1] \
            .split('// ------------------------------------------------------------------- boot', 1)[0]
        script = r'''
const assert=require('node:assert/strict');
class Element {
  constructor(tag,attrs,children) {this.tag=tag;this.style={};Object.assign(this,attrs);this.children=children.flat(Infinity).filter(x=>x!==null&&x!==false&&x!==undefined);}
  replaceChildren(...children) {this.children=children.flat(Infinity);}
  querySelectorAll(tag) {return this.children.filter(x=>x instanceof Element).flatMap(x=>[...(x.tag===tag?[x]:[]),...x.querySelectorAll(tag)]);}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs||{},children);
const sheetEl=h('div',{hidden:true});
const document={getElementById:()=>sheetEl,querySelector:()=>null};
const window={confirm:()=>true};
const PREFIX='/hall',BOT='bot',NEEDS_TELEGRAM='need',MONTHS_GEN=[],responses=new Map(),lbList=[],lbIndex=0;
const avatar=()=>null,parseDate=()=>null,initData=()=>'signed';
let calls=[];
const fetch=async(url,options)=>{
  calls.push([url,options.method,options.body?JSON.parse(options.body):null]);
  const posted=options.body?JSON.parse(options.body):null;
  return {ok:true,json:async()=>({count:posted?1:0,comments:posted?[{id:1,text:posted.text,author:{name:'V',anonymous:false},mine:true,can_delete:true}]:[]})};
};
const flush=()=>new Promise(r=>setImmediate(r));
''' + source + r'''
(async()=>{
  const work={comment_key:'p1',comments:0};
  openComments(work); await flush();
  assert.equal(sheetEl.hidden,false);
  assert.deepEqual(calls.map(c=>c[1]),['GET']);
  const form=sheetEl.querySelectorAll('form')[0];
  const box=form.querySelectorAll('input')[0];
  assert.equal(box.type,'checkbox');
  assert.notEqual(box.checked,true);          // signed by default
  form.querySelectorAll('textarea')[0].value='Привет';
  await form.onsubmit({preventDefault(){}}); await flush();
  assert.deepEqual(calls.map(c=>c[1]),['GET','POST']);   // no follow-up GET
  assert.equal(calls[1][2].anonymous,false);
  assert.equal(calls[1][2].init_data,'signed');
  assert.equal(work.comments,1);
  closeComments();
  assert.equal(sheetEl.hidden,true);
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


    def test_the_comments_tab_asks_once_and_never_without_a_signed_user(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        source = hall_web.PAGE_HTML.split('// ------------------------------------------------------------------- comments', 1)[1] \
            .split('// ------------------------------------------------------------------- boot', 1)[0]
        script = r"""
const assert=require('node:assert/strict');
class Element {
  constructor(tag,attrs,children) {this.tag=tag;Object.assign(this,attrs);this.children=children.flat(Infinity).filter(x=>x!==null&&x!==false&&x!==undefined);}
  replaceChildren(...children) {this.children=children.flat(Infinity);}
  querySelectorAll(cls) {return this.children.filter(x=>x instanceof Element).flatMap(x=>[...((x.class||'').split(' ').includes(cls)?[x]:[]),...x.querySelectorAll(cls)]);}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs||{},children);
const document={getElementById:()=>h('div',{}),querySelector:()=>null};
const PREFIX='/hall',BOT='bot',BRAND='b',NEEDS_TELEGRAM='need',MONTHS_GEN=[],responses=new Map(),lbList=[],lbIndex=0;
const avatar=()=>null,parseDate=()=>null,picture=()=>null,dayLabel=()=>'',weekLabel=()=>'',emptyState=t=>h('p',{},t),telegramOnly=()=>h('p',{},'need');
const store={};const localStorage={getItem:k=>k in store?store[k]:null,setItem:(k,v)=>{store[k]=v;}};
let signed='',calls=[];
const initData=()=>signed;
const fetch=async(url,options)=>{calls.push(url);return {ok:true,json:async()=>({count:2,works:{p1:{comment_key:'p1',curator_work:true,thumb:'t'}},
  comments:[{id:9,work:'p1',text:'Новое',author:{name:'A',anonymous:false}},{id:3,work:'p1',text:'Старое',author:{name:'Аноним',anonymous:true}}]})};};
""" + source + r"""
(async()=>{
  let nodes=await screenTalk();
  assert.equal(calls.length,0);                                  // a browser asks nothing
  assert(JSON.stringify(nodes[2].children).includes('need'));
  signed='signed';
  nodes=await screenTalk();
  assert.deepEqual(calls,['/hall/api/comments/mine']);
  assert.equal(nodes[2].querySelectorAll('inboxItem').length,2);
  assert.equal(nodes[2].querySelectorAll('fresh').length,0);     // first visit: nothing marked
  assert.equal(store.hall_talk_seen,'9');
  store.hall_talk_seen='5';
  nodes=await screenTalk();
  assert.equal(nodes[2].querySelectorAll('inboxItem').filter(x=>x.class.includes('fresh')).length,1);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_viewer_has_the_comment_field_itself_and_posting_opens_the_list(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        source = hall_web.PAGE_HTML.split('// ------------------------------------------------------------------- comments', 1)[1] \
            .split('// ------------------------------------------------------------------- boot', 1)[0]
        script = r"""
const assert=require('node:assert/strict');
class Element {
  constructor(tag,attrs,children) {this.tag=tag;this.style={};this.value='';Object.assign(this,attrs);
    this.children=children.flat(Infinity).filter(x=>x!==null&&x!==false&&x!==undefined);}
  replaceChildren(...children) {this.children=children.flat(Infinity);}
  querySelectorAll(tag) {return this.children.filter(x=>x instanceof Element).flatMap(x=>[...(x.tag===tag?[x]:[]),...x.querySelectorAll(tag)]);}
}
const h=(tag,attrs,...children)=>new Element(tag,attrs||{},children);
const sheetEl=h('div',{hidden:true});
const document={getElementById:()=>sheetEl,querySelector:()=>null};
const window={confirm:()=>true};
const PREFIX='/hall',BOT='bot',NEEDS_TELEGRAM='need',MONTHS_GEN=[],responses=new Map();
let lbIndex=0,signed='signed';const lbList=[];
const avatar=()=>null,parseDate=()=>null,initData=()=>signed,telegramOnly=()=>null;
let calls=[];
const fetch=async(url,options)=>{
  calls.push([url,options.method]);
  const posted=options.body?JSON.parse(options.body):null;
  return {ok:true,json:async()=>({count:3,comments:[{id:9,text:posted?posted.text:'',author:{name:'V',anonymous:false},mine:true,can_delete:true}]})};
};
const flush=()=>new Promise(r=>setImmediate(r));
""" + source + r"""
(async()=>{
  const work={comment_key:'p1',comments:2};
  lbList.push(work);
  const form=inlineTalk(work);
  assert.equal(form.tag,'form');                                      // the field is there, no button to tap first
  const box=form.querySelectorAll('textarea')[0];
  assert.equal(box.placeholder,'Написать комментарий…');
  assert.equal(form.querySelectorAll('input')[0].type,'checkbox');     // «Анонимно», off
  box.value='Класс';
  await form.onsubmit({preventDefault(){}}); await flush();
  assert.deepEqual(calls.map(c=>c[1]),['POST']);                       // the list comes from the answer: no GET
  assert.equal(sheetEl.hidden,false);
  assert.equal(work.comments,3);
  assert.equal(box.value,'');
  signed='';                                                           // a browser: read only
  const reader=inlineTalk({comment_key:'p1',comments:2});
  assert.equal(reader.querySelectorAll('textarea').length,0);
  assert.equal(inlineTalk({comment_key:'p1',comments:0}),null);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_post_link_and_delete_sit_in_the_top_bar(self):
        page = hall_web.PAGE_HTML
        self.assertIn('<span class="lbActions" id="lbActions"></span>', page)
        show = page.split('function showWork(index) {', 1)[1].split('\nfunction ', 1)[0]
        self.assertIn('const actions = document.getElementById("lbActions");', show)
        self.assertIn('actions.append(adminDeleteButton(work))', show)
        self.assertNotIn('talkBtn', page)                    # no «Обсудить» button to tap first

if __name__ == '__main__':
    unittest.main()
