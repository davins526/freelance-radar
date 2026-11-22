"""Точность отбора: метрика на разметке, вердикты по источникам, квоты и фильтр HH.

Тесты печатают ту же сводку, что ``python main.py --quality-report``: precision и recall
ленты на ручной разметке, таблицу «собрано → релевантных → в ленте» по источникам и
список порогов. Ни сети, ни БД, ни вызовов моделей — поэтому регрессия видна сразу.
"""
import unittest
from unittest.mock import patch

from radar import hh, quality, scoring, sources
from radar.core import normalize_vacancy


class MetricTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = quality.report()

    def test_acceptance_criteria_hold(self):
        print('\n' + quality.text_report())
        failed = [item for item in self.report['criteria'] if not item['ok']]
        self.assertEqual(failed, [], f'не выполнены: {failed}')

    def test_precision_and_recall_are_measured_not_asserted(self):
        golden = self.report['samples']['ranking_golden.json']
        self.assertEqual(golden['labelled'], 60)
        self.assertEqual(golden['relevant'], 34)
        self.assertGreaterEqual(golden['precision'], quality.MIN_PRECISION)
        self.assertGreaterEqual(golden['recall'], quality.MIN_RECALL)
        # Разметка должна быть полной: каждый лид фикстуры имеет метку 0/1.
        for item in quality.load('ranking_golden.json')['items']:
            self.assertIn(int(item['label']), (0, 1))

    def test_no_collected_source_exceeds_the_noise_threshold(self):
        collected = [row for row in self.report['sources'] if row['collected']]
        self.assertTrue(collected)
        for row in collected:
            self.assertLessEqual(row['noise_in_feed'], quality.MAX_SOURCE_NOISE,
                                 f"{row['source']}: {row['noise_in_feed']}")

    def test_every_source_has_a_labelled_denominator(self):
        sampled = {row['source'] for row in self.report['sources']}
        for source in ('openradar', 'fl', 'weblancer', '1clancer', 'hh',
                       'freelancehunt', 'freelance_ru'):
            self.assertIn(source, sampled, source)

    def test_the_leaks_are_named_in_the_report(self):
        # Отчёт обязан показывать, что именно просочилось: молчаливая метрика бесполезна.
        leaked = self.report['samples']['ranking_golden.json']['leaked']
        self.assertTrue(leaked)
        for row in leaked:
            self.assertTrue(row['title'])


class SourceDefaultTests(unittest.TestCase):
    def status(self):
        return {item['id']: item for item in sources.source_status()}

    def test_noise_sources_are_off_by_default(self):
        status = self.status()
        for source in ('hh', 'freelancehunt', 'freelance_ru'):
            self.assertFalse(status[source]['default_selected'], source)
            self.assertTrue(status[source]['note'], f'{source}: нужна причина в интерфейсе')

    def test_profile_sources_are_on_by_default(self):
        status = self.status()
        for source in sources.PROFILE_SOURCES:
            self.assertTrue(status[source]['default_selected'], source)
            self.assertTrue(status[source]['profile'], source)

    def test_hh_is_on_only_with_an_api_key(self):
        with patch.dict('os.environ', {'HH_ACCESS_TOKEN': 'token', 'HH_USER_AGENT': 'Radar/1 (a@b.ru)'}):
            self.assertTrue(self.status()['hh']['default_selected'])
        with patch.dict('os.environ', {'HH_ACCESS_TOKEN': '', 'HH_USER_AGENT': 'Radar/1 (a@b.ru)'}):
            self.assertFalse(self.status()['hh']['default_selected'])

    def test_profile_quota_does_not_cut_the_best_source(self):
        # openradar отдаёт 52 заказа за окно; при лимите 10 старая квота срезала 19.
        self.assertGreaterEqual(sources.scan_quota('openradar', 10), 60)
        self.assertEqual(sources.scan_quota('freelance_ru', 10), 10)
        self.assertGreaterEqual(sources.scan_quota('fl', 30), 30)


class HhRssTests(unittest.TestCase):
    """RSS-лента HH не фильтрует формат — значит фильтр должен стоять локально."""

    def vacancy(self, title, description=''):
        return normalize_vacancy({'id': '1', 'name': title, 'description': description,
                                  'alternate_url': 'https://hh.ru/vacancy/1'}, source='hh')

    def test_project_only_drops_staff_vacancies(self):
        self.assertFalse(hh.project_only_lead(self.vacancy('Водитель-курьер')))
        self.assertFalse(hh.project_only_lead(self.vacancy('Официант', 'График 5/2, в штат')))
        self.assertFalse(hh.project_only_lead(self.vacancy('Тестировщик', 'Полная занятость')))

    def test_project_only_keeps_a_project_order(self):
        lead = self.vacancy('Программист 1С на проект по переходу на КА 2.5',
                            '1С:Комплексная автоматизация 2.5, проектная работа, удалённо')
        self.assertTrue(hh.project_only_lead(lead))

    def test_rss_request_does_not_send_employment_form(self):
        seen = {}

        class Channel:
            def findall(self, _tag):
                return []

        def fake(url, name):
            seen['url'] = url
            return Channel()

        with patch.object(hh, 'read_channel', fake):
            hh.collect_rss(['1С'], limit_per_query=5, project_only=True)
        self.assertIn('text=1', seen['url'])
        self.assertNotIn('employment_form', seen['url'])


class GateRegressionTests(unittest.TestCase):
    """Каждая утечка из разметки закрыта структурной причиной, а не подгонкой порога."""

    def gate(self, title, description, source='openradar', url='https://example.invalid/1'):
        return scoring.gate_of(normalize_vacancy({'id': '1', 'name': title, 'description': description,
                                                  'alternate_url': url}, source=source))[0]

    def test_bitrix_site_is_not_the_1c_platform(self):
        self.assertEqual(self.gate('Битрикс-разработчик на сопровождение',
                                   'Развитие крупного B2C-сайта. Редакция: 1С-Битрикс: Бизнес',
                                   source='weblancer'), 'not_1c')

    def test_equipment_ticket_is_not_a_1c_order(self):
        self.assertEqual(self.gate('Проблема с печатью на компе и рдп',
                                   'Клиенты подключаются по RDP и работают там в 1с, сбой печати'),
                         'equipment')

    def test_study_task_is_not_an_order(self):
        self.assertEqual(self.gate('Выполнение практического задания в программе 1С:Бухгалтерия 8.3',
                                   'Помочь с практическим заданием по бухгалтерскому учёту, есть PDF'),
                         'study')

    def test_a_real_1c_order_passes_every_gate(self):
        self.assertEqual(self.gate('Доработка отчёта в 1С:Бухгалтерия 3.0',
                                   'Нужно доработать печатную форму счёта, конфигурация типовая БП 3.0',
                                   source='fl'), '')
        self.assertEqual(self.gate('Настроить обмен между 1С:УТ 11 и сайтом',
                                   'Выгрузка товаров и заказов, интеграция по API', source='openradar'), '')

    def test_a_feed_row_cannot_lack_a_source_link(self):
        # Критерий «у каждого лида в ленте есть ссылка» держится воротами, а не надеждой.
        self.assertEqual(self.gate('Доработка отчёта в 1С', 'Нужен новый отчёт', source='manual', url=''),
                         'no_link')
        demo = normalize_vacancy({'id': 'demo-1', 'name': 'Доработка отчёта 1С', 'description': 'Демо',
                                  'alternate_url': ''}, source='demo', demo=True)
        self.assertEqual(scoring.gate_of(demo)[0], '')


if __name__ == '__main__':
    unittest.main()
