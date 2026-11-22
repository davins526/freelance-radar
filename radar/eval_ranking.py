"""Offline ranking-metrics harness: one definition per metric, no network, no database.

The module answers a single question for every candidate ranking approach: on a frozen
hand-labelled fixture, how good is the order at the top of the feed? It computes

* ``precision_at_k(ranked, gold, k)`` — share of relevant leads in the first ``k``;
* ``ndcg_at_10(ranked, gold)`` — binary NDCG@10 with the ideal order of the whole
  labelled set as the normaliser;
* ``recall_at_20(ranked, gold)`` — share of all relevant leads found in the top-20;
* ``junk_ratio_at_10(ranked, gold)`` — share of the top-10 that is junk: a resume, a
  staff vacancy, an advertisement/service, a non-1C task or another role. This is a
  class-based measure, not ``1 - precision``: a borderline negative that the labeller
  could not attribute to junk does not count as junk, it is reported separately.

Everything here is pure stdlib and local files: importing the module reads nothing and
writes nothing. Fixtures are loaded by an explicit path parameter (``load_fixture``),
so a missing file is a clear :class:`FixtureError`, never a network or database call.

Determinism is a hard requirement, not a nicety: a metric that changes between runs
cannot arbitrate between approaches. Therefore

* ordering never iterates a ``set`` — junk classes and table columns are tuples, the
  gold set is an insertion-ordered mapping, fixtures keep their file order;
* :func:`rank_by_score` breaks score ties by the numeric row id and then by ``uid``,
  so equal scores still produce exactly one order;
* every function is pure: same inputs, same output, no caches, no environment reads.

Identity is ``uid = <source>:<content_hash[:10]>`` — the same key ``radar/fixtures.py``
uses; a row ``id`` is a database-snapshot cache and is only a tie-breaker.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

VERSION = 'ranking/eval/1'

FIXTURE_DIR = Path(__file__).resolve().parent.parent / 'tests' / 'fixtures'
TRAIN_FIXTURE = 'ranking_golden.json'
TEST_FIXTURE = 'ranking_frozen_test.json'

PRECISION_K = 10
NDCG_K = 10
RECALL_K = 20
JUNK_K = 10

#: Classes that count as junk in the top-10. Ordered, never a set: the report prints
#: the breakdown in exactly this order.
JUNK_CLASSES = ('resume', 'staff', 'ad', 'non_1c', 'other_role')
CLASS_TITLES = {
    'resume': 'резюме',
    'staff': 'штатная вакансия',
    'ad': 'услуги/реклама',
    'non_1c': 'не-1С',
    'other_role': 'чужая роль',
    'borderline': 'спорное (не мусор)',
}

TABLE_COLUMNS = (
    ('approach', 'подход'),
    ('precision@10', 'precision@10'),
    ('precision@20', 'precision@20'),
    ('ndcg@10', 'NDCG@10'),
    ('recall@20', 'recall@20'),
    ('junk@10', 'мусор в топ-10'),
)

#: ``(подстрока в причине разметки, класс)``; first match wins, so the order matters.
REASON_RULES = (
    ('резюме', 'resume'),
    ('ищу работу', 'resume'),
    ('соискател', 'resume'),
    ('штат', 'staff'),
    ('вакансия', 'staff'),
    ('услуги', 'ad'),
    ('реклам', 'ad'),
    ('аренда', 'ad'),
    ('не заказ', 'ad'),
    ('чужая роль', 'other_role'),
    ('чужая компетенция', 'other_role'),
    ('не-1с', 'non_1c'),
    ('не 1с', 'non_1c'),
    ('borderline', 'borderline'),
    ('спорн', 'borderline'),
    ('нет явной 1с', 'borderline'),
)

#: Fallback for a negative whose reason names no class; only ever applied to label=0.
TEXT_RULES = (
    ('ищу работу', 'resume'),
    ('ищуработу', 'resume'),
    ('резюме', 'resume'),
    ('соискател', 'resume'),
    ('#ищу', 'resume'),
    ('о себе', 'resume'),
    ('в штат', 'staff'),
    ('штатн', 'staff'),
    ('вакансия', 'staff'),
    ('постоянную работу', 'staff'),
    ('трудоустройство', 'staff'),
    ('услуги', 'ad'),
    ('предлагаю', 'ad'),
    ('реклам', 'ad'),
    ('аренда', 'ad'),
    ('накрутк', 'ad'),
    ('бухгалтер', 'other_role'),
    ('менеджер по продажам', 'other_role'),
    ('курьер', 'other_role'),
    ('повар', 'other_role'),
    ('оператор', 'other_role'),
    ('продавец', 'other_role'),
    ('преподават', 'other_role'),
    ('инженер', 'other_role'),
    ('логист', 'other_role'),
    ('мерчандайзер', 'other_role'),
    ('ассистент', 'other_role'),
    ('маркетолог', 'other_role'),
    ('финансовый менеджер', 'other_role'),
    ('сисадмин', 'other_role'),
    ('devops', 'other_role'),
    ('администратор', 'other_role'),
    ('водител', 'other_role'),
    ('официант', 'other_role'),
    ('кладовщик', 'other_role'),
    ('уборщик', 'other_role'),
    ('массажист', 'other_role'),
    ('промоутер', 'other_role'),
    ('журналист', 'other_role'),
    ('агент по недвижимости', 'other_role'),
)


class FixtureError(ValueError):
    """A fixture is missing, unreadable or has no usable identity/labels."""


# ---------------------------------------------------------------------------
# Identity and junk classification
# ---------------------------------------------------------------------------
def uid_of(item):
    """Stable identity of a lead row: ``uid``, else ``source:content_hash[:10]``."""
    uid = item.get('uid')
    if uid:
        return str(uid)
    source = item.get('source') or 'manual'
    digest = item.get('content_hash')
    if digest:
        return f'{source}:{str(digest)[:10]}'
    if item.get('id') is not None:
        return f'{source}:id-{item["id"]}'
    raise FixtureError('у лида нет ни uid, ни content_hash, ни id — идентичность невозможна')


def classify_junk(item):
    """Junk class of a labelled lead, or ``None`` for a relevant one.

    The label decides first: a relevant lead is never junk. A negative is classified
    from its own ``label_reason`` (the labeller's words), then from the text, and only
    then falls back to ``non_1c`` — the class the labelling criterion itself uses for
    «everything that is not a 1C order».
    """
    try:
        label = int(item.get('label', 0))
    except (TypeError, ValueError):
        raise FixtureError(f"{uid_of(item)}: label={item.get('label')!r} не число")
    if label == 1:
        return None
    reason = str(item.get('label_reason') or item.get('reason') or '').lower()
    for needle, name in REASON_RULES:
        if needle in reason:
            return name
    text = ' '.join(str(item.get(key) or '') for key in
                    ('title', 'description', 'employment', 'schedule')).lower()
    for needle, name in TEXT_RULES:
        if needle in text:
            return name
    return 'non_1c'


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
def resolve_fixture(path):
    """Absolute fixture path.

    An absolute path is used as is; a relative one is taken from the current directory
    when it names a real file there (``tests/fixtures/ranking_golden.json`` from the
    repository root), otherwise from ``tests/fixtures`` (``ranking_golden.json``).
    """
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate
    if candidate.exists():
        return candidate.resolve()
    return FIXTURE_DIR / candidate


def enrich(item):
    """Copy of a fixture row with ``uid``, integer ``label`` and junk ``junk`` class."""
    if not isinstance(item, dict):
        raise FixtureError(f'лид должен быть объектом, получено {type(item).__name__}')
    row = dict(item)
    row['uid'] = uid_of(row)
    if 'label' not in row:
        raise FixtureError(f"{row['uid']}: нет поля label — это должна быть фикстура "
                           "разметки (0/1 на каждый лид)")
    try:
        row['label'] = int(row.get('label', 0))
    except (TypeError, ValueError):
        raise FixtureError(f"{row['uid']}: label={row.get('label')!r} не число")
    if row['label'] not in (0, 1):
        raise FixtureError(f"{row['uid']}: label={row['label']} — ожидалось 0 или 1")
    row['junk'] = classify_junk(row)
    return row


def load_fixture(path):
    """Load a labelled fixture from ``path``; no network, no database.

    ``path`` may be absolute, relative to the current directory or relative to
    ``tests/fixtures`` (see :func:`resolve_fixture`). Returns the payload with ``items``
    enriched in file order and ``path`` set. A missing or malformed file is a
    :class:`FixtureError` naming the resolved path and, for a miss, the files that do
    exist.
    """
    candidate = resolve_fixture(path)
    if not candidate.exists():
        available = sorted(entry.name for entry in FIXTURE_DIR.glob('*.json'))
        hint = ', '.join(available) if available else 'нет ни одного'
        raise FixtureError(f'фикстура не найдена: {candidate}. Есть: {hint}')
    if not candidate.is_file():
        raise FixtureError(f'фикстура не файл: {candidate}')
    try:
        text = candidate.read_text(encoding='utf-8')
    except OSError as exc:
        raise FixtureError(f'не удалось прочитать {candidate}: {exc}') from exc
    except UnicodeDecodeError as exc:
        raise FixtureError(f'{candidate}: не UTF-8 ({exc.reason})') from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FixtureError(f'{candidate}: некорректный JSON, строка {exc.lineno}, '
                           f'столбец {exc.colno}: {exc.msg}') from exc
    if isinstance(payload, list):
        payload = {'items': payload}
    if not isinstance(payload, dict) or not isinstance(payload.get('items'), list):
        raise FixtureError(f'{candidate}: ожидался объект с полем "items" (список лидов)')
    result = dict(payload)
    result['items'] = [enrich(item) for item in payload['items']]
    result['path'] = str(candidate)
    return result


def load_train():
    """The calibration sample (``ranking_golden.json``)."""
    return load_fixture(TRAIN_FIXTURE)


def load_test():
    """The frozen test set (``ranking_frozen_test.json``)."""
    return load_fixture(TEST_FIXTURE)


class GoldSet(dict):
    """Insertion-ordered ``uid -> record`` mapping built from a fixture or a plain dict.

    A record is ``{'uid', 'label', 'reason', 'junk'}``. ``labels`` is the flat
    ``uid -> 0/1`` view the metrics need.
    """

    @property
    def labels(self):
        return {uid: record['label'] for uid, record in self.items()}

    @property
    def relevant(self):
        return sum(1 for record in self.values() if record['label'] == 1)


def gold_of(source):
    """Build a :class:`GoldSet` from a loaded fixture, an item list or a mapping.

    Accepted shapes, all deterministic in their own order:

    * a payload from :func:`load_fixture` (uses ``items``);
    * a list of fixture rows (``uid``/``label``/``label_reason``);
    * ``{uid: 0|1}`` or ``{uid: {'label': .., 'reason': ..}}``.
    """
    if isinstance(source, GoldSet):
        return source
    if isinstance(source, dict) and isinstance(source.get('items'), list):
        source = source['items']
    records = []
    if isinstance(source, dict):
        for uid, value in source.items():
            if isinstance(value, dict):
                row = dict(value)
                row.setdefault('uid', uid)
            elif isinstance(value, bool):
                row = {'uid': uid, 'label': int(value)}
            elif isinstance(value, int):
                row = {'uid': uid, 'label': value}
            else:
                raise FixtureError(f'{uid}: метка должна быть 0/1 или записью, '
                                   f'получено {type(value).__name__}')
            records.append(row)
    elif isinstance(source, (list, tuple)):
        records = list(source)
    else:
        raise FixtureError('gold: ожидался загруженный фикстур, список лидов или '
                           f'словарь uid -> метка, получено {type(source).__name__}')
    gold = GoldSet()
    for row in records:
        record = enrich(row)
        if record['uid'] in gold:
            raise FixtureError(f"gold: uid {record['uid']} встречается дважды")
        gold[record['uid']] = {'uid': record['uid'], 'label': record['label'],
                               'reason': str(record.get('label_reason')
                                             or record.get('reason') or ''),
                               'junk': record['junk']}
    return gold


def _ensure_gold(gold):
    return gold if isinstance(gold, GoldSet) else gold_of(gold)


def ranked_uids(ranked):
    """Ordered ``uid`` list from ranked rows (``uid`` strings or lead objects)."""
    result = []
    for entry in ranked:
        if isinstance(entry, dict):
            result.append(uid_of(entry))
        else:
            result.append(str(entry))
    return result


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def precision_at_k(ranked, gold, k=PRECISION_K):
    """Share of relevant leads among the first ``k`` positions.

    The denominator is ``k``, not the length of the list: a ranking that shows only
    five leads does not get the credit of ten. ``k`` must be positive.
    """
    if k <= 0:
        raise ValueError('k должен быть больше нуля')
    labels = _ensure_gold(gold).labels
    head = ranked_uids(ranked)[:k]
    return sum(1 for uid in head if labels.get(uid) == 1) / k


def ndcg_at(ranked, gold, k=NDCG_K):
    """Binary NDCG@``k``; the ideal order is the whole labelled set, relevant first."""
    if k <= 0:
        raise ValueError('k должен быть больше нуля')
    gold_set = _ensure_gold(gold)
    labels = gold_set.labels
    dcg = sum(1.0 / math.log2(position + 2)
              for position, uid in enumerate(ranked_uids(ranked)[:k])
              if labels.get(uid) == 1)
    ideal_count = min(k, gold_set.relevant)
    idcg = sum(1.0 / math.log2(position + 2) for position in range(ideal_count))
    return dcg / idcg if idcg else 0.0


def ndcg_at_10(ranked, gold):
    """Binary NDCG@10 (the harness metric; see :func:`ndcg_at` for other ``k``)."""
    return ndcg_at(ranked, gold, NDCG_K)


def recall_at_20(ranked, gold):
    """Share of all relevant leads that made it into the top-20."""
    gold_set = _ensure_gold(gold)
    labels = gold_set.labels
    relevant = gold_set.relevant
    if not relevant:
        return 0.0
    head = ranked_uids(ranked)[:RECALL_K]
    return sum(1 for uid in head if labels.get(uid) == 1) / relevant


def junk_counts_at_k(ranked, gold, k=JUNK_K):
    """Junk accounting for the top-``k``: totals plus a per-class breakdown.

    ``labelled`` is the denominator of :func:`junk_ratio_at_10`: a lead the fixture
    never labelled is not evidence of junk and is counted as ``unlabelled`` instead.
    """
    if k <= 0:
        raise ValueError('k должен быть больше нуля')
    gold_set = _ensure_gold(gold)
    head = ranked_uids(ranked)[:k]
    counts = {'positions': len(head), 'labelled': 0, 'unlabelled': 0, 'junk': 0,
              'relevant': 0,
              'by_class': {name: 0 for name in CLASS_TITLES}}
    for uid in head:
        record = gold_set.get(uid)
        if record is None:
            counts['unlabelled'] += 1
            continue
        counts['labelled'] += 1
        if record['label'] == 1:
            counts['relevant'] += 1
            continue
        name = record['junk']
        if name is None:
            continue
        counts['by_class'][name] = counts['by_class'].get(name, 0) + 1
        if name in JUNK_CLASSES:
            counts['junk'] += 1
    return counts


def junk_ratio_at_10(ranked, gold):
    """Share of the labelled top-10 that is junk (resume, staff, ad, non-1C, other role)."""
    counts = junk_counts_at_k(ranked, gold, JUNK_K)
    if not counts['labelled']:
        return 0.0
    return counts['junk'] / counts['labelled']


def metrics(ranked, gold, digits=4):
    """All five harness metrics for one ranking, rounded for display and comparison."""
    gold_set = _ensure_gold(gold)
    ranked = ranked_uids(ranked)  # one materialisation: a generator is consumed once
    counts = junk_counts_at_k(ranked, gold_set, JUNK_K)
    result = {
        'precision@10': round(precision_at_k(ranked, gold_set, PRECISION_K), digits),
        'precision@20': round(precision_at_k(ranked, gold_set, RECALL_K), digits),
        'ndcg@10': round(ndcg_at_10(ranked, gold_set), digits),
        'recall@20': round(recall_at_20(ranked, gold_set), digits),
        'junk@10': round(junk_ratio_at_10(ranked, gold_set), digits),
        'junk@10_by_class': {name: counts['by_class'][name] for name in CLASS_TITLES
                             if counts['by_class'][name]},
        'relevant': gold_set.relevant,
        'visible': len(ranked_uids(ranked)),
        'labelled@10': counts['labelled'],
        'unlabelled@10': counts['unlabelled'],
    }
    return result


def evaluate(approach, ranked, gold, digits=4):
    """Metrics row for one approach, ready for :func:`format_table`."""
    row = {'approach': approach}
    row.update(metrics(ranked, gold, digits))
    return row


# ---------------------------------------------------------------------------
# Deterministic ordering
# ---------------------------------------------------------------------------
def _scored_row(row):
    """``(uid, score, id)`` from a ``(uid, score[, id])`` tuple or a mapping."""
    if isinstance(row, dict):
        uid = uid_of(row)
        score = row.get('score')
        lead_id = row.get('id')
    elif isinstance(row, (list, tuple)):
        if len(row) == 2:
            uid, score = row
            lead_id = None
        elif len(row) == 3:
            uid, score, lead_id = row
        else:
            raise FixtureError(f'ожидалось (uid, score) или (uid, score, id), '
                               f'получено {len(row)} полей')
        uid = str(uid)
    else:
        raise FixtureError(f'ожидалась строка (uid, score), получено {type(row).__name__}')
    try:
        value = float(score)
    except (TypeError, ValueError):
        raise FixtureError(f'{uid}: score={score!r} не число')
    if math.isnan(value):
        raise FixtureError(f'{uid}: score=NaN — порядок не определён')
    return uid, value, _id_key(lead_id)


def _id_key(lead_id):
    """Sortable id: real ids first (ascending), a missing id after every real one."""
    if lead_id is None or lead_id == '':
        return (1, 0)
    try:
        return (0, int(lead_id))
    except (TypeError, ValueError):
        return (2, str(lead_id))


def rank_by_score(rows, k=None):
    """Order ``(uid, score)`` rows by score desc, then row id, then ``uid``.

    Equal scores therefore still yield exactly one order, and the order does not depend
    on the input order or on a ``set``. Returns ``uid`` values.
    """
    prepared = [_scored_row(row) for row in rows]
    prepared.sort(key=lambda row: (-row[1], row[2], row[0]))
    ordered = [row[0] for row in prepared]
    return ordered if k is None else ordered[:k]


def order_leads(leads, score_fn, k=None):
    """Rank lead objects by ``score_fn`` with the same deterministic tie-break."""
    rows = []
    for lead in leads:
        rows.append({'uid': uid_of(lead), 'score': score_fn(lead), 'id': lead.get('id')})
    return rank_by_score(rows, k)


# ---------------------------------------------------------------------------
# Report table
# ---------------------------------------------------------------------------
def _cell(value):
    if isinstance(value, float):
        return f'{value:.3f}'
    return str(value)


def _table_row(row):
    """Normalise a metrics row: dict with ``approach``, ``(name, metrics)`` or ``metrics``."""
    if isinstance(row, (list, tuple)) and len(row) == 2:
        approach, values = row
        merged = dict(values)
        merged['approach'] = approach
        return merged
    if not isinstance(row, dict):
        raise FixtureError(f'строка таблицы должна быть словарём, получено '
                           f'{type(row).__name__}')
    merged = dict(row)
    if 'approach' not in merged:
        merged['approach'] = merged.get('name')
    if 'metrics' in merged and isinstance(merged['metrics'], dict):
        inner = dict(merged['metrics'])
        inner['approach'] = merged['approach']
        merged = inner
    if merged.get('approach') is None:
        raise FixtureError('строка таблицы без названия подхода')
    return merged


def _render(headers, cells, fmt):
    """Render a header row plus string cells; ``markdown`` or aligned ``text``."""
    if fmt == 'markdown':
        lines = ['| ' + ' | '.join(headers) + ' |',
                 '|' + '|'.join(['---'] * len(headers)) + '|']
        for row in cells:
            lines.append('| ' + ' | '.join(row) + ' |')
        return '\n'.join(lines)
    widths = [max([len(headers[index])] + [len(row[index]) for row in cells])
              for index in range(len(headers))]
    lines = ['  '.join(headers[index].ljust(widths[index])
                       for index in range(len(headers))).rstrip(),
             '  '.join('-' * widths[index] for index in range(len(headers)))]
    for row in cells:
        parts = [row[0].ljust(widths[0])]
        parts.extend(row[index].rjust(widths[index]) for index in range(1, len(headers)))
        lines.append('  '.join(parts))
    return '\n'.join(lines)


def format_table(rows, fmt='markdown', title=None):
    """Render «подход → precision@10 → precision@20 → NDCG@10 → recall@20 → мусор».

    ``rows`` keeps the caller's order — nothing is sorted here, so the report reads the
    same on every run. ``fmt`` is ``'markdown'`` or ``'text'`` (aligned plain text).
    """
    if fmt not in ('markdown', 'text'):
        raise ValueError("fmt должен быть 'markdown' или 'text'")
    prepared = [_table_row(row) for row in rows]
    headers = [label for _, label in TABLE_COLUMNS]
    cells = [[_cell(row.get(key, '')) for key, _ in TABLE_COLUMNS] for row in prepared]
    body = _render(headers, cells, fmt)
    if not title:
        return body
    if fmt == 'markdown':
        return f'### {title}\n\n{body}'
    return f'{title}\n\n{body}'


def table(approaches, gold, fmt='markdown', title=None):
    """Metrics table for ``[(approach, ranked), ...]`` on one gold set."""
    return format_table([evaluate(name, ranked, gold) for name, ranked in approaches],
                        fmt=fmt, title=title)


def junk_breakdown(rows, fmt='markdown'):
    """Per-class junk counts of the top-10, one line per approach (report appendix)."""
    if fmt not in ('markdown', 'text'):
        raise ValueError("fmt должен быть 'markdown' или 'text'")
    headers = ['подход'] + [CLASS_TITLES[name] for name in CLASS_TITLES]
    cells = []
    for row in rows:
        row = _table_row(row)
        counts = row.get('junk@10_by_class') or {}
        cells.append([str(row['approach'])] +
                     [str(counts.get(name, 0)) for name in CLASS_TITLES])
    return _render(headers, cells, fmt)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def load_ranked(path):
    """Read a ranked-list file: ``[uid, ...]`` or ``{approach: [uid, ...]}``."""
    candidate = Path(path).expanduser()
    if not candidate.exists():
        raise FixtureError(f'список отранжированных лидов не найден: {candidate}')
    try:
        payload = json.loads(candidate.read_text(encoding='utf-8'))
    except json.JSONDecodeError as exc:
        raise FixtureError(f'{candidate}: некорректный JSON, строка {exc.lineno}: '
                           f'{exc.msg}') from exc
    if isinstance(payload, list):
        return [('ranked', payload)]
    if isinstance(payload, dict):
        if isinstance(payload.get('approaches'), dict):
            payload = payload['approaches']
        approaches = []
        for name in payload:
            value = payload[name]
            if isinstance(value, dict):
                for key in ('ranked', 'uids', 'order'):
                    if isinstance(value.get(key), list):
                        value = value[key]
                        break
            if not isinstance(value, list):
                raise FixtureError(f'{candidate}: подход {name!r} должен быть списком uid')
            approaches.append((name, value))
        return approaches
    raise FixtureError(f'{candidate}: ожидался список uid или объект подход -> список')


def build_parser():
    parser = argparse.ArgumentParser(
        prog='python -m radar.eval_ranking',
        description='Offline ranking metrics on a frozen hand-labelled fixture.')
    parser.add_argument('--gold', default=TEST_FIXTURE,
                        help=f'фикстура разметки (по умолчанию {TEST_FIXTURE})')
    parser.add_argument('--ranked', required=True,
                        help='JSON: список uid или объект «подход -> список uid»')
    parser.add_argument('--format', dest='fmt', default='markdown',
                        choices=('markdown', 'text'))
    parser.add_argument('--title', default=None)
    parser.add_argument('--breakdown', action='store_true',
                        help='добавить разбивку мусора в топ-10 по классам')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        gold = load_fixture(args.gold)
        approaches = load_ranked(args.ranked)
        rows = [evaluate(name, ranked, gold) for name, ranked in approaches]
    except FixtureError as exc:
        print(f'ошибка: {exc}', file=sys.stderr)
        return 2
    print(format_table(rows, fmt=args.fmt, title=args.title))
    if args.breakdown:
        print()
        print(junk_breakdown(rows, fmt=args.fmt))
    return 0


if __name__ == '__main__':
    sys.exit(main())
