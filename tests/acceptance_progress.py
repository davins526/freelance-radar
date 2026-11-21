"""Print live progress of the acceptance database without touching the runner."""
import json
import sqlite3
import sys

path = sys.argv[1]
con = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
try:
    calls = [dict(row) for row in con.execute("""SELECT stage,status,COUNT(*) n,
        COALESCE(SUM(total_tokens),0) tokens,COALESCE(SUM(cost),0) cost,
        COALESCE(AVG(duration_ms),0) avg_ms FROM model_calls GROUP BY stage,status""")]
    jobs = {row['status']: row['n'] for row in con.execute(
        'SELECT status, COUNT(*) n FROM processing_jobs GROUP BY status')}
    routes = {row['route']: row['n'] for row in con.execute(
        "SELECT route, COUNT(*) n FROM leads WHERE route<>'' GROUP BY route")}
    dossiers = con.execute("SELECT COUNT(*) FROM leads WHERE dossier<>'{}'").fetchone()[0]
    print(json.dumps({'calls': calls, 'jobs': jobs, 'routes': routes, 'dossiers': dossiers}, ensure_ascii=False))
finally:
    con.close()