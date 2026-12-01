"""Independent curator ratings: persistence, access, bounded work, ingestion and HTTP."""

import asyncio
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import curator
import curator_ingest
import hall_of_fame as hall
import hall_web
import stats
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
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CURATOR_VOTING_OPEN", None)
        self.temp = tempfile.TemporaryDirectory()
        self.patcher = patch('hall_of_fame._hall_dir', return_value=Path(self.temp.name) / 'hall')
        self.patcher.start()
        stats_patcher = patch('stats._stats_dir', return_value=Path(self.temp.name) / 'stats')
        stats_patcher.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.patcher.stop)
        self.addCleanup(stats_patcher.stop)
        hall._cache.clear()
        with patch('curator.now', return_value=START):
            curator.initialize(CHAT)
        # Sixteen ranked artists: the sixteenth has no automatic curator role.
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

    def test_work_links_accept_signed_album_ids_and_fit_telegram_start_limit(self):
        for work_id in ['100','-9223372036854775808','9223372036854775807']:
            token = curator.work_token(CHAT,work_id)
            self.assertLessEqual(len(token),64)
            self.assertEqual(curator.token_work_id(CHAT,token),work_id)
            with self.assertRaises(ValueError):
                curator.token_work_id('other-chat',token)

    def test_open_by_default_without_role_badge_or_notice_expansion(self):
        import curator_notices
        self.add()
        roster = stats.curator_ids(CHAT)
        with patch('stats._save_custom_badge_data', wraps=stats._save_custom_badge_data) as saved:
            for user in [16, 999]:
                self.assertTrue(curator.can_vote(CHAT, user))
                self.assertIsNotNone(curator.button(CHAT, user))
                self.assertEqual(curator.queue(CHAT, user)['pending'], 1)
                curator.queue(CHAT, user, vote=('100', 8))
                self.assertFalse(curator.is_curator(CHAT, user))
                self.assertNotIn('🎖 Куратор', [b.label for b in stats.custom_badges_for_user(CHAT, user)])
            self.assertEqual(saved.call_count, 0)
        self.assertEqual(stats.curator_ids(CHAT), roster)
        self.assertEqual(stats.custom_badge_holder_count(CHAT, stats.CURATOR_BADGE_ID), 15)
        self.assertEqual(set(curator_notices._prepare(CHAT)), roster)
        self.assertFalse(hall_web.artist_payload(hall.snapshot(CHAT), '/hall', '16', None)['artist']['curator'])

    def test_voting_flag_values_and_missing_identity(self):
        for flag in ['', '1', 'true', 'yes', 'on', ' TRUE ']:
            with self.subTest(flag=flag), patch.dict(os.environ, CURATOR_VOTING_OPEN=flag):
                self.assertTrue(curator.can_vote(CHAT, 16))
        for flag in ['0', 'false', 'no', 'off']:
            with self.subTest(flag=flag), patch.dict(os.environ, CURATOR_VOTING_OPEN=flag):
                self.assertFalse(curator.can_vote(CHAT, 16))
                self.assertIsNone(curator.button(CHAT, 16))
                self.assertTrue(curator.can_vote(CHAT, 1))
        for user in [None, '', 0, -1, True, 'forged']:
            with self.subTest(user=user):
                self.assertFalse(curator.can_vote(CHAT, user))
                self.assertIsNone(curator.button(CHAT, user))
                with self.assertRaises(PermissionError):
                    curator.queue(CHAT, user)

    @patch.dict(os.environ, CURATOR_VOTING_OPEN='1')
    def test_switching_access_preserves_votes_rating_counts_and_publication(self):
        self.add()
        for user in range(16, 21):
            curator.queue(CHAT, user, vote=('100', 8))
        def snapshot():
            with curator.database(CHAT) as db:
                return ([tuple(r) for r in db.execute('SELECT * FROM votes ORDER BY user_id')],
                        db.execute("SELECT published_at FROM works WHERE id='100'").fetchone()[0])
        before = snapshot()
        self.assertEqual(len(before[0]), 5)
        self.assertIsNotNone(before[1])
        published = curator.gallery(CHAT, month='2026-12')
        self.assertEqual(published['works'][0]['ratings'], 5)
        self.assertEqual(published['works'][0]['rating']['score'], 8)
        self.assertEqual(curator.artist_score(published['works'])['score'], 8)
        with patch.dict(os.environ, CURATOR_VOTING_OPEN='0'):
            for user in [16, 21]:
                self.assertIsNone(curator.button(CHAT, user))
                with self.assertRaises(PermissionError):
                    curator.queue(CHAT, user)
                with self.assertRaises(PermissionError):
                    curator.queue(CHAT, user, vote=('100', 0))
            self.assertEqual(curator.gallery(CHAT, month='2026-12'), published)
            self.assertEqual(snapshot(), before)
            # Real curators still contribute; the five ordinary users remain counted.
            curator.queue(CHAT, 1, vote=('100', 0))
            work = curator.gallery(CHAT, month='2026-12')['works'][0]
            self.assertEqual((work['ratings'], work['rating']['score']), (6, 6.67))
        self.assertIsNotNone(curator.button(CHAT, 16))
        self.assertEqual(curator.queue(CHAT, 16), {'pending': 0, 'work': None})
        curator.queue(CHAT, 16, vote=('100', 8))  # identical retry is harmless
        with self.assertRaises(ValueError):
            curator.queue(CHAT, 16, vote=('100', 0))
        after = snapshot()
        self.assertEqual([r for r in after[0] if r[1] != 1], before[0])
        self.assertEqual(after[1], before[1])

    @patch.dict(os.environ, CURATOR_VOTING_OPEN="0")
    def test_only_current_top_fifteen_receive_permission(self):
        self.assertTrue(curator.is_curator(CHAT, 1))
        self.assertTrue(curator.is_curator(CHAT, 15))
        self.assertFalse(curator.is_curator(CHAT, 16))
        with self.assertRaises(PermissionError):
            curator.queue(CHAT, 16)
        self.assertTrue(hall_web.artists_payload(hall.snapshot(CHAT), '/hall')['artists'][14]['curator'])
        self.assertFalse(hall_web.artists_payload(hall.snapshot(CHAT), '/hall')['artists'][15]['curator'])

    def test_curator_badge_is_registered_and_top_fifteen_see_it_in_the_bot(self):
        self.assertIn('🎖 Куратор',[b.label for b in stats.list_custom_badges(CHAT)])
        self.assertIn('🎖 Куратор',[b.label for b in stats.custom_badges_for_user(CHAT,1)])
        self.assertNotIn('🎖 Куратор',[b.label for b in stats.custom_badges_for_user(CHAT,16)])
        self.assertEqual(stats.custom_badge_holder_count(CHAT,stats.CURATOR_BADGE_ID),15)
        with patch('stats._save_custom_badge_data',wraps=stats._save_custom_badge_data) as saved:
            stats.ensure_curator_badge(CHAT)
            self.assertEqual(saved.call_count,0)

    def test_manual_badge_grants_role_outside_top_fifteen_and_does_not_stack(self):
        for _ in range(2):
            badge,changed,count=stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,16,'Artist 16',1,'Admin',stack=True)
            self.assertEqual(count,1)
        self.assertFalse(changed)
        self.assertTrue(curator.is_curator(CHAT,16))
        self.assertEqual([b.label for b in stats.custom_badges_for_user(CHAT,16)],['🎖 Куратор'])
        self.assertTrue(hall_web.artist_payload(hall.snapshot(CHAT),'/hall','16',None)['artist']['curator'])
        self.assertEqual(stats.custom_badge_holder_count(CHAT,stats.CURATOR_BADGE_ID),16)

    def test_manual_badge_without_contest_participation_also_opens_profile_and_queue(self):
        self.add(author=100)
        stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,100,'Painter',1,'Admin')
        self.assertTrue(curator.is_curator(CHAT,100))
        profile=hall_web.artist_payload(hall.snapshot(CHAT),'/hall','100',None,entry=CHAT)['artist']
        self.assertTrue(profile['curator'])
        self.assertEqual(curator.queue(CHAT,100)['pending'],0)  # cannot assess own work

    @patch.dict(os.environ, CURATOR_VOTING_OPEN="0")
    def test_revoke_removes_manual_and_automatic_roles_and_regrant_restores_access(self):
        for user in [1,16]:
            if user==16:
                stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,user,'Artist',1,'Admin')
            badge,holder,left=stats.revoke_custom_badge_from(CHAT,stats.CURATOR_BADGE_ID,[999,user])
            self.assertEqual((holder,left),(str(user),0))
            self.assertFalse(curator.is_curator(CHAT,user))
            self.assertNotIn('🎖 Куратор',[b.label for b in stats.custom_badges_for_user(CHAT,user)])
            self.assertNotIn(stats.CURATOR_BADGE_ID,[b.badge_id for b in stats.custom_badges_held(CHAT,[user])])
            with self.assertRaises(PermissionError):
                curator.queue(CHAT,user)
            curator.initialize(CHAT)
            self.assertFalse(curator.is_curator(CHAT,user))
            stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,user,'Artist',1,'Admin')
            self.assertTrue(curator.is_curator(CHAT,user))

    def test_only_the_functional_badge_grants_access(self):
        other=stats.create_custom_badge(CHAT,'🏅','Куратор',1,'Admin')
        stats.give_custom_badge(CHAT,other.badge_id,16,'Artist',1,'Admin')
        self.assertFalse(curator.is_curator(CHAT,16))
        with self.assertRaises(ValueError):
            stats.delete_custom_badge(CHAT,stats.CURATOR_BADGE_ID)
        with self.assertRaises(ValueError):
            stats.rename_custom_badge(CHAT,stats.CURATOR_BADGE_ID,'Новое имя')

    def test_manual_grant_pins_automatic_role_even_after_leaving_the_top(self):
        empty=hall.build_hall([])
        self.assertFalse(curator.is_curator(CHAT,1,empty))
        stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,1,'Artist',1,'Admin')
        self.assertTrue(curator.is_curator(CHAT,1,empty))

    def test_artist_list_reads_badge_store_once_for_all_sixteen_artists(self):
        with patch('stats._load_custom_badge_data',wraps=stats._load_custom_badge_data) as loaded:
            hall_web.artists_payload(hall.snapshot(CHAT),'/hall',entry=CHAT)
            self.assertEqual(loaded.call_count,1)

    def test_bulk_badge_awards_load_once_and_save_once(self):
        targets=[dict(user_id=i,display_name=f'Artist {i}') for i in range(100,130)]
        with patch('stats._load_custom_badge_data',wraps=stats._load_custom_badge_data) as loaded, \
                patch('stats._save_custom_badge_data',wraps=stats._save_custom_badge_data) as saved:
            results=stats.give_custom_badges(CHAT,stats.CURATOR_BADGE_ID,targets,1,'Admin',stack=True)
            self.assertEqual(loaded.call_count,1)
            self.assertEqual(saved.call_count,1)
        self.assertEqual(len(results),30)
        self.assertEqual({r[2] for r in results},{1})
        with patch('stats._save_custom_badge_data',wraps=stats._save_custom_badge_data) as saved:
            stats.give_custom_badges(CHAT,stats.CURATOR_BADGE_ID,targets,1,'Admin',stack=True)
            self.assertEqual(saved.call_count,0)

    def test_parallel_manual_awards_preserve_every_recipient(self):
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(lambda user: stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,user,'Artist',1,'Admin'),range(100,120)))
        self.assertTrue(set(map(str,range(100,120))).issubset(stats.curator_ids(CHAT)))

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
            archive, count=backup.build_backup({'hall_of_fame':hall._hall_dir()},Path(destination))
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


class RatingBackfillTests(Store, unittest.TestCase):
    def setUp(self):
        self.setup_store()
        with curator.database(CHAT) as db:
            db.execute("UPDATE meta SET value='2026-12-01T00:00:00+00:00' WHERE key='started_at'")
            db.execute("DELETE FROM meta WHERE key LIKE 'rating_%'")

    def test_previous_week_is_promoted_in_one_transaction_without_losing_votes(self):
        self.add('90',posted='2026-11-22T20:59:59+00:00',color='black')
        self.add('91',posted='2026-11-22T21:00:00+00:00',color='blue')
        self.add('92',posted='2026-11-24T12:00:00+00:00',color='green')
        self.add('100',posted=POST,color='red')
        for user in range(1,6):
            curator.queue(CHAT,user,vote=('100',8))
        with curator.database(CHAT) as db:
            before_votes=[tuple(r) for r in db.execute('SELECT * FROM votes ORDER BY user_id')]
            published=db.execute("SELECT published_at FROM works WHERE id='100'").fetchone()[0]
        original=sqlite3.connect
        statements=[]
        def connect(*args,**kwargs):
            db=original(*args,**kwargs)
            db.set_trace_callback(statements.append)
            return db
        with patch('curator.resolve_timezone',return_value=ZoneInfo('Europe/Moscow')), \
                patch('curator.sqlite3.connect',side_effect=connect) as opened:
            self.assertEqual(curator.initialize(CHAT),'2026-12-01T00:00:00+00:00')
            self.assertEqual(opened.call_count,1)
        self.assertEqual(sum(s.startswith('UPDATE works') for s in statements),1)
        self.assertEqual(sum(s=='COMMIT' for s in statements),1)
        with curator.database(CHAT) as db:
            self.assertEqual({r['id']:r['eligible'] for r in db.execute('SELECT id,eligible FROM works')},
                             {'90':0,'91':1,'92':1,'100':1})
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM votes ORDER BY user_id')],before_votes)
            self.assertEqual(db.execute("SELECT published_at FROM works WHERE id='100'").fetchone()[0],published)
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='rating_backfill_promoted'").fetchone()[0],'2')
        pending=curator.queue(CHAT,1)
        self.assertEqual(pending['pending'],2)
        self.assertEqual(pending['work']['id'],'91')

    def test_backfill_is_idempotent_and_does_not_roll_forward_after_restart(self):
        self.add('92',posted='2026-11-24T12:00:00+00:00')
        with patch('curator.resolve_timezone',return_value=ZoneInfo('Europe/Moscow')):
            curator.initialize(CHAT)
            curator.queue(CHAT,1,vote=('92',6))
            with patch('curator.now',return_value='2027-01-20T00:00:00+00:00'):
                curator.initialize(CHAT)
        self.assertEqual(curator.queue(CHAT,2)['work']['id'],'92')
        self.assertEqual(curator.queue(CHAT,1)['pending'],0)
        with curator.database(CHAT) as db:
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='rating_backfill_promoted'").fetchone()[0],'1')
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='rating_started_at'").fetchone()[0],
                             '2026-11-22T21:00:00+00:00')

    def test_newly_imported_previous_week_posts_use_the_extended_cutoff(self):
        with patch('curator.resolve_timezone',return_value=ZoneInfo('Europe/Moscow')):
            curator.initialize(CHAT)
        self.add('92',posted='2026-11-24T12:00:00+00:00')
        self.add('90',posted='2026-11-22T20:59:59+00:00',color='blue')
        self.assertEqual(curator.queue(CHAT,1)['pending'],1)
        self.assertEqual(curator.queue(CHAT,1)['work']['id'],'92')

    def test_existing_earlier_eligibility_is_not_narrowed(self):
        with curator.database(CHAT) as db:
            db.execute("UPDATE meta SET value=? WHERE key='started_at'",(START,))
        with patch('curator.resolve_timezone',return_value=ZoneInfo('Europe/Moscow')):
            curator.initialize(CHAT)
        self.add('92',posted='2026-11-05T12:00:00+00:00')
        self.assertEqual(curator.queue(CHAT,1)['pending'],1)


class CuratorApiTests(Store, AsyncTestCase):
    async def telegram_launch_request(self, url, user):
        """Run Hall's real router/request code with Telegram's launch fragment.

        Telegram's urlAppendHashParams (telegram.org/js/telegram-web-app.js) adds
        ?tgWebAppData=... to a path-only hash, or & after an existing hash query.
        Use synthetic signed initData, and replay the captured request against aiohttp.
        """
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not available')
        request_source = hall_web.PAGE_HTML.split('async function curatorRequest(', 1)[1].split('\nasync function screenRated()', 1)[0]
        router_source = hall_web.PAGE_HTML.split('// ------------------------------------------------------------------- router', 1)[1].split('// ------------------------------------------------------------------- lightbox', 1)[0]
        script = r'''
const location=new URL(process.argv[1]);
const fragment=location.hash.slice(1);
location.hash += (/[=?]/.test(fragment)?'&':fragment?'?':'') + new URLSearchParams({tgWebAppData:process.argv[2],tgWebAppVersion:'8.0',tgWebAppPlatform:'android'});
const window={Telegram:{WebApp:{initData:process.argv[2]}},scrollY:0,scrollTo(){}};
const document={readyState:'complete',querySelectorAll:()=>[]};
const PREFIX='/hall', scrolls=new Map(), tg=()=>window.Telegram.WebApp;
const app={replaceChildren(){}},h=()=>({});
const screenRated=()=>[],screenHome=()=>[],screenContests=()=>[],screenContest=()=>[],screenArtists=()=>[],screenArtist=()=>[],screenThemes=()=>[];
let request;
const fetch=async(url,options)=>{request={url,...options};return {ok:true,json:async()=>[]};};
async function screenCurator(target) {
  return curatorRequest('queue'+(target?'?target='+encodeURIComponent(target):''));
}
''' + '\nasync function curatorRequest(' + request_source + router_source + r'''
route().then(()=>{
  if (!request) throw Error('launch did not reach the curator queue');
  process.stdout.write(JSON.stringify(request));
}).catch(e=>{console.error(e);process.exitCode=1;});
'''
        init_data = _init_data(user)
        result = await asyncio.to_thread(subprocess.run, [node, '-e', script, url, init_data],
                                         capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        request = json.loads(result.stdout)
        self.assertEqual(request['headers']['X-Telegram-Init-Data'], init_data)
        return request

    async def test_live_receipt_start_telegram_launch_selects_exact_work(self):
        from tests.test_hall_command import _cfg
        cfg = _cfg()
        cfg.telegram_bot_token = 'test-token'
        for index, grouped_id in enumerate([None, -9223372036854775808, 9223372036854775807]):
            with self.subTest(grouped_id=grouped_id):
                message = IngestionTests.message(self, mid=300+index*2, group=grouped_id)
                group = [message]
                if grouped_id is not None:
                    group.append(IngestionTests.message(self, mid=message.id+1, text='', group=grouped_id))
                client = SimpleNamespace(get_messages=AsyncMock(return_value=group),
                    download_media=AsyncMock(return_value=jpeg(['green', 'yellow', 'purple'][index])))
                api = SimpleNamespace(get_me=AsyncMock(return_value={'username': 'testbot'}), send_message=AsyncMock())
                self.assertTrue(await curator_ingest.capture_live(client, -100123, CHAT, message, cfg, api=api))
                token = api.send_message.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]['url'].split('?start=')[1]
                work_id = str(grouped_id or message.id)
                # Include a previously sent payload from the original producer.
                legacy = 'cw_' + hashlib.sha256(CHAT.encode()).hexdigest()[:16] + '_' + work_id
                for start_token in dict.fromkeys([token, legacy]):
                    for user, state in [(16, 'ready'), (100, 'self')]:
                        call = await self.open_receipt(api, cfg, start_token, user=user)
                        url = call.kwargs['reply_markup']['inline_keyboard'][0][0]['web_app']['url']
                        request = await self.telegram_launch_request(url, user)
                        response = await self.client.get(request['url'], headers=request['headers'])
                        data = await response.json()
                        self.assertEqual(response.status, 200, data)
                        self.assertEqual((data['work']['id'], data['target_state']), (work_id, state))
                        self.assertEqual(len(data['work']['photos']), len(group))
                        self.assertEqual(response.headers['Cache-Control'], 'no-store')
                        self.assertIn('Server-Timing', response.headers)
                response = await self.client.post('/hall/api/curator/queue',
                    json={'init_data': _init_data(100), 'work_id': work_id, 'level': 8})
                self.assertEqual(response.status, 403)
                response = await self.client.post('/hall/api/curator/queue',
                    json={'init_data': _init_data(16), 'work_id': work_id, 'level': 8})
                self.assertEqual((await response.json())['work']['id'], '100')

    async def open_receipt(self, api, cfg, token, *, entry=CHAT, user=16):
        """Exercise the actual /start dispatcher and extract its Mini App target."""
        import bot_listener
        cfg.listener_allowed_chats = [entry]
        cfg.stats_enabled = False
        api.send_message.reset_mock()
        with patch.object(bot_listener, '_note_bot_user', new=AsyncMock()):
            await bot_listener._dispatch_update({'message': {'message_id': 1,
                'chat': {'id': user, 'type': 'private'}, 'from': {'id': user}, 'text': '/start '+token}},
                api, None, cfg, None, 'testbot', 1, set(), asyncio.Queue(), set(), entry,
                {}, {}, {}, {}, log=lambda *_: None)
        return api.send_message.call_args

    async def test_receipt_start_album_range_and_same_hall_chat_representations(self):
        from tests.test_hall_command import _cfg
        # Hall treats these as the same store; receipt validation must agree.
        ingestion_entry = '  CURATOR-TEST  '
        self.assertEqual(hall._key(ingestion_entry), hall._key(CHAT))
        cfg = _cfg()
        cfg.telegram_bot_token = 'test-token'
        for index, grouped_id in enumerate([None, -9223372036854775808, 9223372036854775807]):
            with self.subTest(grouped_id=grouped_id):
                mid = 200 + index * 2
                message = IngestionTests.message(self, mid=mid, group=grouped_id)
                group = [message]
                if grouped_id is not None:
                    group.append(IngestionTests.message(self, mid=mid+1, text='', group=grouped_id))
                client = SimpleNamespace(get_messages=AsyncMock(return_value=group),
                    download_media=AsyncMock(return_value=jpeg(['green', 'yellow', 'purple'][index])))
                api = SimpleNamespace(get_me=AsyncMock(return_value={'username': 'testbot'}),
                    send_message=AsyncMock())
                self.assertTrue(await curator_ingest.capture_live(client, -100123, ingestion_entry,
                    message, cfg, api=api))
                token = api.send_message.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]['url'].split('?start=')[1]
                self.assertLessEqual(len(token), 64)
                call = await self.open_receipt(api, cfg, token)
                self.assertIn('reply_markup', call.kwargs, call.args)
                url = call.kwargs['reply_markup']['inline_keyboard'][0][0]['web_app']['url']
                self.assertEqual(url, 'https://example.com/hall#/curator/'+token)
                work_id = str(grouped_id or mid)
                path = '/hall/api/curator/queue'
                for user, state in [(16, 'ready'), (100, 'self')]:
                    if user == 100:
                        call = await self.open_receipt(api, cfg, token, user=user)
                        self.assertEqual(call.kwargs['reply_markup']['inline_keyboard'][0][0]['web_app']['url'], url)
                    response = await self.client.get(path+'?target='+url.split('#/curator/')[1],
                        headers={'X-Telegram-Init-Data': _init_data(user)})
                    data = await response.json()
                    self.assertEqual((response.status, data['work']['id'], data['target_state']),
                                     (200, work_id, state))
                    self.assertEqual(len(data['work']['photos']), len(group))
                    self.assertEqual(response.headers['Cache-Control'], 'no-store')
                    self.assertIn('Server-Timing', response.headers)
                response = await self.client.post(path, json={'init_data': _init_data(100),
                    'work_id': work_id, 'level': 8})
                self.assertEqual(response.status, 403)
                response = await self.client.post(path, json={'init_data': _init_data(16),
                    'work_id': work_id, 'level': 8})
                self.assertEqual((await response.json())['work']['id'], '100')

    async def test_legacy_receipt_start_and_rejected_tokens(self):
        from tests.test_hall_command import _cfg
        # Literal old producer algorithm, independent of the current work_token.
        entry = CHAT.upper()
        legacy = 'cw_' + hashlib.sha256(entry.encode()).hexdigest()[:16] + '_101'
        api = SimpleNamespace(send_message=AsyncMock())
        cfg = _cfg()
        call = await self.open_receipt(api, cfg, legacy, entry=entry)
        url = call.kwargs['reply_markup']['inline_keyboard'][0][0]['web_app']['url']
        self.assertEqual(url, 'https://example.com/hall#/curator/'+curator.work_token(CHAT, '101'))
        request = await self.telegram_launch_request(url, 16)
        response = await self.client.get(request['url'], headers=request['headers'])
        self.assertEqual((await response.json())['work']['id'], '101')
        missing = curator.work_token(CHAT, '999')
        call = await self.open_receipt(api, cfg, missing)
        url = call.kwargs['reply_markup']['inline_keyboard'][0][0]['web_app']['url']
        response = await self.client.get('/hall/api/curator/queue?target='+url.split('#/curator/')[1],
            headers={'X-Telegram-Init-Data': _init_data(16)})
        self.assertEqual(await response.json(), {'pending': 0, 'work': None, 'target_state': 'unavailable'})
        for token, error in [(legacy+'_broken', 'Ссылка на работу недействительна.'),
                             (legacy+'=broken', 'Ссылка на работу недействительна.'),
                             (curator.work_token('other-chat', '101'), 'Эта работа недоступна в этом чате.')]:
            call = await self.open_receipt(api, cfg, token)
            self.assertEqual(call.args[1], error)
            self.assertNotIn('reply_markup', call.kwargs)
            # A forged direct Mini App URL must not bypass the same validation.
            request = await self.telegram_launch_request('https://example.com/hall#/curator/'+token, 16)
            response = await self.client.get(request['url'], headers=request['headers'])
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())['error'], error)

    async def test_live_receipt_to_specific_work_then_next_from_post(self):
        import bot_listener
        from tests.test_hall_command import _cfg
        message = IngestionTests.message(self, mid=102)
        client = SimpleNamespace(download_media=AsyncMock(return_value=jpeg('green')))
        api = SimpleNamespace(get_me=AsyncMock(return_value={'username':'testbot'}), send_message=AsyncMock())
        cfg = _cfg()
        cfg.telegram_bot_token = 'test-token'
        self.assertTrue(await curator_ingest.capture_live(client, -100123, CHAT, message, cfg, api=api))
        args, kwargs = api.send_message.call_args
        self.assertEqual(args, (-100123, 'Работа принята.'))
        self.assertEqual(kwargs['reply_to_message_id'], 102)
        button = kwargs['reply_markup']['inline_keyboard'][0][0]
        self.assertEqual(button['text'], 'Оценить работу')
        self.assertNotIn('web_app', button)
        token = button['url'].split('?start=')[1]
        cfg.listener_allowed_chats = []
        cfg.stats_enabled = False
        with patch.object(bot_listener, '_note_bot_user', new=AsyncMock()):
            await bot_listener._dispatch_update({'message':{'message_id':1,
                'chat':{'id':16,'type':'private'},'from':{'id':16},'text':'/start '+token}},
                api,None,cfg,None,'testbot',1,set(),asyncio.Queue(),set(),CHAT,{},{},{},{},log=lambda *_:None)
        url = api.send_message.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]['web_app']['url']
        self.assertEqual(url, 'https://example.com/hall#/curator/'+token)
        path = '/hall/api/curator/queue'
        headers = {'X-Telegram-Init-Data':_init_data(16)}
        original_database = curator.database
        reads, writes = [], []
        @contextmanager
        def measured_database(entry):
            with original_database(entry) as db:
                db.set_trace_callback(lambda sql: reads.append(sql) if sql.lstrip().upper().startswith('SELECT') else None)
                yield db
                writes.append(db.total_changes)
        with patch('curator._queue', side_effect=AssertionError('ordinary queue must not load')), \
                patch('curator.database', side_effect=measured_database) as opened:
            response = await self.client.get(path+'?target='+token, headers=headers)
            data = await response.json()
            self.assertEqual(opened.call_count, 1)
        self.assertEqual(len(reads),2)
        self.assertEqual(writes,[0])
        self.assertEqual((response.status, data['work']['id'], data['target_state']), (200, '102', 'ready'))
        self.assertEqual(len(data['work']['photos']), 1)
        self.assertIsNone(data['work']['rating'])
        response = await self.client.post(path, headers=headers, json={'work_id':'102','level':8})
        next_work = await response.json()
        self.assertEqual(next_work['work']['id'], '100')
        response = await self.client.post(path, headers=headers, json={'work_id':'102','level':8})
        self.assertEqual(await response.json(), next_work)
        with curator.database(CHAT) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM votes').fetchone()[0], 1)
        for user, state in [(100,'self'), (16,'rated')]:
            response = await self.client.get(path+'?target='+token, headers={'X-Telegram-Init-Data':_init_data(user)})
            data = await response.json()
            self.assertEqual((data['work']['id'],data['target_state']), ('102',state))

    async def test_target_validation_access_and_missing_work(self):
        path = '/hall/api/curator/queue?target='
        for token, status in [(curator.work_token(CHAT,'999'),200),
                              (curator.work_token('other-chat','100'),400), ('bad',400)]:
            response = await self.client.get(path+token, headers={'X-Telegram-Init-Data':_init_data(16)})
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertIn('Server-Timing', response.headers)
            if status == 200:
                self.assertEqual(await response.json(), {'pending':0,'work':None,'target_state':'unavailable'})
        token = curator.work_token(CHAT,'100')
        response = await self.client.get(path+token)
        self.assertEqual(response.status, 401)
        with patch.dict(os.environ, CURATOR_VOTING_OPEN='0'):
            response = await self.client.get(path+token, headers={'X-Telegram-Init-Data':_init_data(16)})
            self.assertEqual(response.status, 403)
        with curator.database(CHAT) as db:
            db.execute("UPDATE works SET eligible=0 WHERE id='100'")
        response = await self.client.get(path+token, headers={'X-Telegram-Init-Data':_init_data(16)})
        self.assertEqual((await response.json())['target_state'], 'unavailable')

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

    async def test_open_access_still_requires_auth_and_enforces_immutable_nonself_votes(self):
        path = '/hall/api/curator/queue'
        for headers in [{}, {'X-Telegram-Init-Data': _init_data(16) + 'forged'}]:
            for method in ['get', 'post']:
                response = await getattr(self.client, method)(path, headers=headers,
                    **({'json': {'user_id': 16, 'work_id': '100', 'level': 8}} if method == 'post' else {}))
                self.assertEqual(response.status, 401)
        headers = {'X-Telegram-Init-Data': _init_data(16)}
        response = await self.client.get(path, headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['pending'], 2)
        body = {'work_id': '100', 'level': 8}
        original = curator.queue
        loop_thread = threading.get_ident()
        def checked(*args, **kwargs):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            return original(*args, **kwargs)
        with patch('curator.queue', side_effect=checked) as queued, \
                patch('curator.database', wraps=curator.database) as opened:
            response = await self.client.post(path, headers=headers, json=body)
            self.assertEqual(response.status, 200)
            next_work = await response.json()
            self.assertEqual(queued.call_count, 1)
            self.assertEqual(opened.call_count, 1)
        self.assertEqual((next_work['pending'], next_work['work']['id']), (1, '101'))
        self.assertIn('Server-Timing', response.headers)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        response = await self.client.post(path, headers=headers, json=body)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), next_work)
        for user, level, expected in [(16, 0, 400), (100, 8, 403)]:
            response = await self.client.post(path, json={
                'init_data': _init_data(user), 'work_id': '100', 'level': level})
            self.assertEqual(response.status, expected)
            self.assertIn('Server-Timing', response.headers)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        with patch.dict(os.environ, CURATOR_VOTING_OPEN='0'):
            for method in ['get', 'post']:
                response = await getattr(self.client, method)(path, headers=headers,
                    **({'json': {'work_id': '101', 'level': 8}} if method == 'post' else {}))
                self.assertEqual(response.status, 403)
                self.assertEqual(response.headers['Cache-Control'], 'no-store')
                self.assertIn('Server-Timing', response.headers)
        response = await self.client.get(path, headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), next_work)

    @patch.dict(os.environ, CURATOR_VOTING_OPEN="0")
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
        self.assertEqual(data['work']['author']['username'],'user100')
        self.assertEqual(data['work']['author']['telegram'],'https://t.me/user100')
        self.assertEqual(data['work']['author']['avatar'],'/hall/avatar/100')

    async def test_vote_returns_next_work_without_another_get(self):
        response=await self.client.post('/hall/api/curator/queue',json={
            'init_data':_init_data(1),'work_id':'100','level':8})
        self.assertEqual(response.status,200)
        data=await response.json()
        self.assertEqual((data['pending'],data['work']['id']),(1,'101'))
        self.assertIn('Server-Timing',response.headers)

    @patch.dict(os.environ, CURATOR_VOTING_OPEN="0")
    async def test_manual_badge_controls_signed_queue_and_vote_permissions_immediately(self):
        headers={'X-Telegram-Init-Data':_init_data(16)}
        response=await self.client.get('/hall/api/curator/queue',headers=headers)
        self.assertEqual(response.status,403)
        stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,16,'Artist 16',1,'Admin')
        response=await self.client.get('/hall/api/curator/queue',headers=headers)
        self.assertEqual(response.status,200)
        response=await self.client.post('/hall/api/curator/queue',headers=headers,json={'work_id':'100','level':8})
        self.assertEqual(response.status,200)
        stats.revoke_custom_badge(CHAT,stats.CURATOR_BADGE_ID,16)
        response=await self.client.post('/hall/api/curator/queue',headers=headers,json={'work_id':'101','level':8})
        self.assertEqual(response.status,403)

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
    async def test_reposts_forwards_and_other_tags_never_send_receipts(self):
        self.add()
        api = SimpleNamespace(get_me=AsyncMock(),send_message=AsyncMock())
        cfg = SimpleNamespace(telegram_bot_token='test',webapp_public_url='https://example.com')
        client = SimpleNamespace(download_media=AsyncMock(return_value=jpeg('red')))
        forwarded = self.message(mid=102)
        forwarded.fwd_from = object()
        for message in [self.message(mid=101),forwarded,self.message(mid=103,text='#япокрасилстарое')]:
            self.assertFalse(await curator_ingest.capture_live(client,-100123,CHAT,message,cfg,api=api))
        self.assertEqual(api.send_message.await_count,0)
        self.assertEqual(curator.queue(CHAT,1)['pending'],1)

    async def test_live_album_parallel_events_and_restart_send_one_receipt(self):
        one, two = self.message(text='',group=123), self.message(mid=101,group=123)
        client = SimpleNamespace(get_messages=AsyncMock(return_value=[two,one]),
            download_media=AsyncMock(side_effect=lambda *a, **k: jpeg('red' if a[0].id==100 else 'blue')))
        api = SimpleNamespace(get_me=AsyncMock(return_value={'username':'testbot'}), send_message=AsyncMock())
        cfg = SimpleNamespace(telegram_bot_token='test',webapp_public_url='https://example.com')
        await asyncio.gather(*(curator_ingest.capture_live(client,-100123,CHAT,two,cfg,api=api) for _ in range(3)))
        await curator_ingest.capture_live(client,-100123,CHAT,two,cfg,api=api)
        self.assertEqual(api.send_message.await_count, 1)
        self.assertEqual(api.send_message.call_args.kwargs['reply_to_message_id'],100)
        self.assertEqual(curator.queue(CHAT,1)['pending'],1)
        with curator.database(CHAT) as db:
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='receipt:123'").fetchone()[0],'sent')

    async def test_background_import_and_media_repair_never_get_live_receipts(self):
        client = SimpleNamespace(download_media=AsyncMock(return_value=jpeg('red')))
        message = self.message()
        self.assertTrue(await curator_ingest.import_post(client,None,CHAT,message))
        api = SimpleNamespace(get_me=AsyncMock(),send_message=AsyncMock())
        cfg = SimpleNamespace(telegram_bot_token='test',webapp_public_url='https://example.com')
        with curator.database(CHAT) as db:
            photo = json.loads(db.execute('SELECT photos FROM works').fetchone()[0])[0]
        (hall.media_dir(CHAT,'curator') / photo).unlink()
        await curator_ingest.capture_live(client,-100123,CHAT,message,cfg,api=api)
        self.assertEqual(api.send_message.await_count,0)
        self.assertTrue((hall.media_dir(CHAT,'curator') / photo).is_file())

    async def test_live_intent_survives_import_race_and_uncertain_send(self):
        client = SimpleNamespace(download_media=AsyncMock(return_value=jpeg('red')))
        message = self.message()
        entered, release = asyncio.Event(), asyncio.Event()
        sender = await message.get_sender()
        async def stalled_sender():
            entered.set()
            await release.wait()
            return sender
        message.get_sender = stalled_sender
        api = SimpleNamespace(get_me=AsyncMock(return_value={'username':'testbot'}),
            send_message=AsyncMock(side_effect=RuntimeError('lost response')))
        cfg = SimpleNamespace(telegram_bot_token='test',webapp_public_url='https://example.com')
        live = asyncio.create_task(curator_ingest.capture_live(client,-100123,CHAT,message,cfg,log=lambda *_:None,api=api))
        try:
            await asyncio.wait_for(entered.wait(),5)
            # The background importer wins the save while live waits on Telegram.
            self.assertTrue(await curator_ingest.import_post(client,None,CHAT,self.message()))
        finally:
            release.set()
            await live
        await curator_ingest.capture_live(client,-100123,CHAT,message,cfg,api=api)
        self.assertEqual(api.send_message.await_count,1)
        self.assertEqual(curator.queue(CHAT,1)['pending'],1)
        with curator.database(CHAT) as db:
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='receipt:100'").fetchone()[0],'uncertain')

    async def test_interrupted_claim_is_not_resent_after_restart(self):
        curator.mark_live_work(CHAT,'100')
        self.add()
        self.assertEqual(curator.claim_receipt(CHAT,'100'),100)
        api = SimpleNamespace(get_me=AsyncMock(),send_message=AsyncMock())
        cfg = SimpleNamespace(telegram_bot_token='test',webapp_public_url='https://example.com')
        client = SimpleNamespace(download_media=AsyncMock())
        await curator_ingest.capture_live(client,-100123,CHAT,self.message(),cfg,api=api)
        self.assertEqual(api.send_message.await_count,0)
        self.assertEqual(curator.queue(CHAT,1)['pending'],1)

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

    async def test_pending_previous_week_backfill_rewinds_a_newer_import_cursor(self):
        with curator.database(CHAT) as db:
            db.execute("UPDATE meta SET value='2026-12-01T00:00:00+00:00' WHERE key='started_at'")
            db.execute("DELETE FROM meta WHERE key LIKE 'rating_%'")
            db.execute("INSERT INTO meta VALUES ('synced_at','2026-12-01T00:00:00+00:00')")
        recent=self.message(mid=102)
        previous=self.message(mid=100)
        previous.date=datetime.fromisoformat('2026-11-24T12:00:00+00:00')
        older=self.message(mid=90)
        older.date=datetime.fromisoformat('2026-11-22T20:59:59+00:00')
        async def messages(*args,**kwargs):
            for message in [recent,previous,older]:
                yield message
        client=SimpleNamespace(iter_messages=messages,get_messages=AsyncMock(return_value=[]),
            download_media=AsyncMock(side_effect=[jpeg('red'),jpeg('blue')]))
        with patch('telegram_fetch.resolve_chat',new=AsyncMock(return_value=object())), \
                patch('curator.resolve_timezone',return_value=ZoneInfo('Europe/Moscow')):
            await curator_ingest.sync(client,CHAT,log=lambda *_:None)
        self.assertEqual(client.download_media.await_count,2)
        pending=curator.queue(CHAT,1)
        self.assertEqual(pending['pending'],2)
        self.assertEqual(pending['work']['id'],'100')
        with curator.database(CHAT) as db:
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='rating_backfill_completed_since'").fetchone()[0],
                             '2026-11-22T21:00:00+00:00')

    async def test_failed_backfill_keeps_its_pending_marker_and_retries(self):
        with curator.database(CHAT) as db:
            db.execute("UPDATE meta SET value='2026-12-01T00:00:00+00:00' WHERE key='started_at'")
            db.execute("DELETE FROM meta WHERE key LIKE 'rating_%'")
            db.execute("INSERT INTO meta VALUES ('synced_at','2026-12-01T00:00:00+00:00')")
        previous=self.message()
        previous.date=datetime.fromisoformat('2026-11-24T12:00:00+00:00')
        async def messages(*args,**kwargs):
            yield previous
        client=SimpleNamespace(iter_messages=messages,get_messages=AsyncMock(return_value=[]),
            download_media=AsyncMock(side_effect=RuntimeError('network')))
        with patch('telegram_fetch.resolve_chat',new=AsyncMock(return_value=object())), \
                patch('curator.resolve_timezone',return_value=ZoneInfo('Europe/Moscow')):
            with self.assertRaises(RuntimeError):
                await curator_ingest.sync(client,CHAT,log=lambda *_:None)
            with curator.database(CHAT) as db:
                self.assertIsNone(db.execute("SELECT value FROM meta WHERE key='rating_backfill_completed_since'").fetchone())
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='synced_at'").fetchone()[0],
                                 '2026-12-01T00:00:00+00:00')
            client.download_media.side_effect=None
            client.download_media.return_value=jpeg('red')
            await curator_ingest.sync(client,CHAT,log=lambda *_:None)
        self.assertEqual(curator.queue(CHAT,1)['pending'],1)


class CuratorBotTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()

    async def test_open_voting_button_and_existing_bot_entry_points_for_ordinary_user(self):
        import bot_listener
        from tests.test_hall_command import FakeApi, _buttons, _cfg
        self.add()
        api = FakeApi()
        keyboard = {'inline_keyboard': []}
        await bot_listener._add_curator_button(CHAT, 16, keyboard)
        self.assertEqual(keyboard['inline_keyboard'][0][0]['text'], '🎖 Оценка Куратора (1)')
        for command in ['/curator', '/куратор']:
            message = {'chat': {'id': 16, 'type': 'private'}, 'from': {'id': 16}, 'text': command}
            await bot_listener.handle_curator_command(api, _cfg(), message, CHAT, 'testbot')
            self.assertEqual(_buttons(api.sent[-1][1])[0]['web_app']['url'],
                             'https://example.com/hall#/curator')
        with patch.object(bot_listener, '_resolve_chat_id', new=AsyncMock(return_value=-100)), \
                patch.object(bot_listener, '_can_manage_chat', new=AsyncMock(return_value=False)):
            await bot_listener.handle_hall_command(api, None, _cfg(), dict(message, text='/hall'),
                                                   CHAT, 'testbot', log=lambda *_: None)
        self.assertIn('https://example.com/hall#/curator',
                      [b.get('web_app', {}).get('url') for b in _buttons(api.sent[-1][1])])
        with patch.dict(os.environ, CURATOR_VOTING_OPEN='0'):
            keyboard = {'inline_keyboard': []}
            await bot_listener._add_curator_button(CHAT, 16, keyboard)
            self.assertEqual(keyboard['inline_keyboard'], [])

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

    @patch.dict(os.environ, CURATOR_VOTING_OPEN="0")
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

    async def test_badge_admin_menu_lists_curator_and_grant_and_revoke_change_access(self):
        import bot_listener
        from tests.test_stats_gamification import FakeBotAPI
        api=FakeBotAPI()
        admin={'id':10,'first_name':'Admin'}
        command={'message_id':1,'chat':{'id':10,'type':'private'},'from':admin,'text':'/badge'}
        flows={}
        await bot_listener.handle_badge_command(api,command,CHAT,-1001,flows)
        flow_id=next(iter(flows))
        message=api.sent[-1][0]
        for action in ['list','listq','revlist']:
            await bot_listener.handle_badge_callback(api,{'id':action,'from':admin,'message':message,
                'data':bot_listener._badge_callback_data(action,flow_id)},flows)
            buttons=[b for row in api.sent[-1][1]['reply_markup']['inline_keyboard'] for b in row]
            self.assertIn('🎖 Куратор',[b['text'] for b in buttons])
        flow=flows[flow_id]
        flow['silent']=True
        await bot_listener._award_badge_from_flow(api,flow,stats.CURATOR_BADGE_ID,
            {'user_id':16,'display_name':'Artist 16'},message['message_id'])
        self.assertTrue(curator.is_curator(CHAT,16))
        self.assertIn('🎖 Куратор',api.sent[-1][0]['text'])
        await bot_listener._revoke_badge_from_flow(api,flow,flow_id,stats.CURATOR_BADGE_ID,[16],
            'Artist 16',message['message_id'])
        self.assertFalse(curator.is_curator(CHAT,16))

    async def test_stalled_badge_store_does_not_block_other_web_requests(self):
        import bot_listener
        from tests.test_stats_gamification import FakeBotAPI
        entered,release=threading.Event(),threading.Event()
        original=stats.give_custom_badges
        def stalled(*args,**kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('test release missing')
            return original(*args,**kwargs)
        api=FakeBotAPI()
        flow=dict(entry=CHAT,admin_id=10,admin_name='Admin',chat_id=10,silent=True)
        app=vote_web.create_app(SimpleNamespace(telegram_bot_token=BOT_TOKEN),CHAT,lambda u:False,
            log=lambda *_:None,attach=lambda a:hall_web.attach(a,CHAT,log=lambda *_:None))
        async with TestClient(TestServer(app)) as client:
            with patch('stats.give_custom_badges',side_effect=stalled):
                award=asyncio.create_task(bot_listener._award_badge_from_flow(api,flow,stats.CURATOR_BADGE_ID,
                    {'user_id':16,'display_name':'Artist 16'},1))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait,5))
                    response=await asyncio.wait_for(client.get('/hall'),5)
                    self.assertEqual(response.status,200)
                    self.assertFalse(award.done())
                finally:
                    release.set()
                    await award


if __name__ == '__main__':
    unittest.main()
