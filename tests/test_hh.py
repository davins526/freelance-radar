import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from radar.hh import HHClient, HHError, collect_rss

class Response(io.BytesIO):
    pass

class HHTests(unittest.TestCase):
    def test_missing_agent(self):
        with self.assertRaises(HHError): HHClient('')
    def test_request_uses_official_api_and_token(self):
        calls=[]
        def fake(req,timeout):
            calls.append((req.full_url,req.get_header('Authorization'),req.get_header('User-agent')))
            return Response(json.dumps({'items':[{'id':'1'}]}).encode())
        c=HHClient('Test/1 (test@example.com)', token='abc123', opener=fake, pause=0)
        self.assertEqual(len(c.search('1С',10)),1)
        self.assertTrue(calls[0][0].startswith('https://api.hh.ru/vacancies?'))
        self.assertIn('period=7',calls[0][0])
        self.assertEqual(calls[0][1],'Bearer abc123')
    def test_detail_request(self):
        paths=[]
        def fake(req,timeout):
            paths.append(req.full_url)
            return Response(b'{"id":"123"}')
        c=HHClient('Test/1',opener=fake,pause=0)
        self.assertEqual(c.details('123')['id'],'123')
        self.assertEqual(paths[0],'https://api.hh.ru/vacancies/123')
    def test_project_search_passes_documented_employment_forms(self):
        def fake(req, timeout):
            params = parse_qs(urlsplit(req.full_url).query)
            self.assertEqual(params['employment_form'], ['PROJECT', 'PART'])
            return Response(b'{"items":[]}')
        self.assertEqual(HHClient('Test/1', opener=fake, pause=0).collect(['1С'], project_only=True), [])
    def test_public_rss_search_without_token(self):
        rss = '''<rss version="2.0"><channel><item>
        <pubDate>2026-11-20T12:54:17.383+03:00</pubDate>
        <title>Программист 1С</title><link>https://hh.ru/vacancy/140001?from=rss</link>
        <description><![CDATA[<p>Вакансия компании: Пример фирмы</p><p>Регион: Екатеринбург</p>]]></description>
        </item></channel></rss>'''

        def fake(request, timeout):
            url = urlsplit(request.full_url)
            self.assertEqual((url.netloc, url.path), ('hh.ru', '/search/vacancy/rss'))
            # RSS does not apply employment_form: asking for PROJECT/PART returned couriers
            # and waiters instead of orders and dropped the text filter (measured 2026-11-22).
            self.assertNotIn('employment_form', parse_qs(url.query))
            self.assertIsNone(request.get_header('Authorization'))
            return Response(rss.encode())

        with patch('radar.rss.urlopen', side_effect=fake):
            lead, = collect_rss(['1С'], project_only=True)
        self.assertEqual(lead['employer'], 'Пример фирмы')
        self.assertEqual(lead['published_at'], '2026-11-20T09:54:17.383000+00:00')
        self.assertEqual(lead['url'], 'https://hh.ru/vacancy/140001')
        self.assertTrue(lead['description_excerpt'])
    def test_deduplicates_across_queries(self):
        def fake(req,timeout):
            if '?text=' in req.full_url: return Response(b'{"items":[{"id":"1"}]}')
            return Response(b'{"id":"1","name":"1C"}')
        c=HHClient('Test/1',opener=fake,pause=0)
        self.assertEqual(len(c.collect(['A','B'],limit_per_query=3)),1)
    def test_403_no_bypass(self):
        def fake(req,timeout): raise HTTPError(req.full_url,403,'Captcha',{},None)
        c=HHClient('Test/1',opener=fake,pause=0)
        with self.assertRaises(HHError) as ctx: c.search('1C')
        self.assertEqual(ctx.exception.status,403)
        self.assertIn('CAPTCHA',str(ctx.exception))
    def test_429_reports_limit(self):
        def fake(req,timeout): raise HTTPError(req.full_url,429,'Slow',{},None)
        with self.assertRaises(HHError) as ctx: HHClient('Test/1',opener=fake,pause=0).search('1C')
        self.assertEqual(ctx.exception.status,429)


if __name__=='__main__':unittest.main()
