"""Text report for support: network status, versions and recent service log."""

from __future__ import annotations

import json
import platform
import subprocess
from collections.abc import Iterable, Mapping
from datetime import datetime

COMMAND_TIMEOUT_SECONDS = 10
COMMANDS = {
    "Dispositivi di rete": ["nmcli", "device", "status"],
    "Profili salvati": ["nmcli", "-f", "NAME,TYPE,DEVICE,AUTOCONNECT", "connection", "show"],
    "Rotte IP": ["ip", "route"],
    "Blocco radio": ["rfkill", "list"],
    "Log del portale": [
        "journalctl", "-u", "raspberry-wifi-portal.service", "-n", "400", "--no-pager",
    ],
    "Log di NetworkManager": [
        "journalctl", "-u", "NetworkManager.service", "-n", "200", "--no-pager",
    ],
}


def _run(command: list[str]) -> str:
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"Non disponibile: {error}"
    return (completed.stdout or completed.stderr or "").strip() or "Nessun dato"


def build_diagnostics(
    sections: Mapping[str, object], *, hidden_values: Iterable[str] = ()
) -> str:
    parts = [
        "VT Network Manager - diagnostica",
        f"Creata il: {datetime.now().astimezone():%d/%m/%Y %H:%M:%S %Z}",
        f"Sistema: {platform.platform()} - Python {platform.python_version()}",
    ]
    for title, value in sections.items():
        parts.append(f"\n=== {title} ===")
        parts.append(
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, indent=2, default=str)
        )
    for title, command in COMMANDS.items():
        parts.append(f"\n=== {title} ===\n{_run(command)}")
    text = "\n".join(parts) + "\n"
    for hidden in sorted(filter(None, hidden_values), key=len, reverse=True):
        text = text.replace(hidden, "***")
    return text
