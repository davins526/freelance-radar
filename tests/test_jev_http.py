import io
import socket
import ssl
import unittest
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request

from radar import qualification
from radar.jev_http import network_error, open_jev, PhaseError
from radar.transport import ProviderError


class JevTransportTests(unittest.TestCase):
    def test_safe_error_categories_and_retry_boundary(self):
        cases = [
            ('tcp_connect', socket.gaierror(11001, 'private value'), 'dns', True),
            ('tcp_connect', TimeoutError(), 'connect_timeout', True),
            ('tls', ConnectionResetError(10054, 'private value'), 'connection_reset', True),
            ('tls', ssl.SSLCertVerificationError(), 'tls_certificate', False),
            ('proxy_tunnel', OSError('private value'), 'proxy_error', False),
            ('response_headers', TimeoutError(), 'read_timeout', False),
            ('response_headers', RemoteDisconnected(), 'response_interrupted', False),
            ('send', ConnectionResetError(), 'connection_reset', False),
        ]
        for phase, exception, category, transient in cases:
            with self.subTest(phase=phase, category=category):
                error = network_error(URLError(PhaseError(phase, exception)), 'open')
                self.assertIn(f'{category} ({phase}, {type(exception).__name__}', str(error))
                self.assertNotIn('private value', str(error))
                self.assertEqual(error.transient, transient)

    def test_redirect_not_followed(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                seen.append(self.path)
                self.send_response(302)
                self.send_header('Location', f'http://127.0.0.1:{self.server.server_port}/other')
                self.end_headers()

            def do_GET(self):
                seen.append(self.path)
                self.send_response(200)
                self.end_headers()

        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                request = Request(f'http://127.0.0.1:{server.server_port}/first', data=b'{}')
                request.add_unredirected_header('Authorization', 'Bearer sk-pv-test')
                with self.assertRaises(HTTPError) as caught:
                    open_jev(request, timeout=2)
                with caught.exception as response:
                    self.assertEqual(response.code, 302)
                self.assertEqual(seen, ['/first'])
            finally:
                server.shutdown()
                thread.join()

    def test_upstream_timeout_records_request_id_without_retry(self):
        def opener(*args, **kwargs):
            raise HTTPError(qualification.URL, 504, 'timeout', {'X-Request-ID': 'test-123'}, io.BytesIO(b'{}'))

        client = qualification.JevClient('sk-pv-test', opener=opener)
        with self.assertRaises(ProviderError) as caught:
            client.classify({'title': 'test', 'description': 'Synthetic task'})
        self.assertEqual(caught.exception.status, 504)
        self.assertFalse(caught.exception.transient)
        self.assertIn('upstream_timeout', str(caught.exception))
        self.assertIn('request_id=test-123', str(caught.exception))