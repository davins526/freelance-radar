"""Inspect recorded provider usage payloads and ledger rows for the acceptance run."""
import json
import sqlite3
import sys

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
for stage in ('qualify', 'deep'):
    row = con.execute('SELECT result FROM model_results WHERE stage=? LIMIT 1', (stage,)).fetchone()
    payload = json.loads(row['result']) if row else {}
    print(stage, 'usage=', json.dumps(payload.get('usage')), 'http=', payload.get('http_status'),
          'duration_ms=', payload.get('duration_ms'), 'model=', payload.get('model'))
print('ledger:')
for row in con.execute("""SELECT stage,status,COUNT(*) n,SUM(total_tokens) tokens,SUM(cost) cost,
    MIN(duration_ms) min_ms,MAX(duration_ms) max_ms FROM model_calls GROUP BY stage,status"""):
    print(dict(row))
con.close()