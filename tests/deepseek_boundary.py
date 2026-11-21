"""Targeted DEV/CONS boundary check on real leads already analysed by 0.5.1.

Compares the stored dossier (previous prompt) with a fresh call using the current prompt.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import ROOT, load_env
from radar.ai import PLUSVIBE_PAID_MODEL, CloudAnalyzer, cloud_configuration
from radar.dossier import PROMPT, parse
from radar.privacy import redact
from radar.storage import Store

LEADS = {
    24: ('development', {'integration', 'setup', 'customization'}),
    38: ('development', {'integration', 'setup', 'customization'}),
    26: ('development', {'integration', 'setup'}),
    34: ('development', {'integration', 'development'}),
    42: ('development', {'customization', 'development'}),
    51: ('development', {'integration', 'development'}),
}


def main():
    db, target = Path(sys.argv[1]), Path(sys.argv[2])
    load_env(ROOT / '.env')
    provider, key = cloud_configuration()
    model = os.getenv('RADAR_DEEP_MODEL') or PLUSVIBE_PAID_MODEL
    analyzer = CloudAnalyzer(key, model=model, provider=provider)
    store = Store(db)
    rows = []
    for lead_id, (category, kinds) in LEADS.items():
        lead = store.get(lead_id)
        if not lead:
            continue
        state = {'title': redact(lead['title']), 'description': redact(lead['description']),
                 'description_excerpt': lead['description_excerpt'], 'team': {}}
        usage = {}
        started = time.monotonic()
        answer = analyzer.chat([{'role': 'system', 'content': PROMPT},
                                {'role': 'user', 'content': json.dumps(state, ensure_ascii=False)}],
                               max_tokens=1800, temperature=.1, json_mode=True, metadata=usage)
        parsed = parse(json.loads(answer), state)
        before = lead.get('dossier') or {}
        rows.append({
            'id': lead_id, 'title': lead['title'][:90],
            'expected_category': category, 'expected_kinds': sorted(kinds),
            'before': {'category': before.get('task_category'), 'kind': before.get('work_kind')},
            'after': {'category': parsed['task_category'], 'kind': parsed['work_kind'],
                      'confidence': parsed.get('confidence'), 'problem': parsed.get('problem'),
                      'expected_result': parsed.get('expected_result')},
            'category_ok': parsed['task_category'] == category,
            'kind_ok': parsed['work_kind'] in kinds,
            'usage': usage, 'duration_ms': round((time.monotonic() - started) * 1000),
        })
        print(f"{lead_id}: {before.get('task_category')} -> {parsed['task_category']} / {parsed['work_kind']}", flush=True)
    report = {'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
              'model': model, 'rows': rows,
              'summary': {'calls': len(rows),
                          'category_ok': sum(r['category_ok'] for r in rows),
                          'kind_ok': sum(r['kind_ok'] for r in rows),
                          'prompt_tokens': sum((r['usage'].get('prompt_tokens') or 0) for r in rows),
                          'completion_tokens': sum((r['usage'].get('completion_tokens') or 0) for r in rows)}}
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report['summary'], ensure_ascii=False))


if __name__ == '__main__':
    main()