from http.client import IncompleteRead
from socket import gaierror
from ssl import SSLCertVerificationError
from urllib.error import HTTPError, URLError

NETWORK_ERRORS = (OSError, IncompleteRead)
RETRYABLE_HTTP = {500, 502, 503, 504}


def network_reason(error):
    return error.reason if isinstance(error, URLError) else error


def network_message(error):
    reason = network_reason(error)
    if isinstance(reason, TimeoutError):
        return 'истекло время ожидания ответа'
    if isinstance(reason, gaierror):
        return 'не удалось найти сетевой адрес'
    if isinstance(reason, SSLCertVerificationError):
        return 'не удалось проверить сертификат'
    if isinstance(reason, (ConnectionResetError, IncompleteRead)):
        return 'соединение оборвалось'
    return 'не удалось подключиться'


def read_response(request, opener, max_bytes):
    for timeout in (8, 12):
        try:
            with opener(request, timeout=timeout) as response:
                return response.read(max_bytes + 1)
        except HTTPError as error:
            if timeout == 12 or error.code not in RETRYABLE_HTTP or (error.headers or {}).get('Retry-After'):
                raise
            error.close()
        except NETWORK_ERRORS as error:
            if timeout == 12 or isinstance(network_reason(error), SSLCertVerificationError):
                raise
