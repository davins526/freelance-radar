"""Repeatable, synthetic control corpus and offline checks. Never loads .env."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from . import dossier, qualification
from .core import normalize_vacancy
from .pipeline import cached
from .storage import Store


SCENARIOS = (
    ('development', 'add a column to a utility billing report'),
    ('development', 'export reconciliation rows to CSV from an existing report'),
    ('development', 'fix rounding in an existing invoicing report'),
    ('development', 'add two fields to an existing print form'),
    ('consultation', 'teach staff to reconcile existing totals; no code changes'),
    ('consultation', 'explain how standard permissions work; no development'),
    ('consultation', 'walk through an existing month-end workflow; no coding'),
    ('unclear', 'help with month end; scope and budget to be agreed'),
    ('other', 'deliver parcels; no accounting or software work'),
)
CONFIGS = ('1С ЖКХ', '1С:Бухгалтерия', '1С:Управление торговлей', '1С:ЗУП', '1С ERP')


def records():
    """45 distinct scenarios, then five exact cross-platform copies of scoped projects."""
    rows = []
    for config_index, config in enumerate(CONFIGS):
        for n, (label, action) in enumerate(SCENARIOS):
            pk = len(rows) + 1
            platform = config if label != 'other' else 'no business software'
            raw = {'id': f'control-{pk:02}', 'name': f'{platform}: {action}',
                   'description': f'Fictional brief for cohort {config_index + 1}: {action}. '
                                  f'System: {platform}. This fixture has no real customer data.',
                   'employer': {'name': f'Synthetic company {config_index + 1}'},
                   'published_at': '2026-11-20T10:00:00Z',
                   'alternate_url': f'https://example.invalid/fl/{pk}',
                   'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}}
            if n < 7 and n not in (2, 5):
                budget = 6000 + 1000 * n
                raw['salary'] = {'from': budget, 'to': budget, 'currency': 'USD' if config_index == 4 else 'RUB'}
            rows.append({'id': pk, 'expected': label, 'source': 'fl', 'publication': raw})
    for index in range(0, 45, 9):
        first = rows[index]
        pk = len(rows) + 1
        rows.append({**first, 'id': pk, 'source': '1clancer', 'duplicate_of': first['id'],
                     'publication': {**first['publication'], 'id': f'control-{pk:02}',
                                     'alternate_url': f'https://example.invalid/lancer/{pk}'}})
    return rows


def verify_offline(store):
    ids = {}
    for row in records():
        lead = normalize_vacancy(row['publication'], source=row['source'])
        pk, status = store.upsert(lead)
        assert status == 'added'
        assert store.upsert(lead) == (pk, 'existing')
        ids[row['id']] = pk
        trace = store.provenance(pk)
        assert trace['master_id'] == ids[row.get('duplicate_of', row['id'])]
    parsed = 0
    profits = 0
    for row in records():
        lead = store.get(ids[row['id']])
        if row['expected'] not in ('development', 'consultation'):
            continue
        # Contract fixture, not a model prediction.
        payload = {'summary': 'Synthetic parser check', 'facts': [lead['title'], 'unsupported claim'],
                   'complexity': 'low', 'estimated_hours': {'min': 1, 'max': 2, 'reason': 'Fixture'}}
        parsed_dossier = dossier.parse(payload, dossier.state_for(lead))
        assert parsed_dossier['facts'] == [lead['title']]
        score = dossier.commercial({**lead, 'dossier': parsed_dossier}, now=datetime(2026,11,21,tzinfo=timezone.utc))
        assert 0 <= score['attractiveness'] <= 100
        if lead['salary_from'] is None or lead['currency'] != 'RUB':
            assert score['profit_rub'] is None
        else:
            assert score['profit_rub'] == [lead['salary_from'] - 2000, lead['salary_to'] - 1000]
            profits += 1
        parsed += 1
    # Use the actual cache key on both exact duplicates and a repeated import.
    calls = 0
    def invoke():
        nonlocal calls
        calls += 1
        return {'fixture': True}
    for stage, model, version, state in (('qualify', qualification.MODEL, qualification.VERSION, qualification.state_for),
                                         ('deep', 'deepseek-v4.1-flash-1017', dossier.VERSION, dossier.state_for)):
        for n in (1, 46, 1):
            lead = store.get(ids[n])
            assert cached(store, lead, stage, model, version, state(lead), invoke) == {'fixture': True}
    assert calls == 2
    return {'publications': store.count(), 'masters': len(store.list(include_duplicates=False)),
            'labels': dict(Counter(row['expected'] for row in records())), 'dossier_fixtures': parsed,
            'profits_verified': profits, 'cache_hits': 4, 'external_calls': 0}


if __name__ == '__main__':
    with TemporaryDirectory() as path, patch.dict('os.environ', {'RADAR_HOURLY_COST_RUB': '1000', 'RADAR_DAILY_MODEL_CALLS': '2',
                                                                 'RADAR_TEAM_PROFILE': '{}'}):
        print(json.dumps(verify_offline(Store(Path(path) / 'control.sqlite3')), indent=2))