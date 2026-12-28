from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config import PortalConfig
from services import nm_keyfile
from services.nmcli_output import (
    normalize_connection_type,
    parse_device_state,
    parse_devices,
    parse_properties,
    split_terse,
)

logger = logging.getLogger(__name__)


class NetworkManagerError(RuntimeError):
    """Raised when a NetworkManager command fails."""

    def __init__(self, message: str, *, stderr: str = "", stdout: str = "") -> None:
        super().__init__(message)
        self.stderr = stderr
        self.stdout = stdout

    @property
    def detail(self) -> str:
        """The most useful text to show to the user."""
        return self.stderr or self.stdout or str(self)


@dataclass
class ConfigureResult:
    success: bool
    message: str
    connection_name: str | None = None
    connectivity: str | None = None
    interface: str | None = None


# "connected (site only)" is common for a few seconds after every activation.
CONNECTED_CONNECTIVITY_STATES = {"connected", "connected (site only)"}
ACTIVE_DEVICE_STATES = {"connected", "connecting"}
MANAGED_CONNECTION_PREFIX = "setup-"
TEMPORARY_CONNECTION_SUFFIX = "-prova"
DEFAULT_NMCLI_TIMEOUT_SECONDS = 20
SECRET_SETTING_NAMES = {
    "wifi-sec.psk",
    "802-11-wireless-security.psk",
    "802-1x.password",
    "802-1x.private-key-password",
}
REDACTED_VALUE = "***"
DEVICE_FIELDS = (
    "GENERAL.DEVICE,GENERAL.TYPE,GENERAL.HWADDR,GENERAL.STATE,GENERAL.CONNECTION,"
    "IP4.ADDRESS,IP4.GATEWAY,IP4.DNS"
)
IPV4_SETTINGS = (
    "ipv4.method",
    "ipv4.addresses",
    "ipv4.gateway",
    "ipv4.dns",
    "connection.autoconnect",
)


def _secret_values(args: tuple[str, ...]) -> list[str]:
    """Return the values that follow a secret setting name in an nmcli call."""
    secrets: list[str] = []
    for index, arg in enumerate(args[:-1]):
        if arg in SECRET_SETTING_NAMES and args[index + 1]:
            secrets.append(args[index + 1])
    return secrets


def _redact(text: str, secrets: list[str]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, REDACTED_VALUE)
    return text


def _nmcli_environment() -> dict[str, str]:
    """English output and UTF-8 SSIDs, whatever the language of the device."""
    environment = {key: value for key, value in os.environ.items() if key != "LANGUAGE"}
    environment["LC_ALL"] = "C.UTF-8"
    return environment


def _activation_error_message(detail: str) -> str:
    """Explain the most common activation failures in plain Italian."""
    text = detail.lower()
    if "secrets were required" in text or "no secrets" in text:
        explanation = "La rete ha rifiutato le credenziali: controlla la password."
    elif "network could not be found" in text or "ssid not found" in text:
        explanation = "Rete non trovata: controlla il nome (SSID) e la distanza dall'access point."
    elif "ip configuration could not be reserved" in text or "ip-config-unavailable" in text:
        explanation = "Collegamento Wi-Fi riuscito, ma la rete non ha assegnato un indirizzo IP (DHCP)."
    elif "802.1x supplicant" in text:
        explanation = "Autenticazione Wi-Fi non riuscita: controlla password, identita' e metodo di sicurezza."
    elif "nessuna risposta" in text:
        explanation = "La rete non ha completato il collegamento entro il tempo massimo."
    else:
        return detail
    return f"{explanation} Dettaglio: {detail}"


def _command_summary(args: tuple[str, ...]) -> str:
    """Describe an nmcli call without its values, which may contain secrets."""
    words = [arg for arg in args if not arg.startswith("-")][:2]
    return " ".join(["nmcli", *words])


class NetworkManagerService:
    def __init__(self, config: PortalConfig) -> None:
        self.config = config
        self.keyfile_directory = nm_keyfile.SYSTEM_CONNECTIONS_DIR
        self._hotspot_profile_installed = False

    def _default_nmcli_timeout(self) -> int:
        return int(
            getattr(
                self.config,
                "nmcli_timeout_seconds",
                DEFAULT_NMCLI_TIMEOUT_SECONDS,
            )
        )

    def _run_nmcli(self, *args: str, check: bool = True, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        """Run nmcli with a bounded duration.

        Every failure, including a timeout or a missing nmcli binary, is
        raised as NetworkManagerError so callers and background threads only
        have one exception type to handle. Secret values never appear in the
        error message, stderr or stdout carried by the exception.
        """
        effective_timeout = timeout if timeout is not None else self._default_nmcli_timeout()
        summary = _command_summary(args)
        secrets = _secret_values(args)
        try:
            completed = subprocess.run(
                ["nmcli", *args],
                check=False,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                env=_nmcli_environment(),
                timeout=effective_timeout,
            )
        except subprocess.TimeoutExpired as error:
            raise NetworkManagerError(
                f"{summary}: nessuna risposta da NetworkManager entro {effective_timeout} secondi.",
            ) from None  # The original exception carries the whole command line.
        except OSError as error:
            raise NetworkManagerError(f"{summary}: impossibile eseguire nmcli ({error}).") from error

        if secrets:
            completed = subprocess.CompletedProcess(
                completed.args,
                completed.returncode,
                stdout=_redact(completed.stdout or "", secrets),
                stderr=_redact(completed.stderr or "", secrets),
            )

        if check and completed.returncode != 0:
            raise NetworkManagerError(
                f"{summary}: comando non riuscito.",
                stderr=(completed.stderr or "").strip(),
                stdout=(completed.stdout or "").strip(),
            )

        return completed

    def ensure_wifi_enabled(self) -> None:
        self._run_nmcli("radio", "wifi", "on")

    def connectivity(self) -> str:
        result = self._run_nmcli("-t", "-g", "STATE", "general", "status")
        status = result.stdout.strip().lower()
        return status or "unknown"

    def internet_available(self) -> bool:
        try:
            result = self._run_nmcli(
                "-t",
                "networking",
                "connectivity",
                "check",
                check=False,
                timeout=10,
            )
        except NetworkManagerError:
            return False
        return result.returncode == 0 and result.stdout.strip().lower() == "full"

    def wifi_enabled(self) -> bool:
        result = self._run_nmcli("-t", "radio", "wifi", check=False)
        return result.returncode == 0 and result.stdout.strip().lower() in {
            "enabled",
            "on",
            "yes",
        }

    def tcp_status_snapshot(self) -> dict[str, Any]:
        interfaces = self.list_ip_interfaces()
        hotspot_active = any(
            item.get("name") == self.config.hotspot_interface
            and item.get("connection") == self.config.hotspot_connection_name
            and item.get("state") == "connected"
            for item in interfaces
        )
        return {
            "internet_available": self.internet_available(),
            "wifi_enabled": self.wifi_enabled(),
            "hotspot_active": hotspot_active,
            "hotspot_interface": self.config.hotspot_interface,
            "hotspot_ssid": self.config.hotspot_ssid,
            "portal_address": self.config.hotspot_address.split("/", 1)[0],
            "interfaces": interfaces,
        }

    def hotspot_active(self) -> bool:
        result = self._run_nmcli("-t", "-f", "NAME", "connection", "show", "--active")
        return any(
            split_terse(line)[0] == self.config.hotspot_connection_name
            for line in result.stdout.splitlines()
        )

    def preferred_client_wifi_interface(
        self, available_names: set[str] | None = None
    ) -> str:
        names = (
            available_names
            if available_names is not None
            else self._wifi_device_names()
        )
        if {"wlan0", "wlan1"}.issubset(names):
            return "wlan1"
        if self.config.client_wifi_interface in names:
            return self.config.client_wifi_interface
        if "wlan1" in names:
            return "wlan1"
        if "wlan0" in names:
            return "wlan0"
        if names:
            return min(names)
        return self.config.client_wifi_interface

    @staticmethod
    def client_wifi_interface_is_selectable(
        interface: str, available_names: set[str]
    ) -> bool:
        if {"wlan0", "wlan1"}.issubset(available_names):
            return interface == "wlan1"
        return interface in available_names

    def active_connection_name_for_device(self, interface: str) -> str | None:
        result = self._run_nmcli("-t", "-f", "DEVICE,STATE,CONNECTION", "device", "status")
        for line in result.stdout.splitlines():
            parts = split_terse(line)
            if len(parts) != 3:
                continue
            device, state, connection = parts
            if device == interface and parse_device_state(state) in ACTIVE_DEVICE_STATES:
                return connection or None
        return None

    def _active_client(
        self, wifi_interfaces: list[dict[str, Any]], client_interface: str
    ) -> dict[str, Any] | None:
        """Return the client radio when it is using, or joining, a network."""
        for item in wifi_interfaces:
            if (
                item["name"] == client_interface
                and item["state"] in ACTIVE_DEVICE_STATES
                and item["connection"]
                and item["connection"] != self.config.hotspot_connection_name
            ):
                return item
        return None

    def current_status(self) -> dict[str, Any]:
        interfaces = self.list_ip_interfaces()
        wifi_interfaces = self._wifi_interfaces(interfaces)
        wifi_interface_names = {item["name"] for item in wifi_interfaces}
        client_wifi_interface = self.preferred_client_wifi_interface(
            wifi_interface_names
        )
        dual_wifi_policy = {"wlan0", "wlan1"}.issubset(wifi_interface_names)
        for interface in wifi_interfaces:
            interface["client_preferred"] = interface["name"] == client_wifi_interface
            interface["client_selectable"] = self.client_wifi_interface_is_selectable(
                interface["name"], wifi_interface_names
            )
        client_interface_status = next(
            (item for item in wifi_interfaces if item["name"] == client_wifi_interface),
            {},
        )
        active_client = self._active_client(wifi_interfaces, client_wifi_interface) or {}
        active_client_interface = active_client.get("name")
        client_state = client_interface_status.get("state", "unknown")
        connections = self._list_connections()
        managed_connections = self._managed_connections(connections)
        return {
            "wifi_interface": self.config.wifi_interface,
            "hotspot_interface": self.config.hotspot_interface,
            "client_wifi_interface": client_wifi_interface,
            "client_wifi_interface_label": self.interface_display_name(
                client_wifi_interface
            ),
            "client_wifi_interface_state": client_state,
            "dual_wifi_client_policy": dual_wifi_policy,
            "wifi_interfaces": wifi_interfaces,
            "wifi_interface_names": [item["name"] for item in wifi_interfaces],
            "wifi_interface_labels": [item["display_name"] for item in wifi_interfaces],
            "wifi_interface_count": len(wifi_interfaces),
            "has_separate_wifi_interfaces": (
                self.config.hotspot_interface != client_wifi_interface
            ),
            "board_temperature": self.board_temperature(),
            "connectivity": self.connectivity(),
            "device_state": client_state,
            "active_connection": (
                client_interface_status.get("connection")
                if client_state in ACTIVE_DEVICE_STATES
                else None
            ),
            "active_client_connection": active_client.get("connection"),
            "active_client_interface": active_client_interface,
            "active_client_interface_label": (
                self.interface_display_name(active_client_interface) if active_client_interface else None
            ),
            "hotspot_interface_label": self.interface_display_name(self.config.hotspot_interface),
            "wifi_client_configured": any(
                item["type"] == "wifi"
                and item["name"] != self.config.hotspot_connection_name
                for item in connections
            ),
            "managed_wifi_client_configured": any(
                item["type"] == "wifi" for item in managed_connections
            ),
            "hotspot_active": self._hotspot_active_in(interfaces),
            "hotspot_ssid": self.config.hotspot_ssid,
            "portal_address": self.config.hotspot_address.split("/", 1)[0],
            "lan_connected": self._lan_connected(interfaces),
            "lan_interfaces": self._lan_interfaces(interfaces),
            "interfaces": interfaces,
            "managed_connections": managed_connections,
        }

    def _hotspot_active_in(self, interfaces: list[dict[str, Any]]) -> bool:
        return any(
            item["connection"] == self.config.hotspot_connection_name
            and item["state"] in ACTIVE_DEVICE_STATES
            for item in interfaces
        )

    def apply_client_interface_policy(self) -> list[str]:
        wifi_device_names = self._wifi_device_names()
        if not wifi_device_names:
            return []

        preferred_interface = self.preferred_client_wifi_interface(
            wifi_device_names
        )
        migrated_connections: list[str] = []
        for connection in self.list_managed_connections():
            if connection.get("type") != "wifi":
                continue

            connection_name = str(connection["name"])
            current_interface = self._connection_interface_name(connection_name)
            if current_interface != preferred_interface:
                self._run_nmcli(
                    "connection",
                    "modify",
                    connection_name,
                    "connection.interface-name",
                    preferred_interface,
                )
                migrated_connections.append(connection_name)

            active_device = str(connection.get("device", ""))
            if active_device and active_device != preferred_interface:
                self._run_nmcli(
                    "connection", "down", connection_name, check=False
                )
                self._run_nmcli(
                    "connection",
                    "up",
                    connection_name,
                    "ifname",
                    preferred_interface,
                    check=False,
                    timeout=self.config.connection_wait_seconds,
                )

        return migrated_connections

    def reconnect_managed_wifi(
        self,
        interface: str,
        preferred_connection: str | None = None,
    ) -> str | None:
        candidates = [
            item
            for item in self.list_managed_connections()
            if item.get("type") == "wifi"
        ]
        visible_signals: dict[str, int] = {}
        try:
            for network in self.list_networks(interface):
                ssid = str(network.get("ssid", ""))
                signal = self._network_signal_value(network)
                if ssid:
                    visible_signals[ssid] = max(
                        visible_signals.get(ssid, 0),
                        signal,
                    )
        except NetworkManagerError:
            pass

        for candidate in candidates:
            candidate["ssid"] = self._connection_wifi_ssid(
                str(candidate["name"])
            )

        visible_candidates = [
            item
            for item in candidates
            if str(item.get("ssid", "")) in visible_signals
        ]
        if visible_candidates:
            candidates = visible_candidates
        candidates.sort(
            key=lambda item: (
                str(item.get("name", "")) != (preferred_connection or ""),
                -visible_signals.get(str(item.get("ssid", "")), 0),
                str(item.get("name", "")).lower(),
            )
        )

        candidates = candidates[:2]
        attempt_timeout = max(
            10,
            self.config.connection_wait_seconds // max(1, len(candidates)),
        )
        for connection in candidates:
            connection_name = str(connection["name"])
            try:
                # Modify only when needed: every change is written to the SD card.
                if self._connection_interface_name(connection_name) != interface:
                    self._run_nmcli(
                        "connection",
                        "modify",
                        connection_name,
                        "connection.interface-name",
                        interface,
                        check=False,
                    )
                result = self._run_nmcli(
                    "connection",
                    "up",
                    connection_name,
                    "ifname",
                    interface,
                    check=False,
                    timeout=attempt_timeout,
                )
            except NetworkManagerError:
                continue
            if result.returncode == 0:
                return connection_name

        return None

    def _connection_interface_name(self, connection_name: str) -> str:
        result = self._run_nmcli(
            "-g",
            "connection.interface-name",
            "connection",
            "show",
            connection_name,
            check=False,
        )
        if result.returncode != 0:
            return ""
        return result.stdout.strip()

    def _list_connections(self) -> list[dict[str, Any]]:
        result = self._run_nmcli(
            "-t",
            "-f",
            "NAME,UUID,TYPE,DEVICE,AUTOCONNECT",
            "connection",
            "show",
            check=False,
        )
        connections: list[dict[str, Any]] = []
        for line in result.stdout.splitlines():
            parts = split_terse(line)
            if len(parts) != 5:
                continue
            name, connection_uuid, connection_type, device, autoconnect = parts
            connections.append(
                {
                    "name": name,
                    "uuid": connection_uuid,
                    "type": normalize_connection_type(connection_type),
                    "device": "" if device == "--" else device,
                    "autoconnect": autoconnect,
                }
            )
        return connections

    def list_managed_connections(self) -> list[dict[str, Any]]:
        return self._managed_connections(self._list_connections())

    def _managed_connections(
        self, connections: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Keep only the Wi-Fi and LAN profiles created by the portal."""
        return sorted(
            (
                {**item, "deletable": True}
                for item in connections
                if item["type"] in {"wifi", "ethernet"}
                and item["name"].startswith(MANAGED_CONNECTION_PREFIX)
                and item["name"] != self.config.hotspot_connection_name
            ),
            key=lambda item: (item["type"], item["name"].lower()),
        )

    def remove_unfinished_trials(self) -> list[str]:
        """Delete trial profiles left behind by a power cut during a test.

        A trial never has autoconnect enabled, so a real network whose name
        ends with the same suffix is not touched.
        """
        removed = []
        for connection in self.list_managed_connections():
            if (
                connection["type"] == "wifi"
                and TEMPORARY_CONNECTION_SUFFIX in connection["name"]
                and connection["autoconnect"] == "no"
                and not connection["device"]
            ):
                self._delete_connection_quietly(connection["name"])
                removed.append(connection["name"])
        return removed

    def delete_managed_connection(self, connection_name: str) -> None:
        normalized_name = connection_name.strip()
        managed_connections = {item["name"] for item in self.list_managed_connections()}
        if normalized_name not in managed_connections:
            raise NetworkManagerError("La connessione selezionata non e' un profilo creato dal portale.")
        if normalized_name == self.config.hotspot_connection_name:
            raise NetworkManagerError("La connessione hotspot temporanea non puo' essere eliminata.")

        self._run_nmcli("connection", "delete", normalized_name)

    def board_temperature(self) -> dict[str, Any]:
        celsius = self._read_board_temperature_celsius()
        if celsius is None:
            level = "unknown"
            status = "Non disponibile"
            guidance = "Sensore temperatura non disponibile."
        elif celsius < 60:
            level = "normal"
            status = "Normale"
            guidance = "Temperatura regolare."
        elif celsius < 70:
            level = "watch"
            status = "Sotto osservazione"
            guidance = "Controlla che le prese d'aria del display siano libere."
        elif celsius < 80:
            level = "high"
            status = "Alta"
            guidance = "Migliora ventilazione e raffreddamento del vano elettronica."
        else:
            level = "critical"
            status = "Critica"
            guidance = "Possibile limitazione termica: verifica subito ventole e flusso d'aria."
        return {
            "celsius": celsius,
            "display": f"{celsius:.1f} C" if celsius is not None else "n/d",
            "level": level,
            "status": status,
            "guidance": guidance,
        }

    @staticmethod
    def interface_display_name(interface: str) -> str:
        if interface == "wlan0":
            return "wlan0 - Wi-Fi integrata"
        if interface == "wlan1":
            return "wlan1 - dongle USB Wi-Fi"
        return f"{interface} - interfaccia Wi-Fi"

    def reboot_system(self) -> None:
        if not shutil.which("systemctl"):
            raise NetworkManagerError("Riavvio non riuscito: comando systemctl non trovato.")
        try:
            subprocess.Popen(["systemctl", "reboot"])
        except OSError as error:
            raise NetworkManagerError(f"Riavvio non riuscito: {error}") from error

    def list_ip_interfaces(self) -> list[dict[str, Any]]:
        """Describe LAN and Wi-Fi interfaces with one nmcli call for all devices."""
        result = self._run_nmcli("-t", "-f", DEVICE_FIELDS, "device", "show")
        interfaces: list[dict[str, Any]] = []
        for device in parse_devices(result.stdout):
            name = str(device["name"])
            is_wifi = device["type"] == "wifi"
            if not is_wifi and device["type"] != "ethernet":
                continue

            connection_name = device["connection"]
            is_hotspot = (
                name == self.config.hotspot_interface
                and connection_name == self.config.hotspot_connection_name
            )
            ipv4_method, ssid = (
                self._connection_details(str(connection_name))
                if connection_name
                else (None, None)
            )
            interfaces.append(
                {
                    **device,
                    "display_name": self.interface_display_name(name) if is_wifi else name,
                    "ssid": self.config.hotspot_ssid if is_hotspot else ssid if is_wifi else None,
                    "ipv4_method": ipv4_method,
                    "configurable": not is_hotspot,
                    "protected_reason": "hotspot-attivo" if is_hotspot else None,
                }
            )
        return sorted(interfaces, key=lambda item: str(item["name"]))

    def _lan_connected(self, interfaces: list[dict[str, Any]]) -> bool:
        return any(
            item.get("type") == "ethernet"
            and item.get("state") == "connected"
            and bool(item.get("ipv4_addresses"))
            for item in interfaces
        )

    def _lan_interfaces(self, interfaces: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [item for item in interfaces if item.get("type") == "ethernet"]

    def _wifi_interfaces(self, interfaces: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [item for item in interfaces if item.get("type") == "wifi"]

    def _read_board_temperature_celsius(self) -> float | None:
        thermal_path = Path("/sys/class/thermal/thermal_zone0/temp")
        try:
            raw_value = thermal_path.read_text(encoding="utf-8").strip()
            return int(raw_value) / 1000
        except (OSError, ValueError):
            return None

    def configure_interface_ipv4(self, payload: dict[str, str]) -> str:
        interface = payload.get("interface", "").strip()
        mode = payload.get("ip_mode", "").strip().lower()
        address = payload.get("ip_address", "").strip()
        gateway = payload.get("gateway", "").strip()
        dns = payload.get("dns", "").strip()

        validation_error = self.validate_interface_ipv4_configuration(payload)
        if validation_error:
            raise NetworkManagerError(validation_error)

        connection_name, created = self._connection_for_interface(interface)
        previous = None if created else self._ipv4_settings(connection_name)
        if mode == "dhcp":
            settings = {
                "ipv4.method": "auto",
                "ipv4.addresses": "",
                "ipv4.gateway": "",
                "ipv4.dns": "",
            }
        else:
            settings = {
                "ipv4.method": "manual",
                "ipv4.addresses": address,
                "ipv4.gateway": gateway,
                "ipv4.dns": self._normalize_dns(dns),
            }
        settings["connection.autoconnect"] = "yes"

        try:
            self._apply_connection_settings(connection_name, interface, settings)
        except NetworkManagerError as error:
            if previous is None:
                self._delete_connection_quietly(connection_name)
                outcome = "Nessuna modifica e' stata salvata."
            else:
                try:
                    self._apply_connection_settings(connection_name, interface, previous)
                    outcome = "E' stata ripristinata la configurazione precedente."
                except NetworkManagerError:
                    logger.exception("Ripristino IPv4 di %s non riuscito", connection_name)
                    outcome = (
                        "I valori precedenti sono stati ripristinati, ma il collegamento "
                        "non e' ancora attivo: controlla il cavo o la rete."
                    )
            raise NetworkManagerError(
                f"Configurazione IP non riuscita. {outcome} {_activation_error_message(error.detail)}"
            ) from error
        return connection_name

    def _ipv4_settings(self, connection_name: str) -> dict[str, str]:
        result = self._run_nmcli(
            "-t", "--escape", "no", "-f", ",".join(IPV4_SETTINGS),
            "connection", "show", connection_name,
        )
        settings = dict.fromkeys(IPV4_SETTINGS, "")
        for key, value in parse_properties(result.stdout):
            if key in settings and value.strip() != "--":
                settings[key] = value.strip()
        if not settings["ipv4.method"]:
            raise NetworkManagerError("Impossibile leggere la configurazione IP attuale: nessuna modifica applicata.")
        return settings

    def _apply_connection_settings(
        self, connection_name: str, interface: str, settings: dict[str, str]
    ) -> None:
        arguments = [item for pair in settings.items() for item in pair]
        self._run_nmcli("connection", "modify", connection_name, *arguments)
        self._run_nmcli(
            "connection",
            "up",
            connection_name,
            "ifname",
            interface,
            timeout=self.config.connection_wait_seconds,
        )

    def validate_interface_ipv4_configuration(self, payload: dict[str, str]) -> str | None:
        interface = payload.get("interface", "").strip()
        mode = payload.get("ip_mode", "").strip().lower()
        address = payload.get("ip_address", "").strip()
        gateway = payload.get("gateway", "").strip()
        dns = payload.get("dns", "").strip()

        interfaces = {item["name"]: item for item in self.list_ip_interfaces()}
        selected = interfaces.get(interface)
        if not selected:
            return "Seleziona un'interfaccia di rete valida."

        if not selected.get("configurable"):
            return "L'interfaccia dell'hotspot attivo non puo' essere modificata dal portale."

        if mode not in {"dhcp", "static"}:
            return "Seleziona DHCP oppure indirizzo statico."

        if mode == "dhcp":
            return None

        if not address:
            return "Per l'indirizzo statico serve un IPv4 con prefisso, ad esempio 192.168.1.50/24."

        if "/" not in address:
            return "Manca il prefisso di rete: scrivi ad esempio 192.168.1.50/24 (equivale a 255.255.255.0)."

        try:
            parsed_address = ipaddress.ip_interface(address)
        except ValueError:
            return "Indirizzo IPv4 statico non valido. Usa il formato 192.168.1.50/24."

        if parsed_address.version != 4:
            return "Sono supportati solo indirizzi IPv4."

        network = parsed_address.network
        if not 1 <= network.prefixlen <= 30:
            return "Il prefisso di rete deve essere compreso tra /1 e /30, di solito /24."
        if parsed_address.ip in {network.network_address, network.broadcast_address}:
            return f"{parsed_address.ip} e' riservato alla rete {network}: scegli un altro indirizzo."
        if parsed_address.is_loopback or parsed_address.is_multicast or parsed_address.is_unspecified:
            return "Questo indirizzo IPv4 non puo' essere assegnato a un'interfaccia."

        if gateway:
            try:
                parsed_gateway = ipaddress.ip_address(gateway)
            except ValueError:
                return "Gateway IPv4 non valido."
            if parsed_gateway.version != 4:
                return "Il gateway deve essere IPv4."
            if parsed_gateway not in network:
                return f"Il gateway {parsed_gateway} non appartiene alla rete {network}: controlla indirizzo e prefisso."
            if parsed_gateway == parsed_address.ip:
                return "Il gateway non puo' coincidere con l'indirizzo del dispositivo."

        for dns_server in self._split_dns(dns):
            try:
                parsed_dns = ipaddress.ip_address(dns_server)
            except ValueError:
                return f"DNS IPv4 non valido: {dns_server}"
            if parsed_dns.version != 4:
                return "I server DNS devono essere IPv4."

        return None

    def list_networks(
        self, wifi_interface: str | None = None, *, rescan: bool = True
    ) -> list[dict[str, str]]:
        """List visible networks; without rescan use the last known results."""
        wifi_device_names = self._wifi_device_names()
        target_interface = wifi_interface or self.preferred_client_wifi_interface(
            wifi_device_names
        )
        if target_interface not in wifi_device_names:
            raise NetworkManagerError(f"Interfaccia Wi-Fi non valida: {target_interface}")

        result = self._run_nmcli(
            "--mode",
            "multiline",
            "--fields",
            "IN-USE,SSID,BSSID,SIGNAL,SECURITY,CHAN,FREQ",
            "device",
            "wifi",
            "list",
            "ifname",
            target_interface,
            "--rescan",
            "yes" if rescan else "no",
        )

        networks: list[dict[str, str]] = []
        current: dict[str, str] = {}

        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                if current.get("ssid"):
                    networks.append(current)
                current = {}
                continue

            key, _, value = line.partition(":")
            normalized_key = key.strip().lower().replace("-", "_")
            if normalized_key == "in_use" and current:
                if current.get("ssid"):
                    networks.append(current)
                current = {}
            # nmcli prints "--" for empty values: hidden SSID or open network.
            cleaned_value = value.strip()
            current[normalized_key] = "" if cleaned_value == "--" else cleaned_value

        if current.get("ssid"):
            networks.append(current)

        visible_networks = [network for network in networks if network.get("ssid", "")]
        return sorted(
            visible_networks,
            key=lambda network: self._network_signal_value(network),
            reverse=True,
        )

    def _network_signal_value(self, network: dict[str, str]) -> int:
        signal = network.get("signal", "").strip()
        return int(signal) if signal.isdigit() else 0

    def ensure_hotspot(self) -> None:
        self.ensure_wifi_enabled()
        self._ensure_hotspot_profile()
        self._run_nmcli(
            "connection",
            "up",
            self.config.hotspot_connection_name,
            "ifname",
            self.config.hotspot_interface,
            timeout=self.config.connection_wait_seconds,
        )

    def _ensure_hotspot_profile(self) -> None:
        """Install the hotspot profile once per run, then reuse it."""
        name = self.config.hotspot_connection_name
        if self._hotspot_profile_installed and self._connection_exists(name):
            return

        # A fixed UUID makes every reinstall replace the same profile.
        profile_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"vt-network-manager.{name}"))
        content = nm_keyfile.hotspot_keyfile(
            name=name,
            uuid=profile_uuid,
            interface=self.config.hotspot_interface,
            ssid=self.config.hotspot_ssid,
            password=self.config.hotspot_password,
            address=self.config.hotspot_address,
        )
        try:
            self._install_profile(profile_uuid, content)
            for connection in self._list_connections():
                if connection["name"] == name and connection["uuid"] != profile_uuid:
                    self._run_nmcli("connection", "delete", connection["uuid"], check=False)
        except NetworkManagerError as error:
            # The hotspot is the last way into the device: never give up on it
            # because of the file, even if its password transits through nmcli.
            logger.warning("Profilo hotspot non installato da file, uso nmcli: %s", error.detail)
            self._configure_hotspot_with_nmcli()
        self._hotspot_profile_installed = True

    def _install_profile(self, profile_uuid: str, content: str) -> None:
        try:
            path = nm_keyfile.write_keyfile(profile_uuid, content, self.keyfile_directory)
        except OSError as error:
            raise NetworkManagerError(f"Impossibile salvare il profilo di rete: {error}") from error
        # 'connection load' exits with 0 even when it refuses the file.
        result = self._run_nmcli("connection", "load", str(path), check=False)
        shown = self._run_nmcli(
            "-g", "connection.uuid", "connection", "show", profile_uuid, check=False
        )
        if shown.returncode != 0 or shown.stdout.strip() != profile_uuid:
            path.unlink(missing_ok=True)
            detail = (result.stderr or result.stdout or "").strip()
            raise NetworkManagerError(f"NetworkManager non ha accettato il profilo. {detail}".strip())

    def _configure_hotspot_with_nmcli(self) -> None:
        if not self._connection_exists(self.config.hotspot_connection_name):
            self._run_nmcli(
                "connection",
                "add",
                "type",
                "wifi",
                "ifname",
                self.config.hotspot_interface,
                "con-name",
                self.config.hotspot_connection_name,
                "ssid",
                self.config.hotspot_ssid,
            )

        self._run_nmcli(
            "connection",
            "modify",
            self.config.hotspot_connection_name,
            "802-11-wireless.mode",
            "ap",
            "802-11-wireless.band",
            "bg",
            "802-11-wireless.hidden",
            "no",
            "ipv4.method",
            "shared",
            "ipv4.addresses",
            self.config.hotspot_address,
            "ipv6.method",
            "ignore",
            "wifi-sec.key-mgmt",
            "wpa-psk",
            "wifi-sec.psk",
            self.config.hotspot_password,
            "connection.autoconnect",
            "no",
        )

    def stop_hotspot(self) -> None:
        if self.hotspot_active():
            self._run_nmcli("connection", "down", self.config.hotspot_connection_name, check=False)

    def configure_wifi(self, payload: dict[str, str]) -> ConfigureResult:
        validation_error = self.validate_configuration(payload)
        if validation_error:
            return ConfigureResult(success=False, message=validation_error)

        ssid = payload["ssid"]
        target_interface = self._target_wifi_interface(payload)
        shared_wifi_interface = self.config.hotspot_interface == target_interface
        previous_connection: str | None = None
        connection_name = self._connection_name_for(ssid)

        try:
            known_ssids = self._managed_wifi_ssids()
            connection_name = self._unique_name(connection_name, ssid, known_ssids)
            # The new settings are tried on a temporary profile first: existing
            # profiles for the same network are replaced only once the new one
            # works, so a mistyped password never destroys a working setup.
            trial_name = self._unique_name(
                f"{connection_name}{TEMPORARY_CONNECTION_SUFFIX}", ssid, known_ssids
            )
            previous_connection = self.active_connection_name_for_device(target_interface)
        except NetworkManagerError as error:
            return ConfigureResult(
                success=False,
                message=error.detail,
                connection_name=connection_name,
                interface=target_interface,
            )

        try:
            self._delete_connection_quietly(trial_name)
            if shared_wifi_interface:
                self.stop_hotspot()

            profile_uuid = str(uuid.uuid4())
            self._install_profile(
                profile_uuid,
                nm_keyfile.client_keyfile(
                    name=trial_name,
                    uuid=profile_uuid,
                    interface=target_interface,
                    payload=payload,
                ),
            )
            self._run_nmcli(
                "connection",
                "up",
                trial_name,
                "ifname",
                target_interface,
                timeout=self.config.connection_wait_seconds,
            )
        except NetworkManagerError as error:
            self._delete_connection_quietly(trial_name)
            message = _activation_error_message(error.detail)
            if self._restore_previous_connection(
                previous_connection, trial_name, target_interface
            ):
                message += " E' stato ripristinato il collegamento precedente."
            elif shared_wifi_interface:
                self._restore_hotspot_quietly()
            return ConfigureResult(
                success=False,
                message=message,
                connection_name=connection_name,
                interface=target_interface,
            )

        final_name = self._promote_trial_connection(trial_name, connection_name, ssid)
        connectivity = self._connectivity_or_unknown()
        if connectivity in CONNECTED_CONNECTIVITY_STATES:
            message = "Connessione Wi-Fi configurata correttamente."
        else:
            message = "Connessione attivata, ma la connettivita' Internet e' limitata o richiede un portale."
        return ConfigureResult(
            success=True,
            message=message,
            connection_name=final_name,
            connectivity=connectivity,
            interface=target_interface,
        )

    def _managed_wifi_ssids(self) -> dict[str, str | None]:
        return {
            item["name"]: self._connection_wifi_ssid(item["name"])
            for item in self.list_managed_connections()
            if item["type"] == "wifi"
        }

    @staticmethod
    def _unique_name(name: str, ssid: str, known_ssids: dict[str, str | None]) -> str:
        """Avoid reusing a profile name that belongs to a different network."""
        if known_ssids.get(name, ssid) == ssid:
            return name
        return f"{name}-{hashlib.sha256(ssid.encode('utf-8')).hexdigest()[:6]}"

    def _restore_previous_connection(
        self, connection_name: str | None, trial_name: str, interface: str
    ) -> bool:
        if not connection_name or connection_name in {
            trial_name,
            self.config.hotspot_connection_name,
        }:
            return False
        try:
            self._run_nmcli(
                "connection",
                "up",
                connection_name,
                "ifname",
                interface,
                timeout=self.config.connection_wait_seconds,
            )
        except NetworkManagerError:
            return False
        return True

    def _promote_trial_connection(
        self, trial_name: str, connection_name: str, ssid: str
    ) -> str:
        """Give a working trial profile its final name, replacing the old ones."""
        try:
            # Autoconnect first: whatever happens next, the network survives a reboot.
            self._run_nmcli(
                "connection", "modify", trial_name, "connection.autoconnect", "yes"
            )
            for name, known_ssid in self._managed_wifi_ssids().items():
                if name != trial_name and (known_ssid == ssid or name == connection_name):
                    self._run_nmcli("connection", "delete", name)
            self._run_nmcli("connection", "modify", trial_name, "connection.id", connection_name)
        except NetworkManagerError as error:
            # The connection is up: keep it under the trial name rather than
            # reporting a failure for a working network.
            logger.warning("Profilo %s non rinominato: %s", trial_name, error.detail)
            return trial_name
        return connection_name

    def _delete_connection_quietly(self, connection_name: str) -> None:
        try:
            if self._connection_exists(connection_name):
                self._run_nmcli("connection", "delete", connection_name, check=False)
        except NetworkManagerError:
            pass

    def _restore_hotspot_quietly(self) -> None:
        try:
            self.ensure_hotspot()
        except NetworkManagerError:
            # The recovery monitor retries on its next cycle.
            pass

    def _connectivity_or_unknown(self) -> str:
        try:
            return self.connectivity()
        except NetworkManagerError:
            return "unknown"

    def validate_configuration(self, payload: dict[str, str]) -> str | None:
        return self._validate_payload(payload)

    def _validate_payload(self, payload: dict[str, str]) -> str | None:
        ssid = payload.get("ssid", "")
        if not ssid.strip():
            return "Inserisci l'SSID della rete."
        if len(ssid.encode("utf-8")) > 32:
            return "Il nome della rete (SSID) puo' contenere al massimo 32 caratteri; le lettere accentate valgono doppio."
        if any("\0" in str(value) for value in payload.values()):
            return "I dati inseriti contengono caratteri non validi."
        if ssid == self.config.hotspot_ssid:
            return "Questa e' la rete temporanea del dispositivo stesso: scegli la rete finale."

        wifi_device_names = self._wifi_device_names()
        target_interface = self._target_wifi_interface(payload, wifi_device_names)
        if target_interface not in wifi_device_names:
            return "Seleziona una interfaccia Wi-Fi valida."
        if not self.client_wifi_interface_is_selectable(
            target_interface, wifi_device_names
        ):
            return (
                "Con Wi-Fi integrata e dongle USB presenti, la connessione client "
                "deve usare wlan1. wlan0 resta riservata all'hotspot."
            )

        security_mode = payload.get("security_mode")
        if security_mode not in {"open", "psk", "enterprise"}:
            return "Modalita' di sicurezza non valida."

        if security_mode == "psk":
            password = payload.get("password", "")
            if len(password) < 8:
                return "La password Wi-Fi deve contenere almeno 8 caratteri."
            if len(password.encode("utf-8")) > 63 and not re.fullmatch(r"[0-9A-Fa-f]{64}", password):
                return "La password Wi-Fi puo' contenere al massimo 63 caratteri."

        if security_mode != "enterprise":
            return None

        eap_method = payload.get("enterprise_eap", "").lower()
        if eap_method not in {"peap", "ttls", "tls"}:
            return "Seleziona un metodo EAP supportato."

        if not payload.get("identity", "").strip():
            return "Per 802.1X serve l'identita' utente."

        if eap_method in {"peap", "ttls"} and not payload.get("password", ""):
            return "Per PEAP/TTLS serve la password enterprise."

        if eap_method == "tls":
            if not payload.get("client_cert", "").strip():
                return "Per EAP-TLS serve il percorso del certificato client."
            if not payload.get("private_key", "").strip():
                return "Per EAP-TLS serve il percorso della chiave privata."
        elif payload.get("phase2_auth", "mschapv2").lower() not in {"mschapv2", "pap", "gtc"}:
            return "Seleziona un metodo di autenticazione interna (Phase 2) supportato."

        certificate_fields = {"ca_cert": "certificato CA"}
        if eap_method == "tls":
            certificate_fields.update(
                client_cert="certificato client", private_key="chiave privata"
            )
        for field, label in certificate_fields.items():
            path = payload.get(field, "").strip()
            if path and not (path.startswith("/") and Path(path).is_file()):
                return f"File non trovato sul dispositivo ({label}): {path}"

        return None

    def _target_wifi_interface(
        self, payload: dict[str, str], available_names: set[str] | None = None
    ) -> str:
        requested_interface = payload.get("wifi_interface", "").strip()
        if requested_interface:
            return requested_interface
        return self.preferred_client_wifi_interface(available_names)

    def _wifi_device_names(self) -> set[str]:
        result = self._run_nmcli("-t", "-f", "DEVICE,TYPE", "device", "status", check=False)
        names: set[str] = set()
        for line in result.stdout.splitlines():
            parts = line.split(":", 1)
            if len(parts) != 2:
                continue
            device, device_type = parts
            if device and device_type == "wifi":
                names.add(device)
        return names

    def _connection_exists(self, connection_name: str) -> bool:
        result = self._run_nmcli("-t", "-f", "NAME", "connection", "show", check=False)
        return any(
            split_terse(line)[0] == connection_name for line in result.stdout.splitlines()
        )

    def _connection_for_interface(self, interface: str) -> tuple[str, bool]:
        """Return the profile to edit and whether it was created just now."""
        connection_name = self.active_connection_name_for_device(interface)
        if connection_name:
            return connection_name, False

        connection_name = f"setup-{interface}-ipv4"
        if self._connection_exists(connection_name):
            return connection_name, False

        device_type = self._device_type(interface)
        if device_type != "ethernet":
            raise NetworkManagerError("Per questa interfaccia serve prima una connessione attiva.")

        self._run_nmcli(
            "connection",
            "add",
            "type",
            "ethernet",
            "ifname",
            interface,
            "con-name",
            connection_name,
        )
        return connection_name, True

    def _connection_details(self, connection_name: str) -> tuple[str | None, str | None]:
        """Return the IPv4 method and the SSID of a profile."""
        result = self._run_nmcli(
            "-t",
            "--escape",
            "no",
            "-f",
            "ipv4.method,802-11-wireless.ssid",
            "connection",
            "show",
            connection_name,
            check=False,
        )
        values = dict(parse_properties(result.stdout))
        return values.get("ipv4.method") or None, values.get("802-11-wireless.ssid") or None

    def _connection_wifi_ssid(self, connection_name: str) -> str | None:
        result = self._run_nmcli(
            "-t",
            "--escape",
            "no",
            "-g",
            "802-11-wireless.ssid",
            "connection",
            "show",
            connection_name,
            check=False,
        )
        # Only the line ending goes away: an SSID may end with a space.
        return result.stdout.rstrip("\r\n") or None

    def _device_type(self, interface: str) -> str | None:
        result = self._run_nmcli("-t", "-f", "DEVICE,TYPE", "device", "status")
        for line in result.stdout.splitlines():
            parts = line.split(":", 1)
            if len(parts) != 2:
                continue
            device, device_type = parts
            if device == interface:
                return device_type
        return None

    def _split_dns(self, dns: str) -> list[str]:
        return [item for item in re.split(r"[\s,;]+", dns.strip()) if item]

    def _normalize_dns(self, dns: str) -> str:
        return ",".join(self._split_dns(dns))

    def _connection_name_for(self, ssid: str) -> str:
        normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", ssid).strip("-")
        if not normalized:
            normalized = "wifi"
        return f"setup-{normalized[:40]}"
