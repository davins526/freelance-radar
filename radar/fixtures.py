"""Stable identity for hand-labelled fixtures.

A fixture used to be a list of ``id`` values copied from one database snapshot. A later
collection inserts rows, ids shift, and the same fixture silently points at other
publications (QA D-3: 37/37 holdout ids, 48/116 pool ids). The hand labels stayed right;
the measurement did not.

The identity is now the publication itself: ``uid = <source>:<content_hash[:10]>`` where
``content_hash`` is :func:`radar.crm.content_hash` — the same sha256(title, description)
the store uses for idempotency. ``id`` is a convenience cache and may be ``None`` when the
row is no longer in the database; nothing reads it as identity.
"""
from __future__ import annotations

import json
from pathlib import Path

from .crm import content_hash
from .sources import canonical_link

FIXTURES = Path(__file__).resolve().parent.parent / 'tests' / 'fixtures'


def uid_of(item):
    """The stable key of a fixture row."""
    return f"{item.get('source') or 'manual'}:{content_hash(item)[:10]}"


def enrich(item):
    """Return a copy carrying the recomputed ``content_hash`` and ``uid``."""
    item = dict(item)
    item['content_hash'] = content_hash(item)
    item['uid'] = item.get('uid') or uid_of(item)
    if item.get('url'):
        item['url'] = canonical_link(item['url']) or item['url']
    return item


def load(name):
    """Load a fixture and give every row its stable identity."""
    payload = json.loads((FIXTURES / name).read_text(encoding='utf-8'))
    payload['items'] = [enrich(item) for item in payload['items']]
    return payload


def identity_problems(name, items):
    """Rule violations that would make the labels ambiguous again."""
    problems = []
    seen = {}
    for item in items:
        expected_hash = content_hash(item)
        if item.get('content_hash') != expected_hash:
            problems.append(f"{name}: {item.get('uid')} content_hash не совпадает с текстом")
        expected_uid = uid_of(item)
        if item.get('uid') != expected_uid:
            problems.append(f"{name}: uid {item.get('uid')} должен быть {expected_uid}")
        if item['uid'] in seen:
            problems.append(f"{name}: uid {item['uid']} встречается дважды")
        seen[item['uid']] = True
    return problems
