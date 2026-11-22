"""Публичное превью Telegram-каналов как **индекс ссылок на первоисточники**.

Канал читается по адресу ``https://t.me/s/<name>``: серверный HTML без авторизации, без
cookies, без Bot API и без MTProto. В разметке есть ``data-post`` (канал + номер
сообщения), ``<time datetime>``, текст поста и ссылки внутри текста; следующая страница
открывается через ``?before=<id>``.

Правовая рамка (проверено 2026-11-21, ``docs/telegram-source-validation.md``): условия
Telegram о лицензировании контента запрещают скрапинг, индексацию и агрегацию контента
платформы, а также его использование для ИИ без согласия владельцев каналов. Поэтому
коллектор ведёт себя как каталог ссылок, а не как архив:

* хранится ссылка на пост, канал, номер сообщения, дата, заголовок, ссылка на
  первоисточник и **фрагмент не длиннее 500 символов** (``FRAGMENT``);
* полный текст поста и вложения не сохраняются;
* лиды этого источника не уходят в облачную обработку — ``radar.settings.cloud_allowed``
  возвращает ``False`` для ``telegram`` (см. :func:`radar.sources.telegram_lead`);
* частота вежливая: пауза ``RADAR_TELEGRAM_MIN_INTERVAL`` (по умолчанию 1.5 с, минимум
  1.5 с) между запросами, не больше двух страниц на канал и не больше 40 постов за прогон;
  исторического краула нет;
* канал отключается из ``RADAR_TELEGRAM_CHANNELS`` по требованию его владельца.

403/429 не обходятся: коллектор останавливается с понятной ошибкой, вызывающий код
показывает её оператору.
"""
from __future__ import annotations

import os
import re
import time
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .core import PROJECT_RE, normalize_vacancy
from .transport import NETWORK_ERRORS, network_message, read_response

PREVIEW = 'https://t.me/s/'
SITE = 'https://t.me'
MAX_PAGES = 2
MAX_LIMIT = 40
MAX_TOTAL = 40
DEFAULT_LIMIT = 20
DEFAULT_INTERVAL = 1.5
DEFAULT_CHANNELS = 'distantwork_ru,freelance_1c_updates'
MAX_CHANNELS = 10
FRAGMENT = 500
TITLE = 200
USER_AGENT = ('OneCLeadRadar/0.4 (public channel preview; index of source links; '
              'one request per 2 seconds)')
# Доски, на которые канал ссылается как на первоисточник заказа.
ORIGINS = {'fl.ru': 'fl', '1clancer.ru': '1clancer', 'infostart.ru': 'infostart',
           'kwork.ru': 'kwork', 'freelance.ru': 'freelance_ru'}
CHANNEL_RE = re.compile(r'[A-Za-z][A-Za-z0-9_]{3,31}')
BEFORE_RE = re.compile(r'data-before="(\d+)"')
SERVICE_RE = re.compile(r'^\s*(?:channel|канал)\b.{0,40}(?:changed|updated|изменён|изменен|'
                        r'переименован)', re.I)
_URL = re.compile(r'(?:https?://|www\.)\S+', re.I)
_BARE_DOMAIN = re.compile(r'\b(?:fl\.ru|1clancer\.ru|infostart\.ru|kwork\.ru|freelance\.ru)'
                          r'/\S*', re.I)
# Реклама и анонсы: явные маркеры, которых не бывает в описании задачи.
_AD = re.compile(r'#реклама|\bрекламн\w*\s+пост|\bпромокод\w*|\bподпиш\w*\s+на\s+канал|'
                 r'\bнаш\s+канал\b|\bперейти\s+в\s+канал\b|\bканал\s+партн[её]р\w*|'
                 r'\bрозыгрыш\w*|\bвебинар\w*|\bскидк\w*\s+\d+', re.I)
# «Ищу исполнителя» без самой задачи — это запрос контакта, а не заказ.
_NO_TASK = re.compile(r'\bищу\s+исполнител\w*', re.I)
_TASK_WORD = re.compile(r'задач|доработ|разработ|настро|внедр|интеграц|перенос|обмен|'
                        r'консультац|исправ|отч[её]т|печатн|обработ|сопровожд', re.I)
_FULLTIME = re.compile(r'полн\w+\s+(?:занятост|рабоч\w+\s+день)|полный\s+день|\bв\s+штат\b|'
                       r'оформлен\w+\s+по\s+тк|\b5/2\b', re.I)
_BUDGET = re.compile(r'Бюджет(?:\s+заказа)?\s*:?\s*(\d[\d\s\u00a0\u202f.,]*\d|\d)', re.I)


class TelegramError(Exception):
    """Raised instead of an empty list: a broken preview must not look like «нет заказов»."""


def _env_float(name, default, low, high):
    try:
        value = float(os.getenv(name, '') or default)
    except ValueError:
        value = default
    return max(low, min(high, value))


def _env_int(name, default, low, high):
    try:
        value = int(os.getenv(name, '') or default)
    except ValueError:
        value = default
    return max(low, min(high, value))


def channels():
    """Имена каналов без ``@``; нерабочие значения отбрасываются, порядок сохраняется."""
    raw = os.getenv('RADAR_TELEGRAM_CHANNELS', '') or DEFAULT_CHANNELS
    names = []
    for item in raw.split(','):
        name = item.strip().lstrip('@')
        if CHANNEL_RE.fullmatch(name) and name not in names:
            names.append(name)
    return names[:MAX_CHANNELS]


def post_limit():
    """Постов на канал за прогон: по умолчанию 20, максимум 40."""
    return _env_int('RADAR_TELEGRAM_LIMIT', DEFAULT_LIMIT, 1, MAX_LIMIT)


def interval():
    """Пауза между запросами: по умолчанию 1.5 с, меньше 1.5 с не бывает."""
    return _env_float('RADAR_TELEGRAM_MIN_INTERVAL', DEFAULT_INTERVAL, 1.5, 10.0)


def post_url(channel, message_id):
    return f'{SITE}/{channel}/{message_id}'


def origin_of(link):
    """``(host, source)`` для ссылки на первоисточник, иначе ``('', '')``."""
    try:
        host = (urlsplit(link).hostname or '').lower().removeprefix('www.')
    except ValueError:
        return '', ''
    source = ORIGINS.get(host, '')
    return (host, source) if source else ('', '')


def _budget(text):
    found = _BUDGET.search(text or '')
    if not found:
        return None
    raw = found.group(1).replace('\u00a0', '').replace('\u202f', '').replace(' ', '')
    raw = raw.replace(',', '.').rstrip('.')
    if raw.count('.') > 1:
        return None
    try:
        amount = float(raw)
    except ValueError:
        return None
    if not 0 < amount < 1_000_000_000:
        return None
    return {'from': amount, 'to': amount, 'currency': 'RUB'}


def _title(text):
    """Первая строка поста без ссылок — заголовок заказа, а не весь текст."""
    for line in (text or '').split('\n'):
        clean = _BARE_DOMAIN.sub(' ', _URL.sub(' ', line))
        clean = re.sub(r'\s+', ' ', clean).strip(' -–—:,.')
        if len(clean) >= 8:
            return clean[:TITLE].strip()
    clean = re.sub(r'\s+', ' ', _BARE_DOMAIN.sub(' ', _URL.sub(' ', text or ''))).strip()
    return clean[:TITLE].strip()


def _fragment(text):
    """Фрагмент поста не длиннее 500 символов: полный текст не хранится."""
    clean = re.sub(r'[ \t]+', ' ', (text or '').replace('\n', ' ')).strip()
    return clean[:FRAGMENT].strip()


class _Preview(HTMLParser):
    """Собрать сообщения публичного превью: ``data-post``, дата, текст, ссылки."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.messages = []
        self.depth = 0
        self.current = None
        self.text_level = None
        self.parts = []
        self.links = []
        self.posted_at = ''
        self.service = False

    # -- построение -------------------------------------------------------
    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == 'div':
            classes = (attributes.get('class') or '').split()
            if 'data-post' in attributes:
                self._flush()
                self.current = attributes['data-post']
                self.service = 'service_message' in classes
                self.posted_at = ''
                self.parts = []
                self.links = []
                self.text_level = None
            elif self.current and self.text_level is None and (
                    'tgme_widget_message_text' in classes or 'tgme_widget_message_service_text' in classes):
                self.text_level = self.depth + 1
            self.depth += 1
        elif tag == 'time' and self.current and not self.posted_at:
            if attributes.get('datetime'):
                self.posted_at = attributes['datetime']
        elif tag == 'a' and self.current and self.text_level is not None:
            href = (attributes.get('href') or '').strip()
            if href:
                self.links.append(href)
        elif tag == 'br' and self.current and self.text_level is not None:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag != 'div':
            return
        self.depth -= 1
        if self.current and self.text_level is not None and self.depth < self.text_level:
            self.text_level = None

    def handle_data(self, data):
        if self.current and self.text_level is not None:
            self.parts.append(data)

    def _flush(self):
        if not self.current:
            return
        self.messages.append({
            'post': self.current,
            'posted_at': self.posted_at,
            'text': ''.join(self.parts),
            'links': list(self.links),
            'service': self.service,
        })
        self.current = None

    def close(self):
        super().close()
        self._flush()


def parse_messages(html):
    """Все сообщения страницы превью (включая служебные — их отсеивает :func:`parse_preview`)."""
    parser = _Preview()
    parser.feed(html or '')
    parser.close()
    return parser.messages


def page_before(html):
    """``data-before`` следующей страницы или ``''``, если страниц больше нет."""
    found = BEFORE_RE.search(html or '')
    return found.group(1) if found else ''


def parse_preview(html, channel, match=None, *, limit=None):
    """Разобрать одну страницу превью в лиды и статистику отсева.

    ``match`` — текстовый фильтр оператора (1С и т.п.). Пост без ссылки на первоисточник
    остаётся кандидатом, если признаки 1С есть в самом тексте; пост без ссылки и без
    признаков 1С — не заказ, а объявление.
    """
    messages = parse_messages(html)
    if not messages:
        raise TelegramError(_no_preview_reason(html, channel))
    stats = {'posts': 0, 'service': 0, 'no_text': 0, 'no_date': 0, 'rejected': {},
             'relevant': 0, 'with_origin': 0}
    leads = []
    seen = set()
    for message in messages[:limit] if limit else messages:
        stats['posts'] += 1
        post = message['post']
        name, _, message_id = post.partition('/')
        if not message_id.isdigit() or not name:
            stats['no_text'] += 1
            continue
        text = re.sub(r'[ \t]+', ' ', message['text'] or '').strip()
        if message['service'] or SERVICE_RE.search(text):
            stats['service'] += 1
            continue
        if not text:
            stats['no_text'] += 1
            continue
        if not message['posted_at']:
            stats['no_date'] += 1
            continue
        origin = ''
        for link in message['links']:
            host, source = origin_of(link)
            if source:
                origin = link
                break
        reason = _reject_reason(text, origin, match)
        if reason:
            stats['rejected'][reason] = stats['rejected'].get(reason, 0) + 1
            continue
        stats['relevant'] += 1
        if origin:
            stats['with_origin'] += 1
        if post in seen:
            stats['rejected']['duplicate_post'] = stats['rejected'].get('duplicate_post', 0) + 1
            continue
        seen.add(post)
        leads.append(lead_of(name, message_id, message, text, origin))
    return leads, stats


def _no_preview_reason(html, channel):
    page = html or ''
    if 'tgme_page_extra' in page or 'tgme_page_title' in page:
        return (f'Telegram: у «{channel}» нет публичного превью — это группа или закрытый '
                'канал. Такие источники технически недоступны, обход не выполняется.')
    return (f'Telegram: страница «{channel}» не содержит сообщений — канал изменил вёрстку '
            'или закрыл превью. Обход не выполняется.')


def _reject_reason(text, origin, match):
    """Причина отсева поста или ``''``, если это заказ."""
    if _AD.search(text):
        return 'advertisement'
    if _NO_TASK.search(text) and not _TASK_WORD.search(text) and not origin:
        return 'no_task'
    if _FULLTIME.search(text) and not PROJECT_RE.search(text):
        return 'vacancy'
    if not origin and (match is None or not match(text)):
        return 'no_1c'
    return ''


def lead_of(channel, message_id, message, text, origin):
    """Лид радара из одного поста: ссылка на пост + первоисточник + фрагмент."""
    url = origin or post_url(channel, message_id)
    lead = normalize_vacancy({
        'id': f'telegram:{channel}:{message_id}',
        'name': _title(text),
        'description': _fragment(text),
        'alternate_url': url,
        'published_at': message['posted_at'],
        'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'},
        'salary': _budget(text),
    }, source='telegram')
    # Хранится фрагмент, а не полный текст: флаг не даёт перезаписать полное описание
    # того же заказа, уже собранного с самой площадки.
    lead['description_excerpt'] = True
    notes = [f'Канал: @{channel}', f'Пост: {post_url(channel, message_id)}']
    if origin:
        host, source = origin_of(origin)
        notes.append(f'Первоисточник: {host} ({source})')
    lead['reasons'] = lead['reasons'] + notes
    return lead


def _fetch(channel, before, opener):
    url = f'{PREVIEW}{channel}' + (f'?before={before}' if before else '')
    request = Request(url, headers={'Accept': 'text/html', 'User-Agent': USER_AGENT,
                                    'Accept-Language': 'ru-RU,ru;q=0.9'})
    try:
        body = read_response(request, opener, 4_000_000, (12, 25))
    except HTTPError as error:
        error.close()
        if error.code in (401, 403, 429):
            raise TelegramError(
                f'Telegram: HTTP {error.code} — площадка ограничила доступ к превью «{channel}». '
                'Запросы остановлены, обход не выполняется.') from error
        if error.code == 404:
            raise TelegramError(f'Telegram: канал «{channel}» не найден или закрыт (HTTP 404).') from error
        raise TelegramError(f'Telegram: HTTP {error.code} на превью «{channel}».') from error
    except NETWORK_ERRORS as error:
        raise TelegramError(f'Telegram: превью недоступно, {network_message(error)}.') from error
    if not body or len(body) > 4_000_000:
        raise TelegramError('Telegram: страница превью пуста или слишком большая.')
    return body.decode('utf-8', errors='replace')


def collect_telegram(match, *, opener=urlopen, pause=time.sleep, limit=None,
                     channel_list=None, stats=None):
    """Собрать посты каналов: не больше двух страниц на канал, пауза между запросами.

    ``stats`` — необязательный словарь, который заполняется отчётом прогона
    (``posts``, ``relevant``, ``rejected`` по причинам, ``errors`` по каналам).
    """
    per_channel = post_limit() if limit is None else max(1, min(MAX_LIMIT, int(limit)))
    report = stats if stats is not None else {}
    report.update({'channels': {}, 'posts': 0, 'relevant': 0, 'errors': {},
                   'rejected': {}})
    names = channel_list if channel_list is not None else channels()
    leads = []
    seen = set()
    total_posts = 0
    first = True
    for channel in names:
        channel_stats = {'posts': 0, 'relevant': 0, 'pages': 0, 'rejected': {}}
        before = ''
        try:
            for page in range(1, MAX_PAGES + 1):
                remaining = min(per_channel - channel_stats['posts'], MAX_TOTAL - total_posts)
                if remaining <= 0:
                    break
                if not first:
                    pause(interval())
                first = False
                html = _fetch(channel, before, opener)
                page_leads, page_stats = parse_preview(html, channel, match, limit=remaining)
                channel_stats['pages'] += 1
                channel_stats['posts'] += page_stats['posts']
                channel_stats['relevant'] += page_stats['relevant']
                total_posts += page_stats['posts']
                for key, count in page_stats['rejected'].items():
                    channel_stats['rejected'][key] = channel_stats['rejected'].get(key, 0) + count
                    report['rejected'][key] = report['rejected'].get(key, 0) + count
                for lead in page_leads:
                    if lead['external_id'] in seen:
                        continue
                    seen.add(lead['external_id'])
                    leads.append(lead)
                before = page_before(html)
                if not before or channel_stats['posts'] >= per_channel or total_posts >= MAX_TOTAL:
                    break
        except TelegramError as error:
            report['errors'][channel] = str(error)
            # 403/429/401 — стоп всего прогона: обход не выполняется. Остальные ошибки
            # (404, сетевая, нет превью у группы) остаются у своего канала.
            if 'HTTP 403' in str(error) or 'HTTP 429' in str(error) or 'HTTP 401' in str(error):
                break
        report['channels'][channel] = channel_stats
        report['posts'] += channel_stats['posts']
        report['relevant'] += channel_stats['relevant']
        if total_posts >= MAX_TOTAL:
            break
    if not leads and report['errors']:
        raise TelegramError('; '.join(report['errors'].values()))
    return leads
