"""Compact per-lead view of the acceptance database for quality review."""
import json
import sqlite3
import sys

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
rows = con.execute("""SELECT id,source,title,url,route,
    COALESCE(json_extract(intake,'$.decision'),'') decision,
    COALESCE(json_extract(intake,'$.priority'),0) priority,
    json_extract(qualification,'$.value.one_c') one_c,
    json_extract(qualification,'$.value.integration') integration,
    json_extract(qualification,'$.value.commercial') commercial,
    json_extract(qualification,'$.value.non_order') non_order,
    json_extract(qualification,'$.value.sufficient') sufficient,
    json_extract(qualification,'$.value.preliminary_score') fit,
    json_extract(qualification,'$.value.confidence') confidence,
    json_extract(qualification,'$.value.category') category,
    json_extract(qualification,'$.reason') reason,
    json_extract(dossier,'$.task_category') deep_category,
    json_extract(dossier,'$.work_kind') work_kind,
    json_extract(dossier,'$.recommendation') recommendation,
    json_extract(dossier,'$.summary') summary,
    commercial_rank, task_type
    FROM leads ORDER BY id""").fetchall()
for row in rows:
    item = dict(row)
    if item['summary']:
        item['summary'] = item['summary'][:120]
    item['title'] = item['title'][:90]
    print(json.dumps(item, ensure_ascii=False))
con.close()