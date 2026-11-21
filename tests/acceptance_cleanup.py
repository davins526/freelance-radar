"""Verify no duplicate jobs per (lead, stage, version) and undo replay-created queued jobs."""
import json
import sqlite3
import sys

db = sys.argv[1]
con = sqlite3.connect(db, timeout=15)
con.row_factory = sqlite3.Row
try:
    duplicates = [dict(row) for row in con.execute("""SELECT lead_id,stage,version_key,COUNT(*) n
        FROM processing_jobs GROUP BY lead_id,stage,version_key HAVING COUNT(*)>1""")]
    with con:
        removed = con.execute("""DELETE FROM processing_jobs WHERE stage='qualify' AND lead_id IN
            (SELECT id FROM leads WHERE qualification='{}' AND route='')""").rowcount
        con.execute("""UPDATE leads SET pipeline_state='unprocessed'
            WHERE qualification='{}' AND route='' AND NOT EXISTS
            (SELECT 1 FROM processing_jobs j WHERE j.lead_id=leads.id AND j.status IN ('queued','running'))""")
    jobs = {row['status']: row['n'] for row in con.execute(
        'SELECT status,COUNT(*) n FROM processing_jobs GROUP BY status')}
    stages = {row['stage']: row['n'] for row in con.execute(
        'SELECT stage,COUNT(*) n FROM processing_jobs GROUP BY stage')}
    print(json.dumps({'duplicate_job_groups': duplicates, 'removed_replay_jobs': removed,
                      'jobs': jobs, 'stages': stages,
                      'integrity': con.execute('PRAGMA quick_check').fetchone()[0]}, ensure_ascii=False, indent=2))
finally:
    con.close()