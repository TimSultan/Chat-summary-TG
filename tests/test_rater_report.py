"""«/raters» (/оценщики): each rater's average medal and the ones who always give the same
one -- for the chat's administrators and the owner, in the DM only."""

import asyncio
import csv
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bot_listener
import bot_users
import curator
import rater_report
from tests.test_curator import CHAT, Store

SAME = 501          # gold on every work
MIXED = 502
FEW = 503           # gold every time, but only a few times
WORKS = [str(300 + i) for i in range(12)]


class Raters(Store):
    def setup_raters(self):
        self.setup_store()
        for i, work_id in enumerate(WORKS):
            self.add(work_id, author=100 + i % 3, color=(i * 20, 120, 60))
        mixed = [0, 4, 6, 8]
        for i, work_id in enumerate(WORKS):
            curator.queue(CHAT, SAME, vote=(work_id, 8))
            curator.queue(CHAT, MIXED, vote=(work_id, mixed[i % 4]))
            if i < 4:
                curator.queue(CHAT, FEW, vote=(work_id, 8))

    def stats(self):
        return {r['user_id']: r for r in curator.voter_stats(CHAT)}


class VoterStatsTests(Raters, unittest.TestCase):
    def setUp(self):
        self.setup_raters()

    def test_each_raters_average_split_and_most_used_medal(self):
        stats = self.stats()
        self.assertEqual([r['user_id'] for r in curator.voter_stats(CHAT)], [SAME, MIXED, FEW])  # most votes first
        self.assertEqual((stats[SAME]['votes'], stats[SAME]['average'], stats[SAME]['top'], stats[SAME]['top_share']),
                         (12, 8.0, 8, 1.0))
        self.assertEqual(stats[MIXED]['levels'], {0: 3, 4: 3, 6: 3, 8: 3})
        self.assertEqual(stats[MIXED]['average'], 4.5)

    def test_always_the_same_medal_is_flagged_only_with_enough_votes(self):
        stats = self.stats()
        self.assertTrue(stats[SAME]['same'])
        self.assertFalse(stats[MIXED]['same'])
        self.assertFalse(stats[FEW]['same'])        # 4 golds out of 4: too few to say

    def test_how_far_a_rater_sits_from_the_others_on_the_same_works(self):
        # Work 300: SAME 8, MIXED 0, FEW 8 -> SAME sits 8 - (0 + 8) / 2 = +4 there.
        bias = self.stats()[SAME]['bias']
        # Over all twelve works: four with three raters, eight with SAME and MIXED alone.
        gaps = [8 - (0 + 8) / 2, 8 - (4 + 8) / 2, 8 - (6 + 8) / 2, 8 - (8 + 8) / 2] + [8 - m for m in [0, 4, 6, 8] * 2]
        self.assertAlmostEqual(bias, round(sum(gaps) / len(gaps), 2))

    def test_one_read_of_the_store_and_nothing_without_one(self):
        with patch('curator.database', wraps=curator.database) as connections:
            curator.voter_stats(CHAT)
            self.assertEqual(connections.call_count, 1)
        with patch('hall_of_fame._hall_dir', return_value=Path(self.temp.name) / 'nothing'):
            self.assertEqual(curator.voter_stats(CHAT), [])


class ReportTests(Raters, unittest.TestCase):
    def setUp(self):
        self.setup_raters()
        people = [bot_users.Person(str(SAME), 'Вася', 'vasya', 'active', '', '')]
        registry = patch('bot_users.registry', return_value=SimpleNamespace(people=lambda status=None: people))
        registry.start()
        self.addCleanup(registry.stop)

    def test_the_report_names_people_and_lists_the_same_medal_givers_first(self):
        messages, table = rater_report.build(CHAT)
        summary = messages[0]
        self.assertIn('Оценивали: 3 чел., оценок всего: 28', summary)
        outliers = summary.split('⚠️ Ставят одно и то же', 1)[1]
        self.assertIn('Вася (@vasya) — 12 оц., 🥇 100%, средняя 8.0', outliers)
        self.assertNotIn('id 502', outliers)
        everyone = '\n'.join(messages[1:])
        self.assertIn('2. id 502 — 12 · ср. 4.5 · 🥇3 🥈3 🥉3 🎨3', everyone)
        rows = list(csv.reader(io.StringIO(table)))
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[1][:4], [str(SAME), 'Вася (@vasya)', '12', '8.0'])
        self.assertEqual(rows[1][-1], 'да')

    def test_a_portfolio_author_is_named_too(self):
        curator.queue(CHAT, 101, vote=(WORKS[0], 6))      # 101 is one of the authors
        self.assertIn('Artist 101 (@user101)', '\n'.join(rater_report.build(CHAT)[0]))

    def test_a_signed_comment_names_its_author_and_an_anonymous_one_does_not(self):
        import work_comments
        work_comments.add(CHAT, 'p' + WORKS[0], {'id': MIXED, 'first_name': 'Маша', 'username': 'masha'}, 'Классно', False)
        work_comments.add(CHAT, 'p' + WORKS[1], {'id': FEW, 'first_name': 'Тайный', 'username': 'secret'}, 'Хм', True)
        text = '\n'.join(rater_report.build(CHAT)[0])
        self.assertIn('Маша (@masha) — 12', text)
        self.assertNotIn('Тайный', text)
        self.assertIn('id 503', text)

    def test_a_long_list_is_split_under_telegrams_limit(self):
        many = [dict(user_id=10_000 + i, votes=1, average=4.0, levels={0: 0, 4: 1, 6: 0, 8: 0}, top=4,
                     top_share=1.0, bias=None, same=False) for i in range(400)]
        with patch('curator.voter_stats', return_value=many):
            messages, _ = rater_report.build(CHAT)
        self.assertGreater(len(messages), 2)
        self.assertTrue(all(len(m) <= 4096 for m in messages))
        self.assertIn('400. id 10399', messages[-1])

    def test_nobody_has_rated_yet(self):
        with patch('curator.voter_stats', return_value=[]):
            self.assertEqual(rater_report.build(CHAT), (['Работы #япокрасил пока никто не оценивал.'], None))


class FakeApi:
    def __init__(self):
        self.sent, self.documents = [], []

    async def send_message(self, chat_id, text, reply_to_message_id=None, parse_mode=None, **_):
        self.sent.append(text)

    async def send_document_file(self, chat_id, path, caption=None, **_):
        self.documents.append((path.name, path.read_text(encoding='utf-8-sig'), caption))


class CommandTests(Raters, unittest.TestCase):
    def setUp(self):
        self.setup_raters()

    def run_command(self, chat_type='private', admin=True):
        api = FakeApi()
        message = {'message_id': 1, 'chat': {'id': 5, 'type': chat_type}, 'from': {'id': 7, 'username': 'someone'},
                   'text': '/raters'}

        async def resolve(*args, **kwargs):
            return -100

        async def is_admin(api_, chat_id, user):
            return admin

        async def scenario():
            with patch.object(bot_listener, '_resolve_chat_id', resolve), \
                    patch.object(bot_listener, '_is_chat_admin_or_privileged', is_admin):
                await bot_listener.handle_raters_command(api, None, message, CHAT, log=lambda *_: None)
        asyncio.run(scenario())
        return api

    def test_an_administrator_gets_the_list_and_the_table_in_the_dm(self):
        api = self.run_command()
        self.assertTrue(api.sent[0].startswith('📊 Оценщики работ #япокрасил'))
        self.assertEqual(len(api.documents), 1)
        name, content, _ = api.documents[0]
        self.assertTrue(name.endswith('.csv'))
        self.assertIn('доля частой', content)

    def test_nobody_else_and_nowhere_else(self):
        api = self.run_command(admin=False)
        self.assertEqual(api.sent, ['Статистику оценщиков видят только администраторы чата.'])
        self.assertEqual(api.documents, [])
        api = self.run_command(chat_type='supergroup')
        self.assertEqual(api.sent, ['Статистика оценщиков — только в личке с ботом.'])

    def test_both_spellings_reach_it_and_it_stays_out_of_the_menus(self):
        self.assertEqual(bot_listener.RATERS_COMMANDS, ('/raters', '/оценщики'))
        menus = bot_listener.PRIVATE_CHAT_COMMANDS + bot_listener.GROUP_CHAT_COMMANDS
        self.assertFalse([c for c in menus if c['command'] in ('raters', 'оценщики')])


if __name__ == '__main__':
    unittest.main()
