"""Independent curator ratings: persistence, access, bounded work, ingestion and HTTP."""

import asyncio
import io
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import curator
import curator_ingest
import hall_of_fame as hall
import hall_web
import vote_web
from tests.async_case import AsyncTestCase
from tests.test_vote_web import BOT_TOKEN, _init_data

CHAT = 'curator-test'
START = '2026-11-01T00:00:00+00:00'
POST = '2026-12-01T12:00:00+00:00'


def jpeg(color):
    stream = io.BytesIO()
    Image.new('RGB', (20, 30), color).save(stream, format='JPEG')
    return stream.getvalue()


class Store:
    def setup_store(self):
        self.temp = tempfile.TemporaryDirectory()
        self.patcher = patch('hall_of_fame._hall_dir', return_value=Path(self.temp.name))
        self.patcher.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.patcher.stop)
        hall._cache.clear()
        with patch('curator.now', return_value=START):
            curator.initialize(CHAT)
        # Sixteen ranked artists: the sixteenth cannot vote, even on a forged URL.
        contest = hall.Contest('week', CHAT, works=[
            hall.Work(str(i), i, 20-i, i, f'Artist {i}') for i in range(1,17)])
        hall.save_contest(contest)

    def add(self, work_id='100', author=100, posted=POST, color='red'):
        return curator.add_work(CHAT, work_id=work_id, author_id=author, name=f'Artist {author}',
            username=f'user{author}', text='#япокрасил Test', posted_at=posted, message_id=int(work_id),
            images=[(f'c_{work_id}.jpg', jpeg(color))])


class CuratorStoreTests(Store, unittest.TestCase):
    def setUp(self):
        self.setup_store()

    def test_only_current_top_fifteen_receive_permission(self):
        self.assertTrue(curator.is_curator(CHAT, 1))
        self.assertTrue(curator.is_curator(CHAT, 15))
        self.assertFalse(curator.is_curator(CHAT, 16))
        with self.assertRaises(PermissionError):
            curator.queue(CHAT, 16)
        self.assertTrue(hall_web.artists_payload(hall.snapshot(CHAT), '/hall')['artists'][14]['curator'])
        self.assertFalse(hall_web.artists_payload(hall.snapshot(CHAT), '/hall')['artists'][15]['curator'])

    def test_old_posts_are_portfolio_only_and_cutoff_survives_restart(self):
        self.add(posted='2026-10-01T00:00:00+00:00')
        self.assertEqual(curator.initialize(CHAT), START)
        self.assertEqual(curator.queue(CHAT,1), {'pending':0,'work':None})
        self.assertEqual(len(curator.gallery(CHAT,author=100)['works']),1)
        with self.assertRaises(ValueError):
            curator.queue(CHAT,1,vote=('100',8))

    def test_replayed_posts_and_exact_reposts_do_not_duplicate_work(self):
        self.assertTrue(self.add())
        self.assertFalse(self.add())
        self.assertFalse(self.add('101'))
        self.assertEqual(curator.queue(CHAT,1)['pending'],1)

    def test_older_original_found_after_repost_removes_queue_eligibility(self):
        self.add()
        curator.queue(CHAT,1,vote=('100',8))
        self.assertFalse(self.add('99',posted='2026-10-01T00:00:00+00:00'))
        self.assertEqual(curator.queue(CHAT,2)['pending'],0)
        work=curator.gallery(CHAT,author=100)['works'][0]
        self.assertTrue(work['historical'])
        self.assertIsNone(work['rating'])

    def test_read_requests_use_one_connection_and_zero_store_writes(self):
        self.add()
        changes=[]
        original=sqlite3.connect
        class Tracked(sqlite3.Connection):
            def close(self):
                changes.append(self.total_changes)
                super().close()
        def connect(*args,**kwargs):
            return original(*args,**kwargs,factory=Tracked)
        with patch('curator.sqlite3.connect',side_effect=connect) as opened:
            curator.queue(CHAT,1)
            self.assertEqual(opened.call_count,1)
            self.assertEqual(changes,[0])
            curator.gallery(CHAT,month='2026-12')
            self.assertEqual(opened.call_count,2)
            self.assertEqual(changes,[0,0])

    def test_cannot_vote_for_own_work(self):
        self.add(author=1)
        self.assertEqual(curator.queue(CHAT,1)['pending'],0)
        with self.assertRaises(PermissionError):
            curator.queue(CHAT,1,vote=('100',8))

    def test_fifth_vote_publishes_later_vote_recalculates_without_contest_points(self):
        before=hall.snapshot(CHAT).artists[0].score().points
        self.add()
        for user in range(1,5):
            curator.queue(CHAT,user,vote=('100',8))
        self.assertEqual(curator.gallery(CHAT,month='2026-12')['works'],[])
        curator.queue(CHAT,5,vote=('100',8))
        work=curator.gallery(CHAT,month='2026-12')['works'][0]
        self.assertEqual(work['rating']['medal'],1)
        self.assertEqual(work['rating']['ratings'],5)
        curator.queue(CHAT,6,vote=('100',0))
        work=curator.gallery(CHAT,month='2026-12')['works'][0]
        self.assertEqual(work['rating']['ratings'],6)
        self.assertEqual(work['rating']['medal'],2)
        self.assertEqual(hall.snapshot(CHAT).artists[0].score().points,before)

    def test_confirmation_is_immutable_and_idempotent_and_returns_next_work(self):
        self.add()
        self.add('101',color='blue')
        first=curator.queue(CHAT,1)
        self.assertIsNone(first['work']['rating'])
        with patch('curator.database', wraps=curator.database) as opened:
            after=curator.queue(CHAT,1,vote=('100',6))
            self.assertEqual(opened.call_count,1)
        self.assertEqual((after['pending'],after['work']['id']),(1,'101'))
        self.assertEqual(curator.queue(CHAT,1,vote=('100',6)),after)
        with self.assertRaises(ValueError):
            curator.queue(CHAT,1,vote=('100',8))
        self.assertEqual(curator.queue(CHAT,1,vote=('101',4)),{'pending':0,'work':None})

    def test_two_tabs_and_parallel_curators_do_not_lose_votes(self):
        self.add()
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(lambda user: curator.queue(CHAT,user,vote=('100',8)),[1,1,2,3,4,5]))
        self.assertEqual(curator.gallery(CHAT,month='2026-12')['works'][0]['ratings'],5)

    def test_invalid_level_is_rejected(self):
        self.add()
        for value in [True,5,'8',None,8.0]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                curator.queue(CHAT,1,vote=('100',value))

    def test_outlier_rule_and_community_boost(self):
        self.assertIsNone(curator.result([8]*4))
        self.assertEqual(curator.result([0]+[8]*9)['base'],8)
        self.assertEqual(curator.result([0,0]+[8]*8)['base'],6.4)
        self.assertEqual(curator.result([0]*5,10000)['score'],2)
        self.assertEqual(curator.result([4]*5,10000)['medal'],2)
        self.assertEqual(curator.result([8]*5,10000)['boost'],2)

    def test_month_rollover_keeps_archive_and_hiding_scores_keeps_photos(self):
        self.add()
        for user in range(1,6):
            curator.queue(CHAT,user,vote=('100',8))
        with patch('curator.now',return_value='2027-01-01T00:00:00+00:00'):
            data=curator.gallery(CHAT)
        self.assertEqual(data['month'],'2027-01')
        self.assertEqual(data['works'],[])
        self.assertIn('2026-12',data['months'])
        curator.set_hidden(CHAT,100,True)
        work=curator.gallery(CHAT,month='2026-12')['works'][0]
        self.assertIsNone(work['rating'])
        self.assertTrue(work['rating_hidden'])
        self.assertTrue(work['photos'])
        curator.set_hidden(CHAT,100,False)
        self.assertEqual(curator.gallery(CHAT,month='2026-12')['works'][0]['rating']['medal'],1)

    def test_late_album_photos_preserve_existing_votes(self):
        self.add()
        curator.queue(CHAT,1,vote=('100',8))
        curator.add_work(CHAT,work_id='100',author_id=100,name='A',username=None,text='#япокрасил',
            posted_at=POST,message_id=100,images=[('c_100.jpg',jpeg('red')),('c_100_1.jpg',jpeg('blue'))])
        self.assertEqual(len(curator.gallery(CHAT,author=100)['works'][0]['photos']),2)
        self.assertEqual(curator.queue(CHAT,1)['pending'],0)

    def test_portfolio_profile_exists_without_contest_participation(self):
        self.add()
        data=hall_web.artist_payload(hall.snapshot(CHAT),'/hall','100',None,entry=CHAT)['artist']
        self.assertIsNone(data['rank'])
        self.assertEqual(data['painted'][0]['id'],'100')
        self.assertEqual(data['points'],0)
        artists=hall_web.artists_payload(hall.snapshot(CHAT),'/hall',entry=CHAT)
        self.assertEqual([a['key'] for a in artists['painters']],['100'])

    def test_backup_contains_restorable_curator_votes_and_cutoff(self):
        import backup
        self.add()
        curator.queue(CHAT,1,vote=('100',8))
        with tempfile.TemporaryDirectory() as destination:
            archive, count=backup.build_backup({'hall_of_fame':Path(self.temp.name)},Path(destination))
            self.assertEqual(count,2)  # one contest JSON and one SQLite snapshot
            with zipfile.ZipFile(archive) as zipped:
                names=[n for n in zipped.namelist() if n.endswith('curator.sqlite3')]
                self.assertEqual(len(names),1)
                snapshot=sqlite3.connect(':memory:')
                try:
                    snapshot.deserialize(zipped.read(names[0]))
                    self.assertEqual(snapshot.execute('SELECT COUNT(*) FROM votes').fetchone()[0],1)
                    self.assertEqual(snapshot.execute("SELECT value FROM meta WHERE key='started_at'").fetchone()[0],START)
                finally:
                    snapshot.close()

    def test_missing_media_is_repaired_without_losing_votes(self):
        self.add()
        curator.queue(CHAT,1,vote=('100',8))
        (hall.media_dir(CHAT,'curator')/'c_100.jpg').unlink()
        self.assertEqual(curator.missing_media(CHAT),[100])
        self.assertFalse(curator.known_work(CHAT,'100',0,1))
        self.add()
        self.assertEqual(curator.missing_media(CHAT),[])
        self.assertEqual(curator.queue(CHAT,1)['pending'],0)


class CuratorApiTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()
        self.add()
        self.add('101',color='blue')
        app=vote_web.create_app(SimpleNamespace(telegram_bot_token=BOT_TOKEN),CHAT,lambda u:False,
            log=lambda *_:None,attach=lambda a:hall_web.attach(a,CHAT,log=lambda *_:None))
        self.client=TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_authentication_and_top15_are_enforced(self):
        path='/hall/api/curator/queue'
        for method in ['get','post']:
            response=await getattr(self.client,method)(path,**({'json':{}} if method=='post' else {}))
            self.assertEqual(response.status,401)
        response=await self.client.get(path,headers={'X-Telegram-Init-Data':_init_data(16)})
        self.assertEqual(response.status,403)
        response=await self.client.get(path,headers={'X-Telegram-Init-Data':_init_data(1)})
        self.assertEqual(response.status,200)
        self.assertIn('Server-Timing',response.headers)
        self.assertEqual(response.headers['Cache-Control'],'no-store')
        data=await response.json()
        self.assertIsNone(data['work']['rating'])

    async def test_vote_returns_next_work_without_another_get(self):
        response=await self.client.post('/hall/api/curator/queue',json={
            'init_data':_init_data(1),'work_id':'100','level':8})
        self.assertEqual(response.status,200)
        data=await response.json()
        self.assertEqual((data['pending'],data['work']['id']),(1,'101'))
        self.assertIn('Server-Timing',response.headers)

    async def test_gallery_is_public_and_validates_month(self):
        response=await self.client.get('/hall/api/curator/gallery?month=2026-12')
        self.assertEqual(response.status,200)
        data=await response.json()
        self.assertEqual(data['works'],[])
        response=await self.client.get('/hall/api/curator/gallery?month=2026-13')
        self.assertEqual(response.status,400)

    async def test_bad_request_bodies_do_not_crash(self):
        for path in ['queue','preferences']:
            response=await self.client.post('/hall/api/curator/'+path,json=[])
            self.assertEqual(response.status,400)

    async def test_preferences_require_signed_identity(self):
        response=await self.client.post('/hall/api/curator/preferences',json={'hidden':True})
        self.assertEqual(response.status,401)
        response=await self.client.post('/hall/api/curator/preferences',json={'init_data':_init_data(100),'hidden':True})
        self.assertEqual(response.status,200)
        with curator.database(CHAT) as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM preferences').fetchone()),(100,1))

    async def test_stalled_queue_does_not_delay_unrelated_http_request(self):
        entered=threading.Event()
        release=threading.Event()
        original=curator.queue
        def stalled(*args,**kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('test release missing')
            return original(*args,**kwargs)
        with patch('curator.queue',side_effect=stalled):
            pending=asyncio.create_task(self.client.get('/hall/api/curator/queue',headers={'X-Telegram-Init-Data':_init_data(1)}))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait,5))
                other=await asyncio.wait_for(self.client.get('/hall'),5)
                self.assertEqual(other.status,200)
                self.assertFalse(pending.done())
            finally:
                release.set()
                await pending


class IngestionTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()

    def message(self, mid=100, text='#япокрасил', group=None):
        return SimpleNamespace(id=mid,raw_text=text,grouped_id=group,sender_id=100,
            date=datetime.fromisoformat(POST),photo=True,document=None,fwd_from=None,
            reactions=None,replies=None,get_sender=AsyncMock(return_value=SimpleNamespace(first_name='Artist',last_name=None,username='artist')))

    async def test_album_caption_on_later_photo_is_one_work(self):
        one=self.message(text='',group=123)
        two=self.message(mid=101,group=123)
        client=SimpleNamespace(get_messages=AsyncMock(return_value=[two,one]),
            download_media=AsyncMock(side_effect=[jpeg('red'),jpeg('blue')]))
        self.assertTrue(await curator_ingest.import_post(client,object(),CHAT,two))
        work=curator.queue(CHAT,1)['work']
        self.assertEqual(work['id'],'123')
        self.assertEqual(len(work['photos']),2)
        self.assertEqual(work['post_url'],None)
        self.assertEqual(client.download_media.await_count,2)

    async def test_other_hashtags_and_forwards_do_not_enter_queue(self):
        client=SimpleNamespace(download_media=AsyncMock())
        for text in ['#итогинедели','#длягалереи','#япокрасилстарое']:
            self.assertFalse(await curator_ingest.import_post(client,None,CHAT,self.message(text=text)))
        forwarded=self.message()
        forwarded.fwd_from=object()
        self.assertFalse(await curator_ingest.import_post(client,None,CHAT,forwarded))
        client.download_media.assert_not_awaited()

    async def test_known_album_refresh_does_not_download_media_again(self):
        self.add()
        client=SimpleNamespace(download_media=AsyncMock())
        message=self.message()
        message.reactions=SimpleNamespace(results=[SimpleNamespace(count=12)])
        self.assertFalse(await curator_ingest.import_post(client,None,CHAT,message))
        client.download_media.assert_not_awaited()
        with curator.database(CHAT) as db:
            self.assertEqual(db.execute('SELECT engagement FROM works').fetchone()[0],12)

    async def test_failed_download_is_retried_instead_of_being_silently_skipped(self):
        client=SimpleNamespace(download_media=AsyncMock(return_value=None))
        with self.assertRaises(RuntimeError):
            await curator_ingest.import_post(client,None,CHAT,self.message())
        self.assertEqual(curator.queue(CHAT,1)['pending'],0)

    async def test_history_import_cursor_is_persistent_and_does_not_advance_on_failure(self):
        message=self.message()
        async def messages(*args,**kwargs):
            yield message
        client=SimpleNamespace(iter_messages=messages,get_messages=AsyncMock(return_value=[]),
            download_media=AsyncMock(return_value=jpeg('red')))
        with patch('telegram_fetch.resolve_chat',new=AsyncMock(return_value=object())):
            with patch('curator.now',return_value='2026-12-02T00:00:00+00:00'):
                await curator_ingest.sync(client,CHAT,log=lambda *_:None)
            with curator.database(CHAT) as db:
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='synced_at'").fetchone()[0], '2026-12-02T00:00:00+00:00')
            message.date=datetime.fromisoformat('2026-12-03T00:00:00+00:00')
            message.id=103
            client.download_media.side_effect=RuntimeError('network')
            with self.assertRaises(RuntimeError):
                await curator_ingest.sync(client,CHAT,log=lambda *_:None)
            with curator.database(CHAT) as db:
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='synced_at'").fetchone()[0], '2026-12-02T00:00:00+00:00')


class CuratorBotTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()

    async def test_bot_button_has_personal_pending_count(self):
        import bot_listener
        self.add()
        keyboard={'inline_keyboard':[]}
        await bot_listener._add_curator_button(CHAT,1,keyboard)
        self.assertEqual(keyboard['inline_keyboard'][0][0]['text'],'🎖 Оценка Куратора (1)')
        curator.queue(CHAT,1,vote=('100',8))
        keyboard={'inline_keyboard':[]}
        await bot_listener._add_curator_button(CHAT,1,keyboard)
        self.assertEqual(keyboard['inline_keyboard'][0][0]['text'],'🎖 Оценка Куратора (0)')

    async def test_bot_opens_webapp_for_curator_and_public_gallery_for_other_artist(self):
        import bot_listener
        from tests.test_hall_command import FakeApi
        cfg=SimpleNamespace(webapp_public_url='https://example.com')
        api=FakeApi()
        msg={'chat':{'id':1,'type':'private'},'from':{'id':1}}
        await bot_listener.handle_curator_command(api,cfg,msg,CHAT,'testbot')
        markup=api.sent[-1][1]
        self.assertEqual(markup['inline_keyboard'][0][0]['web_app']['url'],'https://example.com/hall#/curator')
        await bot_listener.handle_curator_command(api,cfg,dict(msg,**{'from':{'id':16}}),CHAT,'testbot')
        self.assertIn('топ-15',api.sent[-1][0])
        self.assertNotIn('web_app',api.sent[-1][1]['inline_keyboard'][0][0])


if __name__ == '__main__':
    unittest.main()
