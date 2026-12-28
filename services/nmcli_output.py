"""Pure helpers that turn nmcli text into Python values (no commands here)."""

from __future__ import annotations

import re


# NetworkManager device state codes (NMDeviceState).
_DEVICE_STATES = {
    10: "unmanaged",
    20: "unavailable",
    30: "disconnected",
    100: "connected",
    110: "deactivating",
    120: "failed",
}
_CONNECTION_TYPES = {
    "802-11-wireless": "wifi",
    "wireless": "wifi",
    "802-3-ethernet": "ethernet",
    "wired": "ethernet",
}


def split_terse(line: str) -> list[str]:
    """Split a tabular terse line on ':' honouring nmcli backslash escapes."""
    fields: list[str] = []
    current: list[str] = []
    characters = iter(line)
    for character in characters:
        if character == "\\":
            current.append(next(characters, "\\"))
        elif character == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(character)
    fields.append("".join(current))
    return fields


def parse_device_state(value: str) -> str:
    """Normalize a state such as '70 (connecting (getting IP configuration))'."""
    text = value.strip().lower()
    match = re.match(r"\d+", text)
    if match:
        code = int(match.group())
        if 40 <= code <= 90:
            return "connecting"
        return _DEVICE_STATES.get(code, "unknown")
    for state in ("connected", "connecting", "disconnected", "deactivating"):
        if text.startswith(state):
            return state
    if text == "connection failed":
        return "failed"
    return text or "unknown"


def parse_properties(text: str) -> list[tuple[str, str]]:
    """Parse 'KEY:value' lines, dropping list indexes such as 'IP4.DNS[1]'."""
    properties: list[tuple[str, str]] = []
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            properties.append((re.sub(r"\[\d+\]$", "", key.strip()), value))
    return properties


def parse_devices(text: str) -> list[dict[str, object]]:
    """Parse 'nmcli -t -f GENERAL...,IP4... device show' for every device."""
    devices: list[dict[str, object]] = []
    for key, raw_value in parse_properties(text):
        value = raw_value.strip()
        if key == "GENERAL.DEVICE":
            devices.append(
                {
                    "name": value,
                    "type": "",
                    "state": "unknown",
                    "connection": None,
                    "mac_address": None,
                    "ipv4_addresses": [],
                    "gateway": None,
                    "dns": [],
                }
            )
            continue
        if not devices:
            continue
        device = devices[-1]
        if key == "GENERAL.TYPE":
            device["type"] = value
        elif key == "GENERAL.STATE":
            device["state"] = parse_device_state(value)
        elif key == "GENERAL.CONNECTION":
            device["connection"] = value if value and value != "--" else None
        elif key == "GENERAL.HWADDR":
            device["mac_address"] = normalize_mac_address(value)
        elif key == "IP4.GATEWAY":
            device["gateway"] = value if value and value != "--" else None
        elif key == "IP4.ADDRESS" and value:
            device["ipv4_addresses"].append(value)  # type: ignore[attr-defined]
        elif key == "IP4.DNS" and value:
            device["dns"].append(value)  # type: ignore[attr-defined]
    return devices


def normalize_connection_type(value: str) -> str:
    normalized = value.strip().lower()
    return _CONNECTION_TYPES.get(normalized, normalized)


def normalize_mac_address(value: str | None) -> str | None:
    normalized = (value or "").replace("\\:", ":").strip().upper()
    if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", normalized):
        return None
    return normalized
