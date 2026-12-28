from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass

APP_VERSION = "1.21.0"
DEFAULT_PORTAL_TITLE = "VT Network Manager"
DEFAULT_COMPANY_NAME = "Visualtronics s.a.s."
DEFAULT_COMPANY_ADDRESS = "Via Galimberti, 75/2 - 10040 Piobesi Torinese"
DEFAULT_COMPANY_REGISTRATION = "C.F./P.I. 02638430047"
DEFAULT_COMPANY_EMAIL = "info@visualtronics.com"


def _bool_from_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env(name: str, default: str) -> str:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value


def _int(name: str, default: int, minimum: int = 0) -> int:
    """Read a number; a typo in portal.env must not stop the service."""
    value = (os.getenv(name) or "").strip()
    if not value:
        return default
    try:
        number = int(value)
    except ValueError:
        number = minimum - 1
    if number < minimum:
        logging.getLogger(__name__).warning(
            "Valore non valido per %s: uso il predefinito %s", name, default
        )
        return default
    return number


@dataclass(frozen=True)
class PortalConfig:
    host: str = _env("PORTAL_HOST", "0.0.0.0")
    port: int = _int("PORTAL_PORT", 80, minimum=1)
    debug: bool = _bool_from_env("PORTAL_DEBUG", False)
    wifi_interface: str = _env("WIFI_INTERFACE", "wlan0")
    hotspot_interface: str = _env("HOTSPOT_INTERFACE", _env("WIFI_INTERFACE", "wlan0"))
    client_wifi_interface: str = _env("CLIENT_WIFI_INTERFACE", _env("WIFI_INTERFACE", "wlan0"))
    hotspot_connection_name: str = _env("HOTSPOT_CONNECTION_NAME", "Pi Setup AP")
    hotspot_ssid: str = _env("HOTSPOT_SSID", "Pi-Setup")
    hotspot_password: str = _env("HOTSPOT_PASSWORD", "ChangeMe123!")
    portal_password: str = _env("PORTAL_PASSWORD", _env("HOTSPOT_PASSWORD", "ChangeMe123!"))
    # Without a configured key, sessions simply end when the service restarts.
    portal_session_secret: str = _env("PORTAL_SESSION_SECRET", secrets.token_urlsafe(32))
    session_hours: int = _int("PORTAL_SESSION_HOURS", 12, minimum=1)
    hotspot_address: str = _env("HOTSPOT_ADDRESS", "192.168.4.1/24")
    connection_wait_seconds: int = _int("CONNECTION_WAIT_SECONDS", 45, minimum=1)
    nmcli_timeout_seconds: int = _int("NMCLI_TIMEOUT_SECONDS", 20, minimum=1)
    portal_title: str = _env("PORTAL_TITLE", DEFAULT_PORTAL_TITLE)
    app_version: str = _env("APP_VERSION", APP_VERSION)
    company_name: str = _env("COMPANY_NAME", DEFAULT_COMPANY_NAME)
    company_address: str = _env("COMPANY_ADDRESS", DEFAULT_COMPANY_ADDRESS)
    company_registration: str = _env(
        "COMPANY_REGISTRATION",
        DEFAULT_COMPANY_REGISTRATION,
    )
    company_email: str = _env("COMPANY_EMAIL", DEFAULT_COMPANY_EMAIL)
    auto_recovery_enabled: bool = _bool_from_env("AUTO_RECOVERY_ENABLED", True)
    recovery_check_interval_seconds: int = _int("RECOVERY_CHECK_INTERVAL_SECONDS", 5, minimum=1)
    boot_connection_grace_seconds: int = _int("BOOT_CONNECTION_GRACE_SECONDS", 75)
    reconnect_grace_seconds: int = _int("RECONNECT_GRACE_SECONDS", 45)
    disconnect_hotspot_threshold_seconds: int = _int("DISCONNECT_HOTSPOT_THRESHOLD_SECONDS", 180)
    hotspot_cooldown_seconds: int = _int("HOTSPOT_COOLDOWN_SECONDS", 90)
    wifi_client_stable_seconds: int = _int("WIFI_CLIENT_STABLE_SECONDS", 30)
    lan_stable_seconds: int = _int("LAN_STABLE_SECONDS", 120)
    no_access_hotspot_delay_seconds: int = _int("NO_ACCESS_HOTSPOT_DELAY_SECONDS", 20)
    hotspot_client_retry_interval_seconds: int = _int("HOTSPOT_CLIENT_RETRY_INTERVAL_SECONDS", 300)
    hotspot_minimum_up_seconds: int = _int("HOTSPOT_MINIMUM_UP_SECONDS", 30)
    manual_hotspot_hold_seconds: int = _int("MANUAL_HOTSPOT_HOLD_SECONDS", 600)
    hotspot_activity_hold_seconds: int = _int("HOTSPOT_ACTIVITY_HOLD_SECONDS", 180)
    provisioning_max_seconds: int = _int("PROVISIONING_MAX_SECONDS", 300, minimum=1)
    network_status_tcp_enabled: bool = _bool_from_env("NETWORK_STATUS_TCP_ENABLED", True)
    network_status_tcp_port: int = _int("NETWORK_STATUS_TCP_PORT", 6001, minimum=1)
    network_status_tcp_interval_seconds: int = _int("NETWORK_STATUS_TCP_INTERVAL_SECONDS", 30, minimum=1)


def load_config() -> PortalConfig:
    return PortalConfig()
