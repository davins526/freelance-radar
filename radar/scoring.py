"""Explainable «order for the team» score, version ``ranking/2``.

The feed used to be ordered by a heuristic computed at ingestion time: a base of 40
points plus bonuses that almost every advertisement received, while the one signal
that matters — whether the publication is a 1C order the team can take — added
nothing to the number. This module replaces that ordering with six named factors,
each computed from the publication itself (no model call, no dossier), so it works
for every lead and not only for the one row that ever passed a paid stage.

Two rules are structural:

* hard gates run before scoring. A resume, a rental or service advertisement, a
  staff vacancy, an expired publication or a non-1C job never reaches the main
  feed; it is listed under «Аудит отбора» with the reason;
* an unknown factor never scores zero. Weights of the known factors are
  renormalised, and every contribution is reported back to the interface, so a
  position can be explained and disputed instead of being taken on faith.

Weights are versioned and reproducible: :data:`VERSION` names the formula,
:func:`fingerprint` names the exact numbers, both are stored next to every score,
and ``ranking_weights`` keeps every set that was ever applied.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone

from .core import (COMPLEX_RE, CONFIG_PATTERNS, CUSTOM_RE, FULL_RE, MODIFIED_RE, ONE_C_RE,
                   ONE_C_SOURCES, PROJECT_RE, SIMPLE_RE, origin_is_1c, plain_text)
from .settings import number

VERSION = 'ranking/2'
# Bumped on any change to the rules themselves (gates, factor values, ordering), so a stored
# score from an older build is recomputed instead of silently staying in the feed.
# r5: QA D-2 (false gates), D-5 (Kwork lead generation).
# r6: QA H3 (teacher/analyst vacancies passed the gates) and H4 («Успеть сейчас» is a
#     priority layer: a deadline inside a day with few proposals sorts first). The five
#     weighted factors and their default weights are unchanged.
# r7: QA H4 on the stored base — the priority layer reads the number of proposals from the
#     reasons of a raw row as well, so rescoring an existing database raises the lead
#     instead of leaving it below a calm one. Factors, weights and gates are unchanged.
REVISION = 7
FACTOR_ORDER = ('relevance', 'format', 'freshness', 'money', 'clarity')
FACTOR_LABELS = {
    'relevance': 'Релевантность компетенциям',
    'format': 'Формат работы',
    'freshness': 'Свежесть',
    'money': 'Деньги',
    'clarity': 'Ясность ТЗ',
    'risk': 'Риск',
}
# Starting point from the task; the offline calibration may replace it (see tools/).
DEFAULT_WEIGHTS = {'relevance': 30, 'format': 20, 'freshness': 15, 'money': 15, 'clarity': 10}
RISK_MAX = 20

GATES = {
    'resume': 'Резюме соискателя',
    'offer': 'Услуги / реклама / аренда',
    'staff': 'Штатная вакансия на полную занятость',
    'expired': 'Срок истёк',
    'no_link': 'Нет ссылки на первоисточник',
    'leadgen': 'Поиск клиентов / лидогенерация — не 1С-заказ',
    'other_role': 'Другая роль (не 1С-разработка)',
    'equipment': 'Оборудование и инфраструктура, не 1С-разработка',
    'study': 'Учебное или тестовое задание',
    'not_1c': 'Не 1С',
}
# Reported first match wins: the most specific structural reason is the useful one.
GATE_ORDER = ('resume', 'offer', 'staff', 'expired', 'no_link', 'leadgen', 'not_1c', 'equipment',
              'study', 'other_role')

# ---------------------------------------------------------------------------
# Signals. Deliberately narrow: a wrong gate hides a real order, which is worse
# than a wrong score that the user can still see and override.
# ---------------------------------------------------------------------------
_RESUME = re.compile(r'^\s*(?:о\s+себе|резюме)\b|#ищуработу|#ищу\s*работу|'
                     r'\bищу\s+(?:удал[её]нн\w+\s+)?работ\w*|\bв\s+поисках\s+работы|'
                     r'\bищу\s+проект\s+для\s+себя|\bмо[её]\s+резюме\b', re.I)
_OFFER = re.compile(r'^\s*(?:аренда|сдам|сдаю|продам|продажа|куплю)\b|'
                    r'\b(?:предлагаю|оказываю)\s+(?:свои\s+)?услуг\w*|'
                    r'\bберу\s+на\s+себя\b|\bмои\s+услуги\b|\bищу\s+заказ\w*\s+на\b', re.I)
_STAFF = re.compile(r'полн\w+\s+(?:занятост|рабоч\w+\s+день)|полный\s+день|'
                    r'\bв\s+штат\b|оформлен\w+\s+по\s+тк\b|\b5/2\b|график\s+5/2', re.I)
_DEV_ROLE = re.compile(r'1\s*[сc][- ]?(?:программист|специалист|разработчик|консультант)|'
                       r'программист\s*1\s*[сc]|разработчик\s*1\s*[сc]|'
                       r'1\s*[сc][- ]?(?:франч|инженер)|специалист\s+по\s+1\s*[сc]', re.I)
# Nouns only: «1С:Бухгалтерия» and «бухгалтерский учёт» are not roles. «Логистика» is a
# configuration («1С:Транспортная логистика») and «продажи» is a business domain, so only
# the person-noun forms are listed: QA D-2 showed `логист\w*` hiding ids 291/293.
_OTHER_ROLE = re.compile(r'\b(?:бухгалтер(?:ша|а|у|ом|е|ы|ов|ам|ами|ах)?|финансист\w*|'
                         r'финансов\w+\s+менеджер|экономист\w*|'
                         r'маркетолог\w*|seo|таргетолог\w*|дизайнер\w*|верстальщик\w*|'
                         r'копирайтер\w*|контент\w*|сисадмин\w*|системн\w+\s+администратор\w*|'
                         r'devops|инфраструктурн\w+\s+инженер\w*|юрист\w*|'
                         r'логист(?:а|у|ом|е|ы|ов|ам|ами|ах)?|курьер\w*|'
                         r'водител\w*|официант\w*|продавец\w*|ассистент\w*|рекрутер\w*|'
                         r'тестировщик\w*|менеджер\s+по\s+продажам|оператор\w*|'
                         r'кладовщик\w*|сметчик\w*|hr\b|менеджер\s+по\s+закупкам|'
                         # QA H3: hh vacancies «Аналитик 1С:Бухгалтерия» and «Преподаватель
                         # 1С: Бухгалтерия» reached the feed as if they were orders. A
                         # teacher and an accounting analyst are another role, not a 1C
                         # developer. «Аналитик-разработчик 1С» stays a developer: the
                         # compound is named as one role and the lookahead keeps it.
                         r'преподавател\w*|аналитик(?!-\s*разработчик)\w*)\b', re.I)
_WEB = re.compile(r'\b(?:сайт\w*|верстк\w*|лендинг\w*|opencart|wordpress|woocommerce|'
                  r'bitrix|битрикс|seo|интернет-магазин\w*|tilda|тильда)\b', re.I)
# A website named in the title *as the object of work*, not as the counterpart of an
# exchange: «натяжка верстки» is web work, «интеграция с WordPress» is not.
# «Наполнение» alone is not web work: id 322 is «наполнение КМ (ЧЗ)», i.e. marking codes.
_WEB_WORK = re.compile(r'\b(?:верстк\w*|натяжк\w*|редизайн\w*|сайт\w*|seo|продвижен\w*|'
                       r'оптимизац\w+\s+скорост\w*|лендинг\w*|'
                       r'наполнен\w+\s+(?:сайт\w*|каталог\w*|карточ\w*|контент\w*))\b', re.I)
_INTEGRATION = re.compile(r'\b(?:интеграц|обмен|синхрониз|выгруз|загруз|перенос|подключ)\w*', re.I)
# «Подключается по RDP» is not an integration with 1C: the equipment gate needs a real
# data-exchange verb, otherwise every printer/RDP ticket reads as an integration task.
_INTEGRATION_STRICT = re.compile(r'\b(?:интеграц|обмен|синхрониз|выгруз|загруз)\w*', re.I)
# Point-of-sale / retail equipment: adjacent to 1C but not a development order.
_POS = re.compile(r'\b(?:frontol|ккм|касс\w*|фискальн\w*|эквайринг\w*|'
                  r'торгов\w+\s+оборудован\w*|сканер\w*|штрих-код\w*|штрихкод\w*)\b', re.I)
# Mobile and low-code platforms are a different competence, even when they talk to 1C.
_MOBILE = re.compile(r'\b(?:мобильн\w+\s+приложен\w*|android|ios|flutter|react\s+native|'
                     r'swift|kotlin|n8n|make\.com|zapier)\b', re.I)
# …unless the mobile artifact *is* the 1C platform: an APK built by «Сборщик мобильных
# приложений 1С» holds a 1C configuration, so recovering it is a 1C order (QA D-2, id 292).
_MOBILE_1C = re.compile(r'(?:apk|сборщик\w*\s+мобильн\w*\s+приложен\w*)[^.]{0,80}1\s*[сc]|'
                        r'1\s*[сc][^.]{0,80}(?:apk|мобильн\w+\s+приложен\w*|мобильн\w+\s+платформ)', re.I)
# An explicit 1C subject (not a role, not a platform): role of the client never cancels it.
# «Расширение» is deliberately absent: «свои расширения» also describes a DevOps release
# pipeline, and a DevOps/infra role stays another competence (id 258).
_EXPLICIT_1C_TASK = re.compile(r'\b(?:доработ\w*|интеграц\w*|обмен\w*|отч[её]т\w*|обработк\w*|'
                               r'восстанов\w*|перенос\w*|выгрузк\w*|загрузк\w*|'
                               r'печатн\w*\s+форм\w*)\b', re.I)
# «Ищу клиентов / лидогенерация» is sales recruitment, not a 1C order. Kwork carries these
# alongside real orders (QA D-5, ids 224/226), so the rule is scoped to that marketplace.
_LEADGEN = re.compile(r'\bпоиск\w*\s+(?:нов\w*\s+)?(?:b2b[-\s]?)?(?:клиент\w*|заказчик\w*|'
                      r'компани\w*|предпринимател\w*|лпр)\b|лидогенерац\w*|'
                      r'генерац\w*\s+лид\w*|привлечен\w*\s+клиент\w*|набор\w*\s+клиент\w*', re.I)
# «1:1 с оригиналом» and «1 с масштабом» are ratios, not the platform: without this the
# loose 1C pattern in core.py hides a 3D-render task from the gate.
_RATIO = re.compile(r'\b\d+\s*[:/]\s*\d+\s*[сc]?\b|\b1\s*[сc]\s+(?:оригинал\w*|масштаб\w*|натуральн\w*)', re.I)
_INFRA = re.compile(r'\b(?:принтер\w*|рдп|rdp|терминальн\w+\s+сервер\w*|сете\w+\s+оборудован\w*|'
                    r'windows\s+server|active\s+directory|виртуализац\w*|диск\w+\s+массив\w*)\b', re.I)
_STUDY = re.compile(r'\b(?:практическ\w+\s+задани\w*|тестов\w+\s+задани\w*|экзамен\w*|'
                    r'контрольн\w+\s+работ\w*|учебн\w*|курсов\w+\s+работ\w*|диплом\w*)\b', re.I)
# A study task is not a client order even when it names a configuration. «Тестовое задание»
# stays out: a paid trial task for a real project is written the same way.
_STUDY_ORDER = re.compile(r'\b(?:практическ\w+\s+задани\w*|контрольн\w+\s+работ\w*|'
                          r'курсов\w+\s+работ\w*|диплом\w*|учебн\w+|экзамен\w*)\b', re.I)
_WORK = re.compile(r'\b(?:разработ|доработ|переработ|внедр|интеграц|обмен|выгруз|загруз|перенос|'
                   r'миграц|настро|исправ|восстанов|обновлен|сопровожд|автоматизац|'
                   r'расширен|обработ|консультац|консультир|обучен|аудит|'
                   r'печатн\w*\s+форм|отч[её]т)\w*', re.I)
_CHEAP = re.compile(r'\b(?:дёшево|дешево|недорого|бюджет\s+ограничен|минимальн\w+\s+бюджет|'
                    r'за\s+минимальн\w+\s+цену)\b', re.I)
_URGENT = re.compile(r'\b(?:срочно|очень\s+срочно|asap|сегодня\s+же)\b', re.I)
_BROKER = re.compile(r'\b(?:посредник\w*|на\s+подряд\s+исполнител\w*|'
                     r'ищу\s+исполнител\w+\s+на\s+постоянн\w+)\b', re.I)
_TERMS = re.compile(r'\b(?:срок\w*|дедлайн|до\s+\d|в\s+течение\s+\d|старт\w*|'
                    r'завершить\s+до|сдать\s+до|готов\w+\s+до)\b', re.I)
_RESULT = re.compile(r'\b(?:нужно|необходимо|требуется|задач\w*|ожидаем|результат\w*|'
                     r'требовани\w*|тз\b|что\s+нужно)\b', re.I)
_STRUCTURE = re.compile(r'(?:^|\s)\d[.)]\s+\S|\n\s*[-•*]\s+\S')


def _text(lead):
    return f"{lead.get('title') or ''} {lead.get('description') or ''}"


def _configs(lead, text):
    """Named configurations, most specific source first."""
    names = lead.get('config_names') or []
    if isinstance(names, str):
        try:
            names = json.loads(names)
        except (TypeError, ValueError):
            names = []
    found = [name for name in names if name]
    if not found:
        found = [name for name, pattern in CONFIG_PATTERNS.items() if re.search(pattern, text, re.I)]
    return found


def _has_platform(lead, text):
    """True when the publication is about the 1C:Enterprise platform, not Bitrix."""
    if lead.get('source') in ONE_C_SOURCES or lead.get('source') == '1clancer':
        return True
    if _configs(lead, text):
        return True
    # Пост Telegram-канала со ссылкой на биржу, которая торгует только заказами 1С, — это
    # заказ по 1С, даже когда во фрагменте поста платформа не названа («Доработка отчета
    # "Доходы и расходы организаций"» + ссылка на infostart). Правило узкое: только для
    # telegram и только для 1С-бирж, чтобы не менять отбор уже собранных источников.
    if lead.get('source') == 'telegram' and origin_is_1c(lead.get('url') or ''):
        return True
    return bool(ONE_C_RE.search(_RATIO.sub(' ', text)))


# ---------------------------------------------------------------------------
# Hard gates
# ---------------------------------------------------------------------------
def gate_of(lead, text=None):
    """Return ``(code, label)`` for the first hard gate the lead fails, else ``('', '')``."""
    text = _text(lead) if text is None else text
    title = lead.get('title') or ''
    found = set()
    if _RESUME.search(text):
        found.add('resume')
    if _OFFER.search(text) or _OFFER.search(title):
        found.add('offer')
    if _STAFF.search(text) and not PROJECT_RE.search(text):
        found.add('staff')
    if _expired(lead):
        found.add('expired')
    # A publication without a source link is a headline, not an order. Demo rows are the one
    # exception: the interface labels them «ДЕМО» and states they are not real orders.
    if not (lead.get('url') or '').strip() and not lead.get('demo'):
        found.add('no_link')
    if not _has_platform(lead, text):
        found.add('not_1c')
    # A website, a mobile app or a low-code flow named as the object of work is not a
    # 1C:Enterprise order, even when the text mentions an exchange with 1C. A 1C mobile
    # artifact (APK from the 1C mobile builder) is the exception: its object is a 1C
    # configuration (QA D-2, id 292).
    mobile = _MOBILE.search(text) and not _MOBILE_1C.search(text)
    if not _configs(lead, text) and (mobile
                                     or (_WEB_WORK.search(title) and not _INTEGRATION.search(title))):
        found.add('not_1c')
    # Setting up a cash register, a printer or an RDP server is equipment work, not a 1C
    # order — unless a configuration is named or the task is an integration with 1C.
    if not _configs(lead, text) and not _INTEGRATION_STRICT.search(text) and (
            _POS.search(text) or _INFRA.search(text)):
        found.add('equipment')
    if _STUDY_ORDER.search(title):
        found.add('study')
    # Recruiting clients for someone else's business is not a 1C order; the rule is scoped
    # to Kwork, where this class of listing is mixed into the order feed (QA D-5).
    if lead.get('source') == 'kwork' and _LEADGEN.search(text):
        found.add('leadgen')
    role = _role(lead, text)
    if role == 'other' and not _explicit_1c_task(lead, text):
        found.add('other_role')
    for code in GATE_ORDER:
        if code in found:
            return code, GATES[code]
    return '', ''


def _explicit_1c_task(lead, text):
    """True when the *title* names a 1C task, not merely a 1C mention.

    The client's role does not cancel the subject: «Доработка «Запрет продажи алкогольной
    продукции. Розница 3.0»» is an order for a 1C developer even though «продажи» looks
    like a sales role (QA D-2). The verb must be in the title: a task verb that appears only
    in the description can describe the client's own work, and «Бухгалтер — 1С-специалист …
    с обменом между ними» is still a job for an accountant, not a development order.
    """
    title = plain_text(lead.get('title') or '')
    return bool(_EXPLICIT_1C_TASK.search(title) and _has_platform(lead, text))


def _role(lead, text):
    """``dev`` when the order is for a 1C developer, ``other`` when the first role is not.

    The first role named in the title decides: «Бухгалтер — 1С-специалист» is a job
    for an accountant, «Нужен 1С-программист со знанием бухгалтерии» is not.
    """
    title = plain_text(lead.get('title') or '')
    dev = _DEV_ROLE.search(title)
    other = _OTHER_ROLE.search(title)
    if dev and (not other or dev.start() <= other.start()):
        return 'dev'
    if other:
        return 'other'
    dev = _DEV_ROLE.search(text)
    other = _OTHER_ROLE.search(text)
    if dev and (not other or dev.start() <= other.start()):
        return 'dev'
    return ''


def _expired(lead, now=None):
    deadline = (lead.get('deadline') or '').strip()
    if not deadline:
        return False
    when = _parse_datetime(deadline)
    return bool(when and when < (now or _now()))


# ---------------------------------------------------------------------------
# Factors
# ---------------------------------------------------------------------------
def _relevance(lead, text):
    """0..100 fit to the team competencies, with a readable detail string."""
    platform = _has_platform(lead, text)
    configs = _configs(lead, text)
    work = bool(_WORK.search(text))
    value = 0
    if platform:
        value += 60
    if configs:
        value += 20
    elif platform:
        value += 8
    if work:
        value += 20
    # Work on a website is not work on the 1C platform, even when 1C is mentioned
    # in passing (an exchange module, a store that «used to talk to 1C»).
    if not configs and (_WEB_WORK.search(lead.get('title') or '')
                        or (_WEB.search(text) and not _INTEGRATION.search(text))):
        value *= .25
    if not configs and _POS.search(text):
        value *= .45
    if _INFRA.search(text) and not configs:
        value *= .5
    if _STUDY.search(text):
        value *= .4
    value = max(0, min(100, round(value)))
    if configs:
        detail = f"1С:{configs[0]}" + (' + доработка' if work else '')
    elif platform:
        detail = '1С' + (' + доработка' if work else ', тип работы не указан')
    else:
        detail = 'нет 1С'
    return value, detail


def _format(lead, text):
    """Format of the engagement; ``None`` when nothing in the publication says."""
    employment = (lead.get('employment') or '').strip()
    if employment and 'фриланс' in employment.casefold():
        return 100, 'разовый заказ'
    project_type = (lead.get('project_type') or '').strip()
    if project_type and 'проект' in project_type.casefold():
        return 100, 'проект / частичная занятость'
    if PROJECT_RE.search(text):
        return 100, 'проект / частичная занятость'
    if _STAFF.search(text):
        return 0, 'полная занятость'
    return None, ''


def _freshness(lead, now=None):
    """Recency bands from the task, with the 72 h … 7 d gap interpolated."""
    hours = published_hours(lead, now)
    if hours is None:
        return None, ''
    if hours < 6:
        return 100, f'свежий — {max(1, round(hours))} ч'
    if hours < 24:
        return 80, f'свежий — {round(hours)} ч'
    if hours < 72:
        return 50, f'{round(hours)} ч назад'
    if hours < 24 * 7:
        return 30, f'{round(hours / 24)} дн назад'
    return 10, f'{round(hours / 24)} дн назад'


def _money(lead):
    """Stated budget or rate; unknown stays unknown and never scores zero."""
    values = [value for value in (lead.get('salary_from'), lead.get('salary_to'))
              if isinstance(value, (int, float)) and value > 0]
    if not values:
        return None, '', None
    budget = max(values)
    if budget >= 100_000:
        value = 100
    elif budget >= 50_000:
        value = 85
    elif budget >= 20_000:
        value = 70
    elif budget >= 10_000:
        value = 55
    else:
        value = 40
    currency = (lead.get('currency') or 'RUB').upper()
    symbol = {'RUB': '₽', 'USD': '$', 'EUR': '€', 'UAH': '₴', 'BYN': 'Br'}.get(currency, currency)
    return value, f'бюджет {int(budget):,} {symbol}'.replace(',', ' '), budget


def _clarity(lead, text):
    """How much of the task is actually written down."""
    description = plain_text(lead.get('description') or '')
    if not description:
        return None, ''
    length = len(description)
    value = 40 if length >= 800 else 30 if length >= 300 else 20 if length >= 120 else 5
    if _configs(lead, text):
        value += 20
    if _TERMS.search(text):
        value += 15
    if _RESULT.search(text):
        value += 15
    if _STRUCTURE.search(lead.get('description') or ''):
        value += 10
    value = min(100, value)
    detail = 'ТЗ описано подробно' if value >= 70 else 'ТЗ краткое' if value >= 40 else 'ТЗ почти нет'
    return value, detail


def _risk(lead, text):
    """Penalty 0..RISK_MAX with the reasons that produced it."""
    penalty = 0
    reasons = []
    if CUSTOM_RE.search(text):
        penalty += 8
        reasons.append('самописная конфигурация')
    if COMPLEX_RE.search(text):
        penalty += 5
        reasons.append('сложная интеграция')
    if _URGENT.search(text) and _CHEAP.search(text):
        penalty += 5
        reasons.append('срочно и дёшево')
    if _BROKER.search(text):
        penalty += 4
        reasons.append('признаки посредника')
    if _STUDY.search(text):
        penalty += 6
        reasons.append('учебное задание')
    if _INFRA.search(text) and not _configs(lead, text):
        penalty += 8
        reasons.append('инфраструктурная задача')
    return -min(RISK_MAX, penalty), reasons


# ---------------------------------------------------------------------------
# Weights
# ---------------------------------------------------------------------------
def weights():
    """Current weights: defaults, overridden by ``RADAR_FEED_WEIGHTS`` or per-factor env.

    The prefix is deliberately different from ``RADAR_RANK_WEIGHT_*`` (which configures the
    dossier-based ``commercial.attractiveness``): both have a factor called «clarity», and one
    variable must not silently change two different formulas.
    """
    current = dict(DEFAULT_WEIGHTS)
    raw = os.getenv('RADAR_FEED_WEIGHTS', '').strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {}
        if isinstance(parsed, dict):
            for key in FACTOR_ORDER:
                try:
                    current[key] = int(parsed[key])
                except (KeyError, TypeError, ValueError):
                    pass
    for key in FACTOR_ORDER:
        current[key] = number('RADAR_FEED_WEIGHT_' + key.upper(), current[key], 0, 100)
    return current


def risk_max():
    return number('RADAR_FEED_RISK_MAX', RISK_MAX, 0, 60)


def fingerprint(current=None):
    """Short, stable digest of the exact numbers, so a change is reproducible."""
    payload = json.dumps({k: int(v) for k, v in (current or weights()).items()},
                         sort_keys=True, separators=(',', ':'))
    return hashlib.sha1(payload.encode('utf-8')).hexdigest()[:10]


def version_label(current=None):
    return f'{VERSION}+r{REVISION}:{fingerprint(current)}'


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def measure(lead, now=None):
    """Everything that does not depend on the weights.

    Split from :func:`combine` so the offline calibration can evaluate hundreds of
    weight sets without re-running the text rules for every one of them.
    """
    now = _as_datetime(now)
    text = _text(lead)
    gate, gate_label = gate_of(lead, text)
    values = {}
    details = {}
    values['relevance'], details['relevance'] = _relevance(lead, text)
    values['format'], details['format'] = _format(lead, text)
    values['freshness'], details['freshness'] = _freshness(lead, now)
    values['money'], details['money'], budget = _money(lead)
    values['clarity'], details['clarity'] = _clarity(lead, text)
    risk, risk_reasons = _risk(lead, text)
    return {'gate': gate, 'gate_label': gate_label, 'gated': bool(gate),
            'values': values, 'details': details, 'risk': risk,
            'risk_detail': '; '.join(risk_reasons),
            'hours': published_hours(lead, now), 'budget': budget}


def combine(measurement, current=None, risk_cap=None):
    """Apply one weight set to a measurement and return the score and its explanation."""
    current = current or weights()
    risk_cap = risk_max() if risk_cap is None else risk_cap
    values = measurement['values']
    details = measurement['details']
    risk = max(-risk_cap, measurement['risk'])
    known = sum(current[key] for key in FACTOR_ORDER if values[key] is not None)
    factors = []
    for key in FACTOR_ORDER:
        value = values[key]
        contribution = round(current[key] * value / known, 1) if value is not None and known else 0.0
        factors.append({'key': key, 'label': FACTOR_LABELS[key], 'weight': current[key],
                        'value': value, 'known': value is not None,
                        'contribution': contribution, 'detail': details[key]})
    factors.append({'key': 'risk', 'label': FACTOR_LABELS['risk'], 'weight': risk_cap,
                    'value': risk, 'known': True, 'contribution': float(risk),
                    'detail': measurement['risk_detail']})
    score = max(0, min(100, round(sum(item['contribution'] for item in factors))))
    return {'version': VERSION, 'fingerprint': fingerprint(current), 'score': score,
            'factors': factors, 'explanation': explanation(factors)}


def urgency(lead, now=None):
    """«Успеть сейчас»: a deadline inside a day with few proposals.

    Delegated to ``radar/reply.py`` so the label on the card and the feed order use one
    rule. ``None`` when the source says nothing about the deadline or competition — an
    unknown is not «not urgent».
    """
    from . import reply
    return reply.urgency(lead, now)


def evaluate(lead, now=None, current=None):
    """Score one publication.

    Returns a mapping with ``score`` (0..100), the gate that excluded it from the
    feed, the per-factor contributions that produced the number and a one-line
    explanation for the interface. ``urgent`` carries the «Успеть сейчас» layer: a
    deadline inside a day with few proposals, which sorts before the score (QA H4).
    """
    measurement = measure(lead, now)
    combined = combine(measurement, current)
    urgent = urgency(lead, now)
    if urgent:
        prefix = f"Успеть сейчас — {urgent['reason']}"
        combined['explanation'] = (f'{prefix}; {combined["explanation"]}'
                                   if combined['explanation'] else prefix)
    return {**measurement, **combined, 'urgent': urgent}


def explanation(factors, limit=4):
    """«1С:УТ + доработка (+30), свежий — 2 ч (+15), бюджет 120 000 ₽ (+15)»."""
    positive = sorted((f for f in factors if f['key'] != 'risk' and f['contribution'] >= 1),
                      key=lambda f: -f['contribution'])[:limit]
    parts = [f"{f['detail']} (+{round(f['contribution'])})" for f in positive]
    risk = next((f for f in factors if f['key'] == 'risk'), None)
    if risk and risk['contribution'] <= -2:
        parts.append(f"риск: {risk['detail']} (−{abs(round(risk['contribution']))})")
    return ', '.join(parts)


def order_key(measurement, combined, lead_id=None, commercial_rank=None, urgent=None):
    """Feed order, identical to the SQL ``ORDER BY`` in ``radar/storage.py``.

    Gate first (excluded leads last), then the «Успеть сейчас» layer, then the explainable
    score, then the two tie-breakers required by the specification — freshness, then
    budget — then the ranking/1 priority for a dossier lead, and finally the row id so the
    order is always deterministic. Urgency is a layer, not a hidden weight: a lead that
    must be answered today is not ranked below a fresher but undated one (QA H4).
    """
    hours = measurement['hours']
    budget = measurement['budget']
    return (0 if measurement['gated'] else 1, 1 if urgent else 0, combined['score'],
            -1 if hours is None else -hours,
            -1 if budget is None else budget,
            -1 if commercial_rank is None else commercial_rank,
            -1 if lead_id is None else int(lead_id))


def sort_key(lead, now=None, current=None):
    """Deterministic feed order: urgency layer, score, then freshness, then budget."""
    measurement = measure(lead, now)
    return order_key(measurement, combine(measurement, current),
                     lead.get('id'), lead.get('commercial_rank'), urgency(lead, now))


def rank(leads, now=None, current=None):
    """Split into ``(feed, audit)``; both sorted by the same deterministic key."""
    feed, audit = [], []
    for lead in leads:
        evaluation = evaluate(lead, now, current)
        item = {**lead, 'ranking': evaluation}
        (audit if evaluation['gated'] else feed).append(item)
    feed.sort(key=lambda item: sort_key(item, now, current), reverse=True)
    audit.sort(key=lambda item: (item['ranking']['gate'], -item['ranking']['score'],
                                 -int(item.get('id') or 0)))
    return feed, audit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _now():
    return datetime.now(timezone.utc)


def _as_datetime(value):
    if value is None:
        return _now()
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    parsed = _parse_datetime(str(value))
    return parsed or _now()


def _parse_datetime(value):
    """ISO 8601 with an optional offset, plus the ``dd.mm.yyyy`` form some feeds use."""
    raw = str(value or '').strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        for pattern in ('%d.%m.%Y', '%Y-%m-%d', '%d.%m.%Y %H:%M'):
            try:
                parsed = datetime.strptime(raw[:len(pattern) + 4].strip(), pattern)
                break
            except ValueError:
                continue
        else:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def published_hours(lead, now=None):
    """Hours since publication; ``None`` when the source gave no usable date."""
    when = _parse_datetime(lead.get('published_at'))
    if not when:
        return None
    delta = (_as_datetime(now) - when).total_seconds() / 3600
    return round(max(0.0, delta), 2)
