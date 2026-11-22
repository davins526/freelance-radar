"""Проекты Kwork: публичная лента ``/projects`` с полным JSON внутри HTML.

Kwork отдаёт страницу проектов серверным HTML, а данные лежат в ``window.stateData``
(``wantsListData.wants``): заголовок, полный текст, желаемый и допустимый бюджет,
дата создания и дедлайн приёма предложений, ``kwork_count`` — число предложений
исполнителей (конкуренция), статистика заказчика. Авторизация не нужна и не
используется.

Объём по 1С небольшой: запрос «1С» отдаёт 5–6 проектов, из них профильных единицы.
Ценность источника — в данных о конкуренции и дедлайне, а не в количестве.

Частота: пауза ``RADAR_KWORK_MIN_INTERVAL`` (по умолчанию 2 с), не больше
``RADAR_KWORK_PAGES`` страниц на запрос (по умолчанию и максимум 2), не больше трёх
поисковых запросов за прогон.
"""
from __future__ import annotations

import json
import os
import re
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .core import normalize_vacancy, plain_text
from .transport import NETWORK_ERRORS, network_message, read_response

SITE = 'https://kwork.ru'
PROJECTS = 'https://kwork.ru/projects'
MAX_PAGES = 2
MAX_QUERIES = 3
DEFAULT_INTERVAL = 2.0
DEFAULT_KEYWORDS = '1С,1С:Предприятие'
STATE = re.compile(r'window\.stateData\s*=\s*')
# Kwork ищет по описанию, поэтому в выдачу по «1С» попадают услуги «найди мне клиентов»:
# человек упоминает 1С в рассказе о своём бизнесе, а задача — продажи, не разработка.
# Это «ищу исполнителя» без 1С-задачи, а не заказ.
_SALES_GIG = re.compile(r'поиск\w*\s+(?:новых\s+)?(?:b2b[-\s]*)?клиент|'
                        r'привлечен\w*\s+клиент|лидогенерац|набор\w*\s+(?:новых\s+)?клиент|'
                        r'менеджер\w*\s+по\s+продаж|продаж\w*\s+(?:ит[-\s]*услуг|услуг)', re.I)
USER_AGENT = 'OneCLeadRadar/0.4 (public project feed; one request per 2 seconds)'


class KworkError(Exception):
    """Raised instead of an empty list when the page cannot be understood."""


def project_url(project_id):
    return f'{SITE}/projects/{project_id}'


def interval():
    try:
        value = float(os.getenv('RADAR_KWORK_MIN_INTERVAL', '') or DEFAULT_INTERVAL)
    except ValueError:
        value = DEFAULT_INTERVAL
    return max(1.5, min(10.0, value))


def pages():
    try:
        value = int(os.getenv('RADAR_KWORK_PAGES', '') or 1)
    except ValueError:
        value = 1
    return max(1, min(MAX_PAGES, value))


def keywords():
    raw = os.getenv('RADAR_KWORK_KEYWORDS', '') or DEFAULT_KEYWORDS
    values = [item.strip() for item in raw.split(',') if item.strip()]
    return values[:MAX_QUERIES] or ['1С']


def _money(low, high):
    try:
        desired = float(low)
    except (TypeError, ValueError, OverflowError):
        return None
    try:
        allowed = float(high)
    except (TypeError, ValueError, OverflowError):
        allowed = desired
    if not 0 < desired < 1_000_000_000:
        return None
    if not 0 < allowed < 1_000_000_000 or allowed < desired:
        allowed = desired
    return {'from': desired, 'to': allowed, 'currency': 'RUB'}


def _iso(value):
    raw = str(value or '').strip()
    if not raw:
        return ''
    if 'T' not in raw:
        raw = raw.replace(' ', 'T')
    if len(raw) == 19:
        raw += '+03:00'
    return raw


def state_of(html):
    """``window.stateData`` из HTML страницы проектов или понятная ошибка."""
    found = STATE.search(html or '')
    if not found:
        raise KworkError('Kwork: на странице проектов нет данных о заказах — площадка изменила '
                         'вёрстку или требует авторизацию. Обход не выполняется.')
    try:
        state, _ = json.JSONDecoder().raw_decode(html[found.end():])
    except ValueError as error:
        raise KworkError('Kwork: блок данных о заказах повреждён — площадка изменила формат.') from error
    if not isinstance(state, dict):
        raise KworkError('Kwork: блок данных о заказах в неожиданном формате.')
    return state


def _wants(state):
    block = state.get('wantsListData')
    if not isinstance(block, dict) or not isinstance(block.get('wants'), list):
        raise KworkError('Kwork: в данных страницы нет списка проектов — изменился формат ответа.')
    return block


def parse_projects(html, match, *, language='ru'):
    """Разобрать одну страницу проектов Kwork в лиды радара."""
    block = _wants(state_of(html))
    leads = []
    for want in block['wants']:
        if not isinstance(want, dict):
            continue
        project_id = want.get('id')
        name = want.get('name')
        if not isinstance(project_id, int) or project_id <= 0:
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        if want.get('isWantActive') is False or want.get('isWantArchive') or want.get('alreadyWork'):
            continue
        if language and str(want.get('lang') or '').lower() not in ('', language):
            continue
        description = plain_text(want.get('description') or '')
        if _SALES_GIG.search(name):
            continue
        if not match(f'{name} {description}'):
            continue
        lead = normalize_vacancy({
            'id': project_id,
            'name': name,
            'description': description,
            'alternate_url': project_url(project_id),
            'published_at': _iso(want.get('date_create') or want.get('date_active')),
            'deadline': _iso(want.get('date_expire')),
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
            'salary': _money(want.get('priceLimit'), want.get('possiblePriceLimit')),
        }, source='kwork')
        offers = want.get('kwork_count')
        if isinstance(offers, int) and offers >= 0:
            # Число предложений нужно метке «успеть сейчас» и оценке конкуренции:
            # строка причины остаётся для человека, колонка — для расчёта.
            lead['competition'] = offers
            lead['reasons'] = lead['reasons'] + [f'Конкуренция: {offers} предложений']
        hired = ((want.get('user') or {}).get('data') or {}).get('wants_hired_percent')
        if isinstance(hired, str) and hired.isdigit():
            lead['reasons'] = lead['reasons'] + [f'Заказчик нанимает: {hired}%']
        leads.append(lead)
    return leads


def last_page(html):
    block = _wants(state_of(html))
    value = (block.get('pagination') or {}).get('last_page')
    return value if isinstance(value, int) and value > 0 else 1


def _fetch(url, opener):
    request = Request(url, headers={'Accept': 'text/html', 'User-Agent': USER_AGENT,
                                    'Accept-Language': 'ru-RU,ru;q=0.9'})
    try:
        raw = read_response(request, opener, 4_000_000, (12, 25))
    except HTTPError as error:
        error.close()
        if error.code in (401, 403, 429):
            raise KworkError(f'Kwork: HTTP {error.code} — площадка ограничила доступ. '
                             'Запросы остановлены, обход не выполняется.') from error
        raise KworkError(f'Kwork: HTTP {error.code}.') from error
    except NETWORK_ERRORS as error:
        raise KworkError(f'Kwork: страница проектов недоступна, {network_message(error)}.') from error
    if len(raw) > 4_000_000:
        raise KworkError('Kwork: страница проектов слишком большая.')
    return raw.decode('utf-8', errors='replace')


def collect_kwork(match, *, opener=urlopen, pause=time.sleep, limit_pages=None, queries=None):
    """Собрать проекты по 1С: несколько запросов, не больше двух страниц на запрос."""
    total_pages = pages() if limit_pages is None else max(1, min(MAX_PAGES, limit_pages))
    leads = []
    seen = set()
    first = True
    for keyword in (queries or keywords()):
        for page in range(1, total_pages + 1):
            if not first:
                pause(interval())
            first = False
            url = f'{PROJECTS}?{quote("keyword")}={quote(keyword)}&page={page}'
            html = _fetch(url, opener)
            for lead in parse_projects(html, match):
                if lead['external_id'] in seen:
                    continue
                seen.add(lead['external_id'])
                leads.append(lead)
            if page >= last_page(html):
                break
    return leads
