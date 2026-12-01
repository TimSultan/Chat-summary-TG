import asyncio

import curator_notices
import stats
from errors import ChatSummaryError
from tests.async_case import AsyncTestCase
from tests.test_curator import CHAT, Store


class FakeApi:
    def __init__(self, errors=None):
        self.calls=[]
        self.errors=errors or {}

    async def send_message(self, user_id, text, **kwargs):
        self.calls.append((user_id,text,kwargs))
        if user_id in self.errors:
            raise self.errors[user_id]
        return {'message_id':1000+user_id}


class NoticeTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()

    async def send(self, api):
        return await curator_notices.send(api,CHAT,'https://example.com/','my_bot',log=lambda *_:None,interval=0)

    async def test_roster_includes_manual_curators_without_public_profiles_and_correct_miniapp_link(self):
        stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,100,'Painter',1,'Admin')
        stats.revoke_custom_badge(CHAT,stats.CURATOR_BADGE_ID,2)
        api=FakeApi()
        self.assertEqual(await self.send(api),{'sent':15})
        self.assertEqual({c[0] for c in api.calls},(set(range(1,16))-{2})|{100})
        for uid,text,kwargs in api.calls:
            self.assertIn('https://t.me/my_bot?start=curator',text)
            self.assertEqual(kwargs['parse_mode'],'HTML')
            self.assertEqual(kwargs['reply_markup']['inline_keyboard'][0][0]['web_app']['url'],
                             'https://example.com/hall#/curator')
            self.assertIn('#япокрасил',text)
            self.assertIn('Оценивать не обязательно',text)

    async def test_restarts_never_duplicate_the_notice_or_expand_the_frozen_roster(self):
        api=FakeApi()
        self.assertEqual(await self.send(api),{'sent':15})
        stats.give_custom_badge(CHAT,stats.CURATOR_BADGE_ID,100,'New curator',1,'Admin')
        self.assertEqual(await self.send(api),{'sent':15})
        self.assertEqual(len(api.calls),15)

    async def test_two_workers_cannot_send_the_same_person_twice(self):
        api=FakeApi()
        await asyncio.gather(self.send(api),self.send(api))
        self.assertEqual(len(api.calls),15)
        self.assertEqual(len({c[0] for c in api.calls}),15)

    async def test_blocked_and_never_started_recipients_do_not_stop_other_deliveries(self):
        api=FakeApi({2:ChatSummaryError('Forbidden: bot was blocked by the user'),
                     3:ChatSummaryError("Forbidden: bot can't initiate conversation with a user")})
        self.assertEqual(await self.send(api),{'sent':13,'blocked':1,'never':1})
        self.assertEqual(await self.send(api),{'sent':13,'blocked':1,'never':1})
        self.assertEqual(len(api.calls),15)

    async def test_ambiguous_response_is_recorded_without_a_duplicate_retry(self):
        api=FakeApi({2:asyncio.TimeoutError()})
        self.assertEqual(await self.send(api),{'sent':14,'uncertain':1})
        self.assertEqual(await self.send(api),{'sent':14,'uncertain':1})
        self.assertEqual(len(api.calls),15)

    async def test_interrupted_claim_is_not_silently_resent_after_restart(self):
        await asyncio.to_thread(curator_notices._prepare,CHAT)
        self.assertTrue(await asyncio.to_thread(curator_notices._claim,CHAT,'1'))
        api=FakeApi()
        self.assertEqual(await self.send(api),{'sent':14,'sending':1})
        self.assertNotIn(1,{c[0] for c in api.calls})
