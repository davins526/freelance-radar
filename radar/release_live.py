"""Opt-in RC acceptance: bounded real publications and real Jev/DeepSeek calls."""
import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from .ai import PLUSVIBE_PAID_MODEL, cloud_configuration
from .pipeline import process_one
from .qualification import MODEL as JEV_DEFAULT_MODEL
from .storage import Store

JEV_CAP = 50
DEEP_CAP = 25
MAX_STEPS = 200


def next_job(store, priority=(), stages=None):
    order, args = 'id', ()
    where = "status='queued' AND (available_at IS NULL OR available_at <= CURRENT_TIMESTAMP)"
    if stages:
        where += ' AND stage IN (%s)' % ','.join('?' for _ in stages)
        args += tuple(stages)
    if priority:
        cases = ' '.join('WHEN ? THEN %d' % index for index in range(len(priority)))
        order = 'CASE lead_id %s ELSE %d END, id' % (cases, len(priority))
        args += tuple(priority)
    with store.connect() as con:
        row = con.execute(f"SELECT id, stage FROM processing_jobs WHERE {where} ORDER BY {order} LIMIT 1", args).fetchone()
    return dict(row) if row else None


def stage_calls(store):
    stages = store.model_usage()['stages']
    return stages.get('qualify', {}).get('calls', 0), stages.get('deep', {}).get('calls', 0)


def process_bounded(store, *, jev_cap=JEV_CAP, deep_cap=DEEP_CAP, max_steps=MAX_STEPS, priority=()):
    """Run queued stages with hard per-stage caps; provider backoff is respected."""
    outcomes, stop = [], 'queue_empty'
    for _ in range(max_steps):
        jev_used, deep_used = stage_calls(store)
        allowed = tuple(stage for stage, used, cap in
                        (('qualify', jev_used, jev_cap), ('deep', deep_used, deep_cap)) if used < cap)
        if not allowed:
            stop = 'caps_reached'
            break
        if next_job(store, priority, allowed) is None:
            stop = 'queue_empty'
            break
        outcome = process_one(store, priority=priority, stages=allowed)
        if outcome is None:
            stop = 'queue_empty'
            break
        outcomes.append(outcome)
        if outcome.get('status') == 'retry_scheduled' and store.model_cooldown(outcome['stage']) > 0:
            stop = 'provider_cooldown'
            break
    else:
        stop = 'max_steps'
    return outcomes, stop


def select_no_signal(store, limit):
    """Most recent publications the local intake kept but did not queue."""
    with store.connect() as con:
        rows = con.execute("""SELECT id FROM leads WHERE demo=0 AND json_valid(intake)
            AND json_extract(intake,'$.decision')='no_signal'
            ORDER BY published_at DESC, id LIMIT ?""", (limit,)).fetchall()
    return [row['id'] for row in rows]


def calls_for(store, lead_id):
    with store.connect() as con:
        return [dict(row) for row in con.execute("""SELECT stage,model,status,error,prompt_tokens,
            completion_tokens,total_tokens,cost,duration_ms,called_at FROM model_calls
            WHERE lead_id=? ORDER BY id""", (lead_id,))]


def lead_report(store, lead_id):
    lead = store.get(lead_id)
    qualification = lead.get('qualification') or {}
    values = qualification.get('value') or {}
    deep = lead.get('dossier') or {}
    commercial = lead.get('commercial') or {}
    keys = ('one_c', 'integration', 'commercial', 'employment', 'non_order', 'sufficient',
            'preliminary_score', 'confidence', 'category', 'configuration', 'housing')
    return {
        'id': lead['id'], 'source': lead['source'], 'external_id': lead['external_id'],
        'title': lead['title'], 'url': lead['url'], 'published_at': lead['published_at'],
        'intake': lead.get('intake') or {}, 'route': lead['automatic_route'],
        'manual_route': lead['manual_route'], 'pipeline_state': lead['pipeline_state'],
        'effective_task_type': lead['effective_task_type'],
        'jev': {'model': qualification.get('model'), 'reason': qualification.get('reason'),
                'schema_version': qualification.get('schema_version'),
                'usage': qualification.get('usage'), 'values': {k: values.get(k) for k in keys}},
        'deep': {k: deep.get(k) for k in ('summary', 'task_category', 'work_kind', 'deliverable',
                 'fit_reason', 'configuration', 'platform_version', 'complexity', 'estimated_hours',
                 'recommendation', 'delegation_possible', 'repeatability', 'product_potential',
                 'external_systems', 'required_skills', 'facts', 'assumptions', 'unknowns',
                 'questions', 'risks', 'model')},
        'commercial': {k: commercial.get(k) for k in ('attractiveness', 'coverage', 'urgency',
                       'budget', 'profit_rub', 'opportunities')},
        'calls': calls_for(store, lead_id),
    }


def apply_router(store):
    """Re-derive stored routes from recorded Jev answers with the current deterministic router."""
    from . import qualification as jev
    changed = []
    with store.connect() as con:
        rows = con.execute("""SELECT id,qualification,route,description_excerpt,length(description) n
            FROM leads WHERE route<>'' AND json_valid(qualification)""").fetchall()
        for row in rows:
            payload = json.loads(row['qualification'])
            if payload.get('schema_version') != jev.VERSION or not isinstance(payload.get('value'), dict):
                continue
            route, reason = jev.route(payload['value'],
                                      excerpt=bool(row['description_excerpt'] or row['n'] > 7500))
            if route == row['route'] and reason == payload.get('reason'):
                continue
            payload.update(route=route, reason=reason, analyze=route in ('KEEP', 'REVIEW'))
            con.execute('UPDATE leads SET qualification=?,route=? WHERE id=?',
                        (json.dumps(payload, ensure_ascii=False), route, row['id']))
            cancelled = 0
            if route == 'REJECT':
                con.execute("UPDATE leads SET pipeline_state='rejected' WHERE id=?", (row['id'],))
                cancelled = con.execute("""UPDATE processing_jobs SET status='cancelled'
                    WHERE lead_id=? AND stage='deep' AND status='queued'""", (row['id'],)).rowcount
            changed.append({'id': row['id'], 'before': row['route'], 'after': route,
                            'reason': reason, 'cancelled_deep_jobs': cancelled})
    return changed


def run(path, *, sources_list, limit, no_signal, jev_cap, deep_cap, resume=False):
    from main import ROOT, load_env, search_sources

    path = path.resolve()
    if path.parent != (ROOT / 'data').resolve() or not path.name.startswith('acceptance-') or path.suffix != '.sqlite3':
        raise SystemExit('Используйте новый путь data/acceptance-*.sqlite3')
    load_env(ROOT / '.env')
    provider, key = cloud_configuration()
    if not key:
        raise SystemExit('Не настроен ключ облачного провайдера')
    path.parent.mkdir(exist_ok=True)
    if resume:
        if not path.exists():
            raise SystemExit('Нет базы для продолжения')
    else:
        with path.open('xb'):
            pass
    overrides = {
        'RADAR_MVP_ENABLED': '1', 'RADAR_JEV_ENABLED': '1', 'RADAR_DEEP_REVIEW': '1',
        'RADAR_CLOUD_SOURCES': ','.join(sources_list), 'RADAR_POLL_SOURCES': '',
        'RADAR_DAILY_MODEL_CALLS': str(jev_cap + deep_cap), 'RADAR_MAX_RETRIES': '1',
        'RADAR_JEV_TIMEOUT': '30', 'RADAR_CHAT_TIMEOUT': '90',
    }
    with patch.dict(os.environ, overrides):
        store = Store(path)
        config = {
            'provider': provider.name,
            'jev_model': os.getenv('RADAR_JEV_MODEL') or JEV_DEFAULT_MODEL,
            'deep_model': os.getenv('RADAR_DEEP_MODEL') or PLUSVIBE_PAID_MODEL,
            'cloud_sources': overrides['RADAR_CLOUD_SOURCES'],
            'daily_cap': int(overrides['RADAR_DAILY_MODEL_CALLS']),
            'jev_cap': jev_cap, 'deep_cap': deep_cap,
        }
        if resume:
            collection, chosen, queued_extra = {'items': []}, [], []
            with store.connect() as con:
                con.execute("UPDATE processing_jobs SET status='queued',started_at=NULL WHERE status='running'")
        else:
            collection = search_sources(store, {'sources': sources_list, 'limit': limit, 'auto_pipeline': True})
            chosen = select_no_signal(store, no_signal)
            queued_extra = [store.queue_pipeline(lead_id) for lead_id in chosen]
        rerouted = apply_router(store)
        with store.connect() as con:
            # Required cohorts first, then the most relevant work, so paid caps cannot skip them.
            ordered = con.execute("""SELECT id FROM leads WHERE demo=0 ORDER BY
                CASE WHEN source='freelancehunt' THEN 0 WHEN route='KEEP' THEN 1
                     WHEN route='REVIEW' THEN 2 ELSE 3 END, id""").fetchall()
            priority = [row['id'] for row in ordered]
        outcomes, stop = process_bounded(store, jev_cap=jev_cap, deep_cap=deep_cap, priority=priority)
        reopened = Store(path)
        with reopened.connect() as con:
            integrity = con.execute('PRAGMA quick_check').fetchone()[0]
            foreign_keys = con.execute('PRAGMA foreign_key_check').fetchall()
            jobs = {row['status']: row['n'] for row in con.execute(
                'SELECT status, COUNT(*) n FROM processing_jobs GROUP BY status')}
        leads = reopened.list(route='feed', limit=None)
        report = {
            'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'database': str(path.name), 'config': config,
            'collection': collection['items'], 'no_signal_selected': chosen,
            'no_signal_jobs': queued_extra, 'priority_cohorts': priority,
            'rerouted': rerouted,
            'outcomes': outcomes, 'stop': stop,
            'jobs': jobs, 'integrity': {'quick_check': integrity, 'foreign_key_rows': len(foreign_keys)},
            'model_usage': reopened.model_usage(),
            'feed_order': [{'id': row['id'], 'route': row['route'], 'type': row['effective_task_type'],
                            'rank': row['commercial_rank']} for row in leads],
            'leads': [lead_report(reopened, row['id']) for row in reopened.list(limit=None)],
        }
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True, help='Новый файл data/acceptance-*.sqlite3')
    parser.add_argument('--sources', default='openradar,freelancehunt')
    parser.add_argument('--limit', type=int, default=30)
    parser.add_argument('--no-signal', type=int, default=10)
    parser.add_argument('--jev-cap', type=int, default=JEV_CAP)
    parser.add_argument('--deep-cap', type=int, default=DEEP_CAP)
    parser.add_argument('--resume', action='store_true', help='Продолжить существующую базу без повторного сбора')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    sources_list = [value.strip() for value in args.sources.split(',') if value.strip()]
    report = run(args.db, sources_list=sources_list, limit=max(1, min(args.limit, 30)),
                 no_signal=max(0, min(args.no_signal, 20)),
                 jev_cap=max(0, min(args.jev_cap, JEV_CAP)), deep_cap=max(0, min(args.deep_cap, DEEP_CAP)),
                 resume=args.resume)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    usage = report['model_usage']
    print(json.dumps({'config': report['config'], 'collection': report['collection'],
                      'stop': report['stop'], 'jobs': report['jobs'],
                      'models': usage, 'feed': len(report['feed_order']),
                      'integrity': report['integrity']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()