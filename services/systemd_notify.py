"""Minimal sd_notify client, so the service needs no extra dependency.

systemd sets NOTIFY_SOCKET for services that use Type=notify or a watchdog
(WatchdogSec with NotifyAccess). Outside systemd, or when the variable is not
set, every call is a harmless no-op.
"""

from __future__ import annotations

import os
import socket


def notify(message: str) -> bool:
    address = os.environ.get("NOTIFY_SOCKET", "")
    if not address:
        return False
    if address.startswith("@"):
        # Abstract namespace socket.
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode("utf-8"))
    except OSError:
        return False
    return True


def watchdog_enabled() -> bool:
    return bool(os.environ.get("WATCHDOG_USEC"))


def ready() -> bool:
    return notify("READY=1")


def ping_watchdog() -> bool:
    return notify("WATCHDOG=1")
