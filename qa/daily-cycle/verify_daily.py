"""Verification on a copy of the production base: migration, deferral, archive policy.

The production base is never opened for writing here: every step works on a copy in
qa_tmp/. The script prints the numbers the report quotes.
"""
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.getcwd())

from radar import crm, lifecycle
from radar.storage import Store

PROD = 'data/radar-mvp-test.sqlite3'
COPY = 'qa_tmp/verify-prod-copy.sqlite3'

shutil.copyfile(PROD, COPY)
store = Store(COPY)
report = {}
report['leads_before'] = store.count()

# --- 1. Simulate the old defect: 112 quota refusals stored as `failed` -------------------
with store.connect() as con:
    # Only leads without a job: the unique (lead, stage, version) constraint must not turn
    # the simulation into an update of an unrelated completed row.
    victims = [dict(row) for row in con.execute(
        "SELECT * FROM leads l WHERE l.demo=0 AND NOT EXISTS "
        "(SELECT 1 FROM processing_jobs j WHERE j.lead_id=l.id) ORDER BY l.id LIMIT 112")]
    report['simulated'] = len(victims)
    for lead in victims:
        # A real version key: the migration and the requeue both compare it with the lead.
        con.execute('''INSERT OR IGNORE INTO processing_jobs(lead_id,stage,version_key,status,error,finished_at)
                       VALUES(?,?,?,'failed',?,CURRENT_TIMESTAMP)''',
                    (lead['id'], 'qualify', crm.version_key(lead),
                     'Дневной лимит фоновых вызовов модели исчерпан'))
        con.execute("UPDATE leads SET pipeline_state='failed' WHERE id=?", (lead['id'],))
    # Three of them are genuine failures and must keep their status.
    for lead in victims[:3]:
        con.execute("UPDATE processing_jobs SET error='PlusVibe вернул ошибку HTTP 500.' "
                    "WHERE lead_id=? AND stage='qualify'", (lead['id'],))

# --- 2. Reopen: the migration must move quota failures to `deferred` --------------------
reopened = Store(COPY)
report['leads_after_migration'] = reopened.count()
report['deferred'] = reopened.deferred_summary()
with reopened.connect() as con:
    states = {row['pipeline_state']: row['n'] for row in
              con.execute('SELECT pipeline_state,COUNT(*) n FROM leads GROUP BY 1')}
    real_errors = con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='failed'").fetchone()[0]
report['pipeline_states'] = states
report['real_failures_kept'] = real_errors

# --- 3. The next run with a budget returns them to the queue ----------------------------
requeued = reopened.requeue_deferred()
report['requeue'] = requeued
with reopened.connect() as con:
    report['queued_after_requeue'] = con.execute(
        "SELECT COUNT(*) FROM processing_jobs WHERE status='queued'").fetchone()[0]
    report['deferred_left'] = con.execute(
        "SELECT COUNT(*) FROM processing_jobs WHERE status='deferred'").fetchone()[0]
    report['leads_queued'] = con.execute(
        "SELECT COUNT(*) FROM leads WHERE pipeline_state='queued'").fetchone()[0]

# --- 4. Archive policy: 75 Infostart leads archived under the old 7-day rule ------------
with reopened.connect() as con:
    infostart = [row['id'] for row in con.execute(
        "SELECT id FROM leads WHERE source='infostart' AND demo=0 ORDER BY id LIMIT 75")]
    for lead_id in infostart:
        con.execute("UPDATE leads SET archived_at=CURRENT_TIMESTAMP,archive_reason='stale' WHERE id=?",
                    (lead_id,))
report['archived_infostart'] = len(infostart)
restored = lifecycle.restore_under_policy(reopened)
report['restored_by_policy'] = restored['restored']
with reopened.connect() as con:
    report['archive_left'] = {row['archive_reason'] or 'other': row['n'] for row in con.execute(
        "SELECT archive_reason,COUNT(*) n FROM leads WHERE COALESCE(archived_at,'')<>'' GROUP BY 1")}
report['leads_final'] = reopened.count()
report['feed'] = reopened.stats()['feed']

print('\n'.join(f'{key}: {value}' for key, value in report.items()))
