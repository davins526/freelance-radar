"""Предупреждения, без которых рабочий сервис выглядит сломанным.

Два случая из эксплуатации: дневной лимит платных вызовов меньше потолка одного прогона
(после первых вызовов очередь встаёт с «лимит исчерпан»), и пустая база в рабочем режиме.
Оба обязаны быть видны в GET /api/v1/runtime → warnings, а не только в журнале.
"""
import os
import unittest
from unittest.mock import patch

import main
from radar.storage import Store
from pathlib import Path
import tempfile


class WarningTests(unittest.TestCase):
    def warnings(self, **env):
        base = {'RADAR_MVP_ENABLED': '1', 'RADAR_POLL_SOURCES': 'infostart',
                'RADAR_CLOUD_SOURCES': 'infostart', 'RADAR_DAILY_MODEL_CALLS': '30',
                'RADAR_SCHEDULE_JEV_CAP': '20', 'RADAR_SCHEDULE_DEEP_CAP': '10'}
        with patch.dict(os.environ, {**base, **env}, clear=False):
            return main.runtime_warnings(None)

    def test_daily_cap_below_one_run_is_reported(self):
        items = self.warnings(RADAR_DAILY_MODEL_CALLS='5')
        self.assertTrue(any('RADAR_DAILY_MODEL_CALLS=5' in item and '30' in item for item in items), items)

    def test_sufficient_daily_cap_is_silent(self):
        self.assertFalse([item for item in self.warnings(RADAR_DAILY_MODEL_CALLS='30')
                          if 'RADAR_DAILY_MODEL_CALLS' in item])

    def test_empty_poll_sources_is_reported(self):
        items = self.warnings(RADAR_POLL_SOURCES='')
        self.assertTrue(any('RADAR_POLL_SOURCES пуст' in item for item in items), items)

    def test_empty_base_is_reported_in_working_mode(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_POLL_SOURCES': 'infostart',
                                        'RADAR_CLOUD_SOURCES': 'infostart',
                                        'RADAR_DAILY_MODEL_CALLS': '30'}, clear=False):
            store = Store(Path(tmp) / 'empty.sqlite3')
            self.assertTrue(any('База пуста' in item for item in main.runtime_warnings(store)))


if __name__ == '__main__':
    unittest.main()
