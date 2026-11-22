"""Scoped cloud qualification of a curated lead batch (pilot runs).

Runs the real pipeline for an explicit list of lead ids only: every other queued job is
left untouched, so the run cannot spend model budget on leads outside the selection.

    python tools/pilot_qualify.py --ids 230,242,243 [--limit 20] [--dry-run]

Budget is configuration, not a constant: `RADAR_DAILY_MODEL_CALLS` caps the day,
`RADAR_CLOUD_SOURCES` allows the sources, `RADAR_DEEP_REVIEW` decides whether REVIEW
leads also get a dossier. The script refuses more than 20 ids and stops before queueing
when the remaining daily budget cannot cover the batch.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import main  # noqa: E402  (loads .env exactly like the app)
from radar import taskkind  # noqa: E402
from radar.pipeline import process_one  # noqa: E402
from radar.settings import database_path, flag, number, selected  # noqa: E402
from radar.storage import Store  # noqa: E402

MAX_LEADS = 20
# Catalogue tariffs, ₽ per 1M tokens (docs/INTELLIGENCE_ENGINE.md, section «Стоимость»).
TARIFF = {'typesafe/jev-1.14': (7.4, 0.0), 'deepseek-v4.1-flash-1017': (2.0, 8.0)}


def estimate_cost(model, prompt, completion):
    rate_in, rate_out = TARIFF.get(model, (0.0, 0.0))
    return ((prompt or 0) * rate_in + (completion or 0) * rate_out) / 1_000_000


def calls_today(store):
    with store.connect() as con:
        return con.execute("SELECT COUNT(*) FROM model_calls "
                           "WHERE called_at>=datetime('now','start of day')").fetchone()[0]


def snapshot(store, ids):
    with store.connect() as con:
        calls = con.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0]
        today = con.execute("SELECT COUNT(*) FROM model_calls "
                            "WHERE called_at>=datetime('now','start of day')").fetchone()[0]
        states = {row[0]: row[1] for row in con.execute(
            "SELECT status, COUNT(*) FROM processing_jobs GROUP BY status")}
        selected_jobs = [dict(row) for row in con.execute(
            'SELECT id,lead_id,stage,status FROM processing_jobs WHERE lead_id IN (%s) '
            'ORDER BY id' % ','.join('?' * len(ids)), ids)]
    return {'leads': store.count(), 'model_calls': calls, 'model_calls_today': today,
            'job_states': states, 'selected_jobs': selected_jobs}


def lead_rows(store, ids):
    rows = []
    with store.connect() as con:
        for lead_id in ids:
            row = con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()
            if not row:
                rows.append({'id': lead_id, 'missing': True})
                continue
            lead = dict(row)
            dossier = lead.get('dossier')
            if isinstance(dossier, str):
                try:
                    dossier = json.loads(dossier) if dossier.strip() else {}
                except ValueError:
                    dossier = {}
            if not isinstance(dossier, dict):
                dossier = {}
            kind, source = taskkind.resolve(lead.get('dossier'), lead.get('qualification'),
                                            lead.get('task_type') or '', lead['title'],
                                            lead['description'] or '')
            calls = [dict(item) for item in con.execute(
                'SELECT stage,model,status,total_tokens,prompt_tokens,completion_tokens,cost,'
                'duration_ms,error FROM model_calls WHERE lead_id=? ORDER BY id', (lead_id,))]
            for call in calls:
                call['estimated_cost'] = estimate_cost(call['model'], call['prompt_tokens'],
                                                       call['completion_tokens'])
            rows.append({'id': lead_id, 'source': lead['source'], 'title': lead['title'],
                         'url': lead['url'], 'budget': [lead['salary_from'], lead['salary_to']],
                         'route': lead['route'], 'manual_route': lead['manual_route'],
                         'task_kind': kind, 'task_kind_source': source,
                         'dossier': bool(dossier), 'dossier_category': dossier.get('task_category', ''),
                         'pipeline_state': lead['pipeline_state'], 'calls': calls})
    return rows


def main_cli():
    parser = argparse.ArgumentParser(description='Пилотная квалификация отобранных лидов')
    parser.add_argument('--ids', required=True, help='id лидов через запятую')
    parser.add_argument('--limit', type=int, default=MAX_LEADS, help=f'не более {MAX_LEADS}')
    parser.add_argument('--dry-run', action='store_true', help='показать план и выйти')
    parser.add_argument('--report', metavar='FILE', help='сохранить JSON-отчёт')
    args = parser.parse_args()

    main.load_env(ROOT / '.env')
    ids = list(dict.fromkeys(int(item) for item in args.ids.split(',') if item.strip()))
    limit = min(args.limit, MAX_LEADS)
    if not 1 <= len(ids) <= limit:
        parser.error(f'выбрано {len(ids)} лидов, допустимо 1..{limit}')

    store = Store(database_path(ROOT))
    cap = number('RADAR_DAILY_MODEL_CALLS', 30, 0, 1000)
    plan = {'db': str(store.path), 'leads': ids, 'cloud_sources': list(selected('RADAR_CLOUD_SOURCES')),
            'jev_model': os.getenv('RADAR_JEV_MODEL') or 'typesafe/jev-1.14',
            'deep_model': os.getenv('RADAR_DEEP_MODEL') or 'deepseek-v4.1-flash-1017',
            'daily_cap': cap, 'calls_today': calls_today(store),
            'deep_review': flag('RADAR_DEEP_REVIEW'), 'jev_enabled': flag('RADAR_JEV_ENABLED'),
            'max_retries': number('RADAR_MAX_RETRIES', 2, 0, 5),
            'planned_calls': {'qualify': len(ids), 'deep': len(ids) if flag('RADAR_DEEP_REVIEW') else 'KEEP only'}}
    print(json.dumps(plan, ensure_ascii=False, indent=2))

    before = snapshot(store, ids)
    print('ДО:', json.dumps(before['job_states'], ensure_ascii=False), 'model_calls:', before['model_calls'],
          'за сегодня:', before['model_calls_today'])
    missing = [lead_id for lead_id in ids if store.get(lead_id) is None]
    if missing:
        parser.error(f'лиды не найдены: {missing}')
    if not flag('RADAR_JEV_ENABLED'):
        parser.error('RADAR_JEV_ENABLED=0: квалификация будет пропущена, а не выполнена')
    remaining = cap - before['model_calls_today']
    worst = len(ids) * 2
    if remaining < len(ids):
        parser.error(f'остаток дневного лимита {remaining} меньше числа лидов {len(ids)}; '
                     'увеличьте RADAR_DAILY_MODEL_CALLS осознанно или уменьшите выборку')
    if args.dry_run:
        print('dry-run: остаток бюджета', remaining, 'худший случай вызовов', worst)
        return

    queued = []
    for lead_id in ids:
        job = store.queue_pipeline(lead_id) or {}
        queued.append(job)
        print(f'в очередь: лид {lead_id} → job {job.get("id")} ({job.get("status")}, created={job.get("created")})')

    started = time.monotonic()
    outcomes = []
    while True:
        outcome = process_one(store, lead_ids=ids)
        if outcome is None:
            break
        outcomes.append(outcome)
        print('этап:', json.dumps(outcome, ensure_ascii=False))
        if len(outcomes) > worst + 5:
            print('СТОП: больше заданий, чем ожидалось для выборки', file=sys.stderr)
            break
        if time.monotonic() - started > 1800:
            print('СТОП: 30 минут на прогон', file=sys.stderr)
            break

    after = snapshot(store, ids)
    rows = lead_rows(store, ids)
    spent = after['model_calls'] - before['model_calls']
    tokens = sum(call['total_tokens'] or 0 for row in rows for call in row['calls'])
    estimated = sum(call['estimated_cost'] for row in rows for call in row['calls'])
    report = {'plan': plan, 'before': before, 'after': after, 'outcomes': outcomes,
              'leads': rows, 'spent_calls': spent,
              'tokens': tokens, 'estimated_cost_rub': round(estimated, 4),
              'seconds': round(time.monotonic() - started, 1),
              'generated_at': datetime.now().isoformat(timespec='seconds')}
    print('\nПОСЛЕ:', json.dumps(after['job_states'], ensure_ascii=False), 'model_calls:', after['model_calls'],
          'потрачено вызовов:', spent, 'токенов:', tokens, '≈₽', round(estimated, 4))
    print('\n| лид | источник | маршрут | тип | источник типа | досье | вызовы | токены | ≈₽ |')
    for row in rows:
        calls = ','.join(f"{call['stage']}:{call['status']}" for call in row['calls']) or '—'
        row_tokens = sum(call['total_tokens'] or 0 for call in row['calls'])
        row_cost = sum(call['estimated_cost'] for call in row['calls'])
        print(f"| {row['id']} | {row.get('source','')} | {row.get('route') or '—'} | "
              f"{row.get('task_kind') or '—'} | {row.get('task_kind_source') or '—'} | "
              f"{'да' if row.get('dossier') else 'нет'} | {calls} | {row_tokens} | {row_cost:.4f} |")
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print('\nОтчёт:', args.report)
    failed = [item for item in outcomes if item.get('status') in ('failed', 'retry_scheduled')]
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main_cli())
