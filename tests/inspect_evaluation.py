"""Inspect the live evaluation artefacts without printing secrets."""
import json
import sqlite3
from pathlib import Path

report = Path('docs/intelligence-evaluation-20261121.json')
data = json.loads(report.read_text(encoding='utf-8'))
print('mode', data['mode'], 'matched', data['matched'], 'dataset', data['dataset'])
print(json.dumps(data['metrics'], ensure_ascii=False))
print('technical', data['technical'], 'completeness', data['dossier_completeness'])
print('usage', data['usage'])
db = Path('data/intelligence-live-20261121-b.sqlite3')
if db.exists():
    con = sqlite3.connect(db)
    print('leads', con.execute('SELECT COUNT(1) FROM leads').fetchone()[0])
    print('runs', con.execute('SELECT COUNT(1) FROM intelligence_runs').fetchone()[0])
    print('by stage', con.execute(
        'SELECT stage,COUNT(1),SUM(prompt_tokens),SUM(completion_tokens),ROUND(AVG(duration_ms)) '
        'FROM intelligence_runs GROUP BY stage').fetchall())
    print('routes', con.execute('SELECT route,COUNT(1) FROM leads GROUP BY route').fetchall())
else:
    print('live database missing')
