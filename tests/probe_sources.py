"""Diagnostic-only live probe: latency, HTTP status and item count per public source."""
import json
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ENDPOINTS = {
    'openradar': ('https://openradar.fun/api/leads', {'q': '1С', 'type': 'gig', 'limit': 100}, {}),
    'freelancehunt': ('https://api.freelancehunt.com/v2/projects', {'page[number]': 1}, {'Accept-Language': 'ru'}),
}


def probe(name, url, params, headers, token='', timeout=30):
    request = Request(f'{url}?{urlencode(params)}', headers={
        'Accept': 'application/json', 'User-Agent': 'OneCLeadRadar/0.4', **headers})
    if token:
        request.add_unredirected_header('Authorization', f'Bearer {token}')
    started = time.monotonic()
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read(2_000_001)
            status, length = response.status, len(body)
    except HTTPError as error:
        error.close()
        return {'source': name, 'http_status': error.code, 'error': 'http_error',
                'elapsed_s': round(time.monotonic() - started, 2)}
    except (URLError, OSError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        return {'source': name, 'error': type(reason).__name__,
                'message': str(reason)[:200], 'elapsed_s': round(time.monotonic() - started, 2),
                'timeout_setting_s': timeout}
    elapsed = round(time.monotonic() - started, 2)
    try:
        data = json.loads(body)
    except ValueError:
        return {'source': name, 'http_status': status, 'bytes': length, 'error': 'invalid_json', 'elapsed_s': elapsed}
    if name == 'openradar':
        rows = data if isinstance(data, list) else []
        gigs = [row for row in rows if isinstance(row, dict) and row.get('type') == 'gig']
        shape = {'records': len(rows), 'gigs': len(gigs), 'closed': sum(bool(r.get('votes_closed')) for r in gigs)}
    else:
        rows = data.get('data') if isinstance(data, dict) else []
        rows = rows if isinstance(rows, list) else []
        open_rows = [r for r in rows if str(((r.get('attributes') or {}).get('status') or {}).get('id')) == '11']
        shape = {'records': len(rows), 'open': len(open_rows),
                 'next': bool((data.get('links') or {}).get('next')) if isinstance(data, dict) else False}
    return {'source': name, 'http_status': status, 'bytes': length, 'elapsed_s': elapsed, **shape}


def main():
    from main import ROOT, load_env
    load_env(ROOT / '.env')
    import os
    token = os.getenv('FREELANCEHUNT_API_TOKEN', '').strip()
    results = []
    for name, (url, params, headers) in ENDPOINTS.items():
        results.append(probe(name, url, params, headers, token if name == 'freelancehunt' else ''))
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()