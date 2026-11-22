from __future__ import annotations

import argparse
import csv
import io
import json
import time
import os
import re
import socket
import sqlite3
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from radar.core import normalize_vacancy, TASK_TYPES
from radar import reply as reply_engine
from radar.ai import AIError, CloudAnalyzer, cloud_configuration, configured_model
from radar.demo import seed
from radar import fl
from radar import sources
from radar.rss import RSSError
from radar.hh import HHClient, HHError
from radar.search import DEFAULT_FL_FILTERS, build_query, text_matcher
from radar.storage import Store, WORK_MODES
from radar.crm import STATUSES as CRM_STATUSES, version_key
from radar.pipeline import process_batch, process_one
from radar.settings import flag, cloud_allowed, number, database_path, daily_model_limit, estimate_cost
from radar.intake import describe as describe_intake
from radar import background, consultant
from radar import lifecycle
from radar import scoring
from radar.transport import ProviderError

ROOT = Path(__file__).resolve().parent
STATUSES = set(CRM_STATUSES)
APP_NAME = 'Radar Project'
VERSION = '0.5.3'


ENV_ENCODINGS = ('utf-8-sig', 'utf-16', 'cp1251')
ENV_HINT = ('Файл .env сохранён в неподдерживаемой кодировке. Пересохраните его в UTF-8 '
            '(Блокнот: «Сохранить как» → кодировка UTF-8) и запустите приложение снова.')


def decode_env(raw: bytes) -> str:
    """Read .env in the encodings Windows editors actually produce.

    Notepad writes UTF-16 with a BOM, some editors write cp1251, and a hand-edited file is
    UTF-8. Reading the bytes as UTF-8 only (QA H1) turned every such file into a raw
    ``UnicodeDecodeError`` traceback before the application could even print a message.
    """
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        try:
            return raw.decode('utf-16')
        except UnicodeDecodeError as error:
            raise ValueError(ENV_HINT) from error
    for encoding in ENV_ENCODINGS:
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
        # UTF-16 without a BOM decodes as UTF-8 into text full of NUL bytes: that is not a
        # readable settings file, and keeping it would create keys nobody can see.
        if '\x00' in text:
            continue
        return text
    raise ValueError(ENV_HINT)


def env_value(raw: str) -> str:
    """One value from one ``KEY=value`` line, without inventing a file name from a typo.

    An unclosed quote or an inline comment used to leak into the value: ``RADAR_DB_PATH``
    with a stray quote created a database whose *name* was the rest of the line (QA M2).
    """
    value = raw.strip()
    if value[:1] in ('"', "'"):
        quote = value[0]
        end = value.find(quote, 1)
        if end < 0:
            raise ValueError(f'В .env незакрытая кавычка: {value[:80]!r}. '
                             'Закройте кавычку или уберите её.')
        return value[1:end]
    return re.split(r'\s+#', value, maxsplit=1)[0].strip()


def load_env(path: Path):
    """Простой формат KEY=value без исполнения кода и дополнительных библиотек."""
    if not path.exists():
        return
    for line in decode_env(path.read_bytes()).splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        if not re.fullmatch(r'[A-Z][A-Z0-9_]*', key):
            continue
        os.environ.setdefault(key, env_value(value))


class Slots:
    """Reserve/release accounting for a ceiling on *new* rows.

    A slot is held before the insert and given back when the row turned out to be a repeat,
    so an already-known order never displaces a new one from the same window.
    """

    def __init__(self, limit):
        self.limit = max(0, int(limit))
        self.reserved = 0
        self._lock = threading.Lock()

    def reserve(self):
        with self._lock:
            if self.reserved >= self.limit:
                return False
            self.reserved += 1
            return True

    def release(self):
        with self._lock:
            if self.reserved > 0:
                self.reserved -= 1

    def used(self):
        with self._lock:
            return self.reserved


class ScanBudget(Slots):
    """Run-wide ceiling on *new* leads, shared by every source of one scan.

    A per-source quota is not enough: five profile sources at 60 each can add 300 leads
    in a single click. The operator's rule is «no more than N new leads per run», so the
    budget is reserved before an insert and released when the row turned out to be a
    repeat. A slot is never double-counted, even when sources finish in parallel.
    """


class SourceQuota(Slots):
    """Per-source ceiling on *new* leads put into the processing queue in one scan.

    The slot must be held by a new lead only. On a large board the first N candidates by
    priority used to be repeats: they occupied the whole quota, so every new order from an
    older page was stored with the `scan_quota` decision and never queued — and the next
    run repeated the same split, so those orders were never processed. Reserved before the
    upsert and released when the row turned out to be a repeat, exactly like the run budget.
    """


def scan_budget():
    """``RADAR_SCAN_MAX_NEW`` — сколько новых лидов прогон может добавить всего."""
    return ScanBudget(number('RADAR_SCAN_MAX_NEW', 60, 1, 500))


def save_scan(store, leads, auto_pipeline=False, *, result=None, on_progress=None, quota=None,
              budget=None, job_budget=None):
    if result is None:
        result = {'scanned': 0, 'added': 0, 'updated': 0, 'existing': 0}
    qualify = flag('RADAR_MVP_ENABLED')
    classify = not qualify and bool(cloud_configuration()[1])
    result.setdefault('skipped', 0)
    slots = SourceQuota(quota) if quota is not None else None
    # A run may only queue as many paid stages as its remaining daily budget can pay for:
    # creating jobs it will refuse is what turned 112 leads into permanent `failed` (QA D1).
    job_slots = Slots(job_budget) if job_budget is not None else None
    def reserve():
        """Слот прогона: бюджет считает строки, которые прогон добавляет в базу."""
        return budget is None or budget.reserve()
    def save(lead, enqueue, queued=None, reserved=False, slot=None, deferred=None):
        track = queued if queued is not None else ([] if job_slots is not None else None)
        before = len(track) if track is not None else 0
        if enqueue and job_slots is not None and not job_slots.reserve():
            # The lead is stored (it is a real order) but not queued: the next run with a
            # budget picks it up from the feed, and no doomed job is created.
            enqueue = False
            result['jobs_deferred'] = result.get('jobs_deferred', 0) + 1
        arguments = {'classify': classify, 'auto_pipeline': enqueue}
        if track is not None:
            arguments['queued'] = track
        _, outcome = store.upsert(lead, **arguments)
        result['scanned'] += 1
        result[outcome] += 1
        if job_slots is not None and enqueue and track is not None and len(track) == before:
            # The stage was already queued for this publication: the slot is not spent.
            job_slots.release()
        if reserved and budget is not None and outcome != 'added':
            # Слот прогона занимает только новый лид: повтор уже известного не тратит бюджет.
            budget.release()
        if slot is not None and outcome != 'added':
            # Слот квоты источника занимает только новый лид: повтор возвращает его, иначе
            # известные заказы с первых страниц вытесняют новые с более старых.
            slot.release()
        if deferred and outcome == 'added':
            # «Отложен» — новый лид, которому не хватило слота; повтор не считается.
            result[deferred] += 1
        if on_progress:
            on_progress(result)
    def skip():
        # Сверх бюджета прогона лид не сохраняется: иначе ограничение «≤ N новых за прогон»
        # обходилось бы аудитными строками. Он останется на площадке и придёт в следующий раз.
        result['skipped'] += 1
    pending = []
    try:
        for lead in leads:
            if qualify and quota is not None and 'intake' in lead:
                pending.append(lead)
            elif reserve():
                save(lead, auto_pipeline or qualify, reserved=budget is not None)
            else:
                skip()
    finally:
        if pending:
            # Only the quota path collects pending candidates, so the slots always exist here.
            assert slots is not None
            # The adapter window is bounded. Preserve a partially received window on source failure.
            queued = []
            result.update(queued=0, deferred=0, no_signal=0)
            seen = set()
            for lead in sorted(pending, key=lambda row: -row['intake']['priority']):
                identity = (lead['source'], lead['external_id'])
                if identity in seen:
                    continue
                seen.add(identity)
                hint = lead['intake']
                signal = hint['priority'] > 0
                permitted = signal and slots.reserve()
                reserved = reserve()
                if not reserved:
                    if permitted:
                        slots.release()
                    skip()
                    continue
                reason = 'candidate' if permitted else 'scan_quota' if signal else 'no_signal'
                lead = {**lead, 'intake': {**hint, 'decision': reason}}
                save(lead, permitted, queued, reserved, slot=slots if permitted else None,
                     deferred=None if permitted else 'deferred' if signal else 'no_signal')
            result['queued'] = len(queued)
    if not result.get('skipped'):
        # Форма ответа не меняется, когда бюджет прогона не исчерпан.
        result.pop('skipped', None)
    return result


def search_sources(store, data, client_factory=None, *, on_progress=None):
    selected = data.get('sources')
    if (not isinstance(selected, list) or not selected or len(selected) > len(sources.LABELS)
            or any(not isinstance(source, str) or source not in sources.LABELS for source in selected)):
        raise ValueError('Выберите хотя бы одну известную площадку')
    inputs = sources.search_inputs(data)
    selected = list(dict.fromkeys(selected))
    budget = scan_budget()
    job_budget = data.get('job_budget')
    if job_budget is not None and (type(job_budget) is not int or job_budget < 0):
        job_budget = None
    results = {}
    partial = {source:{'scanned':0, 'added':0, 'updated':0, 'existing':0} for source in selected}
    def consume(source, leads):
        return save_scan(store, leads, data.get('auto_pipeline') is True, result=partial[source], on_progress=on_progress,
                         quota=sources.scan_quota(source, inputs.limit), budget=budget, job_budget=job_budget)
    for source, counts, error, delay in sources.collect_selected(selected, inputs, client_factory, consume):
        status = {'source': source}
        if error:
            status['error'] = error
            if partial[source]['scanned']:
                status.update(partial[source])
            if delay is not None:
                status['retry_after_seconds'] = delay
        else:
            status.update(counts)
        results[source] = status
    items = [results[source] for source in selected]
    return {'items': items, 'new_leads': sum(item.get('added', 0) for item in items),
            'budget': {'limit': budget.limit, 'used': budget.used()}}


PENDING_KINDS = ('development', 'consultation', 'other', 'unclear')


def project_pending(rows):
    """Report only the model's own type under the «Без оценки ИИ» filter.

    ``task_type`` is written by the classify/deep stages, so it is a model verdict; the
    local text rule is not. Returning a rule-derived ``effective_task_type`` under a filter
    that promises "no AI verdict" showed «Разработка ≈» chips on 48 of 60 rows (QA L1).
    The projection is per-response: the same lead keeps its resolved type everywhere else.
    """
    for row in rows:
        stored = row.get('task_type')
        row['effective_task_type'] = stored if stored in PENDING_KINDS else ''
        row['task_kind_source'] = 'stored' if stored in PENDING_KINDS else ''
    return rows


class RadarHTTPServer(ThreadingHTTPServer):
    """Слушатель, который не делит порт со второй копией.

    На Windows ``SO_REUSEADDR`` позволяет двум процессам слушать один и тот же порт: вторая
    копия молча запускалась, и обе писали в одну базу. Эксклюзивная привязка превращает это
    в понятную ошибку «порт занят».
    """

    allow_reuse_address = os.name != 'nt'


def port_busy_error(port):
    """Проверить порт до открытия базы: вторая копия не должна успеть мигрировать базу."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name != 'nt':
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(('127.0.0.1', port))
        except OSError as error:
            return error
    return None


def runtime_warnings(store=None):
    """Configuration states that make a working build look broken in the interface."""
    from radar.settings import selected
    warnings = []
    if flag('RADAR_MVP_ENABLED'):
        approved = set(selected('RADAR_CLOUD_SOURCES'))
        scraped = set(sources.LABELS) - {'manual', 'telegram'}
        if approved and not (approved & scraped):
            warnings.append('В RADAR_CLOUD_SOURCES нет ни одной площадки: новые объявления '
                            'попадут в REVIEW без квалификации и не получат тип задачи.')
        if not selected('RADAR_POLL_SOURCES'):
            warnings.append('RADAR_POLL_SOURCES пуст: плановый сбор выключен.')
        # The daily ledger cap is checked before every paid call, so a cap below one run's
        # ceiling silently turns the rest of the day's runs into «дневной лимит исчерпан».
        # The default now follows the caps (QA D1); an explicit lower value is honoured but
        # named, and the run itself trims its caps to what is left of the limit.
        per_run = number('RADAR_SCHEDULE_JEV_CAP', 20, 0, 100) + number('RADAR_SCHEDULE_DEEP_CAP', 10, 0, 100)
        daily = daily_model_limit()
        if per_run and daily < per_run:
            warnings.append(f'RADAR_DAILY_MODEL_CALLS={daily} меньше потолка одного прогона '
                            f'({per_run} = Jev + DeepSeek): прогон обрежет потолки до остатка '
                            f'лимита, а не создаст задания, которые не сможет выполнить.')
        if store is not None and store.count() == 0:
            warnings.append('База пуста: выполните поиск по площадкам, включите RADAR_POLL_SOURCES '
                            'или добавьте объявление вручную.')
    return warnings


def build_handler(store: Store, client_factory=None, ai_factory=None, runtime=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = f'RadarProject/{VERSION}'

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
            if path == '/static/radar-mark.svg':
                return self.static('static/radar-mark.svg', 'image/svg+xml')
            if path == '/static/fonts/Bounded-Black.ttf':
                return self.static('static/fonts/Bounded-Black.ttf', 'font/ttf')
            if path == '/api/health':
                return self.respond({'ok': True, 'version': VERSION})
            if path == '/api/v1/runtime':
                from radar.settings import selected, per_run_caps
                from radar import quality
                limit = daily_model_limit()
                used_today = store.model_calls_today()
                jev_cap, deep_cap = per_run_caps()
                return self.respond({'mvp':flag('RADAR_MVP_ENABLED'), 'async_search':runtime is not None and flag('RADAR_MVP_ENABLED'),
                                     'db_path': str(store.path), 'cloud_sources': list(selected('RADAR_CLOUD_SOURCES')),
                                     # The ledger and the run ceiling in one place: a limit
                                     # below the caps is named here and the run trims them (D1).
                                     'budget': {'daily_limit': limit, 'used_today': used_today,
                                                'remaining': max(0, limit - used_today),
                                                'jev_cap': jev_cap, 'deep_cap': deep_cap,
                                                'caps_fit': limit >= jev_cap + deep_cap},
                                     'queue': store.deferred_summary(),
                                     'warnings': runtime_warnings(store),
                                     'quality': quality.summary(store)})
            if path == '/api/v1/quality':
                from radar import quality
                return self.respond(quality.report(store))
            if path == '/api/v1/lifecycle':
                # The queue behind the link checks: how many wait, how long, and when each
                # source was last verified. Read-only.
                return self.respond(store.lifecycle_queue())
            if path == '/api/v1/scheduler':
                if runtime is None:
                    from radar.schedule import ScheduleConfig
                    return self.respond({**ScheduleConfig.load().describe(), 'running': False,
                                         'last_run': None, 'next_run': None})
                return self.respond(runtime.schedule.status())
            if path == '/api/v1/outcomes':
                return self.respond(store.outcome_summary())
            if runtime and (m := re.fullmatch(r'/api/v1/search-runs/([a-f0-9]{32})', path)):
                return self.respond(runtime.status(m.group(1)))
            if path == '/api/v1/sources':
                return self.respond({'items': sources.source_status()})
            if path == '/api/hh/config':
                ua = os.getenv('HH_USER_AGENT', '').strip()
                token = bool(os.getenv('HH_ACCESS_TOKEN', '').strip())
                app = bool(os.getenv('HH_CLIENT_ID', '').strip() and os.getenv('HH_CLIENT_SECRET', '').strip())
                real_agent = bool(ua and 'example.com' not in ua and 'your-email' not in ua)
                use_api = sources.hh_api_configured()
                return self.respond({'configured': real_agent, 'auth_mode': 'access_token' if token else
                                     'application_credentials' if app else 'anonymous', 'authorized': token or app,
                                     'mode': 'api' if use_api else 'rss',
                                     'message': 'Настроен поиск через API HeadHunter.' if use_api else
                                     'Поиск из публичной RSS-ленты HH без ключа. Полное описание открывается на hh.ru.'})
            if path == '/api/ai/status':
                provider, key = cloud_configuration()
                return self.respond({'enabled': bool(key), 'provider': provider.name,
                                     'model': configured_model(provider=provider),
                                     'consult_model': configured_model('consult', provider=provider)})
            if path == '/api/v1/docs':
                return self.respond({'name':APP_NAME,'version':VERSION,
                  'routes':{'GET':['/api/v1/sources','/api/v1/leads','/api/v1/leads/{id}','/api/v1/leads/{id}/history',
                                    '/api/v1/leads/{id}/intelligence','/api/v1/organizations/{id}','/api/v1/jobs',
                                    '/api/v1/jobs/{id}','/api/v1/ranking','/api/v1/quality','/api/v1/lifecycle'],
                            'POST':['/api/v1/import/search','/api/v1/import/hh','/api/v1/import/fl','/api/v1/leads/{id}/pipeline',
                                    '/api/v1/leads/{id}/consult','/api/v1/leads/{id}/draft','/api/v1/leads/{id}/outreach',
                                    '/api/v1/leads/{id}/interactions','/api/v1/jobs/run','/api/v1/jobs/{id}/retry',
                                    '/api/v1/pipeline/requeue-skipped'],
                            'PATCH':['/api/v1/leads/{id}','/api/v1/leads/{id}/archive','/api/v1/leads/{id}/restore',
                                     '/api/v1/leads/{id}/keep-active','/api/v1/organizations/{id}'],
                            'DELETE':['/api/v1/leads/{id}']},
                  'notice':'Локальный REST API. Не публикуйте сервер без аутентификации.'})
            if path == '/api/v1/jobs':
                return self.respond({'items':store.jobs()})
            if path == '/api/v1/ranking':
                return self.respond(store.ranking_info())
            if m := re.fullmatch(r'/api/v1/jobs/(\d+)',path):
                result=store.job(int(m.group(1)))
                return self.respond(result if result else {'error':'Задача не найдена'},200 if result else 404)
            if m := re.fullmatch(r'/api/v1/organizations/(\d+)',path):
                record=store.organization(int(m.group(1)))
                return self.respond(record if record else {'error':'Организация не найдена'},200 if record else 404)
            if m := re.fullmatch(r'/api/v1/leads/(\d+)/history',path):
                lead=store.get(int(m.group(1)))
                return self.respond({'items':store.history(lead['id'])} if lead else {'error':'Лид не найден'},200 if lead else 404)
            if m := re.fullmatch(r'/api/v1/leads/(\d+)/versions',path):
                lead_id = int(m.group(1))
                return self.respond(store.versions(lead_id)) if store.get(lead_id) else self.respond({'error':'Лид не найден'},404)
            if m := re.fullmatch(r'/api/v1/leads/(\d+)/intelligence',path):
                lead_id = int(m.group(1))
                return (self.respond({'items':store.intelligence_runs(lead_id)}) if store.get(lead_id)
                        else self.respond({'error':'Лид не найден'},404))
            if m := re.fullmatch(r'/api/v1/leads/(\d+)',path):
                lead=store.get(int(m.group(1)))
                return self.respond({**lead, **store.provenance(lead['id'])} if lead else {'error':'Лид не найден'},200 if lead else 404)
            if path == '/api/stats':
                return self.respond(store.stats())
            if path in ('/api/leads', '/api/v1/leads'):
                # An unknown parameter used to be ignored, so a typo (`?sourse=fl`) returned
                # the whole feed and looked like a working filter (QA D-8).
                known = {'limit', 'offset', 'project', 'task_type', 'work_mode', 'route', 'gate',
                         'status', 'sort', 'q', 'config', 'fav', 'source', 'duplicates', 'counts',
                         'reason'}
                unknown = sorted(set(q) - known)
                if unknown:
                    return self.respond({'error': 'Неизвестный параметр запроса: ' + ', '.join(unknown)}, 400)
                try:
                    limit = int(q.get('limit', ['500'])[0])
                    offset = int(q.get('offset', ['0'])[0])
                    if not 1 <= limit <= 500 or not 0 <= offset < 2**63:
                        raise ValueError
                except ValueError:
                    return self.respond({'error': 'Укажите limit от 1 до 500 и неотрицательный offset'}, 400)
                project = q.get('project', ['0'])[0]
                task_type = q.get('task_type', ['all'])[0]
                mode = q.get('work_mode', ['all'])[0]
                if mode not in ('all', *WORK_MODES):
                    return self.respond({'error':'Неизвестный рабочий режим'},400)
                route = q.get('route', ['feed'])[0]
                # A mistyped route used to return the whole feed, which reads as a broken filter.
                if route not in ('feed', 'KEEP', 'REVIEW', 'REJECT', 'intake', 'audit', 'archive'):
                    return self.respond({'error':'Неизвестный фильтр квалификации'},400)
                gate = q.get('gate', [''])[0]
                if gate and gate not in scoring.GATES:
                    return self.respond({'error':'Неизвестная причина отбора'},400)
                # `gate` only filters the audit list; outside it the value was silently ignored,
                # so `?gate=not_1c` looked applied while the feed stayed unfiltered (QA D-7).
                if gate and route != 'audit':
                    return self.respond({'error':'Параметр gate применим только с route=audit'},400)
                reason = q.get('reason', [''])[0]
                if reason and reason not in lifecycle.ARCHIVE_REASONS:
                    return self.respond({'error':'Неизвестная причина архива'},400)
                # The reason belongs to the archive: accepting it elsewhere would look
                # applied while the list stayed unfiltered.
                if reason and route != 'archive':
                    return self.respond({'error':'Параметр reason применим только с route=archive'},400)
                if task_type not in (*TASK_TYPES, 'all', 'pending', 'untyped'):
                    return self.respond({'error':'Неизвестный тип задачи'},400)
                status_filter = q.get('status', ['all'])[0]
                # An unknown status used to be ignored and returned the whole feed.
                if status_filter not in ('all', 'promising', 'contacts', *STATUSES):
                    return self.respond({'error':'Неизвестный статус'},400)
                sort_filter = q.get('sort', ['score'])[0]
                # An unknown sort silently fell back to the score order, hiding a typo.
                if sort_filter not in ('score', 'newest', 'oldest'):
                    return self.respond({'error':'Неизвестная сортировка'},400)
                filters = dict(
                    search=q.get('q', [''])[0], status=status_filter,
                    config=q.get('config', ['all'])[0], sort=sort_filter,
                    only_fav=q.get('fav', ['0'])[0] == '1', source=q.get('source', ['all'])[0],
                    project_only=project == '1', small_only=project == 'small', format_filter=project, task_type=task_type,
                    route=route, gate=gate, archive_reason=reason,
                    include_duplicates=route in ('REJECT', 'intake', 'audit', 'archive') or q.get('duplicates') == ['1'] or not flag('RADAR_MVP_ENABLED'))
                rows = store.list(**filters, work_mode=mode, limit=limit + 1, offset=offset)
                if task_type == 'pending':
                    project_pending(rows)
                response = {'items': rows[:limit], 'has_more': len(rows) > limit}
                # What the feed actually showed is the denominator of every outcome metric;
                # recording it once per lead and weights version keeps that auditable.
                if route == 'feed' and sort_filter == 'score' and offset == 0 and rows:
                    response['exposures'] = store.record_exposures(rows[:limit])
                if q.get('counts') == ['1']:
                    del filters['sort']
                    response['counts'] = store.feed_counts(**filters, work_mode=mode)
                return self.respond(response)
            if m := re.fullmatch(r'/api/leads/(\d+)', path):
                data = store.get(int(m.group(1)))
                return self.respond({**data, **store.provenance(data['id'])} if data else None, 200 if data else 404)
            if path == '/api/export.json':
                # The export is the full audit trail, not the feed; `gated` makes the
                # difference explicit instead of leaving it to `rank_gate` inspection (QA D-9).
                # `gate_override`/`in_feed` keep a hand-restored lead reproducible: the reason
                # it was excluded is exported next to the decision that put it back.
                rows = [dict(row, gated=bool(row.get('rank_gate')),
                             gate_override=int(bool(row.get('gate_override'))),
                             archived=int(bool(row.get('archived_at'))),
                             archive_reason=row.get('archive_reason') or '',
                             keep_active=int(bool(row.get('keep_active'))),
                             in_feed=(not row.get('rank_gate') or bool(row.get('gate_override')))
                                     and not row.get('archived_at'))
                        for row in store.list(sort='newest', limit=None) if row]
                self.headers_base(200, 'application/json; charset=utf-8', filename='radar-project-leads.json')
                return self.wfile.write(json.dumps(rows, ensure_ascii=False, indent=2).encode('utf-8'))
            if path == '/api/export.csv':
                rows = store.list(sort='newest', limit=None)
                f = io.StringIO(newline='')
                # `effective_task_type`/`task_kind_source` are additive: without them the CSV
                # silently dropped the type that the interface displays (QA L2). `gated`
                # distinguishes the 337 exported rows from the 138 the feed shows (QA D-9).
                cols = ['id', 'source', 'demo', 'title', 'employer', 'url', 'published_at', 'score', 'task_type',
                        'effective_task_type', 'task_kind_source', 'rank_score', 'rank_gate', 'gated',
                        'gate_override', 'in_feed', 'gate_override_at',
                        'archived', 'archive_reason', 'keep_active', 'source_status', 'last_checked_at',
                        'closed_at', 'archived_at',
                        'rank_explanation', 'config_names', 'config_kind', 'project_type', 'complexity',
                        'status', 'favorite', 'salary_from', 'salary_to', 'currency', 'risks']
                w = csv.DictWriter(f, fieldnames=cols, extrasaction='ignore', delimiter=';')
                w.writeheader()
                for item in rows:
                    if not item:
                        continue
                    item = dict(item, gated=int(bool(item.get('rank_gate'))),
                                gate_override=int(bool(item.get('gate_override'))),
                                archived=int(bool(item.get('archived_at'))),
                                keep_active=int(bool(item.get('keep_active'))),
                                in_feed=int((not item.get('rank_gate') or bool(item.get('gate_override')))
                                            and not item.get('archived_at')))
                    w.writerow({k: ', '.join(item[k]) if isinstance(item.get(k), list) else item.get(k, '') for k in cols})
                self.headers_base(200, 'text/csv; charset=utf-8', filename='radar-project-leads.csv')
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
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/qualification',path):
                    lead_id = int(m.group(1))
                    if set(data) != {'route'}:
                        raise ValueError('Укажите route')
                    if not store.review_route(lead_id,data['route']):
                        return self.respond({'error':'Лид не найден'},404)
                    return self.respond({'lead':store.get(lead_id)})
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/gate',path):
                    # The rare manual decision: a gate kept the lead out, the operator
                    # disagrees. `rank_gate` is never cleared — only the membership changes.
                    lead_id = int(m.group(1))
                    if set(data) != {'restore'} or not isinstance(data['restore'], bool):
                        raise ValueError('Укажите restore: true — вернуть в ленту, false — убрать')
                    lead = store.set_gate_override(lead_id, data['restore'])
                    if lead is None:
                        return self.respond({'error':'Лид не найден'},404)
                    return self.respond({'lead':lead})
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/archive',path):
                    # «Архивировать» with a reason. The lead leaves the feed and keeps its
                    # whole history; the reason is shown in the archive view.
                    lead_id = int(m.group(1))
                    reason = data.get('reason') or 'manual'
                    if not isinstance(reason, str) or reason not in lifecycle.ARCHIVE_REASONS:
                        raise ValueError('Укажите причину: ' + ', '.join(sorted(lifecycle.ARCHIVE_REASONS)))
                    result = store.archive_lead(lead_id, reason)
                    if result is None:
                        return self.respond({'error':'Лид не найден'},404)
                    return self.respond({'lead': store.get(lead_id), 'archive': result})
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/restore',path):
                    # «Вернуть в ленту» из архива: one action, fully reversible.
                    lead_id = int(m.group(1))
                    result = store.restore_lead(lead_id)
                    if result is None:
                        return self.respond({'error':'Лид не найден'},404)
                    return self.respond({'lead': store.get(lead_id), 'restore': result})
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/keep-active',path):
                    # «Закрепить в ленте»: the only flag that protects a lead from the age
                    # policy. Deliberately separate from `gate` (owner's clarification У1).
                    lead_id = int(m.group(1))
                    if set(data) != {'value'} or not isinstance(data['value'], bool):
                        raise ValueError('Укажите value: true — закрепить, false — снять закрепление')
                    result = store.set_keep_active(lead_id, data['value'])
                    if result is None:
                        return self.respond({'error':'Лид не найден'},404)
                    return self.respond({'lead': store.get(lead_id), 'keep_active': result})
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
                    # Existence is checked before field validation: an unknown organisation
                    # answers 404 even when the body is empty or invalid.
                    if store.organization(org_id) is None:
                        return self.respond({'error':'Организация не найдена'},404)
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

        def do_DELETE(self):
            path = urlparse(self.path).path
            try:
                if m := re.fullmatch(r'/api/v1/leads/(\d+)', path):
                    lead_id = int(m.group(1))
                    # Physical deletion is the last resort: an archived row without any
                    # history. Everything else answers 409 and names what blocks it.
                    result, blockers = store.delete_lead(lead_id)
                    if result is None:
                        if blockers:
                            return self.respond({'error': 'Удалить нельзя: у записи есть история',
                                                 'blockers': blockers}, 409)
                        return self.respond({'error': 'Лид не найден'}, 404)
                    return self.respond(result)
                return self.respond({'error': 'Путь не найден'}, 404)
            except (ValueError, TypeError) as exc:
                return self.respond({'error': str(exc)}, 400)
            except Exception:
                if os.getenv('RADAR_VERBOSE') == '1':
                    import traceback
                    traceback.print_exc()
                return self.respond({'error': 'Внутренняя ошибка сервера'}, 500)

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                data = self.body()
                if path == '/api/v1/chat':
                    history = data.get('messages')
                    if not isinstance(history, list) or not 1 <= len(history) <= 11 or len(history) % 2 == 0:
                        raise ValueError('Некорректная история чата')
                    if any(not isinstance(s,str) or not 1 <= len(s.strip()) <= 6000 for s in history):
                        raise ValueError('Некорректное сообщение чата')
                    # One projection for every mode: the chat sees the feed's own rows in the
                    # feed's own order (rank_score), never a private list sorted by the old
                    # heuristic score. An empty selection is answered with its reason below
                    # instead of spending a paid call on «leads пуст».
                    projection = consultant.context(store, history[-1])
                    leads, outcomes = projection['leads'], projection['outcomes']
                    selection = projection['selection']
                    if not leads:
                        return self.respond({'answer': selection['message'], 'recommendations': [],
                                             'notice': selection['reason'] or 'empty',
                                             'selection': selection})
                    context = json.dumps({'leads': leads, 'outcomes': outcomes,
                                          'selection': selection}, ensure_ascii=False)
                    messages = [{'role': 'system', 'content': consultant.system_prompt(selection)}]
                    for index, content in enumerate(history):
                        if not isinstance(content, str) or not 1 <= len(content.strip()) <= 6000:
                            raise ValueError('Некорректное сообщение чата')
                        messages.append({'role': 'assistant' if index % 2 else 'user', 'content':content.strip()})
                    messages[-1]['content'] = json.dumps({'question':history[-1],'radar_data':json.loads(context)},ensure_ascii=False)
                    usage = {}
                    # A chat answer is a paid call like any other: it is written to the
                    # ledger, counted against RADAR_DAILY_MODEL_CALLS and refused when the
                    # limit is spent (QA H2 — four calls went around the budget). The ledger
                    # row is reserved *before* the client exists: a refusal must not build a
                    # paid client or reach the provider at all.
                    try:
                        model = str(configured_model('consult') or 'chat')
                    except Exception:  # noqa: BLE001 - a model name is diagnostics, not work
                        model = 'chat'
                    call_id = store.reserve_model_call('chat', model=model)
                    if call_id is None:
                        return self.respond({
                            'answer': f'Дневной лимит платных вызовов исчерпан '
                                      f'({daily_model_limit()} за сутки). Выборка из '
                                      f'{selection["count"]} лидов не потеряна — повторите '
                                      f'после полуночи или поднимите RADAR_DAILY_MODEL_CALLS.',
                            'recommendations': [], 'notice': 'daily_limit',
                            'selection': selection, 'usage': usage}, 429)
                    ai = ai_factory() if ai_factory else CloudAnalyzer.from_environment('consult')
                    started = time.monotonic()
                    try:
                        response = ai.chat(messages, max_tokens=2400, temperature=0.3,
                                           metadata=usage)
                    except (AIError, ProviderError) as error:
                        store.finish_model_call(call_id, status='error', error=str(error),
                                                duration_ms=round((time.monotonic() - started) * 1000))
                        # A provider failure is its own message, not an empty answer and not a
                        # silent «ничего не нашлось».
                        return self.respond({
                            'answer': f'Модель не ответила: {error}. Выборка из '
                                      f'{selection["count"]} лидов не потеряна — повторите запрос.',
                            'recommendations': [], 'notice': 'provider_error',
                            'selection': selection, 'usage': usage})
                    store.finish_model_call(call_id, status='ok', result={'usage': usage},
                                            duration_ms=round((time.monotonic() - started) * 1000))
                    try:
                        reply = json.loads(re.sub(r'^\s*```(?:json)?\s*|\s*```\s*$', '', response, flags=re.I))
                    except ValueError:
                        reply = {}
                    if not isinstance(reply, dict):
                        reply = {}
                    by_id = {lead['id']:lead for lead in leads}
                    cards = {}
                    recommendations = reply.get('recommendations')
                    if isinstance(recommendations, list):
                        for item in recommendations[:30]:
                            if not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] not in by_id:
                                continue
                            reason = item.get('reason')
                            cards.setdefault(item['id'], {**by_id[item['id']],
                                                         'reason':reason[:350] if isinstance(reason,str) else ''})
                    # Older model responses put each recommended lead in a numbered Markdown item.
                    if not cards:
                        raw = reply.get('answer', response)
                        raw = raw if isinstance(raw, str) else ''
                        entries = re.split(r'(?m)^\s*(?:\*\*)?\d+[.)]\s+', raw)
                        for entry in entries[1:]:
                            match = re.match(r'(?:\*\*)?id\s*[:#]?\s*(\d+)\b', entry, re.I)
                            lead = by_id.get(int(match[1])) if match else None
                            if not lead:
                                urls = {url.rstrip(').,*/') for url in re.findall(r'https?://[^\s<>]+', entry)}
                                heading = entry.splitlines()[0].strip('* ').casefold() if entry.strip() else ''
                                candidates = [row for row in leads if row['url'] and row['url'].rstrip('/') in urls]
                                if not candidates:
                                    candidates = [row for row in leads if row['title'] and
                                                  (heading == row['title'].casefold() or
                                                   heading.startswith(row['title'].casefold() + ' —'))]
                                if len(candidates) != 1:
                                    continue
                                lead = candidates[0]
                            lines = entry.splitlines()[1:]
                            reason = ' '.join(line.strip() for line in lines if line.strip() and 'http' not in line)
                            cards.setdefault(lead['id'], {**lead, 'reason':reason[:350]})
                    answer = None if cards and not recommendations else reply.get('answer')
                    if not isinstance(answer, str):
                        answer = 'Подборка заказов' if cards else response
                    return self.respond({'answer':answer, 'recommendations':list(cards.values()),
                                         'usage': usage})
                if m := re.fullmatch(r'/api/v1/jobs/(\d+)/retry',path):
                    job=store.retry_job(int(m.group(1)))
                    return self.respond({'job':job} if job else {'error':'Задача не найдена'},200 if job else 404)
                if path == '/api/v1/classification/queue':
                    if flag('RADAR_MVP_ENABLED'):
                        raise ValueError('В режиме MVP запустите квалификацию из нужной карточки.')
                    if not cloud_configuration()[1]:
                        raise ValueError('Для классификации укажите ключ ИИ в .env.')
                    return self.respond({'queued':store.queue_existing_classifications()},202)
                if path == '/api/v1/pipeline/requeue-skipped':
                    # Bulk re-run after RADAR_CLOUD_SOURCES / RADAR_JEV_ENABLED changed.
                    result = store.queue_skipped_pipeline()
                    blocked = result['skipped'] - result['queued']
                    if blocked:
                        # Name the variable to change: a partial re-run must not look like success.
                        result['warning'] = (
                            f'Не перезапущено: {blocked}. Включите RADAR_JEV_ENABLED, укажите ключ '
                            'модели и добавьте площадки в RADAR_CLOUD_SOURCES.' if not result['queued']
                            else f'Не перезапущено: {blocked} из {result["skipped"]} — источник этих '
                                 'лидов всё ещё не разрешён в RADAR_CLOUD_SOURCES.')
                    return self.respond(result, 202)
                if path == '/api/v1/jobs/run':
                    limit=int(data.get('limit',9))
                    if not 1<=limit<=30:raise ValueError('limit должен быть от 1 до 30')
                    return self.respond({'items':process_batch(store,limit=limit)})
                if path == '/api/v1/scheduler/run':
                    if runtime is None:
                        raise ValueError('Планировщик недоступен в режиме только для просмотра')
                    return self.respond(runtime.schedule.start('manual'), 202)
                if path == '/api/v1/search-runs' and runtime:
                    ids = data.get('sources')
                    if not isinstance(ids,list) or not 1 <= len(ids) <= len(sources.LABELS) or any(not isinstance(s,str) or s not in sources.LABELS for s in ids):
                        raise ValueError('Выберите известные площадки')
                    sources.search_inputs(data)
                    return self.respond(runtime.enqueue({**data,'sources':list(dict.fromkeys(ids))}),202)
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/commercial-events', path):
                    event = store.commercial_event(int(m.group(1)),data.get('kind'),data.get('rub_minor'),data.get('minutes'))
                    return self.respond({'id':event},201) if event else self.respond({'error':'Лид не найден'},404)
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/draft', path):
                    lead = store.get(int(m.group(1)))
                    if not lead:
                        return self.respond({'error':'Лид не найден'},404)
                    # Черновик по умолчанию собирается локально: бесплатно, мгновенно и
                    # на любом источнике. Это подготовка текста, а не отправка — сообщение
                    # заказчику оператор отправляет сам.
                    draft = reply_engine.compose(lead)
                    model = 'local'
                    warnings = reply_engine.lint(draft)
                    if data.get('cloud') is True:
                        # Платный вызов — только по явному запросу оператора.
                        if sources.telegram_lead(lead) or flag('RADAR_MVP_ENABLED') and not cloud_allowed(lead):
                            return self.respond({'error':'Источник не разрешён для облачного анализа'},422)
                        ai = ai_factory() if ai_factory else CloudAnalyzer.from_environment('writer')
                        try:
                            draft = ai.draft(lead, store.organization(lead['organization_id']) or {},
                                             lead['dossier'] or lead['ai_analysis'])
                            model = ai.model
                        except (AIError, ProviderError) as error:
                            warnings.append(f'Облачный черновик недоступен: {error}')
                    if not store.save_generated_draft(lead['id'],version_key(lead),draft,model):
                        return self.respond({'error':'Публикация изменилась'},409)
                    return self.respond({'draft':draft,'model':model,'warnings':warnings,
                                         'urgent':lead.get('urgent')})
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/outreach', path):
                    # Ручная отметка отклика: пишет TTFR и исход, ничего не отправляет.
                    result = store.mark_outreach(int(m.group(1)), str(data.get('channel') or 'manual'))
                    return self.respond(result,201) if result else self.respond({'error':'Лид не найден'},404)
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/pipeline',path):
                    job=store.queue_pipeline(int(m.group(1)),force=data.get('force') is True)
                    return self.respond({'job':job} if job else {'error':'Лид не найден'},202 if job else 404)
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/interactions',path):
                    interaction=store.add_interaction(int(m.group(1)),data.get('kind','note'),data.get('note',''))
                    return self.respond({'id':interaction} if interaction else {'error':'Лид не найден'},201 if interaction else 404)
                if path == '/api/demo/seed':
                    if flag('RADAR_MVP_ENABLED'):
                        return self.respond({'error': 'Демо-данные отключены в рабочем режиме'}, 404)
                    return self.respond({'added': seed(store)})
                if path == '/api/demo/clear':
                    if flag('RADAR_MVP_ENABLED'):
                        return self.respond({'error': 'Демо-данные отключены в рабочем режиме'}, 404)
                    return self.respond({'removed': store.delete_demo()})
                if path == '/api/leads/import':
                    title = str(data.get('title') or '').strip()[:300]
                    desc = str(data.get('description') or '').strip()[:30000]
                    if not title or not desc:
                        raise ValueError('Укажите заголовок и описание')
                    import uuid
                    link = str(data.get('url') or '').strip()[:2000]
                    if link and not sources.public_link(link):
                        raise ValueError('Укажите ссылку на объявление с http:// или https://')
                    source = sources.manual_source(link)
                    external_id = sources.manual_reference(link) if link else 'manual-' + str(uuid.uuid4())
                    employment = {'id': 'PROJECT', 'name': 'Фриланс-заказ'} if source in (
                        'fl', '1clancer', 'freelancehunt', 'weblancer', 'yellowhub', 'kwork',
                        'freelance_ru', 'contractis', 'flaks') else {}
                    lead = normalize_vacancy({
                        'id': external_id, 'name': title, 'description': desc, 'employment_form': employment,
                        'alternate_url': link, 'employer': {'name': str(data.get('employer') or '')[:300]},
                        # The operator saw the order now: without a date the feed row would
                        # claim «дата неизвестна» for something just added.
                        'published_at': str(data.get('published_at') or '').strip()
                        or datetime.now(timezone.utc).isoformat(),
                    }, source=source)
                    qualify = flag('RADAR_MVP_ENABLED')
                    lead_id, outcome = store.upsert(lead, classify=not qualify and bool(cloud_configuration()[1]), auto_pipeline=qualify)
                    return self.respond({'id': lead_id, 'lead': store.get(lead_id)}, 201 if outcome == 'added' else 200)
                if m := re.fullmatch(r'/api/leads/(\d+)/analyze', path):
                    lead_id = int(m.group(1))
                    lead = store.get(lead_id)
                    if lead is None:
                        return self.respond({'error': 'Запись не найдена'}, 404)
                    if sources.telegram_lead(lead) or flag('RADAR_MVP_ENABLED') and not cloud_allowed(lead):
                        return self.respond({'error': 'Для этого источника доступен только локальный анализ.'}, 400)
                    if flag('RADAR_MVP_ENABLED'):
                        return self.respond({'job':store.queue_deep(lead_id)},202)
                    ai = ai_factory() if ai_factory else CloudAnalyzer.from_environment()
                    analysis = ai.analyze(lead)
                    if not store.save_analysis(lead_id, analysis, ai.model, version_key(lead)):
                        return self.respond({'error': 'Объявление изменилось или удалено. Повторите анализ для актуальной карточки.'}, 409)
                    return self.respond({'ok': True, 'lead': store.get(lead_id)})
                if m := re.fullmatch(r'/api/v1/leads/(\d+)/consult', path):
                    question = data.get('question')
                    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 1500:
                        raise ValueError('Введите вопрос длиной от 1 до 1500 символов')
                    lead = store.get(int(m.group(1)))
                    if lead is None:
                        return self.respond({'error': 'Лид не найден'}, 404)
                    if sources.telegram_lead(lead) or flag('RADAR_MVP_ENABLED') and not cloud_allowed(lead):
                        return self.respond({'error': 'Для объявлений из Telegram доступен локальный анализ.'}, 400)
                    ai = CloudAnalyzer.from_environment('consult')
                    return self.respond({'answer': ai.consult(lead, question.strip()), 'model': ai.model})
                if path == '/api/hh/check':
                    if not client_factory and not sources.hh_api_configured():
                        leads = sources.collect_hh(['1С'], 1)
                        return self.respond({'ok': True, 'found': len(leads), 'mode': 'rss'})
                    client = client_factory() if client_factory else HHClient.from_environment()
                    if not hasattr(client, 'check_connection'):
                        # Только для изолированных тестовых клиентов.
                        return self.respond({'ok': True, 'mode': 'test_double'})
                    return self.respond(client.check_connection())
                if path == '/api/v1/import/search':
                    return self.respond(search_sources(store, data, client_factory))
                if path == '/api/v1/import/fl':
                    options = sources.search_inputs(data)
                    leads = sources.collect('fl', options)
                    return self.respond(save_scan(store, leads, data.get('auto_pipeline') is True, quota=options.limit))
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
                            excludes='' if flag('RADAR_MVP_ENABLED') else str(filters.get('exclude', '')),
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
                    leads = sources.iter_hh(terms, limit, project_only=data.get('project_only') is True,
                                               client_factory=client_factory)
                    if flag('RADAR_MVP_ENABLED'):
                        options = sources.search_inputs({'limit': limit, 'filters': data.get('filters', {})})
                        leads = ({**lead, 'intake': describe_intake(lead, options)} for lead in leads)
                    result = save_scan(store, leads, data.get('auto_pipeline') is True, quota=limit)
                    return self.respond({**result, 'query_used': terms,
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
            except ProviderError as e:
                return self.respond({'error': str(e)}, 422)
            except (HHError, RSSError, sources.SourceError) as e:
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
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--headless', action='store_true', help='Фоновые сборщики и очередь без HTTP-сервера')
    parser.add_argument('--backup', metavar='NEW_FILE', help='Сделать согласованную резервную копию SQLite и выйти')
    parser.add_argument('--demo', action='store_true', help='Добавить демонстрационные объявления')
    parser.add_argument('--scan-once', action='store_true', help='Загрузить объявления через HH и выйти (cron)')
    parser.add_argument('--scan-fl-once', action='store_true', help='Загрузить заказы из ленты FL.ru и выйти')
    parser.add_argument('--scan-sources-once', nargs='?', const='default', metavar='SOURCES',
                        help='Поиск по настроенным площадкам или по указанным кодам через запятую')
    parser.add_argument('--scan-limit', type=int, default=30, metavar='N',
                        help='Размер окна поиска для --scan-sources-once (1..30, по умолчанию 30)')
    parser.add_argument('--quality-report', action='store_true',
                        help='Напечатать метрику отбора (precision/recall по разметке) и выйти')
    parser.add_argument('--top', nargs='?', const=10, type=int, metavar='N',
                        help='Напечатать приоритетную ленту в консоль (по умолчанию 10) и выйти')
    parser.add_argument('--audit', action='store_true',
                        help='С --top: напечатать причины отбора вместо ленты')
    parser.add_argument('--process-jobs-once', action='store_true', help='Выполнить до 30 заданий из очереди и выйти')
    parser.add_argument('--lifecycle-once', action='store_true',
                        help='Проверить ссылки, убрать устаревшие и закрытые лиды в архив и выйти')
    parser.add_argument('--purge', action='store_true',
                        help='С --lifecycle-once: физически очистить старые архивные записи (нужен бэкап)')
    parser.add_argument('--dry-run', action='store_true',
                        help='С --lifecycle-once: только показать, что было бы сделано, ничего не меняя')
    args = parser.parse_args()
    try:
        load_env(ROOT / '.env')
    except ValueError as error:
        # A settings file that cannot be read is a configuration problem, not a crash:
        # the operator gets one sentence and the way out instead of a traceback (QA H1/M2).
        parser.exit(2, f'{error}\n')
    if args.top is not None:
        # Read-only: the morning look must not migrate, rescore or lock the working base.
        from radar.preview import ReadOnlyStore
        from radar import terminal
        if not 1 <= args.top <= 100:
            parser.exit(2, '--top принимает от 1 до 100 записей\n')
        db_path = database_path(ROOT)
        if not db_path.exists():
            print(f'База данных не найдена: {db_path}')
            print('Первый запуск создаёт базу: python main.py (или python main.py --demo для проверки интерфейса).')
            return
        store = ReadOnlyStore(db_path)
        print(f'База данных: {db_path}')
        try:
            report = (terminal.audit_lines(store, args.top) if args.audit
                      else terminal.feed_lines(store, args.top))
        except sqlite3.OperationalError as error:
            # An old database is migrated on the first normal start. --top never writes,
            # so it explains the situation instead of half-migrating the file.
            parser.exit(1, f'База данных требует миграции ({error}).\n'
                           f'Запустите python main.py один раз (приложение обновит схему), затем повторите --top.\n')
        print('\n'.join(report))
        return
    if args.quality_report:
        # Fixtures plus the live database when it exists. The report is read-only: it must
        # never migrate or rescore the working base just to print numbers.
        from radar import quality
        from radar.preview import ReadOnlyStore
        db_path = database_path(ROOT)
        store = ReadOnlyStore(db_path) if db_path.exists() else None
        print(quality.text_report(store))
        return
    db_path = database_path(ROOT)
    fresh_install = not db_path.exists()
    will_serve = not args.headless and not (args.backup or args.scan_once or args.scan_fl_once
                                            or args.scan_sources_once or args.process_jobs_once
                                            or args.lifecycle_once)
    if will_serve:
        busy = port_busy_error(args.port)
        if busy:
            # Checked before the database is opened: the second copy must not migrate or
            # rescore the base of the copy that is already running.
            parser.exit(1, f'Порт {args.port} занят или недоступен: {busy}.\n'
                           f'Закройте другую копию Radar или запустите с другим портом: '
                           f'python main.py --port {args.port + 1}\n')
    store = Store(db_path)
    # Printed on every start: the operator must see which database is actually in use.
    print(f'База данных: {db_path}')
    if args.backup and not args.lifecycle_once:
        try:
            print(background.backup(store, args.backup))
        except ValueError as error:
            # An existing path is an operator mistake, not a crash: print the reason and exit.
            parser.exit(1, f'{error}\n')
        return
    if args.lifecycle_once:
        # One pass of the lifecycle: link checks → archive by closure/age → (rarely) purge.
        # `--dry-run` writes nothing; a real purge always makes its own backup first.
        backup_path = args.backup or None
        if args.purge and not args.dry_run and not backup_path:
            stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
            backup_path = ROOT / 'data' / 'backups' / f'radar-before-purge-{stamp}.sqlite3'
        report = lifecycle.run(store, check=not args.dry_run, purge_records=args.purge,
                               backup=backup_path, dry_run=args.dry_run)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        queue = report.get('queue') or store.lifecycle_queue()
        print(f"Очередь проверки: ждут {queue['waiting']}, ни разу не проверено "
              f"{queue['never_checked']}, просрочено {queue['overdue']}, "
              f"голодают {queue['starved']} · медиана ожидания "
              f"{queue['median_wait_hours']} ч, максимум {queue['max_wait_hours']} ч")
        return
    if args.demo or (fresh_install and not flag('RADAR_MVP_ENABLED') and not (args.headless or args.scan_once or args.scan_fl_once or args.scan_sources_once or args.process_jobs_once or args.lifecycle_once)):
        added = seed(store)
        print(f'Демонстрационные объявления загружены: {added} (они отмечены как ДЕМО).')
    if args.scan_once or args.scan_fl_once or args.scan_sources_once:
        try:
            if args.scan_once:
                query = os.getenv('RADAR_SEARCH_QUERY', '1С AND (ЖКХ OR РКБ OR БП)')
                limit = min(30, max(1, int(os.getenv('RADAR_SEARCH_LIMIT', '10'))))
                leads = sources.iter_hh([query], limit)
                if flag('RADAR_MVP_ENABLED'):
                    options = sources.search_inputs({'limit': limit})
                    leads = ({**lead, 'intake': describe_intake(lead, options)} for lead in leads)
                print('HH:', save_scan(store, leads, auto_pipeline=True, quota=limit))
            if args.scan_fl_once:
                match = text_matcher(os.getenv('RADAR_FL_REQUIRED', DEFAULT_FL_FILTERS['required']),
                                     os.getenv('RADAR_FL_ANY', ''), os.getenv('RADAR_FL_EXCLUDE', DEFAULT_FL_FILTERS['exclude']))
                min_budget = int(os.getenv('RADAR_FL_MIN_BUDGET') or 0)
                if not 0 <= min_budget <= 999_999_999:
                    raise ValueError('RADAR_FL_MIN_BUDGET должен быть от 0 до 999 999 999 ₽')
                if flag('RADAR_MVP_ENABLED'):
                    options = sources.search_inputs({'filters': {'required': os.getenv('RADAR_FL_REQUIRED', DEFAULT_FL_FILTERS['required']),
                                                                   'any': os.getenv('RADAR_FL_ANY', ''),
                                                                   'exclude': os.getenv('RADAR_FL_EXCLUDE', DEFAULT_FL_FILTERS['exclude']),
                                                                   'min_budget': min_budget}})
                    print('FL.ru:', save_scan(store, sources.collect('fl', options), auto_pipeline=True,
                                              quota=sources.scan_quota('fl', options.limit)))
                else:
                    print('FL.ru:', save_scan(store, fl.collect(match, min_budget=min_budget), auto_pipeline=True))
            if args.scan_sources_once:
                if not 1 <= args.scan_limit <= 30:
                    raise ValueError('--scan-limit должен быть от 1 до 30')
                selected = ([item['id'] for item in sources.source_status() if item['default_selected']]
                            if args.scan_sources_once == 'default' else [item.strip() for item in args.scan_sources_once.split(',')])
                filters = {'required': os.getenv('RADAR_FL_REQUIRED', DEFAULT_FL_FILTERS['required']),
                           'any': os.getenv('RADAR_FL_ANY', ''),
                           'exclude': os.getenv('RADAR_FL_EXCLUDE', DEFAULT_FL_FILTERS['exclude']),
                           'min_budget': os.getenv('RADAR_FL_MIN_BUDGET', '0'),
                           'max_budget': os.getenv('RADAR_MAX_BUDGET', '0'),
                           'currency': os.getenv('RADAR_BUDGET_CURRENCY', 'RUB'),
                           'small_only': os.getenv('RADAR_SMALL_ONLY') == '1'}
                result = search_sources(store, {'sources': selected, 'filters': filters,
                                                'limit': args.scan_limit})
                print(json.dumps(result, ensure_ascii=False, indent=2))
                if any('error' in item for item in result['items']):
                    parser.exit(1)
        except (HHError, RSSError, ValueError) as error:
            parser.exit(1, f'{error}\n')
        return
    if args.process_jobs_once:
        results=process_batch(store,limit=30)
        print(json.dumps(results,ensure_ascii=False,indent=2))
        return
    runtime = background.Background(store, search_sources)
    try:
        server = None if args.headless else RadarHTTPServer(('127.0.0.1', args.port), build_handler(store,runtime=runtime))
    except OSError as error:
        # A second copy or another program on the port is an operator situation, not a crash:
        # print what happened and which port is free to use instead of a traceback.
        parser.exit(1, f'Порт {args.port} занят или недоступен: {error}.\n'
                       f'Закройте другую копию Radar или запустите с другим портом: python main.py --port {args.port + 1}\n')
    url = f'http://127.0.0.1:{server.server_port}' if server else 'фоновый режим без HTTP'
    print(f'{APP_NAME} готов: {url}')
    print('Для остановки нажмите Ctrl+C. Интернет нужен для поиска по площадкам и облачного ИИ.')
    stop_worker=threading.Event()
    def worker():
        while not stop_worker.is_set():
            try:
                # The queue worker spends the same daily ledger as the scheduler. When it is
                # empty, claiming a paid stage would only defer it job by job (QA D2): the
                # queue stays as it is until the next budget window.
                if store.model_calls_today() >= daily_model_limit():
                    stop_worker.wait(number('RADAR_DEFERRED_WAIT_SECONDS', 300, 30, 3600))
                    continue
                outcome=process_one(store)
                if outcome is None:
                    stop_worker.wait(2.5)
            except Exception:
                if os.getenv('RADAR_VERBOSE') == '1':
                    import traceback
                    traceback.print_exc()
                stop_worker.wait(3)
    runtime.start()
    workers = [threading.Thread(target=worker,daemon=True,name='radar-jobs') for _ in range(number('RADAR_JOB_WORKERS',1,1,4))]
    for thread in workers:
        thread.start()
    if server and not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        if server:
            server.serve_forever()
        else:
            stop_worker.wait()
    except KeyboardInterrupt:
        print('\nОстановка.')
    finally:
        stop_worker.set()
        runtime.stop.set()
        if server:
            server.server_close()


if __name__ == '__main__':
    main()
