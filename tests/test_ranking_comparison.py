"""Сравнение алгоритмов ранжирования на замороженной разметке (A/B/C/D).

Тест печатает ту же таблицу, что ``python -m radar.ranking_compare``: precision@10,
precision@20, NDCG@10, recall@20 и долю мусора в топ-10 для четырёх подходов. Ни
сети, ни БД, ни вызовов моделей — только локальные признаки и фикстуры.

Ключевые инварианты, которые тест защищает:

* frozen test (40 лидов) не пересекается с train (``ranking_golden.json``) и с
  ``source_audit.json`` — иначе выбор снова окажется подгонкой;
* подбор весов C читает только train: если перевернуть метки теста, веса не меняются;
* порядок детерминирован: два прогона и обратный порядок входа дают один результат.
"""
import unittest

from radar import ranking_compare, scoring


class FrozenComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test = ranking_compare.load_fixture(ranking_compare.TEST_FIXTURE)
        cls.items = ranking_compare.with_uid(cls.test['items'])
        cls.now = cls.test['now']
        cls.labels = ranking_compare.labels_of(cls.items)
        cls.rows = ranking_compare.compare(cls.items, cls.now)

    def test_table_is_printed_and_the_baseline_is_reproduced(self):
        print('\n' + ranking_compare.table(self.rows, 'frozen test (40 лидов)'))
        base = self.rows['A']['metrics']
        # Внешняя базовая метрика ATLAS: precision@10 = 0.40 на 221–222 лидах.
        self.assertEqual(base['precision@10'], 0.4)
        for key in ('A', 'B', 'C', 'D'):
            for name in ('precision@10', 'precision@20', 'ndcg@10', 'recall@20', 'junk@10'):
                self.assertIn(name, self.rows[key]['metrics'], f'{key}:{name}')

    def test_the_explainable_score_beats_the_legacy_heuristic(self):
        base, new = self.rows['A']['metrics'], self.rows['B']['metrics']
        self.assertGreater(new['precision@10'], base['precision@10'])
        self.assertGreater(new['precision@20'], base['precision@20'])
        self.assertGreater(new['ndcg@10'], base['ndcg@10'])
        self.assertGreaterEqual(new['recall@20'], base['recall@20'])
        self.assertLess(new['junk@10'], base['junk@10'])

    def test_hard_gates_do_not_lose_a_relevant_order(self):
        self.assertEqual(self.rows['B']['gated_out_relevant'], [])
        self.assertEqual(self.rows['D']['gated_out_relevant'], [])
        # D открывает часть ворот: лидов в ленте не меньше, но и мусора не меньше.
        self.assertGreaterEqual(self.rows['D']['metrics']['visible'],
                                self.rows['B']['metrics']['visible'])

    def test_choice_stays_with_hand_weights_when_the_difference_is_noise(self):
        chosen, why = ranking_compare.choose(self.rows)
        self.assertEqual(chosen, 'B')
        self.assertIn('B', why)
        # C не может обыграть B на train-оптимуме: веса уже оптимальны на калибровке.
        self.assertEqual(self.rows['_fitted_weights'], scoring.DEFAULT_WEIGHTS)


class FrozenFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test = ranking_compare.load_fixture(ranking_compare.TEST_FIXTURE)
        cls.train = ranking_compare.load_fixture(ranking_compare.TRAIN_FIXTURE)
        cls.pool = ranking_compare.load_fixture(ranking_compare.POOL_FIXTURE)
        cls.ids = ranking_compare.load_fixture(ranking_compare.TEST_IDS_FIXTURE)

    def test_test_set_is_forty_leads_with_enough_relevant_ones(self):
        self.assertEqual(len(self.test['items']), 40)
        self.assertEqual(sum(item['label'] for item in self.test['items']), 10)
        self.assertEqual(self.test['sampling']['seed'], 20261122)
        for item in self.test['items']:
            self.assertIn(item['label'], (0, 1))
            self.assertTrue(item['label_reason'], item['uid'])
            self.assertTrue(item['title'])

    def test_test_set_does_not_intersect_train_or_the_source_audit(self):
        def keys(items):
            return {((item.get('url') or '').strip(), (item.get('title') or '').strip())
                    for item in items}
        test_keys = keys(self.test['items'])
        train_keys = keys(self.train['items'])
        audit_keys = keys(ranking_compare.load_fixture('source_audit.json')['items'])
        self.assertEqual(test_keys & train_keys, set())
        self.assertEqual(test_keys & audit_keys, set())

    def test_published_id_list_matches_the_fixture(self):
        self.assertEqual(self.ids['count'], 40)
        self.assertEqual(self.ids['relevant'], 10)
        self.assertEqual([item['uid'] for item in self.ids['items']],
                         [item['uid'] for item in self.test['items']])
        self.assertEqual(len({item['uid'] for item in self.ids['items']}), 40)

    def test_labels_of_the_test_are_not_used_when_fitting_weights(self):
        fitted, _, _ = ranking_compare.fit_weights(self.train['items'], self.train['now'])
        flipped = [dict(item, label=1 - item['label']) for item in self.test['items']]
        rows = ranking_compare.compare(flipped, self.test['now'])
        self.assertEqual(rows['_fitted_weights'], fitted)
        self.assertEqual(rows['_fitted_weights'], scoring.DEFAULT_WEIGHTS)

    def test_the_pool_holds_every_label_used_by_the_test(self):
        pool = {item['uid']: item['label'] for item in self.pool['items']}
        for item in self.test['items']:
            self.assertEqual(pool[item['uid']], item['label'])


class DeterminismTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test = ranking_compare.load_fixture(ranking_compare.TEST_FIXTURE)
        cls.items = ranking_compare.with_uid(cls.test['items'])
        cls.now = cls.test['now']

    def test_two_runs_give_the_same_order(self):
        first = ranking_compare.compare(self.items, self.now)
        second = ranking_compare.compare(self.items, self.now)
        for key in ('A', 'B', 'C', 'D'):
            self.assertEqual(first[key]['order'], second[key]['order'], key)

    def test_reversed_input_gives_the_same_order(self):
        straight = ranking_compare.v2_rank(self.items, self.now)[0]
        reversed_input = ranking_compare.v2_rank(list(reversed(self.items)), self.now)[0]
        self.assertEqual(straight, reversed_input)
        self.assertEqual(ranking_compare.legacy_order(self.items),
                         ranking_compare.legacy_order(list(reversed(self.items))))

    def test_legacy_score_reproduces_the_stored_heuristic(self):
        train = ranking_compare.load_fixture(ranking_compare.TRAIN_FIXTURE)['items']
        for item in train:
            self.assertEqual(ranking_compare.legacy_score(item), item['score'], item['title'])


if __name__ == '__main__':
    unittest.main()
