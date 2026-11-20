import io
import json
import unittest
from urllib.error import HTTPError
from radar.hh import HHClient, HHError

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
