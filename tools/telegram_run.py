"""Контролируемый прогон Telegram-коллектора: отчёт «канал → постов → релевантных →
новых → дублей», лиды в базе до и после.

Запуск из каталога проекта::

    python tools/telegram_run.py            # один прогон по RADAR_TELEGRAM_CHANNELS
    python tools/telegram_run.py --dry-run  # только разбор, без записи в базу

Прогон идёт тем же путём, что и обычный сбор: ``telegram.collect_telegram`` плюс
``main.save_scan`` с квотой источника и потолком новых строк. Ничего не удаляет и не
меняет существующие строки — только добавляет новые и записывает алиасы публикаций.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import main  # noqa: E402  (нужен путь к проекту)
from radar import sources, telegram  # noqa: E402
from radar.intake import describe as describe_intake  # noqa: E402
from radar.search import DEFAULT_FL_FILTERS  # noqa: E402
from radar.settings import database_path  # noqa: E402
from radar.storage import Store  # noqa: E402

FEED_SQL = "COALESCE(rank_gate,'')='' AND COALESCE(route,'')<>'REJECT'"


def snapshot(store):
    with store.connect() as con:
        row = con.execute(f'''SELECT COUNT(*) total,
            COALESCE(SUM({FEED_SQL}),0) feed,
            COALESCE(SUM(source='telegram'),0) telegram
            FROM leads''').fetchone()
        digest = hashlib.sha256()
        for item in con.execute('SELECT id,source,external_id,content_hash FROM leads ORDER BY id'):
            digest.update(f'{item["id"]}|{item["source"]}|{item["external_id"]}|'
                          f'{item["content_hash"]}'.encode('utf-8'))
        calls = con.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0]
    return {'total': row['total'], 'feed': row['feed'], 'telegram': row['telegram'],
            'sha256': digest.hexdigest(), 'model_calls': calls}


def channel_of(external_id):
    parts = external_id.split(':')
    return parts[1] if len(parts) > 2 else ''


def run(dry_run=False):
    main.load_env(ROOT / '.env')
    path = database_path(ROOT)
    store = Store(path)
    print(f'База данных: {path}')
    before = snapshot(store)
    print(f'До прогона: лидов {before["total"]}, в ленте {before["feed"]}, '
          f'telegram {before["telegram"]}, вызовов моделей {before["model_calls"]}')

    options = sources.search_inputs({
        'limit': 30,
        'filters': {'required': DEFAULT_FL_FILTERS['required'], 'any': '', 'exclude': '',
                    'min_budget': 0, 'max_budget': 0, 'currency': 'RUB'},
    })
    stats = {}
    raw = list(telegram.collect_telegram(options.match, stats=stats))
    leads = [{**lead, 'intake': describe_intake(lead, options)} for lead in raw]
    print(f'Запросов к превью: {sum(item["pages"] for item in stats["channels"].values())}, '
          f'постов {stats["posts"]}, релевантных {stats["relevant"]}')
    if stats['errors']:
        print('Ошибки каналов:', json.dumps(stats['errors'], ensure_ascii=False))

    table = []
    budget = main.scan_budget()
    quota = sources.scan_quota('telegram', options.limit)
    for channel, numbers in stats['channels'].items():
        subset = [lead for lead in leads if channel_of(lead['external_id']) == channel]
        row = {'channel': channel, 'posts': numbers['posts'], 'pages': numbers['pages'],
               'relevant': numbers['relevant'], 'rejected': numbers['rejected'],
               'added': 0, 'existing': 0}
        if not dry_run and subset:
            result = main.save_scan(store, subset, quota=quota, budget=budget)
            row.update(added=result['added'], existing=result['existing'],
                       updated=result['updated'])
        table.append(row)

    after = snapshot(store)
    print(f'После прогона: лидов {after["total"]}, в ленте {after["feed"]}, '
          f'telegram {after["telegram"]}, вызовов моделей {after["model_calls"]}')
    print()
    print('| канал | страниц | постов | релевантных | новых | дублей | отсеяно |')
    print('|---|---|---|---|---|---|---|')
    for row in table:
        rejected = ', '.join(f'{key}={value}' for key, value in sorted(row['rejected'].items())) or '—'
        print(f'| {row["channel"]} | {row["pages"]} | {row["posts"]} | {row["relevant"]} | '
              f'{row["added"]} | {row["existing"]} | {rejected} |')
    total_rejected = sum(sum(row['rejected'].values()) for row in table)
    print(f'| **итого** | | {sum(r["posts"] for r in table)} | '
          f'{sum(r["relevant"] for r in table)} | {sum(r["added"] for r in table)} | '
          f'{sum(r["existing"] for r in table)} | {total_rejected} |')
    print()
    print(json.dumps({'before': before, 'after': after, 'stats': stats, 'table': table,
                      'dry_run': dry_run, 'quota': quota, 'budget_limit': budget.limit,
                      'budget_used': budget.used()}, ensure_ascii=False, indent=2))
    return {'before': before, 'after': after, 'stats': stats, 'table': table}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Контролируемый прогон Telegram-коллектора')
    parser.add_argument('--dry-run', action='store_true', help='Только разбор, без записи в базу')
    args = parser.parse_args()
    run(dry_run=args.dry_run)
