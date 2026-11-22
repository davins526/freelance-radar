"""Зависший прогон не должен останавливать утренний сбор до перезапуска приложения.

Строка `schedule_runs` со статусом `running` — единственный признак «цикл идёт». Если поток
умер или сбор не вернулся, статус остаётся навсегда, и планировщик отвечает `already_running`
при каждом тике. Тест закрепляет восстановление по порогу `RADAR_SCHEDULE_STALE_MINUTES`
на каждом тике, а не только при старте.
"""
import os
import tempfile
import unittest
from datetime import time, timezone
from pathlib import Path
from unittest.mock import patch

from radar.schedule import Scheduler, ScheduleConfig
from radar.storage import Store

CONFIG = ScheduleConfig(enabled=True, interval_minutes=1440, start=time(0, 0), end=time(23, 59),
                        tz=timezone.utc, tz_name='UTC', jev_cap=0, deep_cap=0,
                        max_seconds=30, limit=5)
DISABLED = ScheduleConfig(enabled=False, interval_minutes=1440, start=time(0, 0), end=time(23, 59),
                          tz=timezone.utc, tz_name='UTC', jev_cap=0, deep_cap=0,
                          max_seconds=30, limit=5)


class StaleRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'sched.sqlite3')
        self.calls = []
        self.scheduler = Scheduler(self.store,
                                   scan=lambda *_a, **_k: self.calls.append('scan') or {},
                                   process=lambda *_a, **_k: {},
                                   config_factory=lambda: CONFIG)

    def tearDown(self):
        self.temp.cleanup()

    def age_running_row(self, minutes):
        with self.store.connect() as con:
            con.execute("UPDATE schedule_runs SET started_at=datetime('now', ?) WHERE status='running'",
                        (f'-{minutes} minutes',))

    def statuses(self):
        with self.store.connect() as con:
            return [row[0] for row in con.execute('SELECT status FROM schedule_runs ORDER BY id')]

    def test_stale_running_row_is_released_on_tick(self):
        self.scheduler.trigger('schedule')
        self.age_running_row(45)
        with patch.dict(os.environ, {'RADAR_SCHEDULE_STALE_MINUTES': '30'}):
            result = self.scheduler.tick()
        self.assertEqual(result.get('recovered'), 1)
        self.assertIn('interrupted', self.statuses())
        self.assertEqual(result['reason'], 'not_due')

    def test_fresh_running_row_still_blocks(self):
        self.scheduler.trigger('schedule')
        with patch.dict(os.environ, {'RADAR_SCHEDULE_STALE_MINUTES': '30'}):
            result = self.scheduler.tick()
        self.assertEqual(result['reason'], 'already_running')
        self.assertEqual(self.statuses(), ['running'])
        self.assertEqual(self.calls, [])

    def test_disabled_scheduler_does_not_touch_rows(self):
        self.scheduler.config_factory = lambda: DISABLED
        self.scheduler.trigger('schedule')
        self.age_running_row(45)
        result = self.scheduler.tick()
        self.assertEqual(result['reason'], 'disabled')
        self.assertEqual(self.statuses(), ['running'])


if __name__ == '__main__':
    unittest.main()
