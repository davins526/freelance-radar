"""Реальная браузерная проверка, необязательный тест (нужен playwright + Chromium)."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen
from playwright.sync_api import expect, sync_playwright

ROOT=Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as d:
    base='http://127.0.0.1:18765'
    env={**os.environ,'RADAR_DB_PATH':str(Path(d)/'browser.sqlite3')}
    for key in ('HH_USER_AGENT','HH_ACCESS_TOKEN','HH_CLIENT_ID','HH_CLIENT_SECRET','OPENROUTER_API_KEY'):
        env[key]=''
    proc=subprocess.Popen([sys.executable,'-B','main.py','--port','18765','--no-browser'],cwd=ROOT,env=env)
    try:
        for _ in range(40):
            try:
                if proc.poll() is not None:
                    raise RuntimeError('Radar process exited')
                with urlopen(base+'/api/health', timeout=1) as r:
                    if r.status==200:break
            except Exception:time.sleep(.2)
        else:raise RuntimeError('Server did not start')
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True, channel=os.getenv('RADAR_BROWSER_CHANNEL') or None)
            page=browser.new_page(viewport={'width':1470,'height':965},device_scale_factor=1)
            errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(base)
            expect(page.locator('.lead-row')).to_have_count(6)
            expect(page.locator('#stat-total')).to_have_text('6')
            page.locator('.lead-row').first.click()
            page.locator('#drawer-title').wait_for(state='visible', timeout=4000)
            assert page.locator('#reply-text').input_value().startswith('Здравствуйте!')
            assert page.locator('#analyze-lead').count()==1
            page.locator('#favorite-lead').click()
            page.wait_for_function("document.querySelector('#stat-favorites').textContent==='1'",timeout=4000)
            page.locator('#close-dialog').click()
            page.locator('#query').fill('Крупный холдинг')
            expect(page.locator('.lead-row')).to_have_count(1)
            page.locator('#query').fill('')
            expect(page.locator('.lead-row')).to_have_count(6)
            page.locator('#import-open').click()
            page.locator('#manual-title').fill('Разовая обработка 1С:БП 3.0')
            page.locator('#manual-employer').fill('Тестовая компания')
            page.locator('#manual-description').fill('Загрузить из Excel контрагентов. Проектная задача.')
            page.locator('#import-form button[type=submit]').click()
            page.wait_for_function("document.querySelector('#stat-total').textContent==='7'",timeout=4000)
            page.wait_for_function("document.querySelector('#drawer-content').innerText.includes('Тестовая компания')",timeout=4000)
            page.locator('#open-status').click()
            page.locator('#status-select').select_option('contacted')
            expect(page.locator('.lead-row').filter(has_text='Разовая обработка 1С:БП 3.0')).to_contain_text('Был контакт')
            page.locator('#close-dialog').click()
            page.locator('[data-tab="contacted"]').click()
            page.wait_for_function("document.querySelectorAll('.lead-row').length===1",timeout=4000)
            assert page.locator('.lead-row').count()==1, 'Contacted filter failed'
            page.locator('[data-tab="all"]').click()
            page.locator('#scan-open').click()
            page.locator('#scan-limit').select_option('5')
            page.locator('#scan-form button[type=submit]').click()
            page.wait_for_function("document.querySelector('#scan-progress').innerText.includes('HH_USER_AGENT')",timeout=4000)
            page.locator('#close-dialog').click()
            page.locator('[data-tab="all"]').click()
            page.locator('.lead-row').first.click()
            page.locator('#org-form').wait_for(state='visible',timeout=4000)
            page.locator('#interaction-note').fill('Связались с заказчиком, ждём ответа')
            page.locator('#interaction-form button[type=submit]').click()
            page.wait_for_function("document.querySelector('#history-list')?.innerText.includes('Записано взаимодействие')",timeout=4000)
            page.locator('#queue-lead').click()
            expect(page.locator('#history-list')).to_contain_text('Обработка поставлена в очередь')
            expect(page.locator('#pipeline-state')).not_to_have_text('Не запущено')
            page.locator('#reply-text').fill('Мой черновик')
            deadline=time.monotonic()+10
            while page.locator('#pipeline-state').inner_text()!='Готово' and time.monotonic()<deadline:
                with page.expect_response(lambda r: '/api/leads/' in r.url and r.request.method=='GET'):
                    page.locator('#refresh-pipeline').click()
                page.wait_for_timeout(150)
            expect(page.locator('#pipeline-state')).to_have_text('Готово')
            expect(page.locator('#reply-text')).to_have_value('Мой черновик')
            page.locator('#close-dialog').click()
            assert errors==[], 'Browser console errors: '+str(errors)
            browser.close()
            print('BROWSER SMOKE: OK — list, filtering, details, favorite, import, CRM status, history, pipeline, scan error handling; zero JS errors')
    finally:
        proc.terminate()
        try:proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
