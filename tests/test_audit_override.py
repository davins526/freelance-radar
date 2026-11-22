"""Ручное восстановление лида из «Аудита отбора».

Проверяется ровно то, что обещано владельцу: лид возвращается в ленту одной операцией,
остаётся там после пересчёта ранжирования, обратное действие возвращает его в аудит с
прежней причиной, а история хранит оба перехода. Причина (`rank_gate`) не переписывается
никогда — иначе аудит перестал бы объяснять, почему лид вообще туда попал.
"""
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from main import build_handler
from radar.core import normalize_vacancy
from radar.storage import Store

GATED = ('Ищу бухгалтера на проект — привести в порядок учёт в 1С',
         'Нужен бухгалтер на проект, учёт ведётся в 1С:Бухгалтерия. Работа с документами.')
FINE = ('Доработка отчёта в 1С:Бухгалтерия 3.0',
        'Нужно доработать печатную форму счёта, конфигурация типовая БП 3.0, удалённо.')


def make_lead(title, description, external_id):
    return normalize_vacancy({'id': external_id, 'name': title, 'description': description,
                              'alternate_url': f'https://fl.ru/projects/{external_id}.html'},
                             source='fl')


class OverrideTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'audit.sqlite3')
        self.gated, _ = self.store.upsert(make_lead(*GATED, 'gated-1'))
        self.fine, _ = self.store.upsert(make_lead(*FINE, 'fine-1'))
        self.lead = self.store.get(self.gated)
        self.gate = self.lead['ranking']['gate']
        self.explanation = self.lead['ranking']['explanation']
        self.assertEqual(self.gate, 'other_role', 'фикстура должна попадать в аудит')
        self.assertEqual(self.store.get(self.fine)['ranking']['gate'], '')

    def tearDown(self):
        self.temp.cleanup()

    def ids(self, route):
        return [row['id'] for row in self.store.list(route=route, limit=None)]

    def test_audited_lead_is_out_of_the_feed(self):
        self.assertNotIn(self.gated, self.ids('feed'))
        self.assertIn(self.gated, self.ids('audit'))

    def test_restore_returns_the_lead_to_the_feed(self):
        lead = self.store.set_gate_override(self.gated, True)
        self.assertTrue(lead['ranking']['override'])
        self.assertTrue(lead['ranking']['override_at'])
        self.assertIn(self.gated, self.ids('feed'))
        self.assertNotIn(self.gated, self.ids('audit'))

    def test_the_reason_survives_the_restore(self):
        # Аудит обязан объяснять исключение и после ручного возврата.
        lead = self.store.set_gate_override(self.gated, True)
        self.assertEqual(lead['ranking']['gate'], self.gate)
        self.assertEqual(lead['ranking']['gate_label'], 'Другая роль (не 1С-разработка)')
        self.assertEqual(lead['ranking']['explanation'], self.explanation)
        self.assertTrue(lead['ranking']['explanation'])

    def test_rescoring_does_not_reset_the_decision(self):
        self.store.set_gate_override(self.gated, True)
        with self.store.connect() as con:
            Store.rescore(con)          # пересчёт ранжирования целиком
        self.store.init()               # повторное открытие базы (миграция + возможный rescore)
        lead = self.store.get(self.gated)
        self.assertTrue(lead['ranking']['override'])
        self.assertEqual(lead['ranking']['gate'], self.gate)
        self.assertIn(self.gated, self.ids('feed'))

    def test_remove_returns_the_lead_to_the_audit(self):
        self.store.set_gate_override(self.gated, True)
        lead = self.store.set_gate_override(self.gated, False)
        self.assertFalse(lead['ranking']['override'])
        self.assertEqual(lead['ranking']['gate'], self.gate)
        self.assertNotIn(self.gated, self.ids('feed'))
        self.assertIn(self.gated, self.ids('audit'))

    def test_history_shows_both_transitions(self):
        self.store.set_gate_override(self.gated, True)
        self.store.set_gate_override(self.gated, False)
        events = [row for row in self.store.history(self.gated)
                  if row['type'].startswith('gate_override')]
        self.assertEqual([row['type'] for row in events],
                         ['gate_override_removed', 'gate_override_restored'])
        for row in events:
            self.assertEqual(row['actor'], 'user')
            self.assertEqual(row['details']['gate'], self.gate)
            self.assertTrue(row['details']['gate_label'])
            self.assertTrue(row['created_at'])

    def test_repeating_the_same_decision_adds_no_event(self):
        self.store.set_gate_override(self.gated, True)
        self.store.set_gate_override(self.gated, True)
        events = [row for row in self.store.history(self.gated)
                  if row['type'] == 'gate_override_restored']
        self.assertEqual(len(events), 1)

    def test_a_feed_lead_cannot_be_restored(self):
        with self.assertRaises(ValueError):
            self.store.set_gate_override(self.fine, True)
        self.assertNotIn(self.fine, [row['id'] for row in self.store.list(route='audit')])

    def test_unknown_lead_is_not_found(self):
        self.assertIsNone(self.store.set_gate_override(999999, True))

    def test_restore_also_lifts_the_no_signal_verdict(self):
        # 161 из 193 лидов аудита были сохранены как «нет сигнала»: без этого исключения
        # кнопка убрала бы лид из аудита, но в ленту он бы не попал.
        lead = make_lead('Ищу бухгалтера на проект — учёт в 1С',
                         'Нужен бухгалтер на проект, 1С:Бухгалтерия.', 'gated-2')
        lead['intake'] = {'decision': 'no_signal', 'priority': 0, 'reasons': []}
        lead_id, _ = self.store.upsert(lead)
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1'}):
            self.assertNotIn(lead_id, self.ids('feed'))
            self.assertIn(lead_id, self.ids('audit'))
            self.store.set_gate_override(lead_id, True)
            self.assertIn(lead_id, self.ids('feed'))
            self.assertNotIn(lead_id, self.ids('audit'))

    def test_a_rejected_lead_needs_the_qualification_decision_first(self):
        # Решение команды REJECT сильнее ручного возврата: кнопка не должна его обходить.
        lead_id, _ = self.store.upsert(make_lead(*GATED, 'gated-3'))
        self.assertTrue(self.store.review_route(lead_id, 'REJECT'))
        with self.assertRaises(ValueError) as caught:
            self.store.set_gate_override(lead_id, True)
        self.assertIn('REJECT', str(caught.exception))
        self.assertNotIn(lead_id, self.ids('feed'))
        self.assertIn(lead_id, self.ids('audit'))

    def test_nothing_is_deleted(self):
        before = self.store.count()
        self.store.set_gate_override(self.gated, True)
        self.store.set_gate_override(self.gated, False)
        self.assertEqual(self.store.count(), before)
        self.assertIsNotNone(self.store.get(self.gated))

    def test_audit_counts_follow_the_override(self):
        before = self.store.chat_totals()
        self.store.set_gate_override(self.gated, True)
        after = self.store.chat_totals()
        self.assertEqual(after['total'], before['total'])
        self.assertEqual(after['gated'], before['gated'] - 1)
        self.assertEqual(after['feed'], before['feed'] + 1)


class OverrideEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.store = Store(Path(cls.temp.name) / 'audit.sqlite3')
        cls.gated, _ = cls.store.upsert(make_lead(*GATED, 'gated-1'))
        cls.fine, _ = cls.store.upsert(make_lead(*FINE, 'fine-1'))
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), build_handler(cls.store))
        cls.url = 'http://127.0.0.1:' + str(cls.server.server_port)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join(3)
        cls.temp.cleanup()

    def get(self, path):
        with urlopen(self.url + path, timeout=5) as response:
            return response.status, response.read().decode('utf-8')

    def patch(self, path, data):
        request = Request(self.url + path, data=json.dumps(data, ensure_ascii=False).encode(),
                          headers={'Content-Type': 'application/json'}, method='PATCH')
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            try:
                return error.code, json.load(error)
            finally:
                error.close()

    def feed_ids(self, route):
        _, text = self.get('/api/leads?route=' + route + '&limit=500')
        return [row['id'] for row in json.loads(text)['items']]

    def test_restore_endpoint_moves_the_lead(self):
        status, data = self.patch(f'/api/v1/leads/{self.gated}/gate', {'restore': True})
        self.assertEqual(status, 200)
        self.assertTrue(data['lead']['ranking']['override'])
        self.assertIn(self.gated, self.feed_ids('feed'))
        self.assertNotIn(self.gated, self.feed_ids('audit'))
        status, data = self.patch(f'/api/v1/leads/{self.gated}/gate', {'restore': False})
        self.assertEqual(status, 200)
        self.assertFalse(data['lead']['ranking']['override'])
        self.assertIn(self.gated, self.feed_ids('audit'))

    def test_bad_body_and_unknown_lead(self):
        status, data = self.patch(f'/api/v1/leads/{self.gated}/gate', {'restore': 'yes'})
        self.assertEqual(status, 400)
        self.assertIn('restore', data['error'])
        status, _ = self.patch('/api/v1/leads/999999/gate', {'restore': True})
        self.assertEqual(status, 404)

    def test_restoring_a_feed_lead_is_a_client_error(self):
        status, data = self.patch(f'/api/v1/leads/{self.fine}/gate', {'restore': True})
        self.assertEqual(status, 400)
        self.assertIn('не в аудите', data['error'])

    def test_export_carries_the_override(self):
        self.patch(f'/api/v1/leads/{self.gated}/gate', {'restore': True})
        _, text = self.get('/api/export.json')
        row = next(item for item in json.loads(text) if item['id'] == self.gated)
        self.assertEqual(row['rank_gate'], 'other_role')
        self.assertEqual(row['gate_override'], 1)
        self.assertTrue(row['in_feed'])
        self.assertTrue(row['gated'])
        _, csv_text = self.get('/api/export.csv')
        header = csv_text.splitlines()[0]
        for column in ('rank_gate', 'gate_override', 'in_feed'):
            self.assertIn(column, header)
        line = next(row for row in csv_text.splitlines()[1:] if row.startswith(f'{self.gated};'))
        fields = line.split(';')
        columns = header.split(';')
        self.assertEqual(fields[columns.index('rank_gate')], 'other_role')
        self.assertEqual(fields[columns.index('gate_override')], '1')
        self.assertEqual(fields[columns.index('in_feed')], '1')

    def test_ranking_and_stats_report_the_override(self):
        self.patch(f'/api/v1/leads/{self.gated}/gate', {'restore': True})
        _, text = self.get('/api/v1/ranking')
        info = json.loads(text)
        self.assertEqual(info['overridden'], 1)
        self.assertEqual(sum(row['count'] for row in info['gates'].values()),
                         info['gated'])
        _, text = self.get('/api/stats')
        self.assertEqual(json.loads(text)['overridden'], 1)


if __name__ == '__main__':
    unittest.main()
