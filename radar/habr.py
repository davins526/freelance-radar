"""Хабр Карьера: публичный список вакансий (``career.habr.com/vacancies``).

Это вакансии, а не заказы: у них нет бюджета на задачу и нет исполнителя-заказчика,
поэтому лид получает формат «Вакансия (штат)» и пометку в причинах, а ворота
«Штатная вакансия» уводят его из основной ленты в аудит. Источник выключен по
умолчанию (``DEFAULT_OFF`` в :mod:`radar.sources`): он существует для полноты картины
рынка, а не для потока заказов.

Авторизация не нужна: карточки отдаются серверным HTML. Getmatch проверен тем же
способом и отдаёт разметку без вакансий (контент рисует JavaScript) — он не подключён.
"""
from __future__ import annotations

import re
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .core import normalize_vacancy, plain_text
from .transport import NETWORK_ERRORS, network_message, read_response

SITE = 'https://career.habr.com'
LIST = 'https://career.habr.com/vacancies'
USER_AGENT = 'OneCLeadRadar/0.4 (public vacancy list)'
CARD_START = r'<div class="vacancy-card(?:"|\s[^"]*")[^>]*>'
CARD = re.compile(CARD_START + r'(.*?)(?=' + CARD_START + r'|\Z)', re.S)
LINK = re.compile(r'vacancy-card__backdrop-link"\s+href="/vacancies/(\d+)"')
TITLE = re.compile(r'vacancy-card__title-link"[^>]*>(.*?)</a>', re.S)
COMPANY = re.compile(r'vacancy-card__company">.*?<a[^>]*href="/companies/[^"]*"[^>]*>(.*?)</a>', re.S)
SALARY = re.compile(r'class="basic-salary">(.*?)</div>', re.S)
DATE = re.compile(r'<time class="basic-date" datetime="([^"]+)"')
AMOUNT = re.compile(r'(\d[\d\s\u00a0]{2,})')


class HabrError(Exception):
    """Raised instead of an empty list when the list page cannot be understood."""


def _salary(text):
    numbers = [int(''.join(chunk.split()).replace('\u00a0', '')) for chunk in AMOUNT.findall(text or '')]
    numbers = [value for value in numbers if 0 < value < 1_000_000_000]
    if not numbers:
        return None
    if len(numbers) == 1:
        low = high = numbers[0]
    else:
        low, high = min(numbers), max(numbers)
    return {'from': low, 'to': high, 'currency': 'RUB'}


def parse_vacancies(html, match):
    """Разобрать страницу вакансий в лиды, помеченные как вакансии, а не заказы."""
    cards = CARD.findall(html or '')
    if not cards:
        raise HabrError('Хабр Карьера: на странице нет карточек вакансий — изменилась вёрстка.')
    leads = []
    for card in cards:
        link = LINK.search(card)
        title = TITLE.search(card)
        if not link or not title:
            continue
        name = plain_text(title[1])
        if not name:
            continue
        company = COMPANY.search(card)
        employer = plain_text(company[1]) if company else ''
        if not match(f'{name} {employer}'):
            continue
        date = DATE.search(card)
        money = SALARY.search(card)
        lead = normalize_vacancy({
            'id': link[1], 'name': name, 'description': '',
            'alternate_url': f'{SITE}/vacancies/{link[1]}',
            'published_at': date[1] if date else '',
            'employer': {'name': employer},
            'employment_form': {'id': 'FULL', 'name': 'Вакансия (штат)'},
            'salary': _salary(money[1]) if money else None,
        }, source='habr_career')
        lead['reasons'] = lead['reasons'] + ['Вакансия, а не заказ']
        leads.append(lead)
    return leads


def collect_habr_career(match, query='1С', opener=urlopen):
    request = Request(f'{LIST}?{quote("q")}={quote(query)}&type=all',
                      headers={'Accept': 'text/html', 'User-Agent': USER_AGENT,
                               'Accept-Language': 'ru-RU,ru;q=0.9'})
    try:
        raw = read_response(request, opener, 4_000_000, (12, 25))
    except HTTPError as error:
        error.close()
        if error.code in (401, 403, 429):
            raise HabrError(f'Хабр Карьера: HTTP {error.code} — площадка ограничила доступ. '
                            'Запрос остановлен, обход не выполняется.') from error
        raise HabrError(f'Хабр Карьера: HTTP {error.code}.') from error
    except NETWORK_ERRORS as error:
        raise HabrError(f'Хабр Карьера: страница вакансий недоступна, {network_message(error)}.') from error
    if len(raw) > 4_000_000:
        raise HabrError('Хабр Карьера: страница вакансий слишком большая.')
    return parse_vacancies(raw.decode('utf-8', errors='replace'), match)
