"""Offline comparison of versioned predictions on a human-labelled JSONL set."""
import argparse
from collections import Counter
import json
from pathlib import Path


def ratio(a, b):
    return round(a/b, 4) if b else None


def evaluate(rows):
    rows = list(rows)
    if not rows or len({row['id'] for row in rows}) != len(rows):
        raise ValueError('Необходима непустая выборка с уникальными id')
    results = {}
    for variant in ('A','B','C'):
        counts = Counter()
        groups = {}
        latency, costs = [], []
        for item in rows:
            expected = item['relevant']
            if type(expected) is not bool:
                raise ValueError('relevant должен быть boolean')
            prediction = item['variants'][variant]
            route = prediction['route']
            if route not in ('KEEP','REVIEW','REJECT','NOT_COLLECTED'):
                raise ValueError(f'Неизвестный маршрут: {route}')
            retained = route in ('KEEP','REVIEW')
            counts['tp' if expected and retained else 'fn' if expected else 'fp' if retained else 'tn'] += 1
            counts[route] += 1
            if expected:
                group = groups.setdefault(item.get('segment','unspecified'),Counter())
                group['total'] += 1
                group['retained'] += retained
                group['false_reject'] += route == 'REJECT'
                group['not_collected'] += route == 'NOT_COLLECTED'
            for field, target in (('duration_ms',latency),('cost_rub',costs)):
                value = prediction.get(field)
                if type(value) in (int,float) and 0 <= value < float('inf'):
                    target.append(value)
        tp, fp, fn = (counts[key] for key in ('tp','fp','fn'))
        results[variant] = {'counts':dict(counts),'precision':ratio(tp,tp+fp),'recall':ratio(tp,tp+fn),
                            'f1':ratio(2*tp,2*tp+fp+fn),'false_negative_rate':ratio(fn,tp+fn),
                            'segments':{k:{**v,'recall':ratio(v['retained'],v['total'])} for k,v in groups.items()},
                            'average_ms':ratio(sum(latency),len(latency)),'timed_count':len(latency),
                            'estimated_rub_per_1000':ratio(1000*sum(costs),len(rows)) if len(costs)==len(rows) else None,
                            'known_cost_count':len(costs)}
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dataset',type=Path)
    args = parser.parse_args()
    try:
        rows = [json.loads(line) for line in args.dataset.read_text(encoding='utf-8-sig').splitlines() if line.strip()]
        print(json.dumps(evaluate(rows),ensure_ascii=False,indent=2))
    except (OSError,ValueError,TypeError,KeyError) as error:
        parser.exit(2,f'Ошибка выборки: {error}\n')


if __name__ == '__main__':
    main()