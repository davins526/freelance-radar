"""Browser acceptance: no demo buttons, working DEV/CONS, manual scheduler run."""
import json
import os
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import build_handler
from radar import background
from radar.core import normalize_vacancy
from radar.storage import Store


def fake_scan(store, data, *, on_progress=None):
    import time
    time.sleep(1)
    items = []
    for index, source in enumerate(data['sources']):
        lead = normalize_vacancy({'id': f'sched-{index}', 'name': f'Доработка 1С {index}',
                                  'description': 'Нужно доработать отчёт 1С',
                                  'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}},
                                 source=source)
        store.upsert(lead, auto_pipeline=True)
        items.append({'source': source, 'scanned': 1, 'added': 1, 'updated': 0, 'existing': 0,
                      'queued': 1, 'deferred': 0, 'no_signal': 0})
        if on_progress:
            on_progress(items[-1])
    return {'items': items}


def main():
    # Keep the OS environment (PATH, TEMP, SYSTEMROOT) so the Playwright driver can start.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('RADAR_', 'PLUSVIBE_', 'OPENROUTER_', 'FREELANCEHUNT_'))}
    env.update({
        'RADAR_MVP_ENABLED': '1', 'RADAR_SCHEDULE_ENABLED': '1', 'RADAR_POLL_SOURCES': 'fl',
        'RADAR_SCHEDULE_START': '00:00', 'RADAR_SCHEDULE_END': '00:00',
        'RADAR_SCHEDULE_INTERVAL_MINUTES': '5', 'RADAR_SCHEDULE_TICK_SECONDS': '5',
        'RADAR_JEV_ENABLED': '0', 'RADAR_CLOUD_SOURCES': '',
        'PLUSVIBE_API_KEY': '', 'OPENROUTER_API_KEY': '', 'RADAR_DAILY_BACKUP_DIR': '',
        'RADAR_SCHEDULE_JEV_CAP': '5', 'RADAR_SCHEDULE_DEEP_CAP': '0', 'RADAR_SCHEDULE_MAX_SECONDS': '20',
    })
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, patch.dict(os.environ, env, clear=True):
        store = Store(Path(tmp) / 'scheduler.sqlite3')
        # Seed one classified development and one consultation so DEV/CONS are testable.
        for index, category in enumerate(('development', 'consultation')):
            lead_id, _ = store.upsert(normalize_vacancy(
                {'id': f'seed-{index}', 'name': f'Задача 1С {index}', 'description': 'Доработка отчёта 1С',
                 'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}}, source='fl'))
            with store.connect() as con:
                con.execute("UPDATE leads SET route='KEEP',pipeline_state='ready',dossier=? WHERE id=?",
                            (json.dumps({'task_category': category, 'summary': 'Проверка'}), lead_id))
        runtime = background.Background(store, fake_scan)
        with ThreadingHTTPServer(('127.0.0.1', 0), build_handler(store, runtime=runtime)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}'
            try:
                def read(path):
                    with urlopen(base + path, timeout=10) as response:
                        return json.load(response)

                from playwright.sync_api import expect, sync_playwright
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(channel=os.getenv('RADAR_BROWSER_CHANNEL') or 'chrome')
                    page = browser.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(base)
                    expect(page.locator('#scheduler-bar')).to_be_visible()
                    expect(page.locator('#demo-seed')).to_have_count(0)
                    expect(page.locator('#demo-clear')).to_have_count(0)
                    expect(page.locator('#source-filter option[value="demo"]')).to_have_count(0)
                    expect(page.locator('#scheduler-state')).to_contain_text('Автообновление')
                    with page.expect_response(lambda r: r.url.endswith('/api/v1/scheduler/run')) as started:
                        page.locator('#scheduler-run').click()
                    assert started.value.status == 202, started.value.status
                    expect(page.locator('#scheduler-state')).to_contain_text('выполняется', timeout=10000)
                    expect(page.locator('#scheduler-last')).to_contain_text('Последний', timeout=30000)
                    import time
                    deadline = time.monotonic() + 40
                    stats = read('/api/v1/scheduler')
                    while stats.get('running') and time.monotonic() < deadline:
                        time.sleep(.5)
                        stats = read('/api/v1/scheduler')
                    expect(page.locator('#scheduler-stats')).to_contain_text('Последний прогон', timeout=30000)
                    assert stats['last_run']['status'] in ('finished', 'failed'), stats['last_run']
                    assert stats['last_run']['summary']['sources'], stats['last_run']['summary']
                    # DEV/CONS must toggle and match REST counts and ids.
                    leads = read('/api/leads?route=feed&sort=score&counts=1&limit=100')
                    counts = leads['counts']['modes']
                    expect(page.locator('#count-dev')).to_have_text(str(counts['dev']))
                    expect(page.locator('#count-cons')).to_have_text(str(counts['cons']))
                    page.locator('[data-mode="dev"]').click()
                    expect(page.locator('[data-mode="dev"]')).to_have_attribute('aria-pressed', 'true')
                    dev = read('/api/leads?route=feed&work_mode=dev&sort=score&limit=100')
                    expect(page.locator('.lead-row')).to_have_count(len(dev['items']))
                    page.locator('[data-mode="dev"]').click()
                    expect(page.locator('[data-mode="dev"]')).to_have_attribute('aria-pressed', 'false')
                    assert not errors, errors
                    browser.close()
                print(json.dumps({'scheduler': stats['last_run']['status'], 'modes': counts,
                                  'demo_buttons': 0, 'dev_filter_rows': len(dev['items'])}, ensure_ascii=False))
            finally:
                runtime.stop.set()
                server.shutdown()
                thread.join(timeout=5)
                for worker in runtime.threads:
                    worker.join(timeout=5)


if __name__ == '__main__':
    main()