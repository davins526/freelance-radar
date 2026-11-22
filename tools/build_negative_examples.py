"""Собрать подтверждённые отрицательные примеры из аудита отбора.

Набор — это фикстура, а не копия базы: по каждому примеру сохранены только те поля,
которые нужны воротам (``radar.scoring.gate_of``) и человеку (заголовок, источник,
ссылка, причина). Поэтому тест не зависит от прод-БД и от переезда id.

Правила отбора, чтобы файл оставался воспроизводимым:

* источник — только текущий аудит (``rank_gate <> ''``), по возрастанию id;
* сохранённая причина обязана совпадать с текущим правилом, иначе пример проверит не
  то, что записано в фикстуре, и он попадает в ``skipped_rule_drift``;
* дубликаты склеиваются по ``uid`` (``<source>:<content_hash[:10]>``);
* если по причине в аудите меньше ``--per-gate`` примеров, сохраняются все существующие:
  выдуманных публикаций в наборе нет, нехватка видна в блоке ``coverage``;
* ``hand_label`` отмечает примеры, которые дополнительно размечены человеком
  (``label = 0``) в одном из наборов ``tests/fixtures``.

Запуск: ``python tools/build_negative_examples.py`` (прод-БД открывается только на чтение).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import fixtures, scoring  # noqa: E402

DEFAULT_DB = ROOT / 'data' / 'radar-mvp-test.sqlite3'
OUT = ROOT / 'tests' / 'fixtures' / 'negative_examples.json'
GATE_ORDER = ('not_1c', 'resume', 'offer', 'other_role', 'leadgen', 'equipment',
              'study', 'no_link')
# Ручная разметка тех же публикаций: подтверждает, что пример — не заказ.
LABELLED = ('ranking_golden.json', 'false_gate_sample.json', 'source_audit.json',
            'ranking_pool_labelled.json')
PER_GATE = 5
WHY = {
    'not_1c': 'Не заказ на 1С: в публикации нет работ по платформе 1С — предмет другой '
              '(сайт, WordPress, парсинг, дизайн и т. п.).',
    'resume': 'Резюме: автор ищет работу, а не заказывает разработку.',
    'offer': 'Предложение услуг или аренда: автор продаёт, а не покупает работу.',
    'other_role': 'Нужен специалист другой роли (бухгалтер, финансист, DevOps), '
                  'а не 1С-разработчик.',
    'leadgen': 'Поиск клиентов / лидогенерация: задача — приводить заказчиков, '
               'а не делать 1С.',
    'equipment': 'Оборудование и инфраструктура (касса, печать, RDP), а не разработка на 1С.',
    'study': 'Учебное или тестовое задание, а не рабочий заказ.',
    'no_link': 'Нет ссылки на первоисточник: проверить публикацию негде, '
               'это заголовок, а не заказ.',
}
KEEP = ('title', 'description', 'url', 'published_at', 'employment', 'config_names',
        'demo', 'source')


def audit_rows(path):
    """Лиды аудита из прод-БД: только чтение, никаких изменений."""
    con = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in con.execute(
            "SELECT * FROM leads WHERE COALESCE(rank_gate,'')<>'' AND demo=0 ORDER BY id")]
        total = con.execute('SELECT COUNT(*) FROM leads').fetchone()[0]
        gated = con.execute(
            "SELECT COUNT(*) FROM leads WHERE COALESCE(rank_gate,'')<>''").fetchone()[0]
    finally:
        con.close()
    return rows, {'file': path.name, 'leads': total, 'gated': gated}


def hand_labels():
    """uid → набор, в котором публикация размечена человеком как не-заказ."""
    labels = {}
    for name in LABELLED:
        try:
            payload = fixtures.load(name)
        except FileNotFoundError:
            continue
        for row in payload['items']:
            if int(row.get('label', -1)) == 0 and not row.get('demo'):
                labels.setdefault(row['uid'], name.removesuffix('.json'))
    return labels


def item_from(row, labelled):
    item = {key: row.get(key) for key in KEEP}
    item['demo'] = bool(item.get('demo'))
    if isinstance(item.get('config_names'), str):
        try:
            item['config_names'] = json.loads(item['config_names'] or '[]')
        except ValueError:
            item['config_names'] = []
    item['config_names'] = item.get('config_names') or []
    item['label'] = 0
    item['id'] = row.get('id')
    # Причина, которая лежит в базе: пример обязан оставаться в аудите именно с ней.
    item['stored_gate'] = row.get('rank_gate') or ''
    item['gate'] = scoring.gate_of(item)[0]
    item = fixtures.enrich(item)
    item['origin'] = 'audit'
    item['origin_ref'] = f"audit:{row['id']}"
    if item['uid'] in labelled:
        item['hand_label'] = labelled[item['uid']]
    short = (item.get('title') or '').strip()
    if len(short) > 90:
        short = short[:89].rstrip() + '…'
    why = WHY[item['gate']]
    if item['gate'] == 'no_link' and (item.get('title') or '').startswith('Тест'):
        why = ('Нет ссылки на первоисточник: тестовая публикация без ссылки — правило '
               'no_link обязано держать её вне ленты.')
    item['why'] = f"{why} Заголовок: «{short}»."
    return item


def collect(db_path, per_gate=PER_GATE):
    rows, source_db = audit_rows(db_path)
    labelled = hand_labels()
    selected, skipped, seen = {}, [], set()
    for row in rows:
        gate = scoring.gate_of(row)[0]
        if gate != (row.get('rank_gate') or ''):
            # Сохранённая причина разошлась с текущим правилом — такой пример проверит
            # не то, что записано в фикстуре, поэтому он не попадает в набор.
            skipped.append({'id': row['id'], 'stored': row.get('rank_gate'),
                            'computed': gate, 'title': (row.get('title') or '')[:80]})
            continue
        if gate not in GATE_ORDER or len(selected.get(gate, [])) >= per_gate:
            continue
        item = item_from(row, labelled)
        if item['uid'] in seen:
            continue
        seen.add(item['uid'])
        selected.setdefault(gate, []).append(item)
    items = [item for gate in GATE_ORDER for item in selected.get(gate, [])]
    coverage = {gate: {'examples': len(selected.get(gate, [])), 'target': per_gate,
                       'label': scoring.GATES.get(gate, gate),
                       'short': len(selected.get(gate, [])) < per_gate}
                for gate in GATE_ORDER}
    short = [gate for gate, row in coverage.items() if row['short']]
    payload = {
        'name': 'negative_examples',
        'description': (
            'Подтверждённые отрицательные примеры отбора: публикации из текущего аудита, '
            'про которые человек подтвердил, что это не заказ на 1С. Каждая обязана '
            'оставаться в аудите; если правило ослабнет и пример вернётся в ленту, тест '
            'падает и называет публикации. Используется как отрицательная выборка при '
            'калибровке: метрика false_positive по воротам.'),
        'criterion': {
            '1': 'ни один пример не попадает в ленту (false_positive = 0)',
            '2': 'каждый пример остаётся в аудите с той же причиной',
            '3': 'набор покрывает все причины отбора',
        },
        'source_db': source_db,
        'per_gate_target': per_gate,
        'coverage': coverage,
        'shortfall_note': (
            'По причинам ' + ', '.join(short) + f' в текущем аудите меньше {per_gate} '
            'подтверждённых примеров — сохранены все существующие. Выдуманных публикаций '
            'в наборе нет.' if short else 'Все причины покрыты целевым числом примеров.'),
        'skipped_rule_drift': skipped,
        'count': len(items),
        'items': items,
    }
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.getenv('RADAR_DB_PATH') or DEFAULT_DB,
                        help='путь к базе (открывается только на чтение)')
    parser.add_argument('--out', default=OUT)
    parser.add_argument('--per-gate', type=int, default=PER_GATE)
    args = parser.parse_args(argv)
    payload = collect(Path(args.db), args.per_gate)
    out = Path(args.out)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f"записано {payload['count']} примеров → {out}")
    for gate, row in payload['coverage'].items():
        mark = '!' if row['short'] else ' '
        print(f" {mark} {gate:<11} {row['examples']}/{row['target']}  {row['label']}")
    if payload['skipped_rule_drift']:
        print(f"пропущено из-за расхождения с сохранённой причиной: "
              f"{len(payload['skipped_rule_drift'])}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
