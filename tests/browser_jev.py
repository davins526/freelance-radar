"""Render a saved live Jev answer in Chrome without starting workers or calling models."""
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import build_handler
from radar.storage import Store


def main(path, lead_id):
    with TemporaryDirectory() as tmp, patch.dict('os.environ', {'RADAR_MVP_ENABLED': '1'}):
        copy = Path(tmp) / 'jev.sqlite3'
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(copy)) as target:
                source.backup(target)
        store = Store(copy)
        lead = store.get(lead_id)
        result = lead['qualification']
        assert result['http_status'] == 200 and result['raw']['answers']
        value = result['value']
        samples = (result['model'], lead['automatic_route'], value['configuration'], value['category'],
                   f"{value['confidence']:.0%}")
        with ThreadingHTTPServer(('127.0.0.1', 0), build_handler(store)) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(channel='chrome')
                    page = browser.new_page()
                    errors = []
                    page.on('pageerror', lambda error:errors.append(str(error)))
                    base = f'http://127.0.0.1:{server.server_port}'
                    page.route('**/*', lambda route:route.continue_() if route.request.url.startswith(base + '/') else route.abort())
                    page.goto(f'{base}/?lead={lead_id}')
                    page.locator('#tab-review').click(timeout=8000)
                    details = page.locator('#jev-details')
                    details.locator('summary').click(timeout=8000)
                    for text in samples:
                        expect(details).to_contain_text(text)
                    for name in ('configuration', 'fit'):
                        probs = value['evidence'][name]['probabilities']
                        key = max(probs, key=probs.get)
                        expect(details).to_contain_text(f'{key}: {probs[key]:.0%}')
                    assert not errors, errors
                    browser.close()
            finally:
                server.shutdown()
                thread.join(timeout=3)
    print('JEV BROWSER: live response shown from SQLite; no worker or model call')


if __name__ == '__main__':
    main(Path(sys.argv[1]), int(sys.argv[2]))