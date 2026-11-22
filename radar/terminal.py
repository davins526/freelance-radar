"""Terminal view of the priority feed: ``python main.py --top 10``.

Read-only by design: the command opens the database through ``ReadOnlyStore`` so a quick
morning look can never migrate, rescore or lock the working base. It prints the same
projection the web feed shows (``route='feed'``, order by ``rank_score``) with the stored
explanation, the budget and the link, so it also works over SSH on a server.
"""
from __future__ import annotations

import os
import textwrap
from datetime import datetime

from . import scoring
from .sources import LABELS

CURRENCY = {'RUB': '₽', 'USD': '$', 'EUR': '€', 'KZT': '₸', 'BYN': 'Br', 'UAH': '₴'}
DEFAULT_BASE_URL = 'http://127.0.0.1:8765'
WIDTH = 96


def _money(lead: dict) -> str:
    low, high = lead.get('salary_from'), lead.get('salary_to')
    if not low and not high:
        return ''
    symbol = CURRENCY.get(str(lead.get('currency') or 'RUB').upper(), str(lead.get('currency') or 'RUB'))

    def fmt(value):
        return f'{int(value):,}'.replace(',', ' ')

    if low and high and low != high:
        return f'{fmt(low)}–{fmt(high)} {symbol}'
    return f'{fmt(high or low)} {symbol}'


def _date(value: str) -> str:
    """``2026-11-22T08:15:00+03:00`` → ``22.11``; anything unparsable is passed through."""
    raw = str(value or '').strip()
    if not raw:
        return ''
    try:
        moment = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        return raw[:10]
    return moment.strftime('%d.%m')


def _wrap(label: str, text: str, indent: str = '     ') -> list[str]:
    if not text:
        return []
    body = textwrap.wrap(' '.join(str(text).split()), width=WIDTH - len(indent),
                         initial_indent=indent, subsequent_indent=indent)
    return [body[0].replace(indent, f'{indent}{label}: ', 1), *body[1:]] if body else []


def feed_lines(store, limit: int = 10, *, base_url: str = '') -> list[str]:
    """Return the printable report. ``store`` may be a read-only or a writable store."""
    rows = store.list(route='feed', sort='score', limit=limit, live_only=True,
                      include_duplicates=False)
    totals = store.chat_totals()
    with store.connect() as con:
        demo = con.execute('SELECT COUNT(*) FROM leads WHERE demo=1').fetchone()[0]
    stamp = datetime.now().strftime('%d.%m.%Y %H:%M')
    lines = [f"Radar · лента на {stamp} · {scoring.version_label()}",
             f"в ленте {totals['feed']}, в аудите отбора {totals['gated']}, всего в базе {totals['total']}"
             + (f" (из них демо {demo}, в ленту не попадают)" if demo else '')]
    if not rows:
        lines += ['', 'Лента пуста — показывать нечего.']
        if totals['total'] == 0:
            lines.append('  База пуста: запустите сбор (python main.py --scan-sources-once) '
                         'или добавьте объявление вручную в интерфейсе.')
        elif demo == totals['total']:
            lines.append(f'  В базе только демо-записи ({demo}): интерфейс показывает их с пометкой '
                         'ДЕМО, для работы включите сбор источников (RADAR_MVP_ENABLED=1).')
        elif totals['gated'] + demo >= totals['total']:
            lines.append('  Все записи отсеяны воротами отбора. Причины и ручной возврат — '
                         'во вкладке «Аудит отбора» или: python main.py --top 10 --audit')
        else:
            lines.append('  В ленте нет записей: проверьте фильтры в интерфейсе и настройки сбора.')
        lines.append('  Подробнее: python main.py --quality-report и GET /api/v1/runtime → warnings')
        return lines
    base = (base_url or os.getenv('RADAR_CARD_BASE_URL', '') or DEFAULT_BASE_URL).rstrip('/')
    lines.append('')
    for position, lead in enumerate(rows, 1):
        score = lead.get('rank_score')
        score = f"{int(round(score))}/100" if score is not None else f"н/д (эвристика {lead.get('score')})"
        source = LABELS.get(lead.get('source'), lead.get('source') or '')
        published = _date(lead.get('published_at'))
        meta = ' · '.join(part for part in (source, published) if part)
        title = ' '.join(str(lead.get('title') or '').split())
        lines.append(f"{position:>2}. #{lead['id']}  {score:<9} {meta}")
        lines += textwrap.wrap(title, width=WIDTH, initial_indent='    ',
                               subsequent_indent='    ') or ['    (без названия)']
        details = []
        money = _money(lead)
        if money:
            details.append(f'Бюджет {money}')
        competition = lead.get('competition')
        if competition:
            details.append(f'предложений {competition}')
        if lead.get('deadline'):
            details.append(f'срок {_date(lead["deadline"])}')
        urgent = lead.get('urgent') or {}
        if urgent.get('label'):
            details.append(urgent['label'])
        if details:
            lines.append('    ' + ' · '.join(details))
        ranking = lead.get('ranking') or {}
        lines += _wrap('Почему', ranking.get('explanation') or '')
        if lead.get('url'):
            lines.append(f"    {lead['url']}")
        lines.append(f"    карточка: {base}/?lead={lead['id']}")
        lines.append('')
    if totals['feed'] > len(rows):
        lines.append(f'Показано {len(rows)} из {totals["feed"]}. Больше: python main.py --top 25')
    return lines


def audit_lines(store, limit: int = 10) -> list[str]:
    """Why the rest is not in the feed: per-gate counts plus the closest examples."""
    rows = store.list(route='audit', sort='score', limit=limit)
    totals = store.chat_totals()
    with store.connect() as con:
        counts = {code: count for code, count in con.execute(
            "SELECT rank_gate, COUNT(*) FROM leads WHERE COALESCE(rank_gate,'')<>'' "
            "AND COALESCE(gate_override,0)=0 GROUP BY 1 ORDER BY 2 DESC")}
    lines = [f"Аудит отбора: {totals['gated']} записей вне ленты", '']
    if counts:
        lines.append('по причинам: ' + ', '.join(
            f"{scoring.GATES.get(code, code)} {count}" for code, count in counts.items()))
        lines.append('')
    for lead in rows:
        ranking = lead.get('ranking') or {}
        label = ranking.get('gate_label') or ranking.get('gate') or 'причина не записана'
        score = ranking.get('score')
        score = f'{int(round(score))}/100' if score is not None else '—'
        lines.append(f"#{lead['id']}  {label}  ({score})  "
                     f"{' '.join(str(lead.get('title') or '').split())[:70]}")
    if totals['gated'] > len(rows):
        lines.append('')
        lines.append(f'Показано {len(rows)} из {totals["gated"]}. Все причины — вкладка '
                     '«Аудит отбора» в интерфейсе; лид можно вернуть в ленту из карточки.')
    return lines
