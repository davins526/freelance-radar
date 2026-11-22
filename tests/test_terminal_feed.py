"""Терминальный режим ``python main.py --top``: та же лента, без браузера и без записи.

Проверяется обещание из инструкции: команда печатает id, скор, объяснение, ссылку и бюджет,
показывает причину пустой ленты, не меняет файл базы и объясняет старую схему вместо traceback.
"""
import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
from radar import terminal
from radar.core import normalize_vacancy
from radar.storage import Store

FINE = ('Доработка отчёта в 1С:Бухгалтерия 3.0',
        'Нужно доработать печатную форму счёта, конфигурация типовая БП 3.0, удалённо. '
        'Бюджет 40 000 руб.')
GATED = ('Ищу бухгалтера на проект — привести в порядок учёт в 1С',
         'Нужен бухгалтер на проект, учёт ведётся в 1С:Бухгалтерия. Работа с документами.')


def make_lead(title, description, external_id, **extra):
    payload = {'id': external_id, 'name': title, 'description': description,
               'alternate_url': f'https://fl.ru/projects/{external_id}.html', **extra}
    return normalize_vacancy(payload, source='fl')


class TerminalFeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'feed.sqlite3'
        self.store = Store(self.path)
        self.fine, _ = self.store.upsert(make_lead(*FINE, 'fine-1',
                                                   salary={'from': 40000, 'to': 40000, 'currency': 'RUB'}))
        self.gated, _ = self.store.upsert(make_lead(*GATED, 'gated-1'))

    def tearDown(self):
        self.temp.cleanup()

    def test_feed_prints_id_score_explanation_link_and_budget(self):
        text = '\n'.join(terminal.feed_lines(self.store, 5))
        self.assertIn(f"#{self.fine}", text)
        self.assertIn('/100', text)
        self.assertIn('Почему:', text)
        self.assertIn('https://fl.ru/projects/fine-1.html', text)
        self.assertIn('Бюджет 40 000 ₽', text)
        self.assertIn('1С:БП + доработка', text)

    def test_gated_lead_is_not_in_the_feed_but_is_in_the_audit(self):
        feed = '\n'.join(terminal.feed_lines(self.store, 5))
        self.assertNotIn(f"#{self.gated}  ", feed)
        audit = '\n'.join(terminal.audit_lines(self.store, 5))
        self.assertIn(f"#{self.gated}", audit)
        self.assertIn('Другая роль', audit)
        self.assertIn('по причинам:', audit)

    def test_empty_base_explains_what_to_do(self):
        empty = Store(Path(self.temp.name) / 'empty.sqlite3')
        text = '\n'.join(terminal.feed_lines(empty, 5))
        self.assertIn('Лента пуста', text)
        self.assertIn('База пуста', text)
        self.assertIn('--scan-sources-once', text)

    def test_only_gated_rows_say_where_they_are(self):
        store = Store(Path(self.temp.name) / 'gated.sqlite3')
        store.upsert(make_lead(*GATED, 'only-gated'))
        text = '\n'.join(terminal.feed_lines(store, 5))
        self.assertIn('Все записи отсеяны воротами отбора', text)
        self.assertIn('--audit', text)

    def test_demo_only_base_names_the_demo_rows(self):
        from radar import demo, quality
        store = Store(Path(self.temp.name) / 'demo.sqlite3')
        demo.seed(store)
        text = '\n'.join(terminal.feed_lines(store, 5))
        self.assertIn('только демо-записи (6)', text)
        self.assertIn('ДЕМО', text)
        # Демо-записи синтетические: они не должны портить живую метрику отбора.
        self.assertEqual(quality.live(store)['feed_missing_required_field'], 0)

    def test_limit_and_footer(self):
        self.store.upsert(make_lead('Правка печатной формы 1С:УТ 11', 'Доработка печатной формы, '
                                    'конфигурация УТ 11, удалённо.', 'fine-2'))
        lines = terminal.feed_lines(self.store, 1)
        self.assertEqual(sum(1 for line in lines if line.lstrip().startswith('1. #')), 1)
        self.assertIn('Показано 1 из 2', '\n'.join(lines))


class TerminalCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'cli.sqlite3'
        self.store = Store(self.path)
        self.lead, _ = self.store.upsert(make_lead(*FINE, 'cli-1'))

    def tearDown(self):
        self.temp.cleanup()

    def run_main(self, argv):
        out = io.StringIO()
        with patch.object(sys, 'argv', argv), patch.dict(os.environ, {'RADAR_DB_PATH': str(self.path)}), \
                contextlib.redirect_stdout(out):
            main.main()
        return out.getvalue()

    def test_cli_prints_the_feed_without_touching_the_file(self):
        before = self.path.stat().st_mtime_ns
        output = self.run_main(['main.py', '--top', '3'])
        self.assertIn(f'База данных: {self.path}', output)
        self.assertIn(f"#{self.lead}", output)
        self.assertIn('карточка: http://127.0.0.1:8765/?lead=', output)
        self.assertEqual(self.path.stat().st_mtime_ns, before, '--top не должен писать в базу')

    def test_cli_audit_switch(self):
        self.store.upsert(make_lead(*GATED, 'cli-gated'))
        output = self.run_main(['main.py', '--top', '3', '--audit'])
        self.assertIn('Аудит отбора', output)
        self.assertIn('Другая роль', output)

    def test_cli_rejects_out_of_range(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_main(['main.py', '--top', '101'])
        self.assertEqual(caught.exception.code, 2)

    def test_old_database_asks_for_migration_instead_of_traceback(self):
        old = Path(self.temp.name) / 'old.sqlite3'
        with contextlib.closing(sqlite3.connect(old)) as con, con:
            con.execute('CREATE TABLE leads (id INTEGER PRIMARY KEY, source TEXT, external_id TEXT, '
                        'title TEXT, employer TEXT, description TEXT, url TEXT, published_at TEXT, '
                        'salary_from INTEGER, salary_to INTEGER, currency TEXT, employment TEXT, '
                        'schedule TEXT, config_names TEXT, config_kind TEXT, project_type TEXT, '
                        'complexity TEXT, score INTEGER, reasons TEXT, risks TEXT, questions TEXT, '
                        'reply TEXT, demo INTEGER, favorite INTEGER, status TEXT, first_seen TEXT, '
                        'last_seen TEXT)')
        with patch.object(sys, 'argv', ['main.py', '--top', '3']), \
                patch.dict(os.environ, {'RADAR_DB_PATH': str(old)}), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as caught:
                main.main()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn('требует миграции', err.getvalue())


if __name__ == '__main__':
    unittest.main()
