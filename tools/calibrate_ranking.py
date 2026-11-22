"""Offline calibration of the feed ranking — no network, no model calls, no writes.

Examples
--------
    python tools/calibrate_ranking.py                 # metrics «было / стало» + поиск весов
    python tools/calibrate_ranking.py --json out.json # то же, с сохранением результата
    python tools/calibrate_ranking.py --apply         # напечатать готовый RADAR_FEED_WEIGHTS
    python tools/calibrate_ranking.py --fit-logistic  # калибровка по реальным исходам CRM

The script is deliberately read-only. Weights reach the application through
``RADAR_FEED_WEIGHTS`` (or the per-factor variables), so every change is explicit,
versioned and reproducible — the score records the fingerprint of the numbers that
produced it.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import ranking_eval, scoring  # noqa: E402


def show(title, result):
    print(f'\n{title}')
    print('  ' + ranking_eval.summary(result['metrics']))


def baseline_order(items, now):
    """The order the feed used before this work: the old heuristic ``score``, id DESC."""
    labels = ranking_eval.labels_of(items)
    order = [int(item['id']) for item in sorted(items, key=lambda item: (-item['score'], -item['id']))]
    return {'order': order, 'metrics': ranking_eval.metrics(order, labels)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--fixture', default='ranking_golden.json')
    parser.add_argument('--holdout', default='ranking_holdout.json')
    parser.add_argument('--json', type=Path, help='сохранить полный результат в JSON')
    parser.add_argument('--apply', action='store_true', help='напечатать RADAR_FEED_WEIGHTS для .env')
    parser.add_argument('--fit-logistic', action='store_true',
                        help='подобрать веса по исходам CRM (нужно ≥ 100 показов с исходом)')
    parser.add_argument('--db', type=Path, default=ROOT / 'data' / 'leads.sqlite3')
    args = parser.parse_args()

    fixture = ranking_eval.load_fixture(args.fixture)
    items, now = fixture['items'], fixture['now']
    labels = ranking_eval.labels_of(items)
    positives = sum(labels.values())
    print(f'Размеченная выборка: {len(items)} лидов, подходящих {positives}, сейчас {now}')

    before = baseline_order(items, now)
    after = ranking_eval.evaluate(items, now)
    score_only = ranking_eval.evaluate(items, now, apply_gates=False)
    show('БЫЛО (эвристический score, прод)', before)
    show('СТАЛО (ranking/2, веса по умолчанию)', after)
    show('СТАЛО без ворот (только скор, для сравнения)', score_only)
    print(f"  в ленте {after['metrics']['visible']} из {len(items)}, "
          f"в «Аудит отбора» {len(after['gated'])}")

    holdout_path = ranking_eval.FIXTURES / args.holdout
    if holdout_path.exists():
        holdout = ranking_eval.load_fixture(args.holdout)
        hold = ranking_eval.evaluate(holdout['items'], holdout['now'])
        leaked = [lead_id for lead_id in hold['order'] if labels.get(lead_id) is None]
        print(f"\nКонтрольная выборка (свежий сбор, {len(holdout['items'])} лидов): "
              f"в ленту прошло {len(leaked)}, отсечено {len(hold['gated'])}")

    candidates = ranking_eval.calibrate(items, now)
    best = candidates[0]
    print('\nПоиск весов: проверено %d наборов, лучший по precision@10 → NDCG@10 → precision@20:'
          % len(candidates))
    for row in candidates[:3]:
        print('  ' + json.dumps(row['weights'], ensure_ascii=False) + '  ' +
              ranking_eval.summary(row['metrics']))
    current = scoring.weights()
    print('  текущие: ' + json.dumps(current, ensure_ascii=False) + '  ' +
          ranking_eval.summary(ranking_eval.evaluate(items, now, current)['metrics']))
    if best['weights'] == current:
        print('  калибровка не улучшает метрику — веса оставлены без изменений')
    else:
        print('  лучший набор отличается от текущего; применить: --apply')

    if args.apply:
        print('\nRADAR_FEED_WEIGHTS=' + json.dumps(best['weights'], separators=(',', ':')))
        print('# версия: ' + scoring.version_label(best['weights']))

    if args.fit_logistic:
        from radar.storage import Store
        samples = ranking_eval.outcome_samples(Store(args.db))
        answered = sum(label for _, label in samples)
        print(f'\nКалибровка по исходам: показов {len(samples)}, с исходом {answered}')
        if answered < ranking_eval.MIN_OUTCOMES:
            print(f'  недостаточно данных: нужно {ranking_eval.MIN_OUTCOMES}, есть {answered}. '
                  'Модель не строится — веса остаются объяснимыми и правиловыми.')
        else:
            fit = ranking_eval.fit_logistic(samples)
            weights = ranking_eval.weights_from_logistic(fit)
            print('  коэффициенты: ' + json.dumps(fit, ensure_ascii=False))
            print('  веса: ' + json.dumps(weights, ensure_ascii=False))
            print('  метрика с этими весами: ' +
                  ranking_eval.summary(ranking_eval.evaluate(items, now, weights)['metrics']))

    if args.json:
        args.json.write_text(json.dumps({
            'fixture': args.fixture, 'now': now,
            'before': before['metrics'], 'after': after['metrics'],
            'gated': len(after['gated']), 'visible': after['metrics']['visible'],
            'best': best, 'current': {'weights': current,
                                      'metrics': ranking_eval.evaluate(items, now, current)['metrics']},
            'candidates': candidates[:10],
        }, ensure_ascii=False, indent=1), encoding='utf-8')
        print(f'\nСохранено: {args.json}')


if __name__ == '__main__':
    main()
