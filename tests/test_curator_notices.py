"""The retired invitation campaign cannot be reactivated by legacy callers."""
import asyncio
import os
from unittest.mock import AsyncMock, patch

import curator
import curator_notices
from tests.async_case import AsyncTestCase
from tests.test_curator import CHAT, Store


class NoticeTests(Store, AsyncTestCase):
    async def asyncSetUp(self):
        self.setup_store()

    async def test_legacy_flag_and_parallel_calls_never_send_or_write(self):
        api=AsyncMock()
        with patch.dict(os.environ,CURATOR_CABINET_NOTICE='2026-12-01'), \
                patch('curator_notices._prepare') as prepare:
            results=await asyncio.gather(*[
                curator_notices.send(api,CHAT,'https://example.com','bot') for _ in range(3)])
        self.assertEqual(results,[{},{},{}])
        self.assertEqual(api.send_message.await_count,0)
        self.assertEqual(prepare.call_count,0)

    async def test_existing_delivery_journal_is_preserved(self):
        with curator.database(CHAT) as db:
            db.execute('CREATE TABLE curator_notices (campaign TEXT,user_id TEXT,state TEXT,message_id INTEGER,error TEXT)')
            db.execute('INSERT INTO curator_notices VALUES (?,?,?,NULL,NULL)',
                       (curator_notices.CAMPAIGN,'1','pending'))
        api=AsyncMock()
        await curator_notices.send(api,CHAT,'https://example.com','bot')
        self.assertEqual(curator_notices._prepare(CHAT),[])
        self.assertEqual(curator_notices.summary(CHAT),{'pending':1})
        self.assertEqual(api.send_message.await_count,0)
