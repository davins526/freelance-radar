"""Persistent CRM storage, backwards-compatible with v0.2/v0.3."""
from __future__ import annotations
import json
import statistics
from contextlib import contextmanager
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
from radar import crm, dedup, background, lifecycle
from radar import reply as reply_engine
from radar.search import PROJECT_FORMAT, SMALL_PROJECT
from radar.sources import URL_MIRROR_SOURCES, canonical_link, telegram_lead
from radar.settings import flag, number, cloud_allowed, daily_model_limit, estimate_cost
from radar.ai import cloud_configuration
from radar.dossier import commercial
from radar import taskkind
from radar import scoring, intake

JSON_OBJECTS = ('ai_analysis', 'qualification', 'dossier', 'intake',
                'commercial_classification', 'priorities', 'validation')
JSON_FIELDS = ('config_names', 'reasons', 'risks', 'questions', 'rank_factors', *JSON_OBJECTS)


def decode_json(value, key):
    """Stored JSON column as the object a reader expects; a broken value never raises."""
    try:
        return json.loads(value or ('{}' if key in JSON_OBJECTS else '[]'))
    except (ValueError, TypeError):
        return {} if key in JSON_OBJECTS else []


JOB_TIMEOUT = '-10 minutes'
EFFECTIVE_ROUTE = "COALESCE(NULLIF(manual_route,''),route)"
WORK_MODES = {'dev': 'development', 'cons': 'consultation'}
JEV_TASK_KINDS = taskkind.JEV_TASK_KINDS
_DEEP_TASKS = ('development', 'consultation', 'other', 'unclear')
_DEEP_KIND = "CASE WHEN json_valid(dossier) THEN json_extract(dossier, '$.task_category') END"
TASK_KIND = taskkind.TASK_KIND_SQL
MODEL_TASK_KIND = taskkind.MODEL_TASK_KIND_SQL
NO_SIGNAL = "CASE WHEN json_valid(intake) THEN json_extract(intake,'$.decision') END"
# Columns written by the explainable ranking (radar/scoring.py). Additive only: an old
# database keeps every row and simply gets the columns filled on the next open.
RANK_COLUMNS = {'rank_score': 'REAL', 'rank_gate': "TEXT NOT NULL DEFAULT ''",
                'rank_explanation': "TEXT NOT NULL DEFAULT ''",
                'rank_version': "TEXT NOT NULL DEFAULT ''",
                'rank_factors': "TEXT NOT NULL DEFAULT '[]'",
                'ranked_at': "TEXT NOT NULL DEFAULT ''",
                # «Успеть сейчас»: a deadline inside a day with few proposals. Kept apart from
                # the score so it is a visible priority layer, not a hidden weight (QA H4).
                'rank_urgent': 'INTEGER NOT NULL DEFAULT 0'}
# A human decision about one lead, kept apart from the ranking columns on purpose:
# `rescore` rewrites every rank_* field on each pass, so a decision stored there would be
# lost on the next recalculation. `rank_gate` keeps the reason forever, the override only
# records that the operator disagreed with it.
OVERRIDE_COLUMNS = {'gate_override': 'INTEGER NOT NULL DEFAULT 0',
                    'gate_override_at': "TEXT NOT NULL DEFAULT ''"}
# Membership of the two lists is one rule, used by every query (list, counts, chat):
# a lead is in the feed when the gates let it through *or* a human returned it by hand,
# and in the audit when a gate excluded it and no human returned it.
FEED_MEMBER = "(COALESCE(rank_gate,'')='' OR COALESCE(gate_override,0)=1)"
AUDIT_MEMBER = "(COALESCE(rank_gate,'')<>'' AND COALESCE(gate_override,0)=0)"
# The archive is a separate axis from the feed/audit split: an archived lead has left the
# working feed but keeps every field, event and interaction. `archived_at` is the single
# marker, so «в ленте» and «в архиве» can never both be true for one row.
ACTIVE_MEMBER = "COALESCE(archived_at,'')=''"
ARCHIVE_MEMBER = "COALESCE(archived_at,'')<>''"
RANK_REFRESH_MINUTES = 15
# How a CRM action maps onto the ranking outcome that the calibration reads.
STATUS_OUTCOMES = {'applied': 'outreach', 'contacted': 'customer_replied',
                   'failed_interview': 'customer_replied', 'client': 'taken_to_work',
                   'no_response': 'no_response', 'rejected': 'rejected'}
INTERACTION_OUTCOMES = {'proposal': 'outreach', 'message': 'customer_replied',
                        'email': 'customer_replied', 'call': 'customer_replied',
                        'meeting': 'customer_replied'}
COMMERCIAL_OUTCOMES = {'sent': 'outreach', 'response': 'customer_replied', 'won': 'taken_to_work'}


def qualification_ready(lead):
    """True when the current configuration can actually run the ``qualify`` stage.

    Mirrors the guard in ``pipeline.qualify``. A stage that was skipped by configuration
    is only re-queued when the configuration that skipped it has changed — otherwise every
    poll would re-create the same stub and flood the queue with events.
    """
    row = lead if isinstance(lead, dict) else dict(lead)
    return cloud_allowed(row) and flag('RADAR_JEV_ENABLED') and bool(cloud_configuration()[1])


class Store:
    # The preview account opens the database with ``query_only``; every write path checks
    # this flag instead of discovering the restriction through an sqlite error.
    read_only = False

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init()

    @contextmanager
    def connect(self):
        con = sqlite3.connect(self.path, timeout=15)
        try:
            con.row_factory = sqlite3.Row
            con.execute('PRAGMA foreign_keys = ON')
            con.execute('PRAGMA busy_timeout = 15000')
            with con:
                yield con
        finally:
            con.close()

    def init(self):
        with self.connect() as con:
            con.execute('PRAGMA journal_mode=WAL')
            con.execute('BEGIN IMMEDIATE')
            con.execute('''CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL,
                external_id TEXT NOT NULL, title TEXT NOT NULL, employer TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
                published_at TEXT NOT NULL DEFAULT '', salary_from INTEGER, salary_to INTEGER,
                currency TEXT NOT NULL DEFAULT '', employment TEXT NOT NULL DEFAULT '',
                schedule TEXT NOT NULL DEFAULT '', config_names TEXT NOT NULL DEFAULT '[]',
                config_kind TEXT NOT NULL DEFAULT '', project_type TEXT NOT NULL DEFAULT '',
                complexity TEXT NOT NULL DEFAULT '', score INTEGER NOT NULL DEFAULT 0,
                reasons TEXT NOT NULL DEFAULT '[]', risks TEXT NOT NULL DEFAULT '[]',
                questions TEXT NOT NULL DEFAULT '[]', reply TEXT NOT NULL DEFAULT '',
                demo INTEGER NOT NULL DEFAULT 0, favorite INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'new', first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                ai_analysis TEXT NOT NULL DEFAULT '{}', ai_model TEXT NOT NULL DEFAULT '',
                ai_updated TEXT NOT NULL DEFAULT '', UNIQUE(source,external_id)
            )''')
            original = {r[1] for r in con.execute('PRAGMA table_info(leads)')}
            for field, definition in (('ai_analysis', "TEXT NOT NULL DEFAULT '{}'"),
                                      ('ai_model', "TEXT NOT NULL DEFAULT ''"),
                                      ('ai_updated', "TEXT NOT NULL DEFAULT ''"),
                                      ('description_excerpt', 'INTEGER NOT NULL DEFAULT 0'),
                                      # Число предложений/откликов на заказ. Нужно метке
                                      # «успеть сейчас»; NULL = источник не сообщает.
                                      ('competition', 'INTEGER')):
                if field not in original:
                    con.execute(f'ALTER TABLE leads ADD COLUMN {field} {definition}')
            con.execute('CREATE INDEX IF NOT EXISTS idx_leads_score ON leads(score DESC)')
            con.execute('CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status)')
            crm.setup(con)
            dedup.setup(con)
            background.setup(con)
            # Additive: `source_status`, `last_checked_at`, `closed_at`, `archived_at`,
            # `archive_reason`, `keep_active` plus the fingerprint and run-log tables.
            lifecycle.setup(con)
            con.execute('''CREATE TABLE IF NOT EXISTS commercial_events (
                id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, rub_minor INTEGER, minutes INTEGER, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )''')
            self._setup_ranking(con)
            # QA D2: jobs that only the old daily-limit refusal marked `failed` go back to
            # the queue (as `deferred`) on the next open; real failures keep their status.
            self.migrate_quota_failures(con)

    # ------------------------------------------------------------------
    # Explainable ranking: schema, scoring, exposure and outcome trail
    # ------------------------------------------------------------------
    @staticmethod
    def _setup_ranking(con):
        """Add the ranking columns/tables and fill them, without touching existing rows."""
        columns = {r[1] for r in con.execute('PRAGMA table_info(leads)')}
        for field, definition in RANK_COLUMNS.items():
            if field not in columns:
                con.execute(f'ALTER TABLE leads ADD COLUMN {field} {definition}')
        for field, definition in OVERRIDE_COLUMNS.items():
            if field not in columns:
                con.execute(f'ALTER TABLE leads ADD COLUMN {field} {definition}')
        con.execute('''CREATE TABLE IF NOT EXISTS ranking_weights (
            version TEXT PRIMARY KEY, weights TEXT NOT NULL, risk_max INTEGER NOT NULL DEFAULT 20,
            metrics TEXT NOT NULL DEFAULT '{}', source TEXT NOT NULL DEFAULT 'config',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )''')
        # Which leads the feed actually showed, once per weights version: without this the
        # outcome calibration cannot separate «not clicked» from «never displayed».
        con.execute('''CREATE TABLE IF NOT EXISTS ranking_exposures (
            lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
            version TEXT NOT NULL, position INTEGER NOT NULL,
            seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(lead_id, version)
        )''')
        con.execute('CREATE INDEX IF NOT EXISTS idx_leads_rank ON leads(rank_gate, rank_score DESC)')
        current = scoring.weights()
        label = scoring.version_label(current)
        con.execute('INSERT OR IGNORE INTO ranking_weights(version,weights,risk_max,source) VALUES(?,?,?,?)',
                    (label, json.dumps(current, sort_keys=True), scoring.risk_max(), 'config'))
        stale = con.execute('SELECT COUNT(*) FROM leads WHERE COALESCE(rank_version,\'\')<>?',
                            (label,)).fetchone()[0]
        if stale:
            # The rules revision changed: stored intake verdicts may be stale as well.
            Store.refresh_intake(con)
            Store.rescore(con, current=current)

    @staticmethod
    def decoded(row):
        """A stored row as a dict with its JSON columns parsed — the shape the rules expect."""
        out = dict(row)
        for key in JSON_FIELDS:
            out[key] = decode_json(out.get(key), key)
        return out

    @staticmethod
    def rescore(con, now=None, current=None, rows=None):
        """(Re)compute the stored score for every lead, or for the given rows."""
        current = current or scoring.weights()
        label = scoring.version_label(current)
        stamp = crm.utcnow()
        if rows is None:
            rows = [dict(row) for row in con.execute('SELECT * FROM leads')]
        for stored in rows:
            # Score the row in the shape `unpack` gives the interface, not the raw column
            # text: «Успеть сейчас» reads the number of proposals from `reasons`, which a
            # raw row keeps as a JSON string, so an unparsed row silently lost the priority
            # layer on every lead whose offers live only in `reasons` (QA H4).
            row = Store.decoded(stored)
            evaluation = scoring.evaluate(row, now=now, current=current)
            con.execute('''UPDATE leads SET rank_score=?,rank_gate=?,rank_explanation=?,
                           rank_version=?,rank_factors=?,ranked_at=?,rank_urgent=? WHERE id=?''',
                        (evaluation['score'], evaluation['gate'], evaluation['explanation'],
                         label, json.dumps(evaluation['factors'], ensure_ascii=False),
                         stamp, 1 if evaluation.get('urgent') else 0, row['id']))
        return len(rows)

    @staticmethod
    def refresh_intake(con, rows=None):
        """Re-open the `no_signal` decision when the intake rule now sees a signal.

        The decision is written at collection time and never revisited, so a rule fix (the
        1C-exchange origin in QA D-4) left already-collected leads hidden although scoring
        passed them. Only a stored `no_signal` is repaired, and only when a signal is now
        present: the lead becomes eligible for the quota/model stage instead of being
        asserted as «no signal». Idempotent: a second run changes nothing.
        """
        if rows is None:
            rows = [dict(row) for row in con.execute('SELECT * FROM leads')]
        changed = 0
        for row in rows:
            stored = row.get('intake')
            if isinstance(stored, str):
                try:
                    stored = json.loads(stored)
                except ValueError:
                    stored = {}
            if not isinstance(stored, dict):
                stored = {}
            if stored.get('decision') != 'no_signal':
                continue
            hint = intake.signals(row.get('title') or '', row.get('description') or '',
                                  row.get('source') or '', row.get('url') or '')
            if hint['priority'] <= 0:
                continue
            reasons = list(dict.fromkeys([*(stored.get('reasons') or []), *hint['reasons']]))
            payload = {**stored, 'priority': hint['priority'], 'reasons': reasons,
                       'offer': hint['offer'], 'decision': 'scan_quota'}
            con.execute('UPDATE leads SET intake=? WHERE id=?',
                        (json.dumps(payload, ensure_ascii=False), row['id']))
            changed += 1
        return changed

    def _maybe_rescore(self, con):
        """Freshness decays with time, so a score older than the refresh window is redone."""
        if self.read_only:
            return 0
        row = con.execute('SELECT MAX(ranked_at) FROM leads').fetchone()
        newest = row[0] if row else None
        label = scoring.version_label()
        stale = con.execute('SELECT COUNT(*) FROM leads WHERE COALESCE(rank_version,\'\')<>?',
                            (label,)).fetchone()[0]
        if stale:
            # A new rules revision also means the stored intake verdicts may be stale.
            Store.refresh_intake(con)
            return Store.rescore(con)
        if not newest:
            return 0
        try:
            seen = datetime.fromisoformat(str(newest).replace('Z', '+00:00'))
        except ValueError:
            return Store.rescore(con)
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - seen).total_seconds() > RANK_REFRESH_MINUTES * 60:
            return Store.rescore(con)
        return 0

    def record_exposures(self, items, limit=10):
        """Remember the top of the feed once per weights version; returns newly recorded."""
        if not items or self.read_only:
            return 0
        label = scoring.version_label()
        added = 0
        with self.connect() as con:
            for position, lead in enumerate(items[:limit], 1):
                cur = con.execute('INSERT OR IGNORE INTO ranking_exposures(lead_id,version,position) '
                                  'VALUES(?,?,?)', (int(lead['id']), label, position))
                if cur.rowcount:
                    crm.add_event(con, int(lead['id']), 'rank_top10_shown',
                                  {'version': label, 'position': position,
                                   'score': lead.get('rank_score')})
                    added += 1
        return added

    @staticmethod
    def _record_outcome(con, lead_id, outcome, source):
        """One durable event per outcome, carrying the score that was live at the time."""
        if not outcome:
            return
        row = con.execute('SELECT rank_score,rank_version,rank_gate FROM leads WHERE id=?',
                          (lead_id,)).fetchone()
        if not row:
            return
        crm.add_event(con, lead_id, 'rank_outcome',
                      {'outcome': outcome, 'source': source, 'score': row['rank_score'],
                       'version': row['rank_version'], 'gate': row['rank_gate'] or ''})

    def ranking_info(self):
        """State of the ranking for the interface: weights, distribution, gates, outcomes."""
        current = scoring.weights()
        label = scoring.version_label(current)
        with self.connect() as con:
            self._maybe_rescore(con)
            scores = [row[0] for row in con.execute(
                'SELECT rank_score FROM leads WHERE rank_score IS NOT NULL ORDER BY rank_score')]
            gates = dict(con.execute(
                "SELECT rank_gate,COUNT(*) FROM leads WHERE " + AUDIT_MEMBER + " GROUP BY 1"))
            total = con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]
            overridden = con.execute(
                'SELECT COUNT(*) FROM leads WHERE COALESCE(gate_override,0)=1').fetchone()[0]
            outcomes = dict(con.execute('''SELECT json_extract(details,'$.outcome'),COUNT(DISTINCT lead_id)
                FROM lead_events WHERE type='rank_outcome' GROUP BY 1'''))
            exposures = con.execute('SELECT COUNT(*) FROM ranking_exposures WHERE version=?',
                                    (label,)).fetchone()[0]
            history = [{'version': row['version'], 'weights': json.loads(row['weights']),
                        'risk_max': row['risk_max'], 'metrics': json.loads(row['metrics']),
                        'source': row['source'], 'created_at': row['created_at']}
                       for row in con.execute('SELECT * FROM ranking_weights ORDER BY created_at DESC LIMIT 20')]
        def quantile(part):
            return scores[min(len(scores) - 1, int(len(scores) * part))] if scores else None
        answered = sum(count for outcome, count in outcomes.items()
                       if outcome in ('outreach', 'customer_replied', 'taken_to_work'))
        return {
            'version': label, 'formula': scoring.VERSION, 'weights': current,
            'risk_max': scoring.risk_max(), 'weights_history': history,
            'total': total, 'gated': sum(gates.values()), 'overridden': overridden,
            'gates': {code: {'label': scoring.GATES.get(code, code), 'count': count}
                      for code, count in gates.items()},
            'distribution': {'min': scores[0] if scores else None, 'p50': quantile(.5),
                             'p90': quantile(.9), 'max': scores[-1] if scores else None},
            'exposures': exposures, 'outcomes': outcomes,
            'calibration': {'samples': answered, 'need': 100, 'ready': answered >= 100},
        }

    @staticmethod
    def unpack(row: sqlite3.Row | None):
        if row is None:
            return None
        out = Store.decoded(row)
        configs = out.pop('verified_configs')
        out['classification_verified'] = configs is not None
        if configs is not None:
            out['rule_config_names'] = out['config_names']
            out['config_names'] = json.loads(configs)
        out['favorite'] = bool(out.get('favorite'))
        out['demo'] = bool(out.get('demo'))
        out['description_excerpt'] = bool(out.get('description_excerpt'))
        out['automatic_route'] = out['route']
        out['route'] = out['manual_route'] or out['route']
        # The stored explanation travels with the row, so the interface never has to
        # recompute (or guess) why a position was assigned.
        out['ranking'] = {
            'version': out.get('rank_version') or '', 'score': out.get('rank_score'),
            'gate': out.get('rank_gate') or '',
            'gate_label': scoring.GATES.get(out.get('rank_gate') or '', ''),
            'explanation': out.get('rank_explanation') or '',
            'factors': out.get('rank_factors') or [], 'ranked_at': out.get('ranked_at') or '',
            # A human returned this lead to the feed although the gate still says why not.
            'override': bool(out.get('gate_override')),
            'override_at': out.get('gate_override_at') or '',
        }
        # Lifecycle: the fate of the publication and the archive decision travel with the
        # row, so the card can explain both without a second request.
        out['archive'] = {
            'archived': bool(out.get('archived_at')),
            'archived_at': out.get('archived_at') or '',
            'reason': out.get('archive_reason') or '',
            'reason_label': lifecycle.archive_reason_label(out.get('archive_reason') or ''),
            'keep_active': bool(out.get('keep_active')),
            'source_status': out.get('source_status') or 'unknown',
            'last_checked_at': out.get('last_checked_at') or '',
            'closed_at': out.get('closed_at') or '',
        }
        out['keep_active'] = bool(out.get('keep_active'))
        qualification = out['qualification'] if isinstance(out['qualification'], dict) else {}
        # One shared resolver for the API payload and the SQL filters (see radar/taskkind.py).
        out['effective_task_type'], out['task_kind_source'] = taskkind.resolve(
            out['dossier'], qualification, out['task_type'], out['title'], out['description'],
            demo=bool(out.get('demo')))
        # Отклик и метка срочности считаются на чтении. Старые строки в базе хранят
        # шаблонный текст «готов обсудить», и карточка не должна его показывать.
        if not out.get('reply') or reply_engine.lint(out.get('reply')):
            out['reply'] = reply_engine.compose(out)
        out['urgent'] = reply_engine.urgency(out)
        if out['route'] or out['dossier']:
            out['commercial'] = commercial(out)
        return out

    def save(self, lead: dict[str, Any]) -> int:
        return self.upsert(lead)[0]

    def upsert(self, lead: dict[str, Any], *, classify=False, auto_pipeline=False, queued=None) -> tuple[int, str]:
        """Upsert source+external_id, preserving business state; event only on content change."""
        if not lead.get('source') or not lead.get('external_id'):
            raise ValueError('Необходимы source и external_id')
        fields = ['source','external_id','title','employer','description','url','published_at',
                  'salary_from','salary_to','currency','employment','schedule','config_names',
                  'config_kind','project_type','complexity','score','reasons','risks',
                  'questions','reply','demo','employer_id','deadline','competition']
        excerpt = bool(lead.get('description_excerpt'))
        values = [json.dumps(lead.get(k, []), ensure_ascii=False) if k in JSON_FIELDS
                   else lead.get(k, '' if k in ('employer_id','deadline') else None) for k in fields]
        fields.append('description_excerpt')
        values.append(excerpt)
        digest = crm.content_hash(lead)
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            def enqueue(lead_id):
                if auto_pipeline:
                    job = self._queue_pipeline(con, lead_id)
                    if queued is not None and job['created']:
                        queued.append(job['id'])
            prev = con.execute('SELECT * FROM leads WHERE source=? AND external_id=?',
                               (lead['source'],lead['external_id'])).fetchone()
            manual = lead['external_id'].startswith('manual-')
            url = canonical_link(lead.get('url'))
            # An aggregator publishes the same order under its own id and a link to the
            # original board: openradar already holds 11 Kwork projects. For these sources
            # a canonical-link match is the same order, so the row is an alias, not a copy.
            mirror = manual or lead['source'] in URL_MIRROR_SOURCES
            if prev is None and url and not lead.get('demo'):
                con.create_function('canonical_link', 1, canonical_link, deterministic=True)
                prev = con.execute('''SELECT *
                    FROM leads WHERE demo=0 AND url<>'' AND canonical_link(url)=?
                    AND (? OR source='openradar' OR external_id LIKE 'manual-%')
                    ORDER BY (source='openradar' OR external_id LIKE 'manual-%'),id LIMIT 1''',
                    (url, mirror)).fetchone()
            if prev is not None and excerpt and not prev['description_excerpt']:
                self._record_alias(con, lead, prev['id'])
                con.execute('UPDATE leads SET last_seen=CURRENT_TIMESTAMP WHERE id=?', (prev['id'],))
                if classify:
                    self._queue_classification(con, prev['id'])
                if auto_pipeline:
                    enqueue(prev['id'])
                return int(prev['id']), 'existing'
            same_identity = prev is None or (prev['source'], prev['external_id']) == (lead['source'], lead['external_id'])
            if not same_identity and mirror:
                self._record_alias(con, lead, prev['id'])
                con.execute('UPDATE leads SET last_seen=CURRENT_TIMESTAMP WHERE id=?', (prev['id'],))
                if classify:
                    self._queue_classification(con, prev['id'])
                if auto_pipeline:
                    enqueue(prev['id'])
                return int(prev['id']), 'existing'
            org_id = crm.get_or_create_org(con, lead)
            if prev is None:
                placeholders = ','.join('?' for _ in fields)
                cur = con.execute(f'''INSERT INTO leads({','.join(fields)},organization_id,content_hash)
                                    VALUES ({placeholders},?,?)''', values + [org_id, digest])
                lead_id = int(cur.lastrowid)
                crm.add_event(con,lead_id,'created',{'source':lead['source'],'external_id':lead['external_id']})
                if not lead.get('demo'):
                    # A publication that was purged earlier is recognised by its fingerprint
                    # instead of arriving as a brand-new lead: deduplication and statistics
                    # keep the history of that publication.
                    known = con.execute('''SELECT id,source,external_id,purged_at,archive_reason
                        FROM lead_fingerprints WHERE (source=? AND external_id=?)
                        OR (canonical_url<>'' AND canonical_url=?) ORDER BY id LIMIT 1''',
                        (lead['source'], lead['external_id'], url)).fetchone()
                    if known:
                        crm.add_event(con, lead_id, 'fingerprint_matched',
                                      {'fingerprint_id': int(known['id']),
                                       'source': known['source'],
                                       'external_id': known['external_id'],
                                       'purged_at': known['purged_at'],
                                       'archive_reason': known['archive_reason'] or ''})
                outcome = 'added'
            else:
                lead_id = int(prev['id'])
                technical = (not same_identity or prev['content_hash'] != digest
                             or any(prev[k] != (lead.get(k) or '') for k in ('employer_id','employer','employment','schedule'))
                             or bool(prev['description_excerpt']) != excerpt)
                old = crm.publication(dict(prev))
                if not con.execute('SELECT 1 FROM publication_versions WHERE lead_id=? LIMIT 1', (lead_id,)).fetchone():
                    self._snapshot(con, lead_id, old)
                update_fields = [f for f in fields if f != 'reply']
                upvalues = [values[fields.index(k)] for k in update_fields]
                con.execute(f'''UPDATE leads SET {','.join(k+'=?' for k in update_fields)},
                             organization_id=?,content_hash=?,last_seen=CURRENT_TIMESTAMP
                             WHERE id=?''',
                             upvalues + [org_id,digest,lead_id])
                if (prev['archived_at'] or '') and technical:
                    # The publication changed on the board: the order is live again, so it
                    # returns to the feed by itself. A re-collection of the *same* text does
                    # not do this — otherwise an archived lead would bounce in and out of the
                    # feed on every run of the collector.
                    con.execute('''UPDATE leads SET archived_at='',archive_reason='',closed_at='',
                                   source_status='active' WHERE id=?''', (lead_id,))
                    crm.add_event(con, lead_id, 'restored',
                                  {'reason': prev['archive_reason'] or '',
                                   'reason_label': lifecycle.archive_reason_label(prev['archive_reason'] or ''),
                                   'trigger': 'republication'})
                if technical:
                    if prev['ai_analysis'] not in ('', '{}') and not con.execute(
                        'SELECT 1 FROM analysis_history WHERE lead_id=? AND model=? AND result=?',
                        (lead_id, prev['ai_model'], prev['ai_analysis'])).fetchone():
                        self._archive_analysis(con, dict(prev), prev['ai_analysis'], prev['ai_model'])
                    con.execute('''UPDATE leads SET content_revision=content_revision+1,
                        pipeline_state='unprocessed', ai_analysis='{}', ai_model='', ai_updated='',
                        analysis_hash='', draft_text='', task_type='', verified_configs=NULL,
                        qualification='{}', route='', manual_route='', dossier='{}', commercial_rank=NULL,
                        commercial_classification='{}', priorities='{}', validation='{}', reply=? WHERE id=?''', (lead['reply'],lead_id))
                current = self._publication(con, lead_id)
                changed = [key for key in old if current[key] != old[key]]
                if changed:
                    self._snapshot(con, lead_id, current)
                    crm.add_event(con,lead_id,'source_updated' if technical else 'publication_metadata_updated',
                                  {'fields':changed})
                    if not technical and prev['route']:
                        self._update_rank(con,lead_id)
                outcome = 'updated' if changed else 'existing'
            if prev is None:
                self._snapshot(con, lead_id, self._publication(con, lead_id))
            if not lead.get('demo'):
                dedup.record_alias(con, lead, lead_id)
                indexed = dict(con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone())
                master = dedup.index(con, indexed)
                if master is not None:
                    crm.add_event(con, lead_id, 'publication_linked', {'master_id':master})
            if classify:
                self._queue_classification(con, lead_id)
            if isinstance(lead.get('intake'), dict):
                con.execute('UPDATE leads SET intake=? WHERE id=?', (json.dumps(lead['intake'], ensure_ascii=False), lead_id))
            if auto_pipeline:
                enqueue(lead_id)
            # The new row is scored immediately: the feed must never wait for a full pass.
            self.rescore(con, rows=[dict(con.execute('SELECT * FROM leads WHERE id=?',
                                                    (lead_id,)).fetchone())])
        return lead_id, outcome

    @staticmethod
    def _publication(con, lead_id):
        return crm.publication(dict(con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()))

    @staticmethod
    def _record_alias(con, lead, lead_id):
        if lead.get('demo'):
            return
        dedup.record_alias(con, lead, lead_id)
        previous = con.execute('''SELECT payload FROM publication_versions WHERE lead_id=? AND
             json_extract(payload,'$.source')=? AND json_extract(payload,'$.external_id')=? ORDER BY id DESC LIMIT 1''',
             (lead_id, lead['source'], lead['external_id'])).fetchone()
        payload = crm.publication(lead)
        payload['description_excerpt'] = int(bool(payload['description_excerpt']))
        if not previous or json.loads(previous[0]) != payload:
            Store._snapshot(con, lead_id, payload)

    @staticmethod
    def _snapshot(con, lead_id, payload):
        con.execute('INSERT INTO publication_versions(lead_id,payload) VALUES(?,?)',
                    (lead_id, json.dumps(payload, ensure_ascii=False)))

    @staticmethod
    def _archive_analysis(con, lead, result, model):
        con.execute('INSERT INTO analysis_history(lead_id,version_key,model,result) VALUES(?,?,?,?)',
                    (lead['id'], crm.version_key(lead), model, result))

    def versions(self, lead_id):
        with self.connect() as con:
            return {table: [{**dict(row), field: json.loads(row[field])} for row in con.execute(
                f'SELECT * FROM {table} WHERE lead_id=? ORDER BY id DESC LIMIT 100', (lead_id,))]
                    for table, field in (('publication_versions', 'payload'), ('analysis_history', 'result'))}

    @classmethod
    def _update_rank(cls, con, lead_id):
        row = cls.unpack(con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone())
        analysis = row.get('commercial', {})
        priorities = row.get('priorities') or {}
        if analysis.get('expired'):
            rank = 0
        elif priorities.get('overall') is not None and row.get('dossier'):
            rank = priorities['overall']
        else:
            rank = analysis.get('attractiveness') if row.get('dossier') else None
        con.execute('UPDATE leads SET commercial_rank=? WHERE id=?', (rank, lead_id))

    @staticmethod
    def _lead_filter(search='', status='all', config='all', only_fav=False, *, source='all', project_only=False,
                     small_only=False, format_filter='', task_type='all', work_mode='all', route=None,
                     include_duplicates=True, live_only=False, gate='', archive_reason=''):
        conditions=[]; args=[]
        if route == 'archive':
            # The archive is its own list: reason is shown next to every row, and the feed
            # never shows an archived lead.
            conditions.append(ARCHIVE_MEMBER)
            if archive_reason:
                conditions.append('archive_reason=?'); args.append(archive_reason)
        elif route in ('KEEP', 'REVIEW', 'REJECT'):
            conditions.append(f'{EFFECTIVE_ROUTE}=?'); args.append(route)
        elif route == 'intake':
            conditions.append(f"{NO_SIGNAL}='no_signal'")
        elif route == 'audit':
            # Everything the hard gates kept out of the feed, with the reason preserved.
            # A lead a human returned to the feed is not in the audit any more.
            conditions.append(AUDIT_MEMBER)
            if gate:
                conditions.append('rank_gate=?'); args.append(gate)
        elif route == 'feed':
            conditions.append(f"{EFFECTIVE_ROUTE}<>'REJECT'")
            conditions.append(FEED_MEMBER)
            if flag('RADAR_MVP_ENABLED'):
                # A hand-restored lead is the operator asserting there *is* a signal: the
                # intake verdict was written at collection time and never revisited, so
                # without this exception 161 of the 193 audited leads would leave the audit
                # and still not appear in the feed.
                conditions.append(f"(COALESCE({NO_SIGNAL},'')<>'no_signal' OR {EFFECTIVE_ROUTE}<>''"
                                  " OR COALESCE(gate_override,0)=1)")
        # Every working view (feed, decisions, audit, intake) shows live leads only; the
        # archive is reached through its own filter. An explicit `route=None` (export,
        # internal lookups) keeps the whole base, archived rows included.
        if route is not None and route != 'archive':
            conditions.append(ACTIVE_MEMBER)
        if not include_duplicates and source == 'all':
            conditions.append('''NOT EXISTS(SELECT 1 FROM lead_identity i JOIN leads m ON m.id=i.master_id
                WHERE i.lead_id=leads.id AND i.master_id<>i.lead_id
                AND (COALESCE(NULLIF(m.manual_route,''),m.route)=COALESCE(NULLIF(leads.manual_route,''),leads.route)
                OR (COALESCE(NULLIF(m.manual_route,''),m.route)<>'REJECT' AND COALESCE(NULLIF(leads.manual_route,''),leads.route)=''))
                AND (m.pipeline_state='ready' OR leads.pipeline_state<>'ready'))''')
        if live_only:
            conditions.append('demo=0')
        if search.strip():
            conditions.append('(instr(fold(title), ?) OR instr(fold(employer), ?) OR instr(fold(description), ?))')
            q = search.strip()[:120].casefold().replace('ё', 'е')
            args += [q,q,q]
        if status in crm.STATUSES:
            conditions.append('status=?');args.append(status)
        elif status == 'promising':
            # «Перспективные» follows the explainable score, not the old heuristic, and never
            # includes a lead the hard gates kept out of the feed.
            conditions.append(f"COALESCE(rank_gate,'')='' AND ({EFFECTIVE_ROUTE}='KEEP' "
                              f"OR COALESCE(rank_score,score)>=60)")
        elif status == 'contacts':
            conditions.append("(status IN ('contacted','client','failed_interview','no_response','applied') OR EXISTS ("
                              "SELECT 1 FROM interactions WHERE lead_id=leads.id AND kind<>'note'))")
        if config!='all':
            conditions.append("EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(COALESCE(verified_configs,config_names)) THEN COALESCE(verified_configs,config_names) ELSE '[]' END) WHERE value=?)")
            args.append(config)
        if task_type != 'all':
            # `pending` means "no model verdict yet", so the local rule is excluded there.
            # `untyped` is the opposite corner: neither a model verdict nor a rule signal —
            # the lead is in the feed, and the list must be able to show exactly those rows
            # instead of leaving 27 of them out of every counter (QA M1).
            if task_type == 'pending':
                conditions.append(f"({MODEL_TASK_KIND}) IN ('','unclear')")
            elif task_type == 'untyped':
                conditions.append(f"({TASK_KIND})=''")
            else:
                conditions.append(f"({TASK_KIND})=?")
                args.append(task_type)
        if work_mode == 'untyped':
            conditions.append(f"({TASK_KIND})=''")
        elif work_mode != 'all':
            conditions.append(f'({TASK_KIND})=?'); args.append(WORK_MODES[work_mode])
        if only_fav:
            conditions.append('favorite=1')
        if source != 'all':
            conditions.append('source=?');args.append(source)
        if project_only or small_only:
            conditions.append('project_type=?');args.append(PROJECT_FORMAT)
        if small_only:
            conditions.append('complexity=?');args.append(SMALL_PROJECT)
        if format_filter == 'orders':
            conditions.append("employment='Фриланс-заказ'")
        elif format_filter == 'project_jobs':
            conditions.append("source IN ('hh','superjob','habr_career') AND project_type=?")
            args.append(PROJECT_FORMAT)
        elif format_filter == 'other_jobs':
            conditions.append("source IN ('hh','superjob','habr_career') AND project_type<>?")
            args.append(PROJECT_FORMAT)
        return (' WHERE ' + ' AND '.join(conditions) if conditions else ''), args

    @staticmethod
    def _fold(con):
        con.create_function('fold', 1, lambda value: value.casefold().replace('ё', 'е'))
        # Registered on every connection: the SQL filters and Store.unpack must agree.
        con.create_function('task_kind', 7, taskkind.sql, deterministic=True)

    def chat_totals(self):
        """Three counts behind the chat's empty-selection explanation (read-only).

        ``total`` is the whole base, ``gated`` what the hard gates kept out of the feed and
        ``feed`` what the chat is allowed to look at. They let the answer say «в базе 337,
        в ленте 195» instead of the misleading «лидов нет».
        """
        with self.connect() as con:
            self._fold(con)
            where, args = self._lead_filter(route='feed', live_only=True, include_duplicates=False)
            total = con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]
            gated = con.execute('SELECT COUNT(*) FROM leads WHERE ' + AUDIT_MEMBER).fetchone()[0]
            feed = con.execute('SELECT COUNT(*) FROM leads' + where, args).fetchone()[0]
        return {'total': total, 'gated': gated, 'feed': feed}

    def feed_counts(self, status='all', work_mode='all', **filters):
        where, args = self._lead_filter(status=status, **filters)
        summary_where, summary_args = self._lead_filter(work_mode=work_mode, **filters)
        # Under the «Без оценки ИИ» filter the response is a model-verdict view, so the mode
        # counters must not claim rows whose type comes from the local rule (QA L1).
        kind_sql = MODEL_TASK_KIND if filters.get('task_type') == 'pending' else TASK_KIND
        # Leads whose work kind comes from the local rule are reported separately, never
        # mixed into a count that the interface presents as a model verdict.
        rule_where = (where + ' AND ' if where else ' WHERE ') + f"({MODEL_TASK_KIND})=''"
        with self.connect() as con:
            self._fold(con)
            modes = dict(con.execute(f'SELECT ({kind_sql}),COUNT(*) FROM leads{where} GROUP BY 1', args).fetchall())
            preliminary = dict(con.execute(
                f'SELECT ({kind_sql}),COUNT(*) FROM leads{rule_where} GROUP BY 1', args).fetchall())
            row = con.execute(f'''SELECT COUNT(*) total, COALESCE(SUM(COALESCE(rank_gate,'')='' AND
                ({EFFECTIVE_ROUTE}='KEEP' OR COALESCE(rank_score,score)>=60)),0) promising,
                COALESCE(SUM(project_type=?),0) projects, COALESCE(SUM(demo=1),0) demo
                FROM leads{summary_where}''', (PROJECT_FORMAT, *summary_args)).fetchone()
        counts = {name: modes.get(kind, 0) for name, kind in WORK_MODES.items()}
        # Rows with neither a verdict nor a rule signal are a real bucket, not a gap: the
        # operator must be able to open them and see why they are untyped (QA M1). It is
        # reported next to `modes`, not inside it: `modes` is the DEV/CONS contract.
        return {**dict(row), 'modes': counts,
                'modes_preliminary': {name: preliminary.get(kind, 0) for name, kind in WORK_MODES.items()},
                'untyped': modes.get('', 0), 'untyped_preliminary': preliminary.get('', 0),
                'matched': counts.get(work_mode, modes.get('', 0)) if work_mode != 'all' else sum(modes.values())}

    def list(self, search='', status='all', config='all', sort='score', only_fav=False, *, limit=500, offset=0, **filters):
        where, args = self._lead_filter(search, status, config, only_fav, **filters)
        published = "julianday(CASE WHEN substr(published_at,-5,1) IN ('+','-') THEN substr(published_at,1,length(published_at)-2)||':'||substr(published_at,-2) ELSE published_at END)"
        # Deterministic feed order: gate, «Успеть сейчас», explainable score, then freshness,
        # then budget. The previous heuristic `score` remains the fallback for rows scored by
        # an older database that has not been rescored yet.
        ranked = (f"CASE WHEN {FEED_MEMBER} THEN 0 ELSE 1 END,"
                  f"COALESCE(rank_urgent,0) DESC,"
                  f"COALESCE(rank_score,score) DESC,{published} DESC,"
                  f"COALESCE(salary_to,salary_from,0) DESC,COALESCE(commercial_rank,-1) DESC,id DESC")
        order = {'score': ranked, 'newest': f'{published} DESC,id DESC',
                 'oldest': f'{published} IS NULL,{published},id'}.get(sort, ranked)
        with self.connect() as con:
            self._fold(con)
            if sort == 'score':
                self._maybe_rescore(con)
            rows=con.execute('SELECT * FROM leads'+where+
                             ' ORDER BY '+order+' LIMIT ? OFFSET ?', (*args, -1 if limit is None else limit, offset)).fetchall()
        return [self.unpack(r) for r in rows]

    def get(self,lead_id:int):
        with self.connect() as con:
            return self.unpack(con.execute('SELECT * FROM leads WHERE id=?',(lead_id,)).fetchone())

    def find_by_title(self, title):
        """Lookup used by the offline evaluation harness; titles are exact."""
        with self.connect() as con:
            row = con.execute('SELECT * FROM leads WHERE title=? ORDER BY id DESC LIMIT 1', (title,)).fetchone()
            return self.unpack(row) if row else None

    def provenance(self, lead_id):
        with self.connect() as con:
            master = con.execute('SELECT master_id FROM lead_identity WHERE lead_id=?', (lead_id,)).fetchone()
            master_id = master[0] if master else lead_id
            rows = con.execute('''SELECT id,source,external_id,url,published_at FROM leads WHERE id=? OR id IN
                (SELECT lead_id FROM lead_identity WHERE master_id=?) ORDER BY id''', (master_id,master_id)).fetchall()
            sources = {(row['source'],row['external_id']):dict(row) for row in rows}
            for row in con.execute('''SELECT DISTINCT a.source,a.external_id,a.lead_id FROM publication_aliases a
                 WHERE a.lead_id=? OR a.lead_id IN (SELECT lead_id FROM lead_identity WHERE master_id=?)''', (master_id,master_id)):
                key = (row['source'], row['external_id'])
                if key not in sources:
                    payload = con.execute('''SELECT payload FROM publication_versions WHERE lead_id=? AND
                       json_extract(payload,'$.source')=? AND json_extract(payload,'$.external_id')=? ORDER BY id DESC LIMIT 1''',
                       (row['lead_id'],*key)).fetchone()
                    item = json.loads(payload[0]) if payload else {}
                    sources[key] = {'id':row['lead_id'], 'source':key[0], 'external_id':key[1], 'url':item.get('url'), 'published_at':item.get('published_at')}
            candidates = con.execute('''SELECT CASE WHEN lead_id=? THEN candidate_id ELSE lead_id END AS id,reason
                       FROM duplicate_candidates WHERE lead_id=? OR candidate_id=? LIMIT 20''', (lead_id,lead_id,lead_id)).fetchall()
            return {'master_id':master_id, 'publications':list(sources.values()), 'duplicate_candidates':[dict(r) for r in candidates]}

    def modify(self,lead_id,field,value):
        if field not in ('status','favorite'):
            raise ValueError('Неизвестное поле')
        if field == 'status' and value not in crm.STATUSES:
            raise ValueError('Недопустимый статус')
        with self.connect() as con:
            old = con.execute('SELECT status,favorite FROM leads WHERE id=?',(lead_id,)).fetchone()
            if not old: return False
            if old[field] == value: return True
            con.execute(f'UPDATE leads SET {field}=? WHERE id=?',(value,lead_id))
            crm.add_event(con,lead_id,'status_changed' if field=='status' else 'favorite_changed',
                          {'old':old[field],'new':value},'user')
            if field == 'status':
                # A status change is the strongest outcome signal the CRM records.
                self._record_outcome(con, lead_id, STATUS_OUTCOMES.get(value, ''), 'status')
            return True

    @staticmethod
    def write_analysis(con,lead_id,analysis,model):
        current=con.execute('SELECT * FROM leads WHERE id=?',(lead_id,)).fetchone()
        if not current:
            return False
        encoded = json.dumps(analysis,ensure_ascii=False)
        Store._archive_analysis(con, dict(current), encoded, model)
        con.execute('''UPDATE leads SET ai_analysis=?,ai_model=?,ai_updated=CURRENT_TIMESTAMP,
               analysis_hash=? WHERE id=?''',
               (encoded,model,current['content_hash'],lead_id))
        crm.add_event(con,lead_id,'analysis_completed',{'model':model})
        return True

    def save_analysis(self,lead_id,analysis,model,expected_version):
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            lead=con.execute('SELECT * FROM leads WHERE id=?',(lead_id,)).fetchone()
            if not lead or not crm.matches_version(expected_version,dict(lead)):
                return False
            return self.write_analysis(con,lead_id,analysis,model)

    @staticmethod
    def write_draft(con,lead_id,draft,model):
        con.execute('UPDATE leads SET draft_text=? WHERE id=?',(draft[:8000],lead_id))
        crm.add_event(con,lead_id,'draft_prepared',{'model':model})

    @staticmethod
    def write_enrichment(con,lead,employer_data,skip_details):
        if not employer_data:
            crm.add_event(con,lead['id'],'enrichment_skipped',skip_details)
            return
        Store.write_employer(con,lead,employer_data)

    def organization(self,org_id):
        with self.connect() as con:
            row=con.execute('SELECT * FROM organizations WHERE id=?',(org_id,)).fetchone()
            if not row:
                return None
            return {**dict(row), 'facts': [{**dict(f), 'value':json.loads(f['value'])} for f in con.execute(
                'SELECT field,value,source_url,verifier,verified_at FROM organization_facts WHERE organization_id=?', (org_id,))]}

    def cached_employer(self, org_id):
        with self.connect() as con:
            facts = con.execute('''SELECT field,value,source_url FROM organization_facts WHERE organization_id=? AND
                julianday(verified_at) >= julianday('now',?) AND verifier='hh' ''',
                (org_id, f'-{number("RADAR_ENRICH_TTL_HOURS", 168, 1, 720)} hours')).fetchall()
            if not facts:
                return None
            values = {row['field']: json.loads(row['value']) for row in facts}
            return {'name':values.get('name',''), 'site_url':values.get('website',''),
                    'alternate_url':facts[0]['source_url']}

    def set_organization(self,org_id,updates):
        allowed={'inn','okved','sector','revenue','revenue_year','website','source_url'}
        if not updates or set(updates)-allowed:
            raise ValueError('Недопустимые поля организации')
        if 'inn' in updates and updates['inn'] and not crm.valid_inn(updates['inn']):
            raise ValueError('ИНН не прошёл проверку контрольного числа')
        if any(k in updates for k in ('inn','revenue','okved')) and not updates.get('source_url'):
            raise ValueError('Для ИНН, выручки и ОКВЭД укажите ссылку на источник')
        for k,v in updates.items():
            if isinstance(v,str) and len(v)>1500: raise ValueError('Слишком длинное значение')
        if 'revenue' in updates and updates['revenue'] is not None and (not isinstance(updates['revenue'],int) or updates['revenue']<0):
            raise ValueError('Выручка должна быть целым неотрицательным числом')
        if 'revenue_year' in updates and updates['revenue_year'] is not None and (not isinstance(updates['revenue_year'],int) or not 2000<=updates['revenue_year']<=2100):
            raise ValueError('Некорректный отчётный год')
        with self.connect() as con:
            existing=con.execute('SELECT id FROM organizations WHERE id=?',(org_id,)).fetchone()
            if not existing:return False
            # Verified INN may link two previously distinct company cards to the same legal entity.
            if updates.get('inn'):
                same=con.execute('SELECT id FROM organizations WHERE inn=? AND id<>?',
                                 (updates['inn'],org_id)).fetchone()
                if same:
                    canonical=int(same['id'])
                    source=con.execute('SELECT identity_key FROM organizations WHERE id=?',(org_id,)).fetchone()
                    con.execute('INSERT OR REPLACE INTO organization_aliases(identity_key,organization_id) VALUES(?,?)',
                                (source['identity_key'],canonical))
                    con.execute('UPDATE organization_aliases SET organization_id=? WHERE organization_id=?',
                                (canonical,org_id))
                    moved=con.execute('SELECT id FROM leads WHERE organization_id=?',(org_id,)).fetchall()
                    con.execute('UPDATE leads SET organization_id=? WHERE organization_id=?',(canonical,org_id))
                    con.execute('''INSERT OR IGNORE INTO organization_facts
                        SELECT ?,field,value,source_url,verifier,verified_at FROM organization_facts WHERE organization_id=?''', (canonical,org_id))
                    con.execute('DELETE FROM organizations WHERE id=?',(org_id,))
                    for lead in moved:
                        crm.add_event(con,lead['id'],'organization_merged',{'canonical_id':canonical,'inn':updates['inn']},'user')
                    org_id=canonical
            cols=list(updates)
            con.execute('UPDATE organizations SET '+','.join(k+'=?' for k in cols)+
                        ",verified_at=?, enriched_at=? WHERE id=?",
                        [*updates.values(),crm.utcnow(),crm.utcnow(),org_id])
            self._organization_facts(con,org_id,updates,'manual',updates.get('source_url') or '')
            for lead in con.execute('SELECT id FROM leads WHERE organization_id=?',(org_id,)).fetchall():
                crm.add_event(con,lead['id'],'organization_verified',{'updated_fields':cols},'user')
            return org_id

    @staticmethod
    def _organization_facts(con, org_id, fields, verifier, url):
        for key, value in fields.items():
            if key == 'source_url':
                continue
            if value is None or value == '':
                con.execute('DELETE FROM organization_facts WHERE organization_id=? AND field=? AND verifier=?', (org_id,key,verifier))
                continue
            con.execute('''INSERT INTO organization_facts VALUES(?,?,?,?,?,?)
                ON CONFLICT(organization_id,field,verifier) DO UPDATE SET value=excluded.value,
                source_url=excluded.source_url,verified_at=excluded.verified_at''',
                (org_id,key,json.dumps(value,ensure_ascii=False),url,verifier,crm.utcnow()))

    @staticmethod
    def write_employer(con,lead,employer_data):
        """Only persist fields actually returned by official HH employer endpoint."""
        website=str(employer_data.get('site_url') or '')[:500]
        hh_url=str(employer_data.get('alternate_url') or '')[:1000]
        name=str(employer_data.get('name') or '')[:300]
        con.execute('''UPDATE organizations SET name=CASE WHEN ?<>'' THEN ? ELSE name END,
            website=CASE WHEN ?<>'' THEN ? ELSE website END,
            source_url=CASE WHEN source_url='' THEN ? ELSE source_url END,
            enriched_at=CURRENT_TIMESTAMP WHERE id=?''',
            (name,name,website,website,hh_url,lead['organization_id']))
        facts = {key:value for key,value in (('name',name),('website',website)) if value}
        Store._organization_facts(con,lead['organization_id'],facts,'hh',hh_url or f"https://api.hh.ru/employers/{lead['employer_id']}")
        crm.add_event(con,lead['id'],'employer_enriched',{'source':'hh','fields':list(facts)})

    def add_interaction(self,lead_id,kind,note):
        if kind not in ('note','message','call','meeting','email','proposal','other'):
            raise ValueError('Неизвестный тип взаимодействия')
        if not isinstance(note,str) or not 1<=len(note.strip())<=4000:
            raise ValueError('Заметка должна содержать от 1 до 4000 символов')
        with self.connect() as con:
            if not con.execute('SELECT id FROM leads WHERE id=?',(lead_id,)).fetchone():return None
            cur=con.execute('INSERT INTO interactions(lead_id,kind,note) VALUES(?,?,?)',
                            (lead_id,kind,note.strip()))
            crm.add_event(con,lead_id,'interaction_added',{'kind':kind,'note':note.strip()[:500]},'user')
            self._record_outcome(con, lead_id, INTERACTION_OUTCOMES.get(kind, ''), 'interaction')
            return int(cur.lastrowid)

    def history(self,lead_id):
        with self.connect() as con:
            rows=con.execute('SELECT * FROM lead_events WHERE lead_id=? ORDER BY id DESC LIMIT 150',(lead_id,)).fetchall()
        return [{**dict(r),'details':json.loads(r['details'])} for r in rows]

    def commercial_event(self, lead_id, kind, rub_minor=None, minutes=None):
        if kind not in ('sent','response','won','payment','cost','time'):
            raise ValueError('Неизвестное коммерческое событие')
        if (kind in ('payment','cost') and (type(rub_minor) is not int or not 0 < rub_minor <= 10**11)
                or kind not in ('payment','cost') and rub_minor is not None
                or kind == 'time' and (type(minutes) is not int or not 0 < minutes <= 100000)
                or kind != 'time' and minutes is not None):
            raise ValueError('Укажите сумму в копейках или длительность в минутах для соответствующего события')
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            if not con.execute('SELECT 1 FROM leads WHERE id=? AND demo=0', (lead_id,)).fetchone():
                return None
            cur = con.execute('INSERT INTO commercial_events(lead_id,kind,rub_minor,minutes) VALUES(?,?,?,?)',
                              (lead_id,kind,rub_minor,minutes))
            crm.add_event(con,lead_id,'commercial_'+kind,{'rub_minor':rub_minor,'minutes':minutes},'user')
            self._record_outcome(con, lead_id, COMMERCIAL_OUTCOMES.get(kind, ''), 'commercial')
            return cur.lastrowid

    def outcome_summary(self):
        with self.connect() as con:
            rows = con.execute("""SELECT kind,COUNT(*) AS events,COUNT(DISTINCT lead_id) AS leads,
                  COALESCE(SUM(rub_minor),0) AS rub_minor,COALESCE(SUM(minutes),0) AS minutes
                  FROM commercial_events WHERE at>=datetime('now','-7 days') GROUP BY kind""").fetchall()
        return {'period_days': 7, 'events': {r['kind']:{k:r[k] for k in ('events','leads','rub_minor','minutes')} for r in rows}}

    @staticmethod
    def _seconds_between(start, end=None):
        """Секунды между двумя отметками; понимает SQLite CURRENT_TIMESTAMP и ISO."""
        if not start:
            return None
        try:
            begin = datetime.fromisoformat(str(start).replace('Z', '+00:00'))
            finish = datetime.fromisoformat(str(end).replace('Z', '+00:00')) if end else datetime.now(timezone.utc)
        except ValueError:
            return None
        if begin.tzinfo is None:
            begin = begin.replace(tzinfo=timezone.utc)
        if finish.tzinfo is None:
            finish = finish.replace(tzinfo=timezone.utc)
        return max(0, int((finish - begin).total_seconds()))

    def mark_outreach(self, lead_id, channel='manual'):
        """Отметить, что оператор откликнулся сам. Ничего и никому не отправляет.

        Пишет одно событие ``outreach_marked`` с TTFR (время от первого появления лида)
        и канонический исход ``outreach`` для калибровки. Повторная отметка не сбрасывает
        TTFR: первое касание — то, что измеряется.
        """
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT id,first_seen,url,demo FROM leads WHERE id=?', (lead_id,)).fetchone()
            if not row or row['demo']:
                return None
            first = con.execute('''SELECT created_at,details FROM lead_events
                WHERE lead_id=? AND type='outreach_marked' ORDER BY id LIMIT 1''', (lead_id,)).fetchone()
            if first:
                details = json.loads(first['details'] or '{}')
                return {'lead_id': lead_id, 'ttfr_seconds': details.get('ttfr_seconds'),
                        'marked_at': first['created_at'], 'repeat': True}
            ttfr = self._seconds_between(row['first_seen'])
            crm.add_event(con, lead_id, 'outreach_marked',
                          {'ttfr_seconds': ttfr, 'channel': str(channel or 'manual')[:40],
                           'url': row['url']}, 'user')
            self._record_outcome(con, lead_id, 'outreach', 'outreach')
            marked = con.execute('''SELECT created_at FROM lead_events
                WHERE lead_id=? AND type='outreach_marked' ORDER BY id DESC LIMIT 1''', (lead_id,)).fetchone()[0]
            return {'lead_id': lead_id, 'ttfr_seconds': ttfr, 'marked_at': marked, 'repeat': False}

    def outreach_metrics(self, top=10):
        """TTFR по топ-10 ленты (медиана) и конверсия отклик → ответ → взятие в работу.

        Источник истины — события: ``outreach_marked`` (ручная отметка, несёт TTFR) и
        ``rank_outcome`` (канонические исходы, которые пишут статус, взаимодействия и
        коммерческие события). Демо-лиды исключены: это не настоящие заказы.
        """
        with self.connect() as con:
            first = {}
            for row in con.execute('''SELECT e.lead_id,e.created_at,e.details,l.first_seen
                    FROM lead_events e JOIN leads l ON l.id=e.lead_id
                    WHERE e.type='outreach_marked' AND l.demo=0
                    AND e.id IN (SELECT MIN(id) FROM lead_events
                                 WHERE type='outreach_marked' GROUP BY lead_id)'''):
                details = json.loads(row['details'] or '{}')
                ttfr = details.get('ttfr_seconds')
                if not isinstance(ttfr, int):
                    ttfr = self._seconds_between(row['first_seen'], row['created_at'])
                first[int(row['lead_id'])] = ttfr
            outcomes = {}
            for row in con.execute('''SELECT e.lead_id,e.details
                    FROM lead_events e JOIN leads l ON l.id=e.lead_id
                    WHERE e.type='rank_outcome' AND l.demo=0'''):
                outcome = (json.loads(row['details'] or '{}') or {}).get('outcome')
                if outcome:
                    outcomes.setdefault(int(row['lead_id']), set()).add(outcome)
            version = scoring.version_label()
            top_ids = {int(row[0]) for row in con.execute(
                'SELECT lead_id FROM ranking_exposures WHERE version=? AND position<=?', (version, top))}

        def median(values):
            values = [value for value in values if isinstance(value, int)]
            if not values:
                return {'samples': 0, 'median_seconds': None, 'median_hours': None}
            middle = statistics.median(values)
            return {'samples': len(values), 'median_seconds': int(round(middle)),
                    'median_hours': round(middle / 3600, 2)}

        outreach = set(first)
        replied = {lead_id for lead_id, seen in outcomes.items()
                   if 'customer_replied' in seen or 'taken_to_work' in seen}
        taken = {lead_id for lead_id, seen in outcomes.items() if 'taken_to_work' in seen}

        def rate(part, whole):
            return round(len(part) / len(whole), 3) if whole else None

        return {
            'top': top, 'version': version,
            'ttfr_top10': median([value for lead_id, value in first.items() if lead_id in top_ids]),
            'ttfr_all': median(list(first.values())),
            'funnel': {'outreach': len(outreach), 'replied': len(replied), 'taken': len(taken)},
            'conversion': {
                'outreach_to_reply': rate(replied & outreach, outreach),
                'reply_to_taken': rate(taken & outreach, replied & outreach),
                'outreach_to_taken': rate(taken & outreach, outreach),
            },
        }

    def save_generated_draft(self, lead_id, version, draft, model):
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()
            if not row or not crm.matches_version(version, dict(row)):
                return False
            self.write_draft(con, lead_id, draft, model)
            return True

    def review_route(self, lead_id, route):
        if route not in ('', 'KEEP', 'REVIEW', 'REJECT'):
            raise ValueError('Недопустимое решение квалификации')
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT manual_route FROM leads WHERE id=? AND demo=0', (lead_id,)).fetchone()
            if not row:
                return False
            if row[0] != route:
                con.execute('UPDATE leads SET manual_route=? WHERE id=?', (route,lead_id))
                crm.add_event(con,lead_id,'qualification_reviewed',{'before':row[0],'after':route},'user')
                self._update_rank(con,lead_id)
            return True

    def set_gate_override(self, lead_id, restore):
        """Return an audited lead to the feed by hand, or take it back to the audit.

        The decision is stored in its own column, never in ``rank_gate``: the reason the
        gates excluded the lead stays readable forever, and :meth:`rescore` (which rewrites
        every ``rank_*`` field on each pass) cannot undo the choice. Both transitions write
        one ``lead_events`` row, so the history shows when the lead left the feed and when it
        came back. Idempotent: repeating the same decision changes nothing and adds no event.
        """
        if self.read_only:
            raise ValueError('Тестовая учётная запись: только просмотр')
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('''SELECT id,demo,rank_gate,rank_explanation,gate_override,
                COALESCE(NULLIF(manual_route,''),route) effective_route
                FROM leads WHERE id=?''', (lead_id,)).fetchone()
            if not row or row['demo']:
                return None
            gate = row['rank_gate'] or ''
            if restore and not gate:
                raise ValueError('Лид не в аудите: исключающей причины нет')
            if restore and row['effective_route'] == 'REJECT' and not row['gate_override']:
                # The qualification decision is authoritative: a lead the team rejected does
                # not return to the feed by a gate override alone.
                raise ValueError('Лид отклонён решением команды (REJECT): сначала верните его '
                                 'в KEEP или REVIEW в разделе «Разбор»')
            if bool(row['gate_override']) != bool(restore):
                con.execute('UPDATE leads SET gate_override=?,gate_override_at=? WHERE id=?',
                            (1 if restore else 0, crm.utcnow(), lead_id))
                crm.add_event(con, lead_id,
                              'gate_override_restored' if restore else 'gate_override_removed',
                              {'gate': gate, 'gate_label': scoring.GATES.get(gate, ''),
                               'explanation': row['rank_explanation'] or ''}, 'user')
            updated = con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()
        return self.unpack(updated)

    @staticmethod
    def _queue_classification(con, lead_id):
        lead = dict(con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone())
        if lead['demo'] or lead['verified_configs'] is not None or telegram_lead(lead):
            return False
        return crm.add_job(con, lead_id, 'classify', crm.version_key(lead))['created']

    # ------------------------------------------------------------------
    # Lifecycle (radar/lifecycle.py): archive, restore, keep_active, delete
    # ------------------------------------------------------------------
    def archive_lead(self, lead_id, reason, actor='user'):
        return lifecycle.archive(self, lead_id, reason, actor=actor)

    def restore_lead(self, lead_id, actor='user'):
        return lifecycle.restore(self, lead_id, actor=actor)

    def set_keep_active(self, lead_id, value, actor='user'):
        return lifecycle.set_keep_active(self, lead_id, value, actor=actor)

    def delete_lead(self, lead_id, actor='user'):
        """Physical deletion of one archived, history-free lead (fingerprint kept)."""
        return lifecycle.delete_lead(self, lead_id, actor=actor)

    def lifecycle_queue(self):
        return lifecycle.queue_stats(self)

    def queue_existing_classifications(self):
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            rows = con.execute('SELECT id FROM leads WHERE demo=0 AND verified_configs IS NULL').fetchall()
            return sum(self._queue_classification(con, row['id']) for row in rows)

    def queue_pipeline(self,lead_id,force=False):
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            return self._queue_pipeline(con, lead_id, force)

    def queue_deep(self, lead_id):
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()
            if not row:
                return None
            if (row['manual_route'] or row['route']) == 'REJECT' and not flag('RADAR_REJECT_ANALYSIS'):
                raise ValueError('Перед глубоким анализом верните публикацию в KEEP или REVIEW')
            version = crm.version_key(dict(row))
            existing = con.execute('''SELECT id,status FROM processing_jobs WHERE lead_id=?
                AND (version_key=? OR version_key LIKE ?) AND
                (stage='deep' OR (stage='qualify' AND status IN ('queued','running'))) ORDER BY id DESC LIMIT 1''',
                (lead_id,version,version+':%')).fetchone()
            if existing:
                return {**dict(existing),'created':False}
            job = crm.add_job(con,lead_id,'deep',version)
            con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?", (lead_id,))
            crm.add_event(con,lead_id,'pipeline_queued',{'job_id':job['id'],'stage':'deep'},'user')
            return job

    @staticmethod
    def _queue_pipeline(con, lead_id, force=False):
        lead=con.execute('SELECT * FROM leads WHERE id=?',(lead_id,)).fetchone()
        if not lead:return None
        version=crm.version_key(dict(lead))
        stage = 'qualify' if flag('RADAR_MVP_ENABLED') and not lead['demo'] else 'analyze'
        active=con.execute('''SELECT id,status FROM processing_jobs WHERE lead_id=? AND stage<>'classify'
            AND status IN ('queued','running')
            AND (version_key=? OR version_key LIKE ?) ORDER BY id DESC LIMIT 1''',
            (lead_id,version,version+':%')).fetchone()
        if active:
            return {**dict(active),'created':False}
        if force:
            version += ':'+uuid4().hex
        else:
            previous=con.execute('''SELECT id,status FROM processing_jobs WHERE lead_id=? AND stage=?
                AND status<>'skipped' AND (version_key=? OR version_key LIKE ?)
                ORDER BY id DESC LIMIT 1''',
                (lead_id,stage,version,version+':%')).fetchone()
            if previous:
                return {**dict(previous),'created':False}
            # A stage skipped by configuration is not a result: once the configuration allows
            # work, the same job is re-queued without `force` and without touching the DB by hand.
            skipped=con.execute('''SELECT id,status FROM processing_jobs WHERE lead_id=? AND stage=?
                AND status='skipped' AND (version_key=? OR version_key LIKE ?)
                ORDER BY id DESC LIMIT 1''',
                (lead_id,stage,version,version+':%')).fetchone()
            if skipped:
                if stage == 'qualify' and not qualification_ready(lead):
                    return {**dict(skipped),'created':False}
                con.execute('''UPDATE processing_jobs SET status='queued',attempts=0,error='',
                    started_at=NULL,finished_at=NULL,available_at=NULL WHERE id=?''',(skipped['id'],))
                con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?",(lead_id,))
                crm.add_event(con,lead_id,'pipeline_queued',{'job_id':int(skipped['id']),'requeued':'skipped'})
                return {'id':int(skipped['id']),'status':'queued','created':True}
        job=crm.add_job(con,lead_id,stage,version)
        if job['created']:
            con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?",(lead_id,))
            crm.add_event(con,lead_id,'pipeline_queued',{'job_id':job['id']})
        return job

    def queue_skipped_pipeline(self):
        """Re-queue every lead whose latest qualify job was skipped by configuration.

        Used after `RADAR_CLOUD_SOURCES`/`RADAR_JEV_ENABLED` change, so the operator does not
        have to open 41 cards one by one or edit the database by hand.
        """
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            rows = con.execute('''SELECT j.lead_id FROM processing_jobs j WHERE j.stage='qualify'
                AND j.status='skipped' AND j.id=(SELECT MAX(k.id) FROM processing_jobs k
                    WHERE k.lead_id=j.lead_id AND k.stage='qualify')''').fetchall()
            queued = 0
            for row in rows:
                if (self._queue_pipeline(con, row['lead_id']) or {}).get('created'):
                    queued += 1
            return {'skipped': len(rows), 'queued': queued}

    # ------------------------------------------------------------------
    # Deferred work: the daily quota refused a paid stage, nothing failed
    # ------------------------------------------------------------------
    QUOTA_ERROR_MARKERS = ('дневной лимит', 'daily limit', 'дневн', 'квота')

    @classmethod
    def is_quota_error(cls, error):
        """True when a stored job error is the daily ledger, not a real failure."""
        text = str(error or '').casefold()
        return bool(text) and any(marker in text for marker in cls.QUOTA_ERROR_MARKERS)

    def requeue_deferred(self):
        """Return quota-deferred jobs to the queue for the next run.

        Called at the start of a run that still has budget. Nothing else moves them: a
        deferred job is not an error and needs no operator action (QA D2).
        """
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            rows = con.execute("SELECT id,lead_id,stage,version_key FROM processing_jobs "
                               "WHERE status='deferred' ORDER BY id").fetchall()
            queued = 0
            for row in rows:
                lead = con.execute('SELECT * FROM leads WHERE id=?', (row['lead_id'],)).fetchone()
                if not lead or not crm.matches_version(row['version_key'], dict(lead)):
                    # The publication changed while the job waited: its work is obsolete.
                    con.execute("UPDATE processing_jobs SET status='skipped_stale',"
                                "finished_at=CURRENT_TIMESTAMP WHERE id=?", (row['id'],))
                    continue
                con.execute('''UPDATE processing_jobs SET status='queued',attempts=0,error='',
                    started_at=NULL,finished_at=NULL,available_at=NULL WHERE id=?''', (row['id'],))
                if row['stage'] != 'classify':
                    con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?", (row['lead_id'],))
                crm.add_event(con, row['lead_id'], 'job_requeued',
                              {'job_id': int(row['id']), 'stage': row['stage'], 'reason': 'deferred'})
                queued += 1
            return {'deferred': len(rows), 'queued': queued}

    def migrate_quota_failures(self, con=None):
        """Repair jobs that the old build marked ``failed`` only because of the daily limit.

        Before ``deferred`` existed a quota refusal ended as ``failed``, and
        ``queue_pipeline`` never re-queued those rows, so 112 leads stayed out of the queue
        for good (QA D2). The error text is the only honest discriminator: a real failure
        (network, garbage answer) keeps its ``failed`` status and is reported separately.
        Idempotent: a second open finds nothing to change.
        """
        if con is None:
            with self.connect() as own:
                own.execute('BEGIN IMMEDIATE')
                return self._migrate_quota_failures(own)
        return self._migrate_quota_failures(con)

    def _migrate_quota_failures(self, con):
        rows = con.execute("SELECT id,lead_id,stage,error FROM processing_jobs "
                           "WHERE status='failed'").fetchall()
        moved = []
        for row in rows:
            if not self.is_quota_error(row['error']):
                continue
            con.execute("UPDATE processing_jobs SET status='deferred' WHERE id=?", (row['id'],))
            moved.append(dict(row))
        for row in moved:
            con.execute('''UPDATE leads SET pipeline_state='deferred'
                WHERE id=? AND pipeline_state='failed' ''', (row['lead_id'],))
            crm.add_event(con, row['lead_id'], 'job_deferred',
                          {'job_id': int(row['id']), 'stage': row['stage'],
                           'error': (row['error'] or '')[:200], 'migrated': True})
        # A lead whose newest job is now deferred must not keep claiming a failure.
        repaired = con.execute('''UPDATE leads SET pipeline_state='deferred'
            WHERE pipeline_state='failed' AND EXISTS (
                SELECT 1 FROM processing_jobs j WHERE j.lead_id=leads.id
                AND j.status='deferred' AND j.id=(SELECT MAX(k.id) FROM processing_jobs k
                    WHERE k.lead_id=leads.id))''').rowcount
        return {'jobs': len(moved), 'leads': repaired}

    def deferred_summary(self):
        """How much work waits for the next budget window (QA D2)."""
        with self.connect() as con:
            jobs = con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='deferred'").fetchone()[0]
            leads = con.execute("SELECT COUNT(*) FROM leads WHERE pipeline_state='deferred'").fetchone()[0]
        return {'jobs': jobs, 'leads': leads}

    def jobs(self,limit=50):
        with self.connect() as con:
            return [dict(r) for r in con.execute('SELECT * FROM processing_jobs ORDER BY id DESC LIMIT ?',(limit,))]

    def run_window(self, since):
        """Queue and ledger results recorded since a run started (QA D3).

        ``since`` is SQLite's own ``datetime('now')`` at the start of the run, so the
        comparison uses the same clock as ``finished_at``/``called_at``. Jobs finished by
        another worker count here even though the run's own loop never saw them.
        """
        with self.connect() as con:
            jobs = {row['status']: row['n'] for row in con.execute(
                'SELECT status,COUNT(*) n FROM processing_jobs WHERE finished_at>=? GROUP BY status',
                (since,))}
            calls = con.execute('''SELECT COUNT(*) calls,COALESCE(SUM(total_tokens),0) tokens,
                SUM(cost) cost,COALESCE(SUM(status='error'),0) errors
                FROM model_calls WHERE called_at>=?''', (since,)).fetchone()
            running = con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='running'").fetchone()[0]
            deferred = con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='deferred'").fetchone()[0]
        return {'jobs': jobs, 'calls': calls['calls'], 'tokens': calls['tokens'],
                'cost': round(calls['cost'], 6) if calls['cost'] is not None else None,
                'errors': calls['errors'], 'running': running, 'deferred_total': deferred}

    def job(self,job_id):
        with self.connect() as con:
            row=con.execute('SELECT * FROM processing_jobs WHERE id=?',(job_id,)).fetchone()
            return dict(row) if row else None

    def claim_next(self, priority=(), stages=None, lead_ids=None):
        """Claim the next queued job; priority lead ids and allowlists are optional.

        ``lead_ids`` scopes the run to a curated set (a pilot batch): jobs of every other
        lead stay queued and are not claimed, so a scoped run cannot spend budget on
        leads the operator did not select.
        """
        # Recover jobs left running after a process crash, then claim atomically.
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            expired=con.execute('''UPDATE processing_jobs SET status='queued',started_at=NULL
                WHERE status='running' AND (started_at IS NULL OR started_at <= datetime('now',?))
                RETURNING id,lead_id,stage,version_key''',(JOB_TIMEOUT,)).fetchall()
            for job in expired:
                lead=con.execute('SELECT * FROM leads WHERE id=?',(job['lead_id'],)).fetchone()
                if job['stage'] != 'classify' and crm.matches_version(job['version_key'],dict(lead)):
                    con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?",(job['lead_id'],))
                    crm.add_event(con,job['lead_id'],'job_recovered',{'stage':job['stage'],'job_id':job['id']})
            where="status='queued' AND (available_at IS NULL OR available_at <= CURRENT_TIMESTAMP)"
            order, args = 'id', ()
            if stages:
                where += ' AND stage IN (%s)' % ','.join('?' for _ in stages)
                args += tuple(stages)
            if lead_ids is not None:
                ids = tuple(int(item) for item in lead_ids)
                if not ids:
                    return None
                where += ' AND lead_id IN (%s)' % ','.join('?' for _ in ids)
                args += ids
            if priority:
                cases = ' '.join('WHEN ? THEN %d' % index for index in range(len(priority)))
                order = 'CASE lead_id %s ELSE %d END, id' % (cases, len(priority))
                args += tuple(priority)
            row=con.execute(f"SELECT * FROM processing_jobs WHERE {where} ORDER BY {order} LIMIT 1", args).fetchone()
            if not row:return None
            claimed=con.execute('''UPDATE processing_jobs SET status='running',attempts=attempts+1,
                started_at=CURRENT_TIMESTAMP WHERE id=? RETURNING *''',(row['id'],)).fetchone()
            lead=con.execute('SELECT * FROM leads WHERE id=?',(row['lead_id'],)).fetchone()
            if row['stage'] != 'classify' and crm.matches_version(row['version_key'],dict(lead)):
                con.execute("UPDATE leads SET pipeline_state='processing' WHERE id=?",(row['lead_id'],))
            return dict(claimed)

    def finish_job(self,job,success,error='',result=None,retry_delay=None,skipped=False,
                   deferred=False):
        """Store the outcome of one claimed job.

        ``deferred`` is a refusal by the daily quota, not an error: the job keeps its work
        and is picked up by the next run without ``force`` (QA D2). Only a real failure
        (garbage answer, network, 4xx/5xx after retries) ends as ``failed``.
        """
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            active=con.execute('''SELECT 1 FROM processing_jobs WHERE id=? AND lead_id=?
                AND version_key=? AND status='running' AND attempts=?''',
                (job['id'],job['lead_id'],job['version_key'],job['attempts'])).fetchone()
            if not active:
                return 'superseded'
            lead=dict(con.execute('SELECT * FROM leads WHERE id=?',(job['lead_id'],)).fetchone())
            is_current=crm.matches_version(job['version_key'],lead)
            # `skipped` is terminal for this version: the stage was not executed by configuration,
            # so the row must not count as a completed qualification.
            status=('skipped' if skipped else 'completed') if success else ('deferred' if deferred else 'failed')
            if not is_current:
                status = 'skipped_stale'
            if status == 'failed' and retry_delay is not None and job['attempts'] <= number('RADAR_MAX_RETRIES', 2, 0, 5):
                con.execute("UPDATE processing_jobs SET status='queued',started_at=NULL,error=?,available_at=datetime('now',?) WHERE id=?",
                            (error[:200], f'+{retry_delay} seconds', job['id']))
                if job['stage'] != 'classify':
                    con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?", (job['lead_id'],))
                crm.add_event(con, job['lead_id'], 'job_retry_scheduled', {'stage':job['stage'], 'delay':retry_delay})
                return 'retry_scheduled'
            if status in ('completed','skipped'):
                if job['stage']=='classify':
                    con.execute('UPDATE leads SET task_type=?, verified_configs=? WHERE id=?',
                                (result['task_type'], json.dumps(result['configs'], ensure_ascii=False), job['lead_id']))
                elif job['stage']=='analyze':
                    self.write_analysis(con,job['lead_id'],result['analysis'],result['model'])
                elif job['stage']=='enrich':
                    self.write_enrichment(con,lead,result.get('employer'),result.get('skip_details'))
                elif job['stage']=='draft':
                    self.write_draft(con,job['lead_id'],result['draft'],result['model'])
                elif job['stage']=='qualify':
                    con.execute('UPDATE leads SET qualification=?,route=?,commercial_classification=? WHERE id=?',
                                (json.dumps(result, ensure_ascii=False), result['route'],
                                 json.dumps(result.get('classification') or {}, ensure_ascii=False), job['lead_id']))
                    if result.get('analyze') and lead['manual_route'] != 'REJECT':
                        crm.add_job(con, job['lead_id'], 'deep', job['version_key'])
                elif job['stage']=='deep':
                    route = result.get('route') or lead['route'] or 'REVIEW'
                    con.execute('UPDATE leads SET dossier=?,validation=?,route=? WHERE id=?',
                                (json.dumps({**result['dossier'], 'model':result['model']}, ensure_ascii=False),
                                 json.dumps(result.get('validation') or {}, ensure_ascii=False), route, job['lead_id']))
                    self._archive_analysis(con, lead, json.dumps(result['dossier'], ensure_ascii=False), result['model'])
                    category = result['dossier'].get('task_category', 'unclear')
                    if category in ('development', 'consultation', 'other', 'unclear'):
                        con.execute('UPDATE leads SET task_type=? WHERE id=?', (category, job['lead_id']))
                    if result.get('false_negative_suspect'):
                        crm.add_event(con, job['lead_id'], 'reject_analysis_reviewed',
                                      {'recommendation': result['dossier'].get('recommendation'),
                                       'route': 'REJECT'})
                    if result.get('enrich'):
                        crm.add_job(con, job['lead_id'], 'enrich', job['version_key'] + ':mvp')
                if job['stage'] in ('qualify','deep'):
                    self.write_priorities(con, job['lead_id'])
                    self._update_rank(con,job['lead_id'])
            if status == 'failed' and job['stage'] == 'qualify':
                con.execute('UPDATE leads SET route=?,qualification=? WHERE id=?',
                            ('REVIEW', json.dumps({'route':'REVIEW','reason':error[:200]}, ensure_ascii=False), job['lead_id']))
            con.execute('''UPDATE processing_jobs SET status=?,error=?,finished_at=CURRENT_TIMESTAMP
                           WHERE id=?''',(status,error[:1500] if status in ('failed','deferred') else '',job['id']))
            if success and is_current and job['stage'] in ('analyze','enrich') and not job['version_key'].endswith(':mvp'):
                next_stage='enrich' if job['stage']=='analyze' else 'draft'
                crm.add_job(con,job['lead_id'],next_stage,job['version_key'])
            if is_current and job['stage'] != 'classify':
                terminal = (job['stage'] == 'draft' or job['stage'] == 'deep' and not (result or {}).get('enrich') or
                            job['stage'] == 'enrich' and job['version_key'].endswith(':mvp'))
                state = 'ready' if terminal else 'queued'
                if job['stage'] == 'qualify' and (not (result or {}).get('analyze') or lead['manual_route'] == 'REJECT'):
                    state = 'rejected' if (lead['manual_route'] or (result or {}).get('route')) == 'REJECT' else 'review'
                con.execute('UPDATE leads SET pipeline_state=? WHERE id=?',
                            (state if success else ('deferred' if status == 'deferred' else 'failed'),
                             job['lead_id']))
            crm.add_event(con,job['lead_id'],'job_'+status,
                          {'stage':job['stage'],'job_id':job['id'],
                           'error':error[:200] if status in ('failed','deferred') else ''})
            return status

    def retry_job(self,job_id):
        """Explicit retry for failed queue stages (does not multiply jobs)."""
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row=con.execute('SELECT * FROM processing_jobs WHERE id=?',(job_id,)).fetchone()
            if not row:return None
            if row['status']=='skipped':
                raise ValueError('Задача пропущена по настройке: повторы для неё не нужны, '
                                 'запустите обработку заново')
            if row['status']!='failed':
                raise ValueError('Повторить можно только неудачную задачу')
            lead=con.execute('SELECT * FROM leads WHERE id=?',(row['lead_id'],)).fetchone()
            if not lead or not crm.matches_version(row['version_key'],dict(lead)):
                raise ValueError('Объявление изменилось. Запустите новый анализ текущей версии')
            version=crm.version_key(dict(lead))
            newer=con.execute('''SELECT 1 FROM processing_jobs WHERE lead_id=? AND stage IN ('analyze','qualify')
                AND id>? AND (version_key=? OR version_key LIKE ?)''',
                (row['lead_id'],row['id'],version,version+':%')).fetchone()
            if newer and row['stage'] != 'classify':
                raise ValueError('Для объявления уже запущена более новая обработка')
            con.execute("UPDATE processing_jobs SET status='queued',error='',started_at=NULL,finished_at=NULL,available_at=NULL WHERE id=?",(job_id,))
            if row['stage'] != 'classify':
                con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?",(row['lead_id'],))
            crm.add_event(con,row['lead_id'],'job_retried',{'job_id':job_id,'stage':row['stage']},'user')
            return {'id':job_id,'status':'queued'}

    def cached_result(self, stage, key):
        with self.connect() as con:
            row = con.execute('SELECT result FROM model_results WHERE stage=? AND cache_key=?', (stage,key)).fetchone()
            return json.loads(row[0]) if row else None

    def model_calls_today(self):
        """Paid calls already spent today — the remainder is what a run may still use."""
        with self.connect() as con:
            return con.execute("SELECT COUNT(*) FROM model_calls "
                               "WHERE called_at>=datetime('now','start of day')").fetchone()[0]

    def reserve_model_call(self, stage, *, lead_id=None, model=''):
        """Reserve one paid attempt; returns its ledger id or None when the daily cap is reached."""
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            used = con.execute("SELECT COUNT(*) FROM model_calls WHERE called_at>=datetime('now','start of day')").fetchone()[0]
            if used >= daily_model_limit():
                return None
            cursor = con.execute('INSERT INTO model_calls(stage,lead_id,model) VALUES(?,?,?)', (stage, lead_id, model))
            return int(cursor.lastrowid)

    def finish_model_call(self, call_id, *, status, result=None, error='', duration_ms=None):
        """Store the measured outcome of a reserved attempt (tokens, latency, provider cost)."""
        usage = result.get('usage') if isinstance(result, dict) and isinstance(result.get('usage'), dict) else {}

        def measured(value):
            return int(value) if type(value) in (int, float) and value >= 0 and value == value else None

        # Jev reports input/output tokens; OpenAI-compatible providers use prompt/completion.
        prompt = measured(usage.get('prompt_tokens', usage.get('input_tokens')))
        completion = measured(usage.get('completion_tokens', usage.get('output_tokens')))
        total = measured(usage.get('total_tokens'))
        if total is None and (prompt is not None or completion is not None):
            total = (prompt or 0) + (completion or 0)
        # The provider's own figure when it sends one, else a rate-based estimate; a call
        # without any measurement stays NULL instead of claiming a zero cost (QA M3).
        cost = estimate_cost(usage)
        with self.connect() as con:
            con.execute('''UPDATE model_calls SET status=?,error=?,prompt_tokens=?,completion_tokens=?,
                total_tokens=?,cost=?,duration_ms=?,finished_at=CURRENT_TIMESTAMP WHERE id=?''',
                (status, str(error)[:300], prompt, completion, total, cost,
                 measured(duration_ms), call_id))

    def record_intelligence_run(self, *, lead_id, stage, model, prompt_version, source_hash,
                                raw=None, structured=None, usage=None, duration_ms=None,
                                status='ok', error=''):
        """Persist one model answer with its provenance for audit and false-negative review."""
        usage = usage if isinstance(usage, dict) else {}

        def measured(value):
            return int(value) if type(value) in (int, float) and value >= 0 and value == value else None

        prompt = measured(usage.get('prompt_tokens', usage.get('input_tokens')))
        completion = measured(usage.get('completion_tokens', usage.get('output_tokens')))
        cost = usage.get('cost')
        with self.connect() as con:
            con.execute('''INSERT INTO intelligence_runs(lead_id,stage,model,prompt_version,source_hash,
                raw,structured,prompt_tokens,completion_tokens,cost,duration_ms,status,error)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (lead_id, stage, model, prompt_version, source_hash,
                 json.dumps(raw, ensure_ascii=False)[:200_000] if raw is not None else '',
                 json.dumps(structured, ensure_ascii=False)[:200_000] if structured is not None else '{}',
                 prompt, completion, float(cost) if type(cost) in (int, float) and cost >= 0 else None,
                 measured(duration_ms), status, str(error)[:500]))

    def intelligence_runs(self, lead_id, limit=50):
        with self.connect() as con:
            return [{**dict(row), 'raw': json.loads(row['raw']) if row['raw'] else {},
                     'structured': json.loads(row['structured'] or '{}')}
                    for row in con.execute('SELECT * FROM intelligence_runs WHERE lead_id=? ORDER BY id DESC LIMIT ?',
                                           (lead_id, limit))]

    @staticmethod
    def write_priorities(con, lead_id):
        """Recompute transparent ranking dimensions from stored classification and dossier."""
        from radar import ranking
        row = Store.unpack(con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone())
        classification = (row.get('commercial_classification') or {}).get('values')
        value = ranking.priorities(row, classification=classification, validation=row.get('validation') or None)
        con.execute('UPDATE leads SET priorities=? WHERE id=?', (json.dumps(value, ensure_ascii=False), lead_id))
        return value

    def model_usage(self):
        """Aggregated real-attempt statistics, grouped by stage.

        ``cost`` is ``None`` when no call reported one: a missing measurement is not a
        zero-ruble call (QA M3). ``tokens`` stays a sum, because «0 tokens» is a fact.
        """
        with self.connect() as con:
            rows = con.execute('''SELECT stage,COUNT(*) calls,COALESCE(SUM(status='ok'),0) ok,
                COALESCE(SUM(status='error'),0) errors,COALESCE(SUM(total_tokens),0) tokens,
                SUM(cost) cost,COALESCE(AVG(duration_ms),0) avg_ms,
                MAX(called_at) last_call FROM model_calls GROUP BY stage ORDER BY stage''').fetchall()
        stages = {row['stage']: {'calls': row['calls'], 'ok': row['ok'], 'errors': row['errors'],
                                 'tokens': row['tokens'],
                                 'cost': round(row['cost'], 6) if row['cost'] is not None else None,
                                 'avg_ms': round(row['avg_ms']), 'last_call': row['last_call']}
                  for row in rows}
        measured = [item['cost'] for item in stages.values() if item['cost'] is not None]
        return {'stages': stages,
                'calls': sum(item['calls'] for item in stages.values()),
                'ok': sum(item['ok'] for item in stages.values()),
                'errors': sum(item['errors'] for item in stages.values()),
                'tokens': sum(item['tokens'] for item in stages.values()),
                'cost': round(sum(measured), 6) if measured else None}

    def model_cooldown(self, stage, delay=None):
        with self.connect() as con:
            if delay is not None:
                con.execute('''INSERT INTO model_cooldowns(stage,until) VALUES(?,datetime('now',?))
                    ON CONFLICT(stage) DO UPDATE SET until=max(until,excluded.until)''', (stage,f'+{delay} seconds'))
            row = con.execute('''SELECT CAST(strftime('%s',until)-strftime('%s','now') AS INTEGER)
                FROM model_cooldowns WHERE stage=? AND until>CURRENT_TIMESTAMP''', (stage,)).fetchone()
            return row[0] if row else 0

    def cache_result(self, stage, key, model, version, lead_id, result):
        with self.connect() as con:
            con.execute('INSERT OR IGNORE INTO model_results(stage,cache_key,model,schema_version,lead_id,result) VALUES(?,?,?,?,?,?)',
                        (stage,key,model,version,lead_id,json.dumps(result, ensure_ascii=False)))

    def delete_demo(self):
        with self.connect() as con:
            ids=[r[0] for r in con.execute('SELECT id FROM leads WHERE demo=1')]
            for lead_id in ids:
                con.execute('DELETE FROM processing_jobs WHERE lead_id=?',(lead_id,))
                con.execute('DELETE FROM interactions WHERE lead_id=?',(lead_id,))
                con.execute('DELETE FROM lead_events WHERE lead_id=?',(lead_id,))
            count=con.execute('DELETE FROM leads WHERE demo=1').rowcount
            # Only orphaned provisional demo organizations (leave verified organizations).
            con.execute("DELETE FROM organizations WHERE identity_key LIKE 'demo:%' AND id NOT IN (SELECT organization_id FROM leads)")
            return count

    def count(self):
        with self.connect() as con:
            return con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]

    def stats(self):
        with self.connect() as con:
            row=con.execute(f'''SELECT COUNT(*) total, SUM(CASE WHEN {ACTIVE_MEMBER} AND COALESCE(rank_gate,'')='' AND ({EFFECTIVE_ROUTE}='KEEP' OR COALESCE(rank_score,score)>=60) THEN 1 ELSE 0 END) promising,
                SUM(CASE WHEN project_type='Проект / частичная' THEN 1 ELSE 0 END) projects,
                SUM(CASE WHEN favorite=1 THEN 1 ELSE 0 END) favorites,
                SUM(CASE WHEN demo=1 THEN 1 ELSE 0 END) demo,
                SUM(CASE WHEN demo=0 THEN 1 ELSE 0 END) live FROM leads''').fetchone()
            result={k:int(row[k] or 0) for k in row.keys()}
            result: dict = result
            result['archived'] = con.execute('SELECT COUNT(*) FROM leads WHERE ' + ARCHIVE_MEMBER).fetchone()[0]
            result['archive_reasons'] = {r[0] or 'other': r[1] for r in con.execute(
                'SELECT archive_reason,COUNT(*) FROM leads WHERE ' + ARCHIVE_MEMBER + ' GROUP BY 1')}
            result['feed'] = con.execute(f'''SELECT COUNT(*) FROM leads WHERE {ACTIVE_MEMBER}
                AND {EFFECTIVE_ROUTE}<>'REJECT' AND {FEED_MEMBER}''').fetchone()[0]
            result['organizations']=con.execute('SELECT COUNT(*) FROM organizations').fetchone()[0]
            result['queued_jobs']=con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='queued'").fetchone()[0]
            result['classified'] = con.execute("SELECT COUNT(*) FROM leads WHERE verified_configs IS NOT NULL").fetchone()[0]
            result['publication_versions'] = con.execute('SELECT COUNT(*) FROM publication_versions').fetchone()[0]
            result['unique_leads'] = con.execute('''SELECT COUNT(*) FROM leads l WHERE demo=0 AND NOT EXISTS
                (SELECT 1 FROM lead_identity i WHERE i.lead_id=l.id AND i.master_id<>i.lead_id)''').fetchone()[0]
            result['decisions'] = {r[0]:r[1] for r in con.execute(f"SELECT {EFFECTIVE_ROUTE},COUNT(*) FROM leads WHERE {EFFECTIVE_ROUTE}<>'' GROUP BY 1")}
            result['dossiers'] = con.execute("SELECT COUNT(*) FROM leads WHERE dossier<>'{}'").fetchone()[0]
            result['overridden'] = con.execute(
                'SELECT COUNT(*) FROM leads WHERE COALESCE(gate_override,0)=1').fetchone()[0]
            result['revision'] = con.execute('SELECT COALESCE(MAX(id),0) FROM lead_events').fetchone()[0]
            result['outcomes'] = self.outcome_summary()
            result['outreach'] = self.outreach_metrics()
            result['models'] = self.model_usage()
            return result
