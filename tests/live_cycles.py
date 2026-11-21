"""Three consecutive live scheduler cycles with real Jev and DeepSeek calls.

Run: python tests/live_cycles.py data/live-051.sqlite3 docs/live-cycles-0.5.1.json [--chrome]
"""
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import ROOT, build_handler, load_env, search_sources
from radar import background
from radar.storage import Store

CYCLES = 3


def wait(runtime, timeout=900):
    scheduler = runtime.schedule
    deadline = time.monotonic() + timeout
    while scheduler.status()['running'] and time.monotonic() < deadline:
        time.sleep(2)
    return scheduler.status()


def snapshot(store):
    with store.connect() as con:
        duplicates = [dict(row) for row in con.execute("""SELECT lead_id,stage,version_key,COUNT(*) n
            FROM processing_jobs GROUP BY lead_id,stage,version_key HAVING COUNT(*)>1""")]
        jobs = {row['status']: row['n'] for row in con.execute(
            'SELECT status,COUNT(*) n FROM processing_jobs GROUP BY status')}
        routes = {row['route']: row['n'] for row in con.execute(
            "SELECT route,COUNT(*) n FROM leads WHERE route<>'' GROUP BY route")}
        integrity = con.execute('PRAGMA quick_check').fetchone()[0]
        foreign = con.execute('PRAGMA foreign_key_check').fetchall()
        versions = con.execute('SELECT COUNT(*) FROM publication_versions').fetchone()[0]
    leads = store.list(route='feed', sort='score', limit=None)
    counts = store.feed_counts()
    return {
        'leads': store.count(), 'feed': len(leads), 'routes': routes, 'jobs': jobs,
        'dossiers': store.stats()['dossiers'], 'versions': versions,
        'duplicate_job_groups': duplicates, 'integrity': integrity,
        'foreign_key_rows': len(foreign), 'modes': counts['modes'],
        'top': [{'id': row['id'], 'rank': row['commercial_rank'], 'type': row['effective_task_type'],
                 'title': row['title'][:90]} for row in leads[:5]],
        'models': store.model_usage(),
    }


def rest_check(store):
    with ThreadingHTTPServer(('127.0.0.1', 0), build_handler(store)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f'http://127.0.0.1:{server.server_port}'

            def read(path):
                with urlopen(base + path, timeout=15) as response:
                    return json.load(response)

            path = '/api/leads?route=feed&sort=score&counts=1'
            rest = read(path + '&limit=100')
            expected = store.list(route='feed', sort='score', limit=100)
            modes = rest['counts']['modes']
            filtered = {mode: len(read(path + f'&work_mode={mode}&limit=500')['items'])
                        for mode in ('dev', 'cons')}
            return {'ids_match': [row['id'] for row in rest['items']] == [row['id'] for row in expected],
                    'total': rest['counts']['total'], 'modes': modes, 'filtered': filtered}
        finally:
            server.shutdown()
            thread.join(timeout=5)


def chrome_check(store):
    from playwright.sync_api import expect, sync_playwright
    with ThreadingHTTPServer(('127.0.0.1', 0), build_handler(store)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f'http://127.0.0.1:{server.server_port}'
            with urlopen(base + '/api/leads?route=feed&sort=score&counts=1&limit=100', timeout=15) as response:
                rest = json.load(response)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel=os.getenv('RADAR_BROWSER_CHANNEL') or 'chrome')
                page = browser.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                with page.expect_response(lambda r: '/api/leads?' in r.url) as response:
                    page.goto(base)
                items = response.value.json()['items']
                rows = page.locator('.lead-row')
                expect(rows).to_have_count(len(items))
                ids = rows.evaluate_all('(els) => els.map(el => Number(el.dataset.id))')
                for mode, count in rest['counts']['modes'].items():
                    expect(page.locator('#count-' + mode)).to_have_text(str(count))
                page.locator('[data-mode="dev"]').click()
                expect(page.locator('.lead-row')).to_have_count(rest['counts']['modes']['dev'])
                page.locator('[data-mode="dev"]').click()
                expect(page.locator('#demo-seed')).to_have_count(0)
                expect(page.locator('#scheduler-bar')).to_be_visible()
                assert not errors, errors
                browser.close()
            return {'ids_match': ids == [row['id'] for row in items], 'rows': len(items),
                    'modes': rest['counts']['modes'], 'js_errors': 0}
        finally:
            server.shutdown()
            thread.join(timeout=5)


def main():
    global CYCLES
    for argument in sys.argv:
        if argument.startswith('--cycles='):
            CYCLES = max(1, min(6, int(argument.split('=', 1)[1])))
    db, target = Path(sys.argv[1]), Path(sys.argv[2])
    load_env(ROOT / '.env')
    overrides = {
        'RADAR_MVP_ENABLED': '1', 'RADAR_JEV_ENABLED': '1', 'RADAR_DEEP_REVIEW': '1',
        'RADAR_CLOUD_SOURCES': 'openradar,freelancehunt',
        'RADAR_POLL_SOURCES': 'openradar,freelancehunt', 'RADAR_POLL_REQUIRED': '1С',
        'RADAR_POLL_LIMIT': '30', 'RADAR_POLL_EXCLUDE': '',
        'RADAR_SCHEDULE_ENABLED': '1', 'RADAR_SCHEDULE_START': '00:00', 'RADAR_SCHEDULE_END': '00:00',
        'RADAR_SCHEDULE_INTERVAL_MINUTES': '5', 'RADAR_SCHEDULE_JEV_CAP': '15',
        'RADAR_SCHEDULE_DEEP_CAP': '8', 'RADAR_SCHEDULE_MAX_SECONDS': '420',
        'RADAR_DAILY_MODEL_CALLS': '120', 'RADAR_MAX_RETRIES': '1',
        'RADAR_JEV_TIMEOUT': '30', 'RADAR_CHAT_TIMEOUT': '90', 'RADAR_DAILY_BACKUP_DIR': '',
    }
    os.environ.update(overrides)
    store = Store(db)
    runtime = background.Background(store, search_sources)
    report = {'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
              'database': db.name, 'config': {key: overrides[key] for key in (
                  'RADAR_CLOUD_SOURCES', 'RADAR_POLL_LIMIT', 'RADAR_SCHEDULE_JEV_CAP',
                  'RADAR_SCHEDULE_DEEP_CAP', 'RADAR_DAILY_MODEL_CALLS')},
              'cycles': []}
    for cycle in range(1, CYCLES + 1):
        before = store.model_usage()
        started = runtime.schedule.start(f'live-{cycle}')
        status = wait(runtime)
        snapshot_data = snapshot(store)
        usage = snapshot_data['models']
        delta = {key: usage[key] - before[key] for key in ('calls', 'tokens', 'errors')}
        entry = {'cycle': cycle, 'run_id': started['id'], 'status': status['last_run']['status'],
                 'summary': status['last_run']['summary'], 'delta': delta,
                 'snapshot': snapshot_data, 'rest': rest_check(store)}
        report['cycles'].append(entry)
        print(json.dumps({'cycle': cycle, 'status': entry['status'], 'delta': delta,
                          'leads': snapshot_data['leads'], 'dossiers': snapshot_data['dossiers'],
                          'routes': snapshot_data['routes'], 'modes': snapshot_data['modes'],
                          'duplicates': len(snapshot_data['duplicate_job_groups']),
                          'rest_ids_match': entry['rest']['ids_match']}, ensure_ascii=False), flush=True)
        if cycle < CYCLES:
            time.sleep(75)
    if '--chrome' in sys.argv:
        report['chrome'] = chrome_check(store)
        print(json.dumps({'chrome': report['chrome']}, ensure_ascii=False), flush=True)
    report['totals'] = {
        'calls': store.model_usage()['calls'], 'tokens': store.model_usage()['tokens'],
        'errors': store.model_usage()['errors'], 'leads': store.count(),
        'dossiers': store.stats()['dossiers'],
        'duplicates': len(snapshot(store)['duplicate_job_groups']),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report['totals'], ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()