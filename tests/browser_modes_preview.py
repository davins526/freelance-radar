"""Local browser check for work modes, persistence and the isolated preview UI."""
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import sys

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import build_handler
from radar.preview import fixtures, preview_handler, ReadOnlyStore
from radar.storage import Store


def main():
    with TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / 'preview.sqlite3')
        fixtures(store)
        store = ReadOnlyStore(store.path)
        password = 'synthetic-browser-test-password'
        with ThreadingHTTPServer(('127.0.0.1', 0), preview_handler(build_handler(store), password)) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(channel='chrome')
                    page = browser.new_page(http_credentials={'username': 'tester', 'password': password},
                                            viewport={'width': 320, 'height': 720})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(f'http://127.0.0.1:{server.server_port}')
                    expect(page.locator('#count-dev')).to_have_text('1')
                    expect(page.locator('#count-cons')).to_have_text('1')
                    expect(page.locator('#import-open')).to_be_hidden()
                    page.locator('[data-mode="cons"]').click()
                    expect(page.locator('.lead-row')).to_have_count(1)
                    expect(page.locator('.lead-row')).to_contain_text('консультация')
                    page.locator('#task-type-filter').select_option('development')
                    expect(page.locator('.lead-row')).to_have_count(0)
                    expect(page.locator('#count-cons')).to_have_text('0')
                    expect(page.locator('#count-dev')).to_have_text('1')
                    page.reload()
                    expect(page.locator('[data-mode="cons"]')).to_have_attribute('aria-pressed', 'true')
                    expect(page.locator('.lead-row')).to_have_count(1)
                    page.locator('.lead-row').click()
                    expect(page.locator('#favorite-lead')).to_be_hidden()
                    expect(page.locator('#tab-reply')).to_be_hidden()
                    page.locator('#close-dialog').click()
                    page.locator('[data-mode="dev"]').click()
                    expect(page.locator('.lead-row')).to_contain_text('доработка')
                    page.locator('[data-mode="dev"]').click()
                    expect(page.locator('.lead-row')).to_have_count(8)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    assert not errors, errors
                    browser.close()
            finally:
                server.shutdown()
                thread.join(timeout=5)
    print('MODES/PREVIEW BROWSER: OK')


if __name__ == '__main__':
    main()