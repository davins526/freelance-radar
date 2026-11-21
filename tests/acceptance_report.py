"""Build the final machine-readable acceptance report from the disposable database."""
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

db, target = Path(sys.argv[1]), Path(sys.argv[2])
con = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
rows = [dict(row) for row in con.execute("""SELECT id,source,title,url,route,pipeline_state,
    COALESCE(json_extract(intake,'$.decision'),'') decision,
    json_extract(qualification,'$.reason') reason,
    json_extract(qualification,'$.value.one_c') one_c,
    json_extract(qualification,'$.value.preliminary_score') fit,
    json_extract(qualification,'$.value.sufficient') sufficient,
    json_extract(qualification,'$.value.category') jev_category,
    json_extract(dossier,'$.task_category') deep_category,
    json_extract(dossier,'$.work_kind') work_kind,
    json_extract(dossier,'$.recommendation') recommendation,
    json_extract(dossier,'$.facts') facts,
    commercial_rank, task_type FROM leads ORDER BY id""")]
processed = [row for row in rows if row['route']]
deep = [row for row in rows if row['deep_category']]
usage = {}
for stage in ('qualify', 'deep'):
    payloads = [json.loads(row[0]) for row in con.execute(
        'SELECT result FROM model_results WHERE stage=?', (stage,))]
    prompt = sum((p.get('usage') or {}).get('prompt_tokens', (p.get('usage') or {}).get('input_tokens', 0)) or 0
                 for p in payloads)
    completion = sum((p.get('usage') or {}).get('completion_tokens', (p.get('usage') or {}).get('output_tokens', 0)) or 0
                     for p in payloads)
    ledger = con.execute("""SELECT COUNT(*) n,COALESCE(SUM(total_tokens),0) t,COALESCE(AVG(duration_ms),0) ms
        FROM model_calls WHERE stage=? AND status='ok'""", (stage,)).fetchone()
    usage[stage] = {'real_calls': ledger['n'], 'cached_results': len(payloads),
                    'prompt_tokens': prompt, 'completion_tokens': completion,
                    'total_tokens': prompt + completion, 'avg_ms': round(ledger['ms']),
                    'reported_cost': None}
rejected = [row for row in rows if row['route'] == 'REJECT']
feed = [row for row in rows if row['route'] != 'REJECT']
integrity = con.execute('PRAGMA quick_check').fetchone()[0]
foreign = con.execute('PRAGMA foreign_key_check').fetchall()
jobs = {row['status']: row['n'] for row in con.execute(
    'SELECT status,COUNT(*) n FROM processing_jobs GROUP BY status')}
con.close()
revision = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True).stdout.strip()
report = {
    'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    'revision': revision, 'database': db.name,
    'config': {'provider': 'PlusVibe', 'jev_model': 'typesafe/jev-1.14',
               'deep_model': 'deepseek-v4.1-flash-1017',
               'cloud_sources': ['openradar', 'freelancehunt'],
               'daily_cap': 75, 'jev_cap': 50, 'deep_cap': 25},
    'sources': {source: dict(Counter(row['decision'] for row in rows if row['source'] == source))
                for source in sorted({row['source'] for row in rows})},
    'pipeline': {'stored': len(rows), 'processed_by_jev': len(processed),
                 'routes': dict(Counter(row['route'] for row in processed)),
                 'routes_by_source': {f'{k[0]}:{k[1]}': v for k, v in Counter(
                     (row['source'], row['route']) for row in processed).items()}},
    'dossiers': {'count': len(deep),
                 'categories': dict(Counter(row['deep_category'] for row in deep)),
                 'work_kinds': dict(Counter(row['work_kind'] for row in deep)),
                 'recommendations': dict(Counter(row['recommendation'] for row in deep)),
                 'facts_total': sum(len(json.loads(row['facts'] or '[]')) for row in deep),
                 'dossiers_without_facts': sum(1 for row in deep if not json.loads(row['facts'] or '[]'))},
    'models': {**usage, 'total_tokens': usage['qualify']['total_tokens'] + usage['deep']['total_tokens']},
    'rejected': [{'id': row['id'], 'source': row['source'], 'title': row['title'][:120],
                  'reason': row['reason'], 'one_c': row['one_c'], 'fit': row['fit']} for row in rejected],
    'feed': {'total': len(feed),
             'dev': sum(1 for row in feed if row['deep_category'] == 'development'),
             'cons': sum(1 for row in feed if row['deep_category'] == 'consultation'),
             'order': [{'id': row['id'], 'route': row['route'], 'rank': row['commercial_rank'],
                        'type': row['deep_category'] or ''} for row in
                       sorted(feed, key=lambda r: (-(r['commercial_rank'] or 0), -r['id']))]},
    'jobs': jobs, 'integrity': {'quick_check': integrity, 'foreign_key_rows': len(foreign)},
}
target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps({k: report[k] for k in ('revision', 'sources', 'pipeline', 'dossiers', 'models',
                                         'jobs', 'integrity')}, ensure_ascii=False, indent=2))
print('feed', report['feed']['total'], 'dev', report['feed']['dev'], 'cons', report['feed']['cons'])