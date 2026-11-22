"""Deterministic DEV/CONS work kind for every stored lead.

Three layers, most trustworthy first: the DeepSeek dossier, the Jev commercial
classification, and finally a local text rule that never calls a model. The
source of every verdict is returned with it, so the interface can mark a
preliminary (rule-based) type instead of presenting it as a model answer.

The local rule exists because a filter that silently reports zero for every lead
whose paid stages have not run looks like a broken feed. It is deliberately
conservative: it only recognises explicit 1C implementation and consultation
verbs, and it never overwrites a stored model verdict.
"""
from __future__ import annotations

import json
import re

CLASSIFICATION_VERSION = 'jev-commercial/1'
KINDS = ('development', 'consultation', 'other', 'unclear')
DEVELOPMENT_WORK = ('PROJECT_DEVELOPMENT', 'CUSTOMIZATION', 'INTEGRATION', 'CONFIGURATION', 'SUPPORT')
# Legacy Jev contract: the single `category` answer mapped onto a work kind.
JEV_TASK_KINDS = {kind: 'development' for kind in ('report', 'processing', 'integration', 'export',
                                                   'import_data', 'print_form', 'fix', 'development', 'setup')}
JEV_TASK_KINDS['consultation'] = 'consultation'

# Registered as a SQLite function so the SQL filters and the Python API share one rule.
TASK_KIND_SQL = 'task_kind(dossier, qualification, task_type, title, description, 1, demo)'
MODEL_TASK_KIND_SQL = 'task_kind(dossier, qualification, task_type, title, description, 0, demo)'

_CONSULTATION = re.compile(r'\b(?:консультац|консультир|обучен|объясн|разъясн|аудит|семинар|'
                           r'методолог|наставнич)\w*', re.I)
_DEVELOPMENT = re.compile(r'\b(?:разработ|доработ|переработ|отч[её]т|печатн\w*\s+форм|обработ|'
                          r'расширен|интеграц|обмен|выгруз|загруз|настро|внедр|перенос|миграц|'
                          r'исправ|автоматизац|сопровожд|обновлен)\w*', re.I)


def _object(value):
    """Accept the stored JSON text or an already decoded mapping."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _rate(work, key):
    value = work.get(key)
    return float(value) if isinstance(value, (int, float)) and value == value else 0.0


def from_work_types(values):
    """Map Jev v2 multi-category probabilities onto one work kind."""
    work = values.get('work_types') if isinstance(values, dict) else None
    if not isinstance(work, dict) or not work:
        return ''
    development = max((_rate(work, key) for key in DEVELOPMENT_WORK), default=0.0)
    consultation = _rate(work, 'CONSULTATION')
    if development < .5 and consultation < .5:
        return 'unclear'
    return 'consultation' if consultation > development else 'development'


def from_model(dossier=None, qualification=None, task_type=''):
    """Return ``(kind, source)`` from stored model output only."""
    category = _object(dossier).get('task_category')
    if category in KINDS:
        return category, 'dossier'
    stored = _object(qualification)
    values = stored.get('value') if isinstance(stored.get('value'), dict) else {}
    if stored.get('schema_version') == CLASSIFICATION_VERSION:
        kind = from_work_types(values)
        if kind:
            return kind, 'classification'
    category = values.get('category')
    if isinstance(category, str) and category in JEV_TASK_KINDS:
        return JEV_TASK_KINDS[category], 'legacy'
    if task_type in KINDS:
        return task_type, 'stored'
    return '', ''


def from_text(title='', description=''):
    """Local, model-free guess; returns '' when the text is not decisive."""
    text = f'{title} {description}'
    consultation = len(_CONSULTATION.findall(text))
    development = len(_DEVELOPMENT.findall(text))
    if not consultation and not development:
        return ''
    if consultation == development:
        # Equal evidence is not a verdict; say so instead of picking a side.
        return 'unclear'
    return 'consultation' if consultation > development else 'development'


def resolve(dossier=None, qualification=None, task_type='', title='', description='',
            include_rule=True, demo=False):
    """Return ``(kind, source)``; the rule layer is optional and always labelled.

    Demo rows are synthetic fixtures: their text is never used to invent a work kind.
    """
    kind, source = from_model(dossier, qualification, task_type)
    if kind or not include_rule or demo:
        return kind, source
    kind = from_text(title, description)
    return (kind, 'rule') if kind else ('', '')


def sql(dossier, qualification, task_type, title, description, include_rule=1, demo=0):
    """SQLite adapter; always returns text so ``=''`` comparisons keep working."""
    kind, _ = resolve(dossier, qualification, task_type, title or '', description or '',
                      bool(include_rule), bool(demo))
    return kind or ''
