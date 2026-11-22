"""Regression tests for the two reproduced "0 leads" causes.

1. A relative ``RADAR_DB_PATH`` used to follow the shell's working directory, so
   starting the app from anywhere but the project folder silently opened (and
   created) a second, empty database.
2. DEV/CONS returned zero for every lead because the work kind was read only from
   a DeepSeek dossier, and the stored Jev verdicts were skipped by a broken schema
   check. The kind is now resolved in one place (``radar/taskkind.py``) and the
   SQL filters use the very same function.
"""
import json
import os
import tempfile
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

import main
from radar import settings, taskkind
from radar.core import normalize_vacancy
from radar.storage import Store


def publication(identity, title, description, source='fl', **extra):
    # A scraped publication always carries a link to its source; the fixture must too,
    # otherwise the «no source link» gate would hide it from the feed (see radar/scoring).
    return normalize_vacancy({'id': identity, 'title': title, 'description': description,
                              'url': f'https://example.invalid/{identity}', **extra},
                             source=source)


class DatabasePathTests(unittest.TestCase):
    """Defect 1: the database must not depend on the process working directory."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name) / 'project'
        self.elsewhere = Path(tmp.name) / 'elsewhere'
        self.project.mkdir()
        self.elsewhere.mkdir()

    def resolve_from(self, directory):
        previous = Path.cwd()
        os.chdir(directory)
        try:
            return settings.database_path(self.project)
        finally:
            os.chdir(previous)

    def test_relative_path_is_anchored_to_the_project_directory(self):
        with patch.dict(os.environ, {'RADAR_DB_PATH': 'data/radar-mvp-test.sqlite3'}, clear=False):
            expected = self.project / 'data' / 'radar-mvp-test.sqlite3'
            self.assertEqual(self.resolve_from(self.project), expected)
            # The regression: a different working directory must not move the database.
            self.assertEqual(self.resolve_from(self.elsewhere), expected)

    def test_absolute_path_is_used_as_given(self):
        absolute = Path(tempfile.gettempdir()) / 'radar-absolute.sqlite3'
        with patch.dict(os.environ, {'RADAR_DB_PATH': str(absolute)}, clear=False):
            self.assertEqual(self.resolve_from(self.elsewhere), absolute)

    def test_default_database_lives_in_the_project(self):
        with patch.dict(os.environ, {'RADAR_DB_PATH': ''}, clear=False):
            self.assertEqual(self.resolve_from(self.elsewhere), self.project / 'data' / 'leads.sqlite3')

    def test_main_and_hh_token_cache_share_the_anchor(self):
        with patch.dict(os.environ, {'RADAR_DB_PATH': 'data/radar-mvp-test.sqlite3',
                                     'HH_USER_AGENT': 'Radar regression test test@example.org'},
                        clear=False):
            previous = Path.cwd()
            os.chdir(self.elsewhere)
            try:
                # main resolves through settings.database_path(ROOT) and the HH token cache
                # must sit next to that same file, not next to the shell's directory.
                self.assertEqual(settings.database_path(main.ROOT),
                                 main.ROOT / 'data' / 'radar-mvp-test.sqlite3')
                from radar.hh import HHClient
                client = HHClient.from_environment()
                self.assertEqual(client.token_cache,
                                 main.ROOT / 'data' / '.hh_app_token.json')
            finally:
                os.chdir(previous)

    def test_store_created_from_another_directory_keeps_the_project_data(self):
        with patch.dict(os.environ, {'RADAR_DB_PATH': 'data/project.sqlite3'}, clear=False):
            path = settings.database_path(self.project)
            store = Store(path)
            store.save(publication('db-path-1', 'Доработка отчёта 1С', 'Добавить колонку в отчёт'))
            previous = Path.cwd()
            os.chdir(self.elsewhere)
            try:
                reopened = Store(settings.database_path(self.project))
                self.assertEqual(reopened.count(), 1)
                self.assertFalse((self.elsewhere / 'data').exists(),
                                 'starting from another directory must not create a second database')
            finally:
                os.chdir(previous)


class TaskKindResolutionTests(unittest.TestCase):
    """Defect 2: DEV/CONS must see every stored verdict and label local guesses."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'fl'},
                         clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'kinds.sqlite3')

    def add(self, identity, title, description, **extra):
        lead = publication(identity, title, description, **extra)
        return self.store.upsert(lead)[0]

    def set_qualification(self, lead_id, payload):
        with self.store.connect() as con:
            con.execute('UPDATE leads SET qualification=? WHERE id=?',
                        (json.dumps(payload, ensure_ascii=False), lead_id))

    def set_dossier(self, lead_id, dossier):
        with self.store.connect() as con:
            con.execute('UPDATE leads SET dossier=? WHERE id=?',
                        (json.dumps(dossier, ensure_ascii=False), lead_id))

    def test_jev_v2_classification_drives_dev_without_a_dossier(self):
        lead = self.add('v2-dev', 'Нужен специалист 1С', 'Обсудим детали после отклика')
        self.set_qualification(lead, {
            'schema_version': 'jev-commercial/1', 'route': 'REVIEW',
            'value': {'nature': 'CLIENT_PROJECT', 'relevance': 88, 'confidence': .8,
                      'work_types': {'PROJECT_DEVELOPMENT': .1, 'CUSTOMIZATION': .92,
                                     'INTEGRATION': .05, 'CONSULTATION': .1}}})
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']),
                         ('development', 'classification'))
        self.assertEqual([row['id'] for row in self.store.list(work_mode='dev')], [lead])
        self.assertEqual(self.store.feed_counts()['modes'], {'dev': 1, 'cons': 0})

    def test_jev_v2_consultation_is_not_dev(self):
        lead = self.add('v2-cons', 'Помощь по 1С', 'Нужен разбор учёта')
        self.set_qualification(lead, {
            'schema_version': 'jev-commercial/1',
            'value': {'nature': 'CLIENT_PROJECT', 'relevance': 70, 'confidence': .7,
                      'work_types': {'PROJECT_DEVELOPMENT': .05, 'CUSTOMIZATION': .05,
                                     'INTEGRATION': 0, 'CONSULTATION': .9}}})
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']),
                         ('consultation', 'classification'))
        self.assertEqual(self.store.list(work_mode='dev'), [])
        self.assertEqual([row['id'] for row in self.store.list(work_mode='cons')], [lead])

    def test_legacy_jev_category_is_mapped_instead_of_ignored(self):
        # The old schema check compared against the legacy version constant, so rows
        # carrying it were dropped; both the SQL and the payload must map it now.
        lead = self.add('legacy', 'Отчёт для 1С', 'Нужен внешний отчёт')
        self.set_qualification(lead, {'schema_version': 'jev-radar/2',
                                      'value': {'category': 'report'}})
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']), ('development', 'legacy'))
        self.assertEqual([row['id'] for row in self.store.list(work_mode='dev')], [lead])

    def test_dossier_wins_over_the_classification(self):
        lead = self.add('dossier-wins', 'Консультация или доработка 1С', 'Уточним после отклика')
        self.set_qualification(lead, {
            'schema_version': 'jev-commercial/1',
            'value': {'work_types': {'CONSULTATION': .9, 'CUSTOMIZATION': .1}}})
        self.set_dossier(lead, {'task_category': 'development', 'summary': 'Доработка'})
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']), ('development', 'dossier'))

    def test_local_rule_types_unclassified_leads_and_is_labelled(self):
        lead = self.add('rule-dev', 'Доработка печатной формы 1С', 'Изменить макет счёта')
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']), ('development', 'rule'))
        self.assertEqual([row['id'] for row in self.store.list(work_mode='dev')], [lead])
        counts = self.store.feed_counts()
        self.assertEqual(counts['modes'], {'dev': 1, 'cons': 0})
        # The preliminary split is reported separately so the interface can mark it.
        self.assertEqual(counts['modes_preliminary'], {'dev': 1, 'cons': 0})

    def test_ambiguous_text_is_not_forced_into_a_mode(self):
        lead = self.add('ambiguous', 'Помощь с учётом', 'Детали после обсуждения')
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']), ('', ''))
        self.assertEqual(self.store.feed_counts()['modes'], {'dev': 0, 'cons': 0})

    def test_equal_evidence_stays_unclear(self):
        lead = self.add('tie', 'Доработка и консультация по 1С', 'Нужна доработка и консультация')
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']), ('unclear', 'rule'))

    def test_pending_filter_still_means_no_model_verdict(self):
        ruled = self.add('pending-rule', 'Доработка отчёта 1С', 'Добавить колонку')
        modelled = self.add('pending-model', 'Консультация по 1С', 'Объяснить проводки')
        self.set_qualification(modelled, {'schema_version': 'jev-commercial/1',
                                          'value': {'work_types': {'CONSULTATION': .95}}})
        pending = [row['id'] for row in self.store.list(task_type='pending')]
        self.assertIn(ruled, pending, 'a rule-based type is not a model classification')
        self.assertNotIn(modelled, pending)
        self.assertEqual([row['id'] for row in self.store.list(task_type='development')], [ruled])

    def test_demo_rows_are_never_typed_by_the_rule(self):
        lead = self.store.save(normalize_vacancy({'id': 'demo-rule', 'name': 'Доработка отчёта 1С',
                                                 'description': 'Изменить печатную форму'},
                                                demo=True, source='demo'))
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']), ('', ''))
        self.assertEqual(self.store.feed_counts()['modes'], {'dev': 0, 'cons': 0})

    def test_resolver_reports_the_same_kind_for_sql_and_payload(self):
        lead = self.add('agree', 'Интеграция 1С и сайта', 'Настроить обмен товарами')
        with self.store.connect() as con:
            self.store._fold(con)
            sql_kind, = con.execute(
                'SELECT ' + taskkind.TASK_KIND_SQL + ' FROM leads WHERE id=?', (lead,)).fetchone()
        self.assertEqual(sql_kind, self.store.get(lead)['effective_task_type'])


class ModeFilterApiTests(unittest.TestCase):
    """The SQL function must be registered on the connection the HTTP API actually uses."""

    def test_work_mode_counts_and_filter_agree_over_http(self):
        with TemporaryDirectory() as tmp, patch.dict(
                os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'fl'}, clear=False):
            store = Store(Path(tmp) / 'api.sqlite3')
            dev = store.upsert(publication('api-dev', 'Доработка отчёта 1С', 'Изменить макет'))[0]
            cons = store.upsert(publication('api-cons', 'Консультация по 1С', 'Объяснить проводки'))[0]
            store.upsert(publication('api-none', 'Помощь с учётом', 'Детали позже'))
            with ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(store)) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'
                try:
                    def read(path):
                        with urlopen(base + path, timeout=10) as response:
                            return response.status, json.loads(response.read().decode())

                    status, body = read('/api/v1/leads?work_mode=dev&counts=1&limit=50')
                    self.assertEqual(status, 200)
                    self.assertEqual([row['id'] for row in body['items']], [dev])
                    self.assertEqual(body['counts']['modes'], {'dev': 1, 'cons': 1})
                    self.assertEqual(body['counts']['modes_preliminary'], {'dev': 1, 'cons': 1})
                    status, body = read('/api/v1/leads?work_mode=cons&counts=1&limit=50')
                    self.assertEqual([row['id'] for row in body['items']], [cons])
                    self.assertEqual(body['counts']['matched'], 1)
                    status, runtime = read('/api/v1/runtime')
                    self.assertEqual(runtime['cloud_sources'], ['fl'])
                    self.assertEqual(Path(runtime['db_path']), store.path)
                finally:
                    server.shutdown()
                    thread.join(timeout=5)

    def test_unknown_route_and_work_mode_are_rejected(self):
        with TemporaryDirectory() as tmp, patch.dict(
                os.environ, {'RADAR_MVP_ENABLED': '1'}, clear=False):
            store = Store(Path(tmp) / 'routes.sqlite3')
            store.upsert(publication('route-1', 'Доработка отчёта 1С', 'Изменить макет'))
            with ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(store)) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'
                try:
                    for query in ('route=bogus', 'work_mode=bogus', 'task_type=bogus'):
                        with self.assertRaises(HTTPError) as caught:
                            urlopen(f'{base}/api/v1/leads?{query}', timeout=10)
                        self.assertEqual(caught.exception.code, 400, query)
                        caught.exception.close()
                finally:
                    server.shutdown()
                    thread.join(timeout=5)

    def test_unknown_status_is_rejected_instead_of_returning_the_feed(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1'}, clear=False):
            store = Store(Path(tmp) / 'status.sqlite3')
            store.upsert(publication('status-1', 'Доработка отчёта 1С', 'Изменить макет'))
            with ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(store)) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'
                try:
                    with self.assertRaises(HTTPError) as caught:
                        urlopen(f'{base}/api/v1/leads?status=bogus', timeout=10)
                    self.assertEqual(caught.exception.code, 400)
                    caught.exception.close()
                    # Known values keep working.
                    for query in ('status=all', 'status=promising', 'status=new'):
                        with urlopen(f'{base}/api/v1/leads?{query}', timeout=10) as response:
                            self.assertEqual(response.status, 200, query)
                finally:
                    server.shutdown()
                    thread.join(timeout=5)

    def test_empty_mvp_database_is_reported_as_a_warning(self):
        with TemporaryDirectory() as tmp, patch.dict(
                os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'fl',
                             'RADAR_POLL_SOURCES': 'fl'}, clear=False):
            store = Store(Path(tmp) / 'empty.sqlite3')
            self.assertEqual(store.count(), 0)
            with ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(store)) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'
                try:
                    with urlopen(base + '/api/v1/runtime', timeout=10) as response:
                        body = json.loads(response.read().decode())
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
            self.assertEqual(body['warnings'], ['База пуста: выполните поиск по площадкам, включите '
                                                'RADAR_POLL_SOURCES или добавьте объявление вручную.'])

    def test_runtime_reports_a_cloud_source_mismatch(self):
        with TemporaryDirectory() as tmp, patch.dict(
                os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'manual',
                             'RADAR_POLL_SOURCES': ''}, clear=False):
            store = Store(Path(tmp) / 'warn.sqlite3')
            with ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(store)) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'
                try:
                    with urlopen(base + '/api/v1/runtime', timeout=10) as response:
                        body = json.loads(response.read().decode())
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
            joined = ' '.join(body['warnings'])
            self.assertIn('RADAR_CLOUD_SOURCES', joined)
            self.assertIn('RADAR_POLL_SOURCES', joined)


if __name__ == '__main__':
    unittest.main()
