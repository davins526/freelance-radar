"""Telegram-коллектор: разбор публичного превью на сохранённых страницах, без сети.

Фикстуры сняты 22.11.2026 с ``https://t.me/s/distantwork_ru`` и
``https://t.me/s/freelance_1c_updates`` и обрезаны до нужных сообщений; служебное
сообщение, реклама, вакансия и пост без ссылки добавлены в той же вёрстке, что у
площадки. Страница группы ``freelancer_1C`` снята с ``https://t.me/freelancer_1C``.
"""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import main
from radar import scoring, sources, telegram
from radar.core import normalize_vacancy
from radar.search import DEFAULT_FL_FILTERS, text_matcher
from radar.settings import cloud_allowed
from radar.storage import Store

FIXTURES = Path(__file__).parent / 'fixtures'
MATCH = text_matcher(DEFAULT_FL_FILTERS['required'], '', DEFAULT_FL_FILTERS['exclude'])


def fixture(name):
    return (FIXTURES / name).read_text(encoding='utf-8')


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
        calls.append(request.full_url)
        body = bodies[min(len(calls) - 1, len(bodies) - 1)]
        return FakeResponse(body)

    opener.calls = calls
    return opener


class PreviewParsingTests(unittest.TestCase):
    def setUp(self):
        self.leads, self.stats = telegram.parse_preview(
            fixture('telegram_distantwork.html'), 'distantwork_ru', MATCH)

    def test_post_carries_channel_message_date_and_source_link(self):
        lead = self.leads[0]
        self.assertEqual(lead['source'], 'telegram')
        self.assertEqual(lead['external_id'], 'telegram:distantwork_ru:2731')
        self.assertEqual(lead['published_at'], '2026-11-13T06:26:30+00:00')
        self.assertEqual(lead['url'], 'https://infostart.ru/project/#/orders/2845148')
        self.assertEqual(lead['title'], 'Загрузка вариантов комплектаций через excel в 1С УНФ')
        self.assertEqual((lead['salary_from'], lead['salary_to'], lead['currency']),
                         (10000.0, 10000.0, 'RUB'))
        self.assertIn('Канал: @distantwork_ru', lead['reasons'])
        self.assertIn('Пост: https://t.me/distantwork_ru/2731', lead['reasons'])
        self.assertIn('Первоисточник: infostart.ru (infostart)', lead['reasons'])

    def test_post_without_platform_name_is_kept_by_its_source_link(self):
        # «Доработка «Движение товаров... для ерп уп 2» — платформа названа только
        # конфигурацией; ссылка на биржу 1С делает пост заказом.
        lead = next(item for item in self.leads
                    if item['external_id'] == 'telegram:distantwork_ru:2733')
        self.assertEqual(lead['url'], 'https://infostart.ru/project/#/orders/2845688')
        self.assertEqual(scoring.gate_of(lead)[0], '', 'пост с биржи 1С не должен уходить в «Не 1С»')

    def test_service_message_is_dropped(self):
        self.assertEqual(self.stats['service'], 1)
        ids = {lead['external_id'] for lead in self.leads}
        self.assertNotIn('telegram:distantwork_ru:2737', ids)

    def test_advertisement_vacancy_and_empty_post_are_dropped(self):
        self.assertEqual(self.stats['rejected'].get('advertisement'), 2)
        self.assertEqual(self.stats['rejected'].get('vacancy'), 1)
        self.assertEqual(self.stats['rejected'].get('no_1c'), 1)
        ids = {lead['external_id'] for lead in self.leads}
        for dropped in ('2742', '2753', '2754', '2755'):
            self.assertNotIn(f'telegram:distantwork_ru:{dropped}', ids)

    def test_fragment_is_never_longer_than_500_characters(self):
        leads, _ = telegram.parse_preview(fixture('telegram_freelance1c.html'),
                                          'freelance_1c_updates', MATCH)
        self.assertTrue(leads)
        for lead in leads:
            self.assertLessEqual(len(lead['description']), telegram.FRAGMENT)
            self.assertTrue(lead['description_excerpt'], 'хранится фрагмент, а не полный текст')
        long_post = next(item for item in leads
                         if item['external_id'] == 'telegram:freelance_1c_updates:22682')
        self.assertEqual(len(long_post['description']), 500)

    def test_origin_link_wins_over_autolinked_noise(self):
        leads, _ = telegram.parse_preview(fixture('telegram_freelance1c.html'),
                                          'freelance_1c_updates', MATCH)
        lead = next(item for item in leads
                    if item['external_id'] == 'telegram:freelance_1c_updates:22681')
        self.assertEqual(lead['url'], 'https://www.fl.ru/projects/5529671/ispravit-bazu-dannyih.html')
        self.assertNotIn('2.3.26.24', lead['url'])

    def test_post_without_source_link_falls_back_to_the_post_url(self):
        leads, _ = telegram.parse_preview(fixture('telegram_freelance1c.html'),
                                          'freelance_1c_updates', MATCH)
        lead = next(item for item in leads
                    if item['external_id'] == 'telegram:freelance_1c_updates:22701')
        self.assertEqual(lead['url'], 'https://t.me/freelance_1c_updates/22701')
        self.assertTrue(lead['title'].startswith('Нужен 1С-программист'))

    def test_group_page_has_no_public_preview(self):
        with self.assertRaises(telegram.TelegramError) as caught:
            telegram.parse_preview(fixture('telegram_group.html'), 'freelancer_1C', MATCH)
        self.assertIn('нет публичного превью', str(caught.exception))

    def test_page_before_points_to_the_previous_page(self):
        self.assertEqual(telegram.page_before(fixture('telegram_distantwork.html')), '2731')
        self.assertEqual(telegram.page_before('<html></html>'), '')


class CollectorTests(unittest.TestCase):
    def test_limit_trims_posts_and_stops_pagination(self):
        opener = opener_for([fixture('telegram_distantwork.html')])
        stats = {}
        leads = telegram.collect_telegram(MATCH, opener=opener, pause=lambda _: None,
                                          limit=3, channel_list=['distantwork_ru'], stats=stats)
        self.assertEqual(len(opener.calls), 1, 'при лимите 3 вторая страница не запрашивается')
        self.assertEqual(stats['channels']['distantwork_ru']['posts'], 3)
        self.assertLessEqual(len(leads), 3)

    def test_two_pages_maximum_and_pause_between_requests(self):
        opener = opener_for([fixture('telegram_distantwork.html'),
                             fixture('telegram_page2.html'),
                             fixture('telegram_page2.html')])
        pauses = []
        stats = {}
        leads = telegram.collect_telegram(MATCH, opener=opener, pause=pauses.append,
                                          limit=40, channel_list=['distantwork_ru'], stats=stats)
        self.assertEqual(len(opener.calls), 2, 'не больше двух страниц на канал за прогон')
        self.assertTrue(opener.calls[1].endswith('?before=2731'))
        self.assertEqual(pauses, [telegram.interval()])
        self.assertGreaterEqual(pauses[0], 1.5)
        self.assertEqual(stats['channels']['distantwork_ru']['pages'], 2)
        self.assertEqual(len(leads), 4, 'посты второй страницы добавляются без дублей')

    def test_channel_order_and_total_cap(self):
        single = fixture('telegram_distantwork.html').replace('data-before="2731"', '')
        other = fixture('telegram_freelance1c.html').replace('data-before="22681"', '')
        opener = opener_for([single, other])
        stats = {}
        telegram.collect_telegram(MATCH, opener=opener, pause=lambda _: None, limit=20,
                                  channel_list=['distantwork_ru', 'freelance_1c_updates'],
                                  stats=stats)
        self.assertEqual([call.split('/s/')[1].split('?')[0] for call in opener.calls],
                         ['distantwork_ru', 'freelance_1c_updates'])
        self.assertLessEqual(stats['posts'], telegram.MAX_TOTAL)

    def test_rate_limit_stops_without_bypass(self):
        def opener(request, timeout=None):
            raise HTTPError(request.full_url, 429, 'Too Many Requests', {}, io.BytesIO(b''))

        with self.assertRaises(telegram.TelegramError) as caught:
            telegram.collect_telegram(MATCH, opener=opener, pause=lambda _: None, limit=20,
                                      channel_list=['distantwork_ru', 'freelance_1c_updates'])
        self.assertIn('HTTP 429', str(caught.exception))
        self.assertIn('обход не выполняется', str(caught.exception))

    def test_forbidden_channel_stops_the_run(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            if 'distantwork_ru' in request.full_url:
                raise HTTPError(request.full_url, 403, 'Forbidden', {}, io.BytesIO(b''))
            return FakeResponse(fixture('telegram_freelance1c.html'))

        stats = {}
        with self.assertRaises(telegram.TelegramError) as caught:
            telegram.collect_telegram(MATCH, opener=opener, pause=lambda _: None, limit=20,
                                      channel_list=['distantwork_ru', 'freelance_1c_updates'],
                                      stats=stats)
        self.assertIn('HTTP 403', str(caught.exception))
        self.assertEqual(len(calls), 1, 'после 403 запросы прекращаются, обход не выполняется')
        self.assertIn('HTTP 403', stats['errors']['distantwork_ru'])

    def test_no_network_in_tests(self):
        opener = opener_for([fixture('telegram_distantwork.html')])
        with patch('urllib.request.urlopen', side_effect=AssertionError('network')):
            telegram.collect_telegram(MATCH, opener=opener, pause=lambda _: None, limit=20,
                                      channel_list=['distantwork_ru'])
        self.assertTrue(all(call.startswith('https://t.me/s/') for call in opener.calls))


class ConfigurationTests(unittest.TestCase):
    def test_channels_are_parsed_without_at_and_invalid_names_dropped(self):
        with patch.dict('os.environ', {'RADAR_TELEGRAM_CHANNELS':
                                       '@distantwork_ru, freelance_1c_updates,,плохое имя,9bad'}):
            self.assertEqual(telegram.channels(), ['distantwork_ru', 'freelance_1c_updates'])

    def test_default_channels(self):
        with patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('RADAR_TELEGRAM_CHANNELS', None)
            self.assertEqual(telegram.channels(), ['distantwork_ru', 'freelance_1c_updates'])

    def test_limit_and_interval_are_clamped(self):
        with patch.dict('os.environ', {'RADAR_TELEGRAM_LIMIT': '999',
                                       'RADAR_TELEGRAM_MIN_INTERVAL': '0.1'}):
            self.assertEqual(telegram.post_limit(), telegram.MAX_LIMIT)
            self.assertEqual(telegram.interval(), 1.5)
        with patch.dict('os.environ', {'RADAR_TELEGRAM_LIMIT': 'мусор',
                                       'RADAR_TELEGRAM_MIN_INTERVAL': 'мусор'}):
            self.assertEqual(telegram.post_limit(), telegram.DEFAULT_LIMIT)
            self.assertEqual(telegram.interval(), telegram.DEFAULT_INTERVAL)

    def test_source_status_is_ready_and_explains_the_limits(self):
        status = {item['id']: item for item in sources.source_status()}
        self.assertIn('telegram', status)
        self.assertTrue(status['telegram']['ready'])
        self.assertTrue(status['telegram']['default_selected'])
        self.assertIn('t.me/s/', status['telegram']['note'])
        self.assertIn('фрагмент', status['telegram']['note'])
        self.assertIn('владельца', status['telegram']['note'])


class LeadTests(unittest.TestCase):
    def test_telegram_lead_never_goes_to_cloud_processing(self):
        lead = normalize_vacancy({'id': 'telegram:distantwork_ru:2731', 'name': 'Заказ 1С',
                                  'description': 'доработка', 'alternate_url': ''},
                                 source='telegram')
        self.assertTrue(sources.telegram_lead(lead))
        with patch.dict('os.environ', {'RADAR_CLOUD_SOURCES': 'telegram,fl'}):
            self.assertFalse(cloud_allowed(lead))
            allowed = dict(lead, source='fl')
            self.assertTrue(cloud_allowed(allowed))

    def test_lead_with_telegram_post_link_is_recognised(self):
        lead = {'source': 'manual', 'url': 'https://t.me/freelance_1c_updates/22701'}
        self.assertTrue(sources.telegram_lead(lead))


class StorageTests(unittest.TestCase):
    def store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Store(Path(directory.name) / 'telegram.sqlite3')

    def test_duplicate_by_canonical_source_link_becomes_an_alias(self):
        store = self.store()
        existing = normalize_vacancy({
            'id': '5529671', 'name': 'Исправить базу данных',
            'description': 'Розница 2.3 не запускается, узел РИБ',
            'alternate_url': 'https://www.fl.ru/projects/5529671/ispravit-bazu-dannyih.html',
            'published_at': '2026-11-18T06:00:00+03:00',
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
        }, source='fl')
        store.upsert(existing)
        before = store.count()
        leads, _ = telegram.parse_preview(fixture('telegram_freelance1c.html'),
                                          'freelance_1c_updates', MATCH)
        mirror = next(item for item in leads
                      if item['external_id'] == 'telegram:freelance_1c_updates:22681')
        lead_id, outcome = store.upsert(mirror)
        self.assertEqual(outcome, 'existing', 'заказ уже собран с FL.ru — второй строки нет')
        self.assertEqual(store.count(), before)
        with store.connect() as con:
            alias = con.execute('SELECT lead_id FROM publication_aliases WHERE source=? AND external_id=?',
                                ('telegram', 'telegram:freelance_1c_updates:22681')).fetchone()
        self.assertIsNotNone(alias, 'пост Telegram записан как публикация того же заказа')
        self.assertEqual(alias[0], lead_id)

    def test_repeated_run_adds_nothing(self):
        store = self.store()
        leads, _ = telegram.parse_preview(fixture('telegram_distantwork.html'),
                                          'distantwork_ru', MATCH)
        first = main.save_scan(store, leads)
        second = main.save_scan(store, telegram.parse_preview(
            fixture('telegram_distantwork.html'), 'distantwork_ru', MATCH)[0])
        self.assertEqual((first['added'], first['existing']), (2, 0))
        self.assertEqual((second['added'], second['existing']), (0, 2))
        self.assertEqual(store.count(), 2)

    def test_stored_lead_keeps_channel_post_date_and_origin(self):
        store = self.store()
        leads, _ = telegram.parse_preview(fixture('telegram_distantwork.html'),
                                          'distantwork_ru', MATCH)
        main.save_scan(store, leads)
        with store.connect() as con:
            row = con.execute("SELECT * FROM leads WHERE source='telegram' AND external_id=?",
                              ('telegram:distantwork_ru:2731',)).fetchone()
        self.assertEqual(row['url'], 'https://infostart.ru/project/#/orders/2845148')
        self.assertEqual(row['published_at'], '2026-11-13T06:26:30+00:00')
        self.assertLessEqual(len(row['description']), 500)
        self.assertIn('Канал: @distantwork_ru', row['reasons'])
        self.assertIn('Пост: https://t.me/distantwork_ru/2731', row['reasons'])


if __name__ == '__main__':
    unittest.main()
