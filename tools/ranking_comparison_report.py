"""A/B/C/D ranking comparison report: train + frozen test, one decision rule.

Read-only over local fixtures. No network, no model call, no database; the only
writes are ``reports/ranking_comparison.md`` and ``reports/ranking_comparison.json``.

The numbers come from two existing modules and nothing else:

* ``radar.scorers`` — one ``score_lead(lead, approach)`` per approach (A = legacy
  heuristic adapter, B = ranking/2 hand weights + all gates, C = ranking/2 with
  weights fitted on golden60, D = ranking/2 with the heuristic gates opened);
* ``radar.eval_ranking`` — metric definitions and the deterministic order
  (score desc → id asc → uid asc).

One extra row is reported next to the four:

``A (legacy feed order)``
    A ordered the way the pre-ranking/2 feed actually sorted (score, freshness,
    budget, dossier priority, id). The score-only interface gives A a different
    number on the frozen test, because the legacy score is coarse (40..70) and the
    harness breaks its ties by row id. Both rows are true; the second is the
    baseline a user actually saw, so the recall constraint uses it. The score-only
    row stays because it is the only apples-to-apples comparison with B/C/D.

The decision rule is code (:func:`decide`), not prose:

1. baseline = recall@20 of ``A (legacy feed order)``;
2. eligible = approaches whose recall@20 is not below that baseline;
3. winner = highest precision@10 among eligible, ties by NDCG@10, then table order;
4. if the winner is not B and the exact paired test on the top-10 (McNemar over the
   same leads, two-sided p >= 0.05) finds no difference from B, B is kept and the
   report says the complication is not justified.

Significance is not guessed from a resampling scheme: a frozen 40-lead test has no
sampling distribution to estimate. The report states (a) the resolution — one lead
in the top-10 is 0.100 precision@10 — (b) a Wilson 95% interval for each
precision@10, and (c) the exact paired test between each approach and B. All three
are closed-form, so the report is deterministic and needs no seed.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from radar import eval_ranking as harness
from radar import ranking_compare, scoring, scorers

VERSION = 'ranking/comparison-report/1'
REPORT_DIR = ROOT / 'reports'
MD_NAME = 'ranking_comparison.md'
JSON_NAME = 'ranking_comparison.json'

BASELINE = 'A'
BASELINE_ORDER_ROW = 'A (legacy feed order)'
#: Report order of the rows: the baseline, its real feed order, then B/C/D.
ROW_ORDER = (BASELINE, BASELINE_ORDER_ROW) + tuple(scorers.names())[1:]

#: Significance of a 9-of-10 result, not of a resampling scheme: Wilson interval for a
#: share and the exact two-sided paired test (McNemar) between two top-10s.
WILSON_Z = 1.959964  # two-sided 95%
PAIRED_ALPHA = 0.05

#: ``now`` values the frozen test is re-scored at (freshness sensitivity).
SENSITIVITY_MOMENTS = ('2026-11-22T00:00:00+00:00', '2026-11-23T00:00:00+00:00',
                       '2026-11-29T00:00:00+00:00')

COLUMNS = ('approach', 'precision@10', 'precision@20', 'ndcg@10', 'recall@20', 'junk@10')
#: Display names, so the table reads exactly as the acceptance criteria word it.
HEADERS = {'approach': 'подход', 'precision@10': 'precision@10',
           'precision@20': 'precision@20', 'ndcg@10': 'NDCG@10',
           'recall@20': 'recall@20', 'junk@10': 'мусор в топ-10',
           'visible': 'видимых'}


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
def load_sets():
    """Both labelled sets, enriched: ``{'train': payload, 'test': payload}``."""
    return {'train': harness.load_train(), 'test': harness.load_test()}


def rankings(fixture):
    """``row name -> uid order`` for one fixture, in the report order."""
    items = fixture['items']
    now = fixture.get('now')
    orders = {name: scorers.order_leads(items, name, now=now) for name in scorers.names()}
    orders[BASELINE_ORDER_ROW] = ranking_compare.legacy_order(items, now)
    return {name: orders[name] for name in ROW_ORDER}


def gated_summary(fixture):
    """``approach -> {gated, gated_relevant, uids}``: what the gates actually removed."""
    items = fixture['items']
    now = fixture.get('now')
    result = {}
    for name in scorers.names():
        if name == BASELINE:
            result[name] = {'gated': 0, 'gated_relevant': 0, 'uids': []}
            continue
        gated = [item for item in items
                 if scorers.score_lead(item, name, now=now) == scorers.GATED_SCORE]
        relevant = [harness.uid_of(item) for item in gated if int(item['label']) == 1]
        result[name] = {'gated': len(gated), 'gated_relevant': len(relevant),
                        'uids': relevant}
    return result


def metrics_rows(fixture):
    """Metrics row per approach, in the report order."""
    gold = harness.gold_of(fixture['items'])
    rows = []
    for name, order in rankings(fixture).items():
        row: dict = dict(harness.evaluate(name, order, gold))
        row['visible'] = len(order)
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Significance: exact, closed-form — no resampling, no seed
# ---------------------------------------------------------------------------
def _labels(fixture):
    return {item['uid']: int(item['label']) for item in fixture['items']}


def _precision(order, labels, k=10):
    return sum(1 for uid in order[:k] if labels.get(uid) == 1) / k


def _recall(order, labels, k=20):
    total = sum(1 for value in labels.values() if value == 1)
    if not total:
        return 0.0
    return sum(1 for uid in order[:k] if labels.get(uid) == 1) / total


def wilson_interval(hits, n, z=WILSON_Z):
    """Wilson score interval for ``hits / n``: how much a 9-of-10 result is worth.

    Closed form on purpose. A frozen test has no sampling distribution to resample, and
    a percentile interval over a subset of the same 40 leads would only measure «the
    order did not change», which is a different question.
    """
    if n <= 0:
        return [0.0, 0.0]
    p = hits / n
    denominator = 1.0 + z * z / n
    centre = (p + z * z / (2.0 * n)) / denominator
    half = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / denominator
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def _exact_two_sided(discordant_a, discordant_b):
    """Exact two-sided McNemar p-value for ``discordant_a`` vs ``discordant_b`` pairs."""
    total = discordant_a + discordant_b
    if total == 0:
        return 1.0
    tail = sum(math.comb(total, index) for index in range(min(discordant_a, discordant_b) + 1))
    return min(1.0, 2.0 * tail / (2.0 ** total))


def paired_test(fixture, approaches, k=10):
    """``approach -> {precision@10, hits@10, wilson, vs_B}``.

    The paired unit is a lead in the top-10: it is relevant or not for both approaches at
    once, so the comparison reduces to the discordant pairs and an exact binomial test
    (McNemar). ``only_this`` counts relevant leads this approach put in the top-10 that B
    did not, ``only_B`` the reverse.
    """
    gold = harness.gold_of(fixture['items'])
    labels = gold.labels
    orders = {name: scorers.order_leads(fixture['items'], name, now=fixture.get('now'))
              for name in approaches}
    b_relevant = {uid for uid in orders['B'][:k] if labels.get(uid) == 1}
    result = {}
    for name in approaches:
        head = orders[name][:k]
        hits = sum(1 for uid in head if labels.get(uid) == 1)
        row = {'precision@10': round(hits / k, 4), 'hits@10': hits,
               'wilson': wilson_interval(hits, k), 'vs_B': None}
        if name != 'B':
            this_relevant = {uid for uid in head if labels.get(uid) == 1}
            only_this = len(this_relevant - b_relevant)
            only_b = len(b_relevant - this_relevant)
            row['vs_B'] = {'only_this': only_this, 'only_B': only_b,
                           'p': round(_exact_two_sided(only_this, only_b), 4)}
        result[name] = row
    return result


def now_sensitivity(fixture, moments):
    """Metrics of A/B/C/D at several ``now`` values: how much freshness decay moves them."""
    gold = harness.gold_of(fixture['items'])
    rows = []
    for moment in moments:
        row = {'now': str(moment)}
        for name in scorers.names():
            metrics = harness.metrics(scorers.order_leads(fixture['items'], name, now=moment),
                                      gold)
            row[name] = {'precision@10': metrics['precision@10'],
                         'ndcg@10': metrics['ndcg@10'],
                         'junk@10': metrics['junk@10'],
                         'recall@20': metrics['recall@20']}
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------
def decide(test_rows, significance):
    """Apply the acceptance rule to the frozen-test rows; return a traceable verdict."""
    by_name = {row['approach']: row for row in test_rows}
    baseline = by_name[BASELINE_ORDER_ROW]
    baseline_recall = baseline['recall@20']
    candidates = [by_name[name] for name in scorers.names()]
    eligible = [row for row in candidates if row['recall@20'] >= baseline_recall]
    ordered = sorted(eligible, key=lambda row: (-row['precision@10'], -row['ndcg@10'],
                                                scorers.names().index(row['approach'])))
    top = ordered[0]
    best_precision = top['precision@10']
    tied = [row['approach'] for row in ordered if row['precision@10'] == best_precision]

    chosen, rule, note = top['approach'], 'наибольший precision@10', ''
    if chosen != 'B':
        paired = (significance.get(chosen) or {}).get('vs_B')
        if paired is not None and paired['p'] >= PAIRED_ALPHA:
            note = (f'{chosen} − B = {top["precision@10"] - by_name["B"]["precision@10"]:+.3f} '
                    f'по precision@10, но точный парный тест на топ-10 даёт '
                    f'p = {paired["p"]:.2f} ≥ {PAIRED_ALPHA}: разница не значима')
            chosen, rule = 'B', 'разница с B в пределах шума'
    if chosen == 'B' and len(tied) > 1 and 'B' in tied:
        note = (note + '; ' if note else '') + (
            f'precision@10 делят {", ".join(tied)} ({best_precision:.3f}) — оставлен B: '
            'та же формула без шага подбора весов, то есть усложнение не оправдано')
        rule = 'лучший precision@10; при равенстве — более простой вариант'
    return {
        'baseline_row': BASELINE_ORDER_ROW,
        'baseline_recall@20': baseline_recall,
        'baseline_precision@10': baseline['precision@10'],
        'score_only_baseline_precision@10': by_name[BASELINE]['precision@10'],
        'score_only_baseline_recall@20': by_name[BASELINE]['recall@20'],
        'eligible': [row['approach'] for row in eligible],
        'excluded': [row['approach'] for row in candidates if row not in eligible],
        'best_precision@10': best_precision,
        'tied_at_best': tied,
        'chosen': chosen,
        'rule': rule,
        'note': note,
    }


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def _cell(value):
    return f'{value:.3f}' if isinstance(value, float) else str(value)


def header_row():
    """The markdown header of a metrics table, in the acceptance-criteria wording."""
    return '| ' + ' | '.join(HEADERS[key] for key in COLUMNS + ('visible',)) + ' |'


def table(rows):
    """Markdown table with the five required columns plus the visible count."""
    headers = COLUMNS + ('visible',)
    lines = [header_row(), '|' + '|'.join(['---'] * len(headers)) + '|']
    for row in rows:
        lines.append('| ' + ' | '.join(_cell(row.get(key, '')) for key in headers) + ' |')
    return '\n'.join(lines)


def _junk_detail(rows):
    lines = []
    for row in rows:
        counts = row.get('junk@10_by_class') or {}
        detail = ', '.join(f'{harness.CLASS_TITLES[name]} {count}'
                           for name, count in counts.items())
        lines.append(f'* **{row["approach"]}** — мусор в топ-10 {row["junk@10"]:.3f} '
                     f'({detail or "нет"}), видно лидов {row["visible"]}')
    return '\n'.join(lines)


def render_markdown(payload):
    train, test = payload['train']['rows'], payload['test']['rows']
    by_name = {row['approach']: row for row in test}
    verdict = payload['decision']
    weights_b, weights_c = payload['weights']['B'], payload['weights']['C']
    fit = payload['fit_c']
    gates = payload['gates']['test']
    sens = payload['sensitivity']
    sig = payload['significance']
    lines = [
        '# Сравнение подходов ранжирования A / B / C / D',
        '',
        f'Сгенерировано `tools/ranking_comparison_report.py` ({VERSION}). Прогон офлайн: '
        'ни сети, ни БД, ни платных вызовов, ни записи в прод. Порядок, метрики и '
        'интервалы детерминированы — в отчёте нет ни одного случайного числа.',
        '',
        f'* **train** — `{payload["train"]["fixture"]}` ({payload["train"]["items"]} лидов, '
        f'{payload["train"]["relevant"]} релевантных): на нём подбирались веса C.',
        f'* **frozen test** — `{payload["test"]["fixture"]}` ({payload["test"]["items"]} лидов, '
        f'{payload["test"]["relevant"]} релевантных), `{payload["test"]["marker"]}`, '
        f'`now = {payload["test"]["now"]}`: на нём ничего не подбиралось, выбор делается '
        'только по нему.',
        '',
        'Метрики считает `radar/eval_ranking.py`; порядок внутри равных score — правило '
        'харнесса (score ↓, id ↑, uid ↑), одно для всех подходов, поэтому разница в '
        'таблицах — это разница подходов, а не тай-брейков.',
        '',
        '## Таблица 1. TRAIN (golden60)',
        '',
        table(train),
        '',
        _junk_detail(train),
        '',
        '## Таблица 2. FROZEN TEST (40 лидов) — по ней выбор',
        '',
        table(test),
        '',
        _junk_detail(test),
        '',
        '### Почему в таблице две строки A',
        '',
        f'`A` через единый score-only интерфейс даёт precision@10 '
        f'{verdict["score_only_baseline_precision@10"]:.3f} / recall@20 '
        f'{verdict["score_only_baseline_recall@20"]:.3f}: score baseline грубый (40..70), и '
        'харнесс разрешает равенство по id, а не по свежести и бюджету, как это делала '
        'прежняя лента. Строка `A (legacy feed order)` — тот порядок, который реально '
        'видел пользователь (score → свежесть → бюджет → приоритет досье → id): '
        f'precision@10 {verdict["baseline_precision@10"]:.3f} / recall@20 '
        f'{verdict["baseline_recall@20"]:.3f}. Обе строки верны и означают разное; '
        'ограничение по recall@20 в правиле выбора считается от legacy-порядка — это '
        'строже, чем score-only, и именно он был baseline в проде. На вывод это не влияет: '
        'B, C и D проходят ограничение при любом из двух значений.',
        '',
        '### Почему precision@20 = 0.500 — не провал',
        '',
        f'В frozen test {payload["test"]["relevant"]} релевантных лидов на '
        f'{payload["test"]["items"]}; максимум precision@20 = '
        f'{min(20, payload["test"]["relevant"]) / 20:.3f}, и B/C/D его достигают: все '
        'релевантные лиды лежат в топ-20. Число упирается в состав набора, а не в '
        'ранжирование, поэтому подходы различают precision@10, NDCG@10 и мусор@10, а '
        'recall@20 работает как ограничение «ничего не потеряли» (у всех трёх — 1.000).',
        '',
        '## Выбор',
        '',
        f'Правило: лучший precision@10 на frozen test среди подходов, у которых recall@20 '
        f'не ниже baseline A (≥ {verdict["baseline_recall@20"]:.3f}).',
        '',
        f'1. Ограничение по recall@20 прошли: {", ".join(verdict["eligible"])}.',
        f'2. Лучший precision@10: {verdict["best_precision@10"]:.3f} '
        f'({", ".join(verdict["tied_at_best"])}).',
        f'3. **Выбран: {verdict["chosen"]}** — {verdict["rule"]}.',
    ]
    if verdict['note']:
        lines += ['', f'   {verdict["note"]}.']
    lines += [
        '',
        'То есть C не даёт ни одного лида сверх B (его подобранные веса совпали с ручными, '
        'см. ниже), а D ухудшает топ; ни один вариант не превосходит B, поэтому остаётся B, '
        'а усложнение (подбор весов C) не оправдано.',
        '',
        '### Разрешение и значимость',
        '',
        'Замороженный набор из 40 лидов не даёт распределения для пересэмплирования, поэтому '
        'шум не моделируется, а считается точно: один лид в топ-10 — это 0.100 precision@10; '
        'для каждой доли приведён интервал Уилсона (95%), а сравнение с B — точный парный '
        'тест по несовпадающим лидам топ-10 (Мак-Немар, двусторонний).',
        '',
        '| подход | релевантных в топ-10 | precision@10, 95% CI (Уилсон) | только у него / только у B | p к B |',
        '|---|---|---|---|---|',
    ]
    for name, row in sig.items():
        paired = row['vs_B']
        paired_text = '—' if paired is None else f'{paired["only_this"]} / {paired["only_B"]}'
        p_text = '—' if paired is None else f'{paired["p"]:.3f}'
        lines.append(f'| {name} | {row["hits@10"]} | '
                     f'[{row["wilson"][0]:.3f}, {row["wilson"][1]:.3f}] | {paired_text} | {p_text} |')
    lines += [
        '',
        f'Отсюда и следует выбор: 9 из 10 против 9 из 10 у C — это один и тот же порядок '
        f'(p = {sig["C"]["vs_B"]["p"]:.3f}); 9 против 8 у D — разница в один лид, '
        f'p = {sig["D"]["vs_B"]["p"]:.3f}, то есть статистически неразличима, при том что D '
        'добавляет мусор и не возвращает ни одного заказа. Интервал у 9 из 10 — '
        f'[{sig["B"]["wilson"][0]:.3f}, {sig["B"]["wilson"][1]:.3f}]: даже почти идеальный топ '
        'на таком наборе не может быть измерен точнее — это ограничение набора, а не подхода.',
        '',
        '## Что показали подходы',
        '',
        f'* **A (baseline).** Грубый score без ворот: мусор в топ-10 '
        f'{by_name["A"]["junk@10"]:.3f} на frozen test, recall@20 '
        f'{by_name["A"]["recall@20"]:.3f}. Как порядок ленты он держится на тай-брейках '
        '(свежесть, бюджет), которых в самом score нет.',
        f'* **B.** Ручные веса {weights_b["relevance"]}/{weights_b["format"]}/'
        f'{weights_b["freshness"]}/{weights_b["money"]}/{weights_b["clarity"]} '
        '(релевантность/формат/свежесть/деньги/ясность) и все ворота: precision@10 '
        f'{by_name["B"]["precision@10"]:.3f}, NDCG@10 {by_name["B"]["ndcg@10"]:.3f}, '
        f'мусор в топ-10 {by_name["B"]["junk@10"]:.3f}. Ворота сняли '
        f'{gates["B"]["gated"]} из {payload["test"]["items"]} лидов и ни одного '
        f'релевантного ({gates["B"]["gated_relevant"]}).',
        f'* **C.** Подбор на golden60 вернул те же веса '
        f'({weights_c["relevance"]}/{weights_c["format"]}/{weights_c["freshness"]}/'
        f'{weights_c["money"]}/{weights_c["clarity"]}) из {fit["evaluated"]} наборов сетки: '
        f'{fit["tied_sets"]} наборов достигают того же метрического префикса, и тай-брейк по '
        'близости к ручным весам выбирает ручные. Порядок C совпал с B на обоих наборах, '
        'то есть подбор весов на этих данных не различает веса — это находка, а не сбой.',
        f'* **D.** Открытые ворота ({", ".join(payload["weak_gates"])}) пропустили '
        f'{gates["D"]["gated"]} лидов вместо {gates["B"]["gated"]} у B, релевантных среди '
        f'них {gates["D"]["gated_relevant"]}: precision@10 '
        f'{by_name["D"]["precision@10"]:.3f} против {by_name["B"]["precision@10"]:.3f}, '
        f'мусор в топ-10 {by_name["D"]["junk@10"]:.3f} против '
        f'{by_name["B"]["junk@10"]:.3f}. Ослабление ворот добавляет мусор и не возвращает '
        'ни одного заказа — ослаблять нельзя.',
        '',
        '## Устойчивость к `now`',
        '',
        'Свежесть считается от `now`, поэтому метрики проверены на нескольких моментах: '
        '`now` из фикстуры, полночь того же дня и +1/+7 дней. В пределах суток заморозки '
        'числа не меняются (в том числе при прогоне на часах машины), а с ростом давности '
        'публикаций precision@10 проседает — это свойство набора, а не подхода. Поэтому '
        'фикстура оценивается на своём `now` из файла, а не на текущем времени.',
        '',
        '| now | ' + ' | '.join(f'{name}: precision@10 / NDCG@10'
                                for name in scorers.names()) + ' |',
        '|---|' + '---|' * len(scorers.names()),
    ]
    for row in sens:
        cells = [f'{row[name]["precision@10"]:.3f} / {row[name]["ndcg@10"]:.3f}'
                 for name in scorers.names()]
        lines.append(f'| {row["now"]} | ' + ' | '.join(cells) + ' |')
    lines += [
        '',
        '## Веса C',
        '',
        'C не выбран, поэтому его веса **не применялись** и в конфиг не записывались: '
        'файл-снимок весов по условию задачи нужен только для выбранного C, а выбран B с '
        'ручными весами из константы `radar.scoring.DEFAULT_WEIGHTS`. Подобранный набор '
        'приведён здесь как доказательство тождества C ≡ B:',
        '',
        '```json',
        json.dumps({'weights': weights_c, 'objective': fit['objective'],
                    'evaluated': fit['evaluated'], 'tied_sets': fit['tied_sets'],
                    'train_metrics': fit['metrics']}, ensure_ascii=False, indent=2),
        '```',
        '',
        '## Изменённые файлы',
        '',
    ]
    lines += [f'* `{path}`' for path in payload['changed_files']]
    lines += ['', '## Что осталось', '']
    lines += [f'* {item}' for item in payload['remaining']]
    lines += ['', '## Ограничения', '']
    lines += [f'* {item}' for item in payload['limits'].values()]
    lines += ['']
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------
def fit_c():
    """C's fit plus how many grid sets share its winning metric prefix."""
    fit = scorers.fit_weights()
    train = harness.load_train()
    items, now = train['items'], train.get('now')
    gold = harness.gold_of(items)
    measured = [(item, scoring.measure(item, now)) for item in items]
    prefix = tuple(fit['objective'][:4])
    tied = 0
    for weights in scorers.grid_sets():
        rows = []
        for item, measurement in measured:
            if measurement['gated']:
                continue
            score = scoring.combine(measurement, weights, risk_cap=scoring.RISK_MAX)['score']
            rows.append((harness.uid_of(item), float(score), item.get('id')))
        metrics = harness.metrics(harness.rank_by_score(rows), gold)
        if (metrics['precision@10'], metrics['ndcg@10'], metrics['precision@20'],
                metrics['recall@20']) == prefix:
            tied += 1
    result = dict(fit)
    result['tied_sets'] = tied
    return result


def build(changed_files=None, remaining=None):
    sets = load_sets()
    train_rows = metrics_rows(sets['train'])
    test_rows = metrics_rows(sets['test'])
    names = scorers.names()
    significance = paired_test(sets['test'], names)
    fit = fit_c()
    verdict = decide(test_rows, significance)
    test_now = str(sets['test'].get('now'))
    moments = sorted({test_now} | set(SENSITIVITY_MOMENTS))
    return {
        'version': VERSION,
        'train': {'fixture': Path(sets['train']['path']).name,
                  'items': len(sets['train']['items']),
                  'relevant': harness.gold_of(sets['train']['items']).relevant,
                  'rows': train_rows},
        'test': {'fixture': Path(sets['test']['path']).name,
                 'marker': sets['test'].get('freeze_marker', ''),
                 'now': test_now,
                 'items': len(sets['test']['items']),
                 'relevant': harness.gold_of(sets['test']['items']).relevant,
                 'rows': test_rows},
        'weights': {name: scorers.weights_of(name) for name in names},
        'weak_gates': list(scorers.WEAKENED_GATES),
        'gates': {'train': gated_summary(sets['train']),
                  'test': gated_summary(sets['test'])},
        'fit_c': fit,
        'significance': significance,
        'sensitivity': now_sensitivity(sets['test'], moments),
        'decision': verdict,
        'changed_files': changed_files or [],
        'remaining': remaining or [],
        'limits': {
            'test_size': ('Frozen test — 40 лидов, из них 10 релевантных: один лид в топ-10 '
                          'сдвигает precision@10 на 0.100, поэтому статистически надёжна '
                          'только разница в несколько лидов; разница в один лид обсуждается '
                          'как шум, а не как победа.'),
            'train_size': ('Веса C подбирались на golden60 (34 релевантных из 60): подбор не '
                           'различает веса, поэтому C не может считаться «обученным лучше» — '
                           'он просто повторил ручные веса.'),
            'gates': ('D — не «без ворот», а «только структурные»: resume, offer, expired, '
                      'not_1c остаются, потому что это факты о публикации, а не эвристики.'),
            'baseline': ('A в едином интерфейсе — score-only; прежний порядок ленты '
                         'восстановлен отдельной строкой через '
                         '`radar.ranking_compare.legacy_order`.'),
            'frozen': ('Frozen test израсходован этим отчётом: подбирать на нём что-либо '
                       'после этого нельзя, для следующего сравнения нужен новый набор.'),
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='python tools/ranking_comparison_report.py',
        description='A/B/C/D on train and frozen test; writes '
                    'reports/ranking_comparison.{md,json}')
    parser.add_argument('--out', default=str(REPORT_DIR), help='куда писать отчёты')
    parser.add_argument('--stdout', action='store_true', help='напечатать markdown в stdout')
    args = parser.parse_args(argv)

    payload = build(
        changed_files=['reports/ranking_comparison.md (new, отчёт)',
                       'reports/ranking_comparison.json (new, те же числа машиночитаемо)',
                       'tools/ranking_comparison_report.py (new, генератор отчёта)',
                       'tests/test_ranking_comparison_report.py (new, 19 тестов на отчёт)',
                       'tools/__init__.py (new, чтобы тест мог импортировать генератор)'],
        remaining=[
            'Выбран B; прод-код (`radar/scoring.py`, порядок ленты) не менялся — закрепить B '
            'в проде отдельной задачей, если это нужно.',
            '`radar/ranking_compare.v2_rank` сортирует лид, пропущенный открытыми воротами, '
            'в конец (`order_key` начинается с флага gated), поэтому строка D из того модуля '
            'недостоверна — исправление отдельной задачей.',
            'Проверка на живом трафике (реальные отклики и исходы) не входила в задачу: '
            'здесь только офлайн-метрики на ручной разметке.',
            'Веса C в конфиг не писались намеренно (C не выбран); если понадобится '
            'пересмотреть, набор весов зафиксирован в этом отчёте и в JSON.',
        ])
    markdown = render_markdown(payload)

    out = Path(str(args.out))
    out.mkdir(parents=True, exist_ok=True)
    (out / MD_NAME).write_text(markdown, encoding='utf-8')
    (out / JSON_NAME).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                 encoding='utf-8')
    if args.stdout:
        print(markdown)
    else:
        print(f'written: {out / MD_NAME}')
        print(f'written: {out / JSON_NAME}')
        print(f'chosen: {payload["decision"]["chosen"]} ({payload["decision"]["rule"]})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
