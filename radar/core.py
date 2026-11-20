"""Правила квалификации лидов. Не требуют доступа к ИИ или сети."""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any

CONFIG_PATTERNS = {
    'РКБ / ЖКХ': r'\bркб\b|расч[её]т(?:а)?\s+квартплат|жкх|жилищн[о-]?коммунальн',
    'БП': r'\bбп\b|\bбп\s*3(?:\.0)?\b|\b1\s*[сc]\s*:\s*бухгалтер|бухгалтерия\s+предприятия',
    'УТ': r'\bут\s*11\b|\b1\s*[сc]\s*:\s*управление\s+торговл|управление\s+торговл',
    'ЗУП': r'\bзуп\b|зарплата\s+и\s+управление\s+персонал',
    'УНФ': r'\bунф\b|управление\s+нашей\s+фирм',
    'ERP': r'\berp\b|\bерп\b|управление\s+предприятием\s+2',
    'КА': r'\bка\s*2\b|комплексная\s+автоматизация',
    'УПП': r'\bупп\b|управление\s+производственным\s+предприятием',
    'Документооборот': r'1\s*[сc]\s*:\s*документооборот',
}
PROJECT_RE = re.compile(r'разов\w*|проектн\w*|частичн\w*|подработк\w*|гпх\b|по\s+часам|почасов\w*|сдельн\w*|фриланс|отдельн\w*\s+задач\w*|внешн\w*\s+обработк\w*', re.I)
SIMPLE_RE = re.compile(r'внешн\w*\s+обработк\w*|печатн\w*\s+форм\w*|отч[её]т\w*|выгрузк\w*|загрузк\w*\s+(?:из|в)\s+(?:excel|эксел|csv|txt)|реквизит\w*', re.I)
COMPLEX_RE = re.compile(r'erp\b|маркировк\w*|честн\w*\s+знак|еди\w*\s+систем\w*|полном\w*\s+внедрен\w*|миграц\w*\s+всей\s+баз\w*|интеграц\w*\s+с\s+сайтом|архитектор\w*', re.I)
CUSTOM_RE = re.compile(r'самописн\w*|самопис\w*|нетипов\w*|не\s*типов\w*|собственн\w*\s+конфигурац\w*|конфигурац\w*\s+с\s+нуля', re.I)
MODIFIED_RE = re.compile(r'типов\w*\s+с\s+доработк\w*|доработанн\w*\s+типов\w*|измен[её]нн\w*\s+типов\w*|снят\w*\s+с\s+поддержк\w*', re.I)
TYPICAL_RE = re.compile(r'типов\w*\s+конфигурац\w*|конфигурац\w*\s+типов\w*|чист\w*\s+типов\w*', re.I)
FULL_RE = re.compile(r'полный\s+рабочий\s+день|полная\s+занятость|работа\s+в\s+офисе|5/2\b', re.I)
ONE_C_RE = re.compile(r'1\s*[сc]\b|\b1c\b|\bркб\b|\bзуп\b|\bунф\b', re.I)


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
    employment_data = data.get('employment') or {}
    employment = employment_data.get('name', '') if isinstance(employment_data, dict) else str(employment_data)
    schedule_data = data.get('schedule') or {}
    schedule = schedule_data.get('name', '') if isinstance(schedule_data, dict) else str(schedule_data)
    salary = data.get('salary') or {}
    if not isinstance(salary, dict):
        salary = {}
    text = f'{title} {description} {employment} {schedule}'
    configs = [name for name, pattern in CONFIG_PATTERNS.items() if re.search(pattern, text, re.I)]
    kind = configuration_kind(text)
    is_project = bool(PROJECT_RE.search(text) or data.get('accept_temporary'))
    is_full = bool(FULL_RE.search(text) or (employment_data.get('id') == 'full' if isinstance(employment_data, dict) else False))
    is_simple = bool(SIMPLE_RE.search(text))
    is_complex = bool(COMPLEX_RE.search(text))
    score = 25
    reasons = []
    risks = []
    if ONE_C_RE.search(text) or configs:
        score += 15
        reasons.append('Задача связана с 1С')
    else:
        score -= 30
        risks.append('В тексте не обнаружена явная связь с 1С')
    if 'РКБ / ЖКХ' in configs:
        score += 20
        reasons.append('Приоритетная сфера: ЖКХ / РКБ')
    if 'БП' in configs:
        score += 10
        reasons.append('Приоритетная конфигурация: БП')
    if is_project:
        score += 18
        reasons.append('Есть признаки проектной или частичной занятости')
    else:
        risks.append('Не подтверждён разовый/проектный формат')
    if is_simple:
        score += 12
        reasons.append('Упомянуты обработки, отчёты или ограниченные доработки')
    if is_full and not is_project:
        score -= 26
        risks.append('Возможно, требуется штатная полная занятость')
    if is_complex:
        score -= 15
        risks.append('Есть признаки сложной интеграции или внедрения')
    if kind.startswith('Самописная'):
        score -= 9
        risks.append('Самописная конфигурация: требуется предварительное изучение кода')
    if kind == 'Не определено':
        risks.append('Типовая или самописная конфигурация — неизвестно')
    questions = []
    if not is_project:
        questions.append('Рассматриваете ли выполнение отдельных задач по договору или почасово?')
    if kind == 'Не определено':
        questions.append('Какая конфигурация и насколько она доработана?')
    if not configs:
        questions.append('С какой конкретно конфигурацией 1С предстоит работать?')
    questions.append('Есть ли тестовая база и пример ожидаемого результата?')
    score = max(0, min(100, score))
    if is_complex or kind.startswith('Самописная'):
        complexity = 'Требует диагностики'
    elif is_simple:
        complexity = 'Предположительно небольшая'
    else:
        complexity = 'Неизвестно'
    if configs:
        config_context = ', '.join(configs[:3])
        specialization = f'В описании упоминается {config_context}.'
    else:
        specialization = 'Нужно уточнить используемую конфигурацию.'
    first_question = questions[0]
    reply = (f'Здравствуйте! Увидел ваше объявление «{title}». '
             f'{specialization} Занимаюсь разработкой на 1С:Предприятие 8.3, в том числе внешними обработками и выгрузками данных. '
             f'Готов обсудить конкретную задачу и оценить её объём после уточнения требований. '
             f'{first_question}')
    return {
        'source': source, 'external_id': str(data.get('id') or ''), 'title': title,
        'employer_id': str(employer_data.get('id') or '') if isinstance(employer_data, dict) else '',
        'employer': plain_text(str(employer)), 'description': description,
        'url': str(data.get('alternate_url') or data.get('url') or ''),
        'published_at': str(data.get('published_at') or ''),
        'salary_from': salary.get('from'), 'salary_to': salary.get('to'),
        'currency': salary.get('currency') or '',
        'employment': employment, 'schedule': schedule,
        'config_names': configs, 'config_kind': kind,
        'project_type': 'Проект / частичная' if is_project else 'Не подтверждено',
        'complexity': complexity, 'score': score,
        'reasons': reasons, 'risks': risks, 'questions': questions,
        'reply': reply[:4000], 'demo': bool(demo),
    }
