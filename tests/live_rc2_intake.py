"""Opt-in acceptance: bounded public GETs, no .env, no provider calls, temporary SQLite."""
import json
import os
import sys
import tempfile
import threading
from collections import Counter
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import build_handler, search_sources
from radar import pipeline, sources
from radar.storage import Store


def verify_feed(store):
    with ThreadingHTTPServer(('127.0.0.1', 0), build_handler(store)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f'http://127.0.0.1:{server.server_port}'

            def read(path):
                with urlopen(base + path, timeout=10) as response:
                    return json.load(response)

            path = '/api/leads?route=feed&sort=score&counts=1'
            rest = read(path + '&limit=100')
            expected = store.list(route='feed', include_duplicates=False, limit=100)
            assert [row['id'] for row in rest['items']] == [row['id'] for row in expected]
            audit = read('/api/leads?route=intake&limit=500')['items']
            assert all(row['intake']['decision'] == 'no_signal' and row['intake']['reasons'] for row in audit)
            for mode in ('dev', 'cons'):
                filtered = read(path + f'&work_mode={mode}')
                assert len(filtered['items']) == rest['counts']['modes'][mode]
            result = {'rest_visible': rest['counts']['total'], 'intake_audit': len(audit), 'modes': rest['counts']['modes']}
            if '--chrome' in sys.argv:
                from playwright.sync_api import expect, sync_playwright
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(channel='chrome')
                    page = browser.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    with page.expect_response(lambda r: '/api/leads?' in r.url) as response:
                        page.goto(base)
                    items = response.value.json()['items']
                    rows = page.locator('.lead-row')
                    expect(rows).to_have_count(len(items))
                    assert rows.evaluate_all('(els) => els.map(el => Number(el.dataset.id))') == [r['id'] for r in items]
                    for mode, count in result['modes'].items():
                        expect(page.locator('#count-' + mode)).to_have_text(str(count))
                    assert not errors, errors
                    result['chrome_visible_first_page'] = len(items)
                    browser.close()
            return result
        finally:
            server.shutdown()
            thread.join(timeout=5)


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', action='store_true')
    parser.add_argument('--source', choices=('openradar', 'freelancehunt'), action='append')
    args = parser.parse_args()
    # Preserve OS/browser settings, but never use configured application credentials.
    env = {key: '' for key in ('PLUSVIBE_API_KEY', 'OPENROUTER_API_KEY', 'FREELANCEHUNT_API_TOKEN', 'RADAR_POLL_SOURCES')}
    env.update(RADAR_MVP_ENABLED='1', RADAR_CLOUD_SOURCES='manual', RADAR_JEV_ENABLED='1',
               RADAR_DAILY_MODEL_CALLS='5', RADAR_DEEP_REVIEW='0')
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env), \
            patch('radar.qualification.JevClient.classify', side_effect=AssertionError('Unexpected Jev call')) as jev, \
            patch('radar.dossier.analyze', side_effect=AssertionError('Unexpected DeepSeek call')) as deep:
        store = Store(Path(tmp) / 'intake.sqlite3')
        raw = {}
        read_json = sources.read_json

        def replay(source, url, params, **kwargs):
            key = source, tuple(sorted(params.items()))
            if key not in raw:
                try:
                    raw[key] = read_json(source, url, params, **kwargs)
                except sources.SourceError as exc:
                    raw[key] = exc
            if isinstance(raw[key], Exception):
                raise raw[key]
            return raw[key]

        request = {'sources': args.source or ['openradar', 'freelancehunt'], 'limit': 30}
        with patch.object(sources, 'read_json', side_effect=replay):
            initial = search_sources(store, request)
            counts = len(store.jobs(1000)), store.count()
            calls = len(raw)
            repeated = search_sources(store, request)
        assert counts == (len(store.jobs(1000)), store.count()) and len(raw) == calls
        assert all(not item.get('added') and not item.get('queued') for item in repeated['items'])
        outcomes = pipeline.process_batch(store, limit=60)
        store = Store(store.path)
        with store.connect() as con:
            assert con.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
            assert con.execute('PRAGMA foreign_key_check').fetchall() == []
            assert con.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0] == 0
        jev.assert_not_called()
        deep.assert_not_called()
        print(json.dumps({'initial': initial, 'repeat': repeated, 'http_attempts': calls,
                          'jobs': Counter(item['status'] for item in outcomes),
                          'routes': Counter(row['route'] for row in store.list() if row['route']),
                          'feed': verify_feed(store), 'model_calls': 0}, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    main()