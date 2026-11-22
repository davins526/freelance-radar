"""Measured selection quality: precision, recall and the per-source table.

The feed is judged on hand-labelled samples, never on impressions:

* ``ranking_golden.json`` — the top 60 leads of the production feed, labelled by hand
  (1 = a 1C order the team can take, 0 = resume, service/rental, staff vacancy, non-1C,
  another competence);
* ``ranking_holdout.json`` — 37 leads collected after that labelling, all negatives;
* ``source_audit.json`` — up to 15 newest leads per source, labelled by hand, so the
  per-source table has a denominator per board instead of one aggregate number;
* ``false_gate_sample.json`` — the 26 gated publications QA reviewed in t_a1e6b382, with
  the stored gate and the hand label, so a gate that hides a real order is measured as
  ``false_gate_rate`` instead of being noticed by eye.

Two different questions are answered here:

* **precision** — of what the feed shows, how much is a real 1C order (acceptance: >= 90%);
* **recall** — of the relevant publications in the labelled sample, how many reach the feed
  (acceptance: >= 80%). A gate that hides a real order lowers recall; a gate that lets junk
  through lowers precision, and both are visible per source.

Identity is the publication, not the row id: every fixture row carries
``uid = <source>:<content_hash[:10]>`` (see :mod:`radar.fixtures`). A new collection can
renumber the database without re-pointing the labels (QA D-3).

Everything is pure Python over fixtures plus one read-only SQL query for the live database,
so the number is reproducible in a unit test and in ``python main.py --quality-report``.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import sqlite3

from . import fixtures, ranking_eval, scoring

FIXTURES = Path(__file__).resolve().parent.parent / 'tests' / 'fixtures'
SAMPLES = ('ranking_golden.json', 'ranking_holdout.json', 'source_audit.json')
FALSE_GATE_FIXTURE = 'false_gate_sample.json'
# Confirmed non-orders collected from the audit, per gate. The feed must never show one:
# this is the negative sample a future calibration measures ``false_positive`` on.
NEGATIVE_FIXTURE = 'negative_examples.json'
MIN_PRECISION = 0.90
MIN_RECALL = 0.80
MAX_SOURCE_NOISE = 0.10
# A gate may still be wrong, but not for one lead in ten of the gated sample (QA D-2).
MAX_FALSE_GATE_RATE = 0.05
# Ручные объявления оператора не являются результатом сбора: их не с чем сравнивать по
# источнику, поэтому они остаются в таблице для полноты, но не входят в критерии.
NOT_COLLECTED = ('manual',)


def load(name):
    return fixtures.load(name)


def _gate(item):
    """The feed verdict for one labelled lead.

    Only the gate is needed here, not the five-factor score: computing the score for every
    fixture row made ``/api/v1/runtime`` take a second per page load, and the metric never
    used it.
    """
    return scoring.gate_of(item)[0]


def evaluate_sample(name):
    """Feed/audit split and metrics for one labelled fixture."""
    fixture = load(name)
    items = [item for item in fixture['items']
             if not item.get('demo') and item['source'] not in NOT_COLLECTED]
    demo = len(fixture['items']) - len(items)
    labels = {item['uid']: int(item['label']) for item in items}
    visible = []
    gated = []
    for item in items:
        gate = _gate(item)
        row = {'uid': item['uid'], 'id': item.get('id'), 'source': item['source'],
               'title': item.get('title', ''), 'gate': gate}
        (gated if gate else visible).append(row)
    order = [row['uid'] for row in visible]
    relevant = [uid for uid, label in labels.items() if label == 1]
    shown_relevant = [uid for uid in order if labels.get(uid) == 1]
    leaked = [uid for uid in order if labels.get(uid) != 1]
    hidden = [uid for uid in relevant if uid not in order]
    by_uid = {row['uid']: row for row in visible + gated}
    return {
        'fixture': name,
        'labelled': len(labels),
        'demo_excluded': demo,
        'relevant': len(relevant),
        'visible': len(visible),
        'precision': round(len(shown_relevant) / len(visible), 3) if visible else None,
        'recall': round(len(shown_relevant) / len(relevant), 3) if relevant else None,
        'precision@10': round(ranking_eval.precision_at(order, labels, 10), 3) if len(order) >= 10 else None,
        'precision@20': round(ranking_eval.precision_at(order, labels, 20), 3) if len(order) >= 20 else None,
        'leaked': [{'uid': uid, 'id': by_uid[uid]['id'], 'title': by_uid[uid]['title']}
                   for uid in leaked],
        'hidden': [{'uid': uid, 'id': by_uid[uid]['id'], 'gate': by_uid[uid]['gate']}
                   for uid in hidden],
        'gates': _counts(row['gate'] for row in gated),
    }


def _counts(values):
    out = {}
    for value in values:
        out[value] = out.get(value, 0) + 1
    return dict(sorted(out.items(), key=lambda item: -item[1]))


def false_gate_report():
    """«Было / стало» for the gates QA measured in t_a1e6b382.

    ``gate_before`` is the gate stored in the production database when QA reviewed the
    sample; the current gate is recomputed by the same rule the feed uses. A relevant lead
    that is gated is a false gate; the rate is its share of the gated sample.
    """
    payload = load(FALSE_GATE_FIXTURE)
    items = [item for item in payload['items'] if not item.get('demo')]
    before = [item for item in items if item.get('gate_before')]
    after = [item for item in items if _gate(item)]
    before_false = [item for item in before if int(item['label']) == 1]
    after_false = [item for item in after if int(item['label']) == 1]
    released = [item for item in before if not _gate(item)]
    return {
        'fixture': FALSE_GATE_FIXTURE,
        'sample': len(items),
        'baseline': payload.get('qa_baseline_false_gate_rate'),
        'baseline_note': payload.get('qa_baseline', ''),
        'gated_before': len(before),
        'false_before': len(before_false),
        'false_gate_rate_before': round(len(before_false) / len(before), 4) if before else 0.0,
        'gated_after': len(after),
        'false_after': len(after_false),
        'false_gate_rate': round(len(after_false) / len(after), 4) if after else 0.0,
        'released': [{'uid': item['uid'], 'id': item.get('id'), 'title': item.get('title', ''),
                      'gate_before': item.get('gate_before')} for item in released],
        'still_false': [{'uid': item['uid'], 'id': item.get('id'), 'title': item.get('title', ''),
                         'gate': _gate(item)} for item in after_false],
    }


def negative_report():
    """``false_positive`` по воротам: подтверждённые не-заказы, которые ворота пропустили.

    Каждый пример — публикация, про которую человек подтвердил, что это не заказ, и
    которую текущие ворота обязаны держать вне ленты. Если правило ослабнет, пример
    вернётся в ленту: ``false_positive`` станет больше нуля, а ``returned`` назовёт
    конкретные публикации. Метрика считается по причине, поэтому видно, какая именно
    ворота перестала работать, а не только «что-то сломалось».
    """
    payload = load(NEGATIVE_FIXTURE)
    items = [item for item in payload['items'] if not item.get('demo')]
    by_gate, returned = {}, []
    for item in items:
        expected = item['gate']
        row = by_gate.setdefault(expected, {'gate': expected,
                                            'label': scoring.GATES.get(expected, expected),
                                            'total': 0, 'passed': 0})
        row['total'] += 1
        if not _gate(item):
            row['passed'] += 1
            returned.append({'id': item.get('id'), 'uid': item.get('uid'),
                             'source': item.get('source'), 'title': item.get('title', ''),
                             'gate': expected, 'origin': item.get('origin', '')})
    total, passed = len(items), len(returned)
    return {'fixture': NEGATIVE_FIXTURE, 'total': total, 'passed': passed,
            'false_positive': round(passed / total, 4) if total else 0.0,
            'by_gate': {code: by_gate[code] for code in sorted(by_gate)},
            'returned': returned}


def source_table(samples=SAMPLES):
    """«Собрано → релевантных → в ленте → мусора в ленте» per source over all samples."""
    rows = {}
    for name in samples:
        fixture = load(name)
        for item in fixture['items']:
            if item.get('demo'):
                # Демонстрационные объявления не являются публикацией площадки: интерфейс
                # помечает их «ДЕМО» и показывает отдельным счётчиком.
                continue
            row = rows.setdefault(item['source'], {'source': item['source'], 'sampled': 0,
                                                   'relevant': 0, 'in_feed': 0, 'relevant_in_feed': 0})
            label = int(item['label'])
            gated = bool(_gate(item))
            row['sampled'] += 1
            row['relevant'] += label
            if not gated:
                row['in_feed'] += 1
                row['relevant_in_feed'] += label
    table = []
    for row in rows.values():
        noise = (row['in_feed'] - row['relevant_in_feed']) / row['in_feed'] if row['in_feed'] else 0.0
        table.append({**row, 'noise_in_feed': round(noise, 3),
                      'collected': row['source'] not in NOT_COLLECTED,
                      'recall': round(row['relevant_in_feed'] / row['relevant'], 3) if row['relevant'] else None})
    return sorted(table, key=lambda row: (-row['sampled'], row['source']))


def live(store):
    """Live database: how many leads per source, how many in the feed, how many gated.

    An old database (before the lifecycle migration) has no ``archived_at`` column yet: the
    report then describes the same base without the archive split instead of failing.
    """
    with store.connect() as con:
        columns = {row[1] for row in con.execute('PRAGMA table_info(leads)')}
        active = "COALESCE(archived_at,'')=''" if 'archived_at' in columns else '1'
        total = con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]
        rows = con.execute(f'''SELECT source, COUNT(*) n,
                    SUM(COALESCE(rank_gate,'')='' AND {active}) in_feed,
                    SUM(COALESCE(rank_gate,'')<>'') gated,
                    SUM(NOT ({active})) archived
                FROM leads GROUP BY source ORDER BY n DESC''').fetchall()
        gates = con.execute("""SELECT rank_gate, COUNT(*) FROM leads
                WHERE COALESCE(rank_gate,'')<>'' GROUP BY 1 ORDER BY 2 DESC""").fetchall()
        incomplete = con.execute(f"""SELECT COUNT(*) FROM leads WHERE COALESCE(rank_gate,'')='' AND demo=0
                AND {active}
                AND (COALESCE(url,'')='' OR COALESCE(published_at,'')='' OR COALESCE(description,'')='')""").fetchone()[0]
        dated = con.execute(f"""SELECT COUNT(*) FROM leads WHERE COALESCE(rank_gate,'')='' AND demo=0
                AND {active}
                AND COALESCE(published_at,'')<>''""").fetchone()[0]
        feed = con.execute(f"SELECT COUNT(*) FROM leads WHERE COALESCE(rank_gate,'')='' "
                           f"AND {active}").fetchone()[0]
        archived = con.execute(f"SELECT COUNT(*) FROM leads WHERE NOT ({active})").fetchone()[0]
        reasons = ({row[0] or 'other': row[1] for row in con.execute(
            "SELECT archive_reason,COUNT(*) FROM leads WHERE COALESCE(archived_at,'')<>'' GROUP BY 1")}
            if 'archive_reason' in columns else {})
    return {'leads': total, 'feed': feed, 'gated': total - feed - archived,
            'archived': archived, 'archive_reasons': reasons,
            'feed_missing_required_field': incomplete, 'feed_with_date': dated,
            'sources': [dict(row) for row in rows],
            'gates': {row[0]: row[1] for row in gates}}


def report(store=None):
    """The whole measured picture: samples, per-source table, criteria and live counts."""
    measured = _measured()
    criteria = list(measured['criteria'])
    payload = {'samples': measured['samples'], 'sources': measured['sources'],
               'false_gate': measured['false_gate'], 'negative': measured['negative'],
               'criteria': criteria, 'ranking': {'version': scoring.version_label()}}
    if store is not None:
        payload['live'] = live(store)
        # The link-check queue: how many leads wait for a check and how long they have
        # waited. Without it a silent queue (every card «unavailable») looks like a healthy
        # base with nothing to do.
        from . import lifecycle
        try:
            payload['link_queue'] = lifecycle.queue_stats(store)
        except sqlite3.OperationalError:
            # Old database without the lifecycle columns: the report still prints.
            payload['link_queue'] = None
        # TTFR и конверсия откликов: без них калибровка ранжирования по исходам
        # опиралась бы только на статусы, а не на измеренную скорость реакции.
        payload['outreach'] = store.outreach_metrics()
        if payload['live']['feed_missing_required_field']:
            criteria.append({'criterion': 'every feed lead has source/link/date/description',
                             'value': payload['live']['feed_missing_required_field'], 'threshold': 0,
                             'ok': False})
        else:
            criteria.append({'criterion': 'every feed lead has source/link/date/description',
                             'value': 0, 'threshold': 0, 'ok': True})
    payload['ok'] = all(item['ok'] for item in criteria)
    return payload


@lru_cache(maxsize=1)
def _measured():
    """Fixture part of the report, computed once per process.

    ``/api/v1/runtime`` is requested on every page load; re-gating 177 labelled leads each
    time cost about a second. The fixtures are static files and the gates do not depend on
    the weight configuration, so the result is safe to keep.
    """
    samples = {name: evaluate_sample(name) for name in SAMPLES}
    table = source_table()
    false_gate = false_gate_report()
    negative = negative_report()
    criteria = []
    if false_gate['gated_after'] or false_gate['gated_before']:
        criteria.append({'criterion': f"false_gate_rate ({FALSE_GATE_FIXTURE})",
                         'value': false_gate['false_gate_rate'],
                         'threshold': MAX_FALSE_GATE_RATE,
                         'ok': false_gate['false_gate_rate'] <= MAX_FALSE_GATE_RATE})
    if negative['total']:
        # Threshold is exact: a confirmed non-order must never reach the feed.
        criteria.append({'criterion': f"false_positive ({NEGATIVE_FIXTURE})",
                         'value': negative['false_positive'], 'threshold': 0.0,
                         'ok': negative['passed'] == 0})
    for name, sample in samples.items():
        if sample['visible'] and sample['precision'] is not None:
            criteria.append({'criterion': f'precision ({name})', 'value': sample['precision'],
                             'threshold': MIN_PRECISION, 'ok': sample['precision'] >= MIN_PRECISION})
        if sample['relevant'] and sample['recall'] is not None:
            criteria.append({'criterion': f'recall ({name})', 'value': sample['recall'],
                             'threshold': MIN_RECALL, 'ok': sample['recall'] >= MIN_RECALL})
    for row in table:
        if row['in_feed'] and row['collected']:
            criteria.append({'criterion': f"noise in feed ({row['source']})", 'value': row['noise_in_feed'],
                             'threshold': MAX_SOURCE_NOISE, 'ok': row['noise_in_feed'] <= MAX_SOURCE_NOISE})
    return {'samples': samples, 'sources': table, 'false_gate': false_gate,
            'negative': negative, 'criteria': criteria}


def summary(store=None):
    """Compact form for ``/api/v1/runtime``: the verdict and the numbers behind it."""
    payload = report(store)
    return {'ok': payload['ok'],
            'samples': {name: {'precision': sample['precision'], 'recall': sample['recall'],
                               'labelled': sample['labelled'], 'visible': sample['visible']}
                        for name, sample in payload['samples'].items()},
            'false_gate_rate': payload['false_gate']['false_gate_rate'],
            'false_positive': payload['negative']['false_positive'],
            'sources': [{'source': row['source'], 'in_feed': row['in_feed'],
                         'noise_in_feed': row['noise_in_feed']} for row in payload['sources']],
            'ranking': payload['ranking']['version']}


def percent_text(value):
    return '—' if value is None else f'{round(value * 100)}%'


def hours_text(measure):
    if not measure or measure.get('median_hours') is None:
        return '—'
    hours = measure['median_hours']
    return f'{hours:g} ч'


def samples_text(value):
    value = int(value)
    if value % 10 == 1 and value % 100 != 11:
        word = 'замер'
    elif value % 10 in (2, 3, 4) and value % 100 not in (12, 13, 14):
        word = 'замера'
    else:
        word = 'замеров'
    return f'{value} {word}'


def text_report(store=None):
    """Human-readable «запрос → собрано → релевантных → в ленте → вердикт» table."""
    payload = report(store)
    lines = []
    for name, sample in payload['samples'].items():
        lines.append(f"{name}: размечено {sample['labelled']}, релевантных {sample['relevant']}, "
                     f"в ленте {sample['visible']}, precision {sample['precision']}, recall {sample['recall']}, "
                     f"precision@10 {sample['precision@10']}")
        if sample['leaked']:
            lines.append('  утечки: ' + '; '.join(f"#{row['id']} {row['title'][:60]}" for row in sample['leaked']))
        if sample['gates']:
            lines.append('  ворота: ' + ', '.join(f'{code}={count}' for code, count in sample['gates'].items()))
    lines.append('')
    lines.append(f"{'источник':<16}{'размечено':>10}{'релев.':>8}{'в ленте':>9}{'мусор в ленте':>15}")
    for row in payload['sources']:
        lines.append(f"{row['source']:<16}{row['sampled']:>10}{row['relevant']:>8}{row['in_feed']:>9}"
                     f"{row['noise_in_feed']:>15.3f}")
    gate = payload['false_gate']
    lines.append('')
    lines.append(f"ложные ворота: было {gate['false_before']}/{gate['gated_before']} = "
                 f"{gate['false_gate_rate_before']} (QA {gate['baseline']}), стало "
                 f"{gate['false_after']}/{gate['gated_after']} = {gate['false_gate_rate']}")
    if gate['released']:
        lines.append('  освобождено: ' + '; '.join(
            f"#{row['id']} {row['title'][:60]} ({row['gate_before']})" for row in gate['released']))
    if gate['still_false']:
        lines.append('  всё ещё скрыто: ' + '; '.join(
            f"#{row['id']} {row['title'][:60]} ({row['gate']})" for row in gate['still_false']))
    negative = payload['negative']
    lines.append(f"отрицательные примеры: {negative['total']} подтверждённых не-заказов, "
                 f"вернулось в ленту {negative['passed']} (false_positive {negative['false_positive']})")
    if negative['returned']:
        lines.append('  вернулись: ' + '; '.join(
            f"#{row['id']} {row['title'][:50]} ({row['gate']}, {row['origin']})"
            for row in negative['returned']))
    lines.append('')
    for item in payload['criteria']:
        mark = 'OK  ' if item['ok'] else 'FAIL'
        lines.append(f"{mark} {item['criterion']}: {item['value']} (порог {item['threshold']})")
    if 'live' in payload:
        live_ = payload['live']
        lines.append('')
        lines.append(f"БД: лидов {live_['leads']}, в ленте {live_['feed']}, в аудите {live_['gated']}, "
                     f"в архиве {live_.get('archived', 0)}, "
                     f"в ленте без обязательных полей {live_['feed_missing_required_field']}")
        if live_.get('archive_reasons'):
            lines.append('  архив: ' + ', '.join(f'{reason}={count}' for reason, count
                                                 in sorted(live_['archive_reasons'].items())))
    queue = payload.get('link_queue')
    if queue:
        # The queue of link checks: a silent starvation (one source never checked) is a
        # quality defect of the data, so it belongs next to precision and recall.
        lines.append(f"проверка ссылок: ждут {queue['waiting']}, ни разу не проверено "
                     f"{queue['never_checked']}, просрочено {queue['overdue']}, "
                     f"голодают {queue['starved']} (>{queue['starve_days']} дн) · "
                     f"ожидание медиана {queue['median_wait_hours']} ч, максимум {queue['max_wait_hours']} ч")
        for row in queue['sources']:
            lines.append(f"  {row['source']:<16} ждут {row['waiting']:>4} · просрочено {row['overdue']:>4} · "
                         f"последняя проверка {row['last_checked_at'] or '—'} · "
                         f"последняя успешная {row['last_success_at'] or '—'}")
    if 'outreach' in payload:
        outreach = payload['outreach']
        ttfr = outreach['ttfr_top10']
        every = outreach['ttfr_all']
        conversion = outreach['conversion']
        lines.append('')
        lines.append(f"отклики: откликнулись {outreach['funnel']['outreach']}, "
                     f"ответили {outreach['funnel']['replied']}, взяли {outreach['funnel']['taken']} · "
                     f"ответ {percent_text(conversion['outreach_to_reply'])}, "
                     f"взятие {percent_text(conversion['outreach_to_taken'])}")
        lines.append(f"TTFR топ-{outreach['top']}: медиана {hours_text(ttfr)} "
                     f"({samples_text(ttfr['samples'])}) · по всем откликам {hours_text(every)} "
                     f"({samples_text(every['samples'])})")
    lines.append('')
    lines.append(f"ranking: {payload['ranking']['version']} · итог: {'OK' if payload['ok'] else 'ЕСТЬ ОТКАЗЫ'}")
    return '\n'.join(lines)
