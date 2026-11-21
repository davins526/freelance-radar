"""One-off TLS/HTTP diagnosis for a host that connects but does not answer."""
import socket
import ssl
import sys
import time
from urllib.request import Request, urlopen

HOST = sys.argv[1] if len(sys.argv) > 1 else 'openradar.fun'


def main():
    context = ssl.create_default_context()
    started = time.monotonic()
    try:
        with socket.create_connection((HOST, 443), timeout=10) as raw:
            with context.wrap_socket(raw, server_hostname=HOST) as tls:
                print('tls_ok', tls.version(), round(time.monotonic() - started, 2))
    except Exception as error:  # noqa: BLE001 - diagnostic only
        print('tls_error', type(error).__name__, str(error)[:200], round(time.monotonic() - started, 2))
        return
    for url in (f'https://{HOST}/', f'https://{HOST}/docs'):
        started = time.monotonic()
        try:
            request = Request(url, headers={'User-Agent': 'OneCLeadRadar/0.4', 'Accept': '*/*'})
            with urlopen(request, timeout=12) as response:
                body = response.read(4096)
                print(url, response.status, len(body), round(time.monotonic() - started, 2))
        except Exception as error:  # noqa: BLE001 - diagnostic only
            print(url, 'error', type(error).__name__, str(error)[:200], round(time.monotonic() - started, 2))


if __name__ == '__main__':
    main()