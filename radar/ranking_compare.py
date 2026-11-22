"""Offline comparison of feed orderings on frozen hand labels (``ranking/compare/1``).

The owner refused to call the ranking «done» because one formula exists. This module
answers the measurable question instead: on the same frozen test set, does the
explainable score beat the old heuristic, and does fitting its weights on the
calibration sample actually help?

Four approaches are compared, all on local text only (no network, no model calls):

``A``
    the legacy heuristic ``score`` from :func:`radar.core.normalize_vacancy`
    (base 40 plus bonuses), sorted the way the old feed sorted: score, freshness,
    budget, dossier priority, id. No gates.
``B``
    ``ranking/2`` with the hand-picked weights and the full hard-gate set.
``C``
    ``ranking/2`` with weights fitted by coordinate/grid search **on the train
    sample only** (``ranking_golden.json``), applied unchanged to the test set.
``D``
    ``ranking/2`` with only the structural gates (resume, offer, expired, not-1C);
    answers «не теряем ли релевантные заказы из-за строгости ворот».

Metrics: precision@10, precision@20, NDCG@10, recall@20 and the share of junk in
the top-10. The test fixture is frozen: ``tests/fixtures/ranking_frozen_test.json``,
its id list is ``ranking_frozen_test_ids.json`` for QA. Nothing here writes to the
database or to the environment.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from . import fixtures as fixture_store, ranking_eval, scoring
from .core import (COMPLEX_RE, CONFIG_PATTERNS, FULL_RE, ONE_C_RE, ONE_C_SOURCES,
                   PROJECT_RE, SIMPLE_RE, SMALL_SCOPE_RE, configuration_kind)

VERSION = 'ranking/compare/1'
FIXTURES = Path(__file__).resolve().parent.parent / 'tests' / 'fixtures'
TRAIN_FIXTURE = 'ranking_golden.json'
TEST_FIXTURE = 'ranking_frozen_test.json'
TEST_IDS_FIXTURE = 'ranking_frozen_test_ids.json'
POOL_FIXTURE = 'ranking_pool_labelled.json'

APPROACHES = {
    'A': 'старый эвристический score (baseline), без ворот',
    'B': 'ranking/2, ручные веса + все ворота',
    'C': 'ranking/2, веса подобраны на train (golden60)',
    'D': 'ranking/2, только структурные ворота',
}
# Gates kept by approach D: a resume, an advertisement, an expired publication and a
# non-1C text are structural facts, not heuristics. Staff/equipment/study/other-role/
# no-link are the strict ones whose cost we want to measure.
STRUCTURAL_GATES = frozenset({'resume', 'offer', 'expired', 'not_1c'})


def load_fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))


def with_uid(items):
    """Every fixture row gets a stable identity: ``source:content_hash``, never ``source:id``."""
    return [fixture_store.enrich(item) for item in items]


def labels_of(items):
    return {item['uid']: int(item['label']) for item in items}


# ---------------------------------------------------------------------------
# A. Legacy heuristic
# ---------------------------------------------------------------------------
def legacy_score(lead):
    """Reproduce the ingestion-time ``score`` of :func:`radar.core.normalize_vacancy`.

    The stored column was written by that function; the frozen fixtures carry only the
    publication fields, so the arithmetic is replayed here. ``is_project`` follows the
    same rule as the original: a project marker in the text (the stored rows do not keep
    hh's ``employment_form`` id, and the feed never had it either).
    """
    text = ' '.join(str(lead.get(key) or '') for key in
                    ('title', 'description', 'employment', 'schedule'))
    one_c = bool(ONE_C_RE.search(text) or lead.get('source') in ONE_C_SOURCES)
    configs = [name for name, pattern in CONFIG_PATTERNS.items()
               if re.search(pattern, text, re.I)] if one_c else []
    kind = configuration_kind(text) if one_c else 'Не определено'
    is_project = bool(PROJECT_RE.search(text))
    is_full = bool(FULL_RE.search(text))
    is_simple = bool(SMALL_SCOPE_RE.search(text) or (one_c and SIMPLE_RE.search(text)))
    is_complex = bool(COMPLEX_RE.search(text))
    score = 40
    if 'РКБ / ЖКХ' in configs:
        score += 20
    if 'БП' in configs:
        score += 10
    if is_project:
        score += 20
    if is_simple:
        score += 12
    if is_full and not is_project:
        score -= 26
    if is_complex:
        score -= 15
    if kind.startswith('Самописная'):
        score -= 9
    return max(0, min(100, score))


def _published(lead):
    """Sortable publication time; ``None`` sorts last, like the SQL ``DESC``."""
    return scoring._parse_datetime(lead.get('published_at'))


def legacy_order(items, now=None):
    """Order the way the pre-``ranking/2`` feed did: score, freshness, budget, id."""
    def key(item):
        when = _published(item)
        budget = max([v for v in (item.get('salary_to'), item.get('salary_from'))
                      if isinstance(v, (int, float))] or [0])
        return (legacy_score(item), when.timestamp() if when else -1, budget,
                item.get('commercial_rank') if item.get('commercial_rank') is not None else -1,
                int(item.get('id') or 0), item['uid'])
    return [item['uid'] for item in sorted(items, key=key, reverse=True)]


# ---------------------------------------------------------------------------
# B/C/D. ranking/2
# ---------------------------------------------------------------------------
def v2_rank(items, now=None, weights=None, open_gates=()):
    """Feed order of ``ranking/2``; ``open_gates`` lets the named gates through."""
    current = dict(weights or scoring.DEFAULT_WEIGHTS)
    open_gates = frozenset(open_gates)
    scored = []
    for item in items:
        measurement = scoring.measure(item, now)
        if measurement['gated'] and measurement['gate'] not in open_gates:
            continue
        combined = scoring.combine(measurement, current, risk_cap=scoring.RISK_MAX)
        key = scoring.order_key(measurement, combined, None, item.get('commercial_rank'))
        scored.append((key + (item['uid'],), item, combined))
    scored.sort(key=lambda row: row[0], reverse=True)
    return [item['uid'] for _, item, _ in scored], scored


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def precision_at(order, labels, k):
    return sum(labels.get(uid, 0) for uid in order[:k]) / k if k else 0.0


def ndcg_at(order, labels, k):
    dcg = sum(labels.get(uid, 0) / math.log2(position + 2)
              for position, uid in enumerate(order[:k]))
    ideal = sorted(labels.values(), reverse=True)[:k]
    idcg = sum(value / math.log2(position + 2) for position, value in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def recall_at(order, labels, k):
    relevant = sum(labels.values())
    if not relevant:
        return 0.0
    return sum(labels.get(uid, 0) for uid in order[:k]) / relevant


def metrics(order, labels, k=(10, 20)):
    total = sum(labels.values())
    return {
        f'precision@{k[0]}': round(precision_at(order, labels, k[0]), 3),
        f'precision@{k[1]}': round(precision_at(order, labels, k[1]), 3),
        f'ndcg@{k[0]}': round(ndcg_at(order, labels, k[0]), 3),
        f'recall@{k[1]}': round(recall_at(order, labels, k[1]), 3),
        f'junk@{k[0]}': round(1 - precision_at(order, labels, k[0]), 3),
        'relevant': total,
        'visible': len(order),
    }


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------
_CALIB_CACHE = {}


def calibration(train_items, now=None):
    """Full grid search on the calibration sample, cached per process."""
    key = (len(train_items), str(now))
    if key not in _CALIB_CACHE:
        _CALIB_CACHE[key] = ranking_eval.calibrate(train_items, now=now)
    return _CALIB_CACHE[key]


def fit_weights(train_items, now=None):
    """Fit ``ranking/2`` weights on the calibration sample only (never on test).

    Cached per process: the grid is 2 500 sets over 60 leads, and the comparison runs
    it for the test set, the pool and the train table alike.
    """
    best = calibration(train_items, now)[0]
    return best['weights'], best['metrics'], best['objective']


def stability(train_items, test_items, test_now=None, train_now=None):
    """How much the weights that are optimal on train disagree on the frozen test.

    If almost every grid point is optimal on the calibration sample, then «fit the
    weights» is not a decision the data supports — and the spread of the test metric
    across those optima says whether the choice matters at all.
    """
    candidates = calibration(train_items, train_now)
    best = candidates[0]['objective'][:3]
    optimal = [row for row in candidates if row['objective'][:3] == best]
    items = with_uid(test_items)
    labels = labels_of(items)
    seen, spread = set(), {}
    for row in optimal:
        signature = tuple(row['weights'][key] for key in scoring.FACTOR_ORDER)
        if signature in seen:
            continue
        seen.add(signature)
        measured = metrics(v2_rank(items, test_now, row['weights'])[0], labels)
        spread[signature] = (measured['precision@10'], measured['ndcg@10'],
                             measured['recall@20'])
    return {'grid': len(candidates), 'optimal': len(optimal), 'distinct': len(seen),
            'objective': best,
            'test_precision10': _histogram(value[0] for value in spread.values()),
            'test_recall20': _histogram(value[2] for value in spread.values())}


def _histogram(values):
    counts = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items(), reverse=True))


def compare(items, now=None, weights=None):
    """Run A/B/C/D on one labelled set and return orders plus metrics."""
    items = with_uid(items)
    labels = labels_of(items)
    train_items = load_fixture(TRAIN_FIXTURE)['items']
    fitted, train_metrics, objective = fit_weights(train_items, load_fixture(TRAIN_FIXTURE)['now'])
    orders = {
        'A': legacy_order(items, now),
        'B': v2_rank(items, now, weights)[0],
        'C': v2_rank(items, now, fitted)[0],
        'D': v2_rank(items, now, weights, open_gates=set(scoring.GATES) - STRUCTURAL_GATES)[0],
    }
    result = {key: {'order': order, 'metrics': metrics(order, labels)}
              for key, order in orders.items()}
    for key, row in result.items():
        row['gated_out_relevant'] = sorted(
            uid for uid, label in labels.items() if label and uid not in row['order'])
    result['_fitted_weights'] = fitted
    result['_train_metrics'] = train_metrics
    result['_objective'] = objective
    return result


def table(rows, title):
    """Markdown table «подход → precision@10 → … → мусор в топ-10»."""
    head = ('| подход | precision@10 | precision@20 | NDCG@10 | recall@20 | мусор в топ-10 |'
            ' видно лидов | потеряно релевантных |')
    lines = [f'### {title}', '', head, '|' + '---|' * 9]
    for key in ('A', 'B', 'C', 'D'):
        row = rows[key]
        m = row['metrics']
        lines.append(f"| {key} | {m['precision@10']:.3f} | {m['precision@20']:.3f} | "
                     f"{m['ndcg@10']:.3f} | {m['recall@20']:.3f} | {m['junk@10']:.3f} | "
                     f"{m['visible']} | {len(row['gated_out_relevant'])} |")
    return '\n'.join(lines)


def choose(rows):
    """Best precision@10 whose recall@20 is not below the baseline's, else the baseline.

    Returns ``(key, reason)``. One publication moves precision@10 by 0.1 and recall@20
    by 0.1 on the 40-item frozen test, so a smaller gain is not a gain at all: in that
    case the simpler approach (B) stays.
    """
    base = rows['A']['metrics']
    noise = 0.1  # one publication in the top-10 / one relevant publication
    ranked = sorted(('B', 'C', 'D'),
                    key=lambda key: (rows[key]['metrics']['precision@10'],
                                     rows[key]['metrics']['ndcg@10'],
                                     rows[key]['metrics']['recall@20']), reverse=True)
    for key in ranked:
        row = rows[key]['metrics']
        if row['recall@20'] + 1e-9 < base['recall@20']:
            continue
        if row['precision@10'] - base['precision@10'] >= noise - 1e-9:
            return key, (f'{key}: precision@10 {row["precision@10"]:.3f} против '
                         f'{base["precision@10"]:.3f} у baseline при recall@20 '
                         f'{row["recall@20"]:.3f} ≥ {base["recall@20"]:.3f}')
        return 'B', (f'разница с baseline меньше одного лида ({noise:.1f}): '
                     f'{row["precision@10"]:.3f} против {base["precision@10"]:.3f} — '
                     'усложнение не оправдано, остаётся B')
    return 'B', 'ни один подход не улучшил precision@10 при сохранении recall@20'


def report(test_items=None, now=None):
    """Full report: frozen test, the natural pool and the train sample, as markdown."""
    test = test_items or load_fixture(TEST_FIXTURE)['items']
    test_now = now or load_fixture(TEST_FIXTURE)['now']
    pool = load_fixture(POOL_FIXTURE)['items']
    train = load_fixture(TRAIN_FIXTURE)['items']
    train_now = load_fixture(TRAIN_FIXTURE)['now']
    test_rows = compare(test, test_now)
    pool_rows = compare(pool, test_now)
    train_rows = compare(train, train_now)
    chosen, why = choose(test_rows)
    stable = stability(train, test, test_now, train_now)
    parts = [table(test_rows, 'Frozen test (40 лидов, выбор по этой таблице)'),
             table(pool_rows, 'Весь размеченный пул (116 лидов, справочно)'),
             table(train_rows, 'Train / калибровка golden60 (НЕ для выбора)'),
             '', '### Устойчивость весов',
             f"Сетка: {stable['grid']} наборов; оптимальных на train "
             f"{stable['objective']}: {stable['optimal']}; различных: {stable['distinct']}.",
             f"precision@10 на frozen test по всем train-оптимальным наборам: "
             f"{stable['test_precision10']}; recall@20: {stable['test_recall20']}.",
             '', f'**Выбор: {chosen}** — {why}.',
             '', 'Веса C: ' + json.dumps(test_rows['_fitted_weights'], sort_keys=True),
             'Метрики C на train: ' + json.dumps(test_rows['_train_metrics'], sort_keys=True)]
    return '\n'.join(parts), chosen, test_rows, pool_rows, train_rows


def main():
    text, chosen, *_ = report()
    print(text)
    print()
    print('test ids:', len(load_fixture(TEST_IDS_FIXTURE)['items']), 'chosen:', chosen)


if __name__ == '__main__':
    main()
