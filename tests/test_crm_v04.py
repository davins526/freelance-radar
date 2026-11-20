import io
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from main import build_handler, save_scan
from radar.storage import Store
from radar.core import normalize_vacancy
from radar.pipeline import process_batch, process_one
from radar.crm import valid_inn

RAW={'id':'157','name':'Разовая доработка 1С:Бухгалтерия',
     'description':'Сделать внешнюю обработку Excel; типовая конфигурация',
     'employer':{'id':'971','name':'ООО Пример'},'alternate_url':'https://hh.ru/vacancy/157'}


def setUpModule():
    offline = patch.dict(os.environ, dict.fromkeys(
        ('OPENROUTER_API_KEY', 'PLUSVIBE_API_KEY', 'HH_ACCESS_TOKEN', 'HH_CLIENT_ID', 'HH_CLIENT_SECRET'), ''))
    offline.start()
    unittest.addModuleCleanup(offline.stop)

class CRMTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.temp.name)/'leads.db')
        self.lead=self.store.save(normalize_vacancy(RAW))

    def tearDown(self):
        self.temp.cleanup()

    def test_reimport_preserves_status_and_has_single_created_event(self):
        self.store.modify(self.lead,'status','contacted')
        self.store.add_interaction(self.lead,'message','Ответили заказчику')
        self.store.save(normalize_vacancy(RAW))
        self.assertEqual(self.store.count(),1)
        self.assertEqual(self.store.get(self.lead)['status'],'contacted')
        self.assertEqual(len([e for e in self.store.history(self.lead) if e['type']=='created']),1)
        self.assertEqual(len([e for e in self.store.history(self.lead) if e['type']=='source_updated']),0)
        self.assertEqual(len([e for e in self.store.history(self.lead) if e['type']=='interaction_added']),1)

    def test_update_creates_content_version_and_new_pipeline(self):
        first=self.store.queue_pipeline(self.lead)
        self.assertTrue(first['created'])
        self.assertFalse(self.store.queue_pipeline(self.lead)['created'])
        self.assertEqual(len(self.store.jobs()),1)
        modified=dict(RAW,description=RAW['description']+' и загрузку CSV')
        self.store.save(normalize_vacancy(modified))
        self.assertTrue(self.store.queue_pipeline(self.lead)['created'])
        self.assertEqual(len(self.store.jobs()),2)
        self.assertEqual(len([e for e in self.store.history(self.lead) if e['type']=='source_updated']),1)

    def test_pipeline_full_without_cloud_key(self):
        self.store.queue_pipeline(self.lead)
        outcomes=process_batch(self.store,limit=9)
        self.assertEqual([x['stage'] for x in outcomes],['analyze','enrich','draft'])
        self.assertTrue(all(x['status']=='completed' for x in outcomes),outcomes)
        updated=self.store.get(self.lead)
        self.assertEqual(updated['pipeline_state'],'ready')
        self.assertEqual(updated['ai_model'],'local-rules')
        self.assertTrue(updated['draft_text'].startswith('Здравствуйте'))
        self.assertEqual(len(self.store.jobs()),3)
        self.assertEqual(process_batch(self.store),[])
        self.assertFalse(self.store.queue_pipeline(self.lead)['created'])

    def test_plusvibe_pipeline_uses_distinct_models(self):
        self.store.queue_pipeline(self.lead)
        requests = []

        def chat(request, timeout):
            model = json.loads(request.data)['model']
            requests.append((request.full_url, model))
            content = '{"summary":"Разовая доработка"}' if len(requests) == 1 else 'Здравствуйте, уточните сроки.'
            return io.BytesIO(json.dumps({'choices':[{'message':{'content':content}}]}).encode())

        with patch.dict(os.environ, {'PLUSVIBE_API_KEY':'sk-pv-test',
                                     'PLUSVIBE_ANALYSIS_MODEL':'deepseek-v4-flash-0731:free',
                                     'PLUSVIBE_CONSULT_MODEL':'minimax-m2.7:free'}), \
             patch('radar.ai.urlopen', side_effect=chat):
            outcomes = process_batch(self.store,limit=3)
        self.assertEqual([row['status'] for row in outcomes], ['completed'] * 3)
        self.assertEqual(requests, [('https://plusvibeapi.ru/v1/chat/completions', model)
                                    for model in ('deepseek-v4-flash-0731:free','minimax-m2.7:free')])
        self.assertEqual(self.store.get(self.lead)['draft_text'], 'Здравствуйте, уточните сроки.')

    def test_expired_job_recovers_and_first_attempt_cannot_write(self):
        job = self.store.queue_pipeline(self.lead)
        first = self.store.claim_next()
        self.assertIsNone(self.store.claim_next())
        with self.store.connect() as con:
            con.execute("UPDATE processing_jobs SET started_at=datetime('now','-11 minutes') WHERE id=?", (job['id'],))
        reopened = Store(self.store.path)
        second = reopened.claim_next()
        self.assertEqual(second['id'], first['id'])
        self.assertEqual(second['attempts'], 2)
        self.assertEqual(self.store.finish_job(first, True, result={'analysis': {'summary': 'old'}, 'model': 'old'}), 'superseded')
        self.assertEqual(self.store.get(self.lead)['ai_analysis'], {})
        self.assertEqual(reopened.finish_job(second, True, result={'analysis': {'summary': 'new'}, 'model': 'new'}), 'completed')
        self.assertEqual(self.store.get(self.lead)['ai_analysis']['summary'], 'new')
        self.assertIn('job_recovered', [event['type'] for event in self.store.history(self.lead)])

    def test_reimport_during_analysis_rejects_result_even_if_original_text_returns(self):
        self.store.queue_pipeline(self.lead)
        self.store.modify(self.lead, 'status', 'contacted')
        self.store.modify(self.lead, 'favorite', 1)

        def update_during_analysis(_):
            self.store.save(normalize_vacancy(dict(RAW, description='Обновление')))
            self.store.save(normalize_vacancy(RAW))
            return {'summary': 'stale'}

        from types import SimpleNamespace
        outcome = process_one(self.store, ai_factory=lambda: SimpleNamespace(analyze=update_during_analysis))
        self.assertEqual(outcome['status'], 'skipped_stale')
        self.assertEqual(self.store.job(outcome['id'])['status'], 'skipped_stale')
        lead = self.store.get(self.lead)
        self.assertEqual((lead['ai_analysis'], lead['pipeline_state']), ({}, 'unprocessed'))
        self.assertEqual(lead['status'], 'contacted')
        self.assertTrue(lead['favorite'])
        self.assertTrue(self.store.queue_pipeline(self.lead)['created'])

    def test_changed_vacancy_clears_generated_output(self):
        self.store.queue_pipeline(self.lead)
        process_batch(self.store)
        self.assertTrue(self.store.get(self.lead)['draft_text'])
        changed = normalize_vacancy(dict(RAW, name='Новая задача 1С'))
        self.store.save(changed)
        lead = self.store.get(self.lead)
        self.assertEqual((lead['ai_analysis'], lead['draft_text']), ({}, ''))
        self.assertEqual(lead['reply'], changed['reply'])

    def test_force_does_not_duplicate_active_pipeline(self):
        first = self.store.queue_pipeline(self.lead)
        self.assertEqual(self.store.queue_pipeline(self.lead, force=True)['id'], first['id'])
        process_one(self.store)
        second = self.store.queue_pipeline(self.lead, force=True)
        self.assertEqual(self.store.job(second['id'])['stage'], 'enrich')
        self.assertFalse(second['created'])
        process_batch(self.store)
        new_run = self.store.queue_pipeline(self.lead, force=True)
        self.assertTrue(new_run['created'])
        self.assertEqual(self.store.queue_pipeline(self.lead)['id'], new_run['id'])

    def test_import_queues_classification_and_filters_by_verified_tags(self):
        with patch('main.cloud_configuration', return_value=(None, 'test-key')):
            save_scan(self.store, [normalize_vacancy(RAW)])
            save_scan(self.store, [normalize_vacancy(RAW)])
        self.assertEqual(self.store.get(self.lead)['config_names'], ['БП'])
        self.assertEqual([job['stage'] for job in self.store.jobs()], ['classify'])

        payload = {'choices': [{'message': {'content': json.dumps(
            {'task_type': 'development', 'configs': ['РКБ / ЖКХ']})}}]}
        with (
            patch.dict(os.environ, {'OPENROUTER_API_KEY': 'test-key', 'PLUSVIBE_API_KEY': ''}),
            patch('radar.ai.urlopen', return_value=io.BytesIO(json.dumps(payload).encode())),
        ):
            self.assertEqual(process_one(self.store)['status'], 'completed')
        self.assertEqual(self.store.list(config='БП'), [])
        result, = self.store.list(task_type='development', config='РКБ / ЖКХ')
        self.assertEqual(result['rule_config_names'], ['БП'])
        self.assertEqual(result['pipeline_state'], 'unprocessed')
        self.assertEqual(self.store.queue_existing_classifications(), 0)
        self.store.upsert(normalize_vacancy(RAW), classify=True)
        self.assertEqual(len(self.store.jobs()), 1)
        self.store.upsert(normalize_vacancy(dict(RAW, description='Консультация')), classify=True)
        self.assertEqual(self.store.get(self.lead)['task_type'], '')
        self.assertEqual(self.store.list(task_type='development'), [])
        self.assertEqual(len(self.store.jobs()), 2)
        from types import SimpleNamespace
        assessor = SimpleNamespace(classify=lambda lead: {'task_type': 'consultation', 'configs': []})
        self.assertEqual(process_one(self.store, ai_factory=lambda: assessor)['status'], 'completed')
        result, = self.store.list(task_type='consultation')
        self.assertTrue(result['classification_verified'])
        self.assertEqual(result['config_names'], [])
        self.assertEqual(self.store.list(config='БП'), [])

    def test_verified_company_is_not_hallucinated(self):
        org=self.store.organization(self.store.get(self.lead)['organization_id'])
        self.assertEqual(org['name'],'ООО Пример')
        self.assertFalse(org['inn'])
        self.assertIsNone(org['revenue'])
        self.assertEqual(org['employer_id'],'971')
        with self.assertRaises(ValueError):
            self.store.set_organization(org['id'],{'inn':'1234567890','source_url':'https://example.org'})
        self.assertTrue(valid_inn('7707083893'))
        self.store.set_organization(org['id'],{'inn':'7707083893','okved':'62.01',
                         'revenue':400000,'revenue_year':2025,'source_url':'https://example.org'})
        self.assertEqual(self.store.organization(org['id'])['inn'],'7707083893')
        self.assertEqual(self.store.organization(org['id'])['revenue_year'],2025)

    def test_two_vacancies_one_hh_employer(self):
        other=dict(RAW,id='158',name='1С:Бухгалтерия отчёт')
        lid=self.store.save(normalize_vacancy(other))
        self.assertEqual(self.store.get(self.lead)['organization_id'],self.store.get(lid)['organization_id'])

class APITests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.tmp.name)/'db.sqlite3')
        self.server=ThreadingHTTPServer(('127.0.0.1',0),build_handler(self.store))
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.url='http://127.0.0.1:'+str(self.server.server_port)
        self.lid=self.store.save(normalize_vacancy(RAW))

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.tmp.cleanup()

    def api(self,method,path,data=None):
        req=Request(self.url+path,method=method,
            data=json.dumps(data or {},ensure_ascii=False).encode() if method!='GET' else None,
            headers={'Content-Type':'application/json'} if method!='GET' else {})
        with urlopen(req,timeout=3) as response:
            return response.status,json.load(response)

    def test_api_history_status_and_interaction(self):
        self.assertEqual(self.api('GET','/api/v1/leads')[0],200)
        self.assertEqual(self.api('PATCH',f'/api/v1/leads/{self.lid}',{'status':'ready'})[0],200)
        self.assertEqual(self.api('POST',f'/api/v1/leads/{self.lid}/interactions',{'kind':'email','note':'Написал'})[0],201)
        history=self.api('GET',f'/api/v1/leads/{self.lid}/history')[1]['items']
        self.assertTrue(any(row['type']=='status_changed' for row in history))
        self.assertTrue(any(row['type']=='interaction_added' for row in history))

    def test_api_jobs_pipeline(self):
        status,r=self.api('POST',f'/api/v1/leads/{self.lid}/pipeline',{})
        self.assertEqual(status,202)
        self.assertEqual(r['job']['status'],'queued')
        self.assertEqual(len(self.api('POST','/api/v1/jobs/run',{'limit':5})[1]['items']),3)
        self.assertEqual(self.api('GET',f'/api/v1/leads/{self.lid}')[1]['pipeline_state'],'ready')
        self.assertEqual(len(self.api('GET','/api/v1/jobs')[1]['items']),3)

    def test_reject_invalid_api_status(self):
        with self.assertRaises(HTTPError) as e:
            self.api('PATCH',f'/api/v1/leads/{self.lid}',{'status':'foo'})
        self.assertEqual(e.exception.code,400)

class RetryTests(unittest.TestCase):
    def test_failed_stage_can_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/'db.sqlite3')
            lid=store.save(normalize_vacancy(RAW))
            job=store.queue_pipeline(lid)
            claimed=store.claim_next()
            store.finish_job(claimed,False,'Сетевой сбой')
            self.assertEqual(store.get(lid)['pipeline_state'],'failed')
            store.retry_job(job['id'])
            self.assertEqual(store.job(job['id'])['status'],'queued')
            results=process_batch(store)
            self.assertEqual([x['stage'] for x in results],['analyze','enrich','draft'])
            self.assertEqual(store.get(lid)['pipeline_state'],'ready')

class CompanyMergeTests(unittest.TestCase):
    def test_verified_inn_merges_company_cards_and_preserves_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/'crm.sqlite')
            a=store.save(normalize_vacancy(RAW))
            other=dict(RAW,id='200',employer={'id':'972','name':'Тот же юрлицо под другой вывеской'})
            b=store.save(normalize_vacancy(other))
            org_a=store.get(a)['organization_id']
            org_b=store.get(b)['organization_id']
            self.assertNotEqual(org_a,org_b)
            data={'inn':'7707083893','source_url':'https://example.org/org'}
            store.set_organization(org_a,data)
            canonical=store.set_organization(org_b,data)
            self.assertEqual(canonical,org_a)
            self.assertEqual(store.get(a)['organization_id'],store.get(b)['organization_id'])
            # Re-import cannot recreate the merged provisional company.
            store.save(normalize_vacancy(other))
            self.assertEqual(store.get(b)['organization_id'],org_a)
            self.assertEqual(store.stats()['organizations'],1)


if __name__=='__main__':unittest.main()
