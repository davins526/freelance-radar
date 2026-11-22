"""Отрицательные примеры отбора: набор, который не должен возвращаться в ленту.

Фикстура ``tests/fixtures/negative_examples.json`` — подтверждённые не-заказы из текущего
аудита, по примеру на каждую причину отбора. Она играет роль отрицательной выборки при
калибровке: ``false_positive`` — доля примеров, которые ворота снова пропустили.

Два теста отвечают на два разных вопроса:

* каждый пример действительно вне ленты и остаётся в аудите с той же причиной — это
  проверка текущего состояния;
* если правило ослабнет, тест падает и перечисляет вернувшиеся публикации — это защита от
  регрессии ворот. Отдельный тест ослабляет правило намеренно и убеждается, что отчёт
  называет именно те примеры, а не молчит.
"""
import re
import unittest
from unittest.mock import patch

from radar import fixtures, quality, scoring

FIXTURE = 'negative_examples.json'
# Причины, которые обязана покрывать фикстура (см. задачу: 8 причин текущего аудита).
GATES = ('not_1c', 'resume', 'offer', 'other_role', 'leadgen', 'equipment', 'study', 'no_link')


class NegativeExampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = fixtures.load(FIXTURE)
        cls.items = cls.payload['items']

    def test_the_set_is_well_formed(self):
        self.assertEqual(self.payload['count'], len(self.items))
        self.assertGreater(len(self.items), 0)
        uids = [item['uid'] for item in self.items]
        self.assertEqual(len(uids), len(set(uids)), 'uid должны быть уникальны')
        for item in self.items:
            for field in ('id', 'source', 'title', 'gate', 'stored_gate', 'why'):
                self.assertIn(field, item, f"{item.get('uid')}: нет поля {field}")
            self.assertTrue(item['title'], item['uid'])
            self.assertTrue(item['why'], item['uid'])
            self.assertEqual(int(item['label']), 0, item['uid'])
            self.assertIn(item['gate'], GATES, item['uid'])
            # Причина в базе и причина по текущему правилу — одна и та же.
            self.assertEqual(item['gate'], item['stored_gate'], item['uid'])
        # Идентичность должна совпадать с текстом: иначе фикстура перестанет указывать
        # на те публикации, которые проверяла (radar.fixtures).
        self.assertEqual(fixtures.identity_problems(FIXTURE, self.items), [])

    def test_every_cause_is_covered(self):
        covered = {item['gate'] for item in self.items}
        self.assertEqual(covered, set(GATES))
        coverage = self.payload['coverage']
        for gate in GATES:
            self.assertEqual(coverage[gate]['examples'],
                             sum(1 for item in self.items if item['gate'] == gate), gate)
        # Нехватка примеров зафиксирована в файле, а не спрятана: выдуманных строк нет.
        short = {gate for gate in GATES if coverage[gate]['short']}
        if short:
            self.assertIn('меньше', self.payload['shortfall_note'])
            for gate in short:
                self.assertIn(gate, self.payload['shortfall_note'])

    def test_the_set_is_a_pure_audit_sample(self):
        # Каждый пример должен быть лидом текущего аудита, а не публикацией «со стороны».
        self.assertEqual(self.payload['skipped_rule_drift'], [],
                         'сохранённые причины разошлись с текущими правилами — пересоберите набор')
        for item in self.items:
            self.assertEqual(item['origin'], 'audit', item['uid'])
            self.assertTrue(item['origin_ref'].startswith('audit:'), item['uid'])

    def test_no_example_returns_to_the_feed(self):
        returned = [(item['id'], item['uid'], item['gate'], item['title'][:70])
                    for item in self.items if not scoring.gate_of(item)[0]]
        self.assertEqual(
            returned, [],
            'ворота снова пропускают подтверждённые не-заказы (регрессия отбора): '
            + '; '.join(f"#{row[0]} {row[2]} «{row[3]}»" for row in returned))

    def test_every_example_keeps_its_reason(self):
        changed = [(item['id'], item['gate'], scoring.gate_of(item)[0], item['title'][:60])
                   for item in self.items if scoring.gate_of(item)[0] != item['gate']]
        self.assertEqual(changed, [],
                         'причина исключения изменилась: '
                         + '; '.join(f"#{row[0]} было {row[1]}, стало {row[2]}" for row in changed))

    def test_false_positive_metric_is_zero(self):
        report = quality.negative_report()
        self.assertEqual(report['fixture'], FIXTURE)
        self.assertEqual(report['total'], len(self.items))
        self.assertEqual(report['passed'], 0)
        self.assertEqual(report['false_positive'], 0.0)
        self.assertEqual(set(report['by_gate']), set(GATES))
        for gate, row in report['by_gate'].items():
            self.assertEqual(row['passed'], 0, gate)

    def test_the_quality_report_includes_the_negative_criterion(self):
        report = quality.report()
        criterion = next((item for item in report['criteria']
                          if item['criterion'].startswith('false_positive')), None)
        self.assertIsNotNone(criterion)
        self.assertEqual(criterion['threshold'], 0.0)
        self.assertTrue(criterion['ok'])
        self.assertIn('отрицательные примеры', quality.text_report())

    def test_a_weakened_rule_is_named_not_hidden(self):
        """Ослабляем одну ворота и убеждаемся, что отчёт называет вернувшиеся примеры."""
        with patch.object(scoring, '_LEADGEN', re.compile(r'(?!x)x')):
            report = quality.negative_report()
        self.assertGreater(report['passed'], 0)
        self.assertGreater(report['false_positive'], 0.0)
        self.assertEqual(report['by_gate']['leadgen']['passed'],
                         report['by_gate']['leadgen']['total'])
        returned = {row['gate'] for row in report['returned']}
        self.assertEqual(returned, {'leadgen'})
        for row in report['returned']:
            self.assertTrue(row['title'])
            self.assertEqual(row['origin'], 'audit')


if __name__ == '__main__':
    unittest.main()
