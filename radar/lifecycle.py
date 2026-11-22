"""Lifecycle of a lead: link checks, staleness, archive and a safe physical purge.

Four mechanisms, deliberately kept apart:

* **the state of the listing on the board** (``source_status``: ``active`` / ``closed`` /
  ``expired`` / ``unknown`` / ``unavailable``) — the fate of the publication, never mixed
  with the CRM ``status``, which is our own work with the lead;
* **link checks** — a bounded, fair queue that asks the board whether the card still
  exists. A temporary refusal (403, 429, timeout, DNS, CAPTCHA) is *not* evidence of
  closure: only an explicit marker of the board (a closed/removed card, 404/410 on the
  card, a status in the API) may set ``closed``. A missing publication in the next
  collection window is not evidence either;
* **archive** — the lead leaves the feed, stays readable in the «Архив» view with a
  reason, and is restored by one action. Protected leads (work in progress, favourites,
  ``keep_active``, the audit sample) are never archived automatically;
* **physical purge** — only archived records older than ``RADAR_PURGE_AFTER_DAYS`` with
  no history at all, never without a fresh backup, and only into a compact fingerprint
  row so deduplication and statistics survive the deletion.

Every transition writes one ``lead_events`` row (who / when / what), so the history of a
lead explains both why it left the feed and who brought it back.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import crm
from .settings import flag, number

# `source_status` is the fate of the publication, `archive_reason` the reason it left the
# feed. `status` (CRM) answers a third question and is never written here.
SOURCE_STATUSES = ('active', 'closed', 'expired', 'unknown', 'unavailable')
ARCHIVE_REASONS = {
    'closed': 'Снято заказчиком',
    'expired': 'Истёк срок',
    'stale': 'Устарел',
    'rejected': 'Отклонено',
    'duplicate': 'Дубль',
    'manual': 'Вручную',
    'other': 'Другое',
}
# A lead that is being worked on must never leave the feed on its own: these statuses mean
# the team already invested in it. `keep_active` (the operator's «Закрепить в ленте») and
# `favorite` protect a lead without touching its status. `gate_override` deliberately does
# *not* protect anything: it only returns an audited lead to the feed, and the age policy
# keeps applying to it (owner's clarification У1).
PROTECTED_STATUSES = frozenset({'contacted', 'client', 'considering', 'applied', 'ready'})
# Finished negative histories may be archived — with their whole history kept (У2).
NEGATIVE_STATUSES = frozenset({'failed_interview', 'no_response', 'rejected'})
# The audit sample is negative examples for the ranking tests: never archived, never purged.
# A lead a human returned by hand (`gate_override=1`) is *not* in the audit any more: it is
# in the feed and the age policy keeps applying to it (owner's clarification У1).
AUDIT_LEAD = "(COALESCE(rank_gate,'')<>'' AND COALESCE(gate_override,0)=0)"

LIFECYCLE_COLUMNS = {
    'source_status': "TEXT NOT NULL DEFAULT 'unknown'",
    'last_checked_at': "TEXT NOT NULL DEFAULT ''",
    'closed_at': "TEXT NOT NULL DEFAULT ''",
    'archived_at': "TEXT NOT NULL DEFAULT ''",
    'archive_reason': "TEXT NOT NULL DEFAULT ''",
    # `keep_active` (a.k.a. `archive_override`): only this flag protects a lead from the
    # age policy, and it is set by an explicit «Закрепить в ленте» action.
    'keep_active': 'INTEGER NOT NULL DEFAULT 0',
}

# Events that only describe the lifecycle itself. They are the sole history a purged lead
# may have: everything else (a status change, an interaction, a model verdict, an exposure)
# makes the record undeletable.
SERVICE_EVENTS = frozenset({'created', 'migrated_from_previous_version', 'link_checked',
                            'closed', 'unavailable', 'archived', 'restored',
                            'keep_active_set', 'keep_active_cleared', 'seen_after_archive',
                            'fingerprint_matched'})
# Any row in these tables is history and blocks a physical purge.
HISTORY_TABLES = ('interactions', 'commercial_events', 'processing_jobs', 'publication_versions',
                  'analysis_history', 'ranking_exposures', 'notices',
                  'model_results', 'intelligence_runs')
USER_AGENT = 'RadarProject/0.5.2 (local link check; +https://github.com/)'
MAX_BYTES = 200_000
DEFAULT_TIMEOUT = 8
# An explicit marker of the board. The text is checked on the page title and its beginning,
# so a sidebar link «другие закрытые заказы» does not close a live order.
CLOSED_PATTERNS = (
    r'заказ\s+(?:закрыт|снят|отменен|удален|не\s+найден)',
    r'заказ\s+больше\s+не\s+актуален',
    r'заказчик\s+(?:снял|закрыл|отменил)\s+заказ',
    r'проект\s+(?:закрыт|снят|завершен|отменен|не\s+найден|удален)',
    r'объявлени\w*\s+(?:снято|удалено|закрыто|не\s+найдено|больше\s+не\s+активно)',
    r'вакансия\s+(?:закрыта|снята|не\s+найдена|больше\s+не\s+актуальна)',
    r'этот\s+заказ\s+(?:уже\s+)?(?:закрыт|недоступен)',
    r'предложение\s+больше\s+не\s+актуально',
    r'страница\s+не\s+найдена',
    r'публикация\s+(?:удалена|снята)',
)
# A robot wall is a temporary refusal, not a closure.
BLOCK_PATTERNS = (
    r'подтвердите,?\s+что\s+вы\s+не\s+робот',
    r'проверка\s+браузера',
    r'доступ\s+ограничен',
    r'just\s+a\s+moment',
    r'are\s+you\s+a\s+robot',
    r'\bcaptcha\b',
    r'\brecaptcha\b',
    r'\bhcaptcha\b',
    r'cloudflare',
)


# ---------------------------------------------------------------------------
# Schema (additive, idempotent, no row is touched)
# ---------------------------------------------------------------------------
def setup(con):
    """Add the lifecycle columns and tables; safe to run on every open."""
    columns = {row[1] for row in con.execute('PRAGMA table_info(leads)')}
    for field, definition in LIFECYCLE_COLUMNS.items():
        if field not in columns:
            con.execute(f'ALTER TABLE leads ADD COLUMN {field} {definition}')
    con.execute('CREATE INDEX IF NOT EXISTS idx_leads_archive ON leads(archived_at)')
    con.execute('CREATE INDEX IF NOT EXISTS idx_leads_checked ON leads(last_checked_at)')
    # A purged lead leaves a compact identity behind: source + external id + content hash
    # plus the aggregated outcome. Deduplication and statistics keep working, and a
    # re-published order is recognised instead of being collected as a new one.
    con.execute('''CREATE TABLE IF NOT EXISTS lead_fingerprints (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL, external_id TEXT NOT NULL,
        content_hash TEXT NOT NULL DEFAULT '', canonical_url TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '', published_at TEXT NOT NULL DEFAULT '',
        first_seen TEXT NOT NULL DEFAULT '', last_seen TEXT NOT NULL DEFAULT '',
        closed_at TEXT NOT NULL DEFAULT '', archived_at TEXT NOT NULL DEFAULT '',
        archive_reason TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '',
        source_status TEXT NOT NULL DEFAULT '', events INTEGER NOT NULL DEFAULT 0,
        interactions INTEGER NOT NULL DEFAULT 0, commercial_events INTEGER NOT NULL DEFAULT 0,
        purged_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, actor TEXT NOT NULL DEFAULT 'system',
        UNIQUE(source, external_id)
    )''')
    con.execute('''CREATE TABLE IF NOT EXISTS lifecycle_runs (
        id INTEGER PRIMARY KEY, started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at TEXT, status TEXT NOT NULL DEFAULT 'running',
        summary TEXT NOT NULL DEFAULT '{}'
    )''')


def archive_reason_label(reason):
    return ARCHIVE_REASONS.get(reason or '', '')


def _now(now=None):
    if now is None:
        return crm.utcnow()
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc).isoformat(timespec='seconds') if now.tzinfo else \
            now.replace(tzinfo=timezone.utc).isoformat(timespec='seconds')
    return str(now)


def _guard(store):
    if getattr(store, 'read_only', False):
        raise ValueError('Тестовая учётная запись: только просмотр')


def is_protected(row):
    """True when the age policy must not archive this lead.

    `keep_active`, an active CRM status or a favourite. A negative finished status
    (`rejected`, `no_response`, `failed_interview`) is *not* protection: the owner allowed
    archiving those, with the history kept.
    """
    row = row if isinstance(row, dict) else dict(row)
    if int(row.get('keep_active') or 0):
        return True
    if int(row.get('favorite') or 0):
        return True
    return (row.get('status') or 'new') in PROTECTED_STATUSES


# ---------------------------------------------------------------------------
# Archive and restore
# ---------------------------------------------------------------------------
def archive(store, lead_id, reason, *, actor='user', now=None):
    """Put one lead into the archive with a reason. Idempotent for the same reason."""
    _guard(store)
    if reason not in ARCHIVE_REASONS:
        raise ValueError('Неизвестная причина архивации')
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()
        if not row:
            return None
        if (row['rank_gate'] or '') and not int(row['gate_override'] or 0):
            # The audit sample is the negative examples of the ranking tests: no action of
            # the lifecycle (manual or automatic) may take a lead out of it.
            raise ValueError('Лид из аудита отбора: архив и очистка к нему не применяются')
        return _archive(con, row, reason, actor=actor, now=now)


def _archive(con, row, reason, *, actor='system', now=None):
    lead_id = int(row['id'])
    if (row['archived_at'] or '') and (row['archive_reason'] or '') == reason:
        return {'id': lead_id, 'changed': False, 'reason': reason,
                'archived_at': row['archived_at']}
    stamp = _now(now)
    fields = {'archived_at': stamp, 'archive_reason': reason}
    if reason == 'closed' and not (row['closed_at'] or ''):
        fields['closed_at'] = stamp
        fields['source_status'] = 'closed'
    assignments = ','.join(f'{key}=?' for key in fields)
    con.execute(f'UPDATE leads SET {assignments} WHERE id=?', (*fields.values(), lead_id))
    crm.add_event(con, lead_id, 'archived',
                  {'reason': reason, 'reason_label': archive_reason_label(reason),
                   'source_status': fields.get('source_status', row['source_status'] or 'unknown'),
                   'previous_reason': row['archive_reason'] or ''}, actor)
    return {'id': lead_id, 'changed': True, 'reason': reason, 'archived_at': stamp}


def restore(store, lead_id, *, actor='user', now=None):
    """Return an archived lead to the feed. One action, fully reversible."""
    _guard(store)
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()
        if not row:
            return None
        if not (row['archived_at'] or ''):
            return {'id': int(lead_id), 'changed': False, 'reason': ''}
        previous = row['archive_reason'] or ''
        # A lead restored by hand is the operator asserting it is available again: a stored
        # «closed» would keep the card grey for good, so the state returns to «unknown» and
        # the next link check decides. The old value stays in the event.
        source_status = row['source_status'] or 'unknown'
        con.execute('''UPDATE leads SET archived_at='', archive_reason='', closed_at='',
                       source_status=? WHERE id=?''',
                    ('unknown' if source_status == 'closed' else source_status, lead_id))
        crm.add_event(con, lead_id, 'restored',
                      {'reason': previous, 'reason_label': archive_reason_label(previous),
                       'source_status': source_status}, actor)
        return {'id': int(lead_id), 'changed': True, 'reason': previous}


def set_keep_active(store, lead_id, value, *, actor='user', now=None):
    """«Закрепить в ленте»: the only flag that protects a lead from the age policy."""
    _guard(store)
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT id,demo,keep_active FROM leads WHERE id=?', (lead_id,)).fetchone()
        if not row or row['demo']:
            return None
        wanted = 1 if value else 0
        if int(row['keep_active'] or 0) == wanted:
            return {'id': int(lead_id), 'changed': False, 'keep_active': bool(wanted)}
        con.execute('UPDATE leads SET keep_active=? WHERE id=?', (wanted, lead_id))
        crm.add_event(con, lead_id, 'keep_active_set' if wanted else 'keep_active_cleared',
                      {'keep_active': bool(wanted)}, actor)
        return {'id': int(lead_id), 'changed': True, 'keep_active': bool(wanted)}


# ---------------------------------------------------------------------------
# Link checks
# ---------------------------------------------------------------------------
def fetch_page(url, *, timeout=None):
    """One polite GET. Returns ``{'status', 'body', 'error'}`` and never raises.

    The caller classifies the answer; a network failure is data here, not an exception,
    because a timeout must become ``unavailable`` — never ``closed``.
    """
    timeout = timeout or number('RADAR_LINK_CHECK_TIMEOUT', DEFAULT_TIMEOUT, 2, 60)
    request = Request(url, headers={
        'User-Agent': USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.5',
        'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.5',
    })
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_BYTES)
            charset = (response.headers.get_content_charset() or 'utf-8') if response.headers else 'utf-8'
            try:
                body = raw.decode(charset, 'replace')
            except LookupError:
                body = raw.decode('utf-8', 'replace')
            return {'status': int(response.getcode() or 0), 'body': body, 'error': ''}
    except HTTPError as error:
        try:
            body = error.read(MAX_BYTES).decode('utf-8', 'replace')
        except Exception:  # noqa: BLE001 - the body of an error page is optional
            body = ''
        return {'status': int(error.code or 0), 'body': body, 'error': ''}
    except URLError as error:
        return {'status': 0, 'body': '', 'error': _network_reason(error)}
    except (TimeoutError, OSError, ValueError) as error:
        return {'status': 0, 'body': '', 'error': type(error).__name__}


def _network_reason(error):
    reason = getattr(error, 'reason', error)
    name = type(reason).__name__.lower()
    if isinstance(reason, TimeoutError) or 'timeout' in name:
        return 'истекло время ожидания'
    if 'gaierror' in name or 'name or service' in str(reason).lower():
        return 'не удалось найти сетевой адрес'
    return f'сеть недоступна ({type(reason).__name__})'


def visible_text(body, limit=6000):
    """Title plus the beginning of the visible text, normalised for marker matching."""
    if not body:
        return ''
    stripped = re.sub(r'(?is)<(script|style|noscript|template)[^>]*>.*?</\1>', ' ', body)
    title = re.search(r'(?is)<title[^>]*>(.*?)</title>', stripped)
    plain = re.sub(r'(?s)<[^>]+>', ' ', stripped)
    plain = unescape(plain).casefold().replace('ё', 'е')
    plain = re.sub(r'\s+', ' ', plain).strip()
    head = (unescape(title.group(1)).casefold().replace('ё', 'е') + ' ') if title else ''
    return (head + plain)[:limit]


def _first_match(patterns, text):
    for pattern in patterns:
        found = re.search(pattern, text)
        if found:
            return found.group(0).strip()
    return ''


def classify(answer):
    """Turn one fetch answer into ``source_status`` + a short human reason.

    Only an explicit marker of the board closes a lead. Everything uncertain — a refusal,
    a robot wall, a timeout, an unexpected status — is reported as ``unavailable`` or
    ``unknown``, and the lead stays in the feed.
    """
    status = answer.get('status') or 0
    if answer.get('error'):
        return {'result': 'unavailable', 'http': status or None,
                'reason': str(answer['error'])[:120]}
    if status in (404, 410):
        return {'result': 'closed', 'http': status, 'reason': f'карточка не найдена (HTTP {status})'}
    if status in (401, 403, 429) or status >= 500:
        return {'result': 'unavailable', 'http': status,
                'reason': f'площадка не отдала страницу (HTTP {status})'}
    if status != 200:
        return {'result': 'unknown', 'http': status or None,
                'reason': f'неожиданный ответ HTTP {status or "—"}'}
    text = visible_text(answer.get('body') or '')
    head = text[:2500]
    block = _first_match(BLOCK_PATTERNS, head)
    if block:
        return {'result': 'unavailable', 'http': status,
                'reason': f'страница-заглушка или проверка робота: «{block}»'}
    marker = _first_match(CLOSED_PATTERNS, head)
    if marker:
        return {'result': 'closed', 'http': status, 'reason': f'площадка сообщает: «{marker}»'}
    return {'result': 'active', 'http': status, 'reason': 'объявление на месте'}


def check_url(url, *, fetch=None, timeout=None):
    """Check one link. ``fetch`` is injectable so tests never touch the network."""
    if not url:
        return {'result': 'unknown', 'http': None, 'reason': 'ссылка не указана'}
    fetch = fetch or fetch_page
    try:
        try:
            answer = fetch(url) if timeout is None else fetch(url, timeout=timeout)
        except TypeError:
            # A test double with a single positional argument.
            answer = fetch(url)
    except Exception as error:  # noqa: BLE001 - a broken link is data, not a crash
        return {'result': 'unavailable', 'http': None, 'reason': type(error).__name__}
    if not isinstance(answer, dict):
        return {'result': 'unknown', 'http': None, 'reason': 'неожиданный ответ проверки'}
    return classify(answer)


def check_queue(store, *, hours=None, limit=None, starve_days=None):
    """The fair queue of links to check (owner's clarification У3).

    Order: starving records (not checked for longer than ``RADAR_LINK_CHECK_STARVE_DAYS``)
    first, then never-checked ones, then the most overdue, then everything else. Within a
    group the oldest ``last_checked_at`` goes first, ties are broken by ``id`` so the order
    is reproducible.
    """
    hours = number('RADAR_LINK_CHECK_HOURS', 24, 1, 720) if hours is None else int(hours)
    starve = (number('RADAR_LINK_CHECK_STARVE_DAYS', 14, 1, 365) if starve_days is None
              else int(starve_days))
    limit = number('RADAR_LINK_CHECK_BATCH', 30, 0, 200) if limit is None else int(limit)
    if limit <= 0:
        return []
    with store.connect() as con:
        return [dict(row) for row in con.execute(f'''
            SELECT id,source,url,last_checked_at,source_status,first_seen,published_at
            FROM leads
            WHERE demo=0 AND ({AUDIT_LEAD})=0 AND COALESCE(archived_at,'')=''
              AND COALESCE(url,'')<>''
              AND (COALESCE(last_checked_at,'')=''
                   OR julianday(last_checked_at) <= julianday('now', ?))
            ORDER BY CASE
                WHEN COALESCE(last_checked_at,'')<>''
                     AND julianday(last_checked_at) <= julianday('now', ?) THEN 0
                WHEN COALESCE(last_checked_at,'')='' THEN 1
                ELSE 2 END,
              CASE WHEN COALESCE(last_checked_at,'')='' THEN 0
                   ELSE julianday(last_checked_at) END,
              id
            LIMIT ?''', (f'-{hours} hours', f'-{starve} days', limit))]


def record_check(store, lead_id, outcome, *, actor='system', now=None):
    """Store one check result and its event. Returns the new state of the lead."""
    _guard(store)
    result = outcome.get('result') or 'unknown'
    if result not in SOURCE_STATUSES:
        raise ValueError('Неизвестное состояние объявления')
    stamp = _now(now)
    details = {'result': result, 'http': outcome.get('http'), 'reason': str(outcome.get('reason') or '')[:160]}
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()
        if not row:
            return None
        fields = {'source_status': result, 'last_checked_at': stamp}
        if result == 'closed' and not (row['closed_at'] or ''):
            fields['closed_at'] = stamp
        if result == 'active' and (row['closed_at'] or ''):
            # The card is alive again: the stored closure is no longer true.
            fields['closed_at'] = ''
        assignments = ','.join(f'{key}=?' for key in fields)
        con.execute(f'UPDATE leads SET {assignments} WHERE id=?', (*fields.values(), lead_id))
        crm.add_event(con, lead_id, 'link_checked', details, actor)
        if result == 'closed':
            crm.add_event(con, lead_id, 'closed', details, actor)
        elif result == 'unavailable':
            crm.add_event(con, lead_id, 'unavailable', details, actor)
    return {'id': int(lead_id), 'source_status': result, 'last_checked_at': stamp,
            'closed_at': fields.get('closed_at', row['closed_at'] or '')}


def check_links(store, *, fetch=None, limit=None, pause=None, now=None):
    """Check the next batch of links with a pause between requests.

    ``RADAR_LINK_CHECK_MAX_SECONDS`` bounds the whole batch: a board that stops answering
    must not stretch the morning run to an hour. The remaining links stay in the queue and
    are checked next time — the queue is fair, so nothing is lost. The default is wide
    enough for a full batch of ``RADAR_LINK_CHECK_BATCH`` links at the polite pause: the
    old 120 s stopped after 14 of 17 links (QA D5). The request rate is unchanged.
    """
    _guard(store)
    pause = number('RADAR_LINK_CHECK_PAUSE', 2, 0, 60) if pause is None else pause
    budget = number('RADAR_LINK_CHECK_MAX_SECONDS', 600, 10, 3600)
    batch = check_queue(store, limit=limit)
    report = {'queued': len(batch), 'checked': 0, 'active': 0, 'closed': 0,
              'unavailable': 0, 'unknown': 0, 'errors': 0, 'stopped': '',
              'budget_s': budget, 'remaining': 0}
    started = time.monotonic()
    for index, row in enumerate(batch):
        if index and pause:
            time.sleep(pause)
        if time.monotonic() - started >= budget:
            report['stopped'] = 'time_budget'
            break
        try:
            outcome = check_url(row['url'], fetch=fetch)
            record_check(store, row['id'], outcome, now=now)
        except Exception:  # noqa: BLE001 - one bad card must not stop the batch
            report['errors'] += 1
            continue
        report['checked'] += 1
        report[outcome['result']] = report.get(outcome['result'], 0) + 1
    # «Осталось в очереди» is the honest number behind a partial batch: the next pass
    # continues from here, so a stop is visible instead of being read as «проверено всё».
    report['remaining'] = max(0, len(batch) - report['checked'])
    return report


# ---------------------------------------------------------------------------
# Ageing
# ---------------------------------------------------------------------------
def closed_candidates(store):
    """Leads whose closure the board confirmed and which are still in the feed."""
    with store.connect() as con:
        return [dict(row) for row in con.execute(f'''SELECT * FROM leads WHERE demo=0 AND ({AUDIT_LEAD})=0
            AND COALESCE(archived_at,'')='' AND source_status='closed' ''').fetchall()]


# The age policy is per source (ATLAS decision, QA D4): an order board keeps a publication
# for weeks, a fast freelance feed does not. ``RADAR_ARCHIVE_AFTER_DAYS`` stays the default,
# ``RADAR_ARCHIVE_AFTER_DAYS_<SOURCE>`` overrides one board.
SOURCE_ARCHIVE_DAYS = {'infostart': 30, 'kwork': 14}


def archive_days(source=None, default=None):
    """Days a publication of ``source`` may live before the age policy archives it."""
    fallback = number('RADAR_ARCHIVE_AFTER_DAYS', 7, 1, 365) if default is None else int(default)
    if not source:
        return fallback
    name = 'RADAR_ARCHIVE_AFTER_DAYS_' + re.sub(r'[^A-Z0-9]', '_', str(source).upper())
    return number(name, SOURCE_ARCHIVE_DAYS.get(source, fallback), 1, 365)


def age_days(row):
    """Age of a publication in days, from the query's own ``age_days`` column."""
    try:
        return float(row['age_days'])
    except (KeyError, TypeError, ValueError):
        return None


def stale_candidates(store, *, days=None):
    """Leads older than their own source policy that are still in the feed.

    The age comes from ``published_at``; when the board gives no date, from ``first_seen``.
    An explicit ``days`` (tests, the operator's one-off) overrides the per-source policy.
    """
    default = archive_days(None) if days is None else int(days)
    # The query window is the *widest* policy (the smallest threshold): every lead that any
    # source would archive is fetched, and the per-source limit is applied below.
    span = default if days is not None else min([default, *SOURCE_ARCHIVE_DAYS.values()])

    def limit_of(source):
        return default if days is not None else archive_days(source, default)

    with store.connect() as con:
        rows = [dict(row) for row in con.execute(f'''SELECT *,
            julianday('now') - julianday(COALESCE(NULLIF(published_at,''), first_seen)) AS age_days
            FROM leads WHERE demo=0 AND ({AUDIT_LEAD})=0
            AND COALESCE(archived_at,'')=''
            AND julianday(COALESCE(NULLIF(published_at,''), first_seen)) <= julianday('now', ?)''',
            (f'-{span} days',)).fetchall()]
    return [row for row in rows if (age_days(row) or 0) >= limit_of(row.get('source'))]


def restore_under_policy(store, *, now=None):
    """Return leads archived as «stale» whose age now fits their source's policy.

    The old single 7-day rule archived 75 Infostart orders that live for a month; a policy
    change must bring them back instead of leaving the feed short (ATLAS decision, QA D4).
    Idempotent: a lead that already fits the policy has no ``archived_at`` left to clear.
    """
    _guard(store)
    restored = []
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        rows = [dict(row) for row in con.execute(f'''SELECT *,
            julianday('now') - julianday(COALESCE(NULLIF(published_at,''), first_seen)) AS age_days
            FROM leads WHERE demo=0 AND ({AUDIT_LEAD})=0
            AND COALESCE(archived_at,'')<>'' AND archive_reason='stale' ''').fetchall()]
        for row in rows:
            if is_protected(row):
                continue
            if (age_days(row) or 0) >= archive_days(row.get('source')):
                continue
            con.execute("UPDATE leads SET archived_at='', archive_reason='' WHERE id=?", (row['id'],))
            crm.add_event(con, row['id'], 'restored',
                          {'reason': 'stale', 'reason_label': archive_reason_label('stale'),
                           'trigger': 'archive_policy', 'archive_days': archive_days(row.get('source'))},
                          'system')
            restored.append(int(row['id']))
    return {'restored': len(restored), 'ids': restored[:100]}


def archive_closed(store, *, now=None):
    """Archive leads whose closure the board confirmed; protected leads stay in the feed."""
    _guard(store)
    rows = closed_candidates(store)
    archived, skipped = 0, 0
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        for row in rows:
            current = con.execute('SELECT * FROM leads WHERE id=?', (row['id'],)).fetchone()
            if not current or (current['archived_at'] or ''):
                continue
            if is_protected(current):
                skipped += 1
                continue
            _archive(con, current, 'closed', actor='system', now=now)
            archived += 1
    return {'candidates': len(rows), 'archived': archived, 'skipped_protected': skipped}


def archive_stale(store, *, days=None, now=None):
    """Archive unprocessed leads older than the policy threshold.

    A lead with ``unavailable``/``unknown`` is archived here only by age — never as closed.
    """
    _guard(store)
    rows = stale_candidates(store, days=days)
    days = archive_days(None) if days is None else int(days)
    archived, skipped = 0, 0
    reasons = {}
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        for row in rows:
            current = con.execute('SELECT * FROM leads WHERE id=?', (row['id'],)).fetchone()
            if not current or (current['archived_at'] or ''):
                continue
            if is_protected(current):
                skipped += 1
                continue
            # A finished negative outcome is archived as «отклонено», everything else as
            # «устарел»: the reason in the archive names what actually happened.
            reason = 'rejected' if (current['status'] or '') in NEGATIVE_STATUSES else 'stale'
            _archive(con, current, reason, actor='system', now=now)
            archived += 1
            reasons[reason] = reasons.get(reason, 0) + 1
    return {'candidates': len(rows), 'archived': archived, 'skipped_protected': skipped,
            'reasons': reasons, 'days': days,
            'policy': {source: archive_days(source) for source in ('infostart', 'kwork')}}


# ---------------------------------------------------------------------------
# Physical purge
# ---------------------------------------------------------------------------
def dependencies(con, lead_id):
    """Everything that would be lost with this row, as raw counts.

    Two kinds of rows are counted apart on purpose:

    * **history** — what we did with the lead (interactions, money, model jobs, verdicts,
      non-service events, links to another lead's identity): never deleted;
    * **the machine copy of the publication** — the first ``publication_versions`` snapshot,
      the lead's own ``publication_aliases`` row, its own ``lead_identity`` row. The compact
      fingerprint repeats exactly this data (source, external id, content hash, canonical
      link, title, dates), so it replaces the copy instead of losing it. A *second*
      snapshot or a foreign alias is a real history of changes and blocks the purge.
    """
    found = {}
    for table in HISTORY_TABLES:
        try:
            found[table] = con.execute(f'SELECT COUNT(*) FROM {table} WHERE lead_id=?',
                                       (lead_id,)).fetchone()[0]
        except sqlite3.OperationalError:
            found[table] = 0
    for table, sql, args in (
            ('duplicate_candidates',
             'SELECT COUNT(*) FROM duplicate_candidates WHERE lead_id=? OR candidate_id=?',
             (lead_id, lead_id)),
            ('lead_identity_links',
             'SELECT COUNT(*) FROM lead_identity WHERE master_id=? AND lead_id<>?',
             (lead_id, lead_id)),
            ('publication_aliases',
             'SELECT COUNT(*) FROM publication_aliases WHERE lead_id=? AND NOT (source=? AND external_id=?)',
             (lead_id, None, None)),
    ):
        try:
            if table == 'publication_aliases':
                own = con.execute('SELECT source,external_id FROM leads WHERE id=?', (lead_id,)).fetchone()
                args = (lead_id, own['source'] if own else '', own['external_id'] if own else '')
            found[table] = con.execute(sql, args).fetchone()[0]
        except sqlite3.OperationalError:
            found[table] = 0
    placeholders = ','.join('?' for _ in SERVICE_EVENTS)
    found['other_events'] = con.execute(
        f'SELECT COUNT(*) FROM lead_events WHERE lead_id=? AND type NOT IN ({placeholders})',
        (lead_id, *sorted(SERVICE_EVENTS))).fetchone()[0]
    found['service_events'] = con.execute(
        f'SELECT COUNT(*) FROM lead_events WHERE lead_id=? AND type IN ({placeholders})',
        (lead_id, *sorted(SERVICE_EVENTS))).fetchone()[0]
    return found


def purge_blockers(con, row):
    """Reasons this archived row must not be deleted. Empty list = safe to purge."""
    blockers = []
    if not (row['archived_at'] or ''):
        blockers.append('лид не в архиве')
    if (row['status'] or 'new') not in ('new', 'ready'):
        blockers.append(f"CRM-исход «{row['status']}» — история не удаляется")
    if int(row['keep_active'] or 0):
        blockers.append('закреплён в ленте (keep_active)')
    if (row['rank_gate'] or ''):
        blockers.append('лид из аудита отбора')
    if int(row['demo'] or 0):
        blockers.append('демонстрационная запись')
    counts = dependencies(con, int(row['id']))
    for table, count in counts.items():
        if table in ('service_events',) or not count:
            continue
        if table == 'publication_versions' and count <= 1:
            # The single initial snapshot is the publication itself; the fingerprint
            # repeats it. More than one snapshot is the history of edits.
            continue
        if table == 'publication_versions':
            blockers.append(f'версии публикации: {count} (история изменений)')
            continue
        blockers.append(f'{table}: {count}')
    return blockers


def purge(store, *, backup=None, apply=True, days=None, limit=None, actor='system', now=None):
    """Delete history-free archived rows — only with a fresh backup, only into fingerprints.

    ``apply=False`` is the dry run used by the report and by the CLI preview: nothing is
    deleted and no backup is needed. A real run refuses to start without ``backup``.
    """
    _guard(store)
    days = number('RADAR_PURGE_AFTER_DAYS', 90, 30, 3650) if days is None else int(days)
    with store.connect() as con:
        # Audit leads are listed as candidates so the report can *name* why they stay:
        # «лид из аудита отбора» is a blocker, not a silent skip.
        rows = [dict(row) for row in con.execute(f'''SELECT * FROM leads WHERE demo=0
            AND COALESCE(archived_at,'')<>''
            AND julianday(archived_at) <= julianday('now', ?)
            ORDER BY id''', (f'-{days} days',)).fetchall()]
        eligible, blocked = [], []
        for row in rows:
            reasons = purge_blockers(con, row)
            if reasons:
                blocked.append({'id': int(row['id']), 'source': row['source'],
                                'title': (row['title'] or '')[:120], 'blockers': reasons})
            else:
                eligible.append(row)
    if limit is not None:
        eligible = eligible[:int(limit)]
    report = {'days': days, 'candidates': len(rows), 'eligible': len(eligible),
              'blocked': blocked, 'purged': 0, 'backup': '', 'applied': bool(apply)}
    if not apply:
        report['planned'] = [int(row['id']) for row in eligible]
        return report
    if not eligible:
        return report
    if not backup:
        # Acceptance #5: a physical purge without a backup is impossible, not discouraged.
        raise ValueError('Физическая очистка невозможна без резервной копии: укажите --backup')
    from . import background
    path = background.backup(store, backup)
    report['backup'] = str(path)
    stamp = _now(now)
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        for row in eligible:
            current = con.execute('SELECT * FROM leads WHERE id=?', (row['id'],)).fetchone()
            if not current:
                continue
            # Re-check inside the transaction: the base may have changed while the backup ran.
            if purge_blockers(con, current):
                report['blocked'].append({'id': int(row['id']), 'source': row['source'],
                                          'title': (row['title'] or '')[:120],
                                          'blockers': ['изменилось во время очистки']})
                continue
            counts = dependencies(con, int(row['id']))
            _write_fingerprint(con, current, counts, actor=actor, now=stamp)
            con.execute('DELETE FROM leads WHERE id=?', (int(row['id']),))
            report['purged'] += 1
    return report


def _write_fingerprint(con, row, counts, *, actor='system', now=None):
    con.execute('''INSERT INTO lead_fingerprints(source,external_id,content_hash,canonical_url,
            title,published_at,first_seen,last_seen,closed_at,archived_at,archive_reason,status,
            source_status,events,interactions,commercial_events,purged_at,actor)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(source,external_id) DO UPDATE SET
            content_hash=excluded.content_hash, canonical_url=excluded.canonical_url,
            title=excluded.title, published_at=excluded.published_at,
            last_seen=excluded.last_seen, closed_at=excluded.closed_at,
            archived_at=excluded.archived_at, archive_reason=excluded.archive_reason,
            status=excluded.status, source_status=excluded.source_status,
            events=excluded.events, interactions=excluded.interactions,
            commercial_events=excluded.commercial_events, purged_at=excluded.purged_at,
            actor=excluded.actor''',
        (row['source'], row['external_id'], row['content_hash'] or '',
         _canonical(row['url']), (row['title'] or '')[:300], row['published_at'] or '',
         row['first_seen'] or '', row['last_seen'] or '', row['closed_at'] or '',
         row['archived_at'] or '', row['archive_reason'] or '', row['status'] or '',
         row['source_status'] or 'unknown', counts.get('service_events', 0),
         counts.get('interactions', 0), counts.get('commercial_events', 0),
         _now(now), actor))


def _canonical(url):
    try:
        from .sources import canonical_link
        return canonical_link(url) or ''
    except Exception:  # noqa: BLE001 - a fingerprint must never fail on a strange link
        return str(url or '')[:1000]


def fingerprint(store, *, source='', external_id=''):
    """Look up the compact record a purged lead left behind."""
    with store.connect() as con:
        row = con.execute('SELECT * FROM lead_fingerprints WHERE source=? AND external_id=?',
                          (source, external_id)).fetchone()
        return dict(row) if row else None


def delete_lead(store, lead_id, *, actor='user', now=None):
    """Manual «Удалить окончательно»: only an archived row without any history.

    The compact fingerprint is written first, so the publication stays recognised by
    deduplication even though the row is gone. Returns ``(report, blockers)``.
    """
    _guard(store)
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()
        if not row:
            return None, []
        blockers = purge_blockers(con, row)
        if blockers:
            return None, blockers
        counts = dependencies(con, int(lead_id))
        _write_fingerprint(con, row, counts, actor=actor, now=now)
        con.execute('DELETE FROM leads WHERE id=?', (int(lead_id),))
        return {'id': int(lead_id), 'deleted': True, 'fingerprint': fingerprint_key(row)}, []


def fingerprint_key(row):
    return {'source': row['source'], 'external_id': row['external_id'],
            'content_hash': row['content_hash'] or ''}


# ---------------------------------------------------------------------------
# Queue statistics (for /api/v1/quality and --quality-report)
# ---------------------------------------------------------------------------
def queue_stats(store, *, hours=None, starve_days=None, now=None):
    """How long the queue waits: waiting, overdue, starved, median/max wait per source."""
    hours = number('RADAR_LINK_CHECK_HOURS', 24, 1, 720) if hours is None else int(hours)
    starve = (number('RADAR_LINK_CHECK_STARVE_DAYS', 14, 1, 365) if starve_days is None
              else int(starve_days))
    moment = now or datetime.now(timezone.utc)
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment.replace('Z', '+00:00'))
    with store.connect() as con:
        rows = [dict(row) for row in con.execute(f'''
            SELECT source,url,last_checked_at,source_status,first_seen,published_at
            FROM leads WHERE demo=0 AND ({AUDIT_LEAD})=0 AND COALESCE(archived_at,'')=''
              AND COALESCE(url,'')<>'' ''').fetchall()]
        last_run = con.execute('SELECT * FROM lifecycle_runs ORDER BY id DESC LIMIT 1').fetchone()

    def moment_of(value):
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    waits, overdue, starved, never = [], 0, 0, 0
    per_source = {}
    for row in rows:
        last = moment_of(row['last_checked_at'])
        if last is None:
            never += 1
            start = moment_of(row['published_at']) or moment_of(row['first_seen'])
            waited = (moment - start).total_seconds() / 3600 if start else 0.0
            overdue += 1
        else:
            waited = (moment - last).total_seconds() / 3600
            if waited >= hours:
                overdue += 1
            if waited >= starve * 24:
                starved += 1
        waits.append(max(0.0, waited))
        entry = per_source.setdefault(row['source'], {'source': row['source'], 'waiting': 0,
                                                      'overdue': 0, 'last_checked_at': '',
                                                      'last_success_at': ''})
        entry['waiting'] += 1
        if last is None or waited >= hours:
            entry['overdue'] += 1
        if last and (not entry.get('_checked') or last > entry['_checked']):
            entry['_checked'] = last
            entry['last_checked_at'] = row['last_checked_at']
        if last and row['source_status'] in ('active', 'closed'):
            if not entry.get('_success') or last > entry['_success']:
                entry['_success'] = last
                entry['last_success_at'] = row['last_checked_at']
    waits.sort()
    for entry in per_source.values():
        entry.pop('_checked', None)
        entry.pop('_success', None)

    def quantile(part):
        if not waits:
            return None
        return round(waits[min(len(waits) - 1, int(len(waits) * part))], 1)

    return {
        'waiting': len(rows), 'never_checked': never, 'overdue': overdue,
        'starved': starved, 'starve_days': starve, 'hours': hours,
        'median_wait_hours': quantile(.5), 'max_wait_hours': round(waits[-1], 1) if waits else None,
        'sources': sorted(per_source.values(), key=lambda item: (-item['overdue'], item['source'])),
        'last_run': ({'id': last_run['id'], 'started_at': last_run['started_at'],
                      'finished_at': last_run['finished_at'], 'status': last_run['status'],
                      'summary': json.loads(last_run['summary'] or '{}')} if last_run else None),
    }


# ---------------------------------------------------------------------------
# One lifecycle pass
# ---------------------------------------------------------------------------
def run(store, *, fetch=None, check=True, purge_records=False, backup=None, apply_purge=True,
        now=None, record_run=True, dry_run=False):
    """Link checks → archive by closure/age → (rarely) purge, with one report.

    Idempotent by construction: a checked link is not checked again for
    ``RADAR_LINK_CHECK_HOURS``, an archived lead is not archived twice, and a purge has
    nothing left to delete. A second run on the same day therefore changes nothing.
    ``dry_run`` only counts what a real run would do and writes nothing.
    """
    _guard(store)
    started = crm.utcnow()
    report = {'checked': 0, 'active': 0, 'closed': 0, 'unavailable': 0, 'unknown': 0,
              'errors': 0, 'archived': 0, 'archived_closed': 0, 'archived_stale': 0,
              'skipped_protected': 0, 'purged': 0, 'purge_blocked': 0, 'stop': 'ok'}
    if dry_run:
        # A preview of the same policy, computed with the same predicates.
        closed_rows = closed_candidates(store)
        stale_rows = stale_candidates(store)
        report['dry_run'] = True
        report['would_archive_closed'] = sum(1 for row in closed_rows if not is_protected(row))
        report['would_archive_stale'] = sum(1 for row in stale_rows if not is_protected(row))
        report['skipped_protected'] = sum(1 for row in closed_rows + stale_rows if is_protected(row))
        report['archive_days'] = number('RADAR_ARCHIVE_AFTER_DAYS', 7, 1, 365)
        report['queue'] = queue_stats(store, now=now)
        if purge_records:
            preview = purge(store, apply=False, now=now)
            report['purge_candidates'] = preview['candidates']
            report['purge_eligible'] = preview['eligible']
            report['purge_blocked'] = len(preview['blocked'])
        return report
    if check:
        try:
            checks = check_links(store, fetch=fetch, now=now)
            report.update({key: checks[key] for key in
                           ('checked', 'active', 'closed', 'unavailable', 'unknown', 'errors')})
            if checks.get('stopped'):
                report['check_stopped'] = checks['stopped']
        except Exception as error:  # noqa: BLE001 - a run must report, not crash
            report['stop'] = f'check_failed:{type(error).__name__}'
    # A policy change returns what it now allows *before* anything is archived again.
    policy = restore_under_policy(store, now=now)
    report['restored_by_policy'] = policy['restored']
    closed = archive_closed(store, now=now)
    stale = archive_stale(store, now=now)
    report['archived_closed'] = closed['archived']
    report['archived_stale'] = stale['archived']
    report['archived'] = closed['archived'] + stale['archived']
    report['skipped_protected'] = closed['skipped_protected'] + stale['skipped_protected']
    report['archive_days'] = stale['days']
    if purge_records:
        try:
            purged = purge(store, backup=backup, apply=apply_purge, now=now)
            report['purged'] = purged['purged']
            report['purge_blocked'] = len(purged['blocked'])
            report['purge_candidates'] = purged['candidates']
            if purged.get('backup'):
                report['purge_backup'] = purged['backup']
        except ValueError as error:
            report['purge_error'] = str(error)
            report['stop'] = 'purge_refused'
    if record_run:
        with store.connect() as con:
            cursor = con.execute('''INSERT INTO lifecycle_runs(started_at,finished_at,status,summary)
                VALUES(?,?,'finished',?)''', (started, crm.utcnow(),
                                              json.dumps(report, ensure_ascii=False)))
            report['run_id'] = int(cursor.lastrowid)
            # The run log is diagnostics, not history: keep the last 200 passes only.
            con.execute('''DELETE FROM lifecycle_runs WHERE id <=
                (SELECT MAX(id) FROM lifecycle_runs) - 200''')
    return report
