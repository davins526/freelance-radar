"""1C Freelance Radar — локальный веб-интерфейс без сторонних пакетов.
Запуск: python main.py; тесты: python -m unittest discover -s tests -v
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import time
import os
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from radar.core import normalize_vacancy
from radar.ai import OpenRouterAnalyzer, AIError, DEFAULT_MODEL
from radar.demo import seed
from radar.hh import HHClient, HHError
from radar.search import build_query
from radar.storage import Store
from radar.crm import STATUSES as CRM_STATUSES, version_key
from radar.pipeline import process_batch, process_one

ROOT = Path(__file__).resolve().parent
STATUSES = set(CRM_STATUSES)


def load_env(path: Path):
    """Простой формат KEY=value без исполнения кода и дополнительных библиотек."""
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        if not re.fullmatch(r'[A-Z][A-Z0-9_]*', key):
            continue
        value = value.strip().strip('"\'')
        os.environ.setdefault(key, value)


def build_handler(store: Store, client_factory=None, ai_factory=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'OneCLeadRadar/0.4'

        def log_message(self, fmt, *args):
            if os.getenv('RADAR_VERBOSE') == '1':
                super().log_message(fmt, *args)

        def headers_base(self, status: int, mime: str, *, filename: str = ''):
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            if filename:
                self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.end_headers()

        def respond(self, data, status=200):
            raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.headers_base(status, 'application/json; charset=utf-8')
            self.wfile.write(raw)

        def static(self, filename: str, mime: str):
            path = ROOT / filename
            if not path.is_file():
                return self.respond({'error': 'Файл не найден'}, 404)
            self.headers_base(200, mime)
            try:
                self.wfile.write(path.read_bytes())
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            path = urlparse(self.path).path
            q = parse_qs(urlparse(self.path).query)
            if path in ('/', '/index.html'):
                return self.static('static/index.html', 'text/html; charset=utf-8')
            if path == '/static/styles.css':
                return self.static('static/styles.css', 'text/css; charset=utf-8')
            if path == '/static/app.js':
                return self.static('static/app.js', 'text/javascript; charset=utf-8')
            if path == '/static/radar.svg':
                return self.static('static/radar.svg', 'image/svg+xml')
            if path == '/static/fonts/Bounded-Black.ttf':
                return self.static('static/fonts/Bounded-Black.ttf', 'font/ttf')
            if path == '/api/health':
                return self.respond({'ok': True, 'version': '0.4.0'})
            if path == '/api/hh/config':
                ua = os.getenv('HH_USER_AGENT', '').strip()
                token = bool(os.getenv('HH_ACCESS_TOKEN', '').strip())
                app = bool(os.getenv('HH_CLIENT_ID', '').strip() and os.getenv('HH_CLIENT_SECRET', '').strip())
                real_agent = bool(ua and 'example.com' not in ua and 'your-email' not in ua)
                return self.respond({'configured': real_agent, 'auth_mode': 'access_token' if token else
                                     'application_credentials' if app else 'anonymous',
                                     'authorized': token or app,
                                     'message': 'Настройте HH_USER_AGENT с реальным email в .env.' if not real_agent else
                                     'Авторизация настроена; можно проверить API.' if token or app else
                                     'Нет OAuth-токена. Анонимный поиск может потребовать CAPTCHA.'})
            if path == '/api/ai/status':
                return self.respond({'enabled': bool(os.getenv('OPENROUTER_API_KEY','').strip()),
                                     'provider': 'OpenRouter', 'model': os.getenv('OPENROUTER_MODEL', DEFAULT_MODEL)})
            if path == '/api/v1/docs':
                return self.respond({'name':'1C Freelance Radar','version':'0.4.0',
                  'routes':{'GET':['/api/v1/leads','/api/v1/leads/{id}','/api/v1/leads/{id}/history',
                                    '/api/v1/organizations/{id}','/api/v1/jobs','/api/v1/jobs/{id}'],
                            'POST':['/api/v1/import/hh','/api/v1/leads/{id}/pipeline',
                                    '/api/v1/leads/{id}/interactions','/api/v1/jobs/run','/api/v1/jobs/{id}/retry'],
                            'PATCH':['/api/v1/leads/{id}','/api/v1/organizations/{id}']},
                  'notice':'Локальный REST API. Не публикуйте сервер без аутентификации.'})
            if path == '/api/v1/jobs':
                return self.respond({'items':store.jobs()})
            if m := re.fullmatch(r'/api/v1/jobs/(\d+)',path):
                result=store.job(int(m.group(1)))
                return self.respond(result if result else {'error':'Задача не найдена'},200 if result else 404)
            if m := re.fullmatch(r'/api/v1/organizations/(\d+)',path):
                record=store.organization(int(m.group(1)))
                return self.respond(record if record else {'error':'Организация не найдена'},200 if record else 404)
            if m := re.fullmatch(r'/api/v1/leads/(\d+)/history',path):
                lead=store.get(int(m.group(1)))
                return self.respond({'items':store.history(lead['id'])} if lead else {'error':'Лид не найден'},200 if lead else 404)
            if m := re.fullmatch(r'/api/v1/leads/(\d+)',path):
                lead=store.get(int(m.group(1)))
                return self.respond(lead if lead else {'error':'Лид не найден'},200 if lead else 404)
            if path == '/api/v1/leads':
                return self.respond({'items':store.list(search=q.get('q',[''])[0],
                    status=q.get('status',['all'])[0],config=q.get('config',['all'])[0],
                    sort=q.get('sort',['score'])[0],only_fav=q.get('fav',['0'])[0]=='1')})
            if path == '/api/stats':
                return self.respond(store.stats())
            if path == '/api/leads':
                return self.respond({'items': store.list(
                    search=q.get('q', [''])[0], status=q.get('status', ['all'])[0],
                    config=q.get('config', ['all'])[0], sort=q.get('sort', ['score'])[0],
                    only_fav=q.get('fav', ['0'])[0] == '1')})
            if m := re.fullmatch(r'/api/leads/(\d+)', path):
                data = store.get(int(m.group(1)))
                return self.respond(data, 200 if data else 404)
            if path == '/api/export.json':
                rows = store.list(sort='newest')
                self.headers_base(200, 'application/json; charset=utf-8', filename='1c-leads.json')
                return self.wfile.write(json.dumps(rows, ensure_ascii=False, indent=2).encode('utf-8'))
            if path == '/api/export.csv':
                rows = store.list(sort='newest')
                f = io.StringIO(newline='')
                cols = ['id', 'source', 'demo', 'title', 'employer', 'url', 'published_at', 'score', 'config_names',
                        'config_kind', 'project_type', 'complexity', 'status', 'favorite', 'salary_from', 'salary_to', 'currency', 'risks']
                w = csv.DictWriter(f, fieldnames=cols, extrasaction='ignore', delimiter=';')
                w.writeheader()
                for item in rows:
                    w.writerow({k: ', '.join(item[k]) if isinstance(item.get(k), list) else item.get(k, '') for k in cols})
                self.headers_base(200, 'text/csv; charset=utf-8', filename='1c-leads.csv')
                return self.wfile.write(('\ufeff' + f.getvalue()).encode('utf-8'))
            return self.respond({'error': 'Путь не найден'}, 404)

        def body(self):
            if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                raise ValueError('Ожидается application/json')
            length = int(self.headers.get('Content-Length', 0))
            if length <= 0 or length > 120_000:
                raise ValueError('Размер тела запроса должен быть от 1 байта до 120 КБ')
            data = json.loads(self.rfile.read(length).decode('utf-8'))
            if not isinstance(data, dict):
                raise ValueError('Ожидается JSON-объект')
            return data

        def do_PATCH(self):
            path=urlparse(self.path).path
            try:
                data=self.body()
                if m := re.fullmatch(r'/api/v1/leads/(\d+)',path):
                    lead_id=int(m.group(1))
                    if not data or set(data)-{'status','favorite'}:
                        raise ValueError('Разрешены только status и favorite')
                    for field,value in data.items():
                        if field=='status' and value not in STATUSES:
                            raise ValueError('Недопустимый статус')
                        if field=='favorite' and not isinstance(value,bool):
                            raise ValueError('favorite должен быть boolean')
                        if not store.modify(lead_id,field,int(value) if field=='favorite' else value):
                            return self.respond({'error':'Лид не найден'},404)
                    return self.respond({'lead':store.get(lead_id)})
                if m := re.fullmatch(r'/api/v1/organizations/(\d+)',path):
                    org_id=int(m.group(1))
                    resolved_id=store.set_organization(org_id,data)
                    if not resolved_id:
                        return self.respond({'error':'Организация не найдена'},404)
                    return self.respond({'organization':store.organization(resolved_id)})
                return self.respond({'error':'Путь не найден'},404)
            except (ValueError,TypeError,json.JSONDecodeError) as exc:
                return self.respond({'error':str(exc)},400)
            except Exception:
                if os.getenv('RADAR_VERBOSE')=='1':
                    import traceback
                    traceback.print_exc()
                return self.respond({'error':'Внутренняя ошибка сервера'},500)

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                data = self.body()
                if m := re.fullmatch(r'/api/v1/jobs/(\d+)/retry',path):
                    job=store.retry_job(int(m.group(1)))
                    return self.respond({'job':job} if job else {'error':'Задача не найдена'},200 if job else 404)
                if path == '/api/v1/jobs/run':
                    limit=int(data.get('limit',9))
                    if not 1<=limit<=30:raise ValueError('limit должен быть от 1 до 30')
                    return self.respond({'items':process_batch(store,limit=limit)})
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/pipeline',path):
                    job=store.queue_pipeline(int(m.group(1)),force=data.get('force') is True)
                    return self.respond({'job':job} if job else {'error':'Лид не найден'},202 if job else 404)
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/interactions',path):
                    interaction=store.add_interaction(int(m.group(1)),data.get('kind','note'),data.get('note',''))
                    return self.respond({'id':interaction} if interaction else {'error':'Лид не найден'},201 if interaction else 404)
                if path == '/api/demo/seed':
                    return self.respond({'added': seed(store)})
                if path == '/api/demo/clear':
                    return self.respond({'removed': store.delete_demo()})
                if path == '/api/leads/import':
                    title = str(data.get('title') or '').strip()[:300]
                    desc = str(data.get('description') or '').strip()[:30000]
                    if not title or not desc:
                        raise ValueError('Укажите заголовок и описание')
                    import uuid
                    link = str(data.get('url') or '').strip()[:2000]
                    if link and urlparse(link).scheme not in ('http', 'https'):
                        raise ValueError('Ссылка должна начинаться с http:// или https://')
                    lead = normalize_vacancy({
                        'id': 'manual-' + str(uuid.uuid4()), 'name': title, 'description': desc,
                        'alternate_url': link, 'employer': {'name': str(data.get('employer') or '')[:300]},
                    }, source='manual')
                    return self.respond({'id': store.save(lead), 'lead': lead}, 201)
                if m := re.fullmatch(r'/api/leads/(\d+)/analyze', path):
                    lead_id = int(m.group(1))
                    lead = store.get(lead_id)
                    if lead is None:
                        return self.respond({'error': 'Запись не найдена'}, 404)
                    ai = ai_factory() if ai_factory else OpenRouterAnalyzer(
                        key=os.getenv('OPENROUTER_API_KEY', ''),
                        model=os.getenv('OPENROUTER_MODEL', DEFAULT_MODEL))
                    analysis = ai.analyze(lead)
                    if not store.save_analysis(lead_id, analysis, ai.model, version_key(lead)):
                        return self.respond({'error': 'Объявление изменилось или удалено. Повторите анализ для актуальной карточки.'}, 409)
                    return self.respond({'ok': True, 'lead': store.get(lead_id)})
                if path == '/api/hh/check':
                    client = client_factory() if client_factory else HHClient.from_environment()
                    if not hasattr(client, 'check_connection'):
                        # Только для изолированных тестовых клиентов.
                        return self.respond({'ok': True, 'mode': 'test_double'})
                    return self.respond(client.check_connection())
                if path in ('/api/scan','/api/v1/import/hh'):
                    if 'query' in data:
                        query = str(data['query']).strip()
                        if not query or len(query) > 500:
                            raise ValueError('Запрос HH должен содержать от 1 до 500 символов')
                        terms = [query]
                    elif 'filters' in data:
                        filters = data['filters']
                        if not isinstance(filters, dict):
                            raise ValueError('filters должен быть объектом')
                        terms = [build_query(
                            required=str(filters.get('required', '1С')),
                            any_words=str(filters.get('any', '')),
                            excludes=str(filters.get('exclude', '')),
                            project_words=str(filters.get('project', '')),
                            require_project=filters.get('require_project') is True)]
                    else:
                        terms = data.get('queries', ['1С', '1С ЖКХ'])
                        if not isinstance(terms, list):
                            raise ValueError('queries должен быть массивом')
                        terms = [str(v).strip() for v in terms[:3] if str(v).strip()]
                        if not terms or any(len(x) > 500 for x in terms):
                            raise ValueError('Введите от 1 до 3 запросов до 500 символов')
                    limit = int(data.get('limit', 12))
                    if not 1 <= limit <= 30:
                        raise ValueError('limit должен быть от 1 до 30')
                    client = client_factory() if client_factory else HHClient.from_environment()
                    rows = client.collect(terms, limit_per_query=limit, max_details=30)
                    for raw in rows:
                        lead_id=store.save(normalize_vacancy(raw))
                        if data.get('auto_pipeline') is True:
                            store.queue_pipeline(lead_id)
                    return self.respond({'scanned': len(rows), 'query_used': terms,
                        'message': 'Поиск HH завершён. Проверьте формат сотрудничества вручную.'})
                if m := re.fullmatch(r'/api/leads/(\d+)/(status|favorite)', path):
                    lead_id, action = int(m.group(1)), m.group(2)
                    if action == 'status':
                        value = str(data.get('value', ''))
                        if value not in STATUSES:
                            raise ValueError('Недопустимый статус')
                        field = 'status'
                    else:
                        if not isinstance(data.get('value'), bool):
                            raise ValueError('Ожидается boolean')
                        value = int(data['value'])
                        field = 'favorite'
                    if not store.modify(lead_id, field, value):
                        return self.respond({'error': 'Запись не найдена'}, 404)
                    return self.respond({'ok': True, 'lead': store.get(lead_id)})
                return self.respond({'error': 'Путь не найден'}, 404)
            except AIError as e:
                return self.respond({'error': str(e)}, 422)
            except HHError as e:
                return self.respond({'error': str(e)}, 502)
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.respond({'error': str(e)}, 400)
            except Exception as e:
                if os.getenv('RADAR_VERBOSE') == '1':
                    import traceback
                    traceback.print_exc()
                return self.respond({'error': 'Внутренняя ошибка обработки запроса. Смотрите журнал сервера.'}, 500)
    return Handler


def main():
    parser = argparse.ArgumentParser(description='1C Freelance Radar: локальный интерфейс')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--demo', action='store_true', help='Добавить демонстрационные объявления')
    parser.add_argument('--scan-once', action='store_true', help='Загрузить объявления через HH и выйти (cron)')
    parser.add_argument('--process-jobs-once', action='store_true', help='Выполнить до 30 заданий из очереди и выйти')
    args = parser.parse_args()
    load_env(ROOT / '.env')
    db_path = Path(os.getenv('RADAR_DB_PATH', str(ROOT / 'data' / 'leads.sqlite3')))
    fresh_install = not db_path.exists()
    store = Store(db_path)
    if args.demo or (fresh_install and not (args.scan_once or args.process_jobs_once)):
        added = seed(store)
        print(f'Демонстрационные объявления загружены: {added} (они отмечены как ДЕМО).')
    if args.scan_once:
        client=HHClient.from_environment()
        query=os.getenv('RADAR_SEARCH_QUERY','1С AND (ЖКХ OR РКБ OR БП)')
        found=client.collect([query],limit_per_query=min(30,max(1,int(os.getenv('RADAR_SEARCH_LIMIT','10')))),max_details=30)
        for raw in found:
            record_id=store.save(normalize_vacancy(raw))
            store.queue_pipeline(record_id)
        print(f'Загружено {len(found)} объявлений. Запланирована обработка новых версий.')
        return
    if args.process_jobs_once:
        results=process_batch(store,limit=30)
        print(json.dumps(results,ensure_ascii=False,indent=2))
        return
    server = ThreadingHTTPServer(('127.0.0.1', args.port), build_handler(store))
    url = f'http://127.0.0.1:{server.server_port}'
    print(f'1C Freelance Radar готов: {url}')
    print('Для остановки нажмите Ctrl+C. Интернет нужен для HH и необязательного OpenRouter.')
    stop_worker=threading.Event()
    def worker():
        while not stop_worker.is_set():
            try:
                outcome=process_one(store)
                if outcome is None:
                    stop_worker.wait(2.5)
            except Exception:
                if os.getenv('RADAR_VERBOSE') == '1':
                    import traceback
                    traceback.print_exc()
                stop_worker.wait(3)
    background=threading.Thread(target=worker,daemon=True,name='radar-jobs')
    background.start()
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nОстановка.')
    finally:
        stop_worker.set()
        server.server_close()


if __name__ == '__main__':
    main()
