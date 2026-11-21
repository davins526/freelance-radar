"""Deduplication and replay idempotence on the acceptance database."""
import json
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radar.storage import Store


def host_path(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return ''
    return urlunsplit((parts.scheme, parts.netloc.lower().replace('www.', ''), parts.path.rstrip('/'), '', ''))


def main():
    store = Store(Path(sys.argv[1]))
    leads = store.list(limit=None)
    masters = {row['id'] for row in leads if row.get('master_id') in (None, row['id'])}
    identities = Counter()
    for row in leads:
        identities[host_path(row['url'])] += 1
    shared = {url: count for url, count in identities.items() if count > 1 and url}
    candidates = 0
    with store.connect() as con:
        candidates = con.execute('SELECT COUNT(*) FROM duplicate_candidates').fetchone()[0]
        links = con.execute('SELECT COUNT(*) FROM lead_identity WHERE master_id<>lead_id').fetchone()[0]
        before_leads = con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]
        before_jobs = con.execute('SELECT COUNT(*) FROM processing_jobs').fetchone()[0]
        payloads = [json.loads(row['payload']) for row in con.execute(
            "SELECT payload FROM publication_versions WHERE id IN "
            "(SELECT MAX(id) FROM publication_versions GROUP BY lead_id)")]
    added, outcomes = 0, Counter()
    for payload in payloads:
        publication = payload.get('publication') or payload
        lead = {
            'source': publication.get('source'), 'external_id': publication.get('external_id'),
            'title': publication.get('title'), 'employer': publication.get('employer') or '',
            'description': publication.get('description') or '', 'url': publication.get('url') or '',
            'published_at': publication.get('published_at') or '',
            'salary_from': publication.get('salary_from'), 'salary_to': publication.get('salary_to'),
            'currency': publication.get('currency') or '', 'employment': publication.get('employment') or '',
            'schedule': publication.get('schedule') or '', 'config_names': publication.get('config_names') or [],
            'config_kind': publication.get('config_kind') or '', 'project_type': publication.get('project_type') or '',
            'complexity': publication.get('complexity') or '', 'score': publication.get('score') or 0,
            'reasons': publication.get('reasons') or [], 'risks': publication.get('risks') or [],
            'questions': publication.get('questions') or [], 'reply': publication.get('reply') or '',
            'demo': bool(publication.get('demo')), 'employer_id': publication.get('employer_id') or '',
            'deadline': publication.get('deadline') or '',
        }
        if not lead['source'] or not lead['external_id']:
            continue
        _, outcome = store.upsert(lead, auto_pipeline=True)
        outcomes[outcome] += 1
        added += outcome == 'added'
    with store.connect() as con:
        after_leads = con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]
        after_jobs = con.execute('SELECT COUNT(*) FROM processing_jobs').fetchone()[0]
        integrity = con.execute('PRAGMA quick_check').fetchone()[0]
        foreign = con.execute('PRAGMA foreign_key_check').fetchall()
    print(json.dumps({
        'leads': len(leads), 'masters': len(masters), 'identity_links': links,
        'duplicate_candidates': candidates, 'shared_urls': len(shared),
        'replay': dict(outcomes), 'replay_added': added,
        'leads_before_after': [before_leads, after_leads], 'jobs_before_after': [before_jobs, after_jobs],
        'integrity': integrity, 'foreign_key_rows': len(foreign)}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()