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
    for key in ('HH_USER_AGENT','HH_ACCESS_TOKEN','HH_CLIENT_ID','HH_CLIENT_SECRET','OPENROUTER_API_KEY','PLUSVIBE_API_KEY','SUPERJOB_APP_KEY'):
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
            expect(page).to_have_title('Radar Project')
            page.wait_for_function("document.querySelector('.brand img').naturalWidth > 0")
            expect(page.locator('link[rel=icon]')).to_have_attribute('href', '/static/radar-mark.svg')
            expect(page.locator('.lead-row')).to_have_count(6)
            expect(page.locator('#stat-total')).to_have_text('6')
            page.locator('.lead-row').first.click()
            page.locator('#drawer-title').wait_for(state='visible', timeout=4000)
            assert page.locator('#reply-text').input_value().startswith('Здравствуйте!')
            assert page.locator('#analyze-lead').count()==1
            page.locator('#favorite-lead').click()
            expect(page.locator('#favorite-lead')).to_have_text('★')
            page.locator('#close-dialog').click()
            page.locator('#query').fill('КРУПНЫЙ ХОЛДИНГ')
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
            page.locator('[data-tab="promising"]').click()
            promising = page.request.get(base+'/api/stats').json()['promising']
            assert 0 < promising < 7
            expect(page.locator('#nav-promising')).to_have_text(str(promising))
            expect(page.locator('.lead-row')).to_have_count(promising)
            page.locator('[data-tab="chat"]').click()
            page.route('**/api/v1/chat', lambda route: route.fulfill(json={'answer':'Готов помочь.','recommendations':[
                {'id':1,'title':'Тестовый заказ','source':'fl','score':84,'reason':'Короткая задача',
                 'employment':'Фриланс-заказ','salary_from':5000,'salary_to':5000,'currency':'RUB',
                 'url':'https://example.org/order'}]}))
            expect(page.locator('#leads-view')).to_be_hidden()
            expect(page.locator('.chat-mark')).to_be_visible()
            expect(page.locator('.chat-send')).to_be_disabled()
            page.locator('#chat-message').fill('Какие лиды перспективные?')
            page.locator('#chat-message').press('Enter')
            expect(page.locator('#chat-thread .chat-answer > p')).to_have_text('Готов помочь.')
            expect(page.locator('.chat-card-link')).to_have_attribute('href','https://example.org/order')
            expect(page.locator('.chat-card')).to_contain_text('84/100')
            expect(page.locator('.chat-budget')).to_contain_text('₽')
            expect(page.locator('#chat-message')).to_have_value('')
            page.locator('[data-tab="all"]').click()
            expect(page.locator('#chat-view')).to_be_hidden()
            expect(page.locator('#chat-thread')).to_contain_text('Какие лиды перспективные?')
            page.locator('#sources-open').click()
            expect(page.locator('#scan-options input[name=sources]:checked')).to_have_count(6)
            expect(page.locator('#scan-required')).to_have_value('')
            page.locator('#scan-preset-1c').click()
            expect(page.locator('#scan-required')).to_have_value('1С')
            page.locator('#scan-required').fill('дизайн сайта')
            page.locator('#scan-exclude').fill('')
            page.locator('#scan-options input[value=freelancehunt]').check()
            def batch_response(route):
                if route.request.post_data_json['sources'] == ['freelancehunt']:
                    route.fulfill(json={'items':[{'source':'freelancehunt','scanned':0,'added':0,'updated':0,'existing':0}]})
                    return
                route.fulfill(json={'items':[
                    {'source':'fl', 'scanned':0, 'added':0, 'updated':0, 'existing':0},
                    {'source':'1clancer', 'scanned':1, 'added':1, 'updated':0, 'existing':0},
                    {'source':'freelancehunt', 'error':'Freelancehunt: Временная ошибка'}]})
            page.route('**/api/v1/import/search', batch_response)
            with page.expect_request(lambda request: request.url.endswith('/api/v1/import/search')) as scan_request:
                page.locator('#scan-form button[type=submit]').click()
            assert scan_request.value.post_data_json['filters']['required'] == 'дизайн сайта'
            expect(page.locator('#scan-progress')).to_contain_text('1CLancer')
            expect(page.locator('#scan-progress')).to_contain_text('Freelancehunt — Временная ошибка')
            with page.expect_request(lambda request: request.url.endswith('/api/v1/import/search')) as retry_request:
                page.locator('#scan-retry').click()
            assert retry_request.value.post_data_json['sources'] == ['freelancehunt']
            assert retry_request.value.post_data_json['filters'] == scan_request.value.post_data_json['filters']
            expect(page.locator('#scan-progress')).to_contain_text('1CLancer — Найдено 1')
            expect(page.locator('#scan-progress')).not_to_contain_text('Временная ошибка')
            expect(page.locator('#scan-retry')).to_be_hidden()
            page.locator('#scan-open').click()
            expect(page.locator('#scan-source-status')).to_contain_text('RSS')
            page.route('**/api/v1/import/hh', lambda route: route.fulfill(json={'scanned':0, 'added':0, 'updated':0, 'existing':0}))
            page.locator('#scan-required').fill('дизайнер')
            page.locator('#scan-limit').select_option('5')
            page.locator('#scan-form button[type=submit]').click()
            expect(page.locator('#scan-progress')).to_contain_text('ничего не найдено')
            page.locator('#close-dialog').click()
            page.route('**/api/v1/import/fl', lambda route: route.fulfill(json={'scanned':0, 'added':0, 'updated':0, 'existing':0}))
            page.locator('#fl-open').click()
            page.locator('#scan-required').fill('веб-разработка')
            page.locator('#scan-any').fill('РКБ, БП')
            page.locator('#scan-budget').fill('5000')
            page.locator('#scan-form button[type=submit]').click()
            expect(page.locator('#scan-progress')).to_contain_text('ничего не найдено')
            page.locator('#close-dialog').click()
            page.reload()
            page.locator('#fl-open').click()
            expect(page.locator('#scan-any')).to_have_value('РКБ, БП')
            expect(page.locator('#scan-budget')).to_have_value('5000')
            page.keyboard.press('Escape')
            page.locator('[data-tab="all"]').click()
            page.locator('.lead-row').first.click()
            page.locator('#org-form').wait_for(state='visible',timeout=4000)
            page.route('**/api/v1/leads/*/consult', lambda route: route.fulfill(json={'answer':'Уточните версию 1С.'}))
            page.get_by_text('Консультация по объявлению', exact=True).click()
            page.locator('#consult-question').fill('Что уточнить?')
            page.locator('#consult-form button[type=submit]').click()
            expect(page.locator('#consult-answer')).to_have_text('Уточните версию 1С.')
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
            page.set_viewport_size({'width': 390, 'height': 844})
            page.locator('#source-filter').select_option('manual')
            expect(page.locator('.lead-row')).to_have_count(1)
            page.locator('#project-filter').select_option('1')
            expect(page.locator('.lead-row')).to_have_count(1)
            page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
            assert page.locator('.topbar').bounding_box()['y'] == 0, 'Navigation is not sticky'
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Horizontal scroll on mobile'
            page.set_viewport_size({'width':320,'height':720})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Horizontal scroll at 320 px'
            page.locator('[data-tab="chat"]').click()
            expect(page.locator('#chat-thread')).to_be_hidden()
            page.locator('#chat-message').fill('Сообщение с телефона')
            page.locator('.chat-send').click()
            expect(page.locator('#chat-thread')).to_contain_text('Сообщение с телефона')
            expect(page.locator('#chat-thread .chat-answer > p')).to_have_text('Готов помочь.')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Chat overflows at 320 px'
            # Exercise the actual list API and composer without a model or a stubbed ranking.
            page.unroute('**/api/v1/chat')
            for index in range(5):
                result = page.request.post(base+'/api/leads/import', data={
                    'title': 'Доработать ОСВ; Цена: 1000 руб.' if index == 0 else f'Заказ на отчёт {index}',
                    'description':'Добавить колонку в отчёт 1С:БП',
                    'url':f'https://1clancer.ru/task/{90010+index}'})
                assert result.ok
            model_calls = []
            page.on('request', lambda req: model_calls.append(req.url) if req.url.endswith('/api/v1/chat') else None)
            page.locator('#chat-message').fill('топ 5 заказов')
            page.locator('#chat-message').press('Enter')
            selection = page.locator('.chat-answer').last
            panels = selection.locator('.chat-card')
            expect(panels).to_have_count(5)
            expect(selection.locator('dt',has_text='Бюджет')).to_have_count(5)
            expect(selection.locator('dt',has_text='Оценка Radar')).to_have_count(5)
            expect(selection.locator('.chat-card-link')).to_have_count(5)
            osv = panels.filter(has=page.get_by_role('heading',name='Доработать ОСВ',exact=True))
            expect(osv.locator('.chat-budget')).to_have_text('1 000 ₽')
            expect(osv.locator('.chat-card-link')).to_have_attribute('href','https://1clancer.ru/task/90010')
            assert len({round(card.bounding_box()['x']) for card in panels.all()}) == 1
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.set_viewport_size({'width':1470,'height':965})
            assert len({round(card.bounding_box()['x']) for card in panels.all()}) > 1
            page.locator('#chat-message').fill('Мой черновик')
            page.get_by_role('button',name='Топ-5 заказов').click()
            expect(page.locator('.chat-answer').last.locator('.chat-card')).to_have_count(5)
            expect(page.locator('#chat-message')).to_have_value('Мой черновик')
            assert not model_calls, 'A plain top-five request contacted the model'
            # An older server may return a Markdown list even when the JS has been updated.
            page.route('**/api/v1/chat',lambda route:route.fulfill(json={'answer':
                '## Подборка\n**1. Другая формулировка**\nhttps://1clancer.ru/task/90010\n'
                '**2. Ещё один вариант**\nhttps://1clancer.ru/task/90011'}))
            page.locator('#chat-message').fill('Подбери варианты для БП')
            page.locator('#chat-message').press('Enter')
            expect(page.locator('.chat-answer').last.locator('.chat-card')).to_have_count(2)
            expect(page.locator('.chat-answer').last).not_to_contain_text('**')
            assert len(model_calls) == 1
            assert errors==[], 'Browser console errors: '+str(errors)
            browser.close()
            print('BROWSER SMOKE: OK — list, filtering, details, favorite, import, CRM status, history, pipeline, scan error handling; zero JS errors')
    finally:
        proc.terminate()
        try:proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
