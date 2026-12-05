"""Administrators take a #япокрасил work off the site from the photo viewer: the author's
own tombstone, naming the administrator. Real chat administrators and the owner only."""

import unittest
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

import curator
import hall_web
import stats
import vote_web
from tests.async_case import AsyncTestCase
from tests.test_curator import CHAT, Store
from tests.test_vote_web import BOT_TOKEN, _init_data

ADMIN = 77


class AdminDeleteTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()
        self.add()                                   # work 100 by author 100
        self.add('101', color='blue')

        async def stats_admin(user):
            return user['id'] == ADMIN

        app = vote_web.create_app(SimpleNamespace(telegram_bot_token=BOT_TOKEN), CHAT, lambda u: False,
            log=lambda *_: None, is_stats_admin=stats_admin,
            attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def delete(self, user, work_id='100', status=200):
        response = await self.client.post('/hall/api/curator/admin/delete',
                                          json={'init_data': _init_data(user), 'work_id': work_id})
        data = await response.json()
        self.assertEqual(response.status, status, data)
        return data

    def portfolio(self):
        return [w['id'] for w in curator.gallery(CHAT, author=100)['works']]

    async def test_the_page_learns_who_is_an_administrator(self):
        for user, admin in [(ADMIN, True), (16, False), (100, False)]:
            response = await self.client.get('/hall/api/curator/admin', headers={'X-Telegram-Init-Data': _init_data(user)})
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(await response.json(), {'admin': admin})
        response = await self.client.get('/hall/api/curator/admin')
        self.assertEqual(response.status, 401)

    async def test_an_administrator_deletes_a_work_and_the_tombstone_names_them(self):
        curator.queue(CHAT, 16, vote=('100', 8))
        response = await self.client.post('/hall/api/curator/admin/delete',
                                          json={'init_data': _init_data(ADMIN), 'work_id': '100'})
        self.assertEqual(response.status, 200)
        self.assertIn('Server-Timing', response.headers)
        self.assertEqual(await response.json(), {'deleted': True, 'work_id': '100'})
        self.assertEqual(self.portfolio(), ['101'])
        tomb = stats._load_deleted_figurines(CHAT)['posts']['100']
        self.assertEqual((tomb['user_id'], tomb['deleted_by_id']), ('100', str(ADMIN)))
        # Out of everybody's rating queue too; the vote stays on record.
        self.assertEqual(curator.queue(CHAT, 17)['work']['id'], '101')
        with curator.database(CHAT) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM votes WHERE work_id='100'").fetchone()[0], 1)
        self.assertEqual(await self.delete(ADMIN), {'deleted': False, 'work_id': '100'})   # twice: nothing new

    async def test_nobody_else_deletes(self):
        for user in [16, 100]:          # a member, and even the author by this door
            data = await self.delete(user, status=403)
            self.assertIn('только администраторы', data['error'])
        response = await self.client.post('/hall/api/curator/admin/delete', json={'work_id': '100'})
        self.assertEqual(response.status, 401)
        self.assertEqual(self.portfolio(), ['101', '100'])

    async def test_bad_requests(self):
        await self.delete(ADMIN, work_id='999', status=400)
        for body in [[], {'init_data': _init_data(ADMIN)}, {'init_data': _init_data(ADMIN), 'work_id': 100}]:
            response = await self.client.post('/hall/api/curator/admin/delete', json=body)
            self.assertEqual(response.status, 400)


class AdminDeletePageTests(unittest.TestCase):
    def test_the_button_is_for_administrators_and_portfolio_works_only(self):
        show = hall_web.PAGE_HTML.split('function showWork(index) {', 1)[1].split('\nfunction ', 1)[0]
        self.assertIn('if (!SHARE && work.curator_work && initData()) {', show)   # never on a client's page
        self.assertIn('isAdmin().then((yes) => {', show)
        self.assertIn('curatorRequest("admin/delete", {work_id: work.id})', hall_web.PAGE_HTML)


if __name__ == '__main__':
    unittest.main()
