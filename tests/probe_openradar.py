"""Isolate which OpenRadar query shape hangs; diagnostic only, no data retained."""
import json
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE = 'https://openradar.fun/api/leads'
VARIANTS = [
    ('no_params', {}),
    ('type_gig', {'type': 'gig'}),
    ('latin_q', {'q': '1C', 'type': 'gig', 'limit': 10}),
    ('cyrillic_q_small', {'q': '1С', 'type': 'gig', 'limit': 10}),
    ('no_q_gig_limit', {'type': 'gig', 'limit': 100}),
    ('cyrillic_q_100', {'q': '1С', 'type': 'gig', 'limit': 100}),
]


def main():
    for name, params in VARIANTS:
        url = BASE + ('?' + urlencode(params) if params else '')
        started = time.monotonic()
        try:
            request = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'OneCLeadRadar/0.4'})
            with urlopen(request, timeout=15) as response:
                body = response.read(1_500_000)
                try:
                    data = json.loads(body)
                    count = len(data) if isinstance(data, list) else type(data).__name__
                except ValueError:
                    count = 'invalid_json'
                print(name, response.status, len(body), count, round(time.monotonic() - started, 2), flush=True)
        except HTTPError as error:
            error.close()
            print(name, 'http', error.code, round(time.monotonic() - started, 2), flush=True)
        except Exception as error:  # noqa: BLE001 - diagnostic only
            print(name, 'error', type(error).__name__, str(error)[:120], round(time.monotonic() - started, 2), flush=True)


if __name__ == '__main__':
    main()