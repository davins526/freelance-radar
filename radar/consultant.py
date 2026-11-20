"""Bound, read-only context projection. The model never gets executable tools or SQL."""
from datetime import datetime, timedelta, timezone
import re

from .dossier import stamp
from .settings import cloud_allowed


def context(store, question):
    query = question.casefold()
    ids = list(dict.fromkeys(int(s) for s in re.findall(r'(?:#|\bid\s*[:#]?)\s*(\d{1,15})', query)))[:8]
    config = 'РКБ / ЖКХ' if any(s in query for s in ('жкх', 'ркб', 'квитанц')) else 'all'
    status = 'no_response' if 'без ответа' in query else 'all'
    rows = ([store.get(i) for i in ids] if ids else store.list(config=config,status=status,live_only=True,
            route='feed', include_duplicates=False, sort='newest' if any(s in query for s in ('сегодня','недел','новые')) else 'score',limit=200))
    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if not ids and ('сегодня' in query or 'недел' in query):
        since = today if 'сегодня' in query else today-timedelta(days=6)
        rows = [row for row in rows if stamp(row['published_at']) and stamp(row['published_at']) >= since]
    rows = [row for row in rows if row and cloud_allowed(row)]
    if 'прибыл' in query:
        rows.sort(key=lambda r:(r.get('commercial',{}).get('profit_rub') or [float('-inf')])[0],reverse=True)
    if 'сроч' in query:
        rows.sort(key=lambda r:r.get('commercial',{}).get('urgency') or 0,reverse=True)
    if 'делегир' in query:
        rows = [row for row in rows if 'Delegation' in row.get('commercial',{}).get('opportunities',[])]
    leads = []
    for row in rows[:20]:
        item = {k:row[k] for k in ('id','title','source','url','score','task_type','status','salary_from','salary_to','currency','published_at','employer','route')}
        item.update(configs=row['config_names'],description=row['description'][:600],commercial=row.get('commercial'))
        if ids:
            item['dossier'] = row['dossier']
            org = store.organization(row['organization_id']) or {}
            item['organization'] = {k:org.get(k) for k in ('name','website','inn','verified_at','source_url')}
        leads.append(item)
    return leads, store.outcome_summary()