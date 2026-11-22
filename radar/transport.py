from http.client import IncompleteRead
from socket import gaierror
from ssl import SSLCertVerificationError
from urllib.error import HTTPError, URLError
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

NETWORK_ERRORS = (OSError, IncompleteRead)
RETRYABLE_HTTP = {500, 502, 503, 504}


def retry_after(value):
    if not value:
        return None
    try:
        delay = int(value)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
            delay = int((stamp - datetime.now(timezone.utc)).total_seconds()) + 1
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0, min(604800, delay))


class ProviderError(Exception):
    def __init__(self, message, *, status=None, delay=None, transient=None):
        super().__init__(message)
        self.status = status
        self.delay = delay
        self.transient = status in (429, 500, 502, 503, 504) if transient is None else transient


class InvalidModelResponse(ProviderError):
    """A response was received but failed validation; distinct from an uncertain POST."""


class QuotaExceeded(ProviderError):
    """The daily paid-call limit refused this attempt.

    Not a failure of the work: the same job succeeds tomorrow (or after the next budget
    window), so the pipeline defers it instead of marking it ``failed`` (QA D2).
    """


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


def read_response(request, opener, max_bytes, timeouts=(8, 12)):
    """Read with one retry per timeout; a source may need a longer handshake budget."""
    for index, timeout in enumerate(timeouts):
        try:
            with opener(request, timeout=timeout) as response:
                return response.read(max_bytes + 1)
        except HTTPError as error:
            if index == len(timeouts) - 1 or error.code not in RETRYABLE_HTTP or (error.headers or {}).get('Retry-After'):
                raise
            error.close()
        except NETWORK_ERRORS as error:
            if index == len(timeouts) - 1 or isinstance(network_reason(error), SSLCertVerificationError):
                raise
