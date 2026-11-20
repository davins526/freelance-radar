"""Безопасный конструктор текстовых запросов для официального HH API."""
import re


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
