"""Evaluate the intelligence engine against the manually labelled reference set.

Recorded mode reads stored analyses from a Radar database; live mode runs the
pipeline over a bounded number of items using the configured provider key.

    python -m tests.evaluate_intelligence --db data/intelligence-live.sqlite3
    python -m tests.evaluate_intelligence --live --limit 3

Configurations: A) Jev only, B) DeepSeek only, C) Jev + DeepSeek,
D) Jev + DeepSeek + validation.
"""
import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from radar import classification, dossier, qualification, ranking
from radar.core import normalize_vacancy
from radar.pipeline import process_one
from radar.storage import Store

DATASET = Path('data/reference/labelled.json')
REQUIRED = ('summary', 'task_category', 'work_kind', 'configuration', 'complexity',
            'functional_requirements', 'unknowns', 'questions')


def load(path=DATASET):
    return json.loads(Path(path).read_text(encoding='utf-8'))['items']


def jev_route(lead):
    values = (lead.get('commercial_classification') or {}).get('values')
    if values and values.get('work_types'):
        return classification.route(values)[0]
    legacy = (lead.get('qualification') or {}).get('value')
    if legacy:
        return qualification.route(legacy)[0]
    return 'REVIEW'


def deep_route(lead):
    recommendation = (lead.get('dossier') or {}).get('recommendation')
    return {'respond': 'KEEP', 'review': 'REVIEW', 'decline': 'REJECT'}.get(recommendation, 'REVIEW')


def validated_route(lead):
    route = lead.get('route') or 'REVIEW'
    if lead.get('validation') and not lead['validation'].get('ok', True):
        return 'REVIEW'
    return route


def scores(pairs):
    """Positive class is KEEP; REVIEW is neither a keep nor a reject."""
    keep = [label for label, _ in pairs if label == 'KEEP']
    reject = [label for label, _ in pairs if label == 'REJECT']
    predicted_keep = [pred for _, pred in pairs if pred == 'KEEP']
    true_keep = [pred for label, pred in pairs if label == 'KEEP' and pred == 'KEEP']
    false_keep = [pred for label, pred in pairs if label == 'REJECT' and pred == 'KEEP']
    false_reject = [pred for label, pred in pairs if label == 'KEEP' and pred == 'REJECT']
    return {
        'items': len(pairs),
        'precision': round(len(true_keep) / len(predicted_keep), 3) if predicted_keep else None,
        'recall': round(len(true_keep) / len(keep), 3) if keep else None,
        'false_reject_rate': round(len(false_reject) / len(keep), 3) if keep else None,
        'false_keep_rate': round(len(false_keep) / len(reject), 3) if reject else None,
        'accuracy': round(sum(label == pred for label, pred in pairs) / len(pairs), 3) if pairs else None,
    }


def technical_accuracy(records):
    work_hits = work_total = config_hits = 0
    for item, lead in records:
        values = (lead.get('commercial_classification') or {}).get('values') or {}
        predicted = {key for key, value in (values.get('work_types') or {}).items() if value >= .5}
        expected = set(item['work_types'])
        work_total += len(expected | predicted)
        work_hits += len(expected & predicted)
        actual = (lead.get('dossier') or {}).get('configuration')
        if actual:
            config_hits += int(actual == item['configuration'])
    return {'work_types': round(work_hits / work_total, 3) if work_total else None,
            'configuration': round(config_hits / len(records), 3) if records else None}


def completeness(records):
    filled = total = 0
    for _, lead in records:
        dossier = lead.get('dossier') or {}
        for key in REQUIRED:
            total += 1
            value = dossier.get(key)
            filled += int(bool(value) and value != 'UNKNOWN')
    return round(filled / total, 3) if total else None


def cost(store):
    runs = []
    with store.connect() as con:
        runs = [dict(row) for row in con.execute(
            'SELECT stage,duration_ms,prompt_tokens,completion_tokens FROM intelligence_runs')]
    if not runs:
        return {'runs': 0}
    durations = [row['duration_ms'] for row in runs if row['duration_ms'] is not None]
    tokens = sum((row['prompt_tokens'] or 0) + (row['completion_tokens'] or 0) for row in runs)
    return {'runs': len(runs), 'avg_duration_ms': round(sum(durations) / len(durations)) if durations else None,
            'total_tokens': tokens,
            'tokens_per_publication': round(tokens / len({row['stage'] for row in runs})) if runs else None}


def evaluate(store, items):
    records = []
    for item in items:
        lead = store.find_by_title(item['title'])
        if lead:
            records.append((item, lead))
    pairs = {'A_jev': [], 'B_deepseek': [], 'C_combined': [], 'D_validated': []}
    for item, lead in records:
        pairs['A_jev'].append((item['label'], jev_route(lead)))
        pairs['B_deepseek'].append((item['label'], deep_route(lead)))
        pairs['C_combined'].append((item['label'], lead.get('route') or 'REVIEW'))
        pairs['D_validated'].append((item['label'], validated_route(lead)))
    return {'matched': len(records), 'dataset': len(items),
            'metrics': {name: scores(value) for name, value in pairs.items()},
            'technical': technical_accuracy(records), 'dossier_completeness': completeness(records),
            'usage': cost(store)}



def sample(items, limit):
    """Deterministic balanced sample so every labelled class is represented."""
    buckets = {}
    for item in items:
        buckets.setdefault(item['label'], []).append(item)
    out = []
    while len(out) < limit and any(buckets.values()):
        for label in ('KEEP', 'REJECT', 'REVIEW'):
            if buckets.get(label) and len(out) < limit:
                out.append(buckets[label].pop(0))
    return out


def run_live(items, limit, db=''):
    """Bounded live run: one independent Jev request and one DeepSeek request per item."""
    from main import ROOT, load_env
    load_env(ROOT / '.env')
    os.environ.update({'RADAR_MVP_ENABLED': '1', 'RADAR_JEV_ENABLED': '1',
                       'RADAR_CLOUD_SOURCES': 'manual', 'RADAR_INTELLIGENCE_V2': '1',
                       'RADAR_DAILY_MODEL_CALLS': str(max(2, limit * 2)), 'RADAR_MAX_RETRIES': '0'})
    if db:
        store = Store(Path(db))
    else:
        tmp = tempfile.TemporaryDirectory()
        store = Store(Path(tmp.name) / 'live-evaluation.sqlite3')
        store._tmp = tmp  # keep the directory alive for the duration of the run
    for item in sample(items, limit):
        store.upsert(normalize_vacancy({'id': item['id'], 'title': item['title'],
                                        'description': item['description']}, source='manual'),
                     auto_pipeline=True)
        process_one(store)
        process_one(store)
    return store


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Evaluate the Radar intelligence engine')
    parser.add_argument('--db', default='data/leads.sqlite3')
    parser.add_argument('--dataset', default=str(DATASET))
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--limit', type=int, default=3)
    parser.add_argument('--out', default='')
    parser.add_argument('--db-out', default='')
    args = parser.parse_args()
    dataset = load(args.dataset)
    store = run_live(dataset, args.limit, args.db_out) if args.live else Store(Path(args.db))
    report = {'mode': 'live' if args.live else 'recorded', 'dataset': args.dataset,
              'prompt_versions': {'jev': classification.VERSION, 'deepseek': dossier.VERSION,
                                  'ranking': ranking.VERSION},
              **evaluate(store, dataset)}
    text = json.dumps(report, ensure_ascii=False, indent=1)
    if args.out:
        Path(args.out).write_text(text, encoding='utf-8')
    print(text)