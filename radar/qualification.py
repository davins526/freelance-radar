"""TypeSafe decisions via the documented PlusVibe endpoint; routing stays in Python."""
import json
import math
import re
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request

from .settings import number
from .transport import ProviderError, retry_after
from .jev_http import network_error, open_jev, request_id
from .core import ONE_C_RE

MODEL = 'typesafe/jev-1.14'
URL = 'https://plusvibeapi.ru/v1/decisions'
VERSION = 'jev-radar/1'
UNRELATED_ROLE = re.compile(r'^\s*(?:бариста|курьер|водитель|мерчандайзер)(?:\s|[()/,:—-]|$)', re.I)


def rule_rejection(lead):
    """Filter only explicit non-team job roles, not missing information or uncertain projects."""
    if (lead['source'] in ('hh','superjob') and not lead.get('description_excerpt')
            and lead.get('project_type') != 'Проект / частичная' and UNRELATED_ROLE.match(lead['title'])
            and not ONE_C_RE.search(lead['title'] + ' ' + lead['description'])
            and not lead.get('config_names')):
        return 'Явно нерелевантная вакансия вне специализации 1С (локальное правило)'
    return None


def noul(text):
    return {'type': 'noul', 'instructions': text}


def choice(text, **criteria):
    return {'type': 'choice', 'instructions': text, 'criteria': criteria}


def score(text, low, middle, high):
    return {'type': 'score', 'instructions': text, 'criteria': [low, middle, high]}


QUESTIONS = {
    'commercial': noul('Is this a paid project, fixed deliverable, or contract engagement? Unknown price does not mean unpaid.'),
    'one_c': noul('Does the deliverable involve the 1C:Enterprise platform (not merely Bitrix)?'),
    'housing': noul('Does the requested work involve ЖКХ, utility billing, РКБ, personal utility accounts or ЕПД?'),
    'employment': noul('Is this explicitly ongoing salaried employment rather than an individual project?'),
    'configuration': choice('Identify only the referenced 1C configuration; use unknown if unspecified.',
        housing='1С ЖКХ or РКБ', accounting='Бухгалтерия / БП', trade='УТ', payroll='ЗУП', erp='1С ERP',
        other='another named 1C configuration', unknown='not stated or cannot determine'),
    'category': choice('Identify the principal deliverable.', report='report', processing='external processing',
        integration='integration or exchange', export='data export', import_data='data import',
        print_form='print form', fix='bug fix', consultation='consultation', support='ongoing support',
        other='other identified deliverable', unknown='cannot determine'),
    'fit': score('Assess fit for a team specializing in 1C development with a priority in ЖКХ.',
                 'unrelated to 1C', 'relevant but broad or unclear', 'clear commercial development in 1C'),
    'delegation': score('How readily could a qualified 1C contractor execute the defined scope?',
                        'cannot currently delegate', 'requires substantial clarification', 'clear bounded scope'),
    'repeatability': score('Can the deliverable be reused for similar businesses?',
                           'client-specific', 'partially reusable or unclear', 'common repeatable requirement'),
}


def probability(value, limit=1):
    return type(value) in (int, float) and 0 <= value <= limit and math.isfinite(value)


def state_for(lead):
    return {'title': lead['title'][:300], 'description': lead['description'][:7500],
            'description_excerpt': lead.get('description_excerpt', False), 'format': lead.get('employment', '')}


def route(values, *, excerpt=False):
    keep = number('RADAR_KEEP_THRESHOLD', 75, 1, 100)
    review = number('RADAR_REVIEW_THRESHOLD', 45, 0, keep - 1)
    confidence = number('RADAR_JEV_CONFIDENCE_PERCENT', 65, 0, 100) / 100
    one_c, commercial, employment = (values[name] for name in ('one_c', 'commercial', 'employment'))
    fit, certainty = values['preliminary_score'], values['confidence']
    if fit >= keep and certainty >= confidence and one_c >= .75 and commercial >= .70 and employment <= .30:
        return 'KEEP', 'Есть уверенные признаки коммерческой задачи по 1С'
    if not excerpt and fit < review and certainty >= confidence and (one_c <= .15 or (employment >= .90 and commercial <= .15)):
        return 'REJECT', 'Явно вне профиля 1С или подтверждённый штатный формат'
    return 'REVIEW', 'Недостаточно данных или признаки противоречивы'


def normalize(raw):
    answers = raw.get('answers') if isinstance(raw, dict) else None
    if not isinstance(answers, dict):
        raise ProviderError('Jev: отсутствует answers')
    values, evidence = {}, {}
    for name, question in QUESTIONS.items():
        answer = answers.get(name)
        primitive = question['type']
        if not isinstance(answer, dict) or answer.get('type', primitive) != primitive:
            raise ProviderError(f'Jev: неверный ответ {name}')
        value = answer.get(primitive)
        if primitive == 'noul' and probability(value):
            values[name] = value
        elif primitive == 'choice' and isinstance(value, str) and value in question['criteria']:
            values[name] = value
        elif primitive == 'score' and probability(value, len(question['criteria']) - 1) and probability(answer.get('confidence')):
            values[name] = 100 * value / (len(question['criteria']) - 1)
        else:
            raise ProviderError(f'Jev: некорректное значение {name}')
        if primitive != 'noul':
            details = {}
            if probability(answer.get('confidence')):
                details['confidence'] = answer['confidence']
            distribution = answer.get('probabilities')
            if isinstance(distribution, dict) and distribution and all(probability(p) for p in distribution.values()):
                details['probabilities'] = distribution
            if details:
                evidence[name] = details
    values['preliminary_score'] = values.pop('fit')
    values['confidence'] = answers['fit']['confidence']
    values['evidence'] = evidence
    return values


class JevClient:
    def __init__(self, key, *, model=MODEL, opener=None):
        if not key.startswith('sk-pv-'):
            raise ProviderError('Jev: требуется ключ PlusVibe')
        self.key, self.model, self.opener = key, model, opener or open_jev

    def classify(self, lead):
        request = Request(URL, data=json.dumps({'model': self.model, 'state': state_for(lead),
                           'questions': QUESTIONS}, ensure_ascii=False).encode(),
                          headers={'Content-Type': 'application/json', 'Accept': 'application/json'}, method='POST')
        request.add_unredirected_header('Authorization', 'Bearer ' + self.key)
        t = time.monotonic()
        phase = 'open'
        status = trace_id = None
        try:
            with self.opener(request, timeout=number('RADAR_JEV_TIMEOUT', 15, 1, 90)) as response:
                phase = 'response_body'
                status = getattr(response, 'status', None)
                trace_id = request_id(getattr(response, 'headers', None))
                body = response.read(256_001)
                if len(body) > 256_000:
                    raise ProviderError('Jev: превышен лимит размера ответа')
                raw = json.loads(body)
        except HTTPError as error:
            trace_id = request_id(error.headers)
            with error:
                cause = {504: 'upstream_timeout', 502: 'upstream_error', 407: 'proxy_error'}.get(error.code, '')
                if 300 <= error.code < 400:
                    cause = 'redirect_blocked'
                try:
                    if json.loads(error.read(4096)).get('error', {}).get('cause') == 'decisions_upstream_refused':
                        cause = 'decisions_upstream_refused'
                except (ValueError, AttributeError, OSError, HTTPException):
                    pass
                detail = f' ({cause})' if cause else ''
                trace = f', request_id={trace_id}' if trace_id else ''
                raise ProviderError(f'Jev: HTTP {error.code}{detail}{trace}', status=error.code,
                                    delay=retry_after((error.headers or {}).get('Retry-After')),
                                    transient=error.code == 429) from error
        except (OSError, HTTPException) as error:
            raise network_error(error, phase, status, trace_id) from error
        except ValueError as error:
            raise ProviderError('Jev: некорректный JSON') from error
        return {'value': normalize(raw), 'raw': raw, 'usage': raw.get('usage', {}),
                'duration_ms': round((time.monotonic() - t) * 1000), 'model': self.model,
                'http_status': status, 'request_id': trace_id}