"""Метрики ранжирования: ручные микро-примеры, фикстуры и детерминизм.

Тест держит три вещи, без которых сравнение подходов ничего не значит:

* метрики считаются правильно — проверено на микро-примерах, где ответ известен
  вручную (идеальный порядок даёт precision@10 = 1.0 и NDCG@10 = 1.0; перевёрнутый —
  нули; мусор в топ-10 считается по классам, а не как «1 − precision»);
* фикстура читается только по пути-параметру, отсутствие файла — понятная ошибка
  :class:`radar.eval_ranking.FixtureError`, без сети и БД;
* порядок детерминирован: равные score разрешаются по id, два прогона и обратный
  порядок входа дают один результат, импорт модуля ничего не печатает и не пишет.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from radar import eval_ranking as harness

REPO = Path(__file__).resolve().parent.parent


def gold_of(**labels):
    """``p1=1`` → ``{'p1': {'label': 1}}``; ``n1='резюме'`` → негатив с причиной."""
    rows = {}
    for name, value in labels.items():
        if value in (0, 1) and not isinstance(value, str):
            rows[name] = {'label': value}
        else:
            rows[name] = {'label': 0, 'label_reason': value}
    return rows


class PerfectAndWorstOrderTests(unittest.TestCase):
    """Микро-пример 1 и 3: идеальный и перевёрнутый порядок."""

    def setUp(self):
        self.gold = gold_of(p1=1, p2=1, p3=1, p4=1, p5=1, p6=1, p7=1, p8=1, p9=1, p10=1,
                            n1='резюме соискателя', n2='штатная вакансия: курьер')
        self.ranked = [f'p{index}' for index in range(1, 11)] + ['n1', 'n2']

    def test_perfect_order_gives_one_and_no_junk(self):
        self.assertEqual(harness.precision_at_k(self.ranked, self.gold, 10), 1.0)
        self.assertEqual(harness.precision_at_k(self.ranked, self.gold, 12), 10 / 12)
        self.assertEqual(harness.ndcg_at_10(self.ranked, self.gold), 1.0)
        self.assertEqual(harness.recall_at_20(self.ranked, self.gold), 1.0)
        self.assertEqual(harness.junk_ratio_at_10(self.ranked, self.gold), 0.0)

    def test_reversed_order_gives_zero_on_every_metric(self):
        gold = gold_of(p1=1, p2=1, p3=1, p4=1, p5=1, p6=1, p7=1, p8=1, p9=1, p10=1)
        junk = [f'n{index}' for index in range(1, 11)]
        for name in junk:
            gold[name] = {'label': 0, 'label_reason': 'не-1С: сторонний сервис'}
        ranked = junk + [f'p{index}' for index in range(1, 11)]
        self.assertEqual(harness.precision_at_k(ranked, gold, 10), 0.0)
        self.assertEqual(harness.ndcg_at_10(ranked, gold), 0.0)
        self.assertEqual(harness.junk_ratio_at_10(ranked, gold), 1.0)
        # В топ-20 все 10 релевантных попали, хотя и в самом конце.
        self.assertEqual(harness.recall_at_20(ranked, gold), 1.0)

    def test_recall_counts_only_the_top_twenty(self):
        gold = gold_of(p1=1, p2=1, n1='резюме соискателя')
        ranked = ['n1'] + [f'x{index}' for index in range(20)] + ['p1', 'p2']
        self.assertEqual(harness.recall_at_20(ranked, gold), 0.0)
        ranked = ['p1'] + [f'x{index}' for index in range(19)] + ['p2']
        self.assertEqual(harness.recall_at_20(ranked, gold), 0.5)


class JunkRatioTests(unittest.TestCase):
    """Микро-пример 2: мусор в топ-10 считается по классам разметки."""

    def setUp(self):
        self.gold = gold_of(p1=1, p2=1, p3=1, p4=1,
                            n1='резюме соискателя',
                            n2='штатная вакансия: оператор',
                            n3='услуги/реклама: раскрутка канала',
                            n4='не-1С: телеграм-бот магазина',
                            n5='чужая роль: бухгалтер',
                            n6='неясная задача, borderline')
        self.ranked = ['p1', 'n1', 'p2', 'n2', 'p3', 'n3', 'p4', 'n4', 'n5', 'n6']

    def test_precision_and_junk_are_not_complements(self):
        self.assertEqual(harness.precision_at_k(self.ranked, self.gold, 10), 0.4)
        # 5 настоящего мусора из 10 позиций: borderline мусором не считается.
        self.assertEqual(harness.junk_ratio_at_10(self.ranked, self.gold), 0.5)

    def test_junk_breakdown_names_every_class(self):
        counts = harness.junk_counts_at_k(self.ranked, self.gold, 10)
        self.assertEqual(counts['positions'], 10)
        self.assertEqual(counts['labelled'], 10)
        self.assertEqual(counts['relevant'], 4)
        self.assertEqual(counts['junk'], 5)
        self.assertEqual(counts['by_class'],
                         {'resume': 1, 'staff': 1, 'ad': 1, 'non_1c': 1,
                          'other_role': 1, 'borderline': 1})

    def test_ndcg_penalises_junk_that_pushes_positives_down(self):
        # Идеальный порядок: 4 релевантных на позициях 1–4 → NDCG = 1.
        ideal = ['p1', 'p2', 'p3', 'p4', 'n1', 'n2', 'n3', 'n4', 'n5', 'n6']
        self.assertEqual(harness.ndcg_at_10(ideal, self.gold), 1.0)
        # Мусор между ними сдвигает релевантные вниз: DCG падает, IDCG — нет.
        self.assertAlmostEqual(harness.ndcg_at_10(self.ranked, self.gold),
                               0.866716, places=5)
        shuffled = ['n1', 'n2', 'p1', 'p2', 'p3', 'p4', 'n3', 'n4', 'n5', 'n6']
        self.assertLess(harness.ndcg_at_10(shuffled, self.gold),
                        harness.ndcg_at_10(self.ranked, self.gold))

    def test_unlabelled_leads_are_not_junk(self):
        ranked = ['p1', 'n1', 'outside-1', 'outside-2'] + [f'p{index}' for index in range(2, 5)]
        counts = harness.junk_counts_at_k(ranked, self.gold, 10)
        self.assertEqual(counts['unlabelled'], 2)
        self.assertEqual(counts['labelled'], 5)
        self.assertEqual(counts['junk'], 1)
        self.assertEqual(harness.junk_ratio_at_10(ranked, self.gold), 0.2)

    def test_metrics_row_has_every_column_of_the_report(self):
        row = harness.evaluate('B', self.ranked, self.gold)
        for key in ('approach', 'precision@10', 'precision@20', 'ndcg@10', 'recall@20',
                    'junk@10', 'relevant', 'visible'):
            self.assertIn(key, row)
        self.assertEqual(row['relevant'], 4)
        self.assertEqual(row['visible'], 10)


class DeterminismTests(unittest.TestCase):
    """Равные score разрешаются по id; входной порядок и повторы не влияют."""

    def test_equal_scores_are_ordered_by_id(self):
        rows = [('b', 5.0, 7), ('a', 5.0, 3), ('c', 9.0, 1)]
        self.assertEqual(harness.rank_by_score(rows), ['c', 'a', 'b'])
        self.assertEqual(harness.rank_by_score(list(reversed(rows))), ['c', 'a', 'b'])

    def test_missing_id_sorts_after_a_real_one(self):
        rows = [('no-id', 5.0, None), ('with-id', 5.0, 42)]
        self.assertEqual(harness.rank_by_score(rows), ['with-id', 'no-id'])

    def test_uid_breaks_the_remaining_tie(self):
        rows = [('b', 1.0, None), ('a', 1.0, None)]
        self.assertEqual(harness.rank_by_score(rows), ['a', 'b'])

    def test_order_leads_and_k(self):
        leads = [{'uid': 'u1', 'id': 2}, {'uid': 'u2', 'id': 1}]
        scores = {'u1': 10.0, 'u2': 10.0}
        self.assertEqual(harness.order_leads(leads, lambda lead: scores[lead['uid']]),
                         ['u2', 'u1'])
        self.assertEqual(harness.order_leads(leads, lambda lead: scores[lead['uid']], k=1),
                         ['u2'])

    def test_nan_score_is_rejected(self):
        with self.assertRaises(harness.FixtureError):
            harness.rank_by_score([('a', float('nan'))])


class FixtureLoaderTests(unittest.TestCase):
    """Загрузчик: путь-параметр, понятная ошибка, никакой сети."""

    def test_missing_fixture_names_the_path_and_available_files(self):
        with self.assertRaises(harness.FixtureError) as caught:
            harness.load_fixture('no-such-fixture.json')
        message = str(caught.exception)
        self.assertIn('не найдена', message)
        self.assertIn('no-such-fixture.json', message)
        self.assertIn(harness.TEST_FIXTURE, message)

    def test_broken_json_is_reported_with_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'broken.json'
            path.write_text('{"items": [', encoding='utf-8')
            with self.assertRaises(harness.FixtureError) as caught:
                harness.load_fixture(path)
            self.assertIn('некорректный JSON', str(caught.exception))

    def test_items_without_identity_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'anon.json'
            path.write_text(json.dumps({'items': [{'label': 1, 'title': 'x'}]},
                                       ensure_ascii=False), encoding='utf-8')
            with self.assertRaises(harness.FixtureError):
                harness.load_fixture(path)

    def test_items_without_labels_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'unlabelled.json'
            path.write_text(json.dumps({'items': [{'uid': 'p1', 'title': 'x'}]},
                                       ensure_ascii=False), encoding='utf-8')
            with self.assertRaises(harness.FixtureError) as caught:
                harness.load_fixture(path)
            self.assertIn('label', str(caught.exception))

    def test_relative_path_from_the_current_directory_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'local.json'
            path.write_text(json.dumps({'items': [{'uid': 'p1', 'label': 1}]}),
                            encoding='utf-8')
            previous = Path.cwd()
            try:
                os.chdir(tmp)
                payload = harness.load_fixture('local.json')
            finally:
                os.chdir(previous)
        self.assertEqual(len(payload['items']), 1)

    def test_frozen_test_fixture_loads_by_relative_path(self):
        payload = harness.load_fixture(harness.TEST_FIXTURE)
        self.assertEqual(len(payload['items']), 40)
        gold = harness.gold_of(payload)
        self.assertEqual(gold.relevant, 10)
        self.assertEqual(sum(1 for record in gold.values() if record['label'] == 0), 30)
        for record in gold.values():
            if record['label'] == 1:
                self.assertIsNone(record['junk'], record['uid'])
            else:
                self.assertIn(record['junk'], harness.JUNK_CLASSES, record['uid'])

    def test_train_fixture_keeps_borderline_out_of_junk(self):
        payload = harness.load_fixture(harness.TRAIN_FIXTURE)
        self.assertEqual(len(payload['items']), 60)
        gold = harness.gold_of(payload)
        self.assertEqual(gold.relevant, 34)
        classes = {}
        for record in gold.values():
            classes[record['junk']] = classes.get(record['junk'], 0) + 1
        self.assertEqual(classes[None], 34)
        self.assertEqual(classes['borderline'], 2)
        self.assertEqual(sum(count for name, count in classes.items() if name is not None), 26)

    def test_real_fixture_metrics_are_stable(self):
        payload = harness.load_test()
        gold = harness.gold_of(payload)
        first = harness.order_leads(payload['items'], lambda lead: lead['stored_score'])
        second = harness.order_leads(list(reversed(payload['items'])),
                                     lambda lead: lead['stored_score'])
        self.assertEqual(first, second)
        self.assertEqual(harness.metrics(first, gold), harness.metrics(second, gold))
        row = harness.metrics(first, gold)
        for key in ('precision@10', 'precision@20', 'ndcg@10', 'recall@20', 'junk@10'):
            self.assertGreaterEqual(row[key], 0.0, key)
            self.assertLessEqual(row[key], 1.0, key)
        # stored_score — это старый эвристический score, он не равен разметке.
        self.assertLess(row['precision@10'], 1.0)


class TableFormatTests(unittest.TestCase):
    """Таблица «подход → метрики» в markdown и plain text."""

    ROWS = [
        {'approach': 'A', 'precision@10': 0.4, 'precision@20': 0.25, 'ndcg@10': 0.42,
         'recall@20': 0.6, 'junk@10': 0.6},
        {'approach': 'B', 'precision@10': 0.9, 'precision@20': 0.7, 'ndcg@10': 0.91,
         'recall@20': 0.9, 'junk@10': 0.1},
    ]

    def test_markdown_header_and_three_decimals(self):
        text = harness.format_table(self.ROWS, title='frozen test')
        self.assertIn('### frozen test', text)
        self.assertIn('| подход | precision@10 | precision@20 | NDCG@10 | recall@20 | '
                      'мусор в топ-10 |', text)
        self.assertIn('| A | 0.400 | 0.250 | 0.420 | 0.600 | 0.600 |', text)
        self.assertIn('| B | 0.900 | 0.700 | 0.910 | 0.900 | 0.100 |', text)

    def test_rows_keep_the_callers_order(self):
        text = harness.format_table(list(reversed(self.ROWS)), fmt='text')
        self.assertLess(text.index('B'), text.index('A'))

    def test_plain_text_is_aligned(self):
        text = harness.format_table(self.ROWS, fmt='text', title='t')
        lines = text.splitlines()
        self.assertEqual(lines[0], 't')
        body = [line for line in lines if line.startswith(('A', 'B'))]
        self.assertEqual(len(body), 2)
        self.assertEqual(body[0].index('0.400'), body[1].index('0.900'))

    def test_junk_breakdown_lists_every_class(self):
        gold = gold_of(p1=1, n1='резюме соискателя', n2='штатная вакансия: курьер',
                       n3='услуги/реклама: раскрутка', n4='не-1С: сайт',
                       n5='чужая роль: бухгалтер', n6='неясная задача, borderline')
        rows = [harness.evaluate('A', ['p1', 'n1', 'n2', 'n3', 'n4', 'n5', 'n6'], gold)]
        markdown = harness.junk_breakdown(rows)
        self.assertIn('| подход | резюме | штатная вакансия | услуги/реклама | не-1С | '
                      'чужая роль | спорное (не мусор) |', markdown)
        self.assertIn('| A | 1 | 1 | 1 | 1 | 1 | 1 |', markdown)
        text = harness.junk_breakdown(rows, fmt='text')
        self.assertNotIn('|', text)
        self.assertIn('резюме', text)

    def test_unknown_format_is_rejected(self):
        with self.assertRaises(ValueError):
            harness.format_table(self.ROWS, fmt='html')

    def test_table_helper_evaluates_each_approach(self):
        gold = gold_of(**{f'p{index}': 1 for index in range(1, 11)})
        for index in range(1, 11):
            gold[f'n{index}'] = {'label': 0, 'label_reason': 'резюме соискателя'}
        positives = [f'p{index}' for index in range(1, 11)]
        junk = [f'n{index}' for index in range(1, 11)]
        text = harness.table([('good', positives + junk), ('bad', junk + positives)], gold)
        self.assertIn('| good | 1.000 |', text)
        self.assertIn('| bad | 0.000 |', text)


class CliTests(unittest.TestCase):
    """CLI читает фикстуру и список, печатает таблицу; ошибки — код 2."""

    def test_cli_prints_a_table_for_two_approaches(self):
        payload = harness.load_test()
        gold = harness.gold_of(payload)
        positives = [record['uid'] for record in gold.values() if record['label'] == 1]
        negatives = [record['uid'] for record in gold.values() if record['label'] == 0]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'ranked.json'
            path.write_text(json.dumps({'ideal': positives + negatives,
                                        'inverted': negatives + positives},
                                       ensure_ascii=False), encoding='utf-8')
            code = harness.main(['--gold', harness.TEST_FIXTURE, '--ranked', str(path),
                                 '--format', 'text'])
        self.assertEqual(code, 0)

    def test_cli_reports_a_missing_ranked_file(self):
        self.assertEqual(harness.main(['--gold', harness.TEST_FIXTURE,
                                       '--ranked', 'no-such-ranked.json']), 2)


class PurityTests(unittest.TestCase):
    """Импорт без побочных эффектов и без сети/БД в коде."""

    def test_import_prints_nothing_and_exits_cleanly(self):
        result = subprocess.run([sys.executable, '-c', 'import radar.eval_ranking'],
                                cwd=str(REPO), capture_output=True, text=True,
                                encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertEqual(result.stderr, '')

    def test_module_does_not_import_network_or_database(self):
        source = Path(harness.__file__).read_text(encoding='utf-8')
        for banned in ('import sqlite3', 'import urllib', 'import requests',
                       'import socket', 'http.client', 'from .storage', 'from .crm'):
            self.assertNotIn(banned, source, banned)

    def test_metrics_do_not_mutate_inputs(self):
        gold = gold_of(p1=1, n1='резюме соискателя')
        ranked = ['p1', 'n1']
        before_gold = json.dumps(gold, sort_keys=True, ensure_ascii=False)
        before_ranked = list(ranked)
        harness.metrics(ranked, gold)
        self.assertEqual(json.dumps(gold, sort_keys=True, ensure_ascii=False), before_gold)
        self.assertEqual(ranked, before_ranked)

    def test_metrics_accept_a_one_shot_iterator(self):
        gold = gold_of(p1=1, n1='резюме соискателя')
        row = harness.metrics((uid for uid in ['p1', 'n1']), gold)
        self.assertEqual(row['precision@10'], 0.1)
        self.assertEqual(row['junk@10'], 0.5)


if __name__ == '__main__':
    unittest.main()
