"""Exact token totals from recorded provider payloads (Jev uses input/output keys)."""
import json
import sqlite3
import sys

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
out = {}
for stage in ('qualify', 'deep'):
    rows = [json.loads(row[0]) for row in con.execute(
        'SELECT result FROM model_results WHERE stage=?', (stage,))]
    prompt = completion = 0
    for payload in rows:
        usage = payload.get('usage') or {}
        prompt += usage.get('prompt_tokens', usage.get('input_tokens', 0)) or 0
        completion += usage.get('completion_tokens', usage.get('output_tokens', 0)) or 0
    out[stage] = {'cached_results': len(rows), 'prompt_tokens': prompt,
                  'completion_tokens': completion, 'total_tokens': prompt + completion,
                  'reported_cost': None}
out['total_tokens'] = out['qualify']['total_tokens'] + out['deep']['total_tokens']
ledger = con.execute("""SELECT stage,status,COUNT(*) n,COALESCE(SUM(total_tokens),0) tokens,
    COALESCE(AVG(duration_ms),0) avg_ms FROM model_calls GROUP BY stage,status""").fetchall()
out['ledger'] = [{'stage': r[0], 'status': r[1], 'n': r[2], 'tokens': r[3], 'avg_ms': round(r[4])} for r in ledger]
print(json.dumps(out, ensure_ascii=False, indent=2))
con.close()