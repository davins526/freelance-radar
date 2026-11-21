"""Inspect a live-cycle database: sources, intake decisions, routes and processed titles."""
import json
import sqlite3
import sys

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
out = {
    'sources': [dict(r) for r in con.execute('SELECT source,COUNT(*) n FROM leads GROUP BY source')],
    'decisions': [dict(r) for r in con.execute(
        "SELECT source,COALESCE(json_extract(intake,'$.decision'),'') decision,COUNT(*) n "
        "FROM leads GROUP BY 1,2 ORDER BY 1,2")],
    'routes': [dict(r) for r in con.execute(
        "SELECT source,route,COUNT(*) n FROM leads WHERE route<>'' GROUP BY 1,2 ORDER BY 1,2")],
    'processed': [dict(r) for r in con.execute(
        """SELECT id,source,title,route,json_extract(qualification,'$.value.one_c') one_c,
           json_extract(qualification,'$.value.preliminary_score') fit,
           json_extract(qualification,'$.reason') reason,
           json_extract(dossier,'$.task_category') deep
           FROM leads WHERE route<>'' ORDER BY id""")],
}
open(sys.argv[2], 'w', encoding='utf-8').write(json.dumps(out, ensure_ascii=False, indent=1))
print(json.dumps({key: len(value) for key, value in out.items()}))
con.close()