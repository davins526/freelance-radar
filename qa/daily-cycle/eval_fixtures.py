"""Independent re-computation of the published metrics, plus overlap checks."""
import json, sys, os
sys.path.insert(0, os.getcwd())
from radar import quality, fixtures, ranking_eval, scoring

FIX = 'tests/fixtures/'
names = ['ranking_golden.json', 'ranking_holdout.json', 'source_audit.json',
         'ranking_frozen_test.json', 'ranking_pool_labelled.json', 'false_gate_sample.json']
data = {n: fixtures.load(n) for n in names}
uids = {n: {i['uid'] for i in d['items']} for n, d in data.items()}

print('== overlaps (uid sets) ==')
for a in names:
    for b in names:
        if a < b:
            inter = uids[a] & uids[b]
            if inter:
                print('  %s ∩ %s = %d' % (a, b, len(inter)))
print('golden ∩ frozen =', len(uids['ranking_golden.json'] & uids['ranking_frozen_test.json']))
print('golden ∩ pool   =', len(uids['ranking_golden.json'] & uids['ranking_pool_labelled.json']))
print('golden ∩ source_audit =', len(uids['ranking_golden.json'] & uids['source_audit.json']))

print('\n== reported samples, recomputed ==')
for n in ('ranking_golden.json', 'ranking_holdout.json', 'source_audit.json'):
    r = quality.evaluate_sample(n)
    print(n, json.dumps({k: r[k] for k in ('labelled', 'relevant', 'visible', 'precision', 'recall', 'precision@10', 'precision@20', 'gates')}, ensure_ascii=False))

print('\n== frozen test (not in --quality-report), recomputed ==')
fg = data['ranking_frozen_test.json']['items']
fg = [i for i in fg if not i.get('demo')]
labels = {i['uid']: int(i['label']) for i in fg}
visible, gated = [], []
for i in fg:
    gate = scoring.gate_of(i)[0]
    (gated if gate else visible).append((i, gate))
order = [i['uid'] for i, _ in visible]
rel = [u for u, l in labels.items() if l == 1]
shown_rel = [u for u in order if labels.get(u) == 1]
print('labelled', len(fg), 'relevant', len(rel), 'visible', len(visible), 'gated', len(gated))
print('precision', round(len(shown_rel)/len(visible), 3) if visible else None,
      'recall', round(len(shown_rel)/len(rel), 3) if rel else None)
print('precision@10', ranking_eval.precision_at(order, labels, 10), 'ndcg@10', round(ranking_eval.ndcg_at(order, labels, 10), 3))
print('gates', {g: sum(1 for _, gg in gated if gg == g) for g in sorted({gg for _, gg in gated})})
print('hidden relevant:', [(i.get('id'), i['title'][:50], g) for i, g in gated if labels.get(i['uid']) == 1])
print('leaked irrelevant:', [(i.get('id'), i['title'][:50]) for i, g in visible if labels.get(i['uid']) == 0])

print('\n== false gate sample, before/after ==')
print(json.dumps({k: v for k, v in quality.false_gate_report().items() if k not in ('released', 'still_false')}, ensure_ascii=False))
print('released:', [(x['id'], x['title'][:40]) for x in quality.false_gate_report()['released']])

print('\n== negative examples ==')
nr = quality.negative_report()
print({k: nr[k] for k in ('total', 'passed', 'false_positive')})
