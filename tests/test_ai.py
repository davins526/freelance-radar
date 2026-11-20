import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from unittest.mock import patch

from main import build_handler
from radar.ai import AIError, CloudAnalyzer, OpenRouterAnalyzer, PLUSVIBE, sanitize_analysis
from radar.core import normalize_vacancy
from radar.storage import Store


class Response(io.BytesIO):
    def __enter__(self):
        return self
    def __exit__(self, *_):
        self.close()


SAMPLE = {
    'summary': 'Нужна разовая загрузка контрагентов в БП.',
    'client_needs': ['Загрузить Excel', 'Проверять дубликаты'],
    'configuration_names': ['1С:Бухгалтерия 3.0'],
    'configuration_kind': 'Неизвестно',
    'confidence': 'средняя',
    'fit': 'подходит',
    'fit_reason': 'Небольшая обработка',
    'risks': ['Нет примера исходного файла'],
    'questions': ['Есть ли тестовая база?'],
    'draft_reply': 'Здравствуйте! Могу оценить загрузку после примера файла.'
}


class AITests(unittest.TestCase):
    def test_sanitization(self):
        parsed = sanitize_analysis({**SAMPLE, 'fit': 'xxx', 'configuration_kind': 'точно самописная',
                                    'draft_reply': 'я' * 8000})
        self.assertEqual(parsed['fit'], 'проверить')
        self.assertEqual(parsed['configuration_kind'], 'Неизвестно')
        self.assertEqual(len(parsed['draft_reply']), 2500)

    def test_requires_key(self):
        with self.assertRaises(AIError): OpenRouterAnalyzer('')

    def test_rejects_paid_model(self):
        with self.assertRaises(AIError): OpenRouterAnalyzer('dummy', model='anthropic/paid-model')
        with self.assertRaises(AIError):
            CloudAnalyzer('sk-pv-test', model='deepseek-v4-flash-0731', provider=PLUSVIBE)

    def test_legacy_misplaced_key_routes_to_plusvibe(self):
        with patch.dict(os.environ, {'OPENROUTER_API_KEY':'sk-pv-test',
                                     'OPENROUTER_MODEL':'deepseek/deepseek-v4-flash-0731:free'}, clear=True):
            client = CloudAnalyzer.from_environment()
        self.assertEqual((client.provider, client.model), (PLUSVIBE, 'deepseek-v4-flash-0731:free'))
        with self.assertRaises(AIError):
            OpenRouterAnalyzer('sk-pv-test')

    def test_plusvibe_gateway_only_after_connection_failure(self):
        reply = json.dumps({'choices':[{'message':{'content':'OK'}}]}).encode()
        with patch('radar.ai.urlopen', side_effect=[
                URLError(TimeoutError('TLS handshake timed out')), Response(reply)]) as opener:
            self.assertEqual(CloudAnalyzer('sk-pv-test', provider=PLUSVIBE).consult({}, 'ping'), 'OK')
        self.assertEqual([call.args[0].host for call in opener.call_args_list],
                         ['plusvibeapi.ru', 'gw.plusvibeapi.ru'])
        with patch('radar.ai.urlopen', side_effect=TimeoutError('read timed out')) as opener:
            with self.assertRaisesRegex(AIError, 'время ожидания'):
                CloudAnalyzer('sk-pv-test', provider=PLUSVIBE).consult({}, 'ping')
            self.assertEqual(opener.call_count, 1)

    def test_request_and_response_mocked(self):
        observed = []
        def fake_opener(request, timeout):
            observed.append((request, timeout))
            body = json.dumps({'choices':[{'message':{'content':'```json\n'+json.dumps(SAMPLE, ensure_ascii=False)+'\n```'}}]},ensure_ascii=False).encode()
            return Response(body)
        client=OpenRouterAnalyzer('testsecret', opener=fake_opener)
        result=client.analyze({'title':'1С БП обработка','description':'Нужна загрузка Excel','employer':'Тест'})
        self.assertEqual(result['fit'],'подходит')
        self.assertEqual(result['configuration_kind'],'Неизвестно')
        req=observed[0][0]
        self.assertEqual(req.full_url,'https://openrouter.ai/api/v1/chat/completions')
        self.assertIn('Bearer testsecret', dict(req.header_items()).values())
        self.assertEqual(json.loads(req.data)['model'],'openrouter/free')

    def test_rate_limit_message(self):
        def fake(*args, **kwargs):
            raise HTTPError('url',429,'Rate limited',{}, io.BytesIO())
        with self.assertRaisesRegex(AIError,'лимит'):
            OpenRouterAnalyzer('abc',opener=fake).analyze({'title':'x'})

    def test_deepseek_reserves_tokens_for_visible_response(self):
        def fake(request, timeout):
            self.assertEqual(json.loads(request.data)['reasoning_effort'], 'none')
            return Response(b'{"choices":[{"finish_reason":"length","message":{"content":null}}]}')
        client = CloudAnalyzer('sk-pv-test', model='deepseek-v4.1-flash-1017', provider=PLUSVIBE, opener=fake)
        with self.assertRaisesRegex(AIError, 'исчерпала лимит токенов'):
            client.chat([{'role':'user','content':'Топ 10 заказов'}], max_tokens=2400, temperature=0.3)


class ServerAITests(unittest.TestCase):
    def test_analyses_can_be_saved_and_survive_reimport(self):
        class FakeAI:
            model = 'openrouter/free'
            def analyze(self, lead):
                return sanitize_analysis(SAMPLE)
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/'leads.sqlite3')
            vacancy=normalize_vacancy({'id':'150','name':'Разовая обработка для 1С:Бухгалтерия','description':'Excel'})
            pk=store.save(vacancy)
            server=ThreadingHTTPServer(('127.0.0.1', 0),build_handler(store, ai_factory=FakeAI))
            thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
            try:
                base=f'http://127.0.0.1:{server.server_port}'
                req=Request(base+f'/api/leads/{pk}/analyze',data=b'{}',method='POST',headers={'Content-Type':'application/json'})
                with urlopen(req,timeout=4) as response:
                    result=json.load(response)
                self.assertTrue(result['ok'])
                self.assertEqual(result['lead']['ai_analysis']['fit'],'подходит')
                store.save(vacancy)
                self.assertEqual(store.get(pk)['ai_analysis']['summary'],SAMPLE['summary'])
                with urlopen(base+'/api/ai/status') as response:
                    status=json.load(response)
                self.assertNotIn('key',status)
            finally:
                server.shutdown();server.server_close();thread.join(3)

    def test_database_migrates_existing_file(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'old.sqlite3'
            store=Store(path)
            with closing(sqlite3.connect(path)) as conn, conn:
                for field in ('ai_analysis', 'ai_model', 'ai_updated'):
                    conn.execute(f'ALTER TABLE leads DROP COLUMN {field}')
            # Store() migrates a real older schema with missing AI columns.
            pk=store.save(normalize_vacancy({'id':'v','name':'1С','description':'Тест'}))
            reopened=Store(path)
            self.assertEqual(reopened.get(pk)['ai_analysis'],{})

if __name__ == '__main__': unittest.main()
