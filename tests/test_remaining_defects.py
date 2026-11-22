"""Remaining defects from the QA regression (L1, L2, L6) and the runtime contract.

L1: `task_type=pending` («Без оценки ИИ») used to return rule-derived types in the payload,
    so 48 of 60 rows showed a «Разработка ≈» chip under a filter that promises no AI verdict.
L2: the CSV export dropped the type the interface displays (no `effective_task_type`).
L6: `main.py --backup <existing path>` printed a traceback instead of an operator message.
"""
import csv
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

import main
from radar.core import normalize_vacancy
from radar.storage import Store

ENV = {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'manual', 'RADAR_POLL_SOURCES': '',
       'RADAR_JEV_ENABLED': '0', 'RADAR_DAILY_MODEL_CALLS': '0', 'RADAR_SCHEDULE_ENABLED': '0'}


def publication(identity, title, description, source='fl'):
    return normalize_vacancy({'id': identity, 'title': title, 'description': description,
                              'url': f'https://example.invalid/{identity}'}, source=source)


class DefectD6ToD9Tests(unittest.TestCase):
    """QA D-6…D-9: empty-state copy, ignored `gate`, unknown query params, export scope."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, ENV, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'defects.sqlite3')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(self.store))
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def request(self, path):
        try:
            with urlopen(self.base + path, timeout=10) as response:
                return response.status, response.read()
        except HTTPError as error:
            return error.code, error.read()

    def seed(self):
        order = self.store.upsert(publication('order', 'Доработка 1С:УТ', 'Нужно доработать отчёт.'))[0]
        resume = self.store.upsert(publication('resume', 'О себе', 'Ищу работу, 1С знаю.'))[0]
        return order, resume

    def test_d7_gate_outside_audit_is_rejected(self):
        self.seed()
        status, body = self.request('/api/v1/leads?gate=not_1c')
        self.assertEqual(status, 400)
        self.assertIn('route=audit', json.loads(body)['error'])
        self.assertEqual(self.request('/api/v1/leads?route=audit&gate=resume')[0], 200)
        self.assertEqual(self.request('/api/v1/leads?route=feed&gate=')[0], 200)

    def test_d8_unknown_query_parameter_is_rejected(self):
        self.seed()
        status, body = self.request('/api/v1/leads?sourse=fl')
        self.assertEqual(status, 400)
        self.assertIn('sourse', json.loads(body)['error'])
        # Every parameter the interface sends still works.
        known = ('limit=10&offset=0&project=0&task_type=all&work_mode=all&route=feed&gate='
                 '&status=all&sort=score&q=&config=all&fav=0&source=all&duplicates=0&counts=1')
        self.assertEqual(self.request('/api/v1/leads?' + known)[0], 200)

    def test_d9_export_marks_gated_rows_and_covers_the_whole_database(self):
        order, resume = self.seed()
        status, body = self.request('/api/export.json')
        self.assertEqual(status, 200)
        rows = json.loads(body)
        self.assertEqual(len(rows), 2)
        by_id = {row['id']: row for row in rows}
        self.assertEqual((by_id[order]['gated'], by_id[resume]['gated']), (False, True))
        status, body = self.request('/api/export.csv')
        self.assertEqual(status, 200)
        csv_rows = list(csv.DictReader(io.StringIO(body.decode('utf-8-sig')), delimiter=';'))
        self.assertIn('gated', csv_rows[0])
        self.assertEqual({row['id']: row['gated'] for row in csv_rows},
                         {str(order): '0', str(resume): '1'})
        # The feed is the visible subset; the export is the audit trail.
        self.assertEqual(len(json.loads(self.request('/api/v1/leads?limit=50')[1])['items']), 1)

    def test_d6_empty_search_state_names_the_query_not_the_mode(self):
        source = (Path(__file__).resolve().parent.parent / 'static' / 'app.js').read_text(encoding='utf-8')
        # The empty-state branch must look at the search query before the work mode, and
        # offer a reset, otherwise a search miss is explained as «режим CONS пуст».
        branch = source[source.index('const query = (state.search'):source.index('if (!query && state.mode')]
        self.assertIn('По запросу «${query}» ничего не найдено', branch)
        self.assertIn('empty-reset-search', branch)
        self.assertIn('Сбросить поиск', branch)
        # The query copy is evaluated before the mode copy: a search miss never falls
        # through to «В режиме CONS…».
        self.assertLess(branch.index('По запросу «${query}»'),
                        branch.index('state.mode.toUpperCase()'))


class FeedContractTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, ENV, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'feed.sqlite3')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(self.store))
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def get(self, path, raw=False):
        with urlopen(self.base + path, timeout=10) as response:
            payload = response.read()
        return payload if raw else json.loads(payload.decode())

    def rule_lead(self):
        """A lead whose only type signal is the local text rule."""
        return self.store.upsert(publication('rule-1', 'Доработка отчёта 1С', 'Добавить колонку'))[0]

    def model_lead(self):
        lead = self.store.upsert(publication('model-1', 'Нужна консультация по 1С', 'Разобрать учёт'))[0]
        with self.store.connect() as con:
            con.execute("UPDATE leads SET task_type='consultation' WHERE id=?", (lead,))
        return lead

    def test_pending_filter_reports_only_model_types(self):
        self.rule_lead()
        self.model_lead()
        # Everywhere else the rule-typed lead keeps its preliminary type.
        body = self.get('/api/v1/leads?limit=50')
        rule_row = next(item for item in body['items'] if item['title'].startswith('Доработка'))
        self.assertEqual((rule_row['effective_task_type'], rule_row['task_kind_source']), ('development', 'rule'))

        body = self.get('/api/v1/leads?task_type=pending&counts=1&limit=50')
        for item in body['items']:
            self.assertIn(item['task_kind_source'], ('', 'stored'), item['title'])
            self.assertNotEqual(item['task_kind_source'], 'rule')
            if item['task_kind_source'] == '':
                self.assertEqual(item['effective_task_type'], '')
        # The rule row is in this view (no model verdict) but carries no type chip, and the
        # mode counter must not claim it.
        pending = {item['title']: item for item in body['items']}
        self.assertIn('Доработка отчёта 1С', pending)
        self.assertEqual((pending['Доработка отчёта 1С']['effective_task_type'],
                          pending['Доработка отчёта 1С']['task_kind_source']), ('', ''))
        self.assertEqual(body['counts']['modes'], {'dev': 0, 'cons': 0})
        self.assertEqual(body['counts']['modes_preliminary'], {'dev': 0, 'cons': 0})
        # The model-typed lead has a verdict, so it is not in the "no AI verdict" view.
        self.assertNotIn('Нужна консультация по 1С', pending)
        body = self.get('/api/v1/leads?task_type=pending&work_mode=cons&counts=1&limit=50')
        self.assertEqual(body['counts']['matched'], 0)

    def test_csv_export_carries_the_effective_type(self):
        self.rule_lead()
        text = self.get('/api/export.csv', raw=True).decode('utf-8-sig')
        rows = list(csv.DictReader(io.StringIO(text), delimiter=';'))
        self.assertIn('effective_task_type', rows[0])
        self.assertIn('task_kind_source', rows[0])
        row = next(item for item in rows if item['title'].startswith('Доработка'))
        self.assertEqual(row['task_type'], '')
        self.assertEqual((row['effective_task_type'], row['task_kind_source']), ('development', 'rule'))

    def test_runtime_exposes_path_sources_and_warnings(self):
        body = self.get('/api/v1/runtime')
        self.assertEqual(Path(body['db_path']), self.store.path)
        self.assertEqual(body['cloud_sources'], ['manual'])
        self.assertTrue(any('RADAR_POLL_SOURCES' in warning for warning in body['warnings']))


class BackupCommandTests(unittest.TestCase):
    def test_existing_target_prints_a_message_instead_of_a_traceback(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / 'backup-source.sqlite3'
        Store(db)
        existing = Path(tmp.name) / 'already-there.sqlite3'
        existing.write_bytes(b'')
        stderr, stdout = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {'RADAR_DB_PATH': str(db), 'RADAR_MVP_ENABLED': '1'}, clear=False), \
                patch.object(sys, 'argv', ['main.py', '--backup', str(existing)]), \
                redirect_stderr(stderr), redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as caught:
                main.main()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn('Укажите новый путь', stderr.getvalue())
        self.assertNotIn('Traceback', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
