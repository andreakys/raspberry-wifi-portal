from __future__ import annotations

import os
import socket
import tempfile
import unittest
from unittest.mock import patch

from services import systemd_notify


class SystemdNotifyTests(unittest.TestCase):
    def test_without_notify_socket_nothing_is_sent(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(systemd_notify.ping_watchdog())
            self.assertFalse(systemd_notify.watchdog_enabled())

    def test_watchdog_ping_reaches_the_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "notify.sock")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
                receiver.bind(path)
                receiver.settimeout(1)
                with patch.dict(os.environ, {"NOTIFY_SOCKET": path, "WATCHDOG_USEC": "300000000"}):
                    self.assertTrue(systemd_notify.ping_watchdog())
                    self.assertTrue(systemd_notify.watchdog_enabled())
                self.assertEqual(receiver.recv(64), b"WATCHDOG=1")

    def test_unreachable_socket_is_not_an_error(self) -> None:
        with patch.dict(os.environ, {"NOTIFY_SOCKET": "/nonexistent/notify.sock"}):
            self.assertFalse(systemd_notify.ready())


if __name__ == "__main__":
    unittest.main()
