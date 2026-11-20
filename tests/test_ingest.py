import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from main import search_sources
from radar.core import normalize_vacancy
from radar.pipeline import process_batch
from radar.sources import SourceError
from radar.storage import Store


class IngestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'test.sqlite3')
        self.lead = normalize_vacancy({'id': '123', 'name': 'Отчёт 1С'}, source='fl')

    def test_source_can_store_before_its_next_page_fails(self):
        def pages(*_):
            yield self.lead
            saved, = self.store.list()
            self.assertEqual(self.store.jobs()[0]['lead_id'], saved['id'])
            raise SourceError('next page failed')

        with patch('radar.sources.collect', side_effect=pages), patch('main.cloud_configuration', return_value=(None, '')):
            result = search_sources(self.store, {'sources': ['fl'], 'auto_pipeline': True})
        self.assertEqual(result['items'][0]['error'], 'next page failed')
        self.assertEqual(self.store.count(), 1)

    def test_job_and_snapshot_rolled_back_with_publication(self):
        with patch.object(self.store, '_queue_pipeline', side_effect=RuntimeError('rolled back')):
            with self.assertRaises(RuntimeError):
                self.store.upsert(self.lead, auto_pipeline=True)
        self.assertEqual(self.store.count(), 0)
        self.assertEqual(self.store.jobs(), [])

    def test_metadata_revisions_keep_technical_analysis(self):
        lead_id, _ = self.store.upsert(self.lead, auto_pipeline=True)
        with patch('radar.pipeline.cloud_configuration', return_value=(None, '')):
            self.assertEqual(len(process_batch(self.store)), 3)
        updated = dict(self.lead, salary_from=7000, salary_to=7000, currency='RUB', deadline='2030-12-01')
        self.assertEqual(self.store.upsert(updated, auto_pipeline=True)[1], 'updated')
        self.assertEqual(self.store.upsert(updated, auto_pipeline=True)[1], 'existing')
        self.assertEqual(len(self.store.jobs()), 3)
        self.assertEqual(self.store.get(lead_id)['ai_model'], 'local-rules')
        self.store.upsert(dict(updated, description='Поменялось ТЗ'), auto_pipeline=True)
        history = self.store.versions(lead_id)
        self.assertEqual(len(history['publication_versions']), 3)
        self.assertEqual(history['publication_versions'][1]['payload']['salary_from'], 7000)
        self.assertEqual(len(history['analysis_history']), 1)
        self.assertEqual(self.store.jobs()[0]['status'], 'queued')