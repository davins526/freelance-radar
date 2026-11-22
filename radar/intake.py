"""Recall-oriented intake signals; these are not model classifications."""
import re

from .core import ONE_C_RE, origin_is_1c

_CONFIG = re.compile(r'\b(?:бсп|зуп|унф|упп|ркб|скд|ут\s*11|ка\s*2|бп\s*3|bas\s+управлен\w*)\b|'
                     r'бухгалтерия предприятия|управление торговлей|комплексная автоматизация', re.I)
_SOFT_CONFIG = re.compile(r'\b(?:ут|ка|бп|erp|документооборот\w*|розниц\w*)\b', re.I)
_SCOPE = re.compile(r'печатн\w*\s+форм\w*|внешн\w*\s+обработ\w*|расширен\w*\s+(?:конфигурац|типов)|'
                    r'типов\w*\s+конфигурац\w*|автоматизац\w*\s+(?:бухгалтерск\w*\s+)?уч[её]т\w*|'
                    r'(?:миграц|перенос|обмен)\w*\s+данн\w*', re.I)
_ACTION = re.compile(r'\b(?:доработ|разработ|интеграц|настро|обнов|сопровожд|обмен|перенос|миграц|исправ|выгруз|отч[её]т|консультац|внедр)\w*', re.I)
_OFFER = re.compile(r'^\s*(?:(?:аренда|сдам|сдаю|продам|продажа|куплю)\b.{0,85}\b(?:сертификат|лицензи)\w*|'
                    r'(?:предлагаю|оказываю)\s+(?:свои\s+)?услуг\w*|о себе\s*[:—-])', re.I)
_HOUSING = re.compile(r'\b(?:жкх|ркб)\b|начислен\w*\s+квартплат\w*', re.I)
_AMBIGUOUS = re.compile(r'\b(?:нужн\w*|требу\w*|помо\w*)\b.{0,100}\b(?:уч[её]т|конфигурац|бухгалтер|автоматизац)\w*', re.I)
# «1С-Битрикс» is a 1C product; plain «Битрикс» alone is not a 1C signal.
_BITRIX_1C = re.compile(r'1\s*[сc]\s*[-–—]?\s*битрикс', re.I)


def signals(title, description, source='', url=''):
    text = f'{title} {description}'
    # The origin link is evidence too: a Telegram post that points at an order on a 1C-only
    # exchange is a 1C order even when the fragment does not repeat «1С» (QA D-4, id 323).
    # Scoring already trusted that link; intake did not, so the same lead passed the gates
    # and was then hidden as `no_signal` — the two stages must read the same signal.
    origin = origin_is_1c(url)
    explicit = bool(ONE_C_RE.search(text) or _CONFIG.search(text) or origin)
    action = bool(_ACTION.search(text))
    context = bool(_SCOPE.search(text) or _AMBIGUOUS.search(text) or action and _SOFT_CONFIG.search(text))
    offer = bool(_OFFER.search(title))
    brand = bool(_BITRIX_1C.search(text))
    housing = bool(explicit and _HOUSING.search(text))
    reasons = []
    if explicit:
        reasons.append('1c_ecosystem')
    if origin:
        reasons.append('1c_exchange_origin')
    if context:
        reasons.append('related_scope')
    if action:
        reasons.append('work_signal')
    if offer:
        reasons.append('offer_or_rental_title')
    if brand and not explicit:
        reasons.append('1c_bitrix_brand')
    if housing:
        reasons.append('housing_signal')
    if source in ('1clancer', 'weblancer', 'yellowhub', 'infostart'):
        reasons.append('specialized_source')
    if not reasons:
        reasons.append('no_work_or_ecosystem_signal')
    # An offer is retained, but does not displace an identifiable project at the quota boundary.
    if offer:
        priority = int(explicit or context)
    elif explicit and action:
        priority = 5 if housing else 4
    elif explicit or context:
        priority = 3
    else:
        # A generic "development" verb alone is not a 1C signal; keep it auditable.
        priority = 2 if brand or 'specialized_source' in reasons else 0
    return {'priority': priority, 'reasons': reasons, 'offer': offer}


def describe(lead, options):
    hint = signals(lead['title'], lead['description'], lead['source'], lead.get('url') or '')
    text = f"{lead['title']} {lead['description']}"
    if options.scoped_match(text):
        hint['reasons'].append('search_terms_match')
        hint['priority'] = max(hint['priority'], 1)
    if options.excluded_match and options.excluded_match(text):
        hint['reasons'].append('configured_exclusion_is_context_only')
    return hint


def rank_tier(title, description, source, route, deep_task, recommendation, one_c, score, url=''):
    hint = signals(title, description, source, url)
    if route == 'REJECT' or recommendation == 'decline' or hint['offer'] and deep_task not in ('development', 'consultation'):
        return 0
    if deep_task in ('development', 'consultation') and (route == 'KEEP' or isinstance(one_c, (int, float)) and one_c >= .75 or hint['priority'] >= 3):
        return 4
    if route == 'KEEP' or hint['priority'] >= 3:
        return 3
    return 2 if hint['priority'] or score >= 60 else 1