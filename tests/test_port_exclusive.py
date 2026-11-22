"""Порт 8765 не делится между копиями: вторая копия обязана остановиться с сообщением.

На Windows `SO_REUSEADDR` (по умолчанию в http.server) позволял двум процессам слушать один
порт: вторая копия молча работала и писала в ту же базу. Тест закрепляет эксклюзивную
привязку и проверку порта до открытия базы.
"""
import socket
import unittest
from http.server import BaseHTTPRequestHandler

import main


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass


class PortTests(unittest.TestCase):
    def test_busy_port_is_reported(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(('127.0.0.1', 0))
            probe.listen(1)
            port = probe.getsockname()[1]
            self.assertIsNotNone(main.port_busy_error(port))

    def test_free_port_is_available(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        self.assertIsNone(main.port_busy_error(port))

    def test_second_server_on_the_same_port_fails(self):
        first = main.RadarHTTPServer(('127.0.0.1', 0), Quiet)
        try:
            with self.assertRaises(OSError):
                main.RadarHTTPServer(('127.0.0.1', first.server_port), Quiet)
        finally:
            first.server_close()


if __name__ == '__main__':
    unittest.main()
