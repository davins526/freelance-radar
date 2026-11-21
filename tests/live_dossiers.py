"""Dump saved dossiers from a live-cycle database for quality review."""
import json
import sqlite3
import sys

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
rows = []
for row in con.execute("""SELECT id,title,route,dossier FROM leads WHERE dossier<>'{}' ORDER BY id"""):
    deep = json.loads(row['dossier'])
    rows.append({'id': row['id'], 'title': row['title'][:100], 'route': row['route'],
                 'category': deep.get('task_category'), 'kind': deep.get('work_kind'),
                 'confidence': deep.get('confidence'), 'problem': (deep.get('problem') or '')[:180],
                 'expected': (deep.get('expected_result') or '')[:180],
                 'budget': deep.get('budget'), 'deadline': deep.get('deadline'),
                 'scope': deep.get('scope'), 'hours': deep.get('estimated_hours'),
                 'facts_n': len(deep.get('facts') or []), 'unknowns_n': len(deep.get('unknowns') or []),
                 'systems': deep.get('external_systems'), 'apis': deep.get('api_protocols'),
                 'recommendation': deep.get('recommendation')})
open(sys.argv[2], 'w', encoding='utf-8').write(json.dumps(rows, ensure_ascii=False, indent=1))
print('dossiers', len(rows))
con.close()