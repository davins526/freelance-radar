"""Новые площадки: биржа Инфостарта, проекты Kwork, вакансии Хабра.

Только сохранённые ответы площадок: ни сети, ни БД проекта, ни вызовов моделей.
Фикстуры сняты 22.11.2026 с публичных страниц и обрезаны до нужных полей (данные
заказчиков в них не попадают).
"""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import main
from radar import habr, infostart, kwork, sources
from radar.core import normalize_vacancy
from radar.intake import describe as describe_intake
from radar.search import DEFAULT_FL_FILTERS, text_matcher
from radar.storage import Store

FIXTURES = Path(__file__).parent / 'fixtures'
MATCH = text_matcher(DEFAULT_FL_FILTERS['required'], '', DEFAULT_FL_FILTERS['exclude'])


def fixture(name):
    return (FIXTURES / name).read_text(encoding='utf-8')


def payload(name='infostart_orders.json'):
    return json.loads(fixture(name))


class FakeResponse:
    def __init__(self, body):
        self.body = body.encode('utf-8') if isinstance(body, str) else body

    def read(self, _limit=None):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def opener_for(bodies):
    """Ответы по очереди; запоминает запрошенные адреса."""
    calls = []

    def opener(request, timeout=None):
        calls.append((request.full_url, timeout))
        body = bodies[min(len(calls) - 1, len(bodies) - 1)]
        return FakeResponse(body)

    opener.calls = calls
    return opener


class InfostartTests(unittest.TestCase):
    def test_parses_order_card_budget_date_and_link(self):
        leads = infostart.parse_orders(payload(), MATCH)
        self.assertEqual([lead['external_id'] for lead in leads], ['2852543', '2851354', '2847209'])
        first = leads[0]
        self.assertEqual(first['source'], 'infostart')
        self.assertEqual(first['url'], 'https://infostart.ru/project/#/orders/2852543')
        self.assertEqual(first['published_at'], '2026-11-20T16:07:42+03:00')
        self.assertIsNone(first['salary_from'])
        self.assertIn('Бюджет: по договорённости', first['reasons'])
        self.assertIn('Конкуренция: 5 предложений', first['reasons'])
        self.assertEqual(first['config_names'], ['1С:Зарплата и Управление Персоналом 3.x'])
        paid = leads[1]
        self.assertEqual((paid['salary_from'], paid['salary_to'], paid['currency']), (300000.0, 300000.0, 'RUB'))
        self.assertEqual(paid['config_names'], ['1С:Бухгалтерия 3.0', '1С:Управление торговлей 11',
                                               '1С:Зарплата и Управление Персоналом 3.x'])

    def test_closed_private_and_archived_orders_are_skipped(self):
        ids = {lead['external_id'] for lead in infostart.parse_orders(payload(), MATCH)}
        for skipped in ('2850001', '2850002', '2850004'):
            self.assertNotIn(skipped, ids, 'закрытый, приватный и архивный заказы не предложения работы')
        self.assertNotIn('2850003', ids, 'заказ без признаков 1С отсеян текстовым фильтром')

    def test_page_without_orders_is_not_an_error(self):
        empty = {'data': [], 'meta': {'total': 0, 'per_page': 50, 'current_page': 1, 'last_page': 1}}
        self.assertEqual(infostart.parse_orders(empty, MATCH), [])

    def test_changed_layout_raises_instead_of_silent_zero(self):
        with self.assertRaises(infostart.InfostartError) as caught:
            infostart.parse_orders({'orders': []}, MATCH)
        self.assertIn('формат', str(caught.exception))

    def test_forbidden_response_stops_without_bypass(self):
        def opener(request, timeout=None):
            raise HTTPError(request.full_url, 403, 'Forbidden', {}, io.BytesIO(b''))

        with self.assertRaises(infostart.InfostartError) as caught:
            infostart.collect_infostart(MATCH, opener=opener, pause=lambda _: None)
        self.assertIn('HTTP 403', str(caught.exception))
        self.assertIn('обход не выполняется', str(caught.exception))

    def test_two_pages_maximum_and_pause_between_requests(self):
        page = json.dumps(dict(payload(), meta={'total': 300, 'per_page': 50,
                                                'current_page': 1, 'last_page': 6}))
        opener = opener_for([page, page, page])
        pauses = []
        leads = infostart.collect_infostart(MATCH, opener=opener, pause=pauses.append)
        self.assertEqual(len(opener.calls), 2, 'не больше двух страниц за прогон')
        self.assertEqual(pauses, [infostart.interval()])
        self.assertGreaterEqual(pauses[0], 1.5)
        self.assertEqual(len(leads), 3, 'повтор заказа между страницами не дублируется')

    def test_canonical_link_keeps_the_order_identity(self):
        first = sources.canonical_link('https://infostart.ru/project/#/orders/2852543')
        second = sources.canonical_link('https://infostart.ru/project/#/orders/2852243')
        self.assertNotEqual(first, second, 'hash-маршрут без фрагмента схлопнул бы все заказы в один')
        self.assertIn('2852543', first)
        self.assertTrue(first.startswith('https://infostart.ru/project/orders/'))

    def test_repeated_run_adds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'scan.sqlite3')
            leads = infostart.parse_orders(payload(), MATCH)
            first = main.save_scan(store, leads)
            second = main.save_scan(store, infostart.parse_orders(payload(), MATCH))
            self.assertEqual((first['added'], first['existing']), (3, 0))
            self.assertEqual((second['added'], second['existing']), (0, 3))
            self.assertEqual(store.count(), 3)


class KworkTests(unittest.TestCase):
    def test_parses_project_with_budget_competition_and_deadline(self):
        leads = kwork.parse_projects(fixture('kwork_projects.html'), MATCH)
        self.assertEqual([lead['external_id'] for lead in leads], ['3274745'])
        lead = leads[0]
        self.assertEqual(lead['source'], 'kwork')
        self.assertEqual(lead['url'], 'https://kwork.ru/projects/3274745')
        self.assertEqual((lead['salary_from'], lead['salary_to'], lead['currency']), (8000.0, 24000.0, 'RUB'))
        self.assertEqual(lead['deadline'], '2026-11-24T00:00:07+03:00')
        self.assertIn('Конкуренция: 28 предложений', lead['reasons'])
        self.assertEqual(lead['competition'], 28, 'число предложений хранится отдельно — для метки «успеть сейчас»')
        self.assertEqual(lead['published_at'], '2026-11-21T18:29:52+03:00')

    def test_ukrainian_archived_and_bitrix_projects_are_skipped(self):
        ids = {lead['external_id'] for lead in kwork.parse_projects(fixture('kwork_projects.html'), MATCH)}
        self.assertEqual(ids, {'3274745'},
                         'укр. проект, архив и «1С Битрикс» (исключение оператора) не проходят')

    def test_sales_gig_without_a_1c_task_is_skipped(self):
        ids = {lead['external_id'] for lead in kwork.parse_projects(fixture('kwork_projects.html'), MATCH)}
        self.assertNotIn('3274047', ids, '«поиск клиентов на бухучёт» — продажи, а не 1С-задача')

    def test_missing_state_block_raises(self):
        with self.assertRaises(kwork.KworkError) as caught:
            kwork.parse_projects('<html><body>Проекты</body></html>', MATCH)
        self.assertIn('вёрстку', str(caught.exception))

    def test_state_without_wants_raises(self):
        html = '<script>window.stateData = {"menu": []};</script>'
        with self.assertRaises(kwork.KworkError) as caught:
            kwork.parse_projects(html, MATCH)
        self.assertIn('списка проектов', str(caught.exception))

    def test_collect_uses_one_page_per_query_and_pauses(self):
        html = fixture('kwork_projects.html')
        opener = opener_for([html, html])
        pauses = []
        leads = kwork.collect_kwork(MATCH, opener=opener, pause=pauses.append,
                                    queries=['1С', '1С:Предприятие'])
        self.assertEqual(len(opener.calls), 2, 'по одному запросу на ключевое слово')
        self.assertEqual(pauses, [kwork.interval()], 'пауза между запросами, не перед первым')
        self.assertEqual(len(leads), 1, 'один и тот же проект из двух выдач не дублируется')

    def test_forbidden_response_stops(self):
        def opener(request, timeout=None):
            raise HTTPError(request.full_url, 429, 'Too Many Requests', {}, io.BytesIO(b''))

        with self.assertRaises(kwork.KworkError) as caught:
            kwork.collect_kwork(MATCH, opener=opener, pause=lambda _: None, queries=['1С'])
        self.assertIn('HTTP 429', str(caught.exception))

    def test_kwork_order_already_collected_by_openradar_is_not_duplicated(self):
        """openradar агрегирует Kwork: 11 таких заказов уже в базе."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'scan.sqlite3')
            aggregated = normalize_vacancy({
                'id': '8a3b81d3-3f6f-4307-91bd', 'name': 'Обмен по API',
                'description': 'Обмен с 1С по API, интернет-магазин на OpenCart.',
                'alternate_url': 'https://kwork.ru/projects/3274745',
                'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
            }, source='openradar')
            main.save_scan(store, [aggregated])
            result = main.save_scan(store, kwork.parse_projects(fixture('kwork_projects.html'), MATCH))
            self.assertEqual((result['added'], result['existing']), (0, 1))
            self.assertEqual(store.count(), 1)


class HabrCareerTests(unittest.TestCase):
    def test_vacancy_is_marked_as_vacancy(self):
        leads = habr.parse_vacancies(fixture('habr_vacancies.html'), MATCH)
        self.assertEqual([lead['external_id'] for lead in leads], ['1000166519', '1000168003'])
        lead = leads[0]
        self.assertEqual(lead['source'], 'habr_career')
        self.assertEqual(lead['employment'], 'Вакансия (штат)')
        self.assertIn('Вакансия, а не заказ', lead['reasons'])
        self.assertEqual(lead['url'], 'https://career.habr.com/vacancies/1000166519')
        self.assertEqual(lead['published_at'], '2026-11-17T14:27:02+03:00')
        self.assertEqual((lead['salary_from'], lead['salary_to']), (70000, 104000))
        self.assertEqual(lead['employer'], 'Aston')

    def test_changed_layout_raises(self):
        with self.assertRaises(habr.HabrError) as caught:
            habr.parse_vacancies('<html><body>Нет вакансий</body></html>', MATCH)
        self.assertIn('карточек', str(caught.exception))


class RegistryTests(unittest.TestCase):
    def test_source_status_reports_new_platforms_honestly(self):
        status = {item['id']: item for item in sources.source_status()}
        for source in ('infostart', 'kwork', 'habr_career'):
            self.assertIn(source, status)
            self.assertTrue(status[source]['note'], f'{source}: примечание обязательно')
        self.assertTrue(status['infostart']['ready'])
        self.assertTrue(status['infostart']['default_selected'])
        self.assertTrue(status['infostart']['profile'])
        self.assertTrue(status['kwork']['ready'])
        self.assertTrue(status['kwork']['default_selected'])
        self.assertFalse(status['habr_career']['default_selected'],
                         'вакансии не собираются по умолчанию')
        self.assertIn('вакансии', status['habr_career']['note'])

    def test_infostart_gets_a_profile_quota(self):
        self.assertGreaterEqual(sources.scan_quota('infostart', 10), 60)
        self.assertEqual(sources.scan_quota('kwork', 10), 10)

    def test_collect_routes_to_the_new_collectors(self):
        options = sources.search_inputs({'limit': 5})
        with patch.object(sources, 'collect_infostart', return_value=[]) as collector:
            self.assertEqual(list(sources.collect('infostart', options)), [])
            collector.assert_called_once_with(options.match)
        with patch.object(sources, 'collect_kwork', return_value=[]) as collector:
            self.assertEqual(list(sources.collect('kwork', options)), [])
            collector.assert_called_once_with(options.match)


class RunBudgetTests(unittest.TestCase):
    def test_budget_counts_only_new_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'budget.sqlite3')
            leads = infostart.parse_orders(payload(), MATCH)
            main.save_scan(store, leads[:1])
            budget = main.ScanBudget(2)
            result = main.save_scan(store, leads, budget=budget)
            self.assertEqual(result['added'], 2, 'два свободных слота, повтор не тратит бюджет')
            self.assertEqual(result.get('skipped', 0), 0)
            self.assertEqual(budget.used(), 2)
            self.assertEqual(store.count(), 3)

    def test_over_budget_leads_are_not_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'budget.sqlite3')
            leads = infostart.parse_orders(payload(), MATCH)
            result = main.save_scan(store, leads, budget=main.ScanBudget(1))
            self.assertEqual((result['added'], result['skipped']), (1, 2))
            self.assertEqual(store.count(), 1, 'сверх бюджета прогон не пишет в базу')

    def test_quota_is_held_only_by_new_leads_and_releases_deferred(self):
        """Слот квоты источника занимает только новый лид.

        Раньше квота считала всех кандидатов окна, включая повторы: на большой площадке
        первые N слотов занимали уже известные заказы, а новые со старых страниц получали
        `scan_quota` и в очередь не попадали никогда. Повторный прогон повторял то же
        распределение. Теперь повтор возвращает слот, поэтому отложенные ранее новые лиды
        получают очередь, а уже стоящие в очереди не дублируются.
        """
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'quota.sqlite3')
            leads = infostart.parse_orders(payload(), MATCH)
            options = sources.search_inputs({'limit': 30})
            hints = [dict(lead, intake=describe_intake(lead, options)) for lead in leads]
            with patch('main.flag', side_effect=lambda name, default=False: name == 'RADAR_MVP_ENABLED'):
                # Первый заказ уже в базе и уже в очереди: повтор не должен занимать слот.
                main.save_scan(store, hints[:1], auto_pipeline=True, quota=1)
                first = main.save_scan(store, hints, quota=1)
                second = main.save_scan(store, hints, quota=1)
            self.assertEqual([first[key] for key in ('added', 'queued', 'deferred')], [2, 1, 1],
                             'повтор не занимает слот: два новых лида сохранены, один поставлен в очередь')
            self.assertEqual([second[key] for key in ('added', 'queued', 'deferred')], [0, 1, 0],
                             'повторный прогон ставит в очередь отложенный лид и ничего лишнего')
            self.assertEqual(len(store.jobs()), 3, 'по одному заданию на лид, без дублей')
            def decision(row):
                intake = row.get('intake')
                return intake.get('decision') if isinstance(intake, dict) else ''
            deferred = [row for row in store.list() if decision(row) == 'scan_quota']
            self.assertEqual(deferred, [], 'ни один лид не остался «сверх лимита очереди»')


if __name__ == '__main__':
    unittest.main()
