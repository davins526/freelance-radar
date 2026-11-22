"""QA D-2, D-4, D-5 and D-3: the gates must not hide a real order, and fixtures must not
depend on a row id.

Every case is a publication snapshot from the production database at the time of the QA
acceptance (t_a1e6b382), so the regression is reproducible without the database. The
``false_gate_sample.json`` fixture is the 26 gated publications QA reviewed; its six
relevant rows are ids 291, 292, 293, 295, 303 and 322.
"""
import json
import unittest

from radar import fixtures, intake, quality, ranking_eval, scoring
from radar.core import normalize_vacancy

# --- D-2: the six false gates named by QA ---------------------------------------------
FALSE_GATES = {
    291: ('Обучение работе в конфигурации 1С:Транспортная логистика, экспедирование и '
          'управление автотранспортом КОРП.',
          'Необходимо провести обучение работе в конфигурации 1С:Транспортная логистика, '
          'экспедирование и управление автотранспортом КОРП, редакция 1.1 (1.1.38.1) блок '
          'логистика. Есть мультимодальные и составные перевозки, в том числе частичная отгрузка.',
          'https://infostart.ru/project/#/orders/2800375', 'infostart', 'other_role'),
    292: ('Восстановить исходный код конфигурации 1С из APK мобильного приложения для ТСД',
          'Есть APK самописного мобильного приложения 1С для терминала сбора данных (ТСД). '
          'Исходная база сборки утеряна. Нужно извлечь из APK конфигурацию и восстановить '
          'исходный код. Приложение собрано «Сборщиком мобильных приложений» 1С.',
          'https://infostart.ru/project/#/orders/2800041', 'infostart', 'not_1c'),
    293: ('Написать обработку трансляции контрагентов и их договоров из уТ11 в справочники '
          'расширения контур логистика.',
          'Написать обработку трансляции контрагентов и их договоров из уТ11 в справочники '
          'расширения контур логистика.',
          'https://infostart.ru/project/#/orders/2797873', 'infostart', 'other_role'),
    295: ('Интеграция ут 10.3.88.3 с облачной онлайн кассой атолл',
          'Необходимо выбивать чек с маркировкой при отгрузке физлицу через реализацию товаров услуг.',
          'https://infostart.ru/project/#/orders/2791254', 'infostart', 'not_1c'),
    303: ('Консультация по комплексной автоматизации.',
          'Клиент: основной вид работы СМР или услуги (аналогичные). Необходимо настроить учёт '
          'в Комплексной автоматизации по статьям расходов таким образом, чтобы затраты '
          'собирались на 20 счёте на НЗП и закрывались при проведении реализации.',
          'https://infostart.ru/project/#/orders/2849735', 'infostart', 'not_1c'),
    322: ('Доработать расширение, наполнение КМ (ЧЗ) расходные накладные',
          'Доработать расширение, наполнение КМ (ЧЗ) расходные накладные Оценка стоимости '
          'работ исполнителями',
          'https://infostart.ru/project/#/orders/2846067', 'telegram', 'not_1c'),
}


def publication(identity, title, description, url, source):
    return normalize_vacancy({'id': identity, 'title': title, 'description': description,
                              'url': url}, source=source)


class FalseGateRegressionTests(unittest.TestCase):
    """D-2: every one of the six publications reaches the feed."""

    def test_each_of_the_six_reaches_the_feed(self):
        for identity, (title, description, url, source, old_gate) in FALSE_GATES.items():
            with self.subTest(identity):
                item = publication(identity, title, description, url, source)
                gate, label = scoring.gate_of(item)
                self.assertEqual(gate, '', f'{identity} всё ещё в {gate}: {label}')
                self.assertIn(old_gate, scoring.GATES, 'фикстура должна хранить прежние ворота')
                feed, audit = scoring.rank([item], now='2026-11-22T06:30:00+00:00')
                self.assertEqual([row['external_id'] for row in feed], [str(identity)])
                self.assertEqual(audit, [])

    def test_the_six_are_labelled_relevant_in_the_qa_sample(self):
        sample = quality.load(quality.FALSE_GATE_FIXTURE)
        relevant = {item['id'] for item in sample['items'] if item['label'] == 1}
        self.assertEqual(relevant, set(FALSE_GATES))

    def test_the_qa_sample_shows_the_false_gate_rate_falling_to_zero(self):
        report = quality.false_gate_report()
        self.assertEqual(report['sample'], 26)
        self.assertEqual((report['false_before'], report['gated_before']), (6, 26))
        self.assertEqual(report['baseline'], 0.2308)
        self.assertAlmostEqual(report['false_gate_rate_before'], 0.2308, places=4)
        self.assertEqual(report['false_after'], 0)
        self.assertEqual(report['false_gate_rate'], 0.0)
        self.assertLess(report['false_gate_rate'], report['false_gate_rate_before'])

    def test_the_quality_report_prints_before_and_after(self):
        text = quality.text_report()
        self.assertIn('ложные ворота: было 6/26 = 0.2308', text)
        self.assertIn('стало 0/20 = 0.0', text)

    def test_source_trust_would_leak_telephony_and_cash_register_work(self):
        # The same infostart feed carries non-1C orders; trusting the source by definition
        # (instead of the text) let them through. Both stay gated.
        cases = {
            306: ('Срочно: скрипт/утилита для массовой пробивки ~10 500 чеков коррекции '
                  '(неприменение ККТ) на Атол Сигма 7Ф',
                  'Нужно массово пробить чеки коррекции типа «неприменение ККТ» по выгрузке '
                  'чеков из ОФД через драйвер Атол (ДТО).'),
            313: ('СофтФон в АльфаАвто 6 - Комплексная настройка телефонии (+возможно '
                  'донастройка Астериска)',
                  'СофтФон (11 лицензий) + Альфа Авто 6, сервер телефонии Астериск, '
                  'IP телефония МГТС + Манго_телеком, IVR меню.'),
        }
        for identity, (title, description) in cases.items():
            with self.subTest(identity):
                item = publication(identity, title, description,
                                   f'https://infostart.ru/project/#/orders/{identity}', 'infostart')
                self.assertEqual(scoring.gate_of(item)[0], 'not_1c')

    def test_a_client_role_does_not_cancel_an_explicit_1c_task(self):
        # QA's list was not exhaustive: the same rule releases these two genuine orders.
        cases = {
            '232': ('Доработка «Запрет продажи алкогольной продукции. Розница 3.0»',
                    'Необходимо доработать «Запрет продажи алкогольной продукции. Розница 3.0». '
                    'Нужно расширение, которое будет контролировать запрет по времени.',
                    'https://infostart.ru/project/#/orders/2846636', ''),
            '244': ('Интеграция 1С:УНФ во Фреше с мессенджером (на базе номера Мегафон) + '
                    'настройка ИИ-ассистента',
                    'Конфигурация: 1С:Управление нашей фирмой (УНФ), редакция 3.0. Платформа: '
                    'Облако 1С:Фреш. Необходимо настроить интеграцию шлюза мессенджера.',
                    'https://infostart.ru/project/#/orders/2827359', ''),
        }
        for identity, (title, description, url, expected) in cases.items():
            with self.subTest(identity):
                item = publication(identity, title, description, url, 'infostart')
                # The infostart collector fills config_names; 232 is «1С:Розница 3.0».
                item['config_names'] = ['1С:Розница 3.0'] if identity == '232' else ['1С:УНФ']
                self.assertEqual(scoring.gate_of(item)[0], expected)

    def test_a_role_in_the_title_still_decides(self):
        # «Бухгалтер — 1С-специалист … с обменом между ними» is a job for an accountant:
        # the task verb is only in the description and describes the client's own work.
        item = publication('155',
                           'Бухгалтер — 1С-специалист или бухгалтер-аналитик с опытом работы '
                           'именно с 1С:ERP 2.5…',
                           '1С-специалист или бухгалтер-аналитик с опытом работы именно с '
                           '1С:ERP 2.5 и КОРП, желательно с обменом между ними; объем: 3-4 дня '
                           'на проект, удаленно — посмотреть конфигурации на тестовой копии.',
                           'https://freelancehunt.com/project/buhgalter/1663850.html', 'openradar')
        self.assertEqual(scoring.gate_of(item)[0], 'other_role')

    def test_a_devops_role_stays_another_competence(self):
        item = publication('258',
                           '1С DevOps-инженер / Интегратор (Внедрение GitLab CI/CD, EDT и SonarQube)',
                           'Мы развиваем крупную дорабатываемую клиент-серверную конфигурацию 1С. '
                           'Ищем эксперта на проект по внедрению GitLab CI/CD, EDT и SonarQube.',
                           'https://infostart.ru/project/#/orders/2807609', 'infostart')
        self.assertEqual(scoring.gate_of(item)[0], 'other_role')


class IntakeAgreesWithScoringTests(unittest.TestCase):
    """D-4: id 323 passed the gates with score 69 and was hidden as `no_signal`."""

    TITLE = 'Доработка отчета "Доходы и расходы организаций"'
    DESCRIPTION = ('Доработка отчета "Доходы и расходы организаций" Оценка стоимости работ '
                   'исполнителями')
    URL = 'https://infostart.ru/project/#/orders/2849818'

    def test_the_origin_link_is_a_work_signal(self):
        hint = intake.signals(self.TITLE, self.DESCRIPTION, 'telegram', self.URL)
        self.assertGreater(hint['priority'], 0)
        self.assertIn('work_signal', hint['reasons'])
        self.assertIn('1c_exchange_origin', hint['reasons'])
        self.assertNotIn('no_work_or_ecosystem_signal', hint['reasons'])
        # Without the origin link the fragment alone carries no 1C signal — the old state.
        bare = intake.signals(self.TITLE, self.DESCRIPTION, 'telegram', '')
        self.assertEqual(bare['priority'], 0)

    def test_the_lead_passes_the_gates_and_gets_an_intake_priority(self):
        item = publication(323, self.TITLE, self.DESCRIPTION, self.URL, 'telegram')
        self.assertEqual(scoring.gate_of(item)[0], '')
        # Tier 3 (not 0): the lead is no longer `no_signal`, so it is eligible for the scan
        # quota / model stage instead of being hidden before either runs.
        self.assertEqual(intake.rank_tier(self.TITLE, self.DESCRIPTION, 'telegram', '',
                                          '', '', None, 69, self.URL), 3)

    def test_a_stale_no_signal_verdict_is_reopened_and_the_lead_reaches_the_feed(self):
        # The stored verdict is written at collection time; a rule fix must repair it,
        # otherwise the same lead stays hidden even though scoring now passes it.
        from radar.storage import Store
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from unittest.mock import patch
        with patch.dict('os.environ', {'RADAR_MVP_ENABLED': '1'}), TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'intake.sqlite3')
            lead_id = store.upsert(publication(323, self.TITLE, self.DESCRIPTION,
                                               self.URL, 'telegram'))[0]
            with store.connect() as con:
                con.execute("UPDATE leads SET intake=? WHERE id=?",
                            ('{"priority": 0, "reasons": ["work_signal"], '
                             '"offer": false, "decision": "no_signal"}', lead_id))
            self.assertEqual([row['id'] for row in store.list(route='feed') or []], [])
            with store.connect() as con:
                self.assertEqual(Store.refresh_intake(con), 1)
                self.assertEqual(Store.refresh_intake(con), 0, 'repair must be idempotent')
            feed = [row['id'] for row in store.list(route='feed') or []]
            self.assertIn(lead_id, feed)
            with store.connect() as con:
                row = con.execute('SELECT intake FROM leads WHERE id=?', (lead_id,)).fetchone()
            self.assertIsNotNone(row)
            stored = json.loads(row[0])
            self.assertEqual(stored['decision'], 'scan_quota')


class KworkLeadGenerationTests(unittest.TestCase):
    """D-5: two of three Kwork rows were client search, not 1C orders."""

    def test_lead_generation_is_gated(self):
        cases = {
            224: ('Поиск клиентов (ИП/ООО) на бухучёт и восстановление',
                  'Я практикующий бухгалтер, веду ИП и ООО. Ищу человека, который поможет '
                  'найти ограниченное количество новых клиентов на бухобслуживание и '
                  'восстановление учёта. Продавать бухгалтерию не нужно.'),
            226: ('Поиск B2B-клиентов на веб-разработку назначение созвоно',
                  'Ищу опытного B2B-менеджера для поиска компаний, которым требуется '
                  'разработка сайтов. Не берем 1С и склады.'),
        }
        for identity, (title, description) in cases.items():
            with self.subTest(identity):
                item = publication(identity, title, description,
                                   f'https://kwork.ru/projects/{identity}', 'kwork')
                self.assertEqual(scoring.gate_of(item)[0], 'leadgen')

    def test_a_real_1c_order_on_kwork_still_passes(self):
        item = publication('225', 'Обмен по API',
                           'Настроить обмен товарами и заказами между 1С:УТ 11 и сайтом, '
                           'выгрузка по API.', 'https://kwork.ru/projects/225', 'kwork')
        self.assertEqual(scoring.gate_of(item)[0], '')

    def test_the_rule_is_scoped_to_kwork(self):
        item = publication('x', 'Поиск клиентов на автоматизацию 1С',
                           'Нужен человек, который найдёт компании для внедрения 1С.',
                           'https://www.fl.ru/projects/1/x.html', 'fl')
        self.assertNotEqual(scoring.gate_of(item)[0], 'leadgen')


class FixtureIdentityTests(unittest.TestCase):
    """D-3: labels follow the publication, not the row id."""

    NAMES = ('ranking_golden.json', 'ranking_holdout.json', 'ranking_pool_labelled.json',
             'source_audit.json', 'ranking_frozen_test.json', 'false_gate_sample.json')

    def test_every_fixture_row_carries_a_verified_stable_key(self):
        for name in self.NAMES:
            with self.subTest(name):
                payload = fixtures.load(name)
                self.assertEqual(fixtures.identity_problems(name, payload['items']), [])
                self.assertEqual(len({item['uid'] for item in payload['items']}),
                                 len(payload['items']))

    def test_uid_is_the_content_hash_not_the_id(self):
        for name in self.NAMES:
            with self.subTest(name):
                for item in fixtures.load(name)['items']:
                    self.assertEqual(item['uid'], fixtures.uid_of(item))
                    self.assertRegex(item['uid'], r'^[a-z0-9_]+:[0-9a-f]{10}$')

    def test_renumbering_the_ids_does_not_move_a_label(self):
        payload = ranking_eval.load_fixture('ranking_golden.json')
        original = ranking_eval.evaluate(payload['items'], payload['now'])
        shifted = [dict(item, id=900000 + index)
                   for index, item in enumerate(reversed(payload['items']))]
        moved = ranking_eval.evaluate(shifted, payload['now'])
        self.assertEqual(original['order'], moved['order'])
        self.assertEqual(original['metrics'], moved['metrics'])
        self.assertEqual(original['scores'], moved['scores'])

    def test_the_holdout_is_all_negative_after_rekeying(self):
        payload = ranking_eval.load_fixture('ranking_holdout.json')
        self.assertEqual(sum(item['label'] for item in payload['items']), 0)
        self.assertEqual(ranking_eval.evaluate(payload['items'], payload['now'])['order'], [])


if __name__ == '__main__':
    unittest.main()
