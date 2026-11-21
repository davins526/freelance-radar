"""Opt-in single-case PlusVibe smoke. Default: print budget estimate, no network."""
import argparse
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
from unittest.mock import patch

from .ai import PLUSVIBE, PLUSVIBE_PAID_MODEL, CloudAnalyzer, cloud_configuration
from .control_sample import records
from .core import normalize_vacancy
from .jev_http import open_jev
from .pipeline import process_one
from .qualification import MODEL
from .storage import Store


def rate(value):
    try:
        result = Decimal(value)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError('Нужен тариф в рублях') from error
    if not result.is_finite() or result <= 0:
        raise argparse.ArgumentTypeError('Нужен положительный тариф')
    return result


def run(path):
    from main import ROOT, load_env

    # Only a new file in the ignored data directory; never reset an existing run.
    path = path.resolve()
    if path.parent != (ROOT / 'data').resolve() or not path.name.startswith('control-') or path.suffix != '.sqlite3':
        raise SystemExit('Используйте новый путь data/control-*.sqlite3')
    load_env(ROOT / '.env')
    provider, key = cloud_configuration()
    if provider != PLUSVIBE or not key.startswith('sk-pv-'):
        raise SystemExit('Требуется настроенный PlusVibe')
    path.parent.mkdir(exist_ok=True)
    with path.open('xb'):
        pass
    with patch.dict(os.environ, {'RADAR_MVP_ENABLED':'1', 'RADAR_JEV_ENABLED':'1', 'RADAR_JEV_MODEL':MODEL,
                                'RADAR_DEEP_MODEL':PLUSVIBE_PAID_MODEL, 'RADAR_TEAM_PROFILE':'{}',
                                'RADAR_MAX_RETRIES':'0', 'RADAR_DAILY_MODEL_CALLS':'2', 'RADAR_DEEP_REVIEW':'0',
                                'RADAR_CLOUD_SOURCES':'fl'}):
        store = Store(path)
        entry = records()[0]
        publication = normalize_vacancy(entry['publication'], source=entry['source'])
        lead_id, _ = store.upsert(publication, auto_pipeline=True)
        first = process_one(store)
        lead = store.get(lead_id)
        out = {'case': entry['id'], 'jev': first, 'route': lead['route'],
               'jev_usage': lead['qualification'].get('usage'), 'deep': None}
        if first['status'] == 'completed' and lead['automatic_route'] == 'KEEP':
            used = False
            def single_post(req, timeout):
                nonlocal used
                if used:
                    raise TimeoutError('Повторы в контрольном прогоне запрещены')
                used = True
                return open_jev(req, timeout=timeout)
            out['deep'] = process_one(store, ai_factory=lambda:CloudAnalyzer(key, PLUSVIBE_PAID_MODEL,
                                                                             single_post, provider=provider))
        actual = Store(path).get(lead_id)
        out['dossier_saved'] = bool(actual['dossier'])
        out['attractiveness'] = actual.get('commercial', {}).get('attractiveness')
        with store.connect() as con:
            out['attempts'] = {row[0]: row[1] for row in con.execute('SELECT stage,COUNT(*) FROM model_calls GROUP BY stage')}
            usage = con.execute("SELECT json_extract(result,'$.usage') FROM model_results WHERE stage='deep'").fetchone()
        out['deep_usage'] = json.loads(usage[0]) if usage and usage[0] else None
        return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--jev-rub-per-million', type=rate, help='Подтверждённый тариф PlusVibe для Jev 1.14')
    parser.add_argument('--run', type=Path, metavar='NEW_TEST_DB', help='Ровно один кейс, не более двух запросов')
    args = parser.parse_args()
    deep = Decimal(1500 * 2 + 1800 * 8) / 1_000_000
    jev = args.jev_rub_per_million * 2000 / 1_000_000 if args.jev_rub_per_million is not None else None
    print(json.dumps({'example_token_allowance': {'jev_input':2000, 'deep_input':1500, 'deep_output':1800},
                      'deep_per_case_rub_estimate': str(deep), 'jev_per_case_rub_estimate': str(jev) if jev is not None else None,
                      'max_cases_per_live_run': 1, 'max_posts_per_live_run': 2}, indent=2), flush=True)
    if args.run:
        if jev is None:
            parser.error('Перед --run укажите подтверждённый тариф Jev')
        print(json.dumps(run(args.run), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()