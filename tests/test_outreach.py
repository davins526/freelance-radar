"""TTFR, конверсия отклик → ответ → взятие и ручная отметка отклика.

Проверяется реальная база SQLite во временном каталоге: события пишутся в БД, метрики
читаются из неё же. Сети и платных вызовов нет.
"""
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

from main import build_handler
from radar.core import normalize_vacancy
from radar.storage import Store


def order(order_id, **overrides):
    data = {
        'id': order_id,
        'name': 'Обмен по API',
        'description': 'Нужно настроить обмен между 1С:УТ 11 и сайтом через API.',
        'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
        'salary': {'from': 15000, 'to': 15000, 'currency': 'RUB'},
        'alternate_url': f'https://kwork.ru/projects/{order_id}',
    }
    data.update(overrides)
    return normalize_vacancy(data, source='kwork')


class OutreachAccountingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'outreach.sqlite3')

    def tearDown(self):
        self.temp.cleanup()

    def add(self, order_id, age_hours, **overrides):
        lead = order(order_id, **overrides)
        lead_id, _ = self.store.upsert(lead)
        stamp = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).strftime('%Y-%m-%d %H:%M:%S')
        with self.store.connect() as con:
            con.execute('UPDATE leads SET first_seen=? WHERE id=?', (stamp, lead_id))
        return lead_id

    def events(self, lead_id, kind):
        return [event for event in self.store.history(lead_id) if event['type'] == kind]

    def test_mark_outreach_records_ttfr_without_changing_status(self):
        lead_id = self.add(1, 3)
        result = self.store.mark_outreach(lead_id)
        self.assertFalse(result['repeat'])
        self.assertAlmostEqual(result['ttfr_seconds'], 3 * 3600, delta=5)
        self.assertEqual(self.store.get(lead_id)['status'], 'new', 'отметка отклика не меняет статус')
        marked = self.events(lead_id, 'outreach_marked')
        self.assertEqual(len(marked), 1)
        self.assertEqual(marked[0]['details']['channel'], 'manual')
        self.assertAlmostEqual(marked[0]['details']['ttfr_seconds'], 3 * 3600, delta=5)
        outcomes = [event['details']['outcome'] for event in self.events(lead_id, 'rank_outcome')]
        self.assertEqual(outcomes, ['outreach'], 'исход пишется один раз и для калибровки')

    def test_repeat_mark_keeps_the_first_ttfr(self):
        lead_id = self.add(2, 2)
        first = self.store.mark_outreach(lead_id)
        second = self.store.mark_outreach(lead_id)
        self.assertTrue(second['repeat'])
        self.assertEqual(second['ttfr_seconds'], first['ttfr_seconds'])
        self.assertEqual(len(self.events(lead_id, 'outreach_marked')), 1,
                         'повторная отметка не должна сбрасывать TTFR')

    def test_demo_leads_are_not_marked(self):
        lead_id, _ = self.store.upsert(normalize_vacancy(
            {'id': 'demo-1', 'name': 'Демо 1С', 'description': 'Демонстрационный заказ'},
            source='manual', demo=True))
        self.assertIsNone(self.store.mark_outreach(lead_id))

    def test_unknown_lead_returns_none(self):
        self.assertIsNone(self.store.mark_outreach(999999))

    def test_ttfr_median_for_top10_and_conversion(self):
        first = self.add(11, 1)
        second = self.add(12, 3)
        third = self.add(13, 5)
        for lead_id in (first, second, third):
            self.store.mark_outreach(lead_id)
        # В топ-10 ленты попали только первые два заказа: медиана считается по ним.
        self.store.record_exposures([self.store.get(first), self.store.get(second)], limit=10)
        self.store.modify(first, 'status', 'contacted')   # заказчик ответил
        self.store.modify(second, 'status', 'client')     # взял в работу

        metrics = self.store.outreach_metrics()
        self.assertEqual(metrics['ttfr_top10']['samples'], 2)
        self.assertAlmostEqual(metrics['ttfr_top10']['median_seconds'], 2 * 3600, delta=5)
        self.assertEqual(metrics['ttfr_all']['samples'], 3)
        self.assertAlmostEqual(metrics['ttfr_all']['median_seconds'], 3 * 3600, delta=5)
        self.assertEqual(metrics['funnel'], {'outreach': 3, 'replied': 2, 'taken': 1})
        self.assertAlmostEqual(metrics['conversion']['outreach_to_reply'], 2 / 3, places=3)
        self.assertAlmostEqual(metrics['conversion']['reply_to_taken'], 1 / 2, places=3)
        self.assertAlmostEqual(metrics['conversion']['outreach_to_taken'], 1 / 3, places=3)

    def test_metrics_are_empty_not_broken_without_outreach(self):
        metrics = self.store.outreach_metrics()
        self.assertEqual(metrics['ttfr_top10'], {'samples': 0, 'median_seconds': None, 'median_hours': None})
        self.assertEqual(metrics['funnel'], {'outreach': 0, 'replied': 0, 'taken': 0})
        self.assertIsNone(metrics['conversion']['outreach_to_reply'])

    def test_stats_expose_the_metric(self):
        lead_id = self.add(21, 4)
        self.store.mark_outreach(lead_id)
        stats = self.store.stats()
        self.assertIn('outreach', stats)
        self.assertEqual(stats['outreach']['funnel']['outreach'], 1)

    def test_stored_template_reply_is_replaced_on_read(self):
        lead_id = self.add(31, 1)
        with self.store.connect() as con:
            con.execute("UPDATE leads SET reply=? WHERE id=?",
                        ('Здравствуйте! Готов обсудить задачу и уточнить требования.', lead_id))
        lead = self.store.get(lead_id)
        self.assertNotIn('готов обсудить', lead['reply'].casefold())
        self.assertIn('1С:Управление торговлей', lead['reply'])


class OutreachApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'api.sqlite3')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), build_handler(self.store))
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.temp.cleanup()

    def post(self, path, data=None):
        request = Request(self.base + path, data=json.dumps(data or {}).encode('utf-8'),
                          headers={'Content-Type': 'application/json'}, method='POST')
        with urlopen(request, timeout=4) as response:
            return response.status, json.load(response)

    def get(self, path):
        with urlopen(self.base + path, timeout=4) as response:
            return response.status, json.load(response)

    def test_draft_is_local_free_and_personalized(self):
        deadline = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        lead = order(41, deadline=deadline)
        lead['competition'] = 2
        lead_id, _ = self.store.upsert(lead)
        with patch('main.CloudAnalyzer.from_environment',
                   side_effect=AssertionError('платный вызов без согласия')):
            status, body = self.post(f'/api/v1/leads/{lead_id}/draft')
        self.assertEqual(status, 200)
        self.assertEqual(body['model'], 'local', 'черновик по умолчанию локальный и бесплатный')
        self.assertIn('1С:Управление торговлей', body['draft'])
        self.assertIn('Срок:', body['draft'])
        self.assertEqual(body['warnings'], [])
        self.assertEqual(self.store.get(lead_id)['draft_text'], body['draft'])

    def test_outreach_endpoint_records_ttfr_and_is_idempotent(self):
        lead_id, _ = self.store.upsert(order(42))
        status, body = self.post(f'/api/v1/leads/{lead_id}/outreach', {'channel': 'manual'})
        self.assertEqual(status, 201)
        self.assertFalse(body['repeat'])
        self.assertIsInstance(body['ttfr_seconds'], int)
        status, again = self.post(f'/api/v1/leads/{lead_id}/outreach', {'channel': 'manual'})
        self.assertEqual(status, 201)
        self.assertTrue(again['repeat'])
        self.assertEqual(again['ttfr_seconds'], body['ttfr_seconds'])

    def test_outreach_for_unknown_lead_is_404(self):
        request = Request(self.base + '/api/v1/leads/999999/outreach',
                          data=b'{}', headers={'Content-Type': 'application/json'}, method='POST')
        try:
            urlopen(request, timeout=4)
        except Exception as error:  # HTTPError
            self.assertEqual(getattr(error, 'code', None), 404)
        else:
            self.fail('неизвестный лид должен давать 404')

    def test_feed_and_card_expose_the_urgency_flag(self):
        deadline = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        lead = order(43, deadline=deadline)
        lead['competition'] = 2
        lead_id, _ = self.store.upsert(lead)
        status, feed = self.get('/api/leads?limit=50')
        self.assertEqual(status, 200)
        row = next(item for item in feed['items'] if item['id'] == lead_id)
        self.assertEqual(row['urgent']['label'], 'Успеть сейчас')
        status, card = self.get(f'/api/v1/leads/{lead_id}')
        self.assertEqual(card['urgent']['competition'], 2)

    def test_stats_endpoint_exposes_ttfr_and_conversion(self):
        lead_id, _ = self.store.upsert(order(44))
        self.post(f'/api/v1/leads/{lead_id}/outreach', {'channel': 'manual'})
        status, stats = self.get('/api/stats')
        self.assertEqual(status, 200)
        self.assertEqual(stats['outreach']['funnel']['outreach'], 1)
        self.assertIn('median_hours', stats['outreach']['ttfr_all'])
        self.assertIn('outreach_to_reply', stats['outreach']['conversion'])


if __name__ == '__main__':
    unittest.main()
