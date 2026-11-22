import io
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen, Request
from main import build_handler, search_sources
from radar.core import normalize_vacancy
from radar.sources import SourceError
from radar.storage import Store

class TestClient:
    def collect(self,queries,limit_per_query,max_details):
        return [{'id':'001','name':'1С:Бухгалтерия — разовая задача', 'description':'Нужна внешняя обработка для загрузки Excel', 'employer':{'name':'Фирма'}, 'alternate_url':'https://hh.ru/vacancy/001'}]

class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory()
        cls.store=Store(Path(cls.temp.name)/'test.sqlite3')
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),build_handler(cls.store,client_factory=lambda: TestClient()))
        cls.url='http://127.0.0.1:'+str(cls.server.server_port)
        cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True)
        cls.thread.start()
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close();cls.thread.join(3);cls.temp.cleanup()
    def get(self,path):
        with urlopen(self.url+path,timeout=4) as r:return r.status,r.read().decode('utf-8'),r.headers
    def post(self,path,data):
        req=Request(self.url+path, data=json.dumps(data,ensure_ascii=False).encode(),headers={'Content-Type':'application/json'},method='POST')
        with urlopen(req,timeout=4) as r:return r.status,json.load(r)
    def test_01_health(self):
        s,data,_=self.get('/api/health');self.assertEqual(s,200);self.assertTrue(json.loads(data)['ok'])

    def test_version_matches_version_file(self):
        version_file=(Path(__file__).resolve().parent.parent/'VERSION.txt').read_text(encoding='utf-8-sig')
        expected=version_file.splitlines()[0].split()[2]
        s,data,_=self.get('/api/health')
        self.assertEqual(s,200);self.assertEqual(json.loads(data)['version'],expected)
        s,data,_=self.get('/api/v1/docs')
        self.assertEqual(s,200);self.assertEqual(json.loads(data)['version'],expected)

    def test_intelligence_runs_endpoint_returns_audit_trail(self):
        lead_id,_=self.store.upsert(normalize_vacancy({'id':'intel-api','title':'Доработка 1С:ЖКХ',
                                                       'description':'Добавить колонку'},source='manual'))
        self.store.record_intelligence_run(lead_id=lead_id,stage='qualify',model='typesafe/jev-1.14',
            prompt_version='jev-commercial/1',source_hash='a'*64,raw={'answers':{}},
            structured={'nature':'CLIENT_PROJECT'},usage={'input_tokens':10,'output_tokens':5},duration_ms=100)
        s,data,_=self.get(f'/api/v1/leads/{lead_id}/intelligence')
        items=json.loads(data)['items']
        self.assertEqual((s,len(items)),(200,1))
        self.assertEqual(items[0]['prompt_version'],'jev-commercial/1')
        self.assertEqual(items[0]['structured']['nature'],'CLIENT_PROJECT')
        self.assertEqual(items[0]['prompt_tokens'],10)
        with self.assertRaises(HTTPError) as error:
            self.get('/api/v1/leads/999999/intelligence')
        self.assertEqual(error.exception.code,404)

    def test_marketplace_search_deduplicates_and_filters_orders(self):
        open_path = '/freelance/1s-programmirovanie-83/pechatnaya-forma-80001/'
        closed_path = '/freelance/1s-programmirovanie-83/zakrytaya-80002/'
        html = f'''<article><h2><a href="{open_path}">Печатная форма 1С</a></h2>
          <span class="text-green-600">300<!-- --> $</span><p>Доработать печатную форму БП</p>
          <span>20.11.2026</span></article>
          <article><h2><a href="{closed_path}">Закрытая задача 1С</a></h2>
          <span>закрыт</span></article>'''.encode()
        yellow = {'results': [{'code':'Y80001','title':'Выгрузка отчёта',
                               'description':'Внешняя обработка БП','price':'5000.50'}], 'total':1}
        radar = [{'id':'80001-copy','type':'gig','title':'Печатная форма 1С',
                  'text':'Нужен отчёт', 'canonicalUrl':f'https://weblancer.net{open_path}?utm_source=test'},
                 {'id':'80001-job','type':'job','title':'1С разработчик',
                  'url':'https://example.org/full-time-80001'}]

        def market_api(request, timeout):
            host = urlsplit(request.full_url).hostname
            if host == 'yellowhub.ru':
                self.assertEqual(request.get_header('Authorization'), 'Bearer test-only')
            return io.BytesIO(json.dumps(yellow if host == 'yellowhub.ru' else radar).encode())

        with patch.dict(os.environ, {'YELLOWHUB_API_KEY':'test-only'}), \
             patch('radar.marketplaces.urlopen', return_value=io.BytesIO(html)), \
             patch('radar.sources.urlopen', side_effect=market_api):
            _, result = self.post('/api/v1/import/search', {'sources':['openradar','weblancer','yellowhub']})
        self.assertEqual([row.get('scanned') for row in result['items']], [1, 1, 1])
        rows = json.loads(self.get('/api/v1/leads?source=weblancer&project=orders')[1])['items']
        lead, = rows
        self.assertEqual((lead['salary_from'], lead['currency'], lead['published_at']), (300, 'USD', '2026-11-20'))
        self.assertEqual(json.loads(self.get('/api/v1/leads?source=openradar')[1])['items'], [])
        lead, = json.loads(self.get('/api/v1/leads?source=yellowhub')[1])['items']
        self.assertEqual((lead['salary_from'], lead['url']), (5000.50, 'https://yellowhub.ru/orders/Y80001/'))

    def test_manual_marketplace_source_and_duplicate(self):
        data = {'title':'Форма 1С', 'description':'Нужна печатная форма',
                'url':'https://kwork.ru/projects/73123/'}
        status, first = self.post('/api/leads/import', data)
        self.assertEqual((status, first['lead']['source']), (201, 'kwork'))
        status, duplicate = self.post('/api/leads/import', {**data, 'url':data['url']+'?utm_source=test'})
        self.assertEqual((status, duplicate['id']), (200, first['id']))

    def test_freelance_ru_search_reads_public_orders(self):
        html = '''<form id="taskFeedForm"><article class="task-card">
          <a href="/task/view/73124">Выгрузка из 1С</a>
          <p class="task-card__desc">Внешний отчёт для БП...</p>
          <div class="task-card__budget"><span>7 000 &#8381;</span> <span>/ заказ</span></div>
          </article></form>'''.encode()

        attempts = []

        def market_page(request, timeout):
            self.assertEqual(parse_qs(urlsplit(request.full_url).query)['q'], ['1С'])
            attempts.append(timeout)
            if len(attempts) == 1:
                raise TimeoutError('read timed out')
            return io.BytesIO(html)

        with patch('radar.marketplaces.urlopen', side_effect=market_page):
            _, result = self.post('/api/v1/import/search', {'sources':['freelance_ru']})
        self.assertEqual(result['items'][0]['added'], 1)
        self.assertEqual(attempts, [8, 12])
        lead, = json.loads(self.get('/api/v1/leads?source=freelance_ru&project=orders')[1])['items']
        self.assertEqual((lead['salary_from'], lead['currency']), (7000, 'RUB'))
        self.assertTrue(lead['description_excerpt'])

    def test_chat_uses_authoritative_lead_fields(self):
        _, imported = self.post('/api/leads/import', {
            'title':'Чат: реальное название', 'description':'Доработка 1С:Управление торговлей — обмен с сайтом',
            'url':'https://fl.ru/projects/73130'})
        lead_id = imported['id']
        reply = {'answer':'Подборка', 'recommendations':[
            {'id':lead_id,'reason':'Подходит','title':'Выдуманное название','salary_from':999},
            {'id':-1,'reason':'Не существует'}]}
        with patch.dict(os.environ, {'RADAR_CLOUD_SOURCES':'fl,manual,1clancer,kwork'}), \
             patch('main.CloudAnalyzer.from_environment') as factory:
            factory.return_value.chat.return_value = json.dumps(reply)
            _, result = self.post('/api/v1/chat', {'messages':['Топ заказов']})
        card, = result['recommendations']
        self.assertEqual((card['id'],card['title'],card['salary_from']), (lead_id,'Чат: реальное название',None))

    def test_chat_recovers_numbered_markdown_recommendations(self):
        _, imported = self.post('/api/leads/import', {
            'title':'Доработать ОСВ', 'description':'Обмен товарами с 1С:Управление торговлей',
            'url':'https://fl.ru/projects/73132'})
        with patch.dict(os.environ, {'RADAR_CLOUD_SOURCES':'fl,manual,1clancer,kwork'}), \
             patch('main.CloudAnalyzer.from_environment') as factory:
            factory.return_value.chat.return_value = (
                f"Топ заказов\n\n**1. id {imported['id']} — score 82** — ОСВ\n"
                "Подходит по навыкам.\nhttps://example.org/fictional")
            _, result = self.post('/api/v1/chat', {'messages':['Топ 5']})
        card, = result['recommendations']
        self.assertEqual((card['title'], card['reason']), ('Доработать ОСВ','Подходит по навыкам.'))
        self.assertNotIn('**', result['answer'])

    def test_chat_empty_selection_names_the_reason_without_a_model_call(self):
        self.post('/api/leads/import', {'title':'Пустая выборка 1С', 'description':'Доработка 1С:Управление торговлей',
                                        'url':'https://fl.ru/projects/73134'})
        with patch.dict(os.environ, {'RADAR_CLOUD_SOURCES':''}), \
             patch('main.CloudAnalyzer.from_environment') as factory:
            _, result = self.post('/api/v1/chat', {'messages':['Топ заказов']})
        factory.assert_not_called()
        self.assertEqual(result['recommendations'], [])
        self.assertEqual(result['notice'], 'sources')
        self.assertIn('RADAR_CLOUD_SOURCES', result['answer'])

    def test_chat_provider_error_is_its_own_message(self):
        from radar.transport import ProviderError
        self.post('/api/leads/import', {'title':'Сбой модели 1С', 'description':'Доработка 1С:Управление торговлей',
                                        'url':'https://fl.ru/projects/73135'})
        with patch.dict(os.environ, {'RADAR_CLOUD_SOURCES':'fl,manual,1clancer,kwork'}), \
             patch('main.CloudAnalyzer.from_environment') as factory:
            factory.return_value.chat.side_effect = ProviderError('провайдер недоступен', status=503)
            _, result = self.post('/api/v1/chat', {'messages':['Топ заказов']})
        self.assertEqual(result['notice'], 'provider_error')
        self.assertEqual(result['recommendations'], [])
        self.assertIn('Модель не ответила', result['answer'])
        self.assertIn('провайдер недоступен', result['answer'])

    def test_numbered_titles_and_links_without_ids(self):
        self.post('/api/leads/import', {'title':'Доработать ОСВ', 'description':'Обмен с 1С:Управление торговлей',
                                        'url':'https://1clancer.ru/task/79712'})
        self.post('/api/leads/import', {'title':'Изменить форму', 'description':'Правки обработки 1С:Управление торговлей',
                                        'url':'https://fl.ru/projects/73133'})
        response = ('Привет! Топ-2\n\n**1. ОСВ — 82, 1clancer**\nПодходит.\n'
                    'https://1clancer.ru/task/79712\n\n**2. Изменить форму — 72, fl.ru**\nОписание')
        with patch.dict(os.environ, {'RADAR_CLOUD_SOURCES':'fl,manual,1clancer,kwork'}), \
             patch('main.CloudAnalyzer.from_environment') as factory:
            factory.return_value.chat.return_value = response
            _, result = self.post('/api/v1/chat', {'messages':['Топ 2']})
        self.assertEqual([c['title'] for c in result['recommendations']], ['Доработать ОСВ','Изменить форму'])
        self.assertNotIn('**', result['answer'])

    def test_analysis_and_consultation_route_to_separate_models(self):
        _, imported = self.post('/api/leads/import', {'title':'Отчёт 1С', 'description':'Загрузка из Excel'})
        lead_id = imported['id']
        calls = []

        def model_response(request, timeout):
            payload = json.loads(request.data)
            calls.append((request.full_url, request.get_header('Authorization'), payload['model']))
            content = '{"summary":"Нужна обработка"}' if len(calls) == 1 else 'Уточните версию 1С.'
            return io.BytesIO(json.dumps({'choices':[{'message':{'content':content}}]}).encode())

        with patch.dict(os.environ, {'PLUSVIBE_API_KEY':'sk-pv-test', 'OPENROUTER_API_KEY':'test-only',
                                     'PLUSVIBE_ANALYSIS_MODEL':'deepseek-v4-flash-0731:free',
                                     'PLUSVIBE_CONSULT_MODEL':'minimax-m2.7:free'}), \
             patch('radar.ai.urlopen', side_effect=model_response):
            status = json.loads(self.get('/api/ai/status')[1])
            self.post(f'/api/leads/{lead_id}/analyze', {})
            _, consult = self.post(f'/api/v1/leads/{lead_id}/consult', {'question':'Что уточнить?'})
        self.assertEqual(status, {'provider':'PlusVibe', 'enabled':True, 'model':'deepseek-v4-flash-0731:free',
                                  'consult_model':'minimax-m2.7:free'})
        self.assertEqual(calls, [('https://plusvibeapi.ru/v1/chat/completions','Bearer sk-pv-test',model)
                                 for model in ('deepseek-v4-flash-0731:free','minimax-m2.7:free')])
        self.assertEqual(consult, {'answer':'Уточните версию 1С.', 'model':'minimax-m2.7:free'})
    def test_02_static_ui(self):
        for path,word in [('/', 'на радаре.'),('/static/app.js','openLead'),('/static/styles.css','Bounded-Black.ttf'),('/static/radar.svg','<svg')]:
            s,data,_=self.get(path);self.assertEqual(s,200);self.assertIn(word,data)

    def test_local_display_font(self):
        import struct
        with urlopen(self.url+'/static/fonts/Bounded-Black.ttf',timeout=4) as response:
            self.assertEqual(response.status,200)
            self.assertEqual(response.headers.get_content_type(),'font/ttf')
            raw=response.read()
        self.assertEqual(raw[:4],b'\x00\x01\x00\x00')
        words=struct.iter_unpack('>I',raw+b'\0'*(-len(raw)%4))
        self.assertEqual(sum(word for (word,) in words) & 0xffffffff,0xb1b0afba)
    def test_03_scan_mock_hh(self):
        status,data=self.post('/api/scan',{'queries':['1С'],'limit':5})
        self.assertEqual(status,200);self.assertEqual(data['scanned'],1)
        self.assertEqual(self.store.count(),1)
        self.post('/api/scan',{'queries':['1С'],'limit':5})
        self.assertEqual(self.store.count(),1)
    def test_04_filters(self):
        data=json.loads(self.get('/api/leads?config=%D0%91%D0%9F')[1])
        self.assertEqual(len(data['items']),1)
    def test_05_status_favorite(self):
        lid=self.store.list()[0]['id']
        self.post(f'/api/leads/{lid}/status',{'value':'applied'})
        self.post(f'/api/leads/{lid}/favorite',{'value':True})
        lead=json.loads(self.get(f'/api/leads/{lid}')[1]);self.assertEqual(lead['status'],'applied');self.assertTrue(lead['favorite'])
    def test_06_import_manual(self):
        s,data=self.post('/api/leads/import',{'title':'1С РКБ','description':'Разовая обработка ЖКХ', 'employer':'ООО Тест'})
        self.assertEqual(s,201)
        self.assertEqual(data['lead']['source'],'manual')
    def test_07_export(self):
        s,text,headers=self.get('/api/export.csv')
        self.assertEqual(s,200);self.assertIn('radar-project-leads.csv',headers['Content-Disposition']);self.assertIn('ООО Тест',text)
        s,text,headers=self.get('/api/export.json');self.assertEqual(s,200);self.assertIsInstance(json.loads(text),list)
    def test_08_demo_workflow(self):
        self.post('/api/demo/seed',{})
        self.assertEqual(self.store.stats()['demo'],6)
        self.post('/api/demo/clear',{})
        self.assertEqual(self.store.stats()['demo'],0)
    def test_09_bad_status(self):
        lid=self.store.list()[0]['id']
        with self.assertRaises(HTTPError) as ctx: self.post(f'/api/leads/{lid}/status',{'value':'DROP TABLE leads'})
        self.assertEqual(ctx.exception.code,400)
    def test_10_bad_url(self):
        with self.assertRaises(HTTPError) as ctx:self.post('/api/leads/import',{'title':'A','description':'B','url':'javascript:alert(1)'})
        self.assertEqual(ctx.exception.code,400)

    def test_fl_rss_import_filters_repeat_and_keep_crm_state(self):
        xml = '''<rss version="2.0"><channel>
          <item><title>1C:БП — отчёт (Бюджет: 12 500 ₽)</title>
            <description><![CDATA[Нужна <b>выгрузка</b> в Excel.]]></description>
            <link>https://www.fl.ru/projects/912/radar-test.html</link>
            <pubDate>Fri, 20 Nov 2026 12:00:00 +0300</pubDate></item>
          <item><title>1С:БП — отчёт (Бюджет: 12 500 ₽)</title>
            <link>https://fl.ru/projects/912/duplicate.html</link></item>
          <item><title>1С:БП и Битрикс24 (Бюджет: 20 000 ₽)</title>
            <link>https://www.fl.ru/projects/913/bitrix.html</link></item>
          <item><title>1С:БП — форма (Бюджет: 500 ₽)</title>
            <link>https://www.fl.ru/projects/914/low-budget.html</link></item>
          <item><title>1С:БП — без цены</title>
            <link>https://www.fl.ru/projects/915/no-budget.html</link></item>
        </channel></rss>'''
        options = {'filters': {'required':'1С', 'any':'БП, РКБ', 'min_budget':1000}, 'auto_pipeline':True}
        with patch('radar.rss.urlopen', side_effect=lambda *_args, **_kwargs: io.BytesIO(xml.encode())):
            _, first = self.post('/api/v1/import/fl', options)
            self.assertEqual(first, {'scanned':1, 'added':1, 'updated':0, 'existing':0})
            query = urlencode({'source':'fl', 'project':1, 'q':'ОТЧЕТ', 'config':'БП', 'limit':1})
            result = json.loads(self.get('/api/v1/leads?' + query)[1])
            self.assertFalse(result['has_more'])
            lead, = result['items']
            self.assertEqual(lead['description'], 'Нужна выгрузка в Excel.')
            self.assertEqual(lead['salary_from'], 12500)
            self.assertEqual(lead['published_at'], '2026-11-20T09:00:00+00:00')
            self.post(f'/api/leads/{lead["id"]}/favorite', {'value':True})
            _, repeated = self.post('/api/v1/import/fl', options)
            self.assertEqual(repeated, {'scanned':1, 'added':0, 'updated':0, 'existing':1})
            xml = xml.replace('в Excel.', 'в CSV.')
            _, updated = self.post('/api/v1/import/fl', options)
            self.assertEqual(updated, {'scanned':1, 'added':0, 'updated':1, 'existing':0})
            self.assertTrue(self.store.get(lead['id'])['favorite'])

    def test_fl_rss_rejects_non_feed_response(self):
        with patch('radar.rss.urlopen', return_value=io.BytesIO(b'<html>offline</html>')):
            with self.assertRaises(HTTPError) as ctx:
                self.post('/api/v1/import/fl', {})
            with ctx.exception as response:
                self.assertEqual(response.code, 502)
                self.assertIn('FL.ru', json.load(response)['error'])

    def test_multi_source_search_preserves_success_and_filters_small_orders(self):
        xml = '''<rss><channel><item><title>БП — печатная форма</title>
        <description>Добавить два поля</description><link>https://1clancer.ru/offer/taskId=90001</link>
        <pubDate>Fri, 20 Nov 2026 12:00:00 +0300</pubDate></item></channel></rss>'''

        def fake_rss(request, timeout):
            if urlsplit(request.full_url).hostname == '1clancer.ru':
                return io.BytesIO(xml.encode())
            raise HTTPError(request.full_url, 503, 'unavailable', {}, None)

        data = {'sources':['fl', '1clancer'], 'filters':{'small_only':True}}
        with patch('radar.rss.urlopen', side_effect=fake_rss):
            _, result = self.post('/api/v1/import/search', data)
            self.assertIn('503', result['items'][0]['error'])
            self.assertEqual(result['items'][1]['added'], 1)
            _, repeat = self.post('/api/v1/import/search', data)
            self.assertEqual(repeat['items'][1]['existing'], 1)

        lead, = json.loads(self.get('/api/v1/leads?source=1clancer&project=small')[1])['items']
        self.assertEqual(lead['url'], 'https://1clancer.ru/task/90001')
        self.assertIsNone(lead['salary_from'])

    def test_multi_source_search_queues_fast_source_before_slow_source_finishes(self):
        slow_started = threading.Event()
        release_slow = threading.Event()
        queued = threading.Event()
        lead = normalize_vacancy({'id': 'progress-test', 'name': 'Отчёт 1С'}, source='1clancer')

        def collect(source, *_):
            if source == 'fl':
                slow_started.set()
                if not release_slow.wait(5):
                    raise AssertionError('Blocked collector was not released')
                raise SourceError('FL.ru: источник недоступен')
            return [lead]

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'progress.sqlite3')
            upsert = store.upsert

            def notify_after_queue(*args, **kwargs):
                result = upsert(*args, **kwargs)
                queued.set()
                return result

            with patch('radar.sources.collect', side_effect=collect), \
                 patch('main.cloud_configuration', return_value=(None, '')), \
                 patch.object(store, 'upsert', side_effect=notify_after_queue), \
                 ThreadPoolExecutor(max_workers=1) as pool:
                scan = pool.submit(search_sources, store, {'sources': ['fl', '1clancer'], 'auto_pipeline': True})
                try:
                    self.assertTrue(slow_started.wait(2))
                    self.assertTrue(queued.wait(2), 'Fast source is stuck behind the slow source')
                    self.assertFalse(scan.done())
                    saved, = store.list()
                    self.assertEqual(saved['external_id'], lead['external_id'])
                    job, = store.jobs()
                    self.assertEqual((job['lead_id'], job['stage'], job['status']), (saved['id'], 'analyze', 'queued'))
                finally:
                    release_slow.set()
                result = scan.result(timeout=3)
                self.assertEqual(result['items'], [
                    {'source': 'fl', 'error': 'FL.ru: источник недоступен'},
                    {'source': '1clancer', 'scanned': 1, 'added': 1, 'updated': 0, 'existing': 0},
                ])
                self.assertEqual(result['new_leads'], 1)

    def test_freelancehunt_open_projects_and_budget_currency(self):
        def project(id_, amount, currency, status=11):
            return {'id':id_, 'attributes':{'name':'Доработка отчёта 1С', 'status':{'id':status},
                                          'budget':{'amount':amount, 'currency':currency}},
                    'links':{'self':{'web':f'https://freelancehunt.com/project/report/{id_}.html'}}}

        def fake_api(request, timeout):
            page = parse_qs(urlsplit(request.full_url).query)['page[number]'][0]
            if page == '1':
                result = {'data':[project(90100, 30000, 'UAH'), project(90101, 300, 'USD')],
                          'links':{'next':'https://api.freelancehunt.com/v2/projects?page[number]=2'}}
            else:
                result = {'data':[project(90102, 3000, 'UAH'), project(90103, 3000, 'UAH', 21)], 'links':{}}
            return io.BytesIO(json.dumps(result).encode())

        with patch('radar.sources.urlopen', side_effect=fake_api):
            _, result = self.post('/api/v1/import/search', {'sources':['freelancehunt'],
                                  'filters':{'min_budget':500, 'max_budget':5000, 'currency':'UAH'}})
        self.assertEqual(result['items'][0]['added'], 1)
        lead, = json.loads(self.get('/api/v1/leads?source=freelancehunt')[1])['items']
        self.assertEqual(lead['external_id'], '90102')

    def test_superjob_search_for_temporary_and_part_time_work(self):
        def fake_api(request, timeout):
            work_type = int(parse_qs(urlsplit(request.full_url).query)['type_of_work'][0])
            self.assertIn(work_type, (7, 13))
            self.assertEqual(request.get_header('X-api-app-id'), 'test-key')
            objects = [{'id':91000 + work_type, 'profession':'1С:БП — настройка', 'type_of_work':{'id':work_type},
                        'work':'Исправить печатную форму', 'link':'https://www.superjob.ru/vakansii/1c.html'},
                       {'id':91099, 'profession':'Программист 1С', 'type_of_work':{'id':6}}]
            return io.BytesIO(json.dumps({'objects':objects}).encode())

        with patch.dict(os.environ, {'SUPERJOB_APP_KEY':'test-key'}), patch('radar.sources.urlopen', side_effect=fake_api):
            _, result = self.post('/api/v1/import/search', {'sources':['superjob']})
        self.assertEqual(result['items'][0]['added'], 2)


if __name__=='__main__':unittest.main()
