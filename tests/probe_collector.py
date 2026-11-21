"""Verify the real OpenRadar collector path (with retries and longer timeouts)."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radar import sources

started = time.monotonic()
rows = sources.read_json('openradar', 'https://openradar.fun/api/leads',
                         {'q': '1С', 'type': 'gig', 'limit': 100}, response_type=list,
                         timeouts=(12, 25))
gigs = [row for row in rows if isinstance(row, dict) and row.get('type') == 'gig']
print(json.dumps({'records': len(rows), 'gigs': len(gigs),
                  'elapsed_s': round(time.monotonic() - started, 1)}, ensure_ascii=False))