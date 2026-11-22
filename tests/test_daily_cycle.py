"""QA of the morning cycle: the daily limit, deferred jobs, the honest summary and the
five High defects of the full audit (t_ee306de4).

Every case here is a reproduction of a defect that broke the daily scenario, so each test
names the behaviour the operator relies on rather than an internal detail:

* D1 — a limit below the run's caps queues only what the run can pay for;
* D2 — a quota refusal defers the job, and the next run picks it up without `force`;
* D3 — the run summary sees failed jobs and deferred work, not only its own calls;
* H1 — `.env` in UTF-16 starts the application (or fails with a sentence, not a traceback);
* H2 — a chat answer is a paid call: it is written to the ledger and counted by the limit;
* H3 — teacher/analyst vacancies stay out of the feed (precision@frozen ≥ 0.90);
* H4 — «Успеть сейчас» sorts before the score, with the reason in rank_explanation;
* H5 — a reply never asks for a configuration the lead already names;
* D4 — the archive age policy is per source, and a policy change brings leads back;
* M1/M2/M3 — untyped leads are reachable, a broken `.env` quote is a message, and a cost
  that was not measured is «нет данных», not zero.
"""
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import main as app
from radar import background, fixtures, lifecycle, reply, scoring
from radar.core import normalize_vacancy
from radar.settings import daily_model_limit
from radar.storage import Store
from radar.transport import ProviderError

UTC = timezone.utc


class FakeJev:
    """A model double that answers a valid classification without a network call."""

    def classify(self, lead, *, questions=None, state=None):
        return {'value': {'nature': 'CLIENT_PROJECT', 'work_types': {'PROJECT_DEVELOPMENT': 0.9},
                          'relevance': 0.9, 'route': 'KEEP', 'confidence': 0.9,
                          'summary': 'Доработка 1С'},
                'raw': {'route': 'KEEP'}, 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}}


class BrokenJev:
    def classify(self, lead, *, questions=None, state=None):
        raise ProviderError('PlusVibe вернул ошибку HTTP 500.', status=500, transient=False)


def vacancy(identity, source='fl', title='Доработка 1С:Управление торговлей',
            description='Добавить печатную форму в 1С:Управление торговлей', **extra):
    payload = {'id': identity, 'title': title, 'description': description,
               'url': f'https://fl.ru/projects/{identity}', **extra}
    return normalize_vacancy(payload, source=source)


class StoreCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / 'radar.sqlite3')


# ---------------------------------------------------------------------------
# D1 — the daily limit follows the caps
# ---------------------------------------------------------------------------
class DailyLimitTests(StoreCase):
    def test_default_limit_is_two_runs_of_the_caps(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(daily_model_limit(), 2 * (20 + 10))
        with patch.dict(os.environ, {'RADAR_SCHEDULE_JEV_CAP': '5', 'RADAR_SCHEDULE_DEEP_CAP': '3'}, clear=True):
            self.assertEqual(daily_model_limit(), 16)

    def test_explicit_low_limit_is_honoured_and_warned(self):
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_DAILY_MODEL_CALLS': '5',
                                     'RADAR_SCHEDULE_JEV_CAP': '20', 'RADAR_SCHEDULE_DEEP_CAP': '10'},
                        clear=False):
            self.assertEqual(daily_model_limit(), 5)
            warnings = app.runtime_warnings(None)
        self.assertTrue(any('RADAR_DAILY_MODEL_CALLS=5' in item for item in warnings), warnings)
        self.assertTrue(any('обрежет' in item for item in warnings), warnings)

    def test_run_queues_only_what_the_remaining_limit_can_pay(self):
        leads = [vacancy(f'limit-{index}') for index in range(10)]
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'fl',
                                     'RADAR_DAILY_MODEL_CALLS': '5'}):
            result = app.save_scan(self.store, iter(leads), auto_pipeline=True, job_budget=5)
            jobs = [row for row in self.store.jobs(50) if row['stage'] != 'classify']
            states = [row['pipeline_state'] for row in self.store.list(limit=None, route='feed')]
        self.assertEqual(len(jobs), 5, jobs)
        self.assertEqual(result['jobs_deferred'], 5)
        # The other five publications are stored — they are real orders — but not queued.
        self.assertEqual(self.store.count(), 10)
        self.assertEqual(states.count('unprocessed'), 5)

    def test_scheduler_trims_caps_to_the_remaining_limit(self):
        from radar.schedule import ScheduleConfig, Scheduler
        config = ScheduleConfig(enabled=True, interval_minutes=60, start=datetime(2026, 1, 1, 0, 0).time(),
                                end=datetime(2026, 1, 1, 23, 59).time(), tz=UTC, tz_name='UTC',
                                jev_cap=20, deep_cap=10, max_seconds=5, limit=5)
        with patch.dict(os.environ, {'RADAR_DAILY_MODEL_CALLS': '5', 'RADAR_POLL_SOURCES': 'fl',
                                     'RADAR_MVP_ENABLED': '1', 'RADAR_LIFECYCLE_ENABLED': '0'}):
            scheduler = Scheduler(self.store, lambda store, data: {'items': []},
                                  lambda store, jev, deep, seconds: {'stop': 'queue_empty'},
                                  config_factory=lambda: config)
            run = scheduler.trigger('manual')
            summary = scheduler._execute(run['id'])
        self.assertEqual(summary['budget']['remaining'], 5)
        self.assertEqual((summary['budget']['jev_cap'], summary['budget']['deep_cap']), (5, 0))
        self.assertTrue(summary['budget']['caps_truncated'])


# ---------------------------------------------------------------------------
# D2 — a quota refusal defers the job, a real error fails it
# ---------------------------------------------------------------------------
class DeferredJobTests(StoreCase):
    def queue(self, identity='defer-1'):
        # The stage name is decided when the job is created: with MVP on it is `qualify`,
        # which is the stage that spends a paid call.
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'fl'}):
            lead_id, _ = self.store.upsert(vacancy(identity), auto_pipeline=True)
        return lead_id

    def test_quota_refusal_defers_instead_of_failing(self):
        from radar.pipeline import process_one
        lead_id = self.queue()
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_JEV_ENABLED': '1',
                                     'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_DAILY_MODEL_CALLS': '0',
                                     'RADAR_INTELLIGENCE_V2': '1'}):
            outcome = process_one(self.store, jev_factory=lambda: FakeJev())
        self.assertEqual(outcome['status'], 'deferred')
        self.assertEqual(self.store.job(outcome['id'])['status'], 'deferred')
        self.assertEqual(self.store.get(lead_id)['pipeline_state'], 'deferred')
        self.assertEqual(self.store.deferred_summary(), {'jobs': 1, 'leads': 1})

    def test_next_run_picks_the_deferred_job_up_without_force(self):
        from radar.pipeline import process_one
        lead_id = self.queue('defer-2')
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_JEV_ENABLED': '1',
                                     'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_DAILY_MODEL_CALLS': '0'}):
            deferred = process_one(self.store, jev_factory=lambda: FakeJev())
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_JEV_ENABLED': '1',
                                     'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_DAILY_MODEL_CALLS': '50'}):
            requeued = self.store.requeue_deferred()
            self.assertEqual(requeued, {'deferred': 1, 'queued': 1})
            job = self.store.job(deferred['id'])
            self.assertEqual(job['status'], 'queued')
            self.assertEqual(job['attempts'], 0)
            self.assertEqual(self.store.get(lead_id)['pipeline_state'], 'queued')
            # The queue hands the same job back — no new row, no `force`.
            claimed = self.store.claim_next(stages=('qualify',))
        self.assertEqual(claimed['id'], deferred['id'])

    def test_real_error_stays_failed_and_is_not_requeued(self):
        from radar.pipeline import process_one
        lead_id = self.queue('fail-1')
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_JEV_ENABLED': '1',
                                     'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_DAILY_MODEL_CALLS': '50',
                                     'RADAR_MAX_RETRIES': '0'}):
            outcome = process_one(self.store, jev_factory=lambda: BrokenJev())
            self.assertEqual(outcome['status'], 'failed')
            self.assertEqual(self.store.get(lead_id)['pipeline_state'], 'failed')
            self.assertEqual(self.store.requeue_deferred(), {'deferred': 0, 'queued': 0})
        self.assertEqual(self.store.job(outcome['id'])['status'], 'failed')

    def test_migration_returns_quota_failures_and_keeps_real_ones(self):
        quota_id, _ = self.store.upsert(vacancy('mig-quota'), auto_pipeline=True)
        real_id, _ = self.store.upsert(vacancy('mig-real'), auto_pipeline=True)
        with self.store.connect() as con:
            con.execute("UPDATE processing_jobs SET status='failed',error=? WHERE lead_id=?",
                        ('Дневной лимит фоновых вызовов модели исчерпан', quota_id))
            con.execute("UPDATE processing_jobs SET status='failed',error=? WHERE lead_id=?",
                        ('PlusVibe вернул ошибку HTTP 500.', real_id))
            con.execute("UPDATE leads SET pipeline_state='failed' WHERE id IN (?,?)", (quota_id, real_id))
        # Reopening the base is what the operator does after the update: the migration runs.
        reopened = Store(self.store.path)
        self.assertEqual(reopened.get(quota_id)['pipeline_state'], 'deferred')
        self.assertEqual(reopened.get(real_id)['pipeline_state'], 'failed')
        with reopened.connect() as con:
            statuses = {row['lead_id']: row['status'] for row in
                        con.execute('SELECT lead_id,status FROM processing_jobs')}
        self.assertEqual(statuses[quota_id], 'deferred')
        self.assertEqual(statuses[real_id], 'failed')


# ---------------------------------------------------------------------------
# D3 — the run summary sees the queue, not only its own calls
# ---------------------------------------------------------------------------
class RunSummaryTests(StoreCase):
    def test_summary_counts_failed_jobs_and_deferred_work(self):
        from radar.schedule import ScheduleConfig, Scheduler
        lead_id, _ = self.store.upsert(vacancy('summary-1'), auto_pipeline=True)
        with self.store.connect() as con:
            con.execute("UPDATE processing_jobs SET stage='deep' WHERE lead_id=?", (lead_id,))
        config = ScheduleConfig(enabled=True, interval_minutes=60, start=datetime(2026, 1, 1, 0, 0).time(),
                                end=datetime(2026, 1, 1, 23, 59).time(), tz=UTC, tz_name='UTC',
                                jev_cap=5, deep_cap=5, max_seconds=10, limit=5)
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_POLL_SOURCES': '',
                                     'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_LIFECYCLE_ENABLED': '0',
                                     'RADAR_DAILY_MODEL_CALLS': '50'}):
            scheduler = Scheduler(self.store, lambda store, data: {'items': []},
                                  background.process_queue, config_factory=lambda: config)
            run = scheduler.trigger('manual')
            summary = scheduler._execute(run['id'])
        # A deep stage for a source that is not allowed to reach the model is a real error.
        self.assertGreaterEqual(summary['errors_count'], 1, summary)
        self.assertEqual(summary['jobs_failed'], 1)
        self.assertIn('queue', summary)
        self.assertEqual(summary['queue']['failed'], 1)

    def test_process_queue_reports_what_it_did(self):
        lead_id, _ = self.store.upsert(vacancy('queue-1'), auto_pipeline=True)
        with self.store.connect() as con:
            con.execute("UPDATE processing_jobs SET stage='deep' WHERE lead_id=?", (lead_id,))
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': '',
                                     'RADAR_DAILY_MODEL_CALLS': '50'}):
            report = background.process_queue(self.store, 0, 5, 10)
        self.assertEqual(report['queue']['failed'], 1)
        self.assertEqual(report['queue']['processed'], 0)


# ---------------------------------------------------------------------------
# H1 / M2 — the .env file is read, not crashed on
# ---------------------------------------------------------------------------
class EnvFileTests(unittest.TestCase):
    def test_utf16_env_is_read(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / '.env'
        path.write_bytes('RADAR_QA_UTF16=значение\n'.encode('utf-16'))
        text = app.decode_env(path.read_bytes())
        self.assertIn('RADAR_QA_UTF16=значение', text)

    def test_cp1251_env_is_read(self):
        text = app.decode_env('RADAR_QA_CP=значение\n'.encode('cp1251'))
        self.assertIn('значение', text)

    def test_unclosed_quote_is_a_sentence_not_a_traceback(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / '.env'
        path.write_text('RADAR_QA_BAD="data/leads.sqlite3\n', encoding='utf-8')
        with self.assertRaises(ValueError) as error:
            app.load_env(path)
        self.assertIn('незакрытая кавычка', str(error.exception))

    def test_inline_comment_does_not_become_a_file_name(self):
        self.assertEqual(app.env_value('data/leads.sqlite3  # рабочая база'), 'data/leads.sqlite3')
        self.assertEqual(app.env_value('"data/leads.sqlite3"'), 'data/leads.sqlite3')

    def test_load_env_sets_the_value(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / '.env'
        path.write_text('RADAR_QA_KEY=value  # comment\n', encoding='utf-8')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('RADAR_QA_KEY', None)
            app.load_env(path)
            self.assertEqual(os.environ['RADAR_QA_KEY'], 'value')


# ---------------------------------------------------------------------------
# H2 — chat is a paid call
# ---------------------------------------------------------------------------
class ChatAccountingTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), app.build_handler(self.store))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)
        self.store.upsert(normalize_vacancy({'id': 'chat-1', 'title': 'Доработка 1С',
                                             'description': 'Добавить печатную форму',
                                             'url': 'https://fl.ru/projects/chat-1'}, source='fl'),
                          auto_pipeline=False)

    def post(self, payload):
        request = Request(self.url + '/api/v1/chat', method='POST',
                          data=json.dumps(payload, ensure_ascii=False).encode(),
                          headers={'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except Exception as error:  # HTTPError carries the body we assert on
            return getattr(error, 'code', 0), json.loads(error.read() or b'{}')

    def test_three_chats_are_three_ledger_rows(self):
        answer = json.dumps({'answer': 'Один заказ', 'recommendations': []})
        with patch.dict(os.environ, {'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_DAILY_MODEL_CALLS': '10'}), \
                patch('main.CloudAnalyzer.from_environment') as factory:
            factory.return_value.chat.return_value = answer
            factory.return_value.chat.side_effect = None
            factory.return_value.chat = lambda *a, **k: (k['metadata'].update(
                {'prompt_tokens': 100, 'completion_tokens': 50}), answer)[1]
            for _ in range(3):
                status, _body = self.post({'messages': ['Топ заказов']})
                self.assertEqual(status, 200)
        with self.store.connect() as con:
            rows = con.execute("SELECT stage,prompt_tokens,completion_tokens,total_tokens,status "
                               "FROM model_calls ORDER BY id").fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual({row['stage'] for row in rows}, {'chat'})
        self.assertEqual(rows[0]['total_tokens'], 150)
        self.assertEqual(rows[0]['status'], 'ok')
        self.assertEqual(self.store.model_calls_today(), 3)

    def test_chat_refuses_when_the_limit_is_spent(self):
        with patch.dict(os.environ, {'RADAR_CLOUD_SOURCES': 'fl', 'RADAR_DAILY_MODEL_CALLS': '0'}), \
                patch('main.CloudAnalyzer.from_environment') as factory:
            status, body = self.post({'messages': ['Топ заказов']})
        self.assertEqual(status, 429)
        self.assertEqual(body['notice'], 'daily_limit')
        self.assertIn('лимит', body['answer'])
        factory.assert_not_called()
        self.assertEqual(self.store.model_calls_today(), 0)


# ---------------------------------------------------------------------------
# H3 — the frozen test's precision
# ---------------------------------------------------------------------------
class FrozenPrecisionTests(unittest.TestCase):
    def test_precision_on_the_frozen_set_is_at_least_ninety_percent(self):
        items = fixtures.load('ranking_frozen_test.json')['items']
        labels = {item['uid']: int(item['label']) for item in items}
        visible = [item for item in items if not scoring.gate_of(item)[0]]
        relevant = sum(1 for item in items if labels[item['uid']] == 1)
        shown = sum(1 for item in visible if labels[item['uid']] == 1)
        self.assertGreaterEqual(shown / len(visible), 0.90,
                                [(item['title'], item['source']) for item in visible
                                 if labels[item['uid']] == 0])
        self.assertEqual(shown, relevant)

    def test_teacher_and_analyst_vacancies_are_other_roles(self):
        for title, source in (('Преподаватель 1С: Бухгалтерия', 'hh'),
                              ('Аналитик 1С:Бухгалтерия', 'hh')):
            lead = normalize_vacancy({'id': 'h3', 'title': title,
                                      'description': 'Вакансия компании: тест',
                                      'url': 'https://hh.ru/vacancy/1'}, source=source)
            self.assertEqual(scoring.gate_of(lead)[0], 'other_role', title)

    def test_analyst_developer_stays_a_developer(self):
        lead = normalize_vacancy({'id': 'h3-dev', 'title': 'Аналитик-разработчик 1С (только С-Пб!)',
                                  'description': 'Подработка / частичная занятость',
                                  'url': 'https://hh.ru/vacancy/2'}, source='hh')
        self.assertEqual(scoring.gate_of(lead)[0], '')


# ---------------------------------------------------------------------------
# H4 — «Успеть сейчас» is a priority layer
# ---------------------------------------------------------------------------
class UrgencyOrderTests(unittest.TestCase):
    def lead(self, identity, *, deadline=None, competition=None):
        moment = (datetime.now(UTC) + timedelta(hours=3)).isoformat(timespec='seconds') if deadline else ''
        payload = {'id': identity, 'title': 'Доработка 1С:Управление торговлей',
                   'description': 'Добавить печатную форму в 1С:Управление торговлей',
                   'url': f'https://fl.ru/projects/{identity}'}
        lead = normalize_vacancy(payload, source='fl')
        lead['deadline'] = moment
        lead['competition'] = competition
        return lead

    def test_urgent_lead_sorts_above_an_identical_one(self):
        calm = self.lead('calm')
        urgent = self.lead('urgent', deadline=True, competition=2)
        now = datetime.now(UTC)
        self.assertGreater(scoring.sort_key(urgent, now), scoring.sort_key(calm, now))
        self.assertIn('Успеть сейчас', scoring.evaluate(urgent, now)['explanation'])
        self.assertIsNone(scoring.evaluate(calm, now)['urgent'])

    def test_feed_order_puts_the_urgent_lead_first(self):
        store = Store(Path(tempfile.mkdtemp()) / 'urgency.sqlite3')
        calm_id, _ = store.upsert(self.lead('calm-2'))
        urgent_id, _ = store.upsert(self.lead('urgent-2', deadline=True, competition=2))
        feed = store.list(limit=10, route='feed')
        self.assertEqual(feed[0]['id'], urgent_id, [(row['id'], row['rank_explanation']) for row in feed])
        self.assertIn('Успеть сейчас', feed[0]['rank_explanation'])
        self.assertEqual(store.get(calm_id)['ranking']['score'] is not None, True)

    def test_stored_reasons_json_keeps_the_urgency_layer(self):
        """Форма реальной базы: `competition` NULL, число предложений — только в `reasons`.

        QA H4: `Store.rescore` передавал в правила сырую строку, где `reasons` — JSON-текст,
        поэтому слой «Успеть сейчас» не срабатывал ни у одного из 337 лидов прод-базы.
        """
        store = Store(Path(tempfile.mkdtemp()) / 'urgency-reasons.sqlite3')
        calm_id, _ = store.upsert(self.lead('calm-json'))
        urgent = self.lead('urgent-json', deadline=True)
        urgent['reasons'] = ['Конкуренция: 2 предложений']
        urgent_id, _ = store.upsert(urgent)
        with store.connect() as con:
            stored = con.execute('SELECT reasons, competition FROM leads WHERE id=?',
                                 (urgent_id,)).fetchone()
            self.assertIsInstance(stored['reasons'], str, 'в базе причины хранятся JSON-строкой')
            self.assertIsNone(stored['competition'])
            # Пересчёт по существующей базе: именно здесь дефект и жил.
            con.execute('UPDATE leads SET rank_urgent=0 WHERE id=?', (urgent_id,))
            Store.rescore(con)
            row = con.execute('SELECT rank_urgent, rank_explanation FROM leads WHERE id=?',
                              (urgent_id,)).fetchone()
        self.assertEqual(row['rank_urgent'], 1)
        self.assertIn('Успеть сейчас — до дедлайна', row['rank_explanation'])
        feed = store.list(limit=10, route='feed')
        self.assertEqual(feed[0]['id'], urgent_id,
                         [(item['id'], item['rank_explanation']) for item in feed])
        self.assertIn('Успеть сейчас', feed[0]['rank_explanation'])
        self.assertEqual(feed[0]['urgent']['competition'], 2)
        self.assertIsNone(store.get(calm_id)['urgent'])


# ---------------------------------------------------------------------------
# H5 — the reply uses what the lead already says
# ---------------------------------------------------------------------------
class ReplyConfigurationTests(unittest.TestCase):
    def test_known_configuration_is_not_asked_again(self):
        lead = normalize_vacancy({'id': 'reply-1', 'title': 'Доработка УТ 11',
                                  'description': 'Нужно добавить печатную форму в 1С:Управление торговлей 11',
                                  'url': 'https://fl.ru/projects/reply-1'}, source='fl')
        lead['config_names'] = ['УТ']
        asked = ' '.join(reply.questions(lead))
        self.assertNotIn('конфигурац', asked.casefold())
        text = reply.compose(lead)
        self.assertNotIn('конфигурац', text.casefold())

    def test_unknown_configuration_is_asked(self):
        lead = normalize_vacancy({'id': 'reply-2', 'title': 'Задача по 1С',
                                  'description': 'Нужна доработка отчёта в 1С. Конфигурацию в объявлении '
                                                 'не указали, поэтому уточню её отдельно вместе с версией.',
                                  'url': 'https://fl.ru/projects/reply-2'}, source='fl')
        asked = ' '.join(reply.questions(lead))
        self.assertIn('конфигурац', asked.casefold())


# ---------------------------------------------------------------------------
# D4 — the archive policy is per source
# ---------------------------------------------------------------------------
class ArchivePolicyTests(StoreCase):
    def lead(self, identity, source, days):
        published = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec='seconds')
        lead = normalize_vacancy({'id': identity, 'title': 'Доработка 1С:Бухгалтерия',
                                  'description': 'Добавить отчёт', 'url': f'https://{source}.ru/{identity}'},
                                 source=source)
        lead['published_at'] = published
        return lead

    def test_infostart_lives_longer_than_a_fast_feed(self):
        infostart_id, _ = self.store.upsert(self.lead('arch-1', 'infostart', 10))
        fl_id, _ = self.store.upsert(self.lead('arch-2', 'fl', 10))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('RADAR_ARCHIVE_AFTER_DAYS_INFOSTART', None)
            stale = {row['id'] for row in lifecycle.stale_candidates(self.store)}
            self.assertIn(fl_id, stale)
            self.assertNotIn(infostart_id, stale)
            report = lifecycle.archive_stale(self.store)
        self.assertEqual(report['archived'], 1)
        self.assertEqual(self.store.get(fl_id)['archive']['archived'], True)
        self.assertEqual(self.store.get(infostart_id)['archive']['archived'], False)

    def test_policy_change_returns_archived_infostart_leads(self):
        lead_id, _ = self.store.upsert(self.lead('arch-3', 'infostart', 10))
        with self.store.connect() as con:
            con.execute("UPDATE leads SET archived_at=CURRENT_TIMESTAMP,archive_reason='stale' WHERE id=?",
                        (lead_id,))
        self.assertTrue(self.store.get(lead_id)['archive']['archived'])
        report = lifecycle.restore_under_policy(self.store)
        self.assertEqual(report['restored'], 1)
        restored = self.store.get(lead_id)
        self.assertFalse(restored['archive']['archived'])
        self.assertEqual(restored['archive']['reason'], '')

    def test_old_lead_stays_archived_under_the_new_policy(self):
        lead_id, _ = self.store.upsert(self.lead('arch-4', 'infostart', 45))
        with self.store.connect() as con:
            con.execute("UPDATE leads SET archived_at=CURRENT_TIMESTAMP,archive_reason='stale' WHERE id=?",
                        (lead_id,))
        self.assertEqual(lifecycle.restore_under_policy(self.store)['restored'], 0)
        self.assertTrue(self.store.get(lead_id)['archive']['archived'])


# ---------------------------------------------------------------------------
# M1 / M3 — untyped leads and an unmeasured cost
# ---------------------------------------------------------------------------
class UntypedAndCostTests(StoreCase):
    def test_untyped_leads_are_reachable_and_counted(self):
        # A 1C publication with no work verb and no model verdict: it is in the feed, and
        # its type is genuinely unknown (the 27 rows QA could not find in any counter).
        self.store.upsert(normalize_vacancy({'id': 'untyped-1', 'title': '1С:Управление торговлей',
                                             'description': 'Есть база 1С:Управление торговлей 11, '
                                                            'подробности обсудим по телефону.',
                                             'url': 'https://fl.ru/projects/untyped-1'}, source='fl'))
        self.store.upsert(vacancy('typed-1'))
        untyped = self.store.list(limit=None, route='feed', task_type='untyped')
        self.assertEqual(len(untyped), 1, [row['title'] for row in self.store.list(limit=None, route='feed')])
        counts = self.store.feed_counts(route='feed')
        self.assertEqual(counts['untyped'], 1)
        self.assertEqual(set(counts['modes']), {'dev', 'cons'})

    def test_cost_without_a_measurement_is_none_not_zero(self):
        call = self.store.reserve_model_call('chat', model='test')
        self.store.finish_model_call(call, status='ok', result={'usage': {'prompt_tokens': 10,
                                                                         'completion_tokens': 5}})
        usage = self.store.model_usage()
        self.assertIsNone(usage['cost'])
        self.assertIsNone(usage['stages']['chat']['cost'])
        with patch.dict(os.environ, {'RADAR_COST_INPUT_PER_1K': '10', 'RADAR_COST_OUTPUT_PER_1K': '20'}):
            second = self.store.reserve_model_call('chat', model='test')
            self.store.finish_model_call(second, status='ok', result={'usage': {'prompt_tokens': 1000,
                                                                               'completion_tokens': 500}})
            measured = self.store.model_usage()
        self.assertEqual(measured['stages']['chat']['cost'], 20.0)


if __name__ == '__main__':
    unittest.main()
