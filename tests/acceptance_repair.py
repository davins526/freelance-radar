"""Remove jobs created by a replay that ran without the MVP env, then restore pipeline state."""
import json
import sqlite3
import sys

db = sys.argv[1]
con = sqlite3.connect(db, timeout=15)
con.row_factory = sqlite3.Row
try:
    with con:
        removed = con.execute("DELETE FROM processing_jobs WHERE stage='analyze'").rowcount
        con.execute("""UPDATE leads SET pipeline_state = CASE
            WHEN EXISTS (SELECT 1 FROM processing_jobs j WHERE j.lead_id=leads.id AND j.status='running') THEN 'processing'
            WHEN EXISTS (SELECT 1 FROM processing_jobs j WHERE j.lead_id=leads.id AND j.status='queued') THEN 'queued'
            WHEN route='REJECT' THEN 'rejected'
            WHEN dossier<>'{}' THEN 'ready'
            WHEN route<>'' THEN 'review'
            ELSE 'unprocessed' END""")
    jobs = {row['status']: row['n'] for row in con.execute(
        'SELECT status,COUNT(*) n FROM processing_jobs GROUP BY status')}
    states = {row['pipeline_state']: row['n'] for row in con.execute(
        'SELECT pipeline_state,COUNT(*) n FROM leads GROUP BY pipeline_state')}
    print(json.dumps({'removed_analyze_jobs': removed, 'jobs': jobs, 'states': states}, ensure_ascii=False, indent=2))
finally:
    con.close()