"""Durable source runs, opt-in scheduling and SQLite snapshots without a browser."""
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

from .settings import flag, number, selected
from .sources import LABELS
from . import notifications, schedule

LOG = logging.getLogger(__name__)


def setup(con):
    con.execute('''CREATE TABLE IF NOT EXISTS source_runs (
        id INTEGER PRIMARY KEY, group_id TEXT NOT NULL, source TEXT NOT NULL, payload TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued', started_at TEXT, finished_at TEXT,
        result TEXT NOT NULL DEFAULT '{}'
    )''')
    con.execute('CREATE INDEX IF NOT EXISTS idx_source_runs_group ON source_runs(group_id,id)')
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS uniq_active_source ON source_runs(source) WHERE state IN ('queued','running')")
    con.execute('''CREATE TABLE IF NOT EXISTS source_cooldowns (
        source TEXT PRIMARY KEY, until TEXT NOT NULL)''')
    con.execute('''CREATE TABLE IF NOT EXISTS notices (
        lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE, kind TEXT NOT NULL, state TEXT NOT NULL,
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(lead_id,kind))''')
    schedule.setup(con)


def process_queue(store, jev_cap, deep_cap, max_seconds, *, job_budget=None):
    """Drain the job queue: new candidates first, then deep review, within caps.

    The returned summary describes what actually happened in this run — including the
    jobs other workers finished and the ones the daily quota deferred — instead of only
    the calls this loop made (QA D3). ``job_budget`` is what is left of the daily limit:
    when it is zero, deferred work is not re-queued, because it would be refused again.
    """
    from .pipeline import process_one

    started = time.monotonic()
    deadline = started + max(0, max_seconds)
    with store.connect() as con:
        window = con.execute("SELECT datetime('now')").fetchone()[0]
    baseline = store.model_usage()['stages']
    requeued = {'deferred': 0, 'queued': 0}
    if job_budget is None or job_budget > 0:
        # The previous run's quota-refused jobs are ordinary work again, not errors.
        requeued = store.requeue_deferred()
    stop = 'queue_empty'
    interrupted = False
    counts = {'completed': 0, 'deferred': 0, 'failed': 0, 'skipped': 0, 'retried': 0}
    for stage, cap in (('qualify', jev_cap), ('deep', deep_cap)):
        while time.monotonic() < deadline:
            used = store.model_usage()['stages'].get(stage, {}).get('calls', 0) - \
                baseline.get(stage, {}).get('calls', 0)
            if used >= cap:
                stop = 'caps_reached'
                break
            outcome = process_one(store, stages=(stage,))
            if outcome is None:
                stop = 'queue_empty'
                break
            status = outcome.get('status')
            if status == 'retry_scheduled':
                counts['retried'] += 1
                stop = 'provider_backoff'
                interrupted = True
                break
            if status in counts:
                counts[status] += 1
            if status == 'deferred':
                # The ledger is empty: every further job would be refused the same way.
                stop = 'daily_limit'
                interrupted = True
                break
        if interrupted:
            break
        if time.monotonic() >= deadline:
            stop = 'time_budget'
            break
    still_running = wait_for_running(store, deadline)
    final = store.model_usage()['stages']

    def delta(stage):
        return max(0, final.get(stage, {}).get('calls', 0) - baseline.get(stage, {}).get('calls', 0))

    window_report = store.run_window(window)
    queue = {'processed': window_report['jobs'].get('completed', 0),
             'deferred': window_report['jobs'].get('deferred', 0),
             'failed': window_report['jobs'].get('failed', 0),
             'skipped': window_report['jobs'].get('skipped', 0) + window_report['jobs'].get('skipped_stale', 0),
             'tokens': window_report['tokens'],
             'cost': window_report['cost'],
             'errors': window_report['errors'],
             'requeued': requeued['queued'],
             'still_running': still_running,
             'loop': counts}
    if still_running:
        stop = 'workers_running' if stop == 'queue_empty' else stop
    return {'stop': stop, 'jev_calls': delta('qualify'), 'deep_calls': delta('deep'), 'queue': queue}


def wait_for_running(store, deadline, pause=0.5):
    """Wait (within the run's own budget) for jobs another worker is still executing.

    The scheduler's summary used to be written while background workers were mid-flight,
    so it reported zeros (QA D3). The queue is the source of truth: this returns how many
    jobs were still running when the budget ended, so the summary can say so honestly.
    """
    while time.monotonic() < deadline:
        with store.connect() as con:
            running = con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='running'").fetchone()[0]
        if not running:
            return 0
        time.sleep(min(pause, max(0, deadline - time.monotonic())))
    with store.connect() as con:
        return con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='running'").fetchone()[0]


class Background:
    def __init__(self, store, scan):
        self.store, self.scan = store, scan
        self.stop = threading.Event()
        self.threads = []
        self.schedule = schedule.Scheduler(store, scan, process_queue)

    def enqueue(self, payload, *, due=False):
        group = uuid4().hex
        busy = []
        with self.store.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            for source in payload['sources']:
                if con.execute('SELECT 1 FROM source_cooldowns WHERE source=? AND until>CURRENT_TIMESTAMP', (source,)).fetchone():
                    busy.append(source)
                    continue
                if due and con.execute('''SELECT 1 FROM source_runs WHERE source=? AND
                        finished_at > datetime('now', ?) LIMIT 1''', (source, f'-{interval(source)} seconds')).fetchone():
                    continue
                cursor = con.execute('INSERT OR IGNORE INTO source_runs(group_id,source,payload) VALUES(?,?,?)',
                                     (group, source, json.dumps({**payload, 'sources':[source]}, ensure_ascii=False)))
                if not cursor.rowcount:
                    busy.append(source)
        return {'id':group, 'busy':busy}

    def status(self, group):
        with self.store.connect() as con:
            rows = con.execute('SELECT source,state,result FROM source_runs WHERE group_id=? ORDER BY id', (group,)).fetchall()
        return {'done':all(r['state'] in ('finished','failed') for r in rows),
                'items':[{'source':r['source'],'state':r['state'],**json.loads(r['result'])} for r in rows]}

    def step(self):
        with self.store.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            con.execute("UPDATE source_runs SET state='queued',started_at=NULL WHERE state='running' AND started_at<=datetime('now','-20 minutes')")
            row = con.execute('''UPDATE source_runs SET state='running',started_at=CURRENT_TIMESTAMP WHERE id=
                (SELECT id FROM source_runs WHERE state='queued' ORDER BY id LIMIT 1) RETURNING *''').fetchone()
        if not row:
            return False
        try:
            def progress(counts):
                with self.store.connect() as con:
                    con.execute("UPDATE source_runs SET result=? WHERE id=? AND state='running' AND started_at=?",
                                (json.dumps(counts),row['id'],row['started_at']))
            result = self.scan(self.store, json.loads(row['payload']), on_progress=progress)['items'][0]
        except Exception as error:
            result = {'source':row['source'], 'error':type(error).__name__}
        state = 'failed' if result.get('error') else 'finished'
        if state == 'failed':
            LOG.warning('Source %s: %s', row['source'], result['error'])
        with self.store.connect() as con:
            con.execute('UPDATE source_runs SET state=?,finished_at=CURRENT_TIMESTAMP,result=? WHERE id=? AND started_at=?',
                        (state,json.dumps(result, ensure_ascii=False),row['id'],row['started_at']))
            delay = result.get('retry_after_seconds')
            if type(delay) is int and delay > 0:
                con.execute('''INSERT INTO source_cooldowns(source,until) VALUES(?,datetime('now',?))
                    ON CONFLICT(source) DO UPDATE SET until=max(until,excluded.until)''', (row['source'], f'+{delay} seconds'))
        return True

    def worker(self):
        while not self.stop.is_set():
            try:
                if not self.step():
                    self.stop.wait(1)
            except Exception:
                LOG.warning('Ошибка фонового сборщика')
                self.stop.wait(5)

    def scheduler(self):
        self.schedule.recover()
        while not self.stop.is_set():
            try:
                self.schedule.tick()
                directory = os.getenv('RADAR_DAILY_BACKUP_DIR', '').strip()
                if directory:
                    target = Path(directory) / f"radar-{datetime.now(timezone.utc).date().isoformat()}.sqlite3"
                    if not target.exists():
                        backup(self.store, target)
                if flag('RADAR_MVP_ENABLED'):
                    notifications.step(self.store)
            except Exception:
                LOG.warning('Ошибка планировщика источников')
            self.stop.wait(number('RADAR_SCHEDULE_TICK_SECONDS', 20, 5, 300))

    def start(self):
        if self.threads:
            return
        for fn in [self.scheduler] + [self.worker]*number('RADAR_SOURCE_WORKERS', 3, 1, 6):
            thread = threading.Thread(target=fn, daemon=True, name='radar-' + fn.__name__)
            thread.start()
            self.threads.append(thread)


def interval(source):
    default = 1200 if source in ('weblancer','freelance_ru') else 600 if source in ('hh','fl','1clancer') else 300
    return number('RADAR_POLL_' + source.upper() + '_SECONDS', default, 60, 86400)


def backup(store, target):
    target = Path(target).resolve()
    if target.exists() or target == store.path.resolve():
        raise ValueError('Укажите новый путь для резервной копии')
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('xb'):
        pass
    try:
        with store.connect() as source:
            destination = sqlite3.connect(target)
            try:
                source.backup(destination)
            finally:
                destination.close()
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return target