"""Offline evaluation of the feed order: precision@k, NDCG@k and weight calibration.

The fixture is the hand-labelled sample from ATLAS (``tests/fixtures/ranking_golden.json``)
plus the fresh collection holdout. Everything here is pure Python and stdlib: no
network, no model calls, no database — so the ranking regression is visible in a unit
test that runs in milliseconds.

The calibration searches the weight grid for the set that maximises precision@10 and
NDCG@10 on the labelled sample. It never writes by itself: the caller decides whether
to apply the result through ``RADAR_FEED_WEIGHTS`` (reproducible, versioned).
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from . import fixtures as fixture_store, scoring

FIXTURES = Path(__file__).resolve().parent.parent / 'tests' / 'fixtures'
DEFAULT_GRID = {
    'relevance': (20, 25, 30, 35, 40),
    'format': (10, 15, 20, 25, 30),
    'freshness': (5, 10, 15, 20, 25),
    'money': (5, 10, 15, 20, 25),
    'clarity': (5, 10, 15, 20),
}


def load_fixture(name='ranking_golden.json'):
    """Load a labelled fixture; identity is ``uid``, never the row id (QA D-3)."""
    return fixture_store.load(name)


def labels_of(items):
    return {item['uid']: int(item['label']) for item in items}


def precision_at(order, labels, k):
    """Share of relevant publications among the first ``k`` of the feed."""
    head = order[:k]
    return sum(labels.get(lead_id, 0) for lead_id in head) / k if k else 0.0


def ndcg_at(order, labels, k):
    """Discounted cumulative gain with binary labels, normalised by the ideal order."""
    dcg = sum((2 ** labels.get(lead_id, 0) - 1) / math.log2(position + 2)
              for position, lead_id in enumerate(order[:k]))
    ideal = sorted(labels.values(), reverse=True)[:k]
    idcg = sum((2 ** value - 1) / math.log2(position + 2) for position, value in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def metrics(order, labels, ks=(10, 20)):
    result = {f'precision@{k}': round(precision_at(order, labels, k), 3) for k in ks}
    result[f'ndcg@{ks[0]}'] = round(ndcg_at(order, labels, ks[0]), 3)
    result['labelled'] = len(labels)
    result['visible'] = len(order)
    return result


def rank_measured(measured, current=None, apply_gates=True):
    """Order measured publications exactly as the feed does (see ``scoring.order_key``)."""
    scored = []
    for item, measurement in measured:
        if apply_gates and measurement['gated']:
            continue
        combined = scoring.combine(measurement, current)
        scored.append((scoring.order_key(measurement, combined, item.get('id'),
                                         item.get('commercial_rank')), item, combined))
    scored.sort(key=lambda row: row[0], reverse=True)
    return scored


def evaluate(items, now=None, current=None, apply_gates=True):
    """Feed order, audit split and metrics for a labelled fixture.

    ``order`` and every metric are keyed by ``uid``; ``order_ids`` is the same order with the
    cached row ids for display only.
    """
    measured = [(item, scoring.measure(item, now)) for item in items]
    scored = rank_measured(measured, current, apply_gates)
    order = [item['uid'] for _, item, _ in scored]
    gated = [{'uid': item['uid'], 'id': item.get('id'), 'gate': measurement['gate'],
              'title': item['title']}
             for item, measurement in measured if measurement['gated']]
    labels = labels_of(items)
    return {'order': order, 'order_ids': [item.get('id') for _, item, _ in scored],
            'gated': gated,
            'scores': {item['uid']: combined['score'] for _, item, combined in scored},
            'metrics': metrics(order, labels),
            'labels': labels}


def calibrate(items, now=None, grid=None, base=None, objective=None):
    """Search the weight grid; returns candidates sorted by the objective, best first.

    The objective is lexicographic — precision@10, then NDCG@10, then precision@20 —
    with a final preference for the set closest to ``base`` so that a calibration that
    cannot improve the ranking leaves the published weights alone.
    """
    grid = grid or DEFAULT_GRID
    base = dict(base or scoring.DEFAULT_WEIGHTS)
    labels = labels_of(items)
    measured = [(item, scoring.measure(item, now)) for item in items]
    keys = list(scoring.FACTOR_ORDER)

    def candidates():
        def walk(index, current):
            if index == len(keys):
                yield dict(current)
                return
            key = keys[index]
            for value in grid.get(key, (base[key],)):
                current[key] = value
                yield from walk(index + 1, current)
        yield from walk(0, {})

    results = []
    for weights in candidates():
        order = [item['uid'] for _, item, _ in rank_measured(measured, weights)]
        score = (precision_at(order, labels, 10), ndcg_at(order, labels, 10),
                 precision_at(order, labels, 20),
                 -sum(abs(weights[key] - base[key]) for key in keys))
        results.append({'weights': weights, 'order': order, 'objective': score,
                        'metrics': metrics(order, labels)})
    results.sort(key=lambda row: row['objective'], reverse=True)
    return results


def summary(result):
    """One-line «было / стало» for the report and the CLI."""
    return ', '.join(f'{key}={value}' for key, value in result.items())


# ---------------------------------------------------------------------------
# Outcome-based calibration (only once enough real outcomes exist)
# ---------------------------------------------------------------------------
MIN_OUTCOMES = 100
POSITIVE_OUTCOMES = ('outreach', 'customer_replied', 'taken_to_work')


def outcome_samples(store):
    """Factor vectors of the leads that were actually shown, with their outcome.

    Exposure is the denominator: a lead that was never displayed cannot be counted as
    «not interesting». The factor values come from the stored explanation of the score
    that was live when the lead was shown, so the fit is reproducible.
    """
    with store.connect() as con:
        rows = con.execute('''SELECT e.lead_id, l.rank_factors,
                   MAX(CASE WHEN ev.details LIKE '%"outcome": "outreach"%' THEN 1 ELSE 0 END) AS outreach,
                   MAX(CASE WHEN ev.details LIKE '%"outcome": "customer_replied"%' THEN 1 ELSE 0 END) AS replied,
                   MAX(CASE WHEN ev.details LIKE '%"outcome": "taken_to_work"%' THEN 1 ELSE 0 END) AS taken
            FROM ranking_exposures e
            JOIN leads l ON l.id = e.lead_id
            LEFT JOIN lead_events ev ON ev.lead_id = e.lead_id AND ev.type = 'rank_outcome'
            GROUP BY e.lead_id''').fetchall()
    samples = []
    for row in rows:
        try:
            factors = json.loads(row['rank_factors'] or '[]')
        except ValueError:
            continue
        values = {item['key']: item['value'] for item in factors if isinstance(item, dict)}
        vector = [0.5 if values.get(key) is None else max(0.0, min(1.0, float(values[key]) / 100))
                  for key in scoring.FACTOR_ORDER]
        label = 1 if (row['outreach'] or row['replied'] or row['taken']) else 0
        samples.append((vector, label))
    return samples


def fit_logistic(samples, *, epochs=400, rate=0.35, l2=0.01):
    """Plain gradient descent on the same five factors; stdlib only, deterministic."""
    width = len(scoring.FACTOR_ORDER)
    weights = [0.1] * width
    bias = 0.0
    if not samples:
        return {'weights': weights, 'bias': bias, 'samples': 0}
    for _ in range(epochs):
        gradient = [0.0] * width
        bias_gradient = 0.0
        for vector, label in samples:
            z = bias + sum(w * x for w, x in zip(weights, vector))
            probability = 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))
            error = probability - label
            bias_gradient += error
            for index, value in enumerate(vector):
                gradient[index] += error * value
        scale = 1 / len(samples)
        bias -= rate * bias_gradient * scale
        for index in range(width):
            weights[index] -= rate * (gradient[index] * scale + l2 * weights[index])
    return {'weights': [round(w, 4) for w in weights], 'bias': round(bias, 4),
            'samples': len(samples)}


def weights_from_logistic(fit, total=90):
    """Turn coefficients into the integer weights the explainable score uses.

    Negative coefficients become zero: the score keeps only positive evidence, and the
    risk factor already carries the penalties. The result is scaled to the same total
    as the starting weights so the 0..100 range does not change meaning.
    """
    positive = [max(0.0, value) for value in fit['weights']]
    scale = sum(positive) or 1.0
    return {key: max(0, round(value / scale * total))
            for key, value in zip(scoring.FACTOR_ORDER, positive)}
