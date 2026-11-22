import unittest
from radar.core import normalize_vacancy, plain_text, configuration_kind
from radar import reply


def sample(name='Задача по 1С', description='', **extra):
    return {'id':'1', 'name':name, 'description':description, 'employer':{'name':'Компания'}, **extra}


class CoreTests(unittest.TestCase):
    def test_plain_text_removes_tags_and_scripts(self):
        self.assertEqual(plain_text('<p>Привет<br>мир</p><script>alert(1)</script>'), 'Привет мир')

    def test_plain_text_entities(self):
        self.assertEqual(plain_text('БП &amp; УТ'), 'БП & УТ')

    def test_bp_recognition(self):
        x=normalize_vacancy(sample('1С:Бухгалтерия предприятия 3.0', 'Написать внешнюю обработку'))
        self.assertIn('БП',x['config_names'])

    def test_jkh_recognition(self):
        x=normalize_vacancy(sample('Проект ЖКХ', 'РКБ расчёт квартплаты'))
        self.assertIn('РКБ / ЖКХ',x['config_names'])

    def test_erp_recognition(self):
        x=normalize_vacancy(sample('Программист 1С:ERP', 'Внедрение ERP'))
        self.assertIn('ERP', x['config_names'])

    def test_ut_recognition(self):
        x=normalize_vacancy(sample('1С:Управление торговлей 11'))
        self.assertIn('УТ',x['config_names'])

    def test_custom_conf_identification(self):
        x=normalize_vacancy(sample(description='Самописная конфигурация 1С, нет документации'))
        self.assertTrue(x['config_kind'].startswith('Самописная'))
        self.assertEqual(x['complexity'], 'Требует диагностики')

    def test_modified_typical(self):
        self.assertEqual(configuration_kind('Типовая с доработками'), 'Типовая с доработками (по тексту)')

    def test_typical(self):
        self.assertEqual(configuration_kind('Чистая типовая конфигурация'), 'Типовая (по тексту)')

    def test_unknown_not_assumed_typical(self):
        x=normalize_vacancy(sample(name='1С:Бухгалтерия'))
        self.assertEqual(x['config_kind'], 'Не определено')

    def test_fulltime_lower_score(self):
        a=normalize_vacancy(sample(name='1С разработчик',description='Проектная работа, внешняя обработка'))
        b=normalize_vacancy(sample(name='1С разработчик',description='Полный рабочий день, в офисе'))
        self.assertGreater(a['score'], b['score'])

    def test_no_promise_of_easy(self):
        x=normalize_vacancy(sample(name='1С интеграция ERP',description='Самописная конфигурация'))
        self.assertEqual(x['complexity'], 'Требует диагностики')
        self.assertTrue(x['risks'])

    def test_clamped(self):
        x=normalize_vacancy(sample('Разовая задача 1С ЖКХ БП 3.0', 'Внешняя обработка, проектная подработка'))
        self.assertTrue(0<=x['score']<=100)

    def test_empty_snippet_no_crash(self):
        x=normalize_vacancy({'id':42,'name':'1С', 'snippet':{'requirement':'Работа с БП'}})
        self.assertIn('БП',x['config_names'])

    def test_generated_reply_no_invented_employer(self):
        x=normalize_vacancy(sample(name='1С обработка',description='разовая задача'))
        self.assertIn('Здравствуйте',x['reply'])
        # Отклик ссылается на задачу, а не на «увидел ваше объявление»: это признак
        # массовой рассылки, который запрещён критериями приёмки (radar/reply.py).
        self.assertNotIn('Увидел ваше объявление',x['reply'])
        self.assertEqual(reply.lint(x['reply']), [])
        self.assertIn('1С обработка', x['reply'])
        self.assertIn('Не',x['config_kind'])

    def test_generic_project_uses_generic_assessment(self):
        lead = normalize_vacancy(sample('Лендинг для 1С-Битрикс', 'Небольшая разовая задача'))
        self.assertGreaterEqual(lead['score'], 60)
        self.assertEqual(lead['config_names'], [])
        self.assertIn('небольшого объёма', ' '.join(lead['reasons']))
        self.assertNotIn('конфигурац', ' '.join(lead['questions'] + lead['risks']).lower())
        self.assertNotIn('Занимаюсь разработкой', lead['reply'])


if __name__=='__main__':unittest.main()
