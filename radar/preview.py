"""Isolated browser preview: synthetic data, one read-only account, no workers or .env."""
import argparse
import base64
from contextlib import closing, contextmanager
import getpass
import hmac
from http.server import ThreadingHTTPServer
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from . import demo
from .core import normalize_vacancy
from .storage import Store


_READ = re.compile(r'/(?:index\.html|static/(?:app\.js|styles\.css|radar(?:-mark)?\.svg|fonts/Bounded-Black\.ttf)|'
                   r'api/(?:health|stats|v1/runtime|(?:v1/)?leads(?:/\d+)?))?\Z')


class ReadOnlyStore(Store):
    read_only = True

    def __init__(self, path):
        self.path = path.resolve(strict=True)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=5)) as con:
            con.row_factory = sqlite3.Row
            con.execute('PRAGMA query_only=ON')
            yield con


def preview_handler(base, password):
    expected = b'tester:' + password.encode('ascii')

    class PreviewHandler(base):
        def log_message(self, *_):
            pass

        def end_headers(self):
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            super().end_headers()

        def headers_base(self, status, mime, **kwargs):
            if status == 401:
                self.send_response(401)
                self.send_header('WWW-Authenticate', 'Basic realm="Radar test", charset="UTF-8"')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Type', mime)
                self.end_headers()
                return
            super().headers_base(status, mime, **kwargs)

        def _authorized(self):
            auth = self.headers.get('Authorization', '')
            scheme, _, encoded = auth.partition(' ')
            decoded = b''
            if scheme.lower() == 'basic' and 0 < len(encoded) <= 256:
                try:
                    decoded = base64.b64decode(encoded, validate=True)
                except (ValueError, TypeError):
                    pass
            if hmac.compare_digest(decoded, expected):
                return True
            self.respond({'error': 'Требуется вход'}, 401)
            return False

        def do_GET(self):
            if not self._authorized():
                return
            try:
                path = urlsplit(self.path).path
            except ValueError:
                return self.respond({'error': 'Некорректный путь'}, 400)
            if not _READ.fullmatch(path):
                return self.respond({'error': 'Недоступно тестовой учётной записи'}, 403)
            if path == '/api/v1/runtime':
                return self.respond({'mvp': True, 'async_search': False, 'read_only': True})
            super().do_GET()

        def _deny(self):
            if self._authorized():
                self.respond({'error': 'Тестовая учётная запись: только просмотр'}, 403)

        do_POST = do_PATCH = do_PUT = do_DELETE = _deny

    return PreviewHandler


def fixtures(store):
    demo.seed(store)
    for kind, title, description in (
        ('development', 'Демо: доработка отчёта 1С ЖКХ', 'Добавить сверку сумм в отчёт начислений.'),
        ('consultation', 'Демо: консультация по 1С ЖКХ', 'Объяснить порядок сверки начислений без доработки.'),
    ):
        lead_id = store.save(normalize_vacancy({'id': 'preview-' + kind, 'name': title,
                             'description': description}, demo=True, source='demo'))
        with store.connect() as con:
            con.execute('UPDATE leads SET task_type=? WHERE id=?', (kind, lead_id))


def main():
    from main import build_handler

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=18766)
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error('Запустите preview в локальной консоли для скрытого ввода пароля')
    password = getpass.getpass('Новый пароль tester (16–96 печатных ASCII-символов): ')
    if not re.fullmatch(r'[!-~]{16,96}', password):
        parser.error('Пароль не соответствует требованиям')
    with TemporaryDirectory(prefix='radar-preview-') as tmp:
        path = Path(tmp) / 'preview.sqlite3'
        fixtures(Store(path))
        store = ReadOnlyStore(path)
        with ThreadingHTTPServer(('127.0.0.1', args.port), preview_handler(build_handler(store), password)) as server:
            print(f'Radar preview: http://127.0.0.1:{server.server_port} (tester, только просмотр)', flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()