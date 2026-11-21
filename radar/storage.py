"""Persistent CRM storage, backwards-compatible with v0.2/v0.3."""
from __future__ import annotations
import json
from contextlib import contextmanager
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4
from radar import crm, dedup, background
from radar.search import PROJECT_FORMAT, SMALL_PROJECT
from radar.sources import canonical_link, telegram_lead
from radar.settings import flag, number
from radar.dossier import commercial
from radar.intake import rank_tier
from radar.qualification import VERSION as JEV_VERSION

JSON_OBJECTS = ('ai_analysis', 'qualification', 'dossier', 'intake',
                'commercial_classification', 'priorities', 'validation')
JSON_FIELDS = ('config_names', 'reasons', 'risks', 'questions', *JSON_OBJECTS)
JOB_TIMEOUT = '-10 minutes'
EFFECTIVE_ROUTE = "COALESCE(NULLIF(manual_route,''),route)"
WORK_MODES = {'dev': 'development', 'cons': 'consultation'}
JEV_TASK_KINDS = {kind: 'development' for kind in ('report', 'processing', 'integration', 'export',
                                                   'import_data', 'print_form', 'fix', 'development', 'setup')}
JEV_TASK_KINDS['consultation'] = 'consultation'
_TASK_CASE = ' '.join(f"WHEN '{category}' THEN '{kind}'" for category, kind in JEV_TASK_KINDS.items())
_DEEP_TASKS = ('development', 'consultation', 'other', 'unclear')
_DEEP_KIND = "CASE WHEN json_valid(dossier) THEN json_extract(dossier, '$.task_category') END"
_LEGACY_CATEGORY = ("CASE WHEN json_valid(qualification) THEN CASE WHEN "
                     f"COALESCE(json_extract(qualification, '$.schema_version'),'')<>'{JEV_VERSION}' "
                     "THEN json_extract(qualification, '$.value.category') END END")
TASK_KIND = (f"CASE {_DEEP_KIND} " + ' '.join(f"WHEN '{kind}' THEN '{kind}'" for kind in _DEEP_TASKS) +
             f" ELSE CASE {_LEGACY_CATEGORY} " + _TASK_CASE + ' ELSE task_type END END')
NO_SIGNAL = "CASE WHEN json_valid(intake) THEN json_extract(intake,'$.decision') END"

class Store:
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
                                      ('description_excerpt', 'INTEGER NOT NULL DEFAULT 0')):
                if field not in original:
                    con.execute(f'ALTER TABLE leads ADD COLUMN {field} {definition}')
            con.execute('CREATE INDEX IF NOT EXISTS idx_leads_score ON leads(score DESC)')
            con.execute('CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status)')
            crm.setup(con)
            dedup.setup(con)
            background.setup(con)
            con.execute('''CREATE TABLE IF NOT EXISTS commercial_events (
                id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, rub_minor INTEGER, minutes INTEGER, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )''')

    @staticmethod
    def unpack(row: sqlite3.Row | None):
        if row is None:
            return None
        out = dict(row)
        for key in JSON_FIELDS:
            try:
                out[key] = json.loads(out.get(key) or ('{}' if key in JSON_OBJECTS else '[]'))
            except (ValueError, TypeError):
                out[key] = {} if key in JSON_OBJECTS else []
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
        qualification = out['qualification'] if isinstance(out['qualification'], dict) else {}
        qualified = qualification.get('value') if qualification.get('schema_version') != JEV_VERSION else None
        deep_category = out['dossier'].get('task_category') if isinstance(out['dossier'], dict) else None
        category = qualified.get('category') if isinstance(qualified, dict) else None
        if deep_category in _DEEP_TASKS:
            out['effective_task_type'] = deep_category
        else:
            out['effective_task_type'] = (JEV_TASK_KINDS.get(category, out['task_type'])
                                          if isinstance(category, str) else out['task_type'])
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
                  'questions','reply','demo','employer_id','deadline']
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
            if prev is None and url and not lead.get('demo'):
                con.create_function('canonical_link', 1, canonical_link, deterministic=True)
                prev = con.execute('''SELECT *
                    FROM leads WHERE demo=0 AND url<>'' AND canonical_link(url)=?
                    AND (? OR source='openradar' OR external_id LIKE 'manual-%')
                    ORDER BY (source='openradar' OR external_id LIKE 'manual-%'),id LIMIT 1''',
                    (url, manual or lead['source'] == 'openradar')).fetchone()
            if prev is not None and excerpt and not prev['description_excerpt']:
                self._record_alias(con, lead, prev['id'])
                con.execute('UPDATE leads SET last_seen=CURRENT_TIMESTAMP WHERE id=?', (prev['id'],))
                if classify:
                    self._queue_classification(con, prev['id'])
                if auto_pipeline:
                    enqueue(prev['id'])
                return int(prev['id']), 'existing'
            same_identity = prev is None or (prev['source'], prev['external_id']) == (lead['source'], lead['external_id'])
            if not same_identity and (manual or lead['source'] == 'openradar'):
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
                     include_duplicates=True, live_only=False):
        conditions=[]; args=[]
        if route in ('KEEP', 'REVIEW', 'REJECT'):
            conditions.append(f'{EFFECTIVE_ROUTE}=?'); args.append(route)
        elif route == 'intake':
            conditions.append(f"{NO_SIGNAL}='no_signal'")
        elif route == 'feed':
            conditions.append(f"{EFFECTIVE_ROUTE}<>'REJECT'")
            if flag('RADAR_MVP_ENABLED'):
                conditions.append(f"(COALESCE({NO_SIGNAL},'')<>'no_signal' OR {EFFECTIVE_ROUTE}<>'')")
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
            conditions.append(f"({EFFECTIVE_ROUTE}='KEEP' OR ({EFFECTIVE_ROUTE}='' AND score>=60))")
        elif status == 'contacts':
            conditions.append("(status IN ('contacted','client','failed_interview','no_response','applied') OR EXISTS ("
                              "SELECT 1 FROM interactions WHERE lead_id=leads.id AND kind<>'note'))")
        if config!='all':
            conditions.append("EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(COALESCE(verified_configs,config_names)) THEN COALESCE(verified_configs,config_names) ELSE '[]' END) WHERE value=?)")
            args.append(config)
        if task_type != 'all':
            conditions.append(f"({TASK_KIND})=?" if task_type != 'pending' else f"({TASK_KIND}) IN ('','unclear')")
            if task_type != 'pending':
                args.append(task_type)
        if work_mode != 'all':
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

    def feed_counts(self, status='all', work_mode='all', **filters):
        where, args = self._lead_filter(status=status, **filters)
        summary_where, summary_args = self._lead_filter(work_mode=work_mode, **filters)
        with self.connect() as con:
            self._fold(con)
            modes = dict(con.execute(f'SELECT ({TASK_KIND}),COUNT(*) FROM leads{where} GROUP BY 1', args).fetchall())
            row = con.execute(f'''SELECT COUNT(*) total, COALESCE(SUM({EFFECTIVE_ROUTE}='KEEP' OR
                ({EFFECTIVE_ROUTE}='' AND score>=60)),0) promising,
                COALESCE(SUM(project_type=?),0) projects, COALESCE(SUM(demo=1),0) demo
                FROM leads{summary_where}''', (PROJECT_FORMAT, *summary_args)).fetchone()
        counts = {name: modes.get(kind, 0) for name, kind in WORK_MODES.items()}
        return {**dict(row), 'modes': counts, 'matched': counts[work_mode] if work_mode != 'all' else sum(modes.values())}

    def list(self, search='', status='all', config='all', sort='score', only_fav=False, *, limit=500, offset=0, **filters):
        where, args = self._lead_filter(search, status, config, only_fav, **filters)
        published = "julianday(CASE WHEN substr(published_at,-5,1) IN ('+','-') THEN substr(published_at,1,length(published_at)-2)||':'||substr(published_at,-2) ELSE published_at END)"
        order = {'score': 'COALESCE(commercial_rank,score) DESC,id DESC', 'newest': f'{published} DESC,id DESC',
                 'oldest': f'{published} IS NULL,{published},id'}.get(sort, 'score DESC,id DESC')
        with self.connect() as con:
            self._fold(con)
            if sort == 'score' and flag('RADAR_MVP_ENABLED'):
                con.create_function('rank_tier', 8, rank_tier, deterministic=True)
                deep_rec = "CASE WHEN json_valid(dossier) THEN json_extract(dossier, '$.recommendation') END"
                one_c = "CASE WHEN json_valid(qualification) THEN json_extract(qualification, '$.value.one_c') END"
                order = (f"rank_tier(title,description,source,{EFFECTIVE_ROUTE},{_DEEP_KIND},{deep_rec},{one_c},score) DESC,"
                         f"CASE WHEN {_DEEP_KIND} IS NOT NULL THEN COALESCE(commercial_rank,score) ELSE score END DESC,{published} DESC,id DESC")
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
            return cur.lastrowid

    def outcome_summary(self):
        with self.connect() as con:
            rows = con.execute("""SELECT kind,COUNT(*) AS events,COUNT(DISTINCT lead_id) AS leads,
                  COALESCE(SUM(rub_minor),0) AS rub_minor,COALESCE(SUM(minutes),0) AS minutes
                  FROM commercial_events WHERE at>=datetime('now','-7 days') GROUP BY kind""").fetchall()
        return {'period_days': 7, 'events': {r['kind']:{k:r[k] for k in ('events','leads','rub_minor','minutes')} for r in rows}}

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

    @staticmethod
    def _queue_classification(con, lead_id):
        lead = dict(con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone())
        if lead['demo'] or lead['verified_configs'] is not None or telegram_lead(lead):
            return False
        return crm.add_job(con, lead_id, 'classify', crm.version_key(lead))['created']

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
                AND (version_key=? OR version_key LIKE ?) ORDER BY id DESC LIMIT 1''',
                (lead_id,stage,version,version+':%')).fetchone()
            if previous:
                return {**dict(previous),'created':False}
        job=crm.add_job(con,lead_id,stage,version)
        if job['created']:
            con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?",(lead_id,))
            crm.add_event(con,lead_id,'pipeline_queued',{'job_id':job['id']})
        return job

    def jobs(self,limit=50):
        with self.connect() as con:
            return [dict(r) for r in con.execute('SELECT * FROM processing_jobs ORDER BY id DESC LIMIT ?',(limit,))]

    def job(self,job_id):
        with self.connect() as con:
            row=con.execute('SELECT * FROM processing_jobs WHERE id=?',(job_id,)).fetchone()
            return dict(row) if row else None

    def claim_next(self, priority=(), stages=None):
        """Claim the next queued job; priority lead ids and a stage allowlist are optional."""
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

    def finish_job(self,job,success,error='',result=None,retry_delay=None):
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            active=con.execute('''SELECT 1 FROM processing_jobs WHERE id=? AND lead_id=?
                AND version_key=? AND status='running' AND attempts=?''',
                (job['id'],job['lead_id'],job['version_key'],job['attempts'])).fetchone()
            if not active:
                return 'superseded'
            lead=dict(con.execute('SELECT * FROM leads WHERE id=?',(job['lead_id'],)).fetchone())
            is_current=crm.matches_version(job['version_key'],lead)
            status=('completed' if success else 'failed') if is_current else 'skipped_stale'
            if status == 'failed' and retry_delay is not None and job['attempts'] <= number('RADAR_MAX_RETRIES', 2, 0, 5):
                con.execute("UPDATE processing_jobs SET status='queued',started_at=NULL,error=?,available_at=datetime('now',?) WHERE id=?",
                            (error[:200], f'+{retry_delay} seconds', job['id']))
                if job['stage'] != 'classify':
                    con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?", (job['lead_id'],))
                crm.add_event(con, job['lead_id'], 'job_retry_scheduled', {'stage':job['stage'], 'delay':retry_delay})
                return 'retry_scheduled'
            if status=='completed':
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
                           WHERE id=?''',(status,error[:1500] if status=='failed' else '',job['id']))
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
                            (state if success else 'failed',job['lead_id']))
            crm.add_event(con,job['lead_id'],'job_'+status,
                          {'stage':job['stage'],'job_id':job['id'],'error':error[:200] if status=='failed' else ''})
            return status

    def retry_job(self,job_id):
        """Explicit retry for failed queue stages (does not multiply jobs)."""
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row=con.execute('SELECT * FROM processing_jobs WHERE id=?',(job_id,)).fetchone()
            if not row:return None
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

    def reserve_model_call(self, stage, *, lead_id=None, model=''):
        """Reserve one paid attempt; returns its ledger id or None when the daily cap is reached."""
        with self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            used = con.execute("SELECT COUNT(*) FROM model_calls WHERE called_at>=datetime('now','start of day')").fetchone()[0]
            if used >= number('RADAR_DAILY_MODEL_CALLS', 30, 0, 1000):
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
        cost = usage.get('cost')
        with self.connect() as con:
            con.execute('''UPDATE model_calls SET status=?,error=?,prompt_tokens=?,completion_tokens=?,
                total_tokens=?,cost=?,duration_ms=?,finished_at=CURRENT_TIMESTAMP WHERE id=?''',
                (status, str(error)[:300], prompt, completion, total,
                 float(cost) if type(cost) in (int, float) and cost >= 0 else None,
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
        """Aggregated real-attempt statistics, grouped by stage."""
        with self.connect() as con:
            rows = con.execute('''SELECT stage,COUNT(*) calls,COALESCE(SUM(status='ok'),0) ok,
                COALESCE(SUM(status='error'),0) errors,COALESCE(SUM(total_tokens),0) tokens,
                COALESCE(SUM(cost),0) cost,COALESCE(AVG(duration_ms),0) avg_ms,
                MAX(called_at) last_call FROM model_calls GROUP BY stage ORDER BY stage''').fetchall()
        stages = {row['stage']: {'calls': row['calls'], 'ok': row['ok'], 'errors': row['errors'],
                                 'tokens': row['tokens'], 'cost': round(row['cost'], 6),
                                 'avg_ms': round(row['avg_ms']), 'last_call': row['last_call']}
                  for row in rows}
        return {'stages': stages,
                'calls': sum(item['calls'] for item in stages.values()),
                'ok': sum(item['ok'] for item in stages.values()),
                'errors': sum(item['errors'] for item in stages.values()),
                'tokens': sum(item['tokens'] for item in stages.values()),
                'cost': round(sum(item['cost'] for item in stages.values()), 6)}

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
            row=con.execute(f'''SELECT COUNT(*) total, SUM(CASE WHEN {EFFECTIVE_ROUTE}='KEEP' OR ({EFFECTIVE_ROUTE}='' AND score>=60) THEN 1 ELSE 0 END) promising,
                SUM(CASE WHEN project_type='Проект / частичная' THEN 1 ELSE 0 END) projects,
                SUM(CASE WHEN favorite=1 THEN 1 ELSE 0 END) favorites,
                SUM(CASE WHEN demo=1 THEN 1 ELSE 0 END) demo,
                SUM(CASE WHEN demo=0 THEN 1 ELSE 0 END) live FROM leads''').fetchone()
            result={k:int(row[k] or 0) for k in row.keys()}
            result['organizations']=con.execute('SELECT COUNT(*) FROM organizations').fetchone()[0]
            result['queued_jobs']=con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='queued'").fetchone()[0]
            result['classified'] = con.execute("SELECT COUNT(*) FROM leads WHERE verified_configs IS NOT NULL").fetchone()[0]
            result['publication_versions'] = con.execute('SELECT COUNT(*) FROM publication_versions').fetchone()[0]
            result['unique_leads'] = con.execute('''SELECT COUNT(*) FROM leads l WHERE demo=0 AND NOT EXISTS
                (SELECT 1 FROM lead_identity i WHERE i.lead_id=l.id AND i.master_id<>i.lead_id)''').fetchone()[0]
            result['decisions'] = {r[0]:r[1] for r in con.execute(f"SELECT {EFFECTIVE_ROUTE},COUNT(*) FROM leads WHERE {EFFECTIVE_ROUTE}<>'' GROUP BY 1")}
            result['dossiers'] = con.execute("SELECT COUNT(*) FROM leads WHERE dossier<>'{}'").fetchone()[0]
            result['revision'] = con.execute('SELECT COALESCE(MAX(id),0) FROM lead_events').fetchone()[0]
            result['outcomes'] = self.outcome_summary()
            result['models'] = self.model_usage()
            return result
