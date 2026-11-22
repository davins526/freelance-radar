"""Chat context: the feed's order, gates excluded, and an honest empty state.

No network and no paid calls: the projection is pure SQL over a temporary database, and
``cloud_allowed`` is exercised through ``RADAR_CLOUD_SOURCES`` only.
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from radar import consultant, scoring
from radar.core import normalize_vacancy
from radar.storage import Store

ENV = {'RADAR_CLOUD_SOURCES': 'manual,fl', 'RADAR_MVP_ENABLED': '1'}


def vacancy(index, title='Доработать отчёт 1С:Бухгалтерия', days_ago=1, url=None):
    return normalize_vacancy({
        'id': f'chat-{index}', 'title': title,
        'description': 'Нужна внешняя обработка: выгрузка данных из 1С:Бухгалтерия.',
        'url': url if url is not None else f'https://fl.ru/projects/{index}',
        'published_at': (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(),
    }, source='fl')


class ContextTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'chat.sqlite3')
        self.addCleanup(self.temp.cleanup)

    def add(self, index, rank, gate='', **extra):
        lead_id, _ = self.store.upsert(vacancy(index, **extra))
        # Pin the stored ranking: the test controls the number the feed would sort by.
        with self.store.connect() as con:
            con.execute('''UPDATE leads SET rank_score=?,rank_gate=?,rank_explanation=?,
                           rank_version=?,rank_factors=?,ranked_at=? WHERE id=?''',
                        (rank, gate, f'объяснение {rank}', scoring.version_label(), '[]',
                         datetime.now(timezone.utc).isoformat(), lead_id))
        return lead_id


class OrderingTests(ContextTestCase):
    def test_context_carries_rank_score_and_follows_the_feed_order(self):
        ids = {rank: self.add(index, rank) for index, rank in enumerate((30, 90, 60, 10))}
        with patch.dict(os.environ, ENV):
            result = consultant.context(self.store, 'топ заказы для нас 3 штуки')
        leads = result['leads']
        self.assertEqual([lead['id'] for lead in leads], [ids[90], ids[60], ids[30], ids[10]])
        self.assertEqual([lead['rank_score'] for lead in leads], [90, 60, 30, 10])
        # The card's «Оценка Radar» must be the same number as the feed's ranking score.
        self.assertEqual([lead['score'] for lead in leads], [90, 60, 30, 10])
        self.assertEqual(leads[0]['rank_explanation'], 'объяснение 90')
        self.assertIn('rank_factors', leads[0])

    def test_context_matches_the_feed_head_exactly(self):
        for index, rank in enumerate((15, 77, 42, 88, 3)):
            self.add(index, rank)
        with patch.dict(os.environ, ENV):
            chat = [lead['id'] for lead in consultant.context(self.store, 'топ 3')['leads']]
            feed = [row['id'] for row in self.store.list(route='feed', sort='score', limit=3,
                                                         live_only=True, include_duplicates=False)
                    if row]
        self.assertEqual(chat[:3], feed)

    def test_gated_lead_never_reaches_the_context(self):
        kept = self.add(0, 40)
        gated = self.add(1, 99, gate='not_1c')
        with patch.dict(os.environ, ENV):
            leads = consultant.context(self.store, 'топ заказы')['leads']
        self.assertEqual([lead['id'] for lead in leads], [kept])
        self.assertNotIn(gated, [lead['id'] for lead in leads])


class EmptyStateTests(ContextTestCase):
    def test_empty_cloud_sources_name_the_setting_instead_of_an_empty_list(self):
        self.add(0, 70)
        with patch.dict(os.environ, {**ENV, 'RADAR_CLOUD_SOURCES': ''}):
            result = consultant.context(self.store, 'топ заказы')
        self.assertEqual(result['leads'], [])
        self.assertEqual(result['selection']['reason'], 'sources')
        self.assertIn('RADAR_CLOUD_SOURCES', result['selection']['message'])
        self.assertEqual(result['selection']['totals']['feed'], 1)

    def test_unknown_source_names_the_setting(self):
        self.add(0, 70)
        with patch.dict(os.environ, {**ENV, 'RADAR_CLOUD_SOURCES': 'hh,superjob'}):
            result = consultant.context(self.store, 'топ заказы')
        self.assertEqual(result['selection']['reason'], 'sources')
        self.assertIn('RADAR_CLOUD_SOURCES', result['selection']['message'])

    def test_base_with_only_gated_leads_says_gates_not_empty_base(self):
        self.add(0, 50, gate='resume')
        self.add(1, 60, gate='not_1c')
        with patch.dict(os.environ, ENV):
            result = consultant.context(self.store, 'топ заказы')
        self.assertEqual(result['selection']['reason'], 'gates')
        self.assertIn('ворота', result['selection']['message'])
        self.assertEqual(result['selection']['totals'], {'total': 2, 'gated': 2, 'feed': 0})

    def test_date_filter_that_cut_everything_says_so(self):
        self.add(0, 70, days_ago=40)
        with patch.dict(os.environ, ENV):
            result = consultant.context(self.store, 'что нового сегодня')
        self.assertEqual(result['selection']['reason'], 'date')
        self.assertIn('дате', result['selection']['message'])

    def test_truly_empty_base_says_the_base_is_empty(self):
        with patch.dict(os.environ, ENV):
            result = consultant.context(self.store, 'топ заказы')
        self.assertEqual(result['selection']['reason'], 'empty')
        self.assertIn('базе нет лидов', result['selection']['message'])

    def test_question_filter_that_matched_nothing_names_the_filter(self):
        self.add(0, 70)
        with patch.dict(os.environ, ENV):
            result = consultant.context(self.store, 'топ заказы по ЖКХ')
        self.assertEqual(result['selection']['reason'], 'filter')
        self.assertIn('Фильтр из вопроса', result['selection']['message'])
        self.assertIn('В ленте 1 лид.', result['selection']['message'])


class LimitTests(ContextTestCase):
    def test_limit_is_not_exceeded(self):
        for index in range(12):
            self.add(index, 10 + index)
        with patch.dict(os.environ, ENV):
            result = consultant.context(self.store, 'топ заказы', limit=5)
        self.assertEqual(result['selection']['limit'], 5)
        self.assertEqual(len(result['leads']), 5)
        self.assertEqual(result['selection']['read'], 5)

    def test_cards_are_capped_below_the_read_limit(self):
        for index in range(30):
            self.add(index, 10 + index)
        with patch.dict(os.environ, ENV):
            result = consultant.context(self.store, 'топ заказы')
        self.assertEqual(result['selection']['read'], 30)
        self.assertEqual(len(result['leads']), consultant.MAX_CARDS)
        self.assertEqual(result['selection']['count'], consultant.MAX_CARDS)
        self.assertGreater(result['selection']['available'], result['selection']['count'])

    def test_system_prompt_states_the_sample_size_and_period(self):
        self.add(0, 70, days_ago=2)
        self.add(1, 50, days_ago=4)
        with patch.dict(os.environ, ENV):
            selection = consultant.context(self.store, 'топ заказы')['selection']
        prompt = consultant.system_prompt(selection)
        self.assertIn('Выборка: 2 лида', prompt)
        self.assertIn(selection['period']['from'][:10], prompt)
        self.assertIn('по rank_score', prompt)
        self.assertIn('Не утверждай, что база пуста', prompt)


if __name__ == '__main__':
    unittest.main()
