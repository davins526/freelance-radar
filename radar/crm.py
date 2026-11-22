"""SQLite CRM layer: entities, durable jobs, content-version idempotency and event history.
Migrates existing 0.2/0.3 databases without deleting leads or their statuses.
"""
from __future__ import annotations
import hashlib
import json
import re
from datetime import datetime, timezone

STATUSES = {
    'new': 'Новый', 'ready': 'Готов к работе', 'contacted': 'Был контакт',
    'client': 'Стал клиентом', 'failed_interview': 'Не прошёл собеседование',
    'no_response': 'Игнорирует', 'rejected': 'Не подходит',
    # Backwards compatibility with 0.2/0.3.
    'considering': 'В работе (старый статус)', 'applied': 'Отклик отправлен (старый статус)',
}
STAGES = ('analyze', 'enrich', 'draft', 'classify', 'qualify', 'deep')
PIPELINE_VERSION = 'v0.4.1'
PUBLICATION_FIELDS = ('source', 'external_id', 'title', 'description', 'description_excerpt',
                      'url', 'employer', 'employer_id', 'published_at', 'deadline',
                      'salary_from', 'salary_to', 'currency', 'employment', 'schedule', 'project_type')

def publication(row):
    return {field: row.get(field) for field in PUBLICATION_FIELDS}

def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

def content_hash(lead):
    content = json.dumps([lead.get('title', ''), lead.get('description', '')], ensure_ascii=False)
    return hashlib.sha256(content.encode('utf-8')).hexdigest()

def employer_identity(lead):
    source = lead.get('source') or 'manual'
    if lead.get('employer_id'):
        return f'{source}:employer:{lead["employer_id"]}'
    # Do not merge organizations by name: identical names may be different entities.
    return f'{source}:vacancy:{lead["external_id"]}'

def setup(con):
    con.execute('''CREATE TABLE IF NOT EXISTS organizations (
        id INTEGER PRIMARY KEY, identity_key TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL DEFAULT '', employer_id TEXT NOT NULL DEFAULT '',
        inn TEXT, okved TEXT NOT NULL DEFAULT '', sector TEXT NOT NULL DEFAULT '',
        revenue INTEGER, revenue_year INTEGER, website TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '', verified_at TEXT NOT NULL DEFAULT '',
        enriched_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS unique_verified_inn ON organizations(inn) WHERE inn IS NOT NULL AND inn <> ''")
    columns = {r[1] for r in con.execute('PRAGMA table_info(leads)')}
    con.execute('''CREATE TABLE IF NOT EXISTS organization_aliases (
      identity_key TEXT PRIMARY KEY, organization_id INTEGER NOT NULL REFERENCES organizations(id)
    )''')
    for field, definition in (
            ('organization_id', 'INTEGER'), ('employer_id', "TEXT NOT NULL DEFAULT ''"),
            ('content_hash', "TEXT NOT NULL DEFAULT ''"), ('analysis_hash', "TEXT NOT NULL DEFAULT ''"),
            ('content_revision', 'INTEGER NOT NULL DEFAULT 0'),
            ('pipeline_state', "TEXT NOT NULL DEFAULT 'unprocessed'"),
            ('draft_text', "TEXT NOT NULL DEFAULT ''"),
            ('task_type', "TEXT NOT NULL DEFAULT ''"), ('verified_configs', 'TEXT'),
            ('deadline', "TEXT NOT NULL DEFAULT ''"), ('qualification', "TEXT NOT NULL DEFAULT '{}'"),
            ('route', "TEXT NOT NULL DEFAULT ''"), ('dossier', "TEXT NOT NULL DEFAULT '{}'"),
            ('commercial_rank', 'INTEGER'), ('manual_route', "TEXT NOT NULL DEFAULT ''"),
            ('intake', "TEXT NOT NULL DEFAULT '{}'"),
            ('commercial_classification', "TEXT NOT NULL DEFAULT '{}'"),
            ('priorities', "TEXT NOT NULL DEFAULT '{}'"),
            ('validation', "TEXT NOT NULL DEFAULT '{}'")):
        if field not in columns:
            con.execute(f'ALTER TABLE leads ADD COLUMN {field} {definition}')
    con.execute('''CREATE TABLE IF NOT EXISTS lead_events (
        id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
        type TEXT NOT NULL, actor TEXT NOT NULL DEFAULT 'system',
        details TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    con.execute('CREATE INDEX IF NOT EXISTS idx_events_lead ON lead_events(lead_id,id DESC)')
    con.execute('''CREATE TABLE IF NOT EXISTS interactions (
        id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, note TEXT NOT NULL, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    con.execute('CREATE INDEX IF NOT EXISTS idx_interactions_lead ON interactions(lead_id)')
    con.execute('''CREATE TABLE IF NOT EXISTS processing_jobs (
        id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
        stage TEXT NOT NULL, version_key TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
        attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        started_at TEXT, finished_at TEXT,
        UNIQUE(lead_id, stage, version_key)
    )''')
    con.execute('CREATE INDEX IF NOT EXISTS idx_jobs_queue ON processing_jobs(status,id)')
    if 'available_at' not in {r[1] for r in con.execute('PRAGMA table_info(processing_jobs)')}:
        con.execute('ALTER TABLE processing_jobs ADD COLUMN available_at TEXT')
    normalize_skipped_jobs(con)
    con.execute('''CREATE TABLE IF NOT EXISTS model_results (
        stage TEXT NOT NULL, cache_key TEXT NOT NULL, model TEXT NOT NULL, schema_version TEXT NOT NULL,
        lead_id INTEGER REFERENCES leads(id) ON DELETE SET NULL, result TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(stage,cache_key)
    )''')
    con.execute('''CREATE TABLE IF NOT EXISTS model_calls (
        id INTEGER PRIMARY KEY, stage TEXT NOT NULL, called_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    call_columns = {r[1] for r in con.execute('PRAGMA table_info(model_calls)')}
    for field, definition in (
            ('lead_id', 'INTEGER'), ('model', "TEXT NOT NULL DEFAULT ''"),
            ('status', "TEXT NOT NULL DEFAULT 'reserved'"), ('error', "TEXT NOT NULL DEFAULT ''"),
            ('prompt_tokens', 'INTEGER'), ('completion_tokens', 'INTEGER'), ('total_tokens', 'INTEGER'),
            ('cost', 'REAL'), ('duration_ms', 'INTEGER'), ('finished_at', 'TEXT')):
        if field not in call_columns:
            con.execute(f'ALTER TABLE model_calls ADD COLUMN {field} {definition}')
    con.execute('CREATE INDEX IF NOT EXISTS idx_model_calls_at ON model_calls(called_at)')
    con.execute('''CREATE TABLE IF NOT EXISTS model_cooldowns (
        stage TEXT PRIMARY KEY, until TEXT NOT NULL
    )''')
    con.execute('''CREATE TABLE IF NOT EXISTS organization_facts (
        organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
        field TEXT NOT NULL, value TEXT NOT NULL, source_url TEXT NOT NULL, verifier TEXT NOT NULL,
        verified_at TEXT NOT NULL, PRIMARY KEY(organization_id,field,verifier)
    )''')
    con.execute('''CREATE TABLE IF NOT EXISTS publication_versions (
        id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
        payload TEXT NOT NULL, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    con.execute('CREATE INDEX IF NOT EXISTS idx_publication_versions ON publication_versions(lead_id,id DESC)')
    con.execute('''CREATE TABLE IF NOT EXISTS analysis_history (
        id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
        version_key TEXT NOT NULL, model TEXT NOT NULL, result TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    # Audit trail of every model answer: model, prompt version, source hash, raw and structured
    # output, tokens, provider cost and latency. Rows survive lead deletion for diagnostics.
    con.execute('''CREATE TABLE IF NOT EXISTS intelligence_runs (
        id INTEGER PRIMARY KEY, lead_id INTEGER, stage TEXT NOT NULL, model TEXT NOT NULL,
        prompt_version TEXT NOT NULL, source_hash TEXT NOT NULL,
        raw TEXT NOT NULL DEFAULT '', structured TEXT NOT NULL DEFAULT '{}',
        prompt_tokens INTEGER, completion_tokens INTEGER, cost REAL, duration_ms INTEGER,
        status TEXT NOT NULL DEFAULT 'ok', error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    con.execute('CREATE INDEX IF NOT EXISTS idx_intelligence_runs ON intelligence_runs(lead_id,id DESC)')
    # Recover rows created by previous versions. Uses provisional distinct identities when no employer ID.
    for row in con.execute("SELECT id,source,external_id,employer,employer_id,content_hash FROM leads WHERE organization_id IS NULL OR content_hash='' ").fetchall():
        lead = dict(row)
        info = con.execute('SELECT title,description FROM leads WHERE id=?', (row['id'],)).fetchone()
        digest = content_hash(dict(info))
        org_id = get_or_create_org(con, lead)
        con.execute('UPDATE leads SET organization_id=?, content_hash=? WHERE id=?', (org_id, digest, row['id']))
        add_event(con,row['id'],'migrated_from_previous_version',{'notice':'Исторические действия до v0.4 не восстанавливаются'})

def get_or_create_org(con, lead):
    key = employer_identity(lead)
    alias=con.execute('SELECT organization_id FROM organization_aliases WHERE identity_key=?',(key,)).fetchone()
    if alias:
        return int(alias['organization_id'])
    name = str(lead.get('employer') or '')[:300]
    employer_id = str(lead.get('employer_id') or '')[:80]
    con.execute('''INSERT INTO organizations(identity_key,name,employer_id) VALUES (?,?,?)
      ON CONFLICT(identity_key) DO UPDATE SET name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE organizations.name END''',
      (key, name, employer_id))
    return int(con.execute('SELECT id FROM organizations WHERE identity_key=?', (key,)).fetchone()[0])

def add_event(con, lead_id, kind, details=None, actor='system'):
    con.execute('INSERT INTO lead_events(lead_id,type,actor,details) VALUES (?,?,?,?)',
                (lead_id, kind, actor, json.dumps(details or {}, ensure_ascii=False)))

def add_job(con, lead_id, stage, version_key):
    if stage not in STAGES:
        raise ValueError('Неизвестный этап обработки')
    cur=con.execute('''INSERT OR IGNORE INTO processing_jobs(lead_id,stage,version_key)
                   VALUES (?,?,?)''', (lead_id, stage, version_key))
    row = con.execute('SELECT id,status FROM processing_jobs WHERE lead_id=? AND stage=? AND version_key=?',
                      (lead_id, stage, version_key)).fetchone()
    return {'id': int(row['id']), 'status': row['status'], 'created':bool(cur.rowcount)}


# Reasons that mean "the stage was not executed by configuration", not "the model answered".
SKIPPED_REASON_PREFIX = 'Jev выключен'


def normalize_skipped_jobs(con):
    """Old builds stored a configuration stub as a *completed* qualify job.

    Such a row looks like a finished qualification and blocks any reprocessing of the
    same version, so a bulk re-run after enabling a source was impossible without
    ``force``. The status now records that the stage was never executed. The update is
    idempotent and only touches jobs whose lead still carries the stub reason.
    """
    return con.execute('''UPDATE processing_jobs SET status='skipped'
        WHERE stage='qualify' AND status='completed' AND lead_id IN (
            SELECT id FROM leads WHERE json_valid(qualification)
            AND json_extract(qualification,'$.reason') LIKE ?)''',
        (SKIPPED_REASON_PREFIX + '%',)).rowcount


def version_key(row):
    digest = row['content_hash'] or content_hash(row)
    revision = row.get('content_revision', 0)
    return f'{digest}.{revision}:{PIPELINE_VERSION}' if revision else f'{digest}:{PIPELINE_VERSION}'

def matches_version(key, lead):
    current = version_key(lead)
    return key == current or key.startswith(current + ':')

def valid_inn(inn):
    """Russian taxpayer identification number with checksum (10/12 digits)."""
    inn = re.sub(r'\s+', '', str(inn or ''))
    if not inn.isdigit() or len(inn) not in (10, 12):
        return False
    digits = list(map(int, inn))
    def check(weights):
        return sum(x*y for x, y in zip(digits, weights)) % 11 % 10
    if len(digits) == 10:
        return digits[9] == check([2,4,10,3,5,9,4,6,8,0])
    return digits[10] == check([7,2,4,10,3,5,9,4,6,8,0,0]) and digits[11] == check([3,7,2,4,10,3,5,9,4,6,8,0])
