"""Write a UTF-8 review table of the acceptance run for manual quality labelling."""
import json
import sqlite3
import sys

db, target = sys.argv[1], sys.argv[2]
con = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
rows = con.execute("""SELECT id,source,title,url,route,
    COALESCE(json_extract(intake,'$.decision'),'') decision,
    json_extract(qualification,'$.value.one_c') one_c,
    json_extract(qualification,'$.value.integration') integration,
    json_extract(qualification,'$.value.preliminary_score') fit,
    json_extract(qualification,'$.value.non_order') non_order,
    json_extract(qualification,'$.value.sufficient') sufficient,
    json_extract(qualification,'$.value.category') jev_category,
    json_extract(dossier,'$.task_category') deep_category,
    json_extract(dossier,'$.work_kind') work_kind,
    json_extract(dossier,'$.recommendation') recommendation,
    json_extract(dossier,'$.summary') summary,
    json_extract(dossier,'$.deliverable') deliverable,
    json_extract(dossier,'$.estimated_hours') hours,
    json_extract(dossier,'$.facts') facts,
    json_extract(dossier,'$.unknowns') unknowns,
    json_extract(dossier,'$.risks') risks,
    task_type, commercial_rank
    FROM leads ORDER BY id""").fetchall()
lines = []
for row in rows:
    item = dict(row)
    facts = json.loads(item.pop('facts') or '[]')
    unknowns = json.loads(item.pop('unknowns') or '[]')
    item['facts_n'] = len(facts)
    item['unknowns_n'] = len(unknowns)
    item['first_fact'] = (facts[0][:160] if facts else '')
    item['summary'] = (item['summary'] or '')[:220]
    item['deliverable'] = (item['deliverable'] or '')[:160]
    item['title'] = item['title'][:110]
    deep = item.get('deep_category')
    jev = item.get('jev_category') or ''
    if deep in ('development', 'consultation', 'other', 'unclear'):
        item['effective_type'] = deep
    elif jev in ('consultation',):
        item['effective_type'] = 'consultation'
    elif jev in ('report', 'processing', 'integration', 'export', 'import_data', 'print_form', 'fix',
                 'development', 'setup'):
        item['effective_type'] = 'development'
    else:
        item['effective_type'] = item.get('task_type') or ''
    lines.append(json.dumps(item, ensure_ascii=False))
open(target, 'w', encoding='utf-8').write('\n'.join(lines))
print(f'rows={len(lines)} -> {target}')
con.close()