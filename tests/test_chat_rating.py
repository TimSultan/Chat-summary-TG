"""Rating a #япокрасил work straight from the chat: four medal buttons under the bot's
«Работа принята.», by the rating card's rules, answered with a toast only the rater sees."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_listener
import curator
import hall_web
import vote_eligibility
import vote_web
from tests.async_case import AsyncTestCase
from tests.test_curator import CHAT, Store
from tests.test_vote_web import BOT_TOKEN, _init_data

OUTSIDER = vote_eligibility.Verdict(is_member=False, reason=vote_eligibility.NOT_A_MEMBER)


MARKUP = {'inline_keyboard': [[{'text': 'Оценить работу', 'url': 'https://t.me/testbot?start=x'}], *curator.rate_buttons('100')]}


class Chat(Store):
    def setUp(self):
        self.setup_store()
        self.add()                      # work 100 by author 100
        # Everybody here is a member of Папка художников unless a test says otherwise.
        self.verdict = patch.object(bot_listener, '_vote_verdict', AsyncMock(return_value=vote_eligibility.ALLOWED))
        self.verdict.start()
        self.addCleanup(self.verdict.stop)

    def press(self, user, data, popup=None):
        """Sends one button press through the bot's own update router; checks the popup the
        rater saw (None: nothing) and returns the new text of the bot's message, or None
        when it was left as it was."""
        api = SimpleNamespace(answer_callback_query=AsyncMock(), send_message=AsyncMock(), edit_message_text=AsyncMock())
        update = {'callback_query': {'id': 'q', 'from': {'id': user}, 'data': data, 'message': {
            'message_id': 9, 'chat': {'id': -100123, 'type': 'supergroup'}, 'text': 'Работа принята.', 'reply_markup': MARKUP}}}
        cfg = SimpleNamespace(listener_allowed_chats=[], stats_enabled=False)
        asyncio.run(bot_listener._dispatch_update(update, api, None, cfg, None, 'testbot', 1, set(), asyncio.Queue(),
                                                  set(), CHAT, {}, {}, {}, {}, log=lambda *_: None))
        # Only the rater sees anything: a popup, never which medal; nothing goes to the chat.
        # A dialog with «OK» when there is something to say; a silent answer otherwise.
        api.answer_callback_query.assert_called_once_with('q', text=popup, show_alert=bool(popup))
        api.send_message.assert_not_called()
        if not api.edit_message_text.called:
            return None
        args, kwargs = api.edit_message_text.call_args
        self.assertEqual(args[:2], (-100123, 9))
        self.assertEqual(kwargs['reply_markup'], MARKUP)      # the buttons stay
        return args[2]

    def votes(self):
        with curator.database(CHAT) as db:
            return [tuple(r) for r in db.execute('SELECT user_id, level FROM votes ORDER BY user_id')]


class ButtonTests(unittest.TestCase):
    def test_four_medals_two_to_a_row_within_telegrams_limit(self):
        for work_id in ['100', '-9223372036854775808', '9223372036854775807']:
            rows = curator.rate_buttons(work_id)
            self.assertEqual([len(row) for row in rows], [2, 2])
            self.assertEqual([b['text'] for row in rows for b in row], ['🎨 Без медали', '🥉 Бронза', '🥈 Серебро', '🥇 Золото'])
            self.assertTrue(all(len(b['callback_data'].encode()) <= 64 for row in rows for b in row))

    def test_the_router_and_the_store_agree_on_the_prefix(self):
        self.assertEqual(bot_listener.CURATOR_RATE_CALLBACK_PREFIX, curator.RATE_CALLBACK_PREFIX)


class ChatRatingTests(Chat, unittest.TestCase):
    def test_a_press_counts_silently_and_the_message_counts_the_raters(self):
        thanks = 'Спасибо, ваш голос учтён.'
        self.assertEqual(self.press(16, 'crate:100:8', thanks), 'Работа принята.\nОценили: 1 чел.')
        self.assertEqual(self.press(17, 'crate:100:4', thanks), 'Работа принята.\nОценили: 2 чел.')
        self.assertEqual(self.votes(), [(16, 8), (17, 4)])

    def test_the_count_includes_ratings_from_the_card(self):
        curator.queue(CHAT, 20, vote=('100', 6))
        self.assertEqual(self.press(16, 'crate:100:8', 'Спасибо, ваш голос учтён.'), 'Работа принята.\nОценили: 2 чел.')

    def test_a_vote_is_given_once_and_never_changed(self):
        self.press(16, 'crate:100:6', 'Спасибо, ваш голос учтён.')
        self.assertIsNone(self.press(16, 'crate:100:8', 'Ваш голос уже учтён.'))
        self.assertEqual(self.votes(), [(16, 6)])
        # The card refuses a different medal for it too: one vote, whichever door.
        with self.assertRaises(ValueError):
            curator.queue(CHAT, 16, vote=('100', 8))

    def test_not_ones_own_work_nor_a_missing_one_nor_a_made_up_medal(self):
        for user, data in [(100, 'crate:100:8'), (16, 'crate:999:8'), (16, 'crate:100:7'), (16, 'crate:100'),
                           (16, 'crate:abc:8'), (16, 'crate:100:x'), (16, 'crate:1:2:3')]:
            self.assertIsNone(self.press(user, data), data)
        self.assertEqual(self.votes(), [])

    def test_only_a_member_of_papka_hudozhnikov_rates_from_the_chat(self):
        bot_listener._vote_verdict.return_value = OUTSIDER
        self.assertIsNone(self.press(16, 'crate:100:8', OUTSIDER.message()))
        self.assertEqual(self.votes(), [])
        too_new = vote_eligibility.Verdict(is_member=True, reason=vote_eligibility.TOO_NEW)
        bot_listener._vote_verdict.return_value = too_new
        self.assertIsNone(self.press(16, 'crate:100:8', too_new.message()))
        self.assertEqual(self.votes(), [])
        # Asked about the presser, in Папка художников (cfg.vote_member_chat, else the chat).
        self.assertEqual(bot_listener._vote_verdict.call_args.args[3], {'id': 16})

    def test_the_fifth_medal_publishes_the_rating(self):
        for user in range(1, 6):
            self.press(user, 'crate:100:8', 'Спасибо, ваш голос учтён.')
        work = curator.gallery(CHAT, author=100)['works'][0]
        self.assertEqual((work['rating']['score'], work['rating']['ratings']), (8.0, 5))

    def test_the_store_is_touched_in_a_worker_thread(self):
        import threading
        loop_thread = threading.get_ident()
        seen = []
        original = curator.rate_from_chat

        def spy(*args, **kwargs):
            seen.append(threading.get_ident())
            return original(*args, **kwargs)
        with patch('curator.rate_from_chat', side_effect=spy):
            self.press(16, 'crate:100:4', 'Спасибо, ваш голос учтён.')
        self.assertTrue(seen and seen[0] != loop_thread)



class CardSubscriberTests(Store, AsyncTestCase):
    """The rating card on the board follows the same rule."""

    async def asyncSetUp(self):
        self.setup_store()
        self.add()
        self.asked = []

        async def eligibility(user):
            self.asked.append(user['id'])
            return OUTSIDER if user['id'] == 16 else vote_eligibility.ALLOWED

        app = vote_web.create_app(SimpleNamespace(telegram_bot_token=BOT_TOKEN), CHAT, lambda u: False,
            log=lambda *_: None, eligibility=eligibility,
            attach=lambda a: hall_web.attach(a, CHAT, log=lambda *_: None))
        from aiohttp.test_utils import TestClient, TestServer
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    def stored(self):
        with curator.database(CHAT) as db:
            return (db.execute('SELECT COUNT(*) FROM votes').fetchone()[0],
                    db.execute('SELECT COUNT(*) FROM comments').fetchone()[0])

    async def test_an_outsider_sees_why_and_cannot_rate(self):
        response = await self.client.get('/hall/api/curator/queue', headers={'X-Telegram-Init-Data': _init_data(16)})
        data = await response.json()
        self.assertEqual((data['work']['id'], data['rate_block'], data['join_url']),
                         ('100', OUTSIDER.message(), vote_eligibility.JOIN_URL))
        response = await self.client.post('/hall/api/curator/queue', json={
            'init_data': _init_data(16), 'work_id': '100', 'level': 8, 'comment': {'text': 'Класс'}})
        self.assertEqual(response.status, 403)
        self.assertEqual((await response.json())['error'], OUTSIDER.message())
        self.assertEqual(self.stored(), (0, 0))          # neither the medal nor its comment

    async def test_a_member_rates_and_is_not_asked_again_for_every_medal(self):
        self.add('101', color='blue')
        for work_id in ['100', '101']:
            response = await self.client.post('/hall/api/curator/queue', json={
                'init_data': _init_data(17), 'work_id': work_id, 'level': 6})
            self.assertEqual(response.status, 200)
            self.assertNotIn('rate_block', await response.json())
        self.assertEqual(self.stored(), (2, 0))
        self.assertEqual(self.asked, [17])

if __name__ == '__main__':
    unittest.main()
