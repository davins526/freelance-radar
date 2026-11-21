"""Deterministic validation of model output.

The validator never converts a model error into a commercial REJECT: an unusable
answer becomes REVIEW with the issue list preserved for diagnostics. Quotes are
only accepted when they are literally present in the publication text.
"""

NATURES = ('CLIENT_PROJECT', 'EMPLOYMENT_VACANCY', 'SERVICE_OFFER', 'ADVERTISEMENT', 'OTHER', 'UNKNOWN')
WORK_TYPES = ('PROJECT_DEVELOPMENT', 'CUSTOMIZATION', 'INTEGRATION', 'CONFIGURATION',
              'CONSULTATION', 'SUPPORT', 'OTHER')
NON_COMMERCIAL = ('ADVERTISEMENT', 'OTHER', 'UNKNOWN')
CONFIGURATIONS = ('1C:ERP', '1C:УТ', '1C:БП', '1C:ЗУП', '1C:УНФ', '1C:ЖКХ', 'OTHER_1C', 'NON_1C', 'UNKNOWN')


def probability(value):
    return type(value) in (int, float) and 0 <= value <= 1 and value == value


def score(value):
    return type(value) in (int, float) and 0 <= value <= 100 and value == value


def fold(value):
    """Case- and whitespace-insensitive form used for quote verification."""
    return ' '.join(str(value or '').casefold().replace('ё', 'е').split())


def quote_present(quote, source):
    needle = fold(quote)
    return bool(needle) and needle in fold(source)


def validate_classification(value, *, source, evidence=None, excerpt=False):
    """Validate the Jev commercial classification and normalise its values.

    ``evidence`` is the deterministic list of verbatim source sentences; the
    per-answer distributions returned by Jev stay under ``answer_evidence``.
    """
    issues, warnings = [], []
    value = value if isinstance(value, dict) else {}
    nature = value.get('nature')
    if nature not in NATURES:
        issues.append('nature: неизвестная категория публикации')
        nature = 'UNKNOWN'
    work_types = value.get('work_types') if isinstance(value.get('work_types'), dict) else {}
    clean_work = {}
    for key in WORK_TYPES:
        raw = work_types.get(key)
        if raw is None:
            continue
        if not probability(raw):
            issues.append(f'work_types.{key}: ожидается вероятность 0..1')
            continue
        clean_work[key] = round(float(raw), 3)
    unknown_work = set(work_types) - set(WORK_TYPES)
    if unknown_work:
        warnings.append('work_types: неизвестные ключи ' + ', '.join(sorted(unknown_work)))
    relevance = value.get('relevance')
    if not score(relevance):
        issues.append('relevance: ожидается оценка 0..100')
        relevance = None
    confidence = value.get('confidence')
    if not probability(confidence):
        issues.append('confidence: ожидается вероятность 0..1')
        confidence = None
    candidates = evidence if evidence is not None else value.get('evidence')
    if not isinstance(candidates, list):
        candidates = []
    quotes = [item for item in candidates if isinstance(item, str) and item.strip()][:12]
    verified = [item for item in quotes if quote_present(item, source)]
    unverified = [item for item in quotes if item not in verified]
    if unverified:
        warnings.append(f'evidence: {len(unverified)} цитат не найдены в тексте')
    if not clean_work and nature not in NON_COMMERCIAL:
        issues.append('work_types: не указан ни один вид работ')
    if nature == 'SERVICE_OFFER' and relevance is not None and relevance >= 70:
        issues.append('contradiction: предложение услуг с высокой релевантностью')
    if nature == 'EMPLOYMENT_VACANCY' and relevance is not None and relevance >= 90:
        warnings.append('contradiction: вакансия с максимальной релевантностью')
    if excerpt and not verified and nature not in NON_COMMERCIAL:
        warnings.append('excerpt: описание усечено, отсутствие цитат не является основанием для отказа')
    explanation = value.get('explanation') if isinstance(value.get('explanation'), str) else ''
    clean = {'nature': nature, 'work_types': clean_work, 'relevance': relevance,
             'confidence': confidence, 'evidence': verified, 'unverified_evidence': unverified,
             'explanation': explanation.strip()[:1200]}
    # Per-answer distributions from Jev are kept apart from the verbatim quotes.
    if isinstance(value.get('evidence'), dict):
        clean['answer_evidence'] = value['evidence']
    # Commercial signals from the same answer set stay available for routing and ranking.
    for key in ('one_c', 'commercial', 'sufficient', 'housing'):
        if probability(value.get(key)):
            clean[key] = value[key]
    clean['preliminary_score'] = relevance if relevance is not None else (
        value.get('preliminary_score') if score(value.get('preliminary_score')) else None)
    return {'ok': not issues, 'issues': issues, 'warnings': warnings, 'values': clean,
            'excerpt': bool(excerpt)}


def validate_dossier(dossier, *, source, classification=None):
    """Validate the DeepSeek technical dossier; keep confirmed/inferred/unknown apart."""
    issues, warnings = [], []
    dossier = dossier if isinstance(dossier, dict) else {}
    if not isinstance(dossier.get('summary'), str) or not dossier['summary'].strip():
        issues.append('summary: обязательное поле отсутствует')
    configuration = dossier.get('configuration')
    if configuration in (None, '', 'unknown'):
        dossier['configuration'] = 'UNKNOWN'
    elif configuration not in CONFIGURATIONS:
        warnings.append('configuration: значение вне перечня, сохранено как UNKNOWN')
        dossier['configuration'] = 'UNKNOWN'
    for key in ('facts', 'external_systems', 'api_protocols'):
        values = dossier.get(key)
        if not isinstance(values, list):
            issues.append(f'{key}: ожидается список')
            dossier[key] = []
            continue
        kept = [item for item in values if isinstance(item, str) and item.strip()]
        confirmed = [item for item in kept if quote_present(item, source)]
        if len(confirmed) != len(kept):
            warnings.append(f'{key}: {len(kept) - len(confirmed)} значений без подтверждения в тексте')
        dossier[key] = confirmed
    for key in ('assumptions', 'unknowns', 'questions', 'risks'):
        if not isinstance(dossier.get(key), list):
            issues.append(f'{key}: ожидается список')
            dossier[key] = []
    budget = dossier.get('budget')
    if budget is not None and not isinstance(budget, dict):
        issues.append('budget: ожидается объект или null')
        dossier['budget'] = None
    elif isinstance(budget, dict):
        if not quote_present(budget.get('quote'), source):
            warnings.append('budget: цитата не подтверждена, бюджет снят')
            dossier['budget'] = None
        elif type(budget.get('amount')) not in (int, float) or budget['amount'] <= 0:
            warnings.append('budget: некорректная сумма, бюджет снят')
            dossier['budget'] = None
    deadline = dossier.get('deadline')
    if isinstance(deadline, dict) and not quote_present(deadline.get('quote'), source):
        warnings.append('deadline: цитата не подтверждена, срок снят')
        dossier['deadline'] = None
    confidence = dossier.get('confidence')
    if confidence is not None and not probability(confidence):
        issues.append('confidence: ожидается вероятность 0..1')
        dossier['confidence'] = None
    hours = dossier.get('estimated_hours')
    if isinstance(hours, dict) and dossier.get('confidence') is not None and dossier['confidence'] < .5:
        warnings.append('estimated_hours: снята при уверенности ниже 0.5')
        dossier['estimated_hours'] = None
    if classification:
        nature = classification.get('nature')
        work = classification.get('work_types') or {}
        kind = dossier.get('work_kind')
        if work.get('INTEGRATION', 0) >= .6 and kind in ('setup', 'consultation', 'migration'):
            warnings.append(f'contradiction: Jev видит интеграцию, досье — {kind}')
        if nature == 'SERVICE_OFFER' and dossier.get('recommendation') == 'respond':
            warnings.append('contradiction: предложение услуг рекомендовано к отклику')
        if nature == 'EMPLOYMENT_VACANCY' and dossier.get('task_category') == 'development' \
                and not work.get('PROJECT_DEVELOPMENT'):
            warnings.append('contradiction: вакансия без проектной разработки')
    confirmed = dossier.get('facts') or []
    inferred = dossier.get('assumptions') or []
    unknown = dossier.get('unknowns') or []
    return {'ok': not issues, 'issues': issues, 'warnings': warnings, 'dossier': dossier,
            'separation': {'confirmed': len(confirmed), 'inferred': len(inferred), 'unknown': len(unknown)},
            'complete': bool(confirmed and dossier.get('summary'))}


def safe_route(route, classification, dossier_validation=None):
    """A model or schema failure becomes REVIEW; only evidence supports REJECT."""
    if not classification or not classification.get('ok'):
        return 'REVIEW', 'Вывод модели не прошёл проверку схемы'
    if dossier_validation is not None and not dossier_validation.get('ok'):
        return 'REVIEW', 'Досье не прошло проверку схемы'
    return route, ''


def apply_dossier(route, dossier_validation):
    """Keep the existing commercial route unless the dossier itself is unusable."""
    if dossier_validation and not dossier_validation.get('ok'):
        return 'REVIEW', 'Досье не прошло проверку схемы'
    return route, ''
