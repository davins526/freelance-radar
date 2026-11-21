"""Serve the acceptance database and compare REST with Chrome (ids, order, DEV/CONS)."""
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import build_handler
from radar.storage import Store


def main():
    store = Store(Path(sys.argv[1]))
    with ThreadingHTTPServer(('127.0.0.1', 0), build_handler(store)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            def read(path):
                with urlopen(base + path, timeout=15) as response:
                    return json.load(response)

            path = '/api/leads?route=feed&sort=score&counts=1'
            rest = read(path + '&limit=100')
            expected = store.list(route='feed', include_duplicates=False, limit=100)
            assert [row['id'] for row in rest['items']] == [row['id'] for row in expected], 'REST order mismatch'
            counts = rest['counts']
            modes = counts['modes']
            for mode in ('dev', 'cons'):
                filtered = read(path + f'&work_mode={mode}&limit=500')
                assert len(filtered['items']) == modes[mode], f'{mode} count mismatch'
                assert all(row['effective_task_type'] == ('development' if mode == 'dev' else 'consultation')
                           for row in filtered['items']), f'{mode} type mismatch'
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
                for mode, count in modes.items():
                    expect(page.locator('#count-' + mode)).to_have_text(str(count))
                page.locator('[data-mode="dev"]').click()
                expect(page.locator('.lead-row')).to_have_count(modes['dev'])
                page.locator('[data-mode="cons"]').click()
                expect(page.locator('.lead-row')).to_have_count(modes['cons'])
                assert not errors, errors
                browser.close()
            print(json.dumps({'rest_total': counts['total'], 'modes': modes,
                              'browser_first_page': len(items),
                              'ids_match': True, 'counters_match': True}, ensure_ascii=False, indent=2))
        finally:
            server.shutdown()
            thread.join(timeout=5)


if __name__ == '__main__':
    main()