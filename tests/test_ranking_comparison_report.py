"""Отчёт A/B/C/D: обе таблицы, прослеживаемый выбор, честная значимость.

Тест держит то, что обещает задача и что нельзя проверить глазами:

* отчёт строится из фикстур и только из них — обе таблицы на месте, train и frozen
  test не смешаны, число строк и релевантных лидов совпадает с фикстурами;
* числа в markdown совпадают с числами в JSON (отчёт не переписывается руками);
* выбор выводится из чисел: правило — лучший precision@10 при recall@20 не ниже
  baseline A, и на текущих данных это B, а не C и не D;
* C не выбран → веса C никуда не записываются, но подобранный набор виден в отчёте
  и совпадает с ручными (C ≡ B);
* значимость считается точно: интервал Уилсона и парный тест Мак-Немара не зависят
  от случайности, повторный прогон даёт те же числа;
* отчёт не пишет ничего, кроме двух файлов в ``reports/``, и не трогает окружение.
"""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from radar import eval_ranking as harness
from radar import scorers
from tools import ranking_comparison_report as report

_BUILD = {}


def built():
    """Один полный прогон отчёта на модуль: подбор весов C стоит несколько секунд."""
    if 'payload' not in _BUILD:
        _BUILD['payload'] = report.build()
        _BUILD['markdown'] = report.render_markdown(_BUILD['payload'])
    return _BUILD['payload'], _BUILD['markdown']


class TableTests(unittest.TestCase):
    def test_both_tables_are_in_the_report(self):
        payload, markdown = built()
        self.assertIn('Таблица 1. TRAIN', markdown)
        self.assertIn('Таблица 2. FROZEN TEST', markdown)
        self.assertEqual(payload['train']['items'], 60)
        self.assertEqual(payload['test']['items'], 40)

    def test_every_approach_is_in_both_tables(self):
        payload, _ = built()
        for section in ('train', 'test'):
            names = [row['approach'] for row in payload[section]['rows']]
            for name in ('A', 'B', 'C', 'D'):
                self.assertIn(name, names)
            self.assertIn(report.BASELINE_ORDER_ROW, names)

    def test_columns_are_the_five_required_metrics(self):
        payload, markdown = built()
        self.assertEqual(markdown.count(report.header_row()), 2)
        self.assertIn('мусор в топ-10', report.header_row())
        for row in payload['test']['rows']:
            for key in report.COLUMNS[1:]:
                self.assertIsInstance(row[key], float, key)

    def test_relevant_counts_match_the_fixtures(self):
        payload, _ = built()
        self.assertEqual(payload['train']['relevant'],
                         sum(1 for item in harness.load_train()['items'] if item['label'] == 1))
        self.assertEqual(payload['test']['relevant'],
                         sum(1 for item in harness.load_test()['items'] if item['label'] == 1))

    def test_markdown_carries_the_numbers_of_the_json(self):
        payload, markdown = built()
        for row in payload['test']['rows']:
            cells = '| ' + ' | '.join(f'{row[key]:.3f}' for key in report.COLUMNS[1:]) + ' |'
            self.assertIn(cells, markdown, row['approach'])

    def test_train_and_test_are_labelled_separately(self):
        payload, markdown = built()
        self.assertEqual(payload['test']['marker'], 'TUNE ON THIS SET IS FORBIDDEN')
        self.assertIn('TUNE ON THIS SET IS FORBIDDEN', markdown)
        self.assertNotEqual(payload['train']['fixture'], payload['test']['fixture'])


class DecisionTests(unittest.TestCase):
    def test_decision_follows_the_stated_rule(self):
        payload, _ = built()
        verdict = payload['decision']
        rows = {row['approach']: row for row in payload['test']['rows']}
        eligible = [row for row in payload['test']['rows']
                    if row['approach'] in scorers.names()
                    and row['recall@20'] >= verdict['baseline_recall@20']]
        best = max(row['precision@10'] for row in eligible)
        self.assertEqual(verdict['best_precision@10'], best)
        self.assertGreaterEqual(rows[verdict['chosen']]['recall@20'],
                                verdict['baseline_recall@20'])

    def test_b_is_chosen_and_the_numbers_say_why(self):
        payload, markdown = built()
        rows = {row['approach']: row for row in payload['test']['rows']}
        self.assertEqual(payload['decision']['chosen'], 'B')
        self.assertEqual(rows['C']['precision@10'], rows['B']['precision@10'])
        self.assertLess(rows['D']['precision@10'], rows['B']['precision@10'])
        self.assertIn('Выбран: B', markdown)

    def test_baseline_row_is_the_legacy_feed_order(self):
        payload, _ = built()
        rows = {row['approach']: row for row in payload['test']['rows']}
        self.assertEqual(payload['decision']['baseline_row'], report.BASELINE_ORDER_ROW)
        self.assertEqual(payload['decision']['baseline_recall@20'],
                         rows[report.BASELINE_ORDER_ROW]['recall@20'])
        # score-only A is weaker than its own feed order: both rows are reported
        self.assertLess(rows['A']['precision@10'], rows[report.BASELINE_ORDER_ROW]['precision@10'])


class WeightTests(unittest.TestCase):
    def test_c_weights_equal_the_hand_weights(self):
        payload, _ = built()
        self.assertEqual(payload['weights']['C'], payload['weights']['B'])
        self.assertEqual(payload['weights']['B'], scorers.HAND_WEIGHTS)

    def test_fit_is_reproducible(self):
        first, _ = built()
        scorers.clear_cache()
        again = scorers.fit_weights()
        self.assertEqual(again['weights'], first['fit_c']['weights'])
        self.assertEqual(again['objective'], first['fit_c']['objective'])

    def test_report_says_c_was_not_written_to_config(self):
        _, markdown = built()
        self.assertIn('не применялись', markdown)
        self.assertIn('C ≡ B', markdown)


class SignificanceTests(unittest.TestCase):
    def test_wilson_interval_brackets_the_share(self):
        low, high = report.wilson_interval(9, 10)
        self.assertLess(low, 0.9)
        self.assertGreater(high, 0.9)
        self.assertAlmostEqual(report.wilson_interval(0, 10)[0], 0.0)

    def test_identical_top10_is_not_significant(self):
        self.assertEqual(report._exact_two_sided(0, 0), 1.0)
        self.assertEqual(report._exact_two_sided(1, 0), 1.0)
        self.assertLess(report._exact_two_sided(9, 0), 0.01)

    def test_paired_test_is_deterministic_and_complete(self):
        first = report.paired_test(harness.load_test(), scorers.names())
        second = report.paired_test(harness.load_test(), scorers.names())
        self.assertEqual(first, second)
        self.assertIsNone(first['B']['vs_B'])
        self.assertEqual(first['C']['vs_B']['p'], 1.0)

    def test_no_random_numbers_in_the_report(self):
        _, markdown = built()
        self.assertNotIn('seed', markdown.lower())


class WriteTests(unittest.TestCase):
    def test_generator_imports_only_stdlib_and_radar(self):
        import ast
        tree = ast.parse(Path(report.__file__).read_text(encoding='utf-8'))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.add(node.module.split('.')[0])
        self.assertEqual(modules - {'argparse', 'json', 'math', 'sys', 'pathlib',
                                    'radar', 'tools', '__future__'}, set())

    def test_report_writes_only_its_two_files(self):
        payload, _ = built()
        written = []

        def fake_write(self, text, *args, **kwargs):
            written.append(Path(self).name)
            return len(text)

        with mock.patch.object(Path, 'write_text', fake_write), \
                mock.patch.object(report, 'build', return_value=payload):
            code = report.main(['--out', str(report.REPORT_DIR)])
        self.assertEqual(code, 0)
        self.assertEqual(sorted(written), sorted([report.MD_NAME, report.JSON_NAME]))

    def test_json_payload_is_serialisable(self):
        payload, _ = built()
        text = json.dumps(payload, ensure_ascii=False)
        self.assertIn('"decision"', text)
        self.assertIn('"significance"', text)

    def test_environment_does_not_change_the_weights(self):
        payload, _ = built()
        with mock.patch.dict(os.environ, {'RADAR_FEED_WEIGHTS': '{"relevance": 1}'}):
            self.assertEqual(scorers.weights_of('B'), payload['weights']['B'])


if __name__ == '__main__':
    unittest.main()
