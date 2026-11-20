"""Безопасный конструктор текстовых запросов для официального HH API."""
import re

DEFAULT_FL_FILTERS = {'required': '1С', 'exclude': 'Битрикс, стажировка'}
PROJECT_FORMAT = 'Проект / частичная'
SMALL_PROJECT = 'Предположительно небольшая'


def split_terms(value: str) -> list[str]:
    return [x.strip() for x in re.split(r'[,;\n]+', value) if x.strip()][:15]


def quote_term(value: str) -> str:
    value = value.strip().replace('"', '').replace('(', '').replace(')', '')
    if not value or not re.search(r'\w', value):
        raise ValueError('Ключевые слова должны содержать буквы или цифры')
    return f'"{value}"' if ' ' in value else value


def build_query(required: str = '1С', any_words: str = '', excludes: str = '',
                project_words: str = '', require_project: bool = False) -> str:
    must = [quote_term(x) for x in split_terms(required)]
    any_ = [quote_term(x) for x in split_terms(any_words)]
    exclude = [quote_term(x) for x in split_terms(excludes)]
    project = [quote_term(x) for x in split_terms(project_words)]
    if not must:
        raise ValueError('Введите хотя бы одно обязательное слово')
    parts = must.copy()
    if any_:
        parts.append('(' + ' OR '.join(any_) + ')')
    if project and require_project:
        parts.append('(' + ' OR '.join(project) + ')')
    parts.extend('NOT ' + word for word in exclude)
    result = ' AND '.join(parts)
    if len(result) > 500:
        raise ValueError('Слишком длинный запрос (максимум 500 символов)')
    return result


def text_matcher(required: str, any_words: str, excludes: str):
    """Match whole words or phrases in RSS text with common 1С spellings."""
    def normalize(value):
        return ' '.join(value.casefold().replace('ё', 'е').split())

    def patterns(value):
        return [re.compile(r'(?<!\w)' + re.escape(normalize(term)).replace('1с', r'1\s*[сc]').replace('1c', r'1\s*[сc]') + r'\w*(?!\w)')
                for term in split_terms(value)]

    must, alternatives, blocked = map(patterns, (required, any_words, excludes))
    if not must:
        raise ValueError('Введите хотя бы одно обязательное слово')

    def matches(value):
        text = normalize(value)
        return (all(term.search(text) for term in must)
                and (not alternatives or any(term.search(text) for term in alternatives))
                and not any(term.search(text) for term in blocked))

    return matches


def matches_budget(lead, minimum=0, maximum=0, currency='RUB'):
    if not minimum and not maximum:
        return True
    unit = (lead.get('currency') or '').upper()
    if unit == 'RUR':
        unit = 'RUB'
    if unit != currency:
        return False
    low, high = lead['salary_from'], lead['salary_to']
    if high is None and low is None:
        return False
    return (not minimum or (high if high is not None else low) >= minimum) and (
        not maximum or (high is not None and high <= maximum))
