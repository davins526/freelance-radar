import base64
import json
import sqlite3
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from main import build_handler
from radar.preview import fixtures, preview_handler, ReadOnlyStore
from radar.storage import Store


class PreviewTests(unittest.TestCase):
    def test_authorization_and_allowlist(self):
        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'preview.sqlite3')
            fixtures(store)
            store = ReadOnlyStore(store.path)
            with store.connect() as con, self.assertRaises(sqlite3.OperationalError):
                con.execute('UPDATE leads SET task_type=?', ('other',))
            password = 'synthetic-password-only'
            auth = 'Basic ' + base64.b64encode(f'tester:{password}'.encode()).decode()
            with ThreadingHTTPServer(('127.0.0.1', 0), preview_handler(build_handler(store), password)) as server:
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f'http://127.0.0.1:{server.server_port}'
                try:
                    def request(path, method='GET', credential=auth):
                        headers = {'Authorization': credential} if credential else {}
                        try:
                            response = urlopen(Request(base + path, headers=headers, method=method), timeout=3)
                        except HTTPError as error:
                            response = error
                        with response:
                            return response.code, response.read(), response.headers.get('WWW-Authenticate')

                    self.assertEqual(request('/', credential='')[0], 401)
                    self.assertEqual(request('/static/app.js', credential='Basic !!!!')[0], 401)
                    self.assertIn('Basic', request('/api/leads', credential='')[2])
                    self.assertTrue(json.loads(request('/api/v1/runtime')[1])['read_only'])
                    for path in ('/.env', '/main.py', '/data/leads.sqlite3', '/api/v1/jobs', '/api/ai/status',
                                 '/api/export.json', '/api/v1/organizations/1', '/api/v1/leads/1/history'):
                        self.assertEqual(request(path)[0], 403, path)
                    for path, method in (('/api/v1/chat', 'POST'), ('/api/v1/leads/1/draft', 'POST'),
                                         ('/api/v1/jobs/run', 'POST'), ('/api/v1/leads/1', 'PATCH')):
                        self.assertEqual(request(path, method)[0], 403)
                    self.assertEqual(store.jobs(), [])
                    result = json.loads(request('/api/leads?work_mode=dev&counts=1&source=demo&limit=1')[1])
                    self.assertEqual(result['counts']['modes'], {'dev': 1, 'cons': 1})
                    self.assertEqual(result['counts']['matched'], 1)
                    self.assertEqual(result['items'][0]['task_type'], 'development')
                    self.assertEqual(request('/api/leads?work_mode=invalid')[0], 400)
                finally:
                    server.shutdown()
                    thread.join(timeout=5)

    def test_modes_match_jev_and_intersect_filters(self):
        with TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'preview.sqlite3')
            fixtures(store)
            cons = store.list(work_mode='cons')[0]
            self.assertEqual(store.list(work_mode='cons', task_type='development'), [])
            self.assertEqual(len(store.list(work_mode='cons', search='сверки', config='РКБ / ЖКХ')), 1)
            with store.connect() as con:
                con.execute('UPDATE leads SET qualification=? WHERE id=?', (json.dumps({'value': {'category': 'fix'}}), cons['id']))
            self.assertEqual(len(store.list(work_mode='dev')), 2)
            self.assertEqual(store.get(cons['id'])['effective_task_type'], 'development')
            self.assertEqual(store.list(work_mode='cons'), [])