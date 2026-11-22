"""Offline-тесты сравнения ранжирования: таблица A/B/C/D, детерминизм, изоляция, frozen.

Тест закрепляет четыре вещи, каждая из которых ломает сравнение незаметно:

* таблица метрик A/B/C/D на train (golden60) и frozen test (40) строится из фикстур
  и печатается в вывод теста — это и есть быстрый воспроизводимый отчёт;
* два последовательных прогона ранжирования дают один и тот же порядок uid, включая
  tie-break (score ↓, id ↑, uid ↑), и порядок не зависит от порядка входа;
* оценочные модули не ходят в сеть и не открывают БД: во время прогона запрещены
  ``socket``/``urllib``/``requests``/``httpx``/``sqlite3``, а все открытые файлы —
  только фикстуры из ``tests/fixtures``;
* frozen test цел: ровно 40 уникальных записей (10 релевантных + 30 негативных),
  ноль пересечений с golden60, манифест ``ranking_frozen_test_ids.json`` и
  ``frozen_test_ids.txt`` совпадают с фикстурой.

Ни один тест не требует ключей, сети или платных вызовов: всё считается локально
на двух JSON-фикстурах. Запуск: ``python -m unittest tests.test_offline_ranking_report -v``
(или ``python -m pytest tests/test_offline_ranking_report.py -s``, если pytest есть).
"""
from __future__ import annotations

import ast
import contextlib
import json
import socket
import sqlite3
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from radar import eval_ranking as harness
from radar import scorers

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / 'tests' / 'fixtures'
GOLDEN = FIXTURES / 'ranking_golden.json'
FROZEN = FIXTURES / 'ranking_frozen_test.json'
FROZEN_IDS = FIXTURES / 'ranking_frozen_test_ids.json'
FROZEN_IDS_TXT = FIXTURES / 'frozen_test_ids.txt'

APPROACHES = scorers.names()
METRICS = ('precision@10', 'precision@20', 'ndcg@10', 'recall@20', 'junk@10')

#: Зафиксированные числа: наборы заморожены, поэтому сдвиг здесь — регрессия,
#: а не повод обновить ожидание. Формат — как в таблице (три знака).
#: B/C: QA H3 закрыла две вакансии hh («Аналитик 1С:Бухгалтерия», «Преподаватель 1С»),
#: которые проходили ворота; фикстура не менялась, изменились правила ворот — поэтому
#: precision@10 и junk@10 у подходов, использующих scoring.gate_of, стали 1.000 / 0.000.
FROZEN_EXPECTED = {
    'A': ('0.000', '0.000', '0.000', '0.000', '1.000'),
    'B': ('1.000', '0.500', '1.000', '1.000', '0.000'),
    'C': ('1.000', '0.500', '1.000', '1.000', '0.000'),
    'D': ('0.800', '0.500', '0.858', '1.000', '0.200'),
}
TRAIN_EXPECTED = {
    'A': ('0.400', '0.600', '0.494', '0.353', '0.500'),
    'B': ('1.000', '1.000', '1.000', '0.588', '0.000'),
    'C': ('1.000', '1.000', '1.000', '0.588', '0.000'),
    'D': ('1.000', '0.900', '1.000', '0.529', '0.000'),
}

_CACHE: dict = {}


def load_sets():
    """Обе размеченные фикстуры, загруженные один раз на модуль."""
    if 'sets' not in _CACHE:
        _CACHE['sets'] = {'train': harness.load_train(), 'test': harness.load_test()}
    return _CACHE['sets']


def build_tables(force=False):
    """Прогон A/B/C/D на обоих наборах: порядки, строки метрик и две таблицы.

    Кэш на модуль: подбор весов C стоит ~5 с, а таблица нужна нескольким тестам.
    ``force=True`` пересобирает всё заново — так проверяется детерминизм и то, что
    прогон не ходит в сеть/БД.
    """
    if force or 'tables' not in _CACHE:
        tables = {}
        for section, fixture in load_sets().items():
            gold = harness.gold_of(fixture['items'])
            now = fixture.get('now')
            orders = {name: scorers.order_leads(fixture['items'], name, now=now)
                      for name in APPROACHES}
            rows = [harness.evaluate(name, orders[name], gold) for name in APPROACHES]
            tables[section] = {
                'fixture': fixture,
                'gold': gold,
                'orders': orders,
                'rows': rows,
                'by_name': {row['approach']: row for row in rows},
                'table': harness.format_table(rows, fmt='text'),
                'markdown': harness.format_table(rows, fmt='markdown'),
            }
        _CACHE['tables'] = tables
    return _CACHE['tables']


def cells(row):
    """Значения пяти метрик строки в том виде, в каком их печатает таблица."""
    return tuple(f'{row[key]:.3f}' for key in METRICS)


def raw(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _banned_call(what):
    def call(*args, **kwargs):
        raise AssertionError(f'{what} вызван в offline-тесте: сеть и БД запрещены')
    return call


class _BannedModule:
    """Заглушка ``requests``/``httpx``: любое обращение к атрибуту — провал теста."""

    def __init__(self, name):
        self.name = name

    def __getattr__(self, item):
        raise AssertionError(f'{self.name}.{item}: сеть запрещена в offline-тесте')


# ---------------------------------------------------------------------------
# 1. Таблица метрик A/B/C/D на train и frozen test
# ---------------------------------------------------------------------------
class MetricsTableTests(unittest.TestCase):
    def test_prints_the_ab_cd_table_for_both_sets(self):
        """Таблица печатается в stdout теста — это и есть быстрый отчёт."""
        tables = build_tables()
        for section, title in (
                ('train', 'TRAIN: ranking_golden.json (golden60)'),
                ('test', 'FROZEN TEST: ranking_frozen_test.json (40 лидов)')):
            print(f'\n=== {title} ===')
            print(tables[section]['table'], flush=True)

        for section in ('train', 'test'):
            rows = tables[section]['rows']
            self.assertEqual([row['approach'] for row in rows], list(APPROACHES))
            self.assertEqual(len(rows), 4, section)

    def test_table_columns_are_the_five_required_metrics(self):
        tables = build_tables()
        header = tables['test']['table'].splitlines()[0]
        for title in ('precision@10', 'precision@20', 'NDCG@10', 'recall@20',
                      'мусор в топ-10'):
            self.assertIn(title, header)
        for row in tables['test']['rows']:
            self.assertEqual(cells(row), FROZEN_EXPECTED[row['approach']],
                             f"строка {row['approach']}")

    def test_markdown_table_carries_exact_row_values(self):
        tables = build_tables()
        for section in ('train', 'test'):
            markdown = tables[section]['markdown']
            for row in tables[section]['rows']:
                line = '| ' + ' | '.join((row['approach'],) + cells(row)) + ' |'
                self.assertIn(line, markdown, f'{section}/{row["approach"]}')

    def test_train_and_frozen_numbers_are_pinned(self):
        tables = build_tables()
        for section, expected in (('train', TRAIN_EXPECTED), ('test', FROZEN_EXPECTED)):
            for name in APPROACHES:
                self.assertEqual(cells(tables[section]['by_name'][name]),
                                 expected[name], f'{section}/{name}')

    def test_sets_are_the_expected_size_and_not_swapped(self):
        sets = load_sets()
        self.assertEqual(len(sets['train']['items']), 60)
        self.assertEqual(harness.gold_of(sets['train']['items']).relevant, 34)
        self.assertEqual(len(sets['test']['items']), 40)
        self.assertEqual(harness.gold_of(sets['test']['items']).relevant, 10)
        self.assertEqual(Path(sets['train']['path']).name, 'ranking_golden.json')
        self.assertEqual(Path(sets['test']['path']).name, 'ranking_frozen_test.json')
        self.assertNotEqual(sets['train']['path'], sets['test']['path'])

    def test_gates_run_before_ordering(self):
        orders = build_tables()['test']['orders']
        # A — score-only baseline без ворот; B — все ворота; D — только структурные.
        self.assertEqual(len(orders['A']), 40)
        self.assertEqual(len(orders['B']), 10)
        self.assertEqual(len(orders['D']), 14)

    def test_b_wins_the_frozen_top_and_c_repeats_b(self):
        rows = build_tables()['test']['by_name']
        self.assertGreater(rows['B']['precision@10'], rows['D']['precision@10'])
        self.assertGreater(rows['D']['precision@10'], rows['A']['precision@10'])
        self.assertLess(rows['B']['junk@10'], rows['D']['junk@10'])
        self.assertEqual(rows['C']['precision@10'], rows['B']['precision@10'])
        self.assertEqual(rows['C']['recall@20'], rows['B']['recall@20'])
        self.assertEqual(build_tables()['test']['orders']['C'],
                         build_tables()['test']['orders']['B'])


# ---------------------------------------------------------------------------
# 2. Детерминизм: два прогона — один порядок, включая tie-break
# ---------------------------------------------------------------------------
class DeterminismTests(unittest.TestCase):
    def test_two_consecutive_runs_give_the_same_uid_order(self):
        cached = build_tables()
        for section, fixture in load_sets().items():
            for name in APPROACHES:
                with self.subTest(section=section, approach=name):
                    now = fixture.get('now')
                    first = scorers.order_leads(fixture['items'], name, now=now)
                    second = scorers.order_leads(fixture['items'], name, now=now)
                    self.assertEqual(first, second)
                    self.assertEqual(first, cached[section]['orders'][name])
                    self.assertEqual(len(first), len(set(first)),
                                     'в порядке не должно быть дублей uid')

    def test_order_does_not_depend_on_input_order(self):
        for section, fixture in load_sets().items():
            reversed_items = list(reversed(fixture['items']))
            for name in APPROACHES:
                with self.subTest(section=section, approach=name):
                    now = fixture.get('now')
                    self.assertEqual(
                        scorers.order_leads(fixture['items'], name, now=now),
                        scorers.order_leads(reversed_items, name, now=now))

    def test_table_text_is_identical_between_runs(self):
        first = build_tables()['test']
        fixture = load_sets()['test']
        gold = harness.gold_of(fixture['items'])
        orders = {name: scorers.order_leads(fixture['items'], name, now=fixture.get('now'))
                  for name in APPROACHES}
        rows = [harness.evaluate(name, orders[name], gold) for name in APPROACHES]
        self.assertEqual(harness.format_table(rows, fmt='text'), first['table'])
        self.assertEqual(harness.format_table(rows, fmt='markdown'), first['markdown'])

    def test_tie_break_is_score_then_id_then_uid(self):
        # Равные score — по возрастанию id.
        rows = [('uid-c', 50.0, 3), ('uid-a', 50.0, 1), ('uid-b', 50.0, 2)]
        self.assertEqual(harness.rank_by_score(rows), ['uid-a', 'uid-b', 'uid-c'])
        # Равные score и id — по uid.
        rows = [('uid-z', 50.0, 7), ('uid-y', 50.0, 7)]
        self.assertEqual(harness.rank_by_score(rows), ['uid-y', 'uid-z'])
        # Лид без id идёт после любого реального id при равном score.
        rows = [('no-id', 50.0, None), ('has-id', 50.0, 5)]
        self.assertEqual(harness.rank_by_score(rows), ['has-id', 'no-id'])
        # score главнее id.
        rows = [('low', 10.0, 1), ('high', 90.0, 2)]
        self.assertEqual(harness.rank_by_score(rows), ['high', 'low'])


# ---------------------------------------------------------------------------
# 3. Изоляция: ни сети, ни прод-БД
# ---------------------------------------------------------------------------
EVAL_MODULES = ('radar/eval_ranking.py', 'radar/scorers.py',
                'tools/ranking_comparison_report.py')
FORBIDDEN_IMPORTS = {
    'requests', 'httpx', 'urllib', 'urllib3', 'aiohttp', 'socket', 'http',
    'ftplib', 'sqlite3', 'psycopg2', 'pymysql', 'sqlalchemy',
}


def imports_of(path):
    """Top-level имена, которые модуль импортирует (относительные — пропускаются)."""
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split('.')[0])
    return names


class IsolationTests(unittest.TestCase):
    @contextlib.contextmanager
    def network_banned(self):
        with mock.patch.object(socket, 'socket', _banned_call('socket.socket')), \
                mock.patch.object(socket, 'create_connection',
                                  _banned_call('socket.create_connection')), \
                mock.patch.object(socket, 'getaddrinfo',
                                  _banned_call('socket.getaddrinfo')), \
                mock.patch.object(urllib.request, 'urlopen',
                                  _banned_call('urllib.request.urlopen')), \
                mock.patch.dict(sys.modules, {'requests': _BannedModule('requests'),
                                              'httpx': _BannedModule('httpx')}):
            yield

    def test_full_build_makes_no_network_calls_and_opens_no_database(self):
        opened = []
        real_open = Path.open

        def recording_open(path_self, *args, **kwargs):
            opened.append(str(path_self))
            return real_open(path_self, *args, **kwargs)

        _CACHE.pop('sets', None)  # фикстуры перечитываются уже под запретом
        with self.network_banned(), \
                mock.patch.object(sqlite3, 'connect',
                                  _banned_call('sqlite3.connect')), \
                mock.patch.object(Path, 'open', recording_open):
            tables = build_tables(force=True)

        self.assertEqual([row['approach'] for row in tables['test']['rows']],
                         list(APPROACHES))
        # Прогон под запретом дал ту же таблицу, что и обычный.
        self.assertEqual(tables['test']['markdown'], build_tables()['test']['markdown'])

        names = [Path(path).name for path in opened]
        self.assertIn('ranking_golden.json', names)
        self.assertIn('ranking_frozen_test.json', names)
        for path in opened:
            opened_path = Path(path).resolve()
            self.assertNotIn(opened_path.suffix.lower(),
                             ('.sqlite', '.sqlite3', '.db'), path)
            try:
                relative = opened_path.relative_to(REPO)
            except ValueError:
                relative = opened_path
            self.assertNotIn('data', relative.parts, path)

    def test_weight_fit_opens_only_the_train_fixture(self):
        """C подбирается на golden60 и не имеет права даже открыть frozen test."""
        opened = []
        real_open = Path.open

        def recording_open(path_self, *args, **kwargs):
            opened.append(str(path_self))
            return real_open(path_self, *args, **kwargs)

        scorers.clear_cache()
        with mock.patch.object(Path, 'open', recording_open):
            weights = scorers.c_weights()

        names = [Path(path).name for path in opened]
        self.assertIn('ranking_golden.json', names)
        self.assertNotIn('ranking_frozen_test.json', names)
        self.assertEqual(weights, scorers.HAND_WEIGHTS)

    def test_evaluation_modules_import_no_network_or_database(self):
        for relative in EVAL_MODULES:
            with self.subTest(module=relative):
                names = imports_of(REPO / relative)
                self.assertEqual(names & FORBIDDEN_IMPORTS, set(), relative)

    def test_metric_harness_imports_only_stdlib(self):
        allowed = {'__future__', 'argparse', 'json', 'math', 'sys', 'pathlib'}
        self.assertEqual(imports_of(REPO / 'radar/eval_ranking.py') - allowed, set())


# ---------------------------------------------------------------------------
# 4. Целостность frozen test-набора
# ---------------------------------------------------------------------------
class FrozenSetIntegrityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.frozen = raw(FROZEN)
        cls.golden = raw(GOLDEN)
        cls.manifest = raw(FROZEN_IDS)
        cls.frozen_uids = [item['uid'] for item in cls.frozen['items']]
        cls.golden_uids = [item['uid'] for item in cls.golden['items']]

    def test_exactly_40_unique_records(self):
        self.assertEqual(len(self.frozen['items']), 40)
        self.assertEqual(len(self.frozen_uids), 40)
        self.assertEqual(len(set(self.frozen_uids)), 40)
        self.assertEqual(self.frozen['status'], 'frozen')
        self.assertEqual(self.frozen['freeze_marker'], 'TUNE ON THIS SET IS FORBIDDEN')
        self.assertEqual(self.frozen['frozen_at'], '2026-11-22')
        self.assertEqual(self.frozen['train_fixture'], 'ranking_golden.json')

    def test_labels_are_ten_relevant_and_thirty_negative(self):
        labels = [int(item['label']) for item in self.frozen['items']]
        self.assertEqual(set(labels), {0, 1})
        self.assertEqual(labels.count(1), 10)
        self.assertEqual(labels.count(0), 30)

    def test_no_intersection_with_golden60(self):
        self.assertEqual(len(self.golden_uids), 60)
        self.assertEqual(len(set(self.golden_uids)), 60)
        overlap = set(self.frozen_uids) & set(self.golden_uids)
        self.assertEqual(overlap, set())

    def test_ids_manifest_matches_the_fixture_exactly(self):
        manifest_uids = [item['uid'] for item in self.manifest['items']]
        self.assertEqual(self.manifest['count'], 40)
        self.assertEqual(self.manifest['relevant'], 10)
        self.assertEqual(manifest_uids, self.frozen_uids)

    def test_ids_txt_matches_the_fixture_exactly(self):
        lines = FROZEN_IDS_TXT.read_text(encoding='utf-8').split()
        self.assertEqual(len(lines), 40)
        self.assertEqual(len(set(lines)), 40)
        self.assertEqual(lines, self.frozen_uids)


if __name__ == '__main__':
    unittest.main()
