"""Aggregate metrics and a compact processed-lead table for the acceptance run."""
import json
import sqlite3
import sys
from collections import Counter

db, target = sys.argv[1], sys.argv[2]
con = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
rows = [dict(row) for row in con.execute("""SELECT id,source,title,route,url,
    COALESCE(json_extract(intake,'$.decision'),'') decision,
    json_extract(qualification,'$.value.one_c') one_c,
    json_extract(qualification,'$.value.integration') integration,
    json_extract(qualification,'$.value.preliminary_score') fit,
    json_extract(qualification,'$.value.sufficient') sufficient,
    json_extract(qualification,'$.value.category') jev_category,
    json_extract(dossier,'$.task_category') deep_category,
    json_extract(dossier,'$.work_kind') work_kind,
    json_extract(dossier,'$.recommendation') recommendation,
    json_extract(dossier,'$.facts') facts,
    json_extract(dossier,'$.unknowns') unknowns,
    commercial_rank,task_type
    FROM leads ORDER BY id""")]
processed = [row for row in rows if row['route']]
deep = [row for row in rows if row['deep_category']]
usage = con.execute("""SELECT stage,status,COUNT(*) n,COALESCE(SUM(total_tokens),0) tokens,
    COALESCE(AVG(duration_ms),0) avg_ms FROM model_calls GROUP BY stage,status""").fetchall()
metrics = {
    'leads_total': len(rows),
    'processed_by_jev': len(processed),
    'routes': dict(Counter(row['route'] for row in processed)),
    'routes_by_source': {f'{k[0]}:{k[1]}': v for k, v in Counter(
        (row['source'], row['route']) for row in processed).items()},
    'deep_categories': dict(Counter(row['deep_category'] for row in deep)),
    'work_kinds': dict(Counter(row['work_kind'] for row in deep)),
    'recommendations': dict(Counter(row['recommendation'] for row in deep)),
    'facts_zero': sum(1 for row in deep if not json.loads(row['facts'] or '[]')),
    'facts_total': sum(len(json.loads(row['facts'] or '[]')) for row in deep),
    'unknowns_total': sum(len(json.loads(row['unknowns'] or '[]')) for row in deep),
    'ledger': [dict(row) for row in usage],
}
lines = [json.dumps({'metrics': metrics}, ensure_ascii=False)]
for row in processed:
    lines.append(json.dumps({'id': row['id'], 'src': row['source'], 'route': row['route'],
                             'one_c': row['one_c'], 'fit': row['fit'], 'suff': row['sufficient'],
                             'jev': row['jev_category'], 'deep': row['deep_category'],
                             'kind': row['work_kind'], 'rec': row['recommendation'],
                             'rank': row['commercial_rank'], 'title': row['title'][:100]},
                            ensure_ascii=False))
open(target, 'w', encoding='utf-8').write('\n'.join(lines))
print(json.dumps(metrics, ensure_ascii=False, indent=2))
con.close()