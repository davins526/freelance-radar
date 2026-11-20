import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from radar import background, notifications
from radar.core import normalize_vacancy
from radar.storage import Store


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / 'radar.sqlite3')

    def test_headless_recovers_queue_and_backup_contains_result(self):
        with patch.dict(os.environ, {'RADAR_MVP_ENABLED':'1'}):
            lead_id, _ = self.store.upsert(normalize_vacancy({'id':'pending','name':'Отчёт 1С'}, source='fl'), auto_pipeline=True)
        self.assertEqual(self.store.claim_next()['stage'], 'qualify')
        with self.store.connect() as con:
            con.execute("UPDATE processing_jobs SET started_at=datetime('now','-11 minutes')")
        env = {**os.environ, 'RADAR_DB_PATH':str(self.store.path), 'RADAR_MVP_ENABLED':'1', 'RADAR_JEV_ENABLED':'0',
               'RADAR_CLOUD_SOURCES':'', 'RADAR_POLL_SOURCES':'', 'RADAR_TELEGRAM_BOT_TOKEN':'', 'RADAR_DAILY_BACKUP_DIR':'',
               'PYTHONUTF8':'1'}
        root = Path(__file__).resolve().parents[1]
        proc = subprocess.Popen([sys.executable,'-B','main.py','--headless'],cwd=root,env=env,
                                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 8
            while self.store.get(lead_id)['route'] != 'REVIEW' and time.monotonic() < deadline and proc.poll() is None:
                time.sleep(.1)
            self.assertEqual(self.store.get(lead_id)['route'], 'REVIEW')
            self.assertEqual(self.store.jobs()[0]['attempts'], 2)
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)
        copy = Store(background.backup(self.store, self.root / 'backup.sqlite3'))
        self.assertEqual(copy.get(lead_id)['route'], 'REVIEW')
        self.assertEqual(copy.count(), 1)

    def test_active_source_uniqueness_and_rate_limit_persist(self):
        def scan(store, data, *, on_progress):
            on_progress({'scanned':1})
            source, = data['sources']
            return {'items':[{'source':source,'error':'HTTP 429','retry_after_seconds':120} if source=='fl' else {'source':source,'scanned':1}]}
        first = background.Background(self.store, scan)
        run = first.enqueue({'sources':['fl','1clancer']})
        second = background.Background(Store(self.store.path), scan)
        self.assertEqual(second.enqueue({'sources':['fl']})['busy'], ['fl'])
        with second.store.connect() as con:
            con.execute("UPDATE source_runs SET state='running',started_at=datetime('now','-21 minutes') WHERE source='fl'")
        with self.assertLogs('radar.background',level='WARNING'):
            self.assertTrue(second.step())
        self.assertEqual(second.enqueue({'sources':['fl']})['busy'], ['fl'])
        self.assertTrue(second.step())
        self.assertTrue(second.status(run['id'])['done'])
        self.assertEqual([r['state'] for r in second.status(run['id'])['items']], ['failed','finished'])

    def test_notice_is_not_repeated_after_uncertain_delivery(self):
        lead_id = self.store.save(normalize_vacancy({'id':'new','name':'Печатная форма ЖКХ'}, source='fl'))
        qualification = json.dumps({'value':{'preliminary_score':99,'housing':1,'confidence':.95}})
        with self.store.connect() as con:
            con.execute("UPDATE leads SET route='KEEP',qualification=?,pipeline_state='ready' WHERE id=?", (qualification,lead_id))
        with patch.dict(os.environ, {'RADAR_TELEGRAM_BOT_TOKEN':'123:test','RADAR_TELEGRAM_CHAT_ID':'42',
                                     'RADAR_NOTIFY_SOURCES':'fl','RADAR_CARD_BASE_URL':'http://127.0.0.1:8765'}):
            with patch('radar.notifications.urlopen',side_effect=TimeoutError) as send:
                self.assertTrue(notifications.step(self.store))
                self.assertFalse(notifications.step(Store(self.store.path)))
                self.assertEqual(send.call_count, 1)
            with self.store.connect() as con:
                self.assertEqual(con.execute('SELECT state FROM notices').fetchone()[0], 'unknown')