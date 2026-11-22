"""Search public listings through the platforms' RSS feeds and documented APIs."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from itertools import islice
import json
import math
import os
import re
import time
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, urlopen

from . import fl
from .core import normalize_vacancy, plain_text
from .habr import HabrError, collect_habr_career
from .hh import HHClient, HHError, collect_rss
from .infostart import InfostartError, collect_infostart
from .kwork import KworkError, collect_kwork
from .rss import RSSError
from .telegram import TelegramError, collect_telegram
from .transport import NETWORK_ERRORS, network_message, read_response, retry_after
from .marketplaces import collect_freelance_ru, collect_weblancer
from .search import DEFAULT_FL_FILTERS, PROJECT_FORMAT, SMALL_PROJECT, build_query, matches_budget, split_terms, text_matcher
from .settings import flag
from .intake import describe as describe_intake

LABELS = {'fl': 'FL.ru', '1clancer': '1CLancer', 'freelancehunt': 'Freelancehunt',
          'hh': 'HeadHunter', 'superjob': 'SuperJob', 'weblancer': 'Weblancer',
          'yellowhub': 'YellowHub', 'openradar': 'OpenRadar', 'freelance_ru': 'Freelance.ru',
          'infostart': 'Инфостарт', 'kwork': 'Kwork', 'habr_career': 'Хабр Карьера',
          'telegram': 'Telegram'}
# Sources where 1C orders actually come from: they are selected by default and their intake
# quota is not the general search limit (see :func:`scan_quota`).
PROFILE_SOURCES = ('openradar', '1clancer', 'fl', 'weblancer', 'infostart')
# Measured 2026-11-22 on a copy of the production database (222 leads): hh 0 of 38 with
# «1С» in the text, freelancehunt 0 of 50, freelance_ru 0 of 25. They stay available but
# are not collected unless the operator ticks them on purpose.
DEFAULT_OFF = {
    'freelancehunt': 'Замер 22.11.2026: 50 заказов, ни одного про 1С (Украина/ЕС, дизайн, '
                     'WordPress). По умолчанию выключен, чтобы не засорять базу.',
    'freelance_ru': 'Замер 22.11.2026: 25 заданий, ни одного про 1С; параметр поиска q '
                    'площадка игнорирует. По умолчанию выключен.',
    'habr_career': 'Это вакансии, а не заказы: бюджета задачи нет, исполнителя-заказчика нет. '
                   'Ворота «Штатная вакансия» уведут их из ленты в аудит, поэтому источник '
                   'выключен по умолчанию и включается вручную.',
}
MANUAL_DOMAINS = {
    'infostart.ru': 'infostart', 'kwork.ru': 'kwork', 'freelance.ru': 'freelance_ru',
    'contractis.ru': 'contractis', 'flaks.pro': 'flaks', 'career.habr.com': 'habr_career',
    't.me': 'telegram', 'telegram.me': 'telegram',
    'weblancer.net': 'weblancer', 'yellowhub.ru': 'yellowhub', 'openradar.fun': 'openradar',
    'fl.ru': 'fl', '1clancer.ru': '1clancer', 'freelancehunt.com': 'freelancehunt',
    'hh.ru': 'hh', 'superjob.ru': 'superjob',
}
# Sources whose publications can also arrive through an aggregator under another id:
# openradar already stores 11 Kwork projects, so a canonical-link match must mean «этот
# заказ уже есть», а не «новый лид». Manual entries are mirrored for the same reason.
# Telegram-каналы — индекс ссылок: пост со ссылкой на уже собранный заказ становится
# алиасом этого заказа, а не второй строкой в ленте.
URL_MIRROR_SOURCES = ('openradar', 'infostart', 'kwork', 'telegram')
HUNT_URL = 'https://api.freelancehunt.com/v2/projects'
SUPERJOB_URL = 'https://api.superjob.ru/2.0/vacancies/'
SUPERJOB_TYPES = {7: ('PROJECT', 'Временная работа / фриланс'), 13: ('PART', 'Частичная занятость')}


class SourceError(Exception):
    pass


@dataclass(frozen=True)
class SearchOptions:
    required: str
    any_words: str
    excludes: str
    match: Callable[[str], bool]
    limit: int
    minimum: int
    maximum: int
    currency: str
    small_only: bool
    scoped_match: Callable[[str], bool] = lambda _: False
    excluded_match: Callable[[str], bool] | None = None


def hh_api_configured():
    agent = os.getenv('HH_USER_AGENT', '').strip()
    hh_auth = os.getenv('HH_ACCESS_TOKEN', '').strip() or all(
        os.getenv(key, '').strip() for key in ('HH_CLIENT_ID', 'HH_CLIENT_SECRET'))
    return bool(hh_auth and agent and 'example.com' not in agent and 'your-email' not in agent)


def source_status():
    missing = {}
    if not os.getenv('SUPERJOB_APP_KEY', '').strip():
        missing['superjob'] = 'Укажите ключ приложения SUPERJOB_APP_KEY в .env.'
    if not os.getenv('YELLOWHUB_API_KEY', '').strip():
        missing['yellowhub'] = 'Запросите ключ с доступом read в поддержке YellowHub и укажите YELLOWHUB_API_KEY в .env.'
    api = hh_api_configured()
    notes = dict(DEFAULT_OFF)
    notes.update({
        'openradar': 'Агрегатор разовых заказов: ~50 по запросу «1С» за неделю, это основной поток.',
        'weblancer': 'Открытые заказы раздела «1С-программирование» (20 карточек, из них 2 открыты).',
        '1clancer': 'Профильная биржа 1С: RSS отдаёт 2 последних заказа.',
        'fl': 'Лента программирования FL.ru: заказы ищутся по тексту, раздел 1С — ~11 из 60.',
        'infostart': ('Биржа заказов 1С: публичный REST /rest/v1/freelance/orders, без авторизации. '
                      'Замер 22.11.2026: 86 открытых заказов, бюджет указан у 12 из 50, '
                      'не больше 2 страниц за прогон с паузой 2 с.'),
        'kwork': ('Публичная лента проектов Kwork: по запросу «1С» 5–6 проектов, профильных единицы. '
                  'Даёт вилку бюджета, число предложений и дедлайн — данные, которых нет у openradar.'),
        'telegram': ('Публичные каналы 1С-заказов через превью t.me/s/<канал>, без авторизации и Bot API. '
                     'Хранится индекс ссылок: пост, дата, первоисточник и фрагмент до 500 символов, '
                     'полный текст не сохраняется. Не больше 20 постов на канал и 2 страниц за прогон '
                     'с паузой 1.5 с; в облачную обработку не уходит; канал отключается по требованию '
                     'владельца.'),
        'hh': ('Поиск через официальный API HH: запрос и формат (проект/частичная) фильтруются '
               'на стороне площадки.') if api else
              ('Публичная RSS-лента HH: текстовый запрос работает, фильтр формата — нет. '
               'Замер 22.11.2026: в выдаче курьеры, официанты и штатные вакансии, 0 заказов 1С '
               'из 38. По умолчанию выключен: включите API HH (HH_ACCESS_TOKEN) или выбирайте вручную.'),
    })
    items = []
    for source, name in LABELS.items():
        ready = source not in missing
        off = source in DEFAULT_OFF or (source == 'hh' and not api)
        items.append({'id': source, 'name': name, 'ready': ready,
                      'default_selected': ready and not off,
                      'profile': source in PROFILE_SOURCES,
                      'setup': missing.get(source, ''), 'note': notes.get(source, '')})
    return items


def scan_quota(source, limit):
    """How many *new* leads one source may queue in a single scan run.

    ``limit`` is the search window the operator asked for (1..30) and stays the ceiling for
    general boards. A profile source returns more orders than that in one window — openradar
    delivered 52 — and the old shared quota pushed 19 of them into ``scan_quota``, i.e. the
    quota cut the best source. Profile sources therefore use ``RADAR_SCAN_QUOTA`` (default
    60); everything else keeps the operator's limit.
    """
    from .settings import number
    if source in PROFILE_SOURCES:
        return max(int(limit), number('RADAR_SCAN_QUOTA', 60, 1, 200))
    return int(limit)


def read_json(source, url, params, *, headers=None, credentials=None, response_type=dict,
              timeouts=None, attempts=2):
    name = LABELS[source]
    request = Request(f'{url}?{urlencode(params)}', headers={
        'Accept': 'application/json', 'User-Agent': 'OneCLeadRadar/0.4', **(headers or {})})
    for key, value in (credentials or {}).items():
        request.add_unredirected_header(key, value)
    for attempt in range(1, max(1, attempts) + 1):
        try:
            raw = read_response(request, urlopen, 2_000_000, timeouts or (8, 12))
            if len(raw) > 2_000_000:
                raise ValueError('Oversized API response')
            data = json.loads(raw)
            if not isinstance(data, response_type):
                raise ValueError('Unexpected API structure')
            return data
        except HTTPError as error:
            error.close()
            hint = {401: 'Проверьте доступ к API.', 403: 'Проверьте права приложения.',
                    429: 'Повторите поиск позже.'}.get(error.code, '')
            if error.code == 401 and source == 'freelancehunt':
                hint = 'Проверьте FREELANCEHUNT_API_TOKEN в .env.'
            raise SourceError(f'{name}: HTTP {error.code}. {hint}'.strip()) from error
        except NETWORK_ERRORS as error:
            if attempt < attempts:
                time.sleep(2 * attempt)
                continue
            raise SourceError(f'{name}: API недоступен, {network_message(error)}.') from error
        except ValueError as error:
            raise SourceError(f'{name}: ответ API в неожиданном формате.') from error


def public_link(value, domain=None):
    if not isinstance(value, str):
        return ''
    try:
        parsed = urlsplit(value or '')
    except ValueError:
        return ''
    if (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.username is None
            and (not domain or parsed.hostname == domain or parsed.hostname.endswith('.' + domain))):
        return parsed._replace(scheme='https', fragment='').geturl() if domain else parsed.geturl()
    return ''


def manual_source(link):
    valid = public_link(link)
    return MANUAL_DOMAINS.get((urlsplit(valid).hostname or '').removeprefix('www.'), 'manual')


def canonical_link(link):
    valid = public_link(link)
    if not valid:
        return ''
    parts = urlsplit(valid)
    host = parts.netloc.lower()
    if host.removeprefix('www.') in MANUAL_DOMAINS:
        host = host.removeprefix('www.')
    path = parts.path.rstrip('/') or '/'
    if host == '1clancer.ru':
        path = path.replace('/offer/taskId=', '/task/', 1)
    if host == 'infostart.ru' and parts.fragment.startswith('/orders/'):
        # Заказ на бирже Инфостарта — hash-маршрут SPA: без фрагмента все заказы дают
        # один и тот же канонический ключ «/project/» и дедупликация ломается.
        path = '/project' + parts.fragment.rstrip('/')
    if host in ('t.me', 'telegram.me'):
        host = 't.me'
        path = '/' + path.removeprefix('/s/').lstrip('/').lower()
    params = sorted((key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                    if not key.lower().startswith(('utm_', 'hhtm')) and key.lower() not in ('gclid', 'fbclid'))
    return parts._replace(scheme='https', netloc=host, path=path, query=urlencode(params), fragment='').geturl()


def manual_reference(link):
    return 'manual-' + sha256(canonical_link(link).encode('utf-8')).hexdigest()


def telegram_lead(lead):
    return lead.get('source') == 'telegram' or manual_source(lead.get('url') or '') == 'telegram'


def page_rows(data, field, source):
    rows = data.get(field)
    if not isinstance(rows, list):
        raise SourceError(f'{LABELS[source]}: в ответе API нет списка объявлений.')
    return (row for row in rows if isinstance(row, dict))


def fixed_budget(value, currency):
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if 0 < amount < 1_000_000_000 and math.isfinite(amount) and isinstance(currency, str):
        return {'from': amount, 'to': amount, 'currency': currency.upper()}
    return None


def collect_yellowhub(options):
    key = os.getenv('YELLOWHUB_API_KEY', '').strip()
    if not key:
        raise SourceError('YellowHub: укажите YELLOWHUB_API_KEY в .env.')
    seen = set()
    for offset in (0, 100, 200):
        data = read_json('yellowhub', 'https://yellowhub.ru/api/v1/tasks', {'limit': 100, 'offset': offset},
                         credentials={'Authorization': f'Bearer {key}'})
        for row in page_rows(data, 'results', 'yellowhub'):
            code = str(row.get('code') or '')
            title = row.get('title')
            description = row.get('description') or ''
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', code) or not isinstance(title, str) or not title.strip():
                continue
            if not options.match(f"1С {title} {plain_text(description)} {row.get('config_type') or ''}"):
                continue
            if code in seen:
                continue
            seen.add(code)
            yield normalize_vacancy({
                'id': code, 'name': title, 'description': description,
                'alternate_url': f'https://yellowhub.ru/orders/{code}/',
                'published_at': row.get('published_at') or row.get('created_at'),
                'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
                'salary': fixed_budget(row.get('price'), 'RUB'), 'deadline': row.get('deadline'),
            }, source='yellowhub')
        total = data.get('total')
        if len(data['results']) < 100 or (isinstance(total, int) and offset + 100 >= total):
            break


def collect_openradar(options):
    rows = read_json('openradar', 'https://openradar.fun/api/leads',
                     {'q': split_terms(options.required)[0], 'type': 'gig', 'limit': 100},
                     response_type=list, timeouts=(12, 25))
    leads = {}
    for row in rows:
        if not isinstance(row, dict) or row.get('type') != 'gig' or not row.get('id') or row.get('votes_closed'):
            continue
        title = row.get('title')
        description = row.get('text') or ''
        if not isinstance(title, str) or not title.strip() or not options.match(f'{title} {plain_text(description)}'):
            continue
        links = [public_link(row.get(field)) for field in ('canonicalUrl', 'url')]
        ref = row.get('sourceRef') or {}
        if isinstance(ref, dict) and ref.get('platform') in ('telegram', 'tg'):
            link = next((value for value in links if value and manual_source(value) == 'telegram'), '')
        else:
            link = next((value for value in links if value), '')
        if not link:
            continue
        leads.setdefault(str(row['id']), normalize_vacancy({
            'id': row['id'], 'name': title, 'description': description, 'alternate_url': link,
            'published_at': row.get('publishedAt') or row.get('createdAt'),
            'employer': {'name': row.get('author') or ''},
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
            'salary': fixed_budget(row.get('budget'), row.get('currency'))
            if row.get('paymentPeriod') in (None, 'fixed') else None,
        }, source='openradar'))
    return list(leads.values())


def collect_hunt(match):
    token = os.getenv('FREELANCEHUNT_API_TOKEN', '').strip()
    credentials = {'Authorization': f'Bearer {token}'} if token else None
    seen = set()
    for page in range(1, 6):
        data = read_json('freelancehunt', HUNT_URL, {'page[number]': page},
                         headers={'Accept-Language': 'ru'}, credentials=credentials)
        for row in page_rows(data, 'data', 'freelancehunt'):
            props = row.get('attributes') or {}
            if not row.get('id') or not props.get('name') or str((props.get('status') or {}).get('id')) != '11':
                continue
            title = props['name']
            description = props.get('description') or plain_text(props.get('description_html'))
            if not match(f'{title} {description}'):
                continue
            budget = props.get('budget') or {}
            amount = budget.get('amount')
            employer = props.get('employer') or {}
            link = public_link(((row.get('links') or {}).get('self') or {}).get('web'), 'freelancehunt.com')
            if str(row['id']) in seen:
                continue
            seen.add(str(row['id']))
            yield normalize_vacancy({
                'id': row['id'], 'name': title, 'description': description, 'alternate_url': link,
                'published_at': props.get('published_at'),
                'employer': {'id': employer.get('id'), 'name': employer.get('login') or ''},
                'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
                'salary': {'from': amount, 'to': amount, 'currency': budget.get('currency')},
            }, source='freelancehunt')
        if not (data.get('links') or {}).get('next'):
            break


def collect_superjob(required, match):
    key = os.getenv('SUPERJOB_APP_KEY', '').strip()
    if not key:
        raise SourceError('SuperJob: укажите SUPERJOB_APP_KEY в .env.')
    seen = set()
    for work_type in SUPERJOB_TYPES:
        data = read_json('superjob', SUPERJOB_URL, {'keyword': split_terms(required)[0], 'type_of_work': work_type,
                         'count': 40, 'order_field': 'date', 'order_direction': 'desc'},
                         credentials={'X-Api-App-Id': key})
        for row in page_rows(data, 'objects', 'superjob'):
            employment = SUPERJOB_TYPES.get((row.get('type_of_work') or {}).get('id'))
            title = row.get('profession')
            if not employment or not row.get('id') or not title or row.get('is_archive'):
                continue
            description = ' '.join(row.get(field) or '' for field in ('work', 'candidat', 'compensation'))
            if not match(f'{title} {plain_text(description)}'):
                continue
            stamp = row.get('date_published')
            client = row.get('client') or {}
            if str(row['id']) in seen:
                continue
            seen.add(str(row['id']))
            yield normalize_vacancy({
                'id': row['id'], 'name': title, 'description': description,
                'alternate_url': public_link(row.get('link'), 'superjob.ru'),
                'published_at': datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else '',
                'employer': {'id': row.get('id_client') or client.get('id'),
                             'name': row.get('firm_name') or client.get('title') or ''},
                'employment_form': dict(zip(('id', 'name'), employment)),
                'salary': {'from': row.get('payment_from') or None, 'to': row.get('payment_to') or None,
                           'currency': row.get('currency')},
            }, source='superjob')


def search_inputs(data):
    filters = data.get('filters', {})
    if not isinstance(filters, dict):
        raise ValueError('filters должен быть объектом')
    required = filters.get('required', DEFAULT_FL_FILTERS['required'])
    any_words = filters.get('any', '')
    excludes = filters.get('exclude', DEFAULT_FL_FILTERS['exclude'])
    if any(not isinstance(value, str) or len(value) > 500 for value in (required, any_words, excludes)):
        raise ValueError('Введите до 500 символов в каждом поле поиска')
    scoped_match = text_matcher(required, any_words, '')
    excluded = [text_matcher(term, '', '') for term in split_terms(excludes)]
    match = (lambda _: True) if flag('RADAR_MVP_ENABLED') else text_matcher(required, any_words, excludes)
    limit = int(data.get('limit', 30))
    minimum = int(filters.get('min_budget') or 0)
    maximum = int(filters.get('max_budget') or 0)
    currency = str(filters.get('currency', 'RUB')).upper()
    if not 1 <= limit <= 30 or not all(0 <= n <= 999_999_999 for n in (minimum, maximum)):
        raise ValueError('Укажите лимит от 1 до 30 и бюджет от 0 до 999 999 999')
    if minimum and maximum and minimum > maximum:
        raise ValueError('Верхняя граница бюджета должна быть не меньше нижней')
    if not re.fullmatch(r'[A-Z]{3}', currency):
        raise ValueError('Укажите трёхбуквенный код валюты')
    return SearchOptions(required, any_words, excludes, match, limit, minimum, maximum, currency,
                         filters.get('small_only') is True, scoped_match,
                         (lambda text: any(check(text) for check in excluded)) if excluded else None)


def collect_hh(queries, limit, *, project_only=False, client_factory=None):
    return list(iter_hh(queries, limit, project_only=project_only, client_factory=client_factory))


def iter_hh(queries, limit, *, project_only=False, client_factory=None):
    if not client_factory and not hh_api_configured():
        yield from collect_rss(queries, limit_per_query=limit, max_details=30, project_only=project_only,
                               search_fields=('name', 'description') if flag('RADAR_MVP_ENABLED') else ('name',))
        return
    client = client_factory() if client_factory else HHClient.from_environment()
    options = {'limit_per_query': limit, 'max_details': 30}
    if project_only:
        options['project_only'] = True
    read = getattr(client, 'iter_details', client.collect)
    for raw in read(queries, **options):
        yield normalize_vacancy(raw)


def collect(source, options: SearchOptions, client_factory=None):
    if source == 'hh':
        query = build_query(options.required, options.any_words, '' if flag('RADAR_MVP_ENABLED') else options.excludes)
        leads = iter_hh([query], 30, project_only=not flag('RADAR_MVP_ENABLED'), client_factory=client_factory)
    elif source == 'superjob':
        leads = collect_superjob(options.required, options.match)
    elif source == 'freelancehunt':
        leads = collect_hunt(options.match)
    elif source == '1clancer':
        leads = fl.collect_1clancer(options.match, 100)
    elif source == 'fl':
        leads = fl.collect(options.match, 100)
    elif source == 'weblancer':
        leads = collect_weblancer(options.match)
    elif source == 'freelance_ru':
        leads = collect_freelance_ru(split_terms(options.required)[0], options.match)
    elif source == 'yellowhub':
        leads = collect_yellowhub(options)
    elif source == 'openradar':
        leads = collect_openradar(options)
    elif source == 'infostart':
        leads = collect_infostart(options.match)
    elif source == 'kwork':
        leads = collect_kwork(options.match)
    elif source == 'habr_career':
        leads = collect_habr_career(options.match, split_terms(options.required)[0])
    elif source == 'telegram':
        # Коллектор сам держит лимит постов на канал и общий потолок 40 за прогон;
        # окно поиска оператора (limit ≤ 30) к нему не применяется.
        return ({**lead, 'intake': describe_intake(lead, options)}
                for lead in collect_telegram(options.match))
    else:
        raise ValueError('Неизвестная площадка')
    if flag('RADAR_MVP_ENABLED'):
        # Keep the adapter's bounded window. Quota applies to new jobs, not retained rows.
        return ({**lead, 'intake': describe_intake(lead, options)} for lead in leads)
    return islice((lead for lead in leads if lead['project_type'] == PROJECT_FORMAT
            and (not options.small_only or lead['complexity'] == SMALL_PROJECT)
            and (source in ('hh', 'superjob') or matches_budget(lead, options.minimum, options.maximum, options.currency))), options.limit)


def collect_selected(selected, inputs, client_factory=None, consume=None):
    """Yield each collector's result immediately, in completion order."""
    def run(source):
        try:
            leads = collect(source, inputs, client_factory)
            return source, (consume(source, leads) if consume else list(leads)), '', None
        except (SourceError, HHError, RSSError, ValueError, InfostartError, KworkError, HabrError,
                TelegramError) as error:
            cause = error.__cause__
            delay = None
            if isinstance(cause, HTTPError):
                delay = retry_after((cause.headers or {}).get('Retry-After'))
                if cause.code == 429 and delay is None:
                    delay = 300
            if delay is None and isinstance(cause, NETWORK_ERRORS) and not isinstance(cause, HTTPError):
                delay = 60
            return source, None, str(error), delay
        except (TypeError, AttributeError, OverflowError):
            return source, None, f'{LABELS[source]}: ответ API в неожиданном формате.', None

    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        futures = [pool.submit(run, source) for source in selected]
        for future in as_completed(futures):
            yield future.result()
