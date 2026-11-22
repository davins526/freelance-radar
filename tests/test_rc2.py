import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from main import search_sources
from radar import dossier, privacy, qualification, sources
from radar.core import normalize_vacancy
from radar.pipeline import process_one
from radar.storage import Store
from radar.transport import ProviderError
from tests.test_mvp import decisions


class RC2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Legacy Jev contract; the commercial classification engine is covered separately.
        env = patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'manual',
                                      'RADAR_JEV_ENABLED': '1', 'RADAR_DEEP_REVIEW': '1',
                                      'RADAR_INTELLIGENCE_V2': '0',
                                      'RADAR_DAILY_MODEL_CALLS': '5', 'PLUSVIBE_API_KEY': 'sk-pv-test'}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'rc2.sqlite3')

    def add(self, identity, title, description, *, source='manual', url=None):
        # A real lead always has a link to its source; a fixture without one would be gated
        # as «нет ссылки» and never reach the feed.
        return self.store.upsert(normalize_vacancy({'id': identity, 'title': title, 'description': description,
                                                   'url': url or f'https://example.invalid/{identity}'},
                                                  source=source), auto_pipeline=True)[0]

    @staticmethod
    def jev(**values):
        response = decisions()
        for key, value in values.items():
            answer = response['answers'][key]
            answer[answer['type']] = value
        return patch('radar.qualification.open_jev', side_effect=lambda *_a, **_k: io.BytesIO(json.dumps(response).encode()))

    def deep(self, **payload):
        class Analyzer:
            def chat(self, messages, **kwargs):
                return json.dumps({'summary': 'Разбор задачи', **payload})
        return process_one(self.store, ai_factory=Analyzer)

    def test_openradar_retention_quota_idempotence_and_relevance_order(self):
        now = datetime.now(timezone.utc)
        titles = ('Аренда сертификатов 1С', 'Доработать расширение 1С — срочно', 'Обмен Битрикс и 1С:УТ 11.5',
                  'Разработка сайта на 1С-Битрикс', 'Фото пейзажа')
        rows = [{'id': str(i), 'type': 'gig', 'title': title, 'url': f'https://example.invalid/{i}',
                 'publishedAt': (now - timedelta(days=i)).isoformat()} for i, title in enumerate(titles)]
        with patch.object(sources, 'read_json', return_value=rows), patch('radar.qualification.open_jev') as send, \
                patch.dict(os.environ, {'RADAR_SCAN_QUOTA': '2'}):
            # The per-source quota is pinned here: openradar is a profile source, so its
            # default quota (60) would keep every candidate. RADAR_SCAN_QUOTA=2 restores the
            # boundary this test is about.
            scan = lambda: search_sources(self.store, {'sources': ['openradar'], 'limit': 2})['items'][0]
            report = scan()
            self.assertEqual([report[k] for k in ('added', 'queued', 'deferred', 'no_signal')], [5, 2, 2, 1])
            # Contract change, deliberate (t_c7131de1): a repeat no longer occupies a quota
            # slot, so the second run over the same window queues the two candidates that
            # were deferred the first time ([0, 2] before) and creates no duplicate jobs.
            second = scan()
            self.assertEqual([second['added'], second['queued'], second['deferred']], [0, 2, 0])
            self.assertEqual(len(self.store.jobs()), 4)
            for _ in range(2):
                # OpenRadar is not in RADAR_CLOUD_SOURCES here, so the stage is skipped by
                # configuration and the job is recorded as `skipped`, not as a verdict.
                self.assertEqual(process_one(self.store)['status'], 'skipped')
            send.assert_not_called()
        all_rows = {row['title']: row for row in self.store.list()}
        self.assertIn('configured_exclusion_is_context_only', all_rows[titles[2]]['intake']['reasons'])
        self.assertEqual(all_rows[titles[3]]['intake']['priority'], 2)
        self.assertEqual(all_rows[titles[4]]['intake']['decision'], 'no_signal')
        self.assertEqual(self.store.list(sort='newest')[0]['title'], titles[0])
        feed = [row['title'] for row in self.store.list(route='feed')]
        # A rental ad is no longer merely outranked: the «услуги / реклама / аренда» gate
        # keeps it out of the feed and lists it in the selection audit with its reason.
        self.assertNotIn(titles[0], feed)
        self.assertIn(titles[1], feed)
        audit = {row['title']: row for row in self.store.list(route='audit')}
        self.assertEqual(audit[titles[0]]['ranking']['gate'], 'offer')
        self.assertNotIn(titles[4], feed)
        self.assertEqual([row['title'] for row in self.store.list(route='intake')], [titles[4]])

    def test_freelancehunt_five_pages_have_auditable_decisions(self):
        def page(*args, **kwargs):
            offset = (args[2]['page[number]'] - 1) * 10
            return {'links': {'next': 'unused'}, 'data': [{'id': i + 1, 'attributes': {
                'name': 'Помощь с учётом' if i == 49 else 'Портрет', 'description': 'Подробности обсудим',
                'status': {'id': 11}}} for i in range(offset, offset + 10)]}
        with patch.object(sources, 'read_json', side_effect=page) as fetch:
            row, = search_sources(self.store, {'sources': ['freelancehunt']})['items']
        self.assertEqual((fetch.call_count, row['added'], row['queued'], row['no_signal']), (5, 50, 1, 49))
        self.assertTrue(all(lead['intake']['reasons'] for lead in self.store.list()))

    def test_jev_integration_and_deep_classification_override(self):
        lead = self.add('i', 'Обмен Битрикс и 1С:УТ 11.5', 'Настроить передачу остатков через Битрикс')
        with self.jev(one_c=.8, integration=.98, category='consultation'):
            self.assertEqual(process_one(self.store)['status'], 'completed')
        self.assertEqual(self.store.get(lead)['route'], 'KEEP')
        # The stored Jev category is a model verdict and now drives DEV/CONS before a dossier exists.
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['task_kind_source']), ('consultation', 'legacy'))
        self.assertEqual(self.store.feed_counts()['modes'], {'dev': 0, 'cons': 1})
        self.assertEqual(self.deep(task_category='development', work_kind='integration', external_systems=['Битрикс', 'SAP'],
                                  facts=['Настроить передачу остатков', 'Договор подписан'])['status'], 'completed')
        item = self.store.get(lead)
        self.assertEqual((item['effective_task_type'], item['dossier']['work_kind']), ('development', 'integration'))
        self.assertEqual(item['dossier']['external_systems'], ['Битрикс'])
        self.assertEqual(item['dossier']['facts'], ['Настроить передачу остатков'])
        self.assertEqual([row['id'] for row in self.store.list(work_mode='dev')], [lead])
        self.assertEqual(self.store.feed_counts()['modes'], {'dev': 1, 'cons': 0})

    def test_ambiguous_review_reaches_deep_but_stays_unclassified(self):
        lead = self.add('review', 'Помощь с учётом', 'Детали после обсуждения')
        with self.jev(sufficient=.1, one_c=.6, fit=0.8, category='unknown'):
            process_one(self.store)
        self.assertEqual(self.store.get(lead)['route'], 'REVIEW')
        self.assertEqual(self.deep(task_category='unclear')['status'], 'completed')
        self.assertEqual(self.store.feed_counts()['modes'], {'dev': 0, 'cons': 0})
        self.assertEqual([item['id'] for item in self.store.list(task_type='pending')], [lead])

    def test_router_rejects_confident_absence_of_1c_recorded_in_live_run(self):
        # Values below are the real Jev answers recorded during the live acceptance run
        # for posts that have no relation to 1C (Android game testing, 3D models, ads).
        base = {'employment': .02, 'delegation': 100, 'repeatability': 100,
                'housing': 0, 'category': 'development'}
        android = dict(base, one_c=.01, integration=.01, commercial=.61, non_order=.17,
                       sufficient=.36, preliminary_score=0.0, confidence=1)
        model3d = dict(base, one_c=.02, integration=.01, commercial=.98, non_order=.04,
                       sufficient=.46, preliminary_score=0.0, confidence=1)
        rental = dict(base, one_c=.95, integration=.02, commercial=.02, non_order=.99,
                      sufficient=.9, preliminary_score=10.0, confidence=1)
        ambiguous = dict(base, one_c=.6, integration=.2, commercial=.9, non_order=.05,
                         sufficient=.3, preliminary_score=40.0, confidence=1)
        integration = dict(base, one_c=.8, integration=.98, commercial=.9, non_order=.02,
                           sufficient=.98, preliminary_score=95.0, confidence=1)
        self.assertEqual(qualification.route(android)[0], 'REJECT')
        self.assertEqual(qualification.route(model3d)[0], 'REJECT')
        self.assertEqual(qualification.route(rental)[0], 'REJECT')
        self.assertEqual(qualification.route(ambiguous)[0], 'REVIEW')
        self.assertEqual(qualification.route(integration)[0], 'KEEP')
        # A truncated description must not be rejected on absence of evidence.
        self.assertEqual(qualification.route(android, excerpt=True)[0], 'REVIEW')

    def test_rental_and_standalone_bitrix_are_explicit_jev_rejects(self):
        rental = self.add('r', 'Аренда сертификатов 1С', 'Сдам сертификат')
        with self.jev(non_order=.99, commercial=.02, one_c=.95, fit=0, category='other'):
            process_one(self.store)
        bitrix = self.add('b', 'Сайт на 1С-Битрикс', 'Сделать вёрстку сайта, интеграция не нужна')
        with self.jev(one_c=.03, fit=0, category='other'):
            process_one(self.store)
        self.assertEqual({row['id'] for row in self.store.list(route='REJECT')}, {bitrix, rental})
        self.assertIsNone(process_one(self.store))

    def test_jev_failure_and_retry_then_deep_failure_retains_jev(self):
        lead = self.add('dev', 'Срочная доработка расширения 1С', 'Добавить измерение в расширение')
        with patch('radar.qualification.JevClient.classify', side_effect=ProviderError('Jev недоступен')):
            first = process_one(self.store)
        self.assertEqual(first['status'], 'failed')
        self.assertEqual(self.store.get(lead)['route'], 'REVIEW')
        self.store.retry_job(first['id'])
        with self.jev(category='development'):
            process_one(self.store)
        before = self.store.get(lead)['qualification']
        with patch('radar.dossier.analyze', side_effect=ProviderError('DeepSeek недоступен', status=503)):
            self.assertEqual(process_one(self.store)['status'], 'retry_scheduled')
        self.assertEqual(self.store.get(lead)['qualification'], before)
        with self.store.connect() as con:
            con.execute('UPDATE processing_jobs SET available_at=CURRENT_TIMESTAMP')
        self.assertEqual(self.deep(task_category='development', work_kind='customization')['status'], 'completed')
        self.assertEqual(self.store.get(lead)['effective_task_type'], 'development')

    def test_invalid_deep_is_retried_once_and_telegram_is_independently_blocked(self):
        tg = self.add('t', '1С', 'Задача', url='https://t.me/example/1')
        with patch('radar.qualification.open_jev') as send:
            # Telegram is excluded by policy: the stage never runs and is marked `skipped`.
            self.assertEqual(process_one(self.store)['status'], 'skipped')
            send.assert_not_called()
        self.assertEqual(self.store.get(tg)['route'], 'REVIEW')
        self.add('cons', 'Консультация по 1С', 'Нужна консультация по настройке без кода')
        with self.jev(category='consultation'):
            process_one(self.store)
        with patch('radar.dossier.analyze', side_effect=dossier.InvalidModelResponse('DeepSeek: некорректный JSON')):
            self.assertEqual(process_one(self.store)['status'], 'retry_scheduled')
            with self.store.connect() as con:
                con.execute('UPDATE processing_jobs SET available_at=CURRENT_TIMESTAMP')
            failed = process_one(self.store)
        self.assertEqual(failed['status'], 'failed')
        self.store.retry_job(failed['id'])
        self.assertEqual(self.deep(task_category='consultation')['status'], 'completed')
        self.assertEqual(self.store.feed_counts()['modes'], {'dev': 0, 'cons': 1})

    def test_additive_intake_migration(self):
        self.add('existing', 'Отчёт 1С', 'Новый отчёт')
        with self.store.connect() as con:
            con.execute('ALTER TABLE leads DROP COLUMN intake')
        reopened = Store(self.store.path)
        self.assertEqual(reopened.get(1)['intake'], {})
        self.assertEqual(len(reopened.jobs()), 1)
        with reopened.connect() as con:
            self.assertEqual(con.execute('PRAGMA quick_check').fetchone()[0], 'ok')
            self.assertEqual(con.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_budget_preserves_analysis_but_text_invalidates_both_stages(self):
        publication = normalize_vacancy({'id': 'versions', 'title': 'Доработать расширение 1С',
                                         'description': 'Добавить колонку',
                                         'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}}, source='manual')
        lead, _ = self.store.upsert(publication, auto_pipeline=True)
        with self.jev(category='development'):
            self.assertEqual(process_one(self.store)['status'], 'completed')
        self.assertEqual(self.deep(task_category='development')['status'], 'completed')
        original = self.store.get(lead)
        priced = dict(publication, salary_from=5000, salary_to=5000, currency='RUB')
        self.assertEqual(self.store.upsert(priced, auto_pipeline=True), (lead, 'updated'))
        current = self.store.get(lead)
        self.assertEqual((current['qualification'], current['dossier'], current['content_revision']),
                         (original['qualification'], original['dossier'], original['content_revision']))
        self.assertEqual(current['commercial']['budget']['max'], 5000)
        self.assertIsNone(process_one(self.store))
        self.assertEqual(self.store.upsert(dict(priced, description='Добавить две колонки'), auto_pipeline=True), (lead, 'updated'))
        current = self.store.get(lead)
        self.assertEqual((current['qualification'], current['dossier']), ({}, {}))
        # Model verdicts were cleared; the labelled text rule still recognises the work kind.
        self.assertEqual((current['effective_task_type'], current['task_kind_source']), ('development', 'rule'))
        self.assertEqual(current['content_revision'], original['content_revision'] + 1)
        self.assertEqual((self.store.jobs()[0]['stage'], self.store.jobs()[0]['status']), ('qualify', 'queued'))
        self.assertEqual(len(self.store.versions(lead)['publication_versions']), 3)

    def test_personal_contacts_are_redacted_but_technical_text_is_kept(self):
        text = ('Нужна доработка 1С:УТ 11.5, бюджет 85000 руб. '
                'Звоните +7 (999) 123-45-67, пишите ivan.petrov@example.ru или @ivan_petrov, '
                'также https://t.me/ivan_petrov и 8 800 555 35 35.')
        cleaned = privacy.redact(text)
        for secret in ('999', '123-45-67', 'ivan.petrov@example.ru', '@ivan_petrov', 't.me/ivan_petrov', '555'):
            self.assertNotIn(secret, cleaned)
        for kept in ('1С:УТ 11.5', '85000', 'доработка'):
            self.assertIn(kept, cleaned)
        self.assertEqual(privacy.redact(''), '')
        self.assertEqual(privacy.redact(None), '')
        lead = {'title': 'Задача 1С', 'description': text, 'employment': 'Фриланс-заказ'}
        for state in (qualification.state_for(lead), dossier.state_for(lead)):
            self.assertNotIn('ivan.petrov', state['description'])
            self.assertIn('1С:УТ 11.5', state['description'])

    def test_generic_work_verb_without_1c_is_not_a_candidate(self):
        from radar.intake import signals
        self.assertEqual(signals('Доработка сайта на опенкарт', 'Правки в шаблоне')['priority'], 0)
        self.assertEqual(signals('Интеграция api в опенкарт', 'Настроить API')['priority'], 0)
        self.assertEqual(signals('3D-модель для 3D-печати', 'SolidWorks')['priority'], 0)
        self.assertEqual(signals('Разработка сайта на 1С-Битрикс', 'Вёрстка')['priority'], 2)
        self.assertGreaterEqual(signals('Автоматизация учёта и интеграция', 'Обмен данными')['priority'], 3)
        self.assertGreaterEqual(signals('Интеграция Битрикс с 1С:УТ 11.5', 'Обмен товарами')['priority'], 4)

    def test_model_call_ledger_records_tokens_latency_cost_and_cap(self):
        first = self.store.reserve_model_call('qualify', lead_id=1, model='typesafe/jev-1.14')
        self.assertIsInstance(first, int)
        self.store.finish_model_call(first, status='ok', duration_ms=321,
                                     result={'usage': {'prompt_tokens': 100, 'completion_tokens': 20,
                                                       'total_tokens': 120, 'cost': 0.0012}})
        second = self.store.reserve_model_call('deep', lead_id=1, model='deepseek-v4.1-flash-1017')
        self.store.finish_model_call(second, status='error', error='HTTP 503', duration_ms=1000)
        usage = self.store.model_usage()
        self.assertEqual((usage['calls'], usage['ok'], usage['errors'], usage['tokens']), (2, 1, 1, 120))
        self.assertAlmostEqual(usage['cost'], 0.0012, places=6)
        third = self.store.reserve_model_call('qualify', lead_id=1, model='typesafe/jev-1.14')
        self.store.finish_model_call(third, status='ok', duration_ms=1080,
                                     result={'usage': {'input_tokens': 2027, 'output_tokens': 343}})
        self.assertEqual(self.store.model_usage()['stages']['qualify']['tokens'], 2490)
        self.assertEqual(usage['stages']['qualify']['avg_ms'], 321)
        self.assertEqual(usage['stages']['deep']['errors'], 1)
        self.assertEqual(self.store.stats()['models']['calls'], 3)
        with patch.dict(os.environ, {'RADAR_DAILY_MODEL_CALLS': '2'}):
            self.assertIsNone(self.store.reserve_model_call('qualify', lead_id=2, model='typesafe/jev-1.14'))
        with self.store.connect() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0], 3)