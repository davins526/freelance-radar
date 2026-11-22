"""Ranking v2: explainable score, hard gates and the calibration metric.

The metric test runs on the hand-labelled ATLAS sample (``tests/fixtures/ranking_golden.json``):
no network, no database, no model calls. A regression in the ordering shows up here
immediately instead of in the feed.
"""
import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import main
from radar import ranking_eval, scoring
from radar.core import normalize_vacancy
from radar.storage import Store

ENV = {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'manual', 'RADAR_JEV_ENABLED': '0',
       'RADAR_DAILY_MODEL_CALLS': '0', 'RADAR_SCHEDULE_ENABLED': '0', 'RADAR_POLL_SOURCES': ''}


def lead(identity, title, description, **extra):
    payload = {'id': identity, 'title': title, 'description': description,
               'url': f'https://example.invalid/{identity}'}
    payload.update(extra)
    return normalize_vacancy(payload, source=extra.get('source', 'fl'))


class GoldenMetricTests(unittest.TestCase):
    """«Было / стало» on the same 60 labelled leads."""

    @classmethod
    def setUpClass(cls):
        cls.fixture = ranking_eval.load_fixture('ranking_golden.json')
        cls.items = cls.fixture['items']
        cls.now = cls.fixture['now']
        cls.labels = ranking_eval.labels_of(cls.items)
        cls.result = ranking_eval.evaluate(cls.items, cls.now)

    def test_precision_and_ndcg_meet_the_acceptance_thresholds(self):
        metrics = self.result['metrics']
        print('\nranking/2 golden60:', ranking_eval.summary(metrics))
        self.assertGreaterEqual(metrics['precision@10'], .8)
        self.assertGreaterEqual(metrics['precision@20'], .7)
        self.assertGreaterEqual(metrics['ndcg@10'], .75)

    def test_the_new_order_beats_the_heuristic_it_replaces(self):
        before = sorted(self.items, key=lambda item: (-item['score'], -int(item.get('id') or 0)))
        baseline = ranking_eval.metrics([item['uid'] for item in before], self.labels)
        print('heuristic baseline:', ranking_eval.summary(baseline))
        self.assertEqual(baseline['precision@10'], .5)
        self.assertGreater(self.result['metrics']['precision@10'], baseline['precision@10'])
        self.assertGreater(self.result['metrics']['precision@20'], baseline['precision@20'])

    def test_top_ten_contains_no_staff_vacancy_resume_or_non_1c_lead(self):
        by_uid = {item['uid']: item for item in self.items}
        for uid in self.result['order'][:10]:
            item = by_uid[uid]
            self.assertEqual(self.labels[uid], 1, item['title'])
            self.assertNotEqual(scoring.gate_of(item)[0], 'not_1c', item['title'])

    def test_every_gated_lead_names_a_known_reason(self):
        self.assertTrue(self.result['gated'])
        for item in self.result['gated']:
            self.assertIn(item['gate'], scoring.GATES)
            self.assertEqual(self.labels[item['uid']], 0, item['title'])

    def test_fresh_collection_does_not_leak_into_the_feed(self):
        holdout = ranking_eval.load_fixture('ranking_holdout.json')
        result = ranking_eval.evaluate(holdout['items'], holdout['now'])
        print('holdout (fresh collection):', ranking_eval.summary(result['metrics']))
        self.assertEqual(result['order'], [])
        self.assertEqual(len(result['gated']), len(holdout['items']))

    def test_order_is_stable_and_uses_freshness_then_budget(self):
        first = ranking_eval.evaluate(self.items, self.now)['order']
        second = ranking_eval.evaluate(list(reversed(self.items)), self.now)['order']
        self.assertEqual(first, second)

        older = dict(self.items[0], id=9001, published_at='2026-11-01T00:00:00+00:00', salary_to=5000)
        newer = dict(self.items[0], id=9002, published_at='2026-11-21T00:00:00+00:00', salary_to=5000)
        cheap = dict(self.items[0], id=9003, published_at='2026-11-21T00:00:00+00:00', salary_to=1000)
        self.assertGreater(scoring.sort_key(newer, self.now), scoring.sort_key(older, self.now))
        self.assertGreater(scoring.sort_key(newer, self.now), scoring.sort_key(cheap, self.now))


class FactorTests(unittest.TestCase):
    def test_explanation_names_the_contributions(self):
        item = lead('x', 'Доработка 1С:УТ 11 — печатная форма',
                    'Нужно доработать печатную форму счёта. Срок — до 25 ноября. ' * 6,
                    employment='Фриланс-заказ', published_at='2026-11-21T22:00:00+00:00',
                    salary_from=120000, salary_to=120000)
        result = scoring.evaluate(item, now='2026-11-22T00:00:00+00:00')
        self.assertEqual(result['gate'], '')
        self.assertGreaterEqual(result['score'], 80)
        self.assertIn('1С:УТ', result['explanation'])
        self.assertIn('+', result['explanation'])
        self.assertEqual([factor['key'] for factor in result['factors']],
                         ['relevance', 'format', 'freshness', 'money', 'clarity', 'risk'])
        total = sum(factor['contribution'] for factor in result['factors'])
        self.assertAlmostEqual(total, result['score'], delta=1.0)
        # Every factor that has a value explains itself; an unknown one says so by absence.
        self.assertTrue(all(factor['detail'] for factor in result['factors']
                            if factor['known'] and factor['key'] != 'risk'))

    def test_unknown_value_is_not_zero_and_redistributes_weight(self):
        known = lead('k', 'Доработка 1С:УТ', 'Нужно доработать отчёт. Срок — до 25 ноября. ' * 6,
                     employment='Фриланс-заказ', published_at='2026-11-21T22:00:00+00:00',
                     salary_from=120000, salary_to=120000)
        unknown = dict(known, id='u', salary_from=None, salary_to=None)
        poor = dict(known, id='p', salary_from=1000, salary_to=1000)
        now = '2026-11-22T00:00:00+00:00'
        unknown_result = scoring.evaluate(unknown, now=now)
        money = next(f for f in unknown_result['factors'] if f['key'] == 'money')
        self.assertFalse(money['known'])
        self.assertEqual(money['contribution'], 0)
        # An unstated budget must not be punished like a bad one.
        self.assertGreater(unknown_result['score'], scoring.evaluate(poor, now=now)['score'])
        self.assertGreaterEqual(unknown_result['score'],
                                scoring.evaluate(known, now=now)['score'] - 5)

    def test_hard_gates(self):
        cases = {
            'resume': lead('r', 'О себе — имею опыт работы', 'Ищу удалённую работу, 1С знаю.'),
            'offer': lead('o', 'Аренда сертификатов 1С', 'Сдам сертификат 1С на месяц.'),
            'staff': lead('s', 'Программист 1С', 'Полная занятость, работа в офисе, 1С:УТ.',
                          employment='Полная занятость'),
            'expired': lead('e', 'Доработка 1С', 'Нужно доработать отчёт.',
                            deadline='2026-01-01T00:00:00+00:00'),
            'no_link': lead('n', 'Доработка 1С', 'Нужно доработать отчёт.', url=''),
            'not_1c': lead('b', 'Натяжка верстки на 1С Битрикс', 'Готовая верстка, Битрикс.'),
            'other_role': lead('a', 'Ищу бухгалтера на проект', 'Привести в порядок учёт в 1С.'),
        }
        for expected, item in cases.items():
            with self.subTest(expected):
                self.assertEqual(scoring.gate_of(item)[0], expected)
        good = lead('g', 'Доработка 1С:УТ', 'Нужно доработать печатную форму.',
                    employment='Фриланс-заказ')
        self.assertEqual(scoring.gate_of(good), ('', ''))

    def test_ratio_is_not_a_1c_signal(self):
        # «1:1 с оригиналом» used to match the loose 1C pattern and let a 3D-render task
        # through the gate (real lead from the feed).
        render = lead('3d', 'Воссоздать реальное фото в 3д',
                      'Нужно воссоздать фото в 3д и сделать рендер 1:1 с оригиналом.')
        self.assertEqual(scoring.gate_of(render)[0], 'not_1c')
        real = lead('real', 'Доработка 1С:УТ', 'Нужно доработать отчёт 1:1 как в примере.')
        self.assertEqual(scoring.gate_of(real)[0], '')

    def test_weights_are_versioned_and_reproducible(self):
        current = scoring.weights()
        self.assertEqual(set(current), set(scoring.FACTOR_ORDER))
        self.assertEqual(scoring.fingerprint(current), scoring.fingerprint(dict(current)))
        self.assertNotEqual(scoring.fingerprint(current),
                            scoring.fingerprint(dict(current, relevance=current['relevance'] + 1)))
        with patch.dict(os.environ, {'RADAR_FEED_WEIGHTS': json.dumps({**current, 'money': 25})}):
            self.assertEqual(scoring.weights()['money'], 25)


class StorageIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'ranking.sqlite3')

    def test_legacy_database_keeps_its_rows_and_gets_scored(self):
        lead_id = self.store.upsert(lead('legacy', 'Доработка 1С:УПП', 'Нужно доработать отчёт.'))[0]
        self.store.modify(lead_id, 'status', 'contacted')
        with self.store.connect() as con:
            con.execute('DROP INDEX IF EXISTS idx_leads_rank')
            for column in ('rank_score', 'rank_gate', 'rank_explanation', 'rank_version',
                           'rank_factors', 'ranked_at'):
                con.execute(f'ALTER TABLE leads DROP COLUMN {column}')
            con.execute('DROP TABLE ranking_weights')
            con.execute('DROP TABLE ranking_exposures')
            before = con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]
        reopened = Store(self.store.path)
        with reopened.connect() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM leads').fetchone()[0], before)
            row = con.execute('SELECT rank_score,rank_gate,rank_version,status FROM leads').fetchone()
            self.assertIsNotNone(row['rank_score'])
            self.assertEqual(row['rank_gate'], '')
            self.assertTrue(row['rank_version'].startswith(scoring.VERSION))
            self.assertEqual(row['status'], 'contacted')
            self.assertEqual(con.execute('SELECT COUNT(*) FROM ranking_weights').fetchone()[0], 1)
        # Opening the same database again must not re-run the migration or duplicate state.
        with reopened.connect() as con:
            events = con.execute('SELECT COUNT(*) FROM lead_events').fetchone()[0]
        Store(self.store.path)
        with reopened.connect() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM lead_events').fetchone()[0], events)

    def test_feed_excludes_gated_leads_and_audit_lists_them(self):
        order = self.store.upsert(lead('order', 'Доработка 1С:УТ', 'Нужно доработать отчёт.',
                                       employment='Фриланс-заказ'))[0]
        resume = self.store.upsert(lead('resume', 'О себе', 'Ищу работу, 1С знаю.'))[0]
        self.assertEqual([row['id'] for row in self.store.list(route='feed')], [order])
        audit = {row['id']: row for row in self.store.list(route='audit')}
        self.assertIn(resume, audit)
        self.assertEqual(audit[resume]['ranking']['gate'], 'resume')
        self.assertEqual(audit[resume]['ranking']['gate_label'], 'Резюме соискателя')
        self.assertEqual([row['id'] for row in self.store.list(route='audit', gate='offer')], [])

    def test_feed_order_and_explanation_are_stored(self):
        ids = [self.store.upsert(lead(str(index), title, description,
                                      published_at=published, salary_to=budget,
                                      employment='Фриланс-заказ'))[0]
               for index, (title, description, published, budget) in enumerate([
                   ('Доработка 1С:УТ', 'Нужно доработать отчёт.', '2026-11-01T00:00:00+00:00', 1000),
                   ('Доработка 1С:ЗУП', 'Нужно доработать отчёт.', '2026-11-21T00:00:00+00:00', 1000),
                   ('Доработка 1С:УНФ', 'Нужно доработать отчёт.', '2026-11-21T00:00:00+00:00', 90000),
               ])]
        rows = self.store.list(route='feed')
        self.assertEqual([row['id'] for row in rows], [ids[2], ids[1], ids[0]])
        self.assertTrue(all(row['ranking']['explanation'] for row in rows))
        self.assertTrue(all(row['ranking']['factors'] for row in rows))

    def test_exposure_and_outcome_events_feed_the_calibration(self):
        lead_id = self.store.upsert(lead('shown', 'Доработка 1С:УТ', 'Нужно доработать отчёт.'))[0]
        rows = self.store.list(route='feed')
        self.assertEqual(self.store.record_exposures(rows), 1)
        self.assertEqual(self.store.record_exposures(rows), 0, 'exposure must be idempotent')
        self.store.modify(lead_id, 'status', 'applied')
        self.store.add_interaction(lead_id, 'proposal', 'Отправил предложение')
        self.store.commercial_event(lead_id, 'response')
        info = self.store.ranking_info()
        self.assertEqual(info['exposures'], 1)
        self.assertEqual(info['outcomes']['outreach'], 1)
        self.assertEqual(info['outcomes']['customer_replied'], 1)
        self.assertFalse(info['calibration']['ready'])
        self.assertEqual(info['calibration']['need'], 100)


class RankingApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'api.sqlite3')
        self.order = self.store.upsert(lead('order', 'Доработка 1С:УТ', 'Нужно доработать отчёт.'))[0]
        self.resume = self.store.upsert(lead('resume', 'О себе', 'Ищу работу, 1С знаю.'))[0]
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(self.store))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def get(self, path):
        # http.client keeps the test independent of the proxy/SSL handlers that urlopen
        # builds from the ambient environment.
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        try:
            connection.request('GET', path)
            response = connection.getresponse()
            return response.status, json.loads(response.read().decode())
        finally:
            connection.close()

    def test_feed_carries_the_explanation_and_audit_carries_the_reason(self):
        status, body = self.get('/api/v1/leads?route=feed&limit=10')
        self.assertEqual(status, 200)
        item, = body['items']
        self.assertEqual(item['id'], self.order)
        self.assertIn('ranking', item)
        self.assertTrue(item['ranking']['explanation'])
        self.assertEqual(item['ranking']['version'].split(':')[0], scoring.version_label().split(':')[0])
        self.assertEqual(body['exposures'], 1)

        status, body = self.get('/api/v1/leads?route=audit&limit=10')
        gated, = body['items']
        self.assertEqual(gated['id'], self.resume)
        self.assertEqual(gated['ranking']['gate'], 'resume')

    def test_ranking_endpoint_reports_version_weights_and_distribution(self):
        status, body = self.get('/api/v1/ranking')
        self.assertEqual(status, 200)
        self.assertEqual(body['formula'], scoring.VERSION)
        self.assertEqual(set(body['weights']), set(scoring.FACTOR_ORDER))
        self.assertEqual(body['total'], 2)
        self.assertEqual(body['gated'], 1)
        self.assertEqual(body['gates']['resume']['count'], 1)
        self.assertIsNotNone(body['distribution']['max'])
        self.assertEqual(body['calibration']['need'], 100)

    def test_unknown_gate_and_route_are_rejected(self):
        self.assertEqual(self.get('/api/v1/leads?route=audit&gate=bogus')[0], 400)
        self.assertEqual(self.get('/api/v1/leads?route=bogus')[0], 400)


class CalibrationTests(unittest.TestCase):
    def test_calibration_search_is_deterministic_and_reports_the_best_set(self):
        fixture = ranking_eval.load_fixture('ranking_golden.json')
        grid = {'relevance': (25, 30), 'format': (15, 20), 'freshness': (10, 15),
                'money': (10, 15), 'clarity': (5, 10)}
        first = ranking_eval.calibrate(fixture['items'], fixture['now'], grid=grid)
        second = ranking_eval.calibrate(fixture['items'], fixture['now'], grid=grid)
        self.assertEqual([row['weights'] for row in first], [row['weights'] for row in second])
        self.assertEqual(len(first), 32)
        best = first[0]
        self.assertGreaterEqual(best['metrics']['precision@10'], .8)
        self.assertGreaterEqual(best['objective'][0], .8)
        # The published weights must be among the best: a calibration that cannot improve
        # the ranking has to leave them alone.
        published = [row for row in first if row['weights'] == scoring.weights()]
        self.assertTrue(published)
        self.assertEqual(published[0]['metrics'], best['metrics'])

    def test_logistic_fit_needs_outcomes_and_maps_to_integer_weights(self):
        samples = [([1.0, 1.0, .8, .5, .5], 1), ([.2, .5, .5, .5, .2], 0)] * 60
        fit = ranking_eval.fit_logistic(samples)
        weights = ranking_eval.weights_from_logistic(fit)
        self.assertEqual(set(weights), set(scoring.FACTOR_ORDER))
        self.assertEqual(sum(weights.values()), 90)
        self.assertGreater(weights['relevance'], 0)


if __name__ == '__main__':
    unittest.main()
