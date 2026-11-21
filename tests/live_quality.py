"""Deterministic quality checks of real dossiers: quotes, budgets, deadlines, coverage."""
import json
import sqlite3
import sys
from collections import Counter

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
rows = [dict(row) for row in con.execute(
    "SELECT id,title,description,dossier,json_extract(dossier,'$.task_category') deep_type "
    "FROM leads WHERE dossier<>'{}'")]
report = {'dossiers': len(rows), 'violations': [], 'categories': Counter(),
          'kinds': Counter(), 'recommendations': Counter(),
          'facts': 0, 'facts_valid': 0, 'systems': 0, 'systems_valid': 0,
          'budget_claims': 0, 'budget_invalid': 0, 'deadline_claims': 0, 'deadline_invalid': 0,
          'hours_claims': 0, 'empty_expected': 0}
for row in rows:
    deep = json.loads(row['dossier'])
    original = ' '.join((row['title'] + ' ' + row['description']).casefold().split())
    report['categories'][deep.get('task_category')] += 1
    report['kinds'][deep.get('work_kind')] += 1
    report['recommendations'][deep.get('recommendation')] += 1
    if not (deep.get('expected_result') or deep.get('deliverable')):
        report['empty_expected'] += 1
    for fact in deep.get('facts') or []:
        report['facts'] += 1
        if ' '.join(fact.casefold().split()) in original:
            report['facts_valid'] += 1
        else:
            report['violations'].append({'id': row['id'], 'kind': 'fact', 'value': fact[:120]})
    for system in (deep.get('external_systems') or []) + (deep.get('api_protocols') or []):
        report['systems'] += 1
        if system.casefold() in original:
            report['systems_valid'] += 1
        else:
            report['violations'].append({'id': row['id'], 'kind': 'system', 'value': system[:120]})
    budget = deep.get('budget')
    if budget:
        report['budget_claims'] += 1
        quote = ' '.join((budget.get('quote') or '').casefold().split())
        if not quote or quote not in original:
            report['budget_invalid'] += 1
            report['violations'].append({'id': row['id'], 'kind': 'budget', 'value': budget})
    deadline = deep.get('deadline')
    if deadline:
        report['deadline_claims'] += 1
        quote = ' '.join((deadline.get('quote') or '').casefold().split())
        if not quote or quote not in original:
            report['deadline_invalid'] += 1
            report['violations'].append({'id': row['id'], 'kind': 'deadline', 'value': deadline})
    if deep.get('estimated_hours'):
        report['hours_claims'] += 1
report['categories'] = dict(report['categories'])
report['kinds'] = dict(report['kinds'])
report['recommendations'] = dict(report['recommendations'])
report['fact_validity'] = round(report['facts_valid'] / max(1, report['facts']), 3)
report['system_validity'] = round(report['systems_valid'] / max(1, report['systems']), 3)
report['dev_cons'] = dict(Counter(row['deep_type'] for row in rows))
open(sys.argv[2], 'w', encoding='utf-8').write(json.dumps(report, ensure_ascii=False, indent=1))
print(json.dumps({key: report[key] for key in ('dossiers', 'fact_validity', 'system_validity',
                                               'budget_claims', 'budget_invalid', 'deadline_claims',
                                               'deadline_invalid', 'hours_claims', 'empty_expected',
                                               'violations')}, ensure_ascii=False))
con.close()