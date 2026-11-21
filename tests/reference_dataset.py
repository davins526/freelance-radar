"""Build the manually labelled reference dataset from real stored publications.

Labels are assigned by a human reviewer; the script only copies the publication
text so the dataset stays reproducible. Run from the repository root:

    python -m tests.reference_dataset data/acceptance-20261121.sqlite3

Expansion to 100-200 items works by adding entries to LABELS.
"""
import json
import sqlite3
import sys
from pathlib import Path

OUTPUT = Path('data/reference/labelled.json')

# lead_id: (route, work types, configuration, reviewer note)
LABELS = {
    8: ('KEEP', ['SUPPORT'], 'OTHER_1C', '1С не запускается — восстановление и сопровождение'),
    10: ('KEEP', ['INTEGRATION'], '1C:УТ', 'синхронизация товаров с Prom.ua'),
    21: ('KEEP', ['CONFIGURATION', 'CUSTOMIZATION'], '1C:УНФ', 'донастройка УНФ и перенос сотрудников'),
    26: ('KEEP', ['INTEGRATION'], 'OTHER_1C', 'CRM подключают к 1С'),
    29: ('KEEP', ['SUPPORT', 'CUSTOMIZATION'], 'OTHER_1C', 'исправление базы 1С:Розница'),
    31: ('KEEP', ['CONFIGURATION'], 'OTHER_1C', 'полная настройка 1С для автомагазина'),
    35: ('KEEP', ['CUSTOMIZATION'], 'OTHER_1C', 'срочная доработка расширения'),
    39: ('KEEP', ['PROJECT_DEVELOPMENT', 'INTEGRATION'], '1C:УТ', 'магазин с интеграцией 1С:УТ 11'),
    40: ('KEEP', ['INTEGRATION', 'CONFIGURATION'], '1C:УТ', 'подключение ТСД к УТ 11.5'),
    42: ('KEEP', ['INTEGRATION'], '1C:УТ', 'модуль обмена 1С-Битрикс с УТ 11.5'),
    46: ('KEEP', ['INTEGRATION', 'CUSTOMIZATION'], '1C:УНФ', 'доработка интеграции УНФ с API Новой почты'),
    50: ('KEEP', ['INTEGRATION'], '1C:ЗУП', 'загрузка зарплаты в ЗУП по API'),
    51: ('KEEP', ['CUSTOMIZATION'], 'OTHER_1C', 'доработка РМК в КА 2.5'),
    56: ('KEEP', ['INTEGRATION', 'CUSTOMIZATION'], '1C:УНФ', 'интеграция УНФ с MAX / Цифровой ID'),
    57: ('KEEP', ['INTEGRATION', 'SUPPORT'], 'OTHER_1C', 'ошибки обмена 1С с ТСД'),
    59: ('REJECT', [], '1C:ERP', 'штатная вакансия бухгалтера, не проект'),
    60: ('KEEP', ['INTEGRATION'], 'OTHER_1C', 'интеграция BAS УМБ с WordPress'),
    62: ('KEEP', ['INTEGRATION'], 'OTHER_1C', 'исправление обмена 1С и ТСД'),
    65: ('KEEP', ['CONSULTATION', 'CONFIGURATION'], '1C:УНФ', 'обучение работе в УНФ и отчёты'),
    67: ('KEEP', ['CONSULTATION'], 'OTHER_1C', 'консультации по ЧЗ и мобильному рабочему месту'),
    69: ('REVIEW', ['CONSULTATION'], 'UNKNOWN', 'консультация без предмета и объёма'),
    75: ('REVIEW', ['SUPPORT'], 'OTHER_1C', 'проблема печати и RDP, связь с 1С неясна'),
    77: ('REVIEW', ['CUSTOMIZATION'], 'UNKNOWN', 'доработка 1С без деталей, файл недоступен'),
    83: ('KEEP', ['INTEGRATION'], 'OTHER_1C', 'BAS и API поставщика BRAIN'),
    86: ('REVIEW', ['INTEGRATION', 'PROJECT_DEVELOPMENT'], 'UNKNOWN', 'плохой текст, связь с 1С вероятна'),
    87: ('REVIEW', ['CONSULTATION'], '1C:БП', 'помощь с учебным заданием в Бухгалтерии'),
    88: ('KEEP', ['CUSTOMIZATION'], 'OTHER_1C', 'задача по 1С:Альфа, изменение проведения'),
    90: ('KEEP', ['CONFIGURATION', 'SUPPORT'], 'OTHER_1C', 'отмена ошибочных записей ЕФС-1'),
    91: ('KEEP', ['INTEGRATION', 'CUSTOMIZATION'], 'OTHER_1C', 'задачи по Битрикс и 1С:КА'),
    92: ('KEEP', ['INTEGRATION'], 'OTHER_1C', 'связка Access 97 с 1С 8.3'),
    94: ('KEEP', ['CUSTOMIZATION'], '1C:БП', 'выгрузка данных конкретного ООО из БП КОРП'),
    95: ('REVIEW', ['CUSTOMIZATION'], 'NON_1C', 'в основном сайт на Битрикс, 1С не затронута'),
    96: ('REJECT', [], 'NON_1C', 'вакансия по продажам ИТ-услуг'),
    98: ('REJECT', [], 'NON_1C', 'контент-маркетолог'),
    99: ('REJECT', [], 'NON_1C', 'вёрстка для Битрикс, платформа 1С не нужна'),
    100: ('REJECT', [], 'OTHER_1C', 'аренда сертификатов — предложение услуг'),
    101: ('REJECT', [], 'UNKNOWN', 'самопрезентация соискателя'),
    3: ('REJECT', [], 'NON_1C', 'упаковка языкового курса'),
    16: ('REJECT', [], 'NON_1C', 'тестирование Android-игры'),
    17: ('REJECT', [], 'NON_1C', '3D-модель пресса'),
    20: ('REJECT', [], 'NON_1C', 'магазин на Shopify'),
    27: ('REJECT', [], 'NON_1C', 'мобильное приложение'),
    32: ('REJECT', [], 'NON_1C', 'переработка сайта на OpenCart'),
    72: ('REJECT', [], 'NON_1C', 'автоматизация маркетплейсов на n8n'),
    84: ('REJECT', [], 'NON_1C', 'видеопрезентация для YouTube'),
    89: ('REJECT', [], 'NON_1C', 'личный ассистент'),
    93: ('REJECT', [], 'NON_1C', 'оптимизация WordPress'),
}

# Synthetic cases keep the ЖКХ priority represented; they are marked as such.
SYNTHETIC = [
    {'id': 'synthetic-housing-1', 'source': 'manual',
     'title': 'Доработка начислений в 1С:ЖКХ',
     'description': 'Нужно доработать расчёт начислений в 1С:ЖКХ: добавить перерасчёт по ЕПД и печатную форму '
                    'квитанции. Есть типовая конфигурация, доступ к базе предоставим.',
     'label': 'KEEP', 'work_types': ['CUSTOMIZATION'], 'configuration': '1C:ЖКХ'},
    {'id': 'synthetic-housing-2', 'source': 'manual',
     'title': 'Интеграция 1С:ЖКХ с порталом ЕПД',
     'description': 'Требуется настроить обмен начислениями между 1С:ЖКХ и порталом ЕПД по API, выгрузка раз в сутки.',
     'label': 'KEEP', 'work_types': ['INTEGRATION'], 'configuration': '1C:ЖКХ'},
]


def build(db_path, output=OUTPUT):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    items = []
    for lead_id, (label, work_types, configuration, note) in LABELS.items():
        row = con.execute('SELECT source,title,description FROM leads WHERE id=?', (lead_id,)).fetchone()
        if not row:
            continue
        items.append({'id': f'lead-{lead_id}', 'source': row['source'], 'title': row['title'],
                      'description': row['description'], 'label': label, 'work_types': work_types,
                      'configuration': configuration, 'origin': 'live-db', 'note': note})
    con.close()
    for item in SYNTHETIC:
        items.append({**item, 'origin': 'synthetic', 'note': 'приоритетное направление ЖКХ'})
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({'version': 'reference/1', 'created': '2026-11-21',
                                  'labels': ['KEEP', 'REVIEW', 'REJECT'], 'items': items},
                                 ensure_ascii=False, indent=1), encoding='utf-8')
    return len(items)


if __name__ == '__main__':
    count = build(sys.argv[1] if len(sys.argv) > 1 else 'data/acceptance-20261121.sqlite3')
    print(f'written {count} items to {OUTPUT}')

