import json
import os
import tempfile
import unittest
from datetime import datetime, time, timezone
from pathlib import Path
from unittest.mock import patch

from radar.schedule import ScheduleConfig, Scheduler
from radar.storage import Store


def config(**overrides):
    values = dict(enabled=True, interval_minutes=60, start=time(8, 0), end=time(23, 0),
                  tz=timezone.utc, tz_name='UTC', jev_cap=5, deep_cap=3,
                  max_seconds=30, limit=10)
    values.update(overrides)
    return ScheduleConfig(**values)


class ScheduleWindowTests(unittest.TestCase):
    def test_day_window_and_night(self):
        rule = config()
        self.assertTrue(rule.in_window(datetime(2026, 11, 21, 8, 0, tzinfo=timezone.utc)))
        self.assertTrue(rule.in_window(datetime(2026, 11, 21, 22, 59, tzinfo=timezone.utc)))
        self.assertFalse(rule.in_window(datetime(2026, 11, 21, 23, 0, tzinfo=timezone.utc)))
        self.assertFalse(rule.in_window(datetime(2026, 11, 21, 3, 30, tzinfo=timezone.utc)))

    def test_overnight_window_wraps(self):
        rule = config(start=time(22, 0), end=time(6, 0))
        self.assertTrue(rule.in_window(datetime(2026, 11, 21, 23, 30, tzinfo=timezone.utc)))
        self.assertTrue(rule.in_window(datetime(2026, 11, 21, 5, 59, tzinfo=timezone.utc)))
        self.assertFalse(rule.in_window(datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)))

    def test_equal_bounds_mean_round_the_clock(self):
        rule = config(start=time(0, 0), end=time(0, 0))
        self.assertTrue(rule.in_window(datetime(2026, 11, 21, 3, 0, tzinfo=timezone.utc)))

    def test_due_respects_interval_and_night(self):
        rule = config()
        last = datetime(2026, 11, 21, 9, 0, tzinfo=timezone.utc)
        self.assertTrue(rule.due(last, datetime(2026, 11, 21, 10, 0, tzinfo=timezone.utc)))
        self.assertFalse(rule.due(last, datetime(2026, 11, 21, 9, 30, tzinfo=timezone.utc)))
        self.assertFalse(rule.due(last, datetime(2026, 11, 21, 23, 30, tzinfo=timezone.utc)))
        self.assertFalse(config(enabled=False).due(None))

    def test_next_run_moves_to_window_start_at_night(self):
        rule = config()
        nxt = rule.next_run(datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc),
                            datetime(2026, 11, 21, 23, 30, tzinfo=timezone.utc))
        self.assertEqual((nxt.hour, nxt.minute), (8, 0))
        self.assertEqual(nxt.day, 22)
        self.assertIsNone(config(enabled=False).next_run(None))


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'schedule.sqlite3')
        self.env = patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_SCHEDULE_ENABLED': '1',
                                           'RADAR_POLL_SOURCES': 'openradar,freelancehunt'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def scheduler(self, *, scan=None, process=None, rule=None):
        scan = scan or (lambda store, data: {'items': [{'source': s, 'scanned': 1, 'added': 1}
                                                       for s in data['sources']]})
        process = process or (lambda store, jev, deep, seconds: {'stop': 'queue_empty',
                                                                 'jev_calls': 0, 'deep_calls': 0})
        return Scheduler(self.store, scan, process, config_factory=lambda: rule or config())

    def test_single_flight_trigger(self):
        first = self.scheduler()
        second = self.scheduler()
        created = first.trigger('manual')
        self.assertTrue(created['created'])
        blocked = second.trigger('schedule')
        self.assertFalse(blocked['created'])
        self.assertEqual(blocked['reason'], 'already_running')
        self.assertEqual(blocked['id'], created['id'])
        with self.store.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM schedule_runs WHERE status='running'").fetchone()[0], 1)

    def test_run_writes_summary_and_allows_next_run(self):
        scheduler = self.scheduler()
        created = scheduler.trigger('manual')
        summary = scheduler._execute(created['id'])
        self.assertEqual(summary['stop'], 'queue_empty')
        status = scheduler.status()
        self.assertFalse(status['running'])
        self.assertEqual(status['last_run']['status'], 'finished')
        self.assertEqual([item['source'] for item in status['last_run']['summary']['sources']],
                         ['openradar', 'freelancehunt'])
        self.assertTrue(scheduler.trigger('manual')['created'])

    def test_source_error_is_recorded_without_failing_the_run(self):
        def scan(store, data):
            return {'items': [{'source': 'openradar', 'error': 'TimeoutError'},
                              {'source': 'freelancehunt', 'scanned': 3, 'added': 2}]}
        scheduler = self.scheduler(scan=scan)
        created = scheduler.trigger('schedule')
        summary = scheduler._execute(created['id'])
        self.assertEqual(summary['errors'], ['openradar'])
        self.assertEqual(summary['stop'], 'queue_empty')
        self.assertEqual(scheduler.status()['last_run']['status'], 'finished')

    def test_exception_marks_run_failed_and_releases_lock(self):
        def broken(store, jev, deep, seconds):
            raise RuntimeError('boom')
        scheduler = self.scheduler(process=broken)
        created = scheduler.trigger('manual')
        summary = scheduler._execute(created['id'])
        self.assertEqual(summary['stop'], 'exception')
        status = scheduler.status()
        self.assertFalse(status['running'])
        self.assertEqual(status['last_run']['status'], 'failed')
        self.assertTrue(scheduler.trigger('manual')['created'])

    def test_stale_running_run_is_recovered_after_restart(self):
        scheduler = self.scheduler()
        created = scheduler.trigger('manual')
        with self.store.connect() as con:
            con.execute("UPDATE schedule_runs SET started_at=datetime('now','-3 hours') WHERE id=?", (created['id'],))
        reopened = self.scheduler()
        self.assertEqual(reopened.recover(), 1)
        status = reopened.status()
        self.assertFalse(status['running'])
        self.assertEqual(status['last_run']['status'], 'interrupted')
        self.assertTrue(reopened.trigger('manual')['created'])

    def test_tick_starts_when_due_and_then_skips_until_interval(self):
        scheduler = self.scheduler(rule=config(start=time(0, 0), end=time(0, 0)))
        self.assertEqual(scheduler.tick()['reason'], 'started')
        deadline = __import__('time').monotonic() + 5
        while scheduler.status()['running'] and __import__('time').monotonic() < deadline:
            __import__('time').sleep(.05)
        self.assertFalse(scheduler.status()['running'])
        self.assertEqual(scheduler.tick()['reason'], 'not_due')

    def test_disabled_scheduler_does_nothing(self):
        scheduler = self.scheduler(rule=config(enabled=False))
        self.assertEqual(scheduler.tick()['reason'], 'disabled')
        self.assertIsNone(scheduler.status()['next_run'])
        self.assertFalse(scheduler.status()['enabled'])


class ProcessQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'queue.sqlite3')

    def test_queue_is_drained_without_duplicate_jobs_and_respects_caps(self):
        from radar import background
        from radar.core import normalize_vacancy

        with patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'manual',
                                     'RADAR_JEV_ENABLED': '0', 'RADAR_DAILY_MODEL_CALLS': '50'}):
            for index in range(3):
                self.store.upsert(normalize_vacancy({'id': str(index), 'name': f'Отчёт 1С {index}',
                                                     'description': 'Новый отчёт'}, source='manual'),
                                  auto_pipeline=True)
            before = len(self.store.jobs(100))
            result = background.process_queue(self.store, jev_cap=0, deep_cap=0, max_seconds=5)
        self.assertEqual(result['stop'], 'caps_reached')
        self.assertEqual(len(self.store.jobs(100)), before)
        self.assertEqual(len(self.store.jobs(100)), 3)
        self.assertEqual({job['stage'] for job in self.store.jobs(100)}, {'qualify'})

    def test_empty_queue_is_reported(self):
        from radar import background
        self.assertEqual(background.process_queue(self.store, jev_cap=5, deep_cap=5, max_seconds=2)['stop'],
                         'queue_empty')

    def test_new_candidates_are_processed_before_deep_review(self):
        from radar import background
        calls = []

        def fake(store, **kwargs):
            calls.append(kwargs.get('stages'))
            return None if len(calls) > 3 else {'stage': kwargs['stages'][0], 'status': 'completed'}

        with patch('radar.pipeline.process_one', side_effect=fake):
            background.process_queue(self.store, jev_cap=2, deep_cap=2, max_seconds=5)
        self.assertEqual(calls[0], ('qualify',))
        self.assertIn(('deep',), calls)