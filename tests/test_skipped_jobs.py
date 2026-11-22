"""Configuration-skipped stages and API validation.

QA B3 (L7): a stub qualification ("Jev is off or the source is not allowed") used to be
stored as a *completed* qualify job, so `_queue_pipeline` returned that same row for the
same version and 41 leads could only be re-processed one by one with `force`. The stage
now ends as `skipped`, which is terminal for the version but not a result: once the
configuration allows work, the same job is queued again without `force`.

L4/L5: `PATCH /api/v1/organizations/{id}` checked the body before existence, and an
unknown `sort` silently fell back to the score order.
"""
import json
import os
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import main
from radar import crm
from radar.core import normalize_vacancy
from radar.pipeline import SKIPPED_REASON, process_one
from radar.storage import Store

BASE_ENV = {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_POLL_SOURCES': '',
            'RADAR_JEV_ENABLED': '0', 'RADAR_DAILY_MODEL_CALLS': '0', 'RADAR_SCHEDULE_ENABLED': '0'}
# The same build after the operator allowed the source and enabled the model.
READY_ENV = {**BASE_ENV, 'RADAR_JEV_ENABLED': '1', 'PLUSVIBE_API_KEY': 'sk-pv-test'}


def publication(identity, title, description, source='fl'):
    return normalize_vacancy({'id': identity, 'title': title, 'description': description,
                              'url': f'https://example.invalid/{identity}'}, source=source)


class SkippedStageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, BASE_ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'skipped.sqlite3')

    def skipped_lead(self, identity='skip-1'):
        lead = self.store.upsert(publication(identity, 'Доработка отчёта 1С', 'Добавить колонку'))[0]
        job = self.store.queue_pipeline(lead)
        self.assertTrue(job['created'])
        self.assertEqual(process_one(self.store)['status'], 'skipped')
        return lead, job

    def test_stub_is_recorded_as_skipped_not_as_a_verdict(self):
        lead, job = self.skipped_lead()
        stored = self.store.job(job['id'])
        self.assertEqual(stored['status'], 'skipped')
        self.assertEqual(stored['error'], '', 'a skipped stage is not an error')
        item = self.store.get(lead)
        self.assertEqual(item['qualification']['reason'], SKIPPED_REASON)
        self.assertEqual(item['qualification']['skipped'], True)
        # The lead still needs a human decision; the job status carries "not executed".
        self.assertEqual((item['route'], item['pipeline_state']), ('REVIEW', 'review'))

    def test_unchanged_configuration_does_not_requeue(self):
        lead, job = self.skipped_lead()
        again = self.store.queue_pipeline(lead)
        self.assertFalse(again['created'], 're-queueing on every poll would flood the queue')
        self.assertEqual(again['status'], 'skipped')
        self.assertEqual(len(self.store.jobs()), 1)

    def test_configuration_change_requeues_without_force(self):
        lead, job = self.skipped_lead()
        with patch.dict(os.environ, READY_ENV, clear=True):
            again = self.store.queue_pipeline(lead)
            self.assertTrue(again['created'])
            self.assertEqual(again['status'], 'queued')
        self.assertEqual(again['id'], job['id'], 'the skipped row itself is re-queued')
        stored = self.store.job(job['id'])
        self.assertEqual((stored['status'], stored['attempts'], stored['finished_at']), ('queued', 0, None))
        self.assertEqual(self.store.get(lead)['pipeline_state'], 'queued')

    def test_allowing_the_source_is_enough_to_requeue(self):
        # The source, not the model switch, was the blocking configuration.
        with patch.dict(os.environ, {**BASE_ENV, 'RADAR_CLOUD_SOURCES': 'manual'}, clear=True):
            lead = self.store.upsert(publication('source-1', 'Доработка отчёта 1С', 'Добавить колонку'))[0]
            self.store.queue_pipeline(lead)
            self.assertEqual(process_one(self.store)['status'], 'skipped')
        with patch.dict(os.environ, {**READY_ENV, 'RADAR_CLOUD_SOURCES': 'manual,fl'}, clear=True):
            self.assertTrue(self.store.queue_pipeline(lead)['created'])

    def test_retry_is_not_offered_for_a_skipped_stage(self):
        _, job = self.skipped_lead()
        with self.assertRaises(ValueError) as caught:
            self.store.retry_job(job['id'])
        self.assertIn('настройке', str(caught.exception))

    def test_bulk_requeue_after_a_configuration_change(self):
        for index in range(3):
            self.skipped_lead(f'bulk-{index}')
        self.assertEqual(self.store.queue_skipped_pipeline(), {'skipped': 3, 'queued': 0})
        with patch.dict(os.environ, READY_ENV, clear=True):
            self.assertEqual(self.store.queue_skipped_pipeline(), {'skipped': 3, 'queued': 3})
            # A second click must not create duplicates.
            self.assertEqual(self.store.queue_skipped_pipeline()['queued'], 0)

    def test_completed_stage_is_still_not_recreated(self):
        # A real verdict is final for the version, even when the configuration is ready.
        with patch.dict(os.environ, READY_ENV, clear=True):
            lead = self.store.upsert(publication('done-1', 'Курьер', 'Доставка документов', source='hh'))[0]
            job = self.store.queue_pipeline(lead)
            self.assertEqual(process_one(self.store)['status'], 'completed')
            again = self.store.queue_pipeline(lead)
        self.assertFalse(again['created'])
        self.assertEqual(again['id'], job['id'])
        self.assertEqual(self.store.job(job['id'])['status'], 'completed')

    def test_legacy_completed_stub_is_migrated_on_open(self):
        lead = self.store.upsert(publication('legacy-stub', 'Доработка отчёта 1С', 'Добавить колонку'))[0]
        version = crm.version_key(dict(self.store.get(lead)))
        with self.store.connect() as con:
            con.execute('''INSERT INTO processing_jobs(lead_id,stage,version_key,status)
                           VALUES(?,?,?,'completed')''', (lead, 'qualify', version))
            con.execute('UPDATE leads SET qualification=? WHERE id=?', (json.dumps(
                {'route': 'REVIEW', 'reason': SKIPPED_REASON, 'analyze': False},
                ensure_ascii=False), lead))
        reopened = Store(self.store.path)
        self.assertEqual(reopened.jobs()[0]['status'], 'skipped')
        with patch.dict(os.environ, READY_ENV, clear=True):
            self.assertTrue(reopened.queue_pipeline(lead)['created'])

    def test_migration_keeps_a_real_completed_job(self):
        lead = self.store.upsert(publication('legacy-real', 'Доработка отчёта 1С', 'Добавить колонку'))[0]
        version = crm.version_key(dict(self.store.get(lead)))
        with self.store.connect() as con:
            con.execute('''INSERT INTO processing_jobs(lead_id,stage,version_key,status)
                           VALUES(?,?,?,'completed')''', (lead, 'qualify', version))
            con.execute('UPDATE leads SET qualification=? WHERE id=?', (json.dumps(
                {'route': 'KEEP', 'reason': 'Клиентский проект с оплатой', 'analyze': True},
                ensure_ascii=False), lead))
        self.assertEqual(Store(self.store.path).jobs()[0]['status'], 'completed')


class SkippedAndValidationApiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # clear=False: the TLS stack needs the inherited environment for local HTTP sockets.
        env = patch.dict(os.environ, BASE_ENV, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'api.sqlite3')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), main.build_handler(self.store))
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def call(self, path, method='GET', body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        request = Request(self.base + path, data=data, method=method,
                          headers={'Content-Type': 'application/json'})
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode())

    def error_code(self, path, method='GET', body=None):
        with self.assertRaises(HTTPError) as caught:
            self.call(path, method, body)
        code = caught.exception.code
        caught.exception.close()
        return code

    def test_unknown_sort_is_rejected_instead_of_falling_back(self):
        self.store.upsert(publication('sort-1', 'Доработка отчёта 1С', 'Добавить колонку'))
        self.assertEqual(self.error_code('/api/v1/leads?sort=bogus'), 400)
        self.assertEqual(self.error_code('/api/v1/leads?sort=SCORE'), 400)
        # An empty value is "not specified", like every other query parameter (parse_qs drops
        # blank values), so it keeps the default order instead of failing the request.
        status, body = self.call('/api/v1/leads?sort=')
        self.assertEqual((status, len(body['items'])), (200, 1))
        for value in ('score', 'newest', 'oldest'):
            status, body = self.call(f'/api/v1/leads?sort={value}')
            self.assertEqual((status, len(body['items'])), (200, 1), value)

    def test_organization_patch_checks_existence_before_the_body(self):
        self.assertEqual(self.error_code('/api/v1/organizations/999999', 'PATCH', {}), 404)
        self.assertEqual(self.error_code('/api/v1/organizations/999999', 'PATCH',
                                         {'sector': 'IT'}), 404)
        lead = self.store.upsert(publication('org-1', 'Доработка отчёта 1С', 'Добавить колонку',
                                             source='fl'))[0]
        org_id = self.store.get(lead)['organization_id']
        self.assertEqual(self.error_code(f'/api/v1/organizations/{org_id}', 'PATCH', {}), 400)
        self.assertEqual(self.error_code(f'/api/v1/organizations/{org_id}', 'PATCH',
                                         {'unknown_field': 'x'}), 400)
        status, body = self.call(f'/api/v1/organizations/{org_id}', 'PATCH', {'sector': 'IT'})
        self.assertEqual((status, body['organization']['sector']), (200, 'IT'))

    def test_bulk_requeue_reports_rows_that_stay_blocked(self):
        # A source that is not in RADAR_CLOUD_SOURCES keeps its stage skipped even after Jev is on.
        allowed = self.store.upsert(publication('bulk-ok', 'Доработка отчёта 1С', 'Добавить колонку'))[0]
        blocked = self.store.upsert(publication('bulk-blocked', 'Доработка отчёта 1С', 'Добавить колонку',
                                                source='hh'))[0]
        for lead in (allowed, blocked):
            self.store.queue_pipeline(lead)
        self.assertEqual(process_one(self.store)['status'], 'skipped')
        self.assertEqual(process_one(self.store)['status'], 'skipped')
        with patch.dict(os.environ, READY_ENV, clear=False):
            status, body = self.call('/api/v1/pipeline/requeue-skipped', 'POST', {})
        self.assertEqual((status, body['skipped'], body['queued']), (202, 2, 1))
        self.assertIn('Не перезапущено: 1', body['warning'])
        self.assertIn('RADAR_CLOUD_SOURCES', body['warning'])

    def test_bulk_requeue_endpoint_reports_the_blocking_configuration(self):
        lead = self.store.upsert(publication('api-skip', 'Доработка отчёта 1С', 'Добавить колонку'))[0]
        self.store.queue_pipeline(lead)
        self.assertEqual(process_one(self.store)['status'], 'skipped')
        status, body = self.call('/api/v1/pipeline/requeue-skipped', 'POST', {})
        self.assertEqual((status, body['skipped'], body['queued']), (202, 1, 0))
        self.assertIn('RADAR_JEV_ENABLED', body['warning'])
        with patch.dict(os.environ, READY_ENV, clear=False):
            status, body = self.call('/api/v1/pipeline/requeue-skipped', 'POST', {})
        self.assertEqual((status, body['queued']), (202, 1))
        self.assertNotIn('warning', body)


if __name__ == '__main__':
    unittest.main()
