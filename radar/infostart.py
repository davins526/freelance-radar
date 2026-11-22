"""Биржа заказов «Инфостарт»: публичный REST-эндпоинт вместо HTML-страницы.

``https://infostart.ru/project/`` — SPA (Vue, hash-маршруты): заказов в HTML нет, но
интерфейс загружает их из ``/rest/v1/freelance/orders`` без авторизации и без cookies.
Ответ — обычный JSON: заголовок, описание, бюджет (``0`` означает «по договоренности»),
платформа и конфигурации 1С из классификатора площадки, число предложений исполнителей,
число просмотров, статус и дата публикации. Ссылка на заказ — hash-маршрут
``/project/#/orders/<id>``.

Частота: не чаще одного запроса в ``RADAR_INFOSTART_MIN_INTERVAL`` секунд (по умолчанию
2 с) и не больше ``RADAR_INFOSTART_PAGES`` страниц за прогон (по умолчанию и максимум 2).
403/429 не обходятся: коллектор останавливается с понятной ошибкой, а вызывающий код
показывает её оператору.

Срока выполнения площадка в списке не публикует — есть только дата публикации; поле
``deadline`` остаётся пустым, а не заполняется догадкой.
"""
from __future__ import annotations

import json
import os
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .core import normalize_vacancy, plain_text
from .transport import NETWORK_ERRORS, network_message, read_response

API = 'https://infostart.ru/rest/v1/freelance/orders'
SITE = 'https://infostart.ru'
ACTIVE_STATUS = 'Y'
MAX_PAGES = 2
DEFAULT_INTERVAL = 2.0
USER_AGENT = 'OneCLeadRadar/0.4 (public order board; one request per 2 seconds)'


class InfostartError(Exception):
    """Raised instead of returning an empty list: a broken page must not look like «нет заказов»."""


def order_url(order_id):
    return f'{SITE}/project/#/orders/{order_id}'


def interval():
    try:
        value = float(os.getenv('RADAR_INFOSTART_MIN_INTERVAL', '') or DEFAULT_INTERVAL)
    except ValueError:
        value = DEFAULT_INTERVAL
    return max(1.5, min(10.0, value))


def pages():
    try:
        value = int(os.getenv('RADAR_INFOSTART_PAGES', '') or MAX_PAGES)
    except ValueError:
        value = MAX_PAGES
    return max(1, min(MAX_PAGES, value))


def _money(value):
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if 0 < amount < 1_000_000_000:
        return {'from': amount, 'to': amount, 'currency': 'RUB'}
    return None


def _titles(rows):
    names = []
    for item in rows or []:
        if isinstance(item, dict) and isinstance(item.get('title'), str) and item['title'].strip():
            names.append(item['title'].strip())
    return names


def _iso(value):
    """``2026-11-20T16:07:42+03:00`` as is; a naive stamp is treated as Moscow time."""
    raw = str(value or '').strip()
    if not raw:
        return ''
    if 'T' not in raw:
        raw = raw.replace(' ', 'T')
    if len(raw) == 19:
        raw += '+03:00'
    return raw


def parse_orders(payload, match):
    """Разобрать одну страницу ответа ``/rest/v1/freelance/orders`` в лиды радара.

    ``match`` — текстовый фильтр оператора. К тексту заказа добавляются названия
    платформы и конфигураций из классификатора площадки: «Перенос из УПП 3.1 в ЗУП 3.1»
    не содержит строки «1С», но платформа сама пометила заказ как 1С:ЗУП.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
        raise InfostartError('Инфостарт: в ответе нет списка заказов — площадка изменила формат '
                             'или требует авторизацию.')
    leads = []
    for row in payload['data']:
        if not isinstance(row, dict):
            continue
        order_id = row.get('id')
        title = row.get('title')
        if not isinstance(order_id, int) or order_id <= 0:
            continue
        if not isinstance(title, str) or not title.strip():
            continue
        status = ((row.get('status') or {}).get('data') or {}).get('code')
        if status and status != ACTIVE_STATUS:
            continue
        # Заказ с найденным исполнителем и приватный заказ не являются предложением работы.
        if row.get('is_executor_found') or row.get('is_private'):
            continue
        description = plain_text(row.get('description') or '')
        configs = _titles(row.get('configurations'))
        platforms = _titles(row.get('platforms'))
        if not match(' '.join([title, description] + configs + platforms)):
            continue
        lead = normalize_vacancy({
            'id': order_id,
            'name': title,
            'description': description,
            'alternate_url': order_url(order_id),
            'published_at': _iso(row.get('published_at') or row.get('created_at')),
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
            'salary': _money(row.get('budget')),
        }, source='infostart')
        if configs:
            # Классификатор площадки точнее текстового разбора: он виден в карточке.
            lead['config_names'] = configs
        responses = row.get('number_responses')
        if isinstance(responses, int) and responses > 0:
            lead['competition'] = responses
            lead['reasons'] = lead['reasons'] + [f'Конкуренция: {responses} предложений']
        if row.get('budget') in (0, None, '0'):
            lead['reasons'] = lead['reasons'] + ['Бюджет: по договорённости']
        raw_description = str(row.get('description') or '').strip()
        lead['description_excerpt'] = raw_description.endswith(('...', '…'))
        leads.append(lead)
    return leads


def _page(page, opener):
    url = f'{API}?{urlencode({"query": "", "date_from": "", "date_to": "",
                             "limit": 50, "page": page, "sort": 'new|desc'})}'
    request = Request(url, headers={'Accept': 'application/json', 'User-Agent': USER_AGENT})
    try:
        raw = read_response(request, opener, 4_000_000, (12, 25))
    except HTTPError as error:
        error.close()
        if error.code in (401, 403, 429):
            raise InfostartError(
                f'Инфостарт: HTTP {error.code} — площадка ограничила доступ. '
                'Запросы остановлены, обход не выполняется.') from error
        raise InfostartError(f'Инфостарт: HTTP {error.code}.') from error
    except NETWORK_ERRORS as error:
        raise InfostartError(f'Инфостарт: API недоступен, {network_message(error)}.') from error
    if len(raw) > 4_000_000:
        raise InfostartError('Инфостарт: ответ API слишком большой.')
    try:
        return json.loads(raw)
    except ValueError as error:
        raise InfostartError('Инфостарт: ответ API не является JSON — изменился формат.') from error


def collect_infostart(match, *, opener=urlopen, pause=time.sleep, limit_pages=None):
    """Собрать заказы с биржи: не более двух страниц, пауза между запросами."""
    total_pages = pages() if limit_pages is None else max(1, min(MAX_PAGES, limit_pages))
    seen = set()
    leads = []
    for page in range(1, total_pages + 1):
        if page > 1:
            pause(interval())
        payload = _page(page, opener)
        for lead in parse_orders(payload, match):
            if lead['external_id'] in seen:
                continue
            seen.add(lead['external_id'])
            leads.append(lead)
        meta = payload.get('meta') or {}
        last_page = meta.get('last_page')
        if not isinstance(last_page, int) or page >= last_page:
            break
    return leads
