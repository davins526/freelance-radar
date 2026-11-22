"""Отклик под конкретный заказ: содержание, метка срочности и запрет на рассылку.

Тесты работают на фикстурах-словарях: ни сети, ни платных вызовов, ни базы данных.
"""
import ast
import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from radar.core import normalize_vacancy
from radar import reply

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def kwork_lead(**overrides):
    data = {
        'id': 101,
        'name': 'Обмен по API',
        'description': ('Нужно настроить обмен между 1С:УТ 11 и сайтом через API. '
                        'Есть тестовая база. Выгрузка заказов и загрузка остатков.'),
        'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
        'salary': {'from': 15000, 'to': 15000, 'currency': 'RUB'},
        'deadline': '2026-11-22T13:00:00+00:00',
        'alternate_url': 'https://kwork.ru/projects/101',
    }
    data.update(overrides)
    return normalize_vacancy(data, source='kwork')


class ReplyContentTests(unittest.TestCase):
    def setUp(self):
        self.lead = kwork_lead()
        self.text = reply.compose(self.lead, NOW)

    def test_reply_quotes_the_task_and_names_the_configuration(self):
        self.assertIn('Обмен по API', self.text)
        self.assertIn('обмен между 1С:УТ 11 и сайтом через API', self.text)
        self.assertIn('1С:Управление торговлей', self.text)
        self.assertIn('настраиваю обмены', self.text)

    def test_reply_has_one_or_two_questions_taken_from_the_spec(self):
        asked = reply.questions(self.lead)
        self.assertIn(len(asked), (1, 2))
        self.assertTrue(any('обмен' in question.casefold() for question in asked))
        self.assertIn('1.', self.text)
        self.assertNotIn('3.', self.text)

    def test_reply_states_deadline_budget_and_format(self):
        self.assertIn('Срок:', self.text)
        self.assertIn('22.11', self.text)
        self.assertIn('15 000 ₽', self.text)
        self.assertIn('проектная работа по договору', self.text)

    def test_reply_has_no_mass_mailing_phrases(self):
        self.assertEqual(reply.lint(self.text), [])
        for phrase in ('готов обсудить', 'буду рад', 'увидел ваше объявление', 'обращайтесь'):
            self.assertNotIn(phrase, self.text.casefold())

    def test_two_orders_produce_different_text(self):
        other = normalize_vacancy({
            'id': 202, 'name': 'Печатная форма счёта',
            'description': 'В 1С:Бухгалтерия 3.0 (БП) доработать печатную форму счёта: добавить логотип.',
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
            'salary': {'from': 5000, 'to': 5000, 'currency': 'RUB'},
        }, source='kwork')
        second = reply.compose(other, NOW)
        self.assertNotEqual(self.text, second)
        self.assertIn('1С:Бухгалтерия', second)
        self.assertIn('печатн', second.casefold())
        self.assertIn('печатн', reply.experience(other).casefold())

    def test_short_spec_asks_for_the_full_terms(self):
        thin = normalize_vacancy({'id': 303, 'name': 'Настроить обмен',
                                  'description': 'Нужен обмен.',
                                  'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}},
                                 source='infostart')
        asked = reply.questions(thin)
        self.assertTrue(any('полное ТЗ' in question for question in asked), asked)

    def test_missing_budget_and_deadline_are_asked_not_invented(self):
        bare = normalize_vacancy({'id': 404, 'name': 'Доработка отчёта',
                                  'description': 'Нужно доработать отчёт в 1С:ЗУП: чтобы в нём выводился стаж сотрудников по подразделениям и периодам работы.',
                                  'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}},
                                 source='fl')
        text = reply.compose(bare, NOW)
        self.assertIn('Какой бюджет', text)
        self.assertIn('К какому сроку', text)
        self.assertNotIn('₽', text)

    def test_quoted_spec_is_tidied_but_kept_verbatim(self):
        sloppy = normalize_vacancy({
            'id': 606, 'name': 'Обмен с поставщиками',
            'description': 'Нужно сделать обмен с 6-8 поставщиками по APi ,с 1с .',
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
        }, source='kwork')
        text = reply.compose(sloppy, NOW)
        self.assertIn('по APi, с 1с', text, 'пробелы вокруг запятой нормализованы')
        self.assertNotIn(' ,', text)
        self.assertNotIn(' .', text)

    def test_essence_falls_back_to_the_title_when_description_is_empty(self):
        empty = normalize_vacancy({'id': 505, 'name': 'Правка отчёта 1С',
                                   'description': '',
                                   'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}},
                                  source='manual')
        text = reply.compose(empty, NOW)
        self.assertIn('«Правка отчёта 1С»', text)
        self.assertNotIn('..', text)
        self.assertNotIn('None', text)


class UrgencyTests(unittest.TestCase):
    def test_soon_deadline_and_few_offers_is_urgent(self):
        lead = kwork_lead(deadline='2026-11-22T15:00:00+00:00')
        lead['competition'] = 3
        mark = reply.urgency(lead, NOW)
        self.assertEqual(mark['label'], 'Успеть сейчас')
        self.assertEqual(mark['competition'], 3)
        self.assertEqual(mark['hours_left'], 5.0)

    def test_many_offers_cancel_the_urgency(self):
        lead = kwork_lead(deadline='2026-11-22T15:00:00+00:00')
        lead['competition'] = 28
        self.assertIsNone(reply.urgency(lead, NOW))

    def test_far_deadline_is_not_urgent(self):
        lead = kwork_lead(deadline='2026-11-26T15:00:00+00:00')
        lead['competition'] = 1
        self.assertIsNone(reply.urgency(lead, NOW))

    def test_expired_or_unknown_deadline_is_not_urgent(self):
        expired = kwork_lead(deadline='2026-11-21T15:00:00+00:00')
        expired['competition'] = 1
        self.assertIsNone(reply.urgency(expired, NOW))
        unknown = kwork_lead(deadline='')
        unknown['competition'] = 1
        self.assertIsNone(reply.urgency(unknown, NOW))

    def test_competition_falls_back_to_the_reason_line(self):
        lead = {'reasons': ['Конкуренция: 4 предложений'], 'deadline': '2026-11-22T15:00:00+00:00'}
        self.assertEqual(reply.competition(lead), 4)
        self.assertIsNotNone(reply.urgency(lead, NOW))
        self.assertEqual(reply.competition({'reasons': []}), None)

    def test_competition_reads_the_reasons_of_a_stored_row(self):
        """Сырая строка БД хранит причины JSON-текстом; правило не должно от этого зависеть."""
        lead = {'reasons': '["Конкуренция: 2 предложений"]',
                'deadline': '2026-11-22T15:00:00+00:00'}
        self.assertEqual(reply.competition(lead), 2)
        self.assertEqual(reply.urgency(lead, NOW)['competition'], 2)
        self.assertEqual(reply.competition({'reasons': 'не json'}), None)

    def test_deadline_with_timezone_is_compared_in_utc(self):
        # 13:00+03:00 — это 10:00 UTC, то есть ровно «сейчас».
        lead = kwork_lead(deadline='2026-11-22T13:00:00+03:00')
        lead['competition'] = 0
        mark = reply.urgency(lead, NOW)
        self.assertEqual(mark['hours_left'], 0.0)


class NoAutomaticSendingTests(unittest.TestCase):
    def test_reply_module_imports_no_network_stack(self):
        tree = ast.parse((ROOT / 'radar' / 'reply.py').read_text(encoding='utf-8'))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split('.')[0])
        forbidden = {'urllib', 'http', 'socket', 'requests', 'ssl', 'smtplib', 'ftplib'}
        self.assertEqual(imported & forbidden, set(),
                         'модуль отклика обязан оставаться офлайн: отправляет только человек')

    def test_compose_is_deterministic(self):
        lead = kwork_lead()
        self.assertEqual(reply.compose(lead, NOW), reply.compose(lead, NOW))


if __name__ == '__main__':
    unittest.main()
