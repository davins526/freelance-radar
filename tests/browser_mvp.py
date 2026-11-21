"""Opt-in profile smoke: real local HTTP/storage/workers, mocked external requests."""
import io
import os
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import build_handler, search_sources
from radar.background import Background
from radar.pipeline import process_batch
from radar.storage import Store


FEED = ('''<rss><channel><item><title>1С ЖКХ: добавить колонку</title>
<description>Изменить отчёт, бюджет не указан.</description>
<link>https://www.fl.ru/projects/123</link></item>
<item><title>Фото пейзажа</title><description>Подробности в переписке</description>
<link>https://www.fl.ru/projects/124</link></item></channel></rss>''').encode()


class Writer:
    model = 'browser-test'

    def draft(self, lead, organization, analysis):
        return 'Здравствуйте! Уточните, из какого регистра брать значение для новой колонки.'


def main():
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
        'RADAR_MVP_ENABLED':'1', 'RADAR_CLOUD_SOURCES':'fl', 'RADAR_JEV_ENABLED':'0',
        'RADAR_DEEP_REVIEW':'0', 'RADAR_POLL_SOURCES':'', 'RADAR_DAILY_BACKUP_DIR':'',
        'RADAR_TELEGRAM_BOT_TOKEN':'', 'PLUSVIBE_API_KEY':'', 'OPENROUTER_API_KEY':'',
        'SUPERJOB_APP_KEY':'', 'YELLOWHUB_API_KEY':'',
    }), patch('radar.rss.urlopen', side_effect=lambda *_args, **_kwargs: io.BytesIO(FEED)):
        store = Store(Path(tmp) / 'mvp.sqlite3')
        runtime = Background(store, search_sources)
        runtime.start()
        with ThreadingHTTPServer(('127.0.0.1',0), build_handler(store, ai_factory=Writer, runtime=runtime)) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(channel=os.getenv('RADAR_BROWSER_CHANNEL') or None)
                    page = browser.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    base = f'http://127.0.0.1:{server.server_port}'
                    page.goto(base)
                    expect(page.locator('#demo-seed')).to_have_count(0)
                    expect(page.locator('#demo-clear')).to_have_count(0)
                    expect(page.locator('#scheduler-bar')).to_be_visible()
                    expect(page.locator('#route-filter')).to_be_visible()
                    expect(page.locator('.lead-row')).to_have_count(0)
                    page.locator('#sources-open').click()
                    expect(page.locator('#scan-options input[value=fl]')).to_be_checked()
                    others = page.locator('#scan-options input:checked:not([value=fl])')
                    while others.count():
                        others.first.uncheck()
                    page.locator('#scan-preset-1c').click()
                    page.locator('#scan-budget').fill('5000')
                    page.locator('#scan-form button[type=submit]').click()
                    expect(page.locator('#scan-progress')).to_contain_text('новых 2', timeout=8000)
                    page.locator('#close-dialog').click()
                    expect(page.locator('.lead-row')).to_have_count(1)
                    assert process_batch(store)[0]['status'] == 'completed'
                    page.locator('#route-filter').select_option('REVIEW')
                    expect(page.locator('.lead-row')).to_have_count(1)
                    page.locator('.lead-row').click()
                    page.get_by_role('tab',name='Разбор').click()
                    expect(page.locator('#panel-review')).to_contain_text('REVIEW')
                    expect(page.locator('#panel-review')).to_contain_text('Достоверность / покрытие')
                    page.get_by_role('tab',name='Отклик').click()
                    page.locator('#generate-draft').click()
                    expect(page.locator('#reply-text')).to_have_value('Здравствуйте! Уточните, из какого регистра брать значение для новой колонки.')
                    page.get_by_text('Зафиксировать коммерческий результат',exact=True).click()
                    page.locator('#commercial-kind').select_option('payment')
                    page.locator('#commercial-value').fill('123.45')
                    with page.expect_response(lambda r: r.url.endswith('/commercial-events')) as posted:
                        page.locator('#commercial-form button').click()
                    assert posted.value.status == 201
                    assert store.outcome_summary()['events']['payment']['rub_minor'] == 12345
                    assert 'sent' not in store.outcome_summary()['events']
                    page.locator('#close-dialog').click()
                    page.locator('#route-filter').select_option('intake')
                    landscape = page.get_by_role('button', name='Открыть: Фото пейзажа')
                    expect(landscape).to_be_visible()
                    landscape.click()
                    page.get_by_role('tab',name='Разбор').click()
                    page.get_by_text('Первичный отбор · Не поставлено в очередь').click()
                    expect(page.get_by_text('Нет признаков работы или экосистемы 1С')).to_be_visible()
                    assert errors == [], errors
                    browser.close()
            finally:
                runtime.stop.set()
                server.shutdown()
                thread.join(timeout=3)
                for worker in runtime.threads:
                    worker.join(timeout=3)
    print('MVP BROWSER SMOKE: OK — async RSS run, intake audit, REVIEW, Writer, payment without sending')


if __name__ == '__main__':
    main()