import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from radar import dossier, qualification
from radar.core import normalize_vacancy
from radar.jev_http import PhaseError
from radar.pipeline import process_batch, process_one
from radar.storage import Store


def decisions(*, relevant=True):
    answers = {}
    for name, q in qualification.QUESTIONS.items():
        kind = q['type']
        if kind == 'noul':
            value = .98 if name == 'sufficient' or relevant and name not in ('employment', 'non_order', 'integration') else .02
        elif kind == 'choice':
            value = next(iter(q['criteria']))
        else:
            value = 1.9 if relevant else .05
        answer = {'type':kind, kind:value}
        if kind == 'choice':
            answer.update(confidence=.9, probabilities={option: int(option == value) for option in q['criteria']})
        elif kind == 'score':
            answer.update(confidence=.9, probabilities={'0': .05, '1': 0, '2': .95} if relevant else {'0': .95, '1': .05, '2': 0})
        answers[name] = answer
    return {'answers':answers,'usage':{'input_tokens':300}}


class MVPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Legacy Jev contract (single-category questions) is covered explicitly; the
        # commercial classification engine is tested in test_intelligence.py.
        env = patch.dict(os.environ, {'RADAR_MVP_ENABLED':'1', 'RADAR_JEV_ENABLED':'1', 'RADAR_CLOUD_SOURCES':'fl',
                                      'RADAR_INTELLIGENCE_V2':'0',
                                      'RADAR_HOURLY_COST_RUB':'1000','RADAR_MAX_RETRIES':'1','PLUSVIBE_API_KEY':'sk-pv-test'}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'mvp.sqlite3')
        self.publication = normalize_vacancy({'id':'lead', 'name':'Отчёт 1С ЖКХ', 'description':'Добавить колонку',
            'employment_form':{'id':'PROJECT','name':'Фриланс-заказ'}, 'salary':{'from':8000,'to':8000,'currency':'RUB'}}, source='fl')

    def test_end_to_end_reopen_cache_economics_and_no_background_draft(self):
        requests = []
        def opener(request, timeout):
            req = json.loads(request.data)
            self.assertEqual(req['model'], qualification.MODEL)
            self.assertEqual(request.full_url, 'https://plusvibeapi.ru/v1/decisions')
            self.assertEqual(request.get_method(), 'POST')
            self.assertEqual(request.unredirected_hdrs.get('Authorization'), 'Bearer sk-pv-test')
            self.assertEqual(request.get_header('Content-type'), 'application/json')
            self.assertEqual(set(req), {'model', 'state', 'questions'})
            self.assertEqual(req['state']['title'], self.publication['title'])
            self.assertEqual({q['type'] for q in req['questions'].values()}, {'noul', 'choice', 'score'})
            requests.append(req)
            return io.BytesIO(json.dumps(decisions()).encode())
        class Deep:
            def chat(self, messages, **kwargs):
                self_test.assertTrue(kwargs['json_mode'])
                return json.dumps({'summary':'Доработать отчёт','complexity':'low', 'facts':['Добавить колонку','Выдуманный отзыв'],
                    'estimated_hours':{'min':2,'max':4,'reason':'Одна колонка'}, 'delegation_possible':True})
        self_test = self
        lead_id, _ = self.store.upsert(self.publication, auto_pipeline=True)
        client = qualification.JevClient('sk-pv-test', opener=opener)
        self.assertEqual(process_one(self.store, jev_factory=lambda:client)['status'], 'completed')
        self.store = Store(self.store.path)
        self.assertEqual(process_one(self.store, ai_factory=Deep)['status'], 'completed')
        lead = self.store.get(lead_id)
        self.assertEqual(lead['route'], 'KEEP')
        qualification_value = lead['qualification']['value']
        self.assertEqual(qualification_value['one_c'], .98)
        self.assertNotIn('one_c', qualification_value['evidence'])
        self.assertEqual(qualification_value['evidence']['configuration']['probabilities']['housing'], 1)
        self.assertEqual(qualification_value['evidence']['fit']['probabilities']['2'], .95)
        self.assertEqual(qualification_value['preliminary_score'], 95)
        self.assertEqual(qualification_value['confidence'], .9)
        self.assertEqual(lead['pipeline_state'], 'ready')
        self.assertEqual(lead['dossier']['facts'], ['Добавить колонку'])
        self.assertEqual(lead['commercial']['profit_rub'], [4000,6000])
        self.assertEqual(lead['draft_text'], '')
        self.store.upsert(dict(self.publication, salary_from=9000,salary_to=9000), auto_pipeline=True)
        self.assertEqual(process_batch(self.store), [])
        self.assertEqual(self.store.get(lead_id)['commercial']['profit_rub'], [5000,7000])
        self.store.queue_pipeline(lead_id, force=True)
        self.assertEqual(len(process_batch(self.store)), 2)
        self.assertEqual(len(requests), 1)

    def test_429_remains_queued_on_reopen_and_reject_is_auditable(self):
        lead_id, _ = self.store.upsert(self.publication, auto_pipeline=True)
        def rate_limited(*args, **kwargs):
            raise HTTPError(qualification.URL,429,'limited',{'Retry-After':'120'},io.BytesIO(b'{}'))
        with patch('radar.qualification.open_jev',side_effect=rate_limited):
            self.assertEqual(process_one(self.store)['status'], 'retry_scheduled')
        self.store = Store(self.store.path)
        self.assertIsNone(self.store.claim_next())
        self.assertGreaterEqual(self.store.model_cooldown('qualify'), 110)
        with self.store.connect() as con:
            con.execute("UPDATE processing_jobs SET available_at=datetime('now','-1 seconds')")
            con.execute("UPDATE model_cooldowns SET until=datetime('now','-1 seconds')")
        with patch('radar.qualification.open_jev',return_value=io.BytesIO(json.dumps(decisions(relevant=False)).encode())):
            self.assertEqual(process_one(self.store)['status'], 'completed')
        self.assertEqual(self.store.get(lead_id)['route'], 'REJECT')
        self.assertEqual(self.store.count(), 1)
        self.assertIsNone(self.store.claim_next())

    def test_invalid_response_is_review_not_reject(self):
        lead_id, _ = self.store.upsert(self.publication, auto_pipeline=True)
        with patch('radar.qualification.open_jev',side_effect=lambda *_a, **_k: io.BytesIO(b'{broken')):
            self.assertEqual(process_one(self.store)['status'], 'retry_scheduled')
            with self.store.connect() as con:
                con.execute("UPDATE processing_jobs SET available_at=datetime('now','-1 seconds')")
            self.assertEqual(process_one(self.store)['status'], 'failed')
        self.assertEqual(self.store.get(lead_id)['route'], 'REVIEW')

    def test_jev_read_timeout_does_not_retry_paid_request(self):
        lead_id, _ = self.store.upsert(self.publication, auto_pipeline=True)
        error = PhaseError('response_headers', TimeoutError())
        with patch('radar.qualification.open_jev', side_effect=error) as send:
            result = process_one(self.store)
            self.assertEqual(result['status'], 'failed')
            self.assertIn('read_timeout (response_headers, TimeoutError)', result['error'])
            self.assertIsNone(process_one(self.store))
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.store.get(lead_id)['route'], 'REVIEW')

    def test_local_rule_only_rejects_clear_roles_and_preserves_source(self):
        raw = {'id':'courier','name':'Курьер на автомобиле','description':'Доставка еды'}
        obvious, _ = self.store.upsert(normalize_vacancy(raw), auto_pipeline=True)
        ambiguous, _ = self.store.upsert(normalize_vacancy(dict(raw,id='ambiguous',description='Настроить интеграцию с 1С')), auto_pipeline=True)
        self.assertEqual(len(process_batch(self.store)), 2)
        self.assertEqual([row['id'] for row in self.store.list(route='REJECT')], [obvious])
        self.assertEqual(self.store.get(ambiguous)['route'], 'REVIEW')
        self.assertEqual(self.store.versions(obvious)['publication_versions'][0]['payload']['title'], raw['name'])

    def test_manual_route_survives_qualification_and_can_be_reset(self):
        lead_id, _ = self.store.upsert(self.publication, auto_pipeline=True)
        self.assertTrue(self.store.review_route(lead_id, 'REJECT'))
        with patch('radar.qualification.open_jev',return_value=io.BytesIO(json.dumps(decisions()).encode())):
            self.assertEqual(process_one(self.store)['status'], 'completed')
        lead = self.store.get(lead_id)
        self.assertEqual((lead['route'], lead['automatic_route'], lead['pipeline_state']), ('REJECT','KEEP','rejected'))
        self.assertEqual(self.store.list(route='feed'), [])
        self.assertIsNone(self.store.claim_next())
        self.assertTrue(self.store.review_route(lead_id, ''))
        self.assertEqual([row['id'] for row in self.store.list(route='KEEP')], [lead_id])
        self.assertEqual(sum(row['type']=='qualification_reviewed' for row in self.store.history(lead_id)), 2)

    def test_salary_is_not_fixed_project_budget(self):
        lead = dict(self.publication, employment='Полная занятость')
        self.assertIsNone(dossier.commercial(lead)['budget']['max'])

    def test_master_preserves_sources_and_only_suggests_title_matches(self):
        lead = dict(self.publication, description='Добавить колонку в отчёт с начислениями по лицевым счетам. '*5,
                    employer='Клиент', published_at='2026-11-20T11:00:00Z', url='https://www.fl.ru/projects/1')
        first = self.store.save(lead)
        duplicate = self.store.save(dict(lead, source='1clancer', external_id='two', url='https://1clancer.ru/task/2'))
        other = self.store.save(dict(lead, source='freelancehunt', external_id='three', description='Иной объём',
                                     url='https://freelancehunt.com/project/3'))
        self.assertEqual(self.store.provenance(duplicate)['master_id'], first)
        self.assertEqual(len(self.store.provenance(first)['publications']), 2)
        self.assertEqual(self.store.provenance(other)['master_id'], other)
        self.assertTrue(self.store.provenance(other)['duplicate_candidates'])
        self.assertEqual(self.store.count(), 3)
        self.assertEqual(len(self.store.list(include_duplicates=False)), 2)