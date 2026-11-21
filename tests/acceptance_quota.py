"""List publications stored but not queued, and processed leads that skipped the model."""
import json
import sqlite3
import sys

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
out = {}
for name, sql in {
        'quota': """SELECT id,source,title,url FROM leads WHERE route=''
            AND json_extract(intake,'$.decision')='scan_quota' ORDER BY id""",
        'no_model': """SELECT id,source,title,url FROM leads WHERE route<>''
            AND json_extract(qualification,'$.value') IS NULL ORDER BY id""",
}.items():
    out[name] = [dict(row) for row in con.execute(sql)]
open(sys.argv[2], 'w', encoding='utf-8').write(json.dumps(out, ensure_ascii=False, indent=1))
print(json.dumps({key: len(value) for key, value in out.items()}))
con.close()