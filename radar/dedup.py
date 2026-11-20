"""Conservative cross-platform grouping; aliases and uncertain matches remain auditable."""
from datetime import timedelta
from hashlib import sha256
import json
import re

from .dossier import stamp
from .sources import canonical_link


def folded(text):
    return ' '.join(re.findall(r'\w+', (text or '').casefold().replace('ё', 'е')))


def setup(con):
    con.execute('''CREATE TABLE IF NOT EXISTS publication_aliases (
        source TEXT NOT NULL, external_id TEXT NOT NULL, lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
        PRIMARY KEY(source,external_id))''')
    con.execute('''CREATE TABLE IF NOT EXISTS lead_identity (
        lead_id INTEGER PRIMARY KEY REFERENCES leads(id) ON DELETE CASCADE,
        master_id INTEGER NOT NULL, canonical_url TEXT NOT NULL, fingerprint TEXT NOT NULL, normalized_title TEXT NOT NULL
    )''')
    for column in ('master_id', 'canonical_url', 'fingerprint', 'normalized_title'):
        con.execute(f'CREATE INDEX IF NOT EXISTS idx_identity_{column} ON lead_identity({column})')
    con.execute('''CREATE TABLE IF NOT EXISTS duplicate_candidates (
        lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
        candidate_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
        reason TEXT NOT NULL, PRIMARY KEY(lead_id,candidate_id))''')


def record_alias(con, lead, lead_id):
    con.execute('''INSERT INTO publication_aliases(source,external_id,lead_id) VALUES(?,?,?)
        ON CONFLICT(source,external_id) DO UPDATE SET lead_id=excluded.lead_id''', (lead['source'], lead['external_id'], lead_id))


def index(con, lead):
    if lead['demo']:
        return None
    title, body, company = map(folded, (lead['title'], lead['description'], lead['employer']))
    link = canonical_link(lead['url'])
    budget = [lead['salary_from'], lead['salary_to'], (lead.get('currency') or '').upper()]
    key = sha256(json.dumps([title, body, company, budget], ensure_ascii=False).encode()).hexdigest() if company and len(body) >= 100 and not lead['description_excerpt'] else ''
    existing = con.execute('SELECT master_id FROM lead_identity WHERE lead_id=?', (lead['id'],)).fetchone()
    master = existing[0] if existing else lead['id']
    has_members = con.execute('SELECT 1 FROM lead_identity WHERE master_id=? AND lead_id<>? LIMIT 1',
                              (lead['id'],lead['id'])).fetchone()
    if master == lead['id'] and not has_members:
        rows = con.execute('''SELECT i.master_id,i.canonical_url,l.published_at FROM lead_identity i
            JOIN leads l ON l.id=i.lead_id WHERE i.lead_id<>? AND l.source<>? AND
            ((?<>'' AND i.canonical_url=?) OR (?<>'' AND i.fingerprint=?)) ORDER BY i.master_id LIMIT 30''',
            (lead['id'],lead['source'],link,link,key,key)).fetchall()
        current_date = stamp(lead['published_at'])
        matches = {row['master_id'] for row in rows if link and row['canonical_url'] == link or (
            current_date and stamp(row['published_at']) and abs(current_date-stamp(row['published_at'])) <= timedelta(days=7))}
        if len(matches) == 1:
            master = matches.pop()
    con.execute('''INSERT INTO lead_identity VALUES(?,?,?,?,?) ON CONFLICT(lead_id) DO UPDATE SET
        master_id=excluded.master_id,canonical_url=excluded.canonical_url,fingerprint=excluded.fingerprint,
        normalized_title=excluded.normalized_title''', (lead['id'], master, link, key, title))
    con.execute('DELETE FROM duplicate_candidates WHERE lead_id=?', (lead['id'],))
    if len(title) >= 12:
        con.execute('''INSERT OR IGNORE INTO duplicate_candidates
            SELECT ?,i.lead_id,'Одинаковый нормализованный заголовок; нужны подтверждающие признаки'
            FROM lead_identity i JOIN leads l ON l.id=i.lead_id WHERE i.normalized_title=?
            AND i.master_id<>? AND l.source<>? LIMIT 20''', (lead['id'],title,master,lead['source']))
    return master if master != lead['id'] and (not existing or existing[0] != master) else None