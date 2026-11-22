"""Scoped runs: a curated batch must not spend budget on other queued leads.

The pilot needs to qualify 10–20 selected leads while ~200 other leads already sit in
the queue. Claiming by job id order would process those first, so `claim_next` accepts an
explicit `lead_ids` allowlist: every job outside it stays queued untouched.
"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from radar.core import normalize_vacancy
from radar.pipeline import process_batch, process_one
from radar.storage import Store

ENV = {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_POLL_SOURCES': '',
       'RADAR_JEV_ENABLED': '1', 'RADAR_INTELLIGENCE_V2': '0', 'RADAR_MAX_RETRIES': '0',
       'RADAR_DAILY_MODEL_CALLS': '10', 'RADAR_SCHEDULE_ENABLED': '0',
       'PLUSVIBE_API_KEY': 'sk-pv-test'}

VERDICT = {'one_c': .98, 'commercial': .98, 'employment': .02, 'integration': .02,
           'non_order': .02, 'sufficient': .98, 'preliminary_score': 50, 'confidence': .9,
           'evidence': {}}


class FakeJev:
    """Stand-in for JevClient.classify: one paid answer, no network."""

    def __init__(self):
        self.calls = 0

    def classify(self, lead, *, questions=None, state=None):
        self.calls += 1
        return {'value': dict(VERDICT), 'raw': {}, 'usage': {'input_tokens': 100},
                'duration_ms': 1, 'model': 'typesafe/jev-1.14'}


def publication(identity, title='Доработка отчёта 1С', description='Добавить колонку'):
    return normalize_vacancy({'id': identity, 'title': title, 'description': description,
                              'url': f'https://example.invalid/{identity}'}, source='fl')


class ScopedClaimTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'pilot.sqlite3')

    def lead(self, identity):
        lead_id = self.store.upsert(publication(identity))[0]
        self.store.queue_pipeline(lead_id)
        return lead_id

    def test_scope_leaves_other_queued_jobs_untouched(self):
        other = self.lead('other')          # older job, would be claimed first
        selected = self.lead('selected')
        fake = FakeJev()
        outcome = process_one(self.store, jev_factory=lambda: fake, lead_ids=[selected])
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome['status'], 'completed')
        self.assertEqual(fake.calls, 1)
        # The older job of the other lead is still queued and was never claimed.
        other_jobs = [job for job in self.store.jobs(limit=10) if job['lead_id'] == other]
        self.assertEqual([job['status'] for job in other_jobs], ['queued'])
        self.assertEqual(self.store.get(other)['pipeline_state'], 'queued')
        with self.store.connect() as con:
            rows = con.execute('SELECT lead_id FROM model_calls').fetchall()
        self.assertEqual([row[0] for row in rows], [selected])

    def test_batch_stops_when_the_selection_is_drained(self):
        self.lead('other')
        selected = self.lead('selected')
        fake = FakeJev()
        # Qualify queues a deep job only for KEEP/REVIEW + RADAR_DEEP_REVIEW, which is off,
        # so the selection is drained by the qualify stage alone.
        self.assertEqual(len(process_batch(self.store, limit=30, jev_factory=lambda: fake,
                                           lead_ids=[selected])), 1)
        self.assertEqual(process_batch(self.store, limit=30, jev_factory=lambda: fake,
                                       lead_ids=[selected]), [])
        self.assertEqual(fake.calls, 1)

    def test_empty_scope_claims_nothing(self):
        self.lead('other')
        self.assertIsNone(self.store.claim_next(lead_ids=[]))
        self.assertEqual(self.store.jobs(limit=10)[0]['status'], 'queued')

    def test_scope_is_optional(self):
        selected = self.lead('selected')
        self.assertIsNotNone(self.store.claim_next())
        self.assertEqual(self.store.jobs(limit=10)[0]['lead_id'], selected)


if __name__ == '__main__':
    unittest.main()
