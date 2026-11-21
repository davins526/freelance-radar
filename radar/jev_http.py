"""HTTPS transport for paid Jev requests: no redirects, explicit failure phases."""
from http.client import HTTPException, HTTPSConnection, IncompleteRead, RemoteDisconnected
import re
from socket import gaierror
from ssl import SSLError, SSLCertVerificationError
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, build_opener

from .transport import ProviderError


class PhaseError(OSError):
    def __init__(self, phase, reason):
        self.phase = phase
        self.reason = reason


class JevConnection(HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        connect_socket = self._create_connection

        def dial(*args, **kwargs):
            try:
                return connect_socket(*args, **kwargs)
            except OSError as error:
                phase = 'proxy_connect' if self._tunnel_host else 'tcp_connect'
                raise PhaseError(phase, error) from error

        self._create_connection = dial

    def connect(self):
        try:
            super().connect()
        except PhaseError:
            raise
        except (OSError, HTTPException) as error:
            raise PhaseError('tls', error) from error

    def _tunnel(self):
        try:
            super()._tunnel()
        except (OSError, HTTPException) as error:
            raise PhaseError('proxy_tunnel', error) from error

    def send(self, data):
        try:
            super().send(data)
        except PhaseError:
            raise
        except OSError as error:
            raise PhaseError('send', error) from error

    def getresponse(self):
        try:
            return super().getresponse()
        except (OSError, HTTPException) as error:
            raise PhaseError('response_headers', error) from error


class _HTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(JevConnection, req, context=self._context)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_jev(request, *, timeout):
    return build_opener(_HTTPSHandler(), _NoRedirect()).open(request, timeout=timeout)


def request_id(headers):
    for key in ('X-Request-ID', 'Request-ID', 'X-Correlation-ID', 'Traceparent', 'CF-Ray'):
        value = (headers or {}).get(key, '')
        if re.fullmatch(r'[A-Za-z0-9._:-]{1,96}', value) and 'sk-pv-' not in value.lower():
            return value
    return None


def network_error(error, phase, response_status=None, trace_id=None):
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, PhaseError):
        phase, reason = reason.phase, reason.reason
    if isinstance(reason, gaierror):
        kind = 'dns'
    elif isinstance(reason, SSLCertVerificationError):
        kind = 'tls_certificate'
    elif isinstance(reason, TimeoutError):
        kind = {'response_headers':'read_timeout', 'response_body':'read_timeout', 'tls':'tls_timeout',
                'tcp_connect':'connect_timeout', 'proxy_connect':'proxy_connect_timeout',
                'proxy_tunnel':'proxy_timeout', 'send':'write_timeout'}.get(phase, 'timeout_unknown_phase')
    elif isinstance(reason, SSLError):
        kind = 'tls_error'
    elif isinstance(reason, (RemoteDisconnected, IncompleteRead)):
        kind = 'response_interrupted'
    elif isinstance(reason, ConnectionResetError):
        kind = 'connection_reset'
    elif isinstance(reason, ConnectionRefusedError):
        kind = 'connection_refused'
    else:
        kind = 'proxy_error' if phase.startswith('proxy_') else 'connection_error'
    # Only retry automatically if we know the paid request was not sent.
    transient = phase in ('tcp_connect', 'proxy_connect', 'tls') and kind in (
        'dns', 'connect_timeout', 'proxy_connect_timeout', 'tls_timeout', 'connection_refused', 'connection_reset', 'connection_error')
    http = f', HTTP {response_status}' if response_status is not None else ''
    trace = f', request_id={trace_id}' if trace_id else ''
    errno = getattr(reason, 'winerror', None) or getattr(reason, 'errno', None)
    code = f', errno={errno}' if type(errno) is int else ''
    return ProviderError(f'Jev: {kind} ({phase}, {type(reason).__name__}{code}{http}{trace})',
                         status=response_status, transient=transient)