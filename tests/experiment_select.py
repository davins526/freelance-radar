"""Print candidate real publications with enough text for the prompt experiment."""
import json
import sqlite3
import sys

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
rows = con.execute("""SELECT id,source,title,length(description) n,route,
    COALESCE(json_extract(intake,'$.decision'),'') decision
    FROM leads WHERE length(description)>150 ORDER BY id""").fetchall()
open(sys.argv[2], 'w', encoding='utf-8').write(json.dumps([dict(row) for row in rows], ensure_ascii=False, indent=1))
print('rows', len(rows))
con.close()