"""Правила квалификации лидов. Не требуют доступа к ИИ или сети."""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .search import PROJECT_FORMAT, SMALL_PROJECT
from . import reply as reply_engine

TASK_TYPES = ('development', 'consultation', 'other', 'unclear')

CONFIG_PATTERNS = {
    'РКБ / ЖКХ': r'\bркб\b|расч[её]т(?:а)?\s+квартплат|жкх|жилищн[о-]?коммунальн',
    'БП': r'\bбп\b|\bбп\s*3(?:\.0)?\b|\b1\s*[сc]\s*:\s*бухгалтер|бухгалтерия\s+предприятия',
    'УТ': r'\bут\s*(?:10|11)(?:\.\d+)*\b|\b1\s*[сc]\s*:\s*управление\s+торговл|управление\s+торговл',
    'ЗУП': r'\bзуп\b|зарплата\s+и\s+управление\s+персонал',
    'УНФ': r'\bунф\b|управление\s+нашей\s+фирм',
    'ERP': r'\berp\b|\bерп\b|управление\s+предприятием\s+2',
    'КА': r'\bка\s*2\b|комплексн\w*\s+автоматизац\w*',
    'УПП': r'\bупп\b|управление\s+производственным\s+предприятием',
    'Документооборот': r'1\s*[сc]\s*:\s*документооборот',
}
PROJECT_RE = re.compile(r'разов\w*|проектн\w*|частичн\w*|подработк\w*|гпх\b|по\s+часам|почасов\w*|сдельн\w*|фриланс|отдельн\w*\s+задач\w*|внешн\w*\s+обработк\w*', re.I)
SIMPLE_RE = re.compile(r'внешн\w*\s+обработк\w*|печатн\w*\s+форм\w*|отч[её]т\w*|выгрузк\w*|загрузк\w*\s+(?:из|в)\s+(?:excel|эксел|csv|txt)|реквизит\w*', re.I)
SMALL_SCOPE_RE = re.compile(r'\b(?:небольш\w*|прост\w*|точечн\w*)\s+(?:разов\w*\s+)?(?:задач|доработк|правк|проект)\w*', re.I)
COMPLEX_RE = re.compile(r'erp\b|маркировк\w*|честн\w*\s+знак|еди\w*\s+систем\w*|полном\w*\s+внедрен\w*|миграц\w*\s+всей\s+баз\w*|интеграц\w*\s+с\s+сайтом|архитектор\w*', re.I)
CUSTOM_RE = re.compile(r'самописн\w*|самопис\w*|нетипов\w*|не\s*типов\w*|собственн\w*\s+конфигурац\w*|конфигурац\w*\s+с\s+нуля', re.I)
MODIFIED_RE = re.compile(r'типов\w*\s+с\s+доработк\w*|доработанн\w*\s+типов\w*|измен[её]нн\w*\s+типов\w*|снят\w*\s+с\s+поддержк\w*', re.I)
TYPICAL_RE = re.compile(r'типов\w*\s+конфигурац\w*|конфигурац\w*\s+типов\w*|чист\w*\s+типов\w*', re.I)
FULL_RE = re.compile(r'полный\s+рабочий\s+день|полная\s+занятость|работа\s+в\s+офисе|5/2\b', re.I)
ONE_C_RE = re.compile(r'(?<!\w)1\s*[сc]\b(?!\s*[-–—:]?\s*(?:битрикс|bitrix))|\b(?:ркб|зуп|унф|упп)\b', re.I)
# Sources that are 1C-only by design: every publication there is about 1C:Enterprise.
# General-purpose boards and aggregators (openradar, fl, weblancer, hh, freelancehunt,
# freelance_ru, kwork, telegram) are NOT in this set: their feeds carry WordPress, Bitrix
# and design jobs, and «1С-Битрикс» is a CMS, not the 1C platform. Trusting the source
# instead of the text put a Bitrix-developer vacancy into the 1C feed.
#
# ``infostart`` was measured for this set and rejected: it is the 1C exchange, but its
# order feed also carries telephony and cash-register work (QA sample ids 306, 313), so a
# source-level «1C by definition» would leak them. The two orders that the text patterns
# missed are covered by the patterns instead: «ут 10.3» (УТ 10 was not matched, only УТ 11)
# and «комплексной автоматизации» (only the nominative form matched) — ids 295, 303.
# ``kwork`` carries web/design orders (id 226) and a Telegram channel is only as 1C-specific
# as its origin link, which ``origin_is_1c`` checks per publication.
ONE_C_SOURCES = {'1clancer', 'yellowhub'}
# 1C exchanges: a Telegram post that links to one of them is a 1C order even when the
# fragment does not repeat the platform name.
ONE_C_BOARDS = ('infostart.ru', '1clancer.ru', 'yellowhub.ru')


def origin_is_1c(url: str | None) -> bool:
    """True when the publication links to an exchange that trades only in 1C orders."""
    try:
        host = (urlsplit(url or '').hostname or '').lower().removeprefix('www.')
    except ValueError:
        return False
    return any(host == board or host.endswith('.' + board) for board in ONE_C_BOARDS)


def plain_text(value: str | None) -> str:
    """Удаление HTML для анализа/безопасного вывода, без исполнения разметки."""
    value = value or ''
    value = re.sub(r'(?is)<(script|style)\b[^>]*>.*?</\1\s*>', ' ', value)
    value = re.sub(r'(?i)<\s*br\s*/?>|</\s*p\s*>|</\s*li\s*>', '\n', value)
    value = re.sub(r'<[^>]*>', ' ', value)
    value = html.unescape(value)
    value = re.sub(r'\s+', ' ', value)
    return value.strip()[:30000]


def configuration_kind(text: str) -> str:
    if CUSTOM_RE.search(text):
        return 'Самописная / нетиповая (по тексту)'
    if MODIFIED_RE.search(text):
        return 'Типовая с доработками (по тексту)'
    if TYPICAL_RE.search(text):
        return 'Типовая (по тексту)'
    return 'Не определено'


def normalize_vacancy(data: dict[str, Any], *, demo: bool = False, source: str = 'hh') -> dict[str, Any]:
    title = plain_text(str(data.get('name') or data.get('title') or 'Без названия'))
    description = plain_text(str(data.get('description') or data.get('snippet', {}).get('requirement') or '') if isinstance(data.get('snippet'), dict) else str(data.get('description') or ''))
    employer_data = data.get('employer') or {}
    employer = employer_data.get('name', '') if isinstance(employer_data, dict) else str(employer_data)
    employment_data = data.get('employment_form') or data.get('employment') or {}
    employment = employment_data.get('name', '') if isinstance(employment_data, dict) else str(employment_data)
    employment_id = str(employment_data.get('id') or '').casefold() if isinstance(employment_data, dict) else ''
    schedule_data = data.get('schedule') or {}
    schedule = schedule_data.get('name', '') if isinstance(schedule_data, dict) else str(schedule_data)
    salary = data.get('salary_range') or data.get('salary') or {}
    if not isinstance(salary, dict):
        salary = {}
    text = f'{title} {description} {employment} {schedule}'
    one_c = bool(ONE_C_RE.search(text) or source in ONE_C_SOURCES)
    configs = [name for name, pattern in CONFIG_PATTERNS.items() if re.search(pattern, text, re.I)] if one_c else []
    kind = configuration_kind(text) if one_c else 'Не определено'
    is_project = bool(employment_id in ('part', 'project') or data.get('accept_temporary')
                      or (employment_id != 'full' and PROJECT_RE.search(text)))
    is_full = bool(employment_id == 'full' or FULL_RE.search(text))
    is_simple = bool(SMALL_SCOPE_RE.search(text) or (one_c and SIMPLE_RE.search(text)))
    is_complex = bool(COMPLEX_RE.search(text))
    score = 40
    reasons = []
    risks = []
    if one_c:
        reasons.append('Задача связана с 1С')
    if 'РКБ / ЖКХ' in configs:
        score += 20
        reasons.append('Приоритетная сфера: ЖКХ / РКБ')
    if 'БП' in configs:
        score += 10
        reasons.append('Приоритетная конфигурация: БП')
    if is_project:
        score += 20
        reasons.append('Есть признаки проектной или частичной занятости')
    else:
        risks.append('Не подтверждён разовый/проектный формат')
    if is_simple:
        score += 12
        reasons.append('Есть признаки небольшого объёма задачи')
    if is_full and not is_project:
        score -= 26
        risks.append('Возможно, требуется штатная полная занятость')
    if is_complex:
        score -= 15
        risks.append('Есть признаки сложной интеграции или внедрения')
    if kind.startswith('Самописная'):
        score -= 9
        risks.append('Самописная конфигурация: требуется предварительное изучение кода')
    if one_c and kind == 'Не определено':
        risks.append('Типовая или самописная конфигурация — неизвестно')
    questions = []
    if not is_project:
        questions.append('Рассматриваете ли выполнение отдельных задач по договору или почасово?')
    if one_c and kind == 'Не определено':
        questions.append('Какая конфигурация и насколько она доработана?')
    if one_c and not configs:
        questions.append('С какой конкретно конфигурацией 1С предстоит работать?')
    if one_c:
        questions.append('Есть ли тестовая база и пример ожидаемого результата?')
    else:
        questions.extend(['Какой результат вы ожидаете и как будете его принимать?',
                          'Какие материалы уже готовы и к какому сроку нужен результат?'])
    score = max(0, min(100, score))
    if is_complex or kind.startswith('Самописная'):
        complexity = 'Требует диагностики'
    elif is_simple:
        complexity = SMALL_PROJECT
    else:
        complexity = 'Неизвестно'
    lead = {
        'source': source, 'external_id': str(data.get('id') or ''), 'title': title,
        'employer_id': str(employer_data.get('id') or '') if isinstance(employer_data, dict) else '',
        'employer': plain_text(str(employer)), 'description': description,
        'url': str(data.get('alternate_url') or data.get('url') or ''),
        'published_at': str(data.get('published_at') or ''),
        'deadline': plain_text(str(data.get('deadline') or ''))[:200],
        'salary_from': salary.get('from'), 'salary_to': salary.get('to'),
        'currency': salary.get('currency') or '',
        'employment': employment, 'schedule': schedule,
        'config_names': configs, 'config_kind': kind,
        'project_type': PROJECT_FORMAT if is_project else 'Не подтверждено',
        'complexity': complexity, 'score': score,
        'reasons': reasons, 'risks': risks, 'questions': questions,
        'demo': bool(demo),
    }
    # Отклик собирается под конкретное ТЗ (radar/reply.py): суть задачи словами заказчика,
    # конфигурация, 1–2 уточнения из текста, срок и формат. Никаких «готов обсудить».
    lead['reply'] = reply_engine.compose(lead)[:4000]
    return lead
