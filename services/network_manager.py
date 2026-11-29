from __future__ import annotations

import ipaddress
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config import PortalConfig


class NetworkManagerError(RuntimeError):
    """Raised when a NetworkManager command fails."""

    def __init__(self, message: str, *, stderr: str = "", stdout: str = "") -> None:
        super().__init__(message)
        self.stderr = stderr
        self.stdout = stdout


@dataclass
class ConfigureResult:
    success: bool
    message: str
    connection_name: str | None = None
    connectivity: str | None = None
    interface: str | None = None


CONNECTED_CONNECTIVITY_STATES = {"connected", "connected (site only)", "full", "limited", "portal"}
CONNECTING_DEVICE_STATES = {"prepare", "config", "ip-config", "ip-check", "secondaries", "connecting"}
CONNECTED_DEVICE_STATES = {"connected", "activated"}
DISCONNECTED_DEVICE_STATES = {"disconnected", "unavailable", "failed", "deactivating"}
WIFI_CONNECTION_TYPES = {"wifi", "802-11-wireless", "wireless"}
ETHERNET_CONNECTION_TYPES = {"ethernet", "802-3-ethernet", "wired"}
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


def _command_summary(args: tuple[str, ...]) -> str:
    """Describe an nmcli call without its values, which may contain secrets."""
    words = [arg for arg in args if not arg.startswith("-")][:2]
    return " ".join(["nmcli", *words])


class NetworkManagerService:
    def __init__(self, config: PortalConfig) -> None:
        self.config = config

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
                text=True,
                timeout=effective_timeout,
            )
        except subprocess.TimeoutExpired as error:
            raise NetworkManagerError(
                f"{summary}: nessuna risposta da NetworkManager entro {effective_timeout} secondi.",
            ) from error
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
        result = self._run_nmcli("-t", "-f", "NAME,TYPE", "connection", "show", "--active")
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            name, _, connection_type = line.partition(":")
            if name == self.config.hotspot_connection_name and self._is_wifi_connection_type(connection_type):
                return True
        return self.active_connection_name_for_device(self.config.hotspot_interface) == self.config.hotspot_connection_name

    def _is_wifi_connection_type(self, connection_type: str) -> bool:
        return connection_type.strip().lower() in WIFI_CONNECTION_TYPES

    def _is_network_connection_type(self, connection_type: str) -> bool:
        normalized_type = connection_type.strip().lower()
        return normalized_type in WIFI_CONNECTION_TYPES or normalized_type in ETHERNET_CONNECTION_TYPES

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
            return sorted(names)[0]
        return self.config.client_wifi_interface

    @staticmethod
    def client_wifi_interface_is_selectable(
        interface: str, available_names: set[str]
    ) -> bool:
        if {"wlan0", "wlan1"}.issubset(available_names):
            return interface == "wlan1"
        return interface in available_names

    def active_connection_name(self) -> str | None:
        return self.active_connection_name_for_device(
            self.preferred_client_wifi_interface()
        )

    def active_connection_name_for_device(self, interface: str) -> str | None:
        result = self._run_nmcli("-t", "-f", "DEVICE,STATE,CONNECTION", "device", "status")
        for line in result.stdout.splitlines():
            parts = line.split(":", 2)
            if len(parts) != 3:
                continue
            device, state, connection = parts
            if device == interface and state in {"connected", "connecting"}:
                return connection or None
        return None

    def device_state(self, interface: str | None = None) -> str:
        target_interface = (
            interface
            or self.active_client_interface_name()
            or self.preferred_client_wifi_interface()
        )
        result = self._run_nmcli("-t", "-f", "DEVICE,STATE", "device", "status")
        for line in result.stdout.splitlines():
            parts = line.split(":", 1)
            if len(parts) != 2:
                continue
            device, state = parts
            if device == target_interface:
                return state.strip().lower() or "unknown"
        return "unknown"

    def active_client_connection_name(self) -> str | None:
        client_status = self.active_client_status()
        return client_status.get("connection")

    def active_client_interface_name(self) -> str | None:
        client_status = self.active_client_status()
        return client_status.get("interface")

    def active_client_status(self) -> dict[str, str | None]:
        result = self._run_nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status")
        wifi_names: set[str] = set()
        candidates: list[dict[str, str | None]] = []
        fallback: dict[str, str | None] = {"interface": None, "connection": None, "state": None}
        for line in result.stdout.splitlines():
            parts = line.split(":", 3)
            if len(parts) != 4:
                continue
            device, device_type, state, connection = parts
            if device_type != "wifi":
                continue
            wifi_names.add(device)
            if state not in {"connected", "connecting"}:
                continue
            if not connection or connection == "--" or connection == self.config.hotspot_connection_name:
                continue
            candidates.append(
                {"interface": device, "connection": connection, "state": state}
            )

        preferred_interface = self.preferred_client_wifi_interface(wifi_names)
        for status in candidates:
            if status["interface"] != preferred_interface:
                continue
            if status["state"] == "connected":
                return status
            fallback = status
        return fallback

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
        active_client_status = self.active_client_status()
        active_client_interface = active_client_status.get("interface")
        client_interface_status = next(
            (
                item
                for item in wifi_interfaces
                if item["name"] == client_wifi_interface
            ),
            {},
        )
        managed_connections = self.list_managed_connections()
        return {
            "wifi_interface": self.config.wifi_interface,
            "hotspot_interface": self.config.hotspot_interface,
            "client_wifi_interface": client_wifi_interface,
            "client_wifi_interface_label": self.interface_display_name(
                client_wifi_interface
            ),
            "client_wifi_interface_state": client_interface_status.get(
                "state", "unknown"
            ),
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
            "device_state": (
                active_client_status.get("state")
                or self.device_state(client_wifi_interface)
            ),
            "active_connection": self.active_connection_name_for_device(
                client_wifi_interface
            ),
            "active_client_connection": active_client_status.get("connection"),
            "active_client_interface": active_client_interface,
            "active_client_interface_label": (
                self.interface_display_name(active_client_interface) if active_client_interface else None
            ),
            "hotspot_interface_label": self.interface_display_name(self.config.hotspot_interface),
            "wifi_client_configured": self.wifi_client_configured(),
            "managed_wifi_client_configured": any(
                self._is_wifi_connection_type(str(item.get("type", "")))
                for item in managed_connections
            ),
            "hotspot_active": self.hotspot_active(),
            "hotspot_ssid": self.config.hotspot_ssid,
            "portal_address": self.config.hotspot_address.split("/", 1)[0],
            "lan_connected": self._lan_connected(interfaces),
            "lan_interfaces": self._lan_interfaces(interfaces),
            "interfaces": interfaces,
            "managed_connections": managed_connections,
        }

    def wifi_client_configured(self) -> bool:
        result = self._run_nmcli("-t", "-f", "NAME,TYPE", "connection", "show", check=False)
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            name, _, connection_type = line.partition(":")
            if self._is_wifi_connection_type(connection_type) and name != self.config.hotspot_connection_name:
                return True
        return False

    def apply_client_interface_policy(self) -> list[str]:
        wifi_device_names = self._wifi_device_names()
        if not wifi_device_names:
            return []

        preferred_interface = self.preferred_client_wifi_interface(
            wifi_device_names
        )
        migrated_connections: list[str] = []
        for connection in self.list_managed_connections():
            if not self._is_wifi_connection_type(str(connection.get("type", ""))):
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
            if self._is_wifi_connection_type(str(item.get("type", "")))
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
            self._run_nmcli(
                "connection",
                "modify",
                connection_name,
                "connection.interface-name",
                interface,
                check=False,
            )
            try:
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

    def list_managed_connections(self) -> list[dict[str, Any]]:
        result = self._run_nmcli(
            "--mode",
            "multiline",
            "--fields",
            "NAME,UUID,TYPE,DEVICE,AUTOCONNECT",
            "connection",
            "show",
            check=False,
        )
        connections: list[dict[str, Any]] = []
        current: dict[str, str] = {}

        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                if current:
                    self._append_managed_connection(connections, current)
                current = {}
                continue

            key, _, value = line.partition(":")
            normalized_key = key.strip().lower().replace("-", "_")
            if normalized_key == "name" and current:
                self._append_managed_connection(connections, current)
                current = {}
            current[normalized_key] = value.strip()

        if current:
            self._append_managed_connection(connections, current)

        return sorted(connections, key=lambda item: (item["type"], item["name"].lower()))

    def _append_managed_connection(self, connections: list[dict[str, Any]], raw_connection: dict[str, str]) -> None:
        name = raw_connection.get("name", "")
        connection_type = raw_connection.get("type", "")
        if not name or not self._is_network_connection_type(connection_type):
            return

        is_portal_managed = name.startswith(MANAGED_CONNECTION_PREFIX)
        is_hotspot = name == self.config.hotspot_connection_name
        if not is_portal_managed or is_hotspot:
            return

        device = raw_connection.get("device", "")
        connections.append(
            {
                "name": name,
                "uuid": raw_connection.get("uuid", ""),
                "type": connection_type,
                "device": "" if device == "--" else device,
                "autoconnect": raw_connection.get("autoconnect", ""),
                "deletable": True,
            }
        )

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
        try:
            subprocess.Popen(["systemctl", "reboot"])
        except OSError as error:
            raise NetworkManagerError(f"Riavvio non riuscito: {error}") from error

    def list_ip_interfaces(self) -> list[dict[str, Any]]:
        result = self._run_nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status")
        interfaces: list[dict[str, Any]] = []
        hotspot_is_active = self.hotspot_active()

        for line in result.stdout.splitlines():
            if not line.strip():
                continue

            parts = line.split(":", 3)
            if len(parts) != 4:
                continue

            device, device_type, state, connection = parts
            if device in {"lo", ""} or device_type not in {"ethernet", "wifi"}:
                continue

            connection_name = connection if connection and connection != "--" else None
            is_hotspot_interface = (
                device == self.config.hotspot_interface
                and connection_name == self.config.hotspot_connection_name
                and hotspot_is_active
            )

            interfaces.append(
                {
                    "name": device,
                    "display_name": (
                        self.interface_display_name(device) if device_type == "wifi" else device
                    ),
                    "type": device_type,
                    "state": state,
                    "connection": connection_name,
                    "ssid": (
                        self.config.hotspot_ssid
                        if is_hotspot_interface
                        else self._connection_wifi_ssid(connection_name)
                        if device_type == "wifi" and connection_name
                        else None
                    ),
                    "ipv4_addresses": self._device_values(device, "IP4.ADDRESS"),
                    "gateway": self._first_device_value(device, "IP4.GATEWAY"),
                    "dns": self._device_values(device, "IP4.DNS"),
                    "ipv4_method": self._connection_ipv4_method(connection_name),
                    "mac_address": self._device_mac_address(device),
                    "configurable": not is_hotspot_interface,
                    "protected_reason": "hotspot-attivo" if is_hotspot_interface else None,
                }
            )

        return interfaces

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

        connection_name = self._connection_for_interface(interface)

        if mode == "dhcp":
            self._run_nmcli(
                "connection",
                "modify",
                connection_name,
                "ipv4.method",
                "auto",
                "ipv4.addresses",
                "",
                "ipv4.gateway",
                "",
                "ipv4.dns",
                "",
                "connection.autoconnect",
                "yes",
            )
        else:
            args = [
                "connection",
                "modify",
                connection_name,
                "ipv4.method",
                "manual",
                "ipv4.addresses",
                address,
                "ipv4.gateway",
                gateway,
                "ipv4.dns",
                self._normalize_dns(dns),
                "connection.autoconnect",
                "yes",
            ]
            self._run_nmcli(*args)

        self._run_nmcli("connection", "up", connection_name, "ifname", interface, timeout=self.config.connection_wait_seconds)
        return connection_name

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

        try:
            parsed_address = ipaddress.ip_interface(address)
        except ValueError:
            return "Indirizzo IPv4 statico non valido. Usa il formato 192.168.1.50/24."

        if parsed_address.version != 4:
            return "Sono supportati solo indirizzi IPv4."

        if gateway:
            try:
                parsed_gateway = ipaddress.ip_address(gateway)
            except ValueError:
                return "Gateway IPv4 non valido."
            if parsed_gateway.version != 4:
                return "Il gateway deve essere IPv4."

        for dns_server in self._split_dns(dns):
            try:
                parsed_dns = ipaddress.ip_address(dns_server)
            except ValueError:
                return f"DNS IPv4 non valido: {dns_server}"
            if parsed_dns.version != 4:
                return "I server DNS devono essere IPv4."

        return None

    def list_networks(self, wifi_interface: str | None = None) -> list[dict[str, str]]:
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
            "yes",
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
            current[normalized_key] = value.strip()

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

        self._run_nmcli(
            "connection",
            "up",
            self.config.hotspot_connection_name,
            "ifname",
            self.config.hotspot_interface,
            timeout=self.config.connection_wait_seconds,
        )

    def stop_hotspot(self) -> None:
        if self.hotspot_active():
            self._run_nmcli("connection", "down", self.config.hotspot_connection_name, check=False)

    def configure_wifi(self, payload: dict[str, str]) -> ConfigureResult:
        validation_error = self.validate_configuration(payload)
        if validation_error:
            return ConfigureResult(success=False, message=validation_error)

        target_interface = self._target_wifi_interface(payload)
        connection_name = self._connection_name_for(payload["ssid"])
        # The new settings are tried on a temporary profile first: an existing
        # profile with the same name is replaced only once the new one works,
        # so a mistyped password never destroys a working configuration.
        trial_name = f"{connection_name}{TEMPORARY_CONNECTION_SUFFIX}"
        shared_wifi_interface = self.config.hotspot_interface == target_interface

        try:
            self._delete_connection_quietly(trial_name)
            if shared_wifi_interface:
                self.stop_hotspot()

            self._run_nmcli(
                "connection",
                "add",
                "type",
                "wifi",
                "ifname",
                target_interface,
                "con-name",
                trial_name,
                "ssid",
                payload["ssid"],
            )

            if payload.get("hidden") == "on":
                self._run_nmcli("connection", "modify", trial_name, "802-11-wireless.hidden", "yes")

            security_mode = payload["security_mode"]
            if security_mode == "open":
                pass
            elif security_mode == "psk":
                self._configure_psk(trial_name, payload)
            elif security_mode == "enterprise":
                self._configure_enterprise(trial_name, payload)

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
            if shared_wifi_interface:
                self._restore_hotspot_quietly()
            detail = error.stderr or error.stdout or str(error) or "Errore sconosciuto di NetworkManager."
            return ConfigureResult(success=False, message=detail, connection_name=connection_name, interface=target_interface)

        final_name = self._promote_trial_connection(trial_name, connection_name)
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

    def _promote_trial_connection(self, trial_name: str, connection_name: str) -> str:
        """Give a working trial profile its final name, replacing the old one."""
        try:
            if self._connection_exists(connection_name):
                self._run_nmcli("connection", "delete", connection_name)
            self._run_nmcli("connection", "modify", trial_name, "connection.id", connection_name)
        except NetworkManagerError:
            # The connection is up and saved: keep it under the trial name
            # rather than reporting a failure for a working network.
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

    def _configure_psk(self, connection_name: str, payload: dict[str, str]) -> None:
        self._run_nmcli(
            "connection",
            "modify",
            connection_name,
            "wifi-sec.key-mgmt",
            "wpa-psk",
            "wifi-sec.psk",
            payload["password"],
        )

    def _configure_enterprise(self, connection_name: str, payload: dict[str, str]) -> None:
        eap_method = payload["enterprise_eap"].lower()
        phase2_auth = payload.get("phase2_auth", "mschapv2").lower()

        self._run_nmcli(
            "connection",
            "modify",
            connection_name,
            "wifi-sec.key-mgmt",
            "wpa-eap",
            "802-1x.eap",
            eap_method,
            "802-1x.identity",
            payload["identity"],
        )

        anonymous_identity = payload.get("anonymous_identity", "").strip()
        if anonymous_identity:
            self._run_nmcli("connection", "modify", connection_name, "802-1x.anonymous-identity", anonymous_identity)

        ca_cert = payload.get("ca_cert", "").strip()
        if ca_cert:
            self._run_nmcli("connection", "modify", connection_name, "802-1x.ca-cert", ca_cert)

        domain_suffix = payload.get("domain_suffix_match", "").strip()
        if domain_suffix:
            self._run_nmcli("connection", "modify", connection_name, "802-1x.domain-suffix-match", domain_suffix)

        if eap_method in {"peap", "ttls"}:
            self._run_nmcli(
                "connection",
                "modify",
                connection_name,
                "802-1x.password",
                payload["password"],
                "802-1x.phase2-auth",
                phase2_auth,
            )
        elif eap_method == "tls":
            self._run_nmcli(
                "connection",
                "modify",
                connection_name,
                "802-1x.client-cert",
                payload["client_cert"],
                "802-1x.private-key",
                payload["private_key"],
            )

            private_key_password = payload.get("private_key_password", "").strip()
            if private_key_password:
                self._run_nmcli(
                    "connection",
                    "modify",
                    connection_name,
                    "802-1x.private-key-password",
                    private_key_password,
                )
        else:
            raise NetworkManagerError(f"Metodo EAP non supportato: {eap_method}")

    def _validate_payload(self, payload: dict[str, str]) -> str | None:
        if not payload.get("ssid", "").strip():
            return "Inserisci l'SSID della rete."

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

        if security_mode == "psk" and len(payload.get("password", "")) < 8:
            return "La password Wi-Fi deve contenere almeno 8 caratteri."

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
        names = {line.strip() for line in result.stdout.splitlines() if line.strip()}
        return connection_name in names

    def _connection_for_interface(self, interface: str) -> str:
        connection_name = self.active_connection_name_for_device(interface)
        if connection_name:
            return connection_name

        connection_name = f"setup-{interface}-ipv4"
        if self._connection_exists(connection_name):
            return connection_name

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
        return connection_name

    def _connection_ipv4_method(self, connection_name: str | None) -> str | None:
        if not connection_name:
            return None
        result = self._run_nmcli("-t", "-g", "ipv4.method", "connection", "show", connection_name, check=False)
        value = result.stdout.strip()
        return value or None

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
        value = result.stdout.strip()
        return value or None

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

    def _device_values(self, interface: str, field: str) -> list[str]:
        result = self._run_nmcli("-t", "-g", field, "device", "show", interface, check=False)
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def _first_device_value(self, interface: str, field: str) -> str | None:
        values = self._device_values(interface, field)
        return values[0] if values else None

    def _device_mac_address(self, interface: str) -> str | None:
        value = self._first_device_value(interface, "GENERAL.HWADDR")
        if not value:
            return None

        normalized = value.replace("\\:", ":").strip().upper()
        if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", normalized):
            return None
        return normalized

    def _split_dns(self, dns: str) -> list[str]:
        return [item for item in re.split(r"[\s,;]+", dns.strip()) if item]

    def _normalize_dns(self, dns: str) -> str:
        return ",".join(self._split_dns(dns))

    def _connection_name_for(self, ssid: str) -> str:
        normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", ssid).strip("-")
        if not normalized:
            normalized = "wifi"
        return f"setup-{normalized[:40]}"
