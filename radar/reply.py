"""Персональный отклик под конкретный заказ — локально, без сети и платных вызовов.

Задача модуля — не «шаблон с подстановкой названия», а текст, который отвечает на
конкретное ТЗ: в чём задача, с какой конфигурацией работать, что непонятно и к какому
сроку/в каком формате исполнитель готов взяться. Поэтому каждое утверждение в отклике
опирается на поле лида (заголовок, описание, конфигурация, бюджет, срок, конкуренция),
а не на общие слова.

Модуль намеренно не импортирует ни ``urllib``, ни ``http``, ни ``socket``: он готовит
текст, но никогда ничего не отправляет. Тест ``tests/test_reply.py`` проверяет это
статически, чтобы «автоматический отклик» нельзя было добавить незаметно.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

# Фразы массовой рассылки. Их отсутствие — измеримое требование приёмки, а не вкусовщина:
# именно по ним заказчик узнаёт копипаст и закрывает диалог.
BANNED = (
    'готов обсудить', 'готова обсудить', 'готов(а) обсудить', 'буду рад', 'буду рада',
    'рассмотрю любые предложения', 'обращайтесь', 'увидел ваше объявление',
    'качественно и в срок', 'в кратчайшие сроки', 'с уважением',
)

CONFIG_NAMES = {
    'БП': '1С:Бухгалтерия', 'УТ': '1С:Управление торговлей', 'ЗУП': '1С:Зарплата и управление персоналом',
    'ERP': '1С:ERP', 'УНФ': '1С:Управление нашей фирмой', 'УПП': '1С:Управление производственным предприятием',
    'РКБ / ЖКХ': '1С:Расчёт квартплаты и бухгалтерия ЖКХ', 'ЖКХ': '1С:Расчёт квартплаты и бухгалтерии',
    'КА': '1С:Комплексная автоматизация', 'ДО': '1С:Документооборот', 'БПМ': '1С:Бухгалтерия предприятия',
}

# Что именно исполнитель делает в этой конфигурации — по ключевым словам ТЗ.
EXPERIENCE = (
    (r'обмен|интеграц|синхрониз|\bapi\b|веб-?сервис|http|выгрузк|загрузк',
     'настраиваю обмены с сайтами и внешними системами через API, HTTP-сервисы и файлы'),
    (r'перенос|миграц|перейти с|переход с|сверк[аи] остатк',
     'переношу данные между конфигурациями со сверкой остатков и сохранением истории'),
    (r'печатн|отч[её]т|макет|форма',
     'дорабатываю печатные формы и отчёты, в том числе внешние'),
    (r'доработ|настро|внедр|автоматиз|участок|учёт|учет',
     'дорабатываю типовые конфигурации под задачи учёта'),
)

# Уточняющие вопросы. Порядок = приоритет: сначала то, что прямо следует из текста ТЗ.
QUESTION_RULES = (
    (r'обмен|интеграц|синхрониз|\bapi\b|веб-?сервис',
     'Какие системы участвуют в обмене и в каком формате передаются данные (API, файлы, COM)?'),
    (r'перенос|миграц|перейти с|переход с',
     'Нужно перенести только справочники и документы или ещё остатки и движения на дату переноса?'),
    (r'печатн|макет|форму',
     'Пришлите, пожалуйста, пример нужной печатной формы или макет, который надо повторить.'),
    (r'тестов|копи[яи] баз|доступ к баз|полигон',
     'Будет ли доступ к тестовой базе или копии рабочей для отладки?'),
    (r'внешн(яя|ей) обработк|расширени',
     'Нужно решение внешней обработкой или расширением конфигурации — обновления должны остаться простыми?'),
)

GENERIC_FALLBACK = (
    'Что считается результатом задачи и как вы будете его принимать?',
    'Какая версия конфигурации и платформы сейчас используется?',
)


def _clean(text) -> str:
    return re.sub(r'\s+', ' ', str(text or '')).strip()


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:] if text else text


def _sentences(text) -> list[str]:
    text = _clean(text)
    if not text:
        return []
    parts = re.split(r'(?<=[.!?])\s+|\s*[•·]\s*|\s*\n+\s*', text)
    return [part.strip(' -—–;:') for part in parts if part and part.strip(' -—–;:')]


def essence(lead: dict, limit: int = 170) -> str:
    """Конкретная суть задачи словами заказчика, а не пересказ заголовка."""
    title = _clean(lead.get('title'))
    for sentence in _sentences(lead.get('description')):
        # Цитата остаётся дословной, но пробелы перед знаками препинания убираем:
        # «по APi ,с 1с» в отклике выглядит как копипаст, а не как речь человека.
        sentence = re.sub(r'\s+([,.;:!?])', r'\1', sentence)
        sentence = re.sub(r'(?<=[^\d\s])([,;])(?=[A-Za-zА-Яа-яЁё])', r'\1 ', sentence)
        if len(sentence) < 24:
            continue
        if title and sentence.casefold() == title.casefold():
            continue
        if sentence.casefold().startswith(title.casefold()) and len(sentence) <= len(title) + 3:
            continue
        if len(sentence) > limit:
            cut = sentence[:limit].rsplit(' ', 1)[0].rstrip(' ,;:—–-')
            sentence = cut + '…'
        return sentence
    return ''


def configs(lead: dict) -> list[str]:
    """Читаемые названия конфигураций без служебного шума."""
    result = []
    for raw in lead.get('config_names') or []:
        name = _clean(raw)
        if not name or name.casefold() in ('1с', '1c', 'не определено'):
            continue
        readable = CONFIG_NAMES.get(name, name)
        if readable not in result:
            result.append(readable)
    return result


def is_one_c(lead: dict) -> bool:
    text = ' '.join([_clean(lead.get('title')), _clean(lead.get('description'))]).casefold()
    return bool(configs(lead)) or bool(re.search(r'1[сc]|бухгалтер|конфигурац', text))


def experience(lead: dict) -> str:
    text = ' '.join([_clean(lead.get('title')), _clean(lead.get('description'))]).casefold()
    work = ''
    for pattern, phrase in EXPERIENCE:
        if re.search(pattern, text):
            work = phrase
            break
    names = configs(lead)
    if names:
        listed = ', '.join(names[:3])
        return f'Работаю с {listed}' + (f' — {work}' if work else ' — доработки и настройка под задачи учёта') + '.'
    if is_one_c(lead):
        return ('Работаю с 1С 8.3: типовые и доработанные конфигурации — '
                + (work or 'доработки, обмены и настройка под задачи учёта') + '.')
    return 'Беру такие задачи лично: разбираюсь в требованиях и довожу до результата без субподряда.'


def questions(lead: dict, limit: int = 2) -> list[str]:
    """1–2 уточнения, выведенные из конкретного ТЗ, а не из общего списка."""
    text = ' '.join([_clean(lead.get('title')), _clean(lead.get('description'))]).casefold()
    found = [question for pattern, question in QUESTION_RULES if re.search(pattern, text)]
    has_budget = bool(lead.get('salary_from') or lead.get('salary_to')) or bool(re.search(r'бюджет|оплат|стоимост', text))
    has_deadline = bool(_clean(lead.get('deadline'))) or bool(re.search(r'срок|дедлайн|до \d', text))
    # Короткое описание — это не «мало вопросов», а отсутствие ТЗ: сначала просим его,
    # иначе любые другие уточнения приходится придумывать.
    if len(_clean(lead.get('description'))) < 90:
        found.insert(0, 'Пришлите, пожалуйста, полное ТЗ или пример ожидаемого результата — так оценю точнее.')
    if not has_budget:
        found.append('Какой бюджет заложен на задачу и удобна ли оплата по этапам?')
    if not has_deadline:
        found.append('К какому сроку нужен результат?')
    if not configs(lead) and is_one_c(lead):
        # Without the configuration the scope cannot be estimated at all: this question goes
        # first, before budget and deadline niceties.
        found.insert(0, 'Уточните конфигурацию и версию платформы — от этого зависит объём доработки.')
    elif configs(lead):
        # The configuration is already in the lead: asking «какая у вас конфигурация» is the
        # template answer the QA flagged (H5). Only the version is genuinely unknown.
        found.append('Какая версия платформы и релиз базы используются сейчас? '
                     'Проверю совместимость доработки.')
    found.append(GENERIC_FALLBACK[0])
    if not configs(lead) and not is_one_c(lead):
        found.append(GENERIC_FALLBACK[1])
    unique = []
    for question in found:
        if question not in unique:
            unique.append(question)
    return unique[:limit]


def parse_moment(value) -> datetime | None:
    """Дата из источника: ISO с зоной, ISO без зоны (считаем UTC) или только дата."""
    raw = _clean(value)
    if not raw:
        return None
    raw = raw.replace('Z', '+00:00')
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        try:
            moment = datetime.strptime(raw[:10], '%Y-%m-%d')
        except ValueError:
            return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def hours_left(deadline, now: datetime | None = None) -> float | None:
    moment = parse_moment(deadline)
    if moment is None:
        return None
    now = now or datetime.now(timezone.utc)
    return round((moment - now).total_seconds() / 3600, 2)


def competition(lead: dict) -> int | None:
    """Число предложений/откликов на заказ: колонка, иначе строка причины источника."""
    value = lead.get('competition')
    if isinstance(value, int) and value >= 0:
        return value
    reasons = lead.get('reasons') or []
    if isinstance(reasons, str):
        # Сырая строка БД хранит причины как JSON-текст. Правило срочности не должно
        # зависеть от того, распаковал ли их вызывающий: иначе пересчёт порядка по
        # существующей базе молча теряет слой «Успеть сейчас» (QA H4).
        try:
            reasons = json.loads(reasons)
        except ValueError:
            reasons = [reasons]
    if not isinstance(reasons, (list, tuple)):
        reasons = [reasons]
    for reason in reasons:
        match = re.search(r'Конкуренция:\s*(\d+)\s*предложен', str(reason))
        if match:
            return int(match.group(1))
    return None


def urgency(lead: dict, now: datetime | None = None, *, hours: float = 24, max_offers: int = 5) -> dict | None:
    """Метка «успеть сейчас»: дедлайн ближе суток и мало предложений.

    Оба условия обязательны. Близкий дедлайн при 40 откликах — уже не шанс, а очередь;
    мало предложений без срока — обычный заказ, спешить некуда.
    """
    left = hours_left(lead.get('deadline'), now)
    offers = competition(lead)
    if left is None or offers is None or left < 0 or left >= hours or offers > max_offers:
        return None
    return {'label': 'Успеть сейчас', 'hours_left': left, 'competition': offers,
            'reason': f'до дедлайна {format_hours(left)}, предложений {offers}'}


def format_hours(hours: float) -> str:
    if hours < 1:
        return f'{max(1, int(round(hours * 60)))} мин'
    if hours < 48:
        return f'{hours:.1f}'.rstrip('0').rstrip('.') + ' ч'
    return f'{int(round(hours / 24))} дн'


def _money(lead: dict) -> str:
    low, high = lead.get('salary_from'), lead.get('salary_to')
    if not low and not high:
        return ''
    def fmt(value):
        return f'{int(value):,}'.replace(',', ' ')
    if low and high and low != high:
        return f'{fmt(low)}–{fmt(high)} ₽'
    return f'{fmt(high or low)} ₽'


def deadline_line(lead: dict, now: datetime | None = None) -> str:
    left = hours_left(lead.get('deadline'), now)
    if left is None:
        return 'Срок: готов начать сразу после согласования, план по этапам дам в первый день.'
    moment = parse_moment(lead.get('deadline'))
    stamp = moment.strftime('%d.%m') if moment else ''
    if left < 0:
        return 'Срок в объявлении уже истёк — уточните, актуальна ли задача, и назовите новый.'
    if left < 48:
        return f'Срок: берусь сегодня, к {stamp} успеваю (в запасе {format_hours(left)}).'
    return f'Срок: к {stamp} успеваю, начинаю в течение одного-двух дней.'


def budget_line(lead: dict) -> str:
    amount = _money(lead)
    if amount:
        return f'Бюджет {amount} устраивает.'
    return 'Бюджет: назовите вилку — разложу работу по этапам и посчитаю каждый.'


def compose(lead: dict, now: datetime | None = None) -> str:
    """Собрать отклик под конкретный заказ. Чистая функция, без сети."""
    title = _clean(lead.get('title')) or 'задача'
    core = essence(lead)
    if core:
        quoted = _lower_first(core).rstrip(' .')
        lead_in = f'По задаче «{title}»: {quoted}.'
    else:
        lead_in = f'По задаче «{title}».'
    asked = questions(lead)
    if len(asked) == 1:
        block = f'Уточню один момент:\n1. {asked[0]}'
    elif asked:
        block = 'Уточню два момента:\n' + '\n'.join(f'{index}. {question}' for index, question in enumerate(asked, 1))
    else:
        block = ''
    tail = ' '.join(part for part in (deadline_line(lead, now), budget_line(lead),
                                      'Формат — проектная работа по договору, оплата по этапам.') if part)
    parts = ['Здравствуйте!', lead_in, experience(lead)]
    if block:
        parts.append(block)
    parts.append(tail)
    return '\n\n'.join(parts)


def lint(text) -> list[str]:
    """Найденные фразы массовой рассылки — для тестов и предупреждения в интерфейсе."""
    lowered = _clean(text).casefold()
    return [phrase for phrase in BANNED if phrase in lowered]
