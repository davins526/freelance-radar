from datetime import datetime
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .core import normalize_vacancy, plain_text
from .rss import RSSError
from .transport import NETWORK_ERRORS, network_message, read_response

DOMAIN = 'https://www.weblancer.net'
CATEGORY = '/freelance/1s-programmirovanie-83/'
ARTICLE = re.compile(r'<article\b[^>]*>(.*?)</article>', re.S)
TITLE = re.compile(r'<h2\b[^>]*>\s*<a\b[^>]*href="(' + CATEGORY + r'[^"/]+-(\d+)/)"[^>]*>(.*?)</a>\s*</h2>', re.S)
DESCRIPTION = re.compile(r'<p\b[^>]*>(.*?)</p>', re.S)
DATE = re.compile(r'<span[^>]*>\s*(\d{2}\.\d{2}\.\d{4})\s*</span>')
CLOSED = re.compile(r'<span[^>]*>\s*(?:закрыт|завершён|завершен)\s*</span>', re.I)
PRICE = re.compile(r'<span[^>]*class="[^"]*\btext-green-\d+\b[^"]*"[^>]*>(.*?)</span>', re.S)
CURRENCIES = {'$': 'USD', '€': 'EUR', '₽': 'RUB', '₴': 'UAH'}
FREELANCE_URL = 'https://freelance.ru'
FREELANCE_TITLE = re.compile(r'<a\b[^>]*href="(/task/view/(\d+))"[^>]*>(.*?)</a>', re.S)
FREELANCE_DESC = re.compile(r'<p\b[^>]*class="task-card__desc"[^>]*>(.*?)</p>', re.S)
FREELANCE_BUDGET = re.compile(r'<div\b[^>]*class="task-card__budget(?: [^"]*)?"[^>]*>(.*?)</div>', re.S)


def parse_weblancer(html, match):
    leads = {}
    cards = 0
    for article in ARTICLE.findall(html):
        title = TITLE.search(article)
        if not title:
            continue
        cards += 1
        if CLOSED.search(article):
            continue
        link, project_id, raw_title = title.groups()
        description = DESCRIPTION.search(article)
        description = plain_text(description[1]) if description else ''
        name = plain_text(raw_title)
        if not name or not match(f'1С {name} {description}'):
            continue
        date = DATE.search(article)
        try:
            published = datetime.strptime(date[1], '%d.%m.%Y').date().isoformat() if date else ''
        except ValueError:
            published = ''
        price = PRICE.search(article)
        money = re.fullmatch(r'(\d[\d\s]{0,13}(?:[.,]\d{1,2})?)\s*([$€₽₴])',
                             plain_text(price[1])) if price else None
        salary = None
        if money:
            amount = float(''.join(money[1].split()).replace(',', '.'))
            salary = {'from': amount, 'to': amount, 'currency': CURRENCIES[money[2]]}
        leads.setdefault(project_id, normalize_vacancy({
            'id': project_id, 'name': name, 'description': description,
            'alternate_url': DOMAIN + link, 'published_at': published,
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}, 'salary': salary,
        }, source='weblancer'))
    if not cards:
        raise RSSError('Weblancer: не удалось распознать список заказов на странице.')
    return list(leads.values())


def collect_weblancer(match):
    return parse_weblancer(read_market_page(DOMAIN + CATEGORY, 'Weblancer'), match)


def parse_freelance_ru(html, match):
    if 'id="taskFeedForm"' not in html:
        raise RSSError('Freelance.ru: не удалось распознать страницу заказов.')
    leads = {}
    for article in ARTICLE.findall(html):
        title = FREELANCE_TITLE.search(article)
        if not title:
            continue
        path, project_id, raw_title = title.groups()
        summary = FREELANCE_DESC.search(article)
        description = plain_text(summary[1]) if summary else ''
        name = plain_text(raw_title)
        if not name or not match(f'{name} {description}'):
            continue
        price = FREELANCE_BUDGET.search(article)
        money = re.fullmatch(r'(\d[\d\s]{0,12})\s*₽\s*/\s*заказ',
                             plain_text(price[1])) if price else None
        salary = None
        if money:
            amount = int(''.join(money[1].split()))
            salary = {'from': amount, 'to': amount, 'currency': 'RUB'}
        lead = normalize_vacancy({
            'id': project_id, 'name': name, 'description': description, 'alternate_url': FREELANCE_URL + path,
            'employment_form': {'id': 'PROJECT', 'name': 'Фриланс-заказ'}, 'salary': salary,
        }, source='freelance_ru')
        lead['description_excerpt'] = description.endswith(('...', '…'))
        leads.setdefault(project_id, lead)
    return list(leads.values())


def collect_freelance_ru(query, match):
    params = urlencode({'q': query[:100], 'a': 1, 'v': 1})
    return parse_freelance_ru(read_market_page(f'{FREELANCE_URL}/task?{params}', 'Freelance.ru'), match)


def read_market_page(url, name):
    request = Request(url, headers={'User-Agent': 'OneCLeadRadar/0.4', 'Accept': 'text/html'})
    try:
        raw = read_response(request, urlopen, 2_000_000)
    except HTTPError as error:
        error.close()
        raise RSSError(f'{name}: HTTP {error.code}.') from error
    except NETWORK_ERRORS as error:
        raise RSSError(f'{name}: страница заказов недоступна, {network_message(error)}.') from error
    if len(raw) > 2_000_000:
        raise RSSError(f'{name}: страница заказов слишком большая.')
    return raw.decode('utf-8', errors='replace')
