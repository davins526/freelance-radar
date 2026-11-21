import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from radar import classification, dossier, ranking, validation
from radar.core import normalize_vacancy
from radar.pipeline import process_one
from radar.storage import Store
from radar.transport import ProviderError

TEXT = ('Доработать отчёт в 1С:ЖКХ, добавить колонку «Начислено» и выгрузку в ЕПД. '
        'Обмен с порталом через API. Бюджет 40 000 руб. Срок до 30.11.2026.')


BASE = {'nature': 'client_project', 'relevance': 2, 'one_c': .95, 'commercial': .9, 'sufficient': .95,
        'housing': .9, 'work_project_development': .9, 'work_customization': .3, 'work_integration': .8,
        'work_configuration': .1, 'work_consultation': .05, 'work_support': .1, 'work_other': .02}


def answers(**overrides):
    """A complete, schema-valid Jev Decisions response for the v2 question set."""
    out = {}
    for name, question in classification.QUESTIONS.items():
        kind = question['type']
        value = BASE.get(name, {'noul': .05, 'choice': 'client_project', 'score': 2}[kind])
        answer = {'type': kind, kind: value}
        if kind == 'choice':
            answer['confidence'] = .9
            answer['probabilities'] = {option: int(option == value) for option in question['criteria']}
        elif kind == 'score':
            answer['confidence'] = .9
            answer['probabilities'] = {str(index): float(index == value) for index in range(3)}
        out[name] = answer
    for name, value in overrides.items():
        answer = out[name]
        answer[answer['type']] = value
        if answer['type'] == 'score':
            answer['probabilities'] = {str(index): float(index == value) for index in range(3)}
    return out


def jev(confidence=.9, **overrides):
    values = answers(**overrides)
    values['relevance']['confidence'] = confidence
    payload = {'answers': values, 'usage': {'input_tokens': 900, 'output_tokens': 120}}
    return patch('radar.qualification.open_jev',
                 side_effect=lambda *_a, **_k: io.BytesIO(json.dumps(payload).encode()))


class ClassificationTests(unittest.TestCase):
    def test_multi_category_work_types_and_relevance(self):
        values = classification.normalize({'answers': answers(
            work_project_development=.95, work_integration=.9, work_customization=.4,
            housing=.98, relevance=2)})
        self.assertEqual(values['nature'], 'CLIENT_PROJECT')
        self.assertGreaterEqual(values['work_types']['PROJECT_DEVELOPMENT'], .9)
        self.assertGreaterEqual(values['work_types']['INTEGRATION'], .9)
        self.assertEqual(values['relevance'], 100)
        self.assertEqual(values['preliminary_score'], values['relevance'])
        self.assertIn('ЖКХ', classification.explain(values))

    def test_route_uses_configurable_thresholds_and_confidence(self):
        keep = classification.normalize({'answers': answers(
            one_c=.98, commercial=.95, housing=.98, relevance=2, work_integration=.9)})
        self.assertEqual(classification.route(keep)[0], 'KEEP')
        unsure = classification.normalize({'answers': answers(one_c=.9, commercial=.9, relevance=1)})
        unsure['confidence'] = .2
        self.assertEqual(classification.route(unsure)[0], 'REVIEW')
        vacancy = classification.normalize({'answers': answers(
            nature='employment_vacancy', commercial=.05, relevance=0)})
        self.assertEqual(classification.route(vacancy)[0], 'REJECT')
        offer = classification.normalize({'answers': answers(
            nature='service_offer', commercial=.02, relevance=0)})
        self.assertEqual(classification.route(offer)[0], 'REJECT')
        # A truncated description must never be rejected for missing evidence.
        self.assertEqual(classification.route(vacancy, excerpt=True)[0], 'REVIEW')

    def test_evidence_is_verbatim_source_text(self):
        values = classification.normalize({'answers': answers(
            work_project_development=.9, work_integration=.9, housing=.9)})
        quotes = classification.evidence(TEXT, values)
        self.assertTrue(quotes)
        self.assertTrue(all(quote in TEXT for quote in quotes))
        self.assertFalse(any('выдум' in quote for quote in quotes))


class ValidationTests(unittest.TestCase):
    def test_invalid_classification_becomes_review_never_reject(self):
        checked = validation.validate_classification(
            {'nature': 'CLIENT_PROJECT', 'work_types': {'PROJECT_DEVELOPMENT': 'high'},
             'relevance': 140, 'confidence': 2}, source=TEXT)
        self.assertFalse(checked['ok'])
        self.assertTrue(checked['issues'])
        self.assertEqual(validation.safe_route('KEEP', checked)[0], 'REVIEW')
        self.assertEqual(validation.safe_route('REJECT', checked)[0], 'REVIEW')

    def test_quotes_outside_the_publication_are_not_confirmed(self):
        checked = validation.validate_classification(
            {'nature': 'CLIENT_PROJECT', 'work_types': {'PROJECT_DEVELOPMENT': .9},
             'relevance': 90, 'confidence': .9,
             'evidence': ['Доработать отчёт в 1С:ЖКХ', 'Гарантируем оплату вперёд']}, source=TEXT)
        self.assertTrue(checked['ok'])
        self.assertEqual(checked['values']['evidence'], ['Доработать отчёт в 1С:ЖКХ'])
        self.assertEqual(checked['values']['unverified_evidence'], ['Гарантируем оплату вперёд'])

    def test_service_offer_with_high_relevance_is_a_contradiction(self):
        checked = validation.validate_classification(
            {'nature': 'SERVICE_OFFER', 'work_types': {'SUPPORT': .8}, 'relevance': 88, 'confidence': .9},
            source=TEXT)
        self.assertFalse(checked['ok'])
        self.assertTrue(any('contradiction' in issue for issue in checked['issues']))

    def test_dossier_separates_confirmed_inferred_unknown(self):
        raw = {'summary': 'Доработка отчёта', 'task_category': 'development', 'work_kind': 'customization',
               'configuration': '1C:ЖКХ', 'configuration_quote': '1С:ЖКХ',
               'facts': ['Доработать отчёт в 1С:ЖКХ', 'Клиент обещал премию'],
               'assumptions': ['Вероятно, типовая конфигурация'], 'unknowns': ['Версия платформы'],
               'budget': {'amount': 40000, 'currency': 'RUB', 'quote': 'Бюджет 40 000 руб.'},
               'deadline': {'text': '30.11.2026', 'quote': 'Срок до 30.11.2026'},
               'functional_requirements': ['Добавить колонку'], 'deliverables': ['Отчёт'],
               'confidence': .8, 'recommendation': 'respond',
               'estimated_hours': {'min': 2, 'max': 4, 'reason': 'колонка'}}
        state = {'title': '', 'description': TEXT, 'description_excerpt': False}
        parsed = dossier.parse(raw, state)
        self.assertEqual(parsed['configuration'], '1C:ЖКХ')
        self.assertEqual(parsed['facts'], ['Доработать отчёт в 1С:ЖКХ'])
        self.assertEqual(parsed['functional_requirements'], ['Добавить колонку'])
        self.assertEqual(parsed['budget']['amount'], 40000)
        checked = validation.validate_dossier(parsed, source=TEXT)
        self.assertTrue(checked['ok'])
        self.assertEqual(checked['separation'], {'confirmed': 1, 'inferred': 1, 'unknown': 1})

    def test_unknown_configuration_is_never_invented(self):
        raw = {'summary': 'Задача', 'configuration': '1C:УТ', 'configuration_quote': 'УТ 11.5'}
        parsed = dossier.parse(raw, {'title': '', 'description': TEXT, 'description_excerpt': False})
        self.assertEqual(parsed['configuration'], 'UNKNOWN')
        self.assertEqual(parsed['configuration_quote'], '')

    def test_unquoted_budget_and_deadline_are_dropped(self):
        raw = {'summary': 'Задача', 'budget': {'amount': 90000, 'currency': 'RUB', 'quote': 'бюджет 90 000'},
               'deadline': {'text': 'завтра', 'quote': 'срочно'}}
        parsed = dossier.parse(raw, {'title': '', 'description': TEXT, 'description_excerpt': False})
        self.assertIsNone(parsed['budget'])
        self.assertIsNone(parsed['deadline'])


class RankingTests(unittest.TestCase):
    LEAD = {'route': 'KEEP', 'employment': 'Фриланс-заказ', 'salary_from': 40000, 'salary_to': 40000,
            'currency': 'RUB', 'published_at': '2026-11-20T10:00:00+00:00', 'deadline': '2026-11-25',
            'dossier': {'complexity': 'low', 'repeatability': 'high', 'product_potential': 'medium',
                        'urgency': 'high', 'configuration': '1C:ЖКХ', 'unknowns': ['Версия']},
            'qualification': {'value': {'confidence': .9}}}

    def test_dimensions_are_separate_and_unknown_budget_is_not_zero(self):
        classification_value = {'nature': 'CLIENT_PROJECT', 'relevance': 95, 'confidence': .9,
                                'work_types': {'PROJECT_DEVELOPMENT': .9, 'INTEGRATION': .8}}
        value = ranking.priorities(dict(self.LEAD), classification=classification_value)
        dimensions = value['dimensions']
        self.assertEqual(set(dimensions), {'TECHNICAL_FIT', 'COMMERCIAL_VALUE', 'URGENCY', 'INFORMATION_RELIABILITY'})
        self.assertGreaterEqual(dimensions['TECHNICAL_FIT']['value'], 80)
        self.assertIsNotNone(dimensions['COMMERCIAL_VALUE']['value'])
        self.assertIsNotNone(value['overall'])
        no_budget = dict(self.LEAD, salary_from=None, salary_to=None)
        self.assertIsNone(ranking.priorities(no_budget, classification=classification_value)['dimensions']
                          ['COMMERCIAL_VALUE']['value'])
        self.assertGreaterEqual(value['overall'], 0)
        self.assertLessEqual(value['overall'], 100)

    def test_weights_are_configurable(self):
        classification_value = {'nature': 'CLIENT_PROJECT', 'relevance': 90, 'confidence': .9,
                                'work_types': {'PROJECT_DEVELOPMENT': .9}}
        with patch.dict(os.environ, {'RADAR_PRIORITY_WEIGHT_URGENCY': '0'}):
            value = ranking.priorities(dict(self.LEAD), classification=classification_value)
        self.assertEqual(value['dimensions']['URGENCY']['weight'], 0)

    def test_rejected_publication_has_zero_priority(self):
        value = ranking.priorities(dict(self.LEAD, route='REJECT'))
        self.assertTrue(value['rejected'])
        self.assertEqual(value['overall'], 0)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'RADAR_MVP_ENABLED': '1', 'RADAR_CLOUD_SOURCES': 'manual',
                                      'RADAR_JEV_ENABLED': '1', 'RADAR_DAILY_MODEL_CALLS': '8',
                                      'RADAR_MAX_RETRIES': '1', 'PLUSVIBE_API_KEY': 'sk-pv-test'}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(tmp.name) / 'intelligence.sqlite3')

    def add(self, identity='lead', title='Доработка отчёта 1С:ЖКХ', description=TEXT):
        return self.store.upsert(normalize_vacancy({'id': identity, 'title': title,
                                                    'description': description}, source='manual'),
                                 auto_pipeline=True)[0]

    @staticmethod
    def deep_ai(**payload):
        class Analyzer:
            def chat(self, messages, **kwargs):
                return json.dumps({'summary': 'Доработка отчёта ЖКХ', 'task_category': 'development',
                                   'work_kind': 'customization', 'configuration': '1C:ЖКХ',
                                   'configuration_quote': '1С:ЖКХ', 'facts': ['Доработать отчёт в 1С:ЖКХ'],
                                   'functional_requirements': ['Добавить колонку'], 'confidence': .8,
                                   'recommendation': 'respond', **payload})
        return Analyzer

    def test_keep_lead_gets_classification_dossier_validation_and_priorities(self):
        lead = self.add()
        with jev():
            self.assertEqual(process_one(self.store)['status'], 'completed')
        item = self.store.get(lead)
        self.assertEqual(item['route'], 'KEEP')
        self.assertEqual(item['commercial_classification']['values']['nature'], 'CLIENT_PROJECT')
        self.assertEqual(item['commercial_classification']['values']['work_types']['INTEGRATION'], .8)
        self.assertIn('ЖКХ', item['commercial_classification']['explanation'])
        self.assertEqual(process_one(self.store, ai_factory=self.deep_ai())['status'], 'completed')
        item = self.store.get(lead)
        self.assertTrue(item['validation']['ok'])
        self.assertEqual(item['dossier']['configuration'], '1C:ЖКХ')
        self.assertEqual(item['dossier']['functional_requirements'], ['Добавить колонку'])
        self.assertEqual(item['priorities']['dimensions']['TECHNICAL_FIT']['value'] is not None, True)
        self.assertEqual(item['commercial_rank'], item['priorities']['overall'])
        runs = self.store.intelligence_runs(lead)
        self.assertEqual([run['stage'] for run in runs], ['deep', 'qualify'])
        self.assertEqual(runs[1]['prompt_version'], classification.VERSION)
        self.assertEqual(runs[0]['prompt_version'], dossier.VERSION)
        self.assertEqual(runs[0]['model'], 'deepseek-v4.1-flash-1017')
        self.assertEqual(len(runs[0]['source_hash']), 64)
        self.assertEqual(runs[1]['prompt_tokens'], 900)

    def test_reject_is_preserved_for_audit_without_a_paid_analysis(self):
        lead = self.add('offer', 'Аренда сертификатов 1С', 'Сдам сертификат 1С:ЖКХ')
        with jev(nature='service_offer', commercial=.02, relevance=0):
            self.assertEqual(process_one(self.store)['status'], 'completed')
        item = self.store.get(lead)
        self.assertEqual(item['route'], 'REJECT')
        self.assertEqual(self.store.count(), 1)
        self.assertIsNone(process_one(self.store, ai_factory=self.deep_ai()))
        self.assertIn(lead, [row['id'] for row in self.store.list(route='REJECT')])

    def test_reject_secondary_analysis_flags_a_false_negative_without_reopening(self):
        lead = self.add('offer', 'Аренда сертификатов 1С', 'Сдам сертификат 1С:ЖКХ')
        with patch.dict(os.environ, {'RADAR_REJECT_ANALYSIS': '1'}):
            with jev(nature='service_offer', commercial=.02, relevance=0):
                process_one(self.store)
            self.assertEqual(process_one(self.store, ai_factory=self.deep_ai())['status'], 'completed')
        item = self.store.get(lead)
        self.assertEqual(item['route'], 'REJECT')
        self.assertTrue(item['validation'].get('false_negative_suspect'))
        self.assertIn('reject_analysis_reviewed', [event['type'] for event in self.store.history(lead)])

    def test_low_confidence_favours_review_and_still_gets_analysis(self):
        lead = self.add()
        with jev(confidence=.3, relevance=1):
            process_one(self.store)
        self.assertEqual(self.store.get(lead)['route'], 'REVIEW')
        self.assertEqual(process_one(self.store, ai_factory=self.deep_ai())['status'], 'completed')

    def test_invalid_jev_answer_retries_then_reviews_never_rejects(self):
        lead = self.add()
        with patch('radar.qualification.open_jev', side_effect=lambda *_a, **_k: io.BytesIO(b'{broken')):
            self.assertEqual(process_one(self.store)['status'], 'retry_scheduled')
            with self.store.connect() as con:
                con.execute("UPDATE processing_jobs SET available_at=datetime('now','-1 seconds')")
            self.assertEqual(process_one(self.store)['status'], 'failed')
        item = self.store.get(lead)
        self.assertEqual(item['route'], 'REVIEW')

    def test_invalid_dossier_fails_safely_without_reject(self):
        lead = self.add()
        with jev():
            process_one(self.store)
        with patch('radar.dossier.analyze', side_effect=ProviderError('DeepSeek: некорректный JSON')):
            outcome = process_one(self.store)
        self.assertIn(outcome['status'], ('retry_scheduled', 'failed'))
        item = self.store.get(lead)
        self.assertEqual(item['route'], 'KEEP')
        self.assertEqual(item['dossier'], {})

    def test_changed_publication_invalidates_analysis_stages(self):
        lead = self.add()
        with jev():
            process_one(self.store)
        process_one(self.store, ai_factory=self.deep_ai())
        self.assertTrue(self.store.get(lead)['dossier'])
        self.store.upsert(normalize_vacancy({'id': 'lead', 'title': 'Доработка отчёта 1С:ЖКХ',
                                             'description': TEXT + ' Добавить ещё одну колонку.'},
                                            source='manual'), auto_pipeline=True)
        item = self.store.get(lead)
        self.assertEqual((item['commercial_classification'], item['dossier'], item['validation']), ({}, {}, {}))
        self.assertEqual(item['pipeline_state'], 'queued')

    def test_answer_distributions_are_not_treated_as_quotes(self):
        checked = validation.validate_classification(
            {'nature': 'CLIENT_PROJECT', 'work_types': {'SUPPORT': .9}, 'relevance': 80, 'confidence': .8,
             'evidence': {'nature': {'confidence': .9}, 'relevance': {'confidence': .8}}}, source=TEXT)
        self.assertEqual(checked['values']['evidence'], [])
        self.assertIn('answer_evidence', checked['values'])
        self.assertFalse(any('цитат не найдены' in warning for warning in checked['warnings']))


    def test_each_lead_is_analysed_independently(self):
        first = self.add('a', 'Доработка отчёта 1С:ЖКХ', TEXT)
        second = self.add('b', 'Интеграция 1С с сайтом', 'Настроить обмен с сайтом по API')
        with jev() as sender:
            process_one(self.store)
            process_one(self.store)
        self.assertEqual(sender.call_count, 2)
        states = [json.loads(call.args[0].data)['state'] for call in sender.call_args_list]
        self.assertEqual([state['title'] for state in states], ['Доработка отчёта 1С:ЖКХ', 'Интеграция 1С с сайтом'])
        self.assertTrue(all('history' not in state and 'messages' not in state for state in states))
        hashes = {run['source_hash'] for lead in (first, second) for run in self.store.intelligence_runs(lead)}
        self.assertEqual(len(hashes), 2)

