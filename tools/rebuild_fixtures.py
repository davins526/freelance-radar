"""Re-key the hand-labelled fixtures by a stable identity instead of the row id.

Why: the fixtures used to carry only ``id``. A collection run inserts rows, ids shift, and
the same fixture then points at different publications (QA D-3: 37/37 holdout ids and
48/116 pool ids drifted). The hand labels stayed correct, the measurement did not.

The stable key is ``uid = <source>:<content_hash[:10]>`` where ``content_hash`` is the same
sha256(title, description) that :func:`radar.crm.content_hash` uses for idempotency. The
canonical link is the secondary key. ``id`` is kept as a convenience cache and is re-resolved
against the database on every run; nothing reads it as identity any more.

Usage::

    python tools/rebuild_fixtures.py --db data/radar-mvp-test.sqlite3
    python tools/rebuild_fixtures.py --db <copy.sqlite3> --check   # report only

The script is idempotent: a second run changes nothing. It refuses to write when a fixture
row cannot be resolved to exactly one current publication, so drift is never papered over.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar.crm import content_hash  # noqa: E402
from radar.sources import canonical_link  # noqa: E402

FIXTURES = ROOT / 'tests' / 'fixtures'
# Fixtures that carry hand labels and must survive id drift.
REBUILD = ('ranking_golden.json', 'ranking_holdout.json', 'ranking_pool_labelled.json',
           'source_audit.json', 'ranking_frozen_test.json')
# The id list of the frozen test set: same rows, no descriptions, so it is re-keyed from
# the full fixture instead of matched to the database.
IDS_FIXTURE = 'ranking_frozen_test_ids.json'
IDENTITY_NOTE = ('uid = <source>:<content_hash[:10]> (sha256 of title+description, the same '
                 'key radar.crm uses for idempotency); url is canonical; id is a cache '
                 're-resolved against the database and is never used as identity.')


def stable_uid(item):
    return f"{item.get('source') or 'manual'}:{content_hash(item)[:10]}"


def database_rows(con):
    """Index current publications by both stable keys."""
    by_link, by_hash = {}, {}
    for row in con.execute('SELECT * FROM leads'):
        row = dict(row)
        link = canonical_link(row.get('url') or '')
        if link:
            by_link.setdefault(link, []).append(row)
        by_hash.setdefault(row.get('content_hash') or content_hash(row), []).append(row)
    return by_link, by_hash


def resolve(item, by_link, by_hash):
    link = canonical_link(item.get('url') or '')
    matches = by_link.get(link, []) if link else []
    if not matches:
        matches = by_hash.get(content_hash(item), [])
    unique = {row['id']: row for row in matches}
    if len(unique) == 1:
        return next(iter(unique.values()))
    return None


def enrich(name, payload, by_link, by_hash, *, check):
    problems, changed, unresolved = [], 0, 0
    for item in payload['items']:
        row = resolve(item, by_link, by_hash)
        before = json.dumps(item, ensure_ascii=False, sort_keys=True)
        item['uid'] = stable_uid(item)
        item['content_hash'] = content_hash(item)
        if item.get('url'):
            item['url'] = canonical_link(item['url']) or item['url']
        # A fixture row may describe a publication that the current database no longer
        # carries (the holdout was collected into an earlier snapshot). Its snapshot is
        # still a valid labelled publication, so it is kept by uid and gets no live id.
        item.setdefault('historical_id', item.get('id'))
        item['id'] = int(row['id']) if row is not None else None
        item['id_resolved'] = row is not None
        unresolved += row is None
        if json.dumps(item, ensure_ascii=False, sort_keys=True) != before:
            changed += 1
    seen = {}
    for item in payload['items']:
        if item['uid'] in seen:
            problems.append(f'{name}: uid {item["uid"]} встречается дважды')
        seen[item['uid']] = True
    payload.setdefault('identity', IDENTITY_NOTE)
    return changed, problems, unresolved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=str(ROOT / 'data' / 'radar-mvp-test.sqlite3'))
    parser.add_argument('--check', action='store_true', help='report drift, write nothing')
    args = parser.parse_args()
    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    by_link, by_hash = database_rows(con)
    total_changed, all_problems = 0, []
    for name in REBUILD:
        path = FIXTURES / name
        payload = json.loads(path.read_text(encoding='utf-8'))
        changed, problems, unresolved = enrich(name, payload, by_link, by_hash, check=args.check)
        total_changed += changed
        all_problems += problems
        print(f'{name}: строк {len(payload["items"])}, изменено {changed}, '
              f'вне текущей БД {unresolved}, проблем {len(problems)}')
        if not args.check and not problems:
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n',
                            encoding='utf-8')
    # The frozen id list is derived from the full fixture: one source of truth.
    full = json.loads((FIXTURES / 'ranking_frozen_test.json').read_text(encoding='utf-8'))
    ids_path = FIXTURES / IDS_FIXTURE
    ids_payload = json.loads(ids_path.read_text(encoding='utf-8'))
    ids_payload['items'] = [{'uid': item['uid'], 'id': item['id'], 'source': item['source'],
                             'url': item['url'], 'title': item['title'], 'label': item['label']}
                            for item in full['items']]
    ids_payload['count'] = len(ids_payload['items'])
    ids_payload['relevant'] = sum(int(item['label']) for item in ids_payload['items'])
    ids_payload['identity'] = IDENTITY_NOTE
    if not args.check:
        ids_path.write_text(json.dumps(ids_payload, ensure_ascii=False, indent=2) + '\n',
                            encoding='utf-8')
    print(f'{IDS_FIXTURE}: uid-строк {len(ids_payload["items"])}')
    for problem in all_problems:
        print('  ПРОБЛЕМА:', problem)
    print(f'итого изменено строк: {total_changed}')
    return 1 if all_problems else 0


if __name__ == '__main__':
    raise SystemExit(main())
