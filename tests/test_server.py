import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen, Request
from main import build_handler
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
        self.assertEqual(s,200);self.assertIn('1c-leads.csv',headers['Content-Disposition']);self.assertIn('ООО Тест',text)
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


if __name__=='__main__':unittest.main()
