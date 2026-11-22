"""Durable hourly scheduler with a working-hours window and single-flight runs."""
from __future__ import annotations

import inspect
import json
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .settings import daily_model_limit, flag, number, selected

DEFAULT_START = '08:00'
DEFAULT_END = '23:00'
DEFAULT_INTERVAL = 60


def _clock(value: str, default: str) -> time:
    match = re.fullmatch(r'\s*(\d{1,2}):(\d{2})\s*', value or '')
    if match:
        hour, minute = int(match[1]), int(match[2])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return time(hour, minute)
    hour, minute = (int(part) for part in default.split(':'))
    return time(hour, minute)


def timezone_info():
    """Application timezone; falls back to the host zone and reports its name."""
    name = os.getenv('RADAR_SCHEDULE_TZ', '').strip()
    if name:
        try:
            return ZoneInfo(name), name
        except (ZoneInfoNotFoundError, ValueError):
            pass
    local = datetime.now().astimezone().tzinfo
    label = getattr(local, 'key', None) or (local.tzname(None) if local else 'local')
    return local or timezone.utc, str(label)


@dataclass(frozen=True)
class ScheduleConfig:
    enabled: bool
    interval_minutes: int
    start: time
    end: time
    tz: object
    tz_name: str
    jev_cap: int
    deep_cap: int
    max_seconds: int
    limit: int

    @classmethod
    def load(cls):
        tz, tz_name = timezone_info()
        return cls(
            # Automatic collection needs an explicit source list; no hidden default network calls.
            enabled=flag('RADAR_SCHEDULE_ENABLED') and flag('RADAR_MVP_ENABLED') and bool(selected('RADAR_POLL_SOURCES')),
            interval_minutes=number('RADAR_SCHEDULE_INTERVAL_MINUTES', DEFAULT_INTERVAL, 5, 1440),
            start=_clock(os.getenv('RADAR_SCHEDULE_START', ''), DEFAULT_START),
            end=_clock(os.getenv('RADAR_SCHEDULE_END', ''), DEFAULT_END),
            tz=tz, tz_name=tz_name,
            jev_cap=number('RADAR_SCHEDULE_JEV_CAP', 20, 0, 50),
            deep_cap=number('RADAR_SCHEDULE_DEEP_CAP', 10, 0, 25),
            max_seconds=number('RADAR_SCHEDULE_MAX_SECONDS', 600, 30, 3600),
            limit=number('RADAR_POLL_LIMIT', 10, 1, 30),
        )

    def local(self, moment=None):
        return (moment or datetime.now(timezone.utc)).astimezone(self.tz)

    def in_window(self, moment=None) -> bool:
        """True inside [start, end); an end before start means an overnight window."""
        current = self.local(moment).time()
        if self.start == self.end:
            return True
        if self.start < self.end:
            return self.start <= current < self.end
        return current >= self.start or current < self.end

    def window_label(self) -> str:
        return f'{self.start.strftime("%H:%M")}–{self.end.strftime("%H:%M")}'

    def next_window_start(self, moment=None) -> datetime:
        current = self.local(moment)
        candidate = current.replace(hour=self.start.hour, minute=self.start.minute,
                                    second=0, microsecond=0)
        if candidate <= current:
            candidate += timedelta(days=1)
        return candidate

    def due(self, last_started: datetime | None, moment=None) -> bool:
        if not self.enabled or not self.in_window(moment):
            return False
        if last_started is None:
            return True
        return self.local(last_started) + timedelta(minutes=self.interval_minutes) <= self.local(moment)

    def next_run(self, last_started: datetime | None, moment=None) -> datetime | None:
        if not self.enabled:
            return None
        now = self.local(moment)
        if not self.in_window(now):
            return self.next_window_start(now)
        if last_started is None:
            return now
        planned = self.local(last_started) + timedelta(minutes=self.interval_minutes)
        return max(now, planned)

    def describe(self) -> dict:
        from .sources import PROFILE_SOURCES, scan_quota
        return {'enabled': self.enabled, 'interval_minutes': self.interval_minutes,
                'window': self.window_label(), 'start': self.start.strftime('%H:%M'),
                'end': self.end.strftime('%H:%M'), 'timezone': self.tz_name,
                'jev_cap_per_run': self.jev_cap, 'deep_cap_per_run': self.deep_cap,
                'max_seconds_per_run': self.max_seconds, 'limit_per_source': self.limit,
                # Профильные источники получают свою квоту (RADAR_SCAN_QUOTA), поэтому
                # «limit_per_source» больше не описывает их окно.
                'profile_sources': list(PROFILE_SOURCES),
                'profile_quota': scan_quota(PROFILE_SOURCES[0], self.limit)}


def setup(con):
    con.execute('''CREATE TABLE IF NOT EXISTS schedule_runs (
        id INTEGER PRIMARY KEY, trigger TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running',
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT,
        summary TEXT NOT NULL DEFAULT '{}'
    )''')
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS uniq_running_schedule ON schedule_runs(status) WHERE status='running'")
    con.execute('CREATE INDEX IF NOT EXISTS idx_schedule_runs_started ON schedule_runs(started_at DESC)')


def _parse_stamp(value):
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


class Scheduler:
    """One durable run at a time; execution happens in a background thread."""

    def __init__(self, store, scan, process, *, config_factory=ScheduleConfig.load):
        self.store, self.scan, self.process = store, scan, process
        self.config_factory = config_factory
        self._thread = None
        self._lock = threading.Lock()

    def recover(self):
        minutes = number('RADAR_SCHEDULE_STALE_MINUTES', 30, 1, 720)
        with self.store.connect() as con:
            changed = con.execute('''UPDATE schedule_runs SET status='interrupted', finished_at=CURRENT_TIMESTAMP
                WHERE status='running' AND started_at <= datetime('now', ?)''', (f'-{minutes} minutes',)).rowcount
        return changed

    def _last_run(self):
        with self.store.connect() as con:
            return con.execute('''SELECT * FROM schedule_runs ORDER BY id DESC LIMIT 1''').fetchone()

    def _running(self):
        with self.store.connect() as con:
            return con.execute("SELECT * FROM schedule_runs WHERE status='running' ORDER BY id DESC LIMIT 1").fetchone()

    def status(self):
        config = self.config_factory()
        last = self._last_run()
        running = self._running()
        last_started = _parse_stamp(last['started_at']) if last else None
        summary = json.loads(last['summary']) if last and last['summary'] else {}
        usage = self.store.model_usage()
        next_run = None if running else config.next_run(last_started)
        return {
            **config.describe(),
            'running': bool(running),
            'running_since': running['started_at'] if running else None,
            'last_run': {'id': last['id'], 'trigger': last['trigger'], 'status': last['status'],
                         'started_at': last['started_at'], 'finished_at': last['finished_at'],
                         'summary': summary} if last else None,
            'next_run': next_run.isoformat(timespec='seconds') if next_run else None,
            'next_run_local': next_run.strftime('%d.%m %H:%M') if next_run else None,
            'in_window': config.in_window(),
            'usage': usage,
        }

    def trigger(self, trigger='manual'):
        """Create one queued run unless one is already active. Idempotent for parallel clicks."""
        with self._lock:
            try:
                with self.store.connect() as con:
                    cursor = con.execute("INSERT INTO schedule_runs(trigger,status) VALUES(?,'running')", (trigger,))
                    return {'id': int(cursor.lastrowid), 'created': True}
            except sqlite3.IntegrityError:
                running = self._running()
                return {'id': int(running['id']) if running else None, 'created': False,
                        'reason': 'already_running'}

    def start(self, trigger='manual'):
        """Trigger a run and execute it in a daemon thread."""
        created = self.trigger(trigger)
        if not created['created']:
            return created
        thread = threading.Thread(target=self._execute, args=(created['id'],), daemon=True,
                                  name='radar-schedule-run')
        with self._lock:
            self._thread = thread
        thread.start()
        return created

    def tick(self):
        """Called periodically by the background thread; never blocks on the full run."""
        config = self.config_factory()
        if not config.enabled:
            return {'started': False, 'reason': 'disabled'}
        # A cycle whose thread died (or whose collection never returned) leaves its row
        # `running`; without this the scheduler would wait for a restart to collect again.
        # The same 30-minute threshold that guards a restart applies here.
        recovered = self.recover()
        if self._running():
            return {'started': False, 'reason': 'already_running', 'recovered': recovered}
        last = self._last_run()
        last_started = _parse_stamp(last['started_at']) if last else None
        if not config.due(last_started):
            return {'started': False, 'reason': 'not_due' if config.in_window() else 'night',
                    'recovered': recovered}
        return {**self.start('schedule'), 'reason': 'started', 'recovered': recovered}

    def _execute(self, run_id):
        config = self.config_factory()
        started = datetime.now(timezone.utc)
        before_usage = self.store.model_usage()
        before_stats = self.store.stats()
        # What is left of the daily paid-call limit decides this run's caps. A limit below
        # the configured caps used to create jobs the run could never pay for (QA D1): the
        # caps are trimmed to the remainder, and the scan only queues what fits.
        daily = daily_model_limit()
        spent = self.store.model_calls_today()
        remaining = max(0, daily - spent)
        jev_cap = min(config.jev_cap, remaining)
        deep_cap = min(config.deep_cap, max(0, remaining - jev_cap))
        sources = [value for value in selected('RADAR_POLL_SOURCES')]
        summary = {'sources': [], 'errors': [], 'stop': 'empty',
                   'jev_calls': 0, 'deep_calls': 0, 'dossiers': 0, 'added': 0,
                   'tokens': 0, 'errors_count': 0,
                   'budget': {'daily_limit': daily, 'spent_today': spent, 'remaining': remaining,
                              'jev_cap': jev_cap, 'deep_cap': deep_cap,
                              'caps_truncated': (jev_cap, deep_cap) != (config.jev_cap, config.deep_cap)}}
        try:
            if sources:
                request = {'sources': sources, 'limit': config.limit, 'auto_pipeline': True,
                           'job_budget': remaining,
                           'filters': {'required': os.getenv('RADAR_POLL_REQUIRED') or '1С',
                                       'exclude': os.getenv('RADAR_POLL_EXCLUDE', '')}}
                collection = self.scan(self.store, request)
                summary['sources'] = collection['items']
                summary['errors'] = [item['source'] for item in collection['items'] if item.get('error')]
            processed = self._process(jev_cap, deep_cap, config.max_seconds, remaining)
            if isinstance(processed, dict):
                summary.update({key: value for key, value in processed.items() if key != 'queue'})
                if isinstance(processed.get('queue'), dict):
                    summary['queue'] = processed['queue']
            if flag('RADAR_LIFECYCLE_ENABLED', True):
                # The daily part of the cycle: verify links, archive what is closed or older
                # than the policy, and (only when explicitly enabled) purge. It runs after the
                # queue so the paid stages keep their time budget. Idempotent: a second run
                # the same day checks nothing again and archives nothing new.
                from . import lifecycle
                try:
                    summary['lifecycle'] = lifecycle.run(
                        self.store, purge_records=flag('RADAR_PURGE_ENABLED'))
                except Exception as error:  # noqa: BLE001 - collection must still be reported
                    summary['lifecycle'] = {'stop': f'lifecycle_failed:{type(error).__name__}'}
        except Exception as error:  # noqa: BLE001 - a run must never leave the lock behind
            summary['errors'].append(type(error).__name__)
            summary['stop'] = 'exception'
        after_usage = self.store.model_usage()
        after_stats = self.store.stats()

        def delta(before, after, key):
            return max(0, int(after.get(key, 0)) - int(before.get(key, 0)))

        queue = summary.get('queue')
        if not isinstance(queue, dict):
            queue = {}
        failed_jobs = int(queue.get('failed', 0))
        summary.update({
            'duration_s': round((datetime.now(timezone.utc) - started).total_seconds(), 1),
            'added': delta(before_stats, after_stats, 'total'),
            'dossiers': delta(before_stats, after_stats, 'dossiers'),
            # Tokens and cost come from the ledger of the window, so work done by another
            # worker is counted too (QA D3).
            'tokens': queue.get('tokens', delta(before_usage, after_usage, 'tokens')),
            'cost': queue.get('cost'),
            # A failed job is an error even when no paid call was made: the old counter only
            # saw model_calls and reported 0 errors next to 111 failed jobs (QA D3).
            'errors_count': max(delta(before_usage, after_usage, 'errors'),
                                int(queue.get('errors', 0)), failed_jobs),
            'jobs_processed': int(queue.get('processed', 0)),
            'jobs_deferred': int(queue.get('deferred', 0)),
            'jobs_failed': failed_jobs,
        })
        with self.store.connect() as con:
            con.execute("UPDATE schedule_runs SET status=?,finished_at=CURRENT_TIMESTAMP,summary=? WHERE id=?",
                        ('failed' if summary['stop'] == 'exception' else 'finished',
                         json.dumps(summary, ensure_ascii=False), run_id))
        with self._lock:
            self._thread = None
        return summary

    def _process(self, jev_cap, deep_cap, max_seconds, remaining):
        """Call the queue processor, passing the remaining daily budget when it accepts one.

        The test doubles used by the acceptance suite take four positional arguments; a
        processor that supports ``job_budget`` gets it, so deferred work is not re-queued
        when the ledger is already empty.
        """
        try:
            supports = 'job_budget' in inspect.signature(self.process).parameters
        except (TypeError, ValueError):
            supports = False
        if supports:
            return self.process(self.store, jev_cap, deep_cap, max_seconds, job_budget=remaining)
        return self.process(self.store, jev_cap, deep_cap, max_seconds)
