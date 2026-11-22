"""Единый интерфейс скоринга A/B/C/D: адаптер baseline, ворота, детерминизм подбора.

Тест держит ровно то, что обещает задача:

* все четыре подхода вызываются через ``score_lead(lead) -> float`` (и через
  ``scorer(name)``), возвращают число в 0..100 либо :data:`radar.scorers.GATED_SCORE`;
* A — только адаптер: его число совпадает с историческим ``score`` фикстуры и с
  повтором арифметики в ``radar.ranking_compare.legacy_score``;
* B — ручные веса ``ranking/2`` и все ворота; переменная окружения
  ``RADAR_FEED_WEIGHTS`` не меняет сравнение;
* C — веса из фиксированной сетки, повторный прогон даёт те же веса, а подбор
  читает только train: frozen test не открывается (проверено перехватом чтения
  файлов и заглушкой ``load_test``);
* D — ослабленные ворота: открыты ровно перечисленные в docstring, структурные
  остаются, и ни один релевантный лид не теряется из-за строгости;
* порядок детерминирован: обратный порядок входа даёт тот же результат, равные
  score разрешаются по id, затем по uid.
"""
import ast
import importlib
import os
import unittest
from pathlib import Path
from unittest import mock

from radar import eval_ranking as harness
from radar import ranking_compare, scoring, scorers

_FIT = {}


def full_fit():
    """Один полный прогон подбора на модуль; повторные обращения бесплатны."""
    if 'fit' not in _FIT:
        scorers.clear_cache()
        _FIT['fit'] = scorers.fit_weights()
    return _FIT['fit']


class ScorerTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.train = harness.load_train()
        cls.test = harness.load_test()
        cls.train_gold = harness.gold_of(cls.train['items'])
        cls.test_gold = harness.gold_of(cls.test['items'])
        cls.fit = full_fit()


class InterfaceTests(ScorerTestBase):
    def test_four_approaches_share_one_interface(self):
        self.assertEqual(scorers.names(), ('A', 'B', 'C', 'D'))
        for name in scorers.names():
            bound = scorers.scorer(name, now=self.test['now'])
            self.assertEqual(bound.approach, name)
            self.assertTrue(bound.title)
            for lead in self.test['items'][:5]:
                value = scorers.score_lead(lead, name, now=self.test['now'])
                self.assertIsInstance(value, float, f'{name}: score_lead вернул не float')
                self.assertEqual(value, bound(lead), f'{name}: scorer() расходится со score_lead')

    def test_default_approach_is_the_hand_weighted_one(self):
        lead = self.test['items'][0]
        self.assertEqual(scorers.score_lead(lead, now=self.test['now']),
                         scorers.score_lead(lead, 'B', now=self.test['now']))

    def test_unknown_approach_names_what_exists(self):
        with self.assertRaises(ValueError) as caught:
            scorers.score_lead({'title': 'x'}, 'Z')
        for name in scorers.names():
            self.assertIn(name, str(caught.exception))

    def test_every_score_is_in_range_or_gated(self):
        self.assertLess(scorers.GATED_SCORE, scorers.SCORE_RANGE[0])
        for name in scorers.names():
            for fixture in (self.train, self.test):
                for lead in fixture['items']:
                    value = scorers.score_lead(lead, name, now=fixture['now'])
                    if value == scorers.GATED_SCORE:
                        continue
                    self.assertGreaterEqual(value, scorers.SCORE_RANGE[0], f'{name}: {value}')
                    self.assertLessEqual(value, scorers.SCORE_RANGE[1], f'{name}: {value}')


class BaselineAdapterTests(ScorerTestBase):
    def test_adapter_reproduces_the_stored_historical_score(self):
        mismatches = [(item['uid'], item['score'], scorers.score_a(item))
                      for item in self.train['items']
                      if int(item['score']) != int(scorers.score_a(item))]
        self.assertEqual(mismatches, [], 'A разошёлся с историческим score фикстуры')

    def test_adapter_matches_the_existing_replay(self):
        for fixture in (self.train, self.test):
            for item in fixture['items']:
                self.assertEqual(scorers.score_a(item), ranking_compare.legacy_score(item),
                                 f"A не равен legacy_score для {item['uid']}")

    def test_baseline_ignores_now(self):
        lead = self.train['items'][0]
        self.assertEqual(scorers.score_a(lead, now='2026-11-22T03:00:00+00:00'),
                         scorers.score_a(lead, now='2020-01-01T00:00:00+00:00'))

    def test_baseline_never_gates(self):
        # У эвристики нет ворот: каждый лид получает число, даже мусорный.
        for item in self.test['items']:
            self.assertNotEqual(scorers.score_a(item), scorers.GATED_SCORE)

    def test_baseline_evaluate_lead_has_no_factors(self):
        evaluation = scorers.evaluate_lead(self.train['items'][0], 'A')
        self.assertTrue(evaluation['visible'])
        self.assertEqual(evaluation['factors'], [])
        self.assertIsNone(evaluation['weights'])


class HandWeightTests(ScorerTestBase):
    def test_b_equals_ranking_v2_with_the_hand_weights(self):
        for item in self.test['items']:
            measurement = scoring.measure(item, self.test['now'])
            if measurement['gated']:
                self.assertEqual(scorers.score_b(item, self.test['now']), scorers.GATED_SCORE)
                continue
            expected = scoring.combine(measurement, scorers.HAND_WEIGHTS,
                                       risk_cap=scoring.RISK_MAX)['score']
            self.assertEqual(scorers.score_b(item, self.test['now']), float(expected))

    def test_environment_cannot_change_the_comparison(self):
        lead = next(item for item in self.test['items']
                    if scorers.score_b(item, self.test['now']) != scorers.GATED_SCORE)
        before = scorers.score_b(lead, self.test['now'])
        with mock.patch.dict(os.environ, {'RADAR_FEED_WEIGHTS': '{"relevance": 99}'}):
            self.assertEqual(scorers.score_b(lead, self.test['now']), before)

    def test_evaluate_lead_explains_the_score(self):
        evaluation = scorers.evaluate_lead(self.test['items'][0], 'B', now=self.test['now'])
        self.assertEqual(evaluation['weights'], scorers.HAND_WEIGHTS)
        if evaluation['visible']:
            keys = [factor['key'] for factor in evaluation['factors']]
            self.assertEqual(keys[:5], list(scoring.FACTOR_ORDER))
            self.assertIn('risk', keys)
        else:
            self.assertTrue(evaluation['gate'])
            self.assertEqual(evaluation['factors'], [])


class FittedWeightTests(ScorerTestBase):
    def test_fit_is_a_full_fixed_grid(self):
        sets = list(scorers.grid_sets())
        self.assertEqual(len(sets), 2500)
        self.assertEqual(sets[0], {'relevance': 20, 'format': 10, 'freshness': 5,
                                   'money': 5, 'clarity': 5})
        for weights in sets[:10] + sets[-10:]:
            self.assertEqual(tuple(weights), scoring.FACTOR_ORDER)
            for key, value in weights.items():
                self.assertIn(value, scorers.GRID[key])

    def test_c_weights_come_from_the_grid(self):
        weights = scorers.c_weights()
        self.assertEqual(tuple(weights), scoring.FACTOR_ORDER)
        for key, value in weights.items():
            self.assertIn(value, scorers.GRID[key], f'C: {key}={value} вне сетки')

    def test_second_run_returns_the_same_weights(self):
        scorers.clear_cache()
        again = scorers.fit_weights()
        self.assertEqual(again['weights'], self.fit['weights'])
        self.assertEqual(again['objective'], self.fit['objective'])
        self.assertEqual(again['metrics'], self.fit['metrics'])
        self.assertEqual(again['evaluated'], 2500)

    def test_c_scoring_uses_the_fitted_weights(self):
        evaluation = scorers.evaluate_lead(self.test['items'][0], 'C', now=self.test['now'])
        self.assertEqual(evaluation['weights'], scorers.c_weights())

    def test_cached_weights_cannot_be_mutated_by_a_caller(self):
        weights = scorers.c_weights()
        weights['relevance'] = 999
        fit = scorers.c_fit()
        fit['weights']['format'] = 999
        self.assertEqual(scorers.c_weights(), self.fit['weights'])

    def test_fit_reads_only_the_train_fixture(self):
        opened = []
        real_read = Path.read_text

        def recording_read(self, *args, **kwargs):
            opened.append(str(self))
            return real_read(self, *args, **kwargs)

        scorers.clear_cache()
        with mock.patch.object(Path, 'read_text', recording_read), \
                mock.patch.object(harness, 'load_test',
                                  side_effect=AssertionError('подбор не должен читать frozen test')):
            fit = scorers.fit_weights()
        self.assertEqual(fit['weights'], self.fit['weights'])
        self.assertTrue(opened, 'подбор весов не прочитал ни одной фикстуры')
        self.assertTrue(any('ranking_golden.json' in path for path in opened), opened)
        self.assertFalse([path for path in opened if 'ranking_frozen_test' in path], opened)

    def test_fit_is_independent_of_the_environment(self):
        grid = {'relevance': (20, 30), 'format': (20,), 'freshness': (15,), 'money': (15,),
                'clarity': (10,)}
        plain = scorers.fit_weights(grid=grid)
        with mock.patch.dict(os.environ, {'RADAR_FEED_WEIGHTS': '{"relevance": 99}'}):
            changed = scorers.fit_weights(grid=grid)
        self.assertEqual(changed['weights'], plain['weights'])


class WeakenedGateTests(ScorerTestBase):
    def test_d_opens_exactly_the_documented_gates(self):
        self.assertEqual(scorers.STRUCTURAL_GATES, ('resume', 'offer', 'expired', 'not_1c'))
        self.assertEqual(scorers.WEAKENED_GATES,
                         ('staff', 'no_link', 'leadgen', 'equipment', 'study', 'other_role'))
        self.assertEqual(set(scorers.STRUCTURAL_GATES) | set(scorers.WEAKENED_GATES),
                         set(scoring.GATE_ORDER))

    def _leads_with_gate(self, code):
        """All fixture leads a gate excludes, with the ``now`` of their fixture."""
        found = []
        for fixture in (self.train, self.test):
            for item in fixture['items']:
                if scorers.evaluate_lead(item, 'B', now=fixture['now'])['gate'] == code:
                    found.append((item, fixture['now']))
        return found

    def test_opened_gates_admit_leads_in_d(self):
        # staff/no_link/leadgen в этих фикстурах не встречаются: их конфигурация
        # проверена выше, а здесь — те ослабленные ворота, на которых есть лиды.
        checked = 0
        for code in ('other_role', 'study', 'equipment'):
            for lead, now in self._leads_with_gate(code):
                self.assertEqual(scorers.score_lead(lead, 'B', now=now), scorers.GATED_SCORE,
                                 f'B не скрыл {code}')
                self.assertNotEqual(scorers.score_lead(lead, 'D', now=now), scorers.GATED_SCORE,
                                    f'D всё ещё скрывает {code}')
                self.assertTrue(scorers.evaluate_lead(lead, 'D', now=now)['visible'])
                checked += 1
        self.assertGreater(checked, 0, 'в фикстурах нет лида с ослабленными воротами')

    def test_structural_gates_still_hide_leads_in_d(self):
        checked = 0
        for code in scorers.STRUCTURAL_GATES:
            for lead, now in self._leads_with_gate(code):
                self.assertEqual(scorers.score_lead(lead, 'D', now=now), scorers.GATED_SCORE,
                                 f'D пропустил структурные ворота {code}')
                self.assertFalse(scorers.evaluate_lead(lead, 'D', now=now)['visible'])
                checked += 1
        self.assertGreater(checked, 0, 'в фикстурах нет лида со структурными воротами')

    def test_no_relevant_lead_is_lost_to_the_gates(self):
        for label, fixture in (('train', self.train), ('test', self.test)):
            gold = harness.gold_of(fixture['items'])
            for name in ('B', 'C', 'D'):
                gated = [uid for uid, value in gold.labels.items()
                         if value == 1 and scorers.score_lead(
                             next(item for item in fixture['items'] if item['uid'] == uid),
                             name, now=fixture['now']) == scorers.GATED_SCORE]
                self.assertEqual(gated, [], f'{label}/{name}: ворота скрыли релевантный лид {gated}')

    def test_opening_gates_cannot_lose_recall(self):
        now = self.test['now']
        b = scorers.evaluate_leads(self.test['items'], 'B', self.test_gold, now=now)
        d = scorers.evaluate_leads(self.test['items'], 'D', self.test_gold, now=now)
        self.assertGreaterEqual(d['visible'], b['visible'])
        self.assertGreaterEqual(d['recall@20'], b['recall@20'])


class DeterminismTests(ScorerTestBase):
    def test_order_does_not_depend_on_input_order(self):
        now = self.test['now']
        for name in scorers.names():
            forward = scorers.order_leads(self.test['items'], name, now=now)
            backward = scorers.order_leads(list(reversed(self.test['items'])), name, now=now)
            self.assertEqual(forward, backward, f'{name}: порядок зависит от входа')

    def test_gated_leads_are_dropped_from_the_order(self):
        now = self.test['now']
        order = scorers.order_leads(self.test['items'], 'B', now=now)
        visible = [item for item in self.test['items']
                   if scorers.score_lead(item, 'B', now=now) != scorers.GATED_SCORE]
        self.assertEqual(len(order), len(visible))
        self.assertEqual(len(order), len(set(order)))

    def test_equal_scores_are_broken_by_id(self):
        leads = [{'title': 'Доработка 1С', 'description': '', 'id': 7},
                 {'title': 'Доработка 1С', 'description': '', 'id': 3}]
        self.assertEqual(scorers.score_lead(leads[0], 'A'), scorers.score_lead(leads[1], 'A'))
        self.assertEqual(scorers.order_leads(leads, 'A'), ['manual:id-3', 'manual:id-7'])

    def test_import_reads_no_fixture(self):
        with mock.patch.object(Path, 'read_text',
                               side_effect=AssertionError('импорт не должен читать файлы')):
            module = importlib.reload(scorers)
            self.assertEqual(module._C_FIT, {})
        self.assertEqual(module.names(), ('A', 'B', 'C', 'D'))

    def test_module_imports_only_stdlib_and_radar(self):
        tree = ast.parse(Path(scorers.__file__).read_text(encoding='utf-8'))
        allowed = {'__future__', 'radar'}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split('.')[0], allowed, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                self.assertIn((node.module or '').split('.')[0], allowed, node.module)
