"""Composition of the acceptance run: paid calls by cohort, routes and dossier coverage."""
import json
import sqlite3
import sys

con = sqlite3.connect(f'file:{sys.argv[1]}?mode=ro', uri=True, timeout=5)
con.row_factory = sqlite3.Row
queries = {
    'qualify_calls_by_cohort': """SELECT l.source, COALESCE(json_extract(l.intake,'$.decision'),'') decision,
        COUNT(*) calls FROM model_calls m JOIN leads l ON l.id=m.lead_id
        WHERE m.stage='qualify' AND m.status='ok' GROUP BY 1,2 ORDER BY 1,2""",
    'deep_calls_by_cohort': """SELECT l.source, COALESCE(json_extract(l.intake,'$.decision'),'') decision,
        COUNT(*) calls FROM model_calls m JOIN leads l ON l.id=m.lead_id
        WHERE m.stage='deep' AND m.status='ok' GROUP BY 1,2 ORDER BY 1,2""",
    'routes_by_cohort': """SELECT source, COALESCE(json_extract(intake,'$.decision'),'') decision,
        route, COUNT(*) n FROM leads WHERE route<>'' GROUP BY 1,2,3 ORDER BY 1,2,3""",
    'pending': """SELECT stage,status,COUNT(*) n FROM processing_jobs GROUP BY 1,2 ORDER BY 1,2""",
    'no_signal_processed': """SELECT COUNT(DISTINCT m.lead_id) n FROM model_calls m JOIN leads l ON l.id=m.lead_id
        WHERE m.stage='qualify' AND m.status='ok' AND json_extract(l.intake,'$.decision')='no_signal'""",
}
out = {name: [dict(row) for row in con.execute(sql)] for name, sql in queries.items()}
print(json.dumps(out, ensure_ascii=False, indent=2))
con.close()