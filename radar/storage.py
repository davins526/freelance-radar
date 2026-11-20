"""Persistent CRM storage, backwards-compatible with v0.2/v0.3."""
from __future__ import annotations
import json
from contextlib import contextmanager
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4
from radar import crm
from radar.search import PROJECT_FORMAT, SMALL_PROJECT
from radar.sources import canonical_link, telegram_lead

JSON_FIELDS = ('config_names', 'reasons', 'risks', 'questions', 'ai_analysis')
JOB_TIMEOUT = '-10 minutes'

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

    @staticmethod
    def unpack(row: sqlite3.Row | None):
        if row is None:
            return None
        out = dict(row)
        for key in JSON_FIELDS:
            try:
                out[key] = json.loads(out.get(key) or ('{}' if key == 'ai_analysis' else '[]'))
            except (ValueError, TypeError):
                out[key] = {} if key == 'ai_analysis' else []
        configs = out.pop('verified_configs')
        out['classification_verified'] = configs is not None
        if configs is not None:
            out['rule_config_names'] = out['config_names']
            out['config_names'] = json.loads(configs)
        out['favorite'] = bool(out.get('favorite'))
        out['demo'] = bool(out.get('demo'))
        out['description_excerpt'] = bool(out.get('description_excerpt'))
        return out

    def save(self, lead: dict[str, Any]) -> int:
        return self.upsert(lead)[0]

    def upsert(self, lead: dict[str, Any], *, classify=False, auto_pipeline=False) -> tuple[int, str]:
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
                con.execute('UPDATE leads SET last_seen=CURRENT_TIMESTAMP WHERE id=?', (prev['id'],))
                if classify:
                    self._queue_classification(con, prev['id'])
                if auto_pipeline:
                    self._queue_pipeline(con, prev['id'])
                return int(prev['id']), 'existing'
            same_identity = prev is None or (prev['source'], prev['external_id']) == (lead['source'], lead['external_id'])
            if not same_identity and (manual or lead['source'] == 'openradar'):
                con.execute('UPDATE leads SET last_seen=CURRENT_TIMESTAMP WHERE id=?', (prev['id'],))
                if classify:
                    self._queue_classification(con, prev['id'])
                if auto_pipeline:
                    self._queue_pipeline(con, prev['id'])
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
                        analysis_hash='', draft_text='', task_type='', verified_configs=NULL, reply=? WHERE id=?''', (lead['reply'],lead_id))
                current = self._publication(con, lead_id)
                changed = [key for key in old if current[key] != old[key]]
                if changed:
                    self._snapshot(con, lead_id, current)
                    crm.add_event(con,lead_id,'source_updated' if technical else 'publication_metadata_updated',
                                  {'fields':changed})
                outcome = 'updated' if changed else 'existing'
            if prev is None:
                self._snapshot(con, lead_id, self._publication(con, lead_id))
            if classify:
                self._queue_classification(con, lead_id)
            if auto_pipeline:
                self._queue_pipeline(con, lead_id)
        return lead_id, outcome

    @staticmethod
    def _publication(con, lead_id):
        return crm.publication(dict(con.execute('SELECT * FROM leads WHERE id=?', (lead_id,)).fetchone()))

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

    def list(self, search='', status='all', config='all', sort='score', only_fav=False,
             *, source='all', project_only=False, small_only=False, format_filter='', task_type='all', limit=500, offset=0):
        conditions=[]; args=[]
        if search.strip():
            conditions.append('(instr(fold(title), ?) OR instr(fold(employer), ?) OR instr(fold(description), ?))')
            q = search.strip()[:120].casefold().replace('ё', 'е')
            args += [q,q,q]
        if status in crm.STATUSES:
            conditions.append('status=?');args.append(status)
        elif status == 'promising':
            conditions.append('score>=60')
        elif status == 'contacts':
            conditions.append("(status IN ('contacted','client','failed_interview','no_response','applied') OR EXISTS ("
                              "SELECT 1 FROM interactions WHERE lead_id=leads.id AND kind<>'note'))")
        if config!='all':
            conditions.append("EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(COALESCE(verified_configs,config_names)) THEN COALESCE(verified_configs,config_names) ELSE '[]' END) WHERE value=?)")
            args.append(config)
        if task_type != 'all':
            conditions.append("task_type=?" if task_type != 'pending' else "task_type=''")
            if task_type != 'pending':
                args.append(task_type)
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
        published = "julianday(CASE WHEN substr(published_at,-5,1) IN ('+','-') THEN substr(published_at,1,length(published_at)-2)||':'||substr(published_at,-2) ELSE published_at END)"
        order = {'score': 'score DESC,id DESC', 'newest': f'{published} DESC,id DESC',
                 'oldest': f'{published} IS NULL,{published},id'}.get(sort, 'score DESC,id DESC')
        with self.connect() as con:
            con.create_function('fold', 1, lambda value: value.casefold().replace('ё', 'е'))
            rows=con.execute('SELECT * FROM leads'+(' WHERE '+' AND '.join(conditions) if conditions else '')+
                             ' ORDER BY '+order+' LIMIT ? OFFSET ?', (*args, -1 if limit is None else limit, offset)).fetchall()
        return [self.unpack(r) for r in rows]

    def get(self,lead_id:int):
        with self.connect() as con:
            return self.unpack(con.execute('SELECT * FROM leads WHERE id=?',(lead_id,)).fetchone())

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
            return dict(row) if row else None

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
                    con.execute('DELETE FROM organizations WHERE id=?',(org_id,))
                    for lead in moved:
                        crm.add_event(con,lead['id'],'organization_merged',{'canonical_id':canonical,'inn':updates['inn']},'user')
                    org_id=canonical
            cols=list(updates)
            con.execute('UPDATE organizations SET '+','.join(k+'=?' for k in cols)+
                        ",verified_at=?, enriched_at=? WHERE id=?",
                        [*updates.values(),crm.utcnow(),crm.utcnow(),org_id])
            for lead in con.execute('SELECT id FROM leads WHERE organization_id=?',(org_id,)).fetchall():
                crm.add_event(con,lead['id'],'organization_verified',{'updated_fields':cols},'user')
            return org_id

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
        crm.add_event(con,lead['id'],'employer_enriched',{'source':'hh','fields':['name','website','source_url']})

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

    @staticmethod
    def _queue_pipeline(con, lead_id, force=False):
            lead=con.execute('SELECT * FROM leads WHERE id=?',(lead_id,)).fetchone()
            if not lead:return None
            version=crm.version_key(dict(lead))
            active=con.execute('''SELECT id,status FROM processing_jobs WHERE lead_id=? AND stage<>'classify'
                AND status IN ('queued','running')
                AND (version_key=? OR version_key LIKE ?) ORDER BY id DESC LIMIT 1''',
                (lead_id,version,version+':%')).fetchone()
            if active:
                return {**dict(active),'created':False}
            if force:
                version += ':'+uuid4().hex
            else:
                previous=con.execute('''SELECT id,status FROM processing_jobs WHERE lead_id=? AND stage='analyze'
                    AND (version_key=? OR version_key LIKE ?) ORDER BY id DESC LIMIT 1''',
                    (lead_id,version,version+':%')).fetchone()
                if previous:
                    return {**dict(previous),'created':False}
            job=crm.add_job(con,lead_id,'analyze',version)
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

    def claim_next(self):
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
            row=con.execute("SELECT * FROM processing_jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not row:return None
            claimed=con.execute('''UPDATE processing_jobs SET status='running',attempts=attempts+1,
                started_at=CURRENT_TIMESTAMP WHERE id=? RETURNING *''',(row['id'],)).fetchone()
            lead=con.execute('SELECT * FROM leads WHERE id=?',(row['lead_id'],)).fetchone()
            if row['stage'] != 'classify' and crm.matches_version(row['version_key'],dict(lead)):
                con.execute("UPDATE leads SET pipeline_state='processing' WHERE id=?",(row['lead_id'],))
            return dict(claimed)

    def finish_job(self,job,success,error='',result=None):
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
            con.execute('''UPDATE processing_jobs SET status=?,error=?,finished_at=CURRENT_TIMESTAMP
                           WHERE id=?''',(status,error[:1500] if status=='failed' else '',job['id']))
            if success and is_current and job['stage'] in ('analyze','enrich'):
                next_stage='enrich' if job['stage']=='analyze' else 'draft'
                crm.add_job(con,job['lead_id'],next_stage,job['version_key'])
            if is_current and job['stage'] != 'classify':
                con.execute('UPDATE leads SET pipeline_state=? WHERE id=?',
                            ('ready' if success and job['stage']=='draft' else 'failed' if not success else 'queued',job['lead_id']))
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
            newer=con.execute('''SELECT 1 FROM processing_jobs WHERE lead_id=? AND stage='analyze'
                AND id>? AND (version_key=? OR version_key LIKE ?)''',
                (row['lead_id'],row['id'],version,version+':%')).fetchone()
            if newer and row['stage'] != 'classify':
                raise ValueError('Для объявления уже запущена более новая обработка')
            con.execute("UPDATE processing_jobs SET status='queued',error='',started_at=NULL,finished_at=NULL WHERE id=?",(job_id,))
            if row['stage'] != 'classify':
                con.execute("UPDATE leads SET pipeline_state='queued' WHERE id=?",(row['lead_id'],))
            crm.add_event(con,row['lead_id'],'job_retried',{'job_id':job_id,'stage':row['stage']},'user')
            return {'id':job_id,'status':'queued'}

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
            row=con.execute('''SELECT COUNT(*) total, SUM(CASE WHEN score>=60 THEN 1 ELSE 0 END) promising,
                SUM(CASE WHEN project_type='Проект / частичная' THEN 1 ELSE 0 END) projects,
                SUM(CASE WHEN favorite=1 THEN 1 ELSE 0 END) favorites,
                SUM(CASE WHEN demo=1 THEN 1 ELSE 0 END) demo,
                SUM(CASE WHEN demo=0 THEN 1 ELSE 0 END) live FROM leads''').fetchone()
            result={k:int(row[k] or 0) for k in row.keys()}
            result['organizations']=con.execute('SELECT COUNT(*) FROM organizations').fetchone()[0]
            result['queued_jobs']=con.execute("SELECT COUNT(*) FROM processing_jobs WHERE status='queued'").fetchone()[0]
            result['classified'] = con.execute("SELECT COUNT(*) FROM leads WHERE verified_configs IS NOT NULL").fetchone()[0]
            return result
