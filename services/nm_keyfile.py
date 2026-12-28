"""Build and store NetworkManager keyfiles.

Passwords written here never appear on a command line, where any local user
could read them with 'ps'. The files are created with mode 600, as required by
NetworkManager, and are activated with 'nmcli connection load'.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

SYSTEM_CONNECTIONS_DIR = Path("/etc/NetworkManager/system-connections")

Sections = dict[str, dict[str, str]]


def escape_value(value: str) -> str:
    """Escape a string following the GLib key file rules."""
    if "\0" in value:
        raise ValueError("carattere non valido")
    escaped = (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    if escaped.startswith(" "):
        escaped = "\\s" + escaped[1:]
    if escaped.endswith(" "):
        escaped = escaped[:-1] + "\\s"
    return escaped


def _ssid_value(ssid: str) -> str:
    # The byte list form is valid for every SSID, including accents and ';'.
    return "".join(f"{byte};" for byte in ssid.encode("utf-8"))


def _render(sections: Sections) -> str:
    blocks = []
    for section, values in sections.items():
        lines = [f"[{section}]", *(f"{key}={value}" for key, value in values.items())]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def hotspot_keyfile(
    *, name: str, uuid: str, interface: str, ssid: str, password: str, address: str
) -> str:
    return _render(
        {
            "connection": {
                "id": escape_value(name),
                "uuid": uuid,
                "type": "wifi",
                "interface-name": escape_value(interface),
                "autoconnect": "false",
            },
            "wifi": {"mode": "ap", "band": "bg", "ssid": _ssid_value(ssid)},
            "wifi-security": {
                "key-mgmt": "wpa-psk",
                "psk": escape_value(password),
            },
            "ipv4": {"method": "shared", "address1": address},
            "ipv6": {"method": "ignore"},
        }
    )


def client_keyfile(
    *, name: str, uuid: str, interface: str, payload: dict[str, str]
) -> str:
    """Build a Wi-Fi client profile from an already validated form payload.

    Autoconnect stays off: it is enabled only once the profile has worked.
    """
    wifi = {"mode": "infrastructure", "ssid": _ssid_value(payload["ssid"])}
    if payload.get("hidden") == "on":
        wifi["hidden"] = "true"
    sections: Sections = {
        "connection": {
            "id": escape_value(name),
            "uuid": uuid,
            "type": "wifi",
            "interface-name": escape_value(interface),
            "autoconnect": "false",
        },
        "wifi": wifi,
    }
    security_mode = payload["security_mode"]
    if security_mode == "psk":
        sections["wifi-security"] = {
            "key-mgmt": "wpa-psk",
            "psk": escape_value(payload["password"]),
        }
    elif security_mode == "enterprise":
        sections["wifi-security"] = {"key-mgmt": "wpa-eap"}
        sections["802-1x"] = _enterprise_section(payload)
    sections["ipv4"] = {"method": "auto"}
    sections["ipv6"] = {"method": "auto"}
    return _render(sections)


def _enterprise_section(payload: dict[str, str]) -> dict[str, str]:
    eap_method = payload["enterprise_eap"].lower()
    values = {
        "eap": f"{eap_method};",
        "identity": payload["identity"],
        "anonymous-identity": payload.get("anonymous_identity", ""),
        "ca-cert": payload.get("ca_cert", ""),
        "domain-suffix-match": payload.get("domain_suffix_match", ""),
    }
    if eap_method == "tls":
        values["client-cert"] = payload["client_cert"]
        values["private-key"] = payload["private_key"]
        values["private-key-password"] = payload.get("private_key_password", "")
    else:
        values["password"] = payload["password"]
        values["phase2-auth"] = (payload.get("phase2_auth") or "mschapv2").lower()
    return {key: escape_value(value) for key, value in values.items() if value}


def write_keyfile(uuid: str, content: str, directory: Path | None = None) -> Path:
    """Atomically store a keyfile readable by root only."""
    target_dir = directory or SYSTEM_CONNECTIONS_DIR
    target = target_dir / f"vtnm-{uuid}.nmconnection"
    # mkstemp creates the file with mode 600; NetworkManager ignores dotfiles.
    descriptor, temporary = tempfile.mkstemp(prefix=".vtnm-", dir=target_dir)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target
