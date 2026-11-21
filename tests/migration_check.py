"""One-off migration check on a copy of an existing database (not production data)."""
import os
import sqlite3
from pathlib import Path

from radar.storage import Store

path = Path(os.environ['TEMP']) / 'radar-migrate-check.sqlite3'
before = sqlite3.connect(path).execute('SELECT COUNT(1) FROM leads').fetchone()[0]
store = Store(path)
after = store.count()
con = sqlite3.connect(path)
columns = [row[1] for row in con.execute('PRAGMA table_info(leads)')]
tables = [row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
print('leads before/after:', before, after)
print('new columns:', [name for name in columns
                       if name in ('commercial_classification', 'priorities', 'validation')])
print('intelligence_runs:', 'intelligence_runs' in tables, 'analysis_history:', 'analysis_history' in tables)
sample = con.execute('SELECT id FROM leads ORDER BY id LIMIT 1').fetchone()
if sample:
    lead = store.get(sample[0])
    print('sample lead:', lead['id'], lead['title'][:40], lead['commercial_classification'], lead['priorities'])
else:
    print('database has no leads')
