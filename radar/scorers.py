"""Four ranking approaches behind one interface: ``score_lead(lead) -> float``.

The comparison in :mod:`radar.ranking_compare` answered «какой порядок лучше» by
re-implementing each approach as an *ordering* function. The offline harness
(:mod:`radar.eval_ranking`) needs the opposite: one pure scoring function per
approach, so the harness alone decides the order, the tie-breaks and the metrics.
This module is that adapter layer. It adds no ranking rules of its own — every
number comes from code that already exists:

``A`` — baseline
    A thin adapter over the legacy heuristic: the publication is mapped to the
    hh-shaped payload and passed to :func:`radar.core.normalize_vacancy`, whose
    ``score`` column fed the feed before ``ranking/2``. The arithmetic is *not*
    copied here, so the baseline cannot drift away from the code that wrote the
    historical scores.

``B`` — hand weights, all gates
    ``ranking/2`` (:mod:`radar.scoring`): five factors, the hand-picked weights
    :data:`radar.scoring.DEFAULT_WEIGHTS` (30/20/15/15/10, risk −20) and the full
    hard-gate set. Weights are taken from the constant, not from
    :func:`radar.scoring.weights`, so ``RADAR_FEED_WEIGHTS`` in the environment
    cannot silently change a comparison run.

``C`` — weights fitted on train only
    The same ``ranking/2`` formula, with the weights chosen by a fixed grid search
    over ``ranking_golden.json`` (the 60-lead calibration sample, «golden60»).
    The objective is the harness's own numbers, lexicographic: precision@10, then
    NDCG@10, then precision@20, then recall@20, then the set closest to the hand
    weights, then a fixed weight order — so the argmax is unique and the search is
    reproducible. Only stdlib is used; no sklearn/scipy/optuna. The frozen test
    fixture is never opened by the fit: :func:`fit_weights` loads
    :data:`radar.eval_ranking.TRAIN_FIXTURE` and nothing else.

``D`` — weakened gates
    ``ranking/2`` with the hand weights, but with a subset of the hard gates
    switched off, to measure what strictness costs. **Kept** (structural facts, not
    heuristics): ``resume`` (резюме соискателя), ``offer`` (услуги/реклама/аренда),
    ``expired`` (срок истёк), ``not_1c`` (не 1С). **Switched off**, i.e. such a lead
    is scored and may enter the feed: ``staff`` (штатная вакансия), ``no_link``
    (нет ссылки на первоисточник), ``leadgen`` (поиск клиентов / лидогенерация),
    ``equipment`` (оборудование и инфраструктура), ``study`` (учебное/тестовое
    задание), ``other_role`` (другая роль, не 1С-разработка). A gated-out lead
    keeps its gate in :func:`evaluate_lead`; it is simply not excluded from the
    order.

Contract
--------
Every approach is a pure function of the lead and an explicit ``now``; C additionally
depends on the fitted weights, computed once per process from golden60
(:func:`clear_cache` forces a fresh fit):

* ``score_lead(lead, approach='B', now=None) -> float`` — the unified interface;
* ``scorer('C')`` — the same function bound to one approach, for
  ``radar.eval_ranking.order_leads(leads, score_fn)``;
* ``evaluate_lead`` — score plus gate, weights and factor contributions;
* ``order_leads`` — deterministic order with gated leads dropped, ready for the
  harness metrics.

A lead excluded by gates returns :data:`GATED_SCORE` (``-1.0``, outside the
``0..100`` score range) instead of a number, so «исключён» is never confused with
«плохо оценён». Ordering must use :func:`order_leads`, which drops those rows.

No network, no database, no model call, no writes. ``now=None`` means the wall
clock (freshness is relative to it); pass the fixture's ``now`` for a reproducible
run.

What the first run showed (frozen test, 40 leads; train = golden60)
-------------------------------------------------------------------
* ``A`` is a coarse number (40..70 on the fixtures), and the harness breaks ties by
  id. That costs the baseline its original tie-breakers (freshness, budget, dossier
  priority): precision@10 is 0.0 through this interface against 0.4 when the legacy
  feed order is kept. Both numbers are true; the second one belongs to the old
  ordering chain, not to a score-only comparison.
* ``B`` and ``C`` order the frozen test identically and only differ from
  ``radar.ranking_compare.v2_rank`` inside equal-score groups (that function breaks
  ties by freshness/budget/id, the harness by id/uid).
* The C search cannot separate weights on golden60: 2468 of 2500 grid sets reach the
  winning (precision@10, NDCG@10, precision@20, recall@20) prefix, so the
  closeness-to-hand-weights tie-break returns the hand weights and C == B. The fit is
  reproducible, not informative — which is the finding, not a defect.
* ``D`` admits two more leads on the frozen test and no relevant lead is gated in
  either fixture: weakening the gates adds junk (precision@10 0.8 vs 0.9) without
  recovering anything. Note that ``radar.ranking_compare.v2_rank`` sorts a lead
  excluded by an *opened* gate last (``order_key`` still starts with the gate flag),
  which is why its D row equalled B; here an admitted lead is ordered by its score.
"""
from __future__ import annotations

from . import eval_ranking as harness
from . import scoring
from .core import normalize_vacancy

VERSION = 'ranking/scorers/1'

#: Score of a lead that a gate excluded. Outside ``SCORE_RANGE`` on purpose: it can
#: never be mistaken for a bad-but-visible lead, and it sorts last by construction.
GATED_SCORE = -1.0
SCORE_RANGE = (0.0, 100.0)

#: Hand-picked weights of ``ranking/2`` (t_d026f6cd). Read from the constant, not from
#: :func:`radar.scoring.weights`: the environment must not change a comparison run.
HAND_WEIGHTS = dict(scoring.DEFAULT_WEIGHTS)

#: Gates approach D keeps: structural facts, not heuristics.
STRUCTURAL_GATES = ('resume', 'offer', 'expired', 'not_1c')
#: Gates approach D switches off, in the canonical gate order (see module docstring).
WEAKENED_GATES = tuple(code for code in scoring.GATE_ORDER if code not in STRUCTURAL_GATES)

#: Fixed grids, in the canonical factor order. The product is 5*5*5*5*4 = 2500 sets,
#: the same grid ``radar.ranking_eval.DEFAULT_GRID`` uses, so the two searches are
#: comparable. Tuples, never sets: iteration order is part of the reproducibility.
GRID = {
    'relevance': (20, 25, 30, 35, 40),
    'format': (10, 15, 20, 25, 30),
    'freshness': (5, 10, 15, 20, 25),
    'money': (5, 10, 15, 20, 25),
    'clarity': (5, 10, 15, 20),
}

#: Per-process cache of the fitted weights. Filled lazily by :func:`c_weights`.
_C_FIT = {}


# ---------------------------------------------------------------------------
# A. Legacy heuristic — adapter only
# ---------------------------------------------------------------------------
def legacy_payload(lead):
    """Map a lead row to the hh-shaped payload :func:`radar.core.normalize_vacancy` reads.

    Nothing is computed here: the same fields the ingestion path stored are handed
    back under the names the normaliser expects (``name``/``description``/
    ``salary_range``/``alternate_url``). A field that is absent stays absent, so the
    normaliser's own defaults apply.
    """
    salary = {}
    for key, name in (('salary_from', 'from'), ('salary_to', 'to'), ('currency', 'currency')):
        value = lead.get(key)
        if value not in (None, ''):
            salary[name] = value
    payload = {
        'name': lead.get('title') or '',
        'description': lead.get('description') or '',
        'employment': lead.get('employment') or '',
        'schedule': lead.get('schedule') or '',
        'published_at': lead.get('published_at') or '',
        'deadline': lead.get('deadline') or '',
        'id': lead.get('id'),
        'alternate_url': lead.get('url') or '',
    }
    if salary:
        payload['salary_range'] = salary
    return payload


def score_a(lead, now=None):
    """Baseline: the legacy ``score`` from :func:`radar.core.normalize_vacancy`, 0..100.

    ``now`` is accepted for interface symmetry and ignored: the legacy heuristic
    never looked at time, and changing that would change the baseline.
    """
    payload = legacy_payload(lead)
    return float(normalize_vacancy(payload, source=lead.get('source') or 'hh')['score'])


# ---------------------------------------------------------------------------
# B / C / D. ranking/2 with different weights and gates
# ---------------------------------------------------------------------------
def _v2(lead, weights, now=None, open_gates=()):
    """Score one lead with ``ranking/2``; return ``(score, measurement, combined)``.

    ``open_gates`` names the gates that do not exclude the lead. ``combined`` is
    ``None`` for an excluded lead — there is no score to explain.
    """
    measurement = scoring.measure(lead, now)
    if measurement['gated'] and measurement['gate'] not in open_gates:
        return GATED_SCORE, measurement, None
    combined = scoring.combine(measurement, dict(weights), risk_cap=scoring.RISK_MAX)
    return float(combined['score']), measurement, combined


def score_b(lead, now=None):
    """``ranking/2`` with the hand weights and the full hard-gate set."""
    return _v2(lead, HAND_WEIGHTS, now)[0]


def score_c(lead, now=None):
    """``ranking/2`` with the weights fitted on golden60 (:func:`c_weights`)."""
    return _v2(lead, c_weights(), now)[0]


def score_d(lead, now=None):
    """``ranking/2`` with the hand weights and only the structural gates.

    Switched off (see the module docstring for the full wording): ``staff``,
    ``no_link``, ``leadgen``, ``equipment``, ``study``, ``other_role``.
    """
    return _v2(lead, HAND_WEIGHTS, now, open_gates=WEAKENED_GATES)[0]


# ---------------------------------------------------------------------------
# C. Weight fitting on the calibration sample only
# ---------------------------------------------------------------------------
def grid_sets(grid=None):
    """All weight sets of the grid, in a fixed order (factor order, tuple order).

    A generator, not a set: the order of evaluation is part of the determinism
    contract, and a set would make the search unreproducible.
    """
    grid = grid or GRID
    keys = list(scoring.FACTOR_ORDER)

    def walk(index, current):
        if index == len(keys):
            yield dict(current)
            return
        key = keys[index]
        for value in grid.get(key, (HAND_WEIGHTS[key],)):
            current[key] = value
            yield from walk(index + 1, current)

    yield from walk(0, {})


def _distance(weights):
    """Manhattan distance from the hand weights: the last preference before the tie-break."""
    return sum(abs(weights[key] - HAND_WEIGHTS[key]) for key in scoring.FACTOR_ORDER)


def _tiebreak(weights):
    """Fixed last tie-break: among equal candidates prefer smaller weights, in factor order."""
    return tuple(-weights[key] for key in scoring.FACTOR_ORDER)


def fit_weights(train=None, now=None, grid=None):
    """Fit ``ranking/2`` weights on the calibration sample, never on the frozen test.

    ``train`` is a loaded fixture (``radar.eval_ranking.load_train()`` by default);
    nothing else is opened. The objective is lexicographic and totally ordered, so
    two runs over the same grid return the same weights:

    ``(precision@10, NDCG@10, precision@20, recall@20, -distance, -weights)``

    Returns ``weights``, the train ``metrics`` of the winner, the ``objective``
    prefix, how many sets were ``evaluated`` and the fixture ``now`` used.
    """
    train = train or harness.load_train()
    items = train['items']
    now = now if now is not None else train.get('now')
    gold = harness.gold_of(items)
    measured = [(item, scoring.measure(item, now)) for item in items]
    best = None
    evaluated = 0
    for weights in grid_sets(grid):
        rows = []
        for item, measurement in measured:
            if measurement['gated']:
                continue
            combined = scoring.combine(measurement, weights, risk_cap=scoring.RISK_MAX)
            rows.append((harness.uid_of(item), float(combined['score']), item.get('id')))
        order = harness.rank_by_score(rows)
        metrics = harness.metrics(order, gold)
        objective = (metrics['precision@10'], metrics['ndcg@10'], metrics['precision@20'],
                     metrics['recall@20'], -_distance(weights), _tiebreak(weights))
        evaluated += 1
        if best is None or objective > best[0]:
            best = (objective, dict(weights), metrics)
    if best is None:
        raise ValueError('сетка весов пуста — подбор невозможен')
    return {'weights': best[1], 'metrics': best[2], 'objective': best[0][:5],
            'evaluated': evaluated, 'train': len(items), 'now': str(now),
            'version': VERSION}


def c_weights():
    """The fitted weights of approach C, computed once per process and copied out.

    The copy matters: a caller that mutates the returned dict must not change the
    scorer for everyone else.
    """
    if 'fit' not in _C_FIT:
        _C_FIT['fit'] = fit_weights()
    return dict(_C_FIT['fit']['weights'])


def c_fit():
    """Full :func:`fit_weights` result of approach C (weights, train metrics, objective)."""
    if 'fit' not in _C_FIT:
        _C_FIT['fit'] = fit_weights()
    fit = _C_FIT['fit']
    return {**fit, 'weights': dict(fit['weights']), 'metrics': dict(fit['metrics'])}


def clear_cache():
    """Drop the fitted weights; the next :func:`c_weights` runs the search again."""
    _C_FIT.clear()


# ---------------------------------------------------------------------------
# Unified interface
# ---------------------------------------------------------------------------
#: ``approach -> entry``. ``weights`` is ``None`` for the baseline, a callable for C
#: (the fit must stay lazy: importing this module reads no fixture).
APPROACHES = {
    'A': {'title': 'старый эвристический score (baseline), без ворот',
          'score': score_a, 'weights': None, 'open_gates': ()},
    'B': {'title': 'ranking/2, ручные веса + все ворота',
          'score': score_b, 'weights': lambda: dict(HAND_WEIGHTS), 'open_gates': ()},
    'C': {'title': 'ranking/2, веса подобраны на train (golden60)',
          'score': score_c, 'weights': c_weights, 'open_gates': ()},
    'D': {'title': 'ranking/2, ручные веса, только структурные ворота',
          'score': score_d, 'weights': lambda: dict(HAND_WEIGHTS),
          'open_gates': WEAKENED_GATES},
}


def _entry(approach):
    try:
        return APPROACHES[approach]
    except KeyError:
        raise ValueError(f'неизвестный подход {approach!r}; есть: '
                         f'{", ".join(APPROACHES)}') from None


def names():
    """Approach names in the canonical order ``('A', 'B', 'C', 'D')``."""
    return tuple(APPROACHES)


def score_lead(lead, approach='B', *, now=None):
    """The unified interface: one score 0..100 per lead, :data:`GATED_SCORE` if excluded."""
    return _entry(approach)['score'](lead, now)


class BoundScorer:
    """One approach bound to an explicit ``now``: ``scorer('C')(lead) -> float``."""

    __slots__ = ('approach', 'title', 'now')

    def __init__(self, approach, now=None):
        entry = _entry(approach)
        self.approach = approach
        self.title = entry['title']
        self.now = now

    def __call__(self, lead):
        return _entry(self.approach)['score'](lead, self.now)

    def __repr__(self):
        return f'BoundScorer({self.approach!r}, now={self.now!r})'


def scorer(approach='B', *, now=None):
    """Bind :func:`score_lead` to one approach; the result is ``score_fn(lead) -> float``."""
    return BoundScorer(approach, now)


def weights_of(approach):
    """Weights of an approach (``None`` for A); for C this triggers the fit once."""
    entry = _entry(approach)
    factory = entry['weights']
    return None if factory is None else factory()


def evaluate_lead(lead, approach='B', *, now=None):
    """Score plus everything needed to explain it: gate, weights, factor contributions.

    For A only ``score`` is filled: the legacy heuristic never reported factors.
    """
    entry = _entry(approach)
    if approach == 'A':
        return {'approach': 'A', 'score': score_a(lead, now), 'visible': True,
                'gate': '', 'gate_label': '', 'weights': None, 'factors': []}
    weights = weights_of(approach)
    value, measurement, combined = _v2(lead, weights, now, entry['open_gates'])
    return {'approach': approach, 'score': value, 'visible': combined is not None,
            'gate': measurement['gate'], 'gate_label': measurement['gate_label'],
            'weights': weights,
            'factors': [] if combined is None else combined['factors']}


def order_leads(leads, approach='B', *, now=None, k=None):
    """Deterministic order of the visible leads, as ``uid`` list.

    Gated leads are dropped (the feed never showed them), and equal scores are
    broken by the harness rule — score desc, numeric id asc, uid asc — so the
    result does not depend on the input order.
    """
    rows = []
    for lead in leads:
        value = score_lead(lead, approach, now=now)
        if value == GATED_SCORE:
            continue
        rows.append((harness.uid_of(lead), value, lead.get('id')))
    return harness.rank_by_score(rows, k)


def evaluate_leads(leads, approach, gold, *, now=None):
    """Harness metrics row for one approach on one labelled set."""
    return harness.evaluate(approach, order_leads(leads, approach, now=now), gold)
