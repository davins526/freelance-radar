"""Opt-in Telegram notices; never resend a delivery with an ambiguous outcome."""
from datetime import datetime, timezone
import json
import os
import re
from urllib.request import Request, urlopen

from .settings import number, selected
from .sources import public_link


def step(store, opener=None):
    token = os.getenv('RADAR_TELEGRAM_BOT_TOKEN', '').strip()
    chat = os.getenv('RADAR_TELEGRAM_CHAT_ID', '').strip()
    base = public_link(os.getenv('RADAR_CARD_BASE_URL', ''))
    allowed = selected('RADAR_NOTIFY_SOURCES')
    if not (re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token) and re.fullmatch(r'-?\d+', chat) and base and allowed):
        return False
    opener = opener or urlopen
    with store.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        con.execute("UPDATE notices SET state='unknown' WHERE state='sending' AND started_at<datetime('now','-5 minutes')")
        rows = con.execute('''SELECT l.* FROM leads l WHERE l.route='KEEP' AND l.pipeline_state='ready' AND l.demo=0
            AND l.first_seen>=datetime('now','-1 day') AND l.source IN ('''+','.join('?' for _ in allowed)+''')
            AND NOT EXISTS (SELECT 1 FROM notices n WHERE n.lead_id=l.id AND n.kind='lead')
            AND NOT EXISTS (SELECT 1 FROM lead_identity i WHERE i.lead_id=l.id AND i.master_id<>i.lead_id)
            ORDER BY l.id DESC LIMIT 25''',allowed).fetchall()
        lead = next((item for row in rows if (item := store.unpack(row)) and
                     item['commercial']['attractiveness'] is not None and
                     item['commercial']['attractiveness'] >= number('RADAR_NOTIFY_THRESHOLD',75,0,100) and
                     not item['commercial']['expired']), None)
        if not lead:
            return False
        con.execute("INSERT INTO notices(lead_id,kind,state) VALUES(?,'lead','sending')", (lead['id'],))
    c = lead['commercial']
    b = c['budget']
    budget = 'не указан' if b['min'] is None and b['max'] is None else f"{b['min'] if b['min'] is not None else '—'} – {b['max'] if b['max'] is not None else '—'} {b['currency']}"
    text = (f"{lead['title']} · {lead['source']}\nПривлекательность: {c['attractiveness']}/100 · Бюджет: {budget}\n"
            f"{lead['qualification'].get('reason','')}\nВозраст: {c['age_hours'] if c['age_hours'] is not None else 'неизвестен'} ч\n"
            f"{base.rstrip('/')}/?lead={lead['id']}")
    state = 'unknown'
    try:
        request = Request('https://api.telegram.org/bot'+token+'/sendMessage', method='POST',
                          data=json.dumps({'chat_id':chat,'text':text[:3500],'link_preview_options':{'is_disabled':True}},ensure_ascii=False).encode(),
                          headers={'Content-Type':'application/json'})
        with opener(request, timeout=15) as response:
            state = 'sent' if json.loads(response.read(12000)).get('ok') is True else 'failed'
    except (OSError, ValueError, AttributeError):
        pass
    with store.connect() as con:
        con.execute("UPDATE notices SET state=? WHERE lead_id=? AND kind='lead'", (state,lead['id']))
    return True