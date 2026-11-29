from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from services.network_manager import NetworkManagerService
from tests.fake_nmcli import FakeNmcli


def make_service(hotspot_interface: str = "wlan0") -> NetworkManagerService:
    config = SimpleNamespace(
        client_wifi_interface="wlan0",
        hotspot_interface=hotspot_interface,
        hotspot_connection_name="Pi Setup AP",
        hotspot_ssid="Pi-Setup",
        hotspot_password="HotspotPass1",
        hotspot_address="192.168.4.1/24",
        connection_wait_seconds=45,
        nmcli_timeout_seconds=20,
    )
    return NetworkManagerService(config)  # type: ignore[arg-type]


PSK_PAYLOAD = {
    "ssid": "Ufficio",
    "wifi_interface": "wlan0",
    "security_mode": "psk",
    "password": "nuova-password",
}


class ConfigureWifiTests(unittest.TestCase):
    def test_working_profile_survives_a_wrong_password(self) -> None:
        fake = FakeNmcli({"setup-Ufficio"}, failing_up={"setup-Ufficio-prova"})
        service = make_service()

        with patch("services.network_manager.subprocess.run", fake):
            result = service.configure_wifi(PSK_PAYLOAD)

        self.assertFalse(result.success)
        self.assertIn("setup-Ufficio", fake.connections)
        self.assertNotIn("setup-Ufficio-prova", fake.connections)
        deleted = [call[2] for call in fake.commands("delete")]
        self.assertNotIn("setup-Ufficio", deleted)

    def test_failed_attempt_on_shared_radio_restores_hotspot(self) -> None:
        fake = FakeNmcli(failing_up={"setup-Ufficio-prova"})
        service = make_service()

        with patch("services.network_manager.subprocess.run", fake):
            service.configure_wifi(PSK_PAYLOAD)

        started = [call[2] for call in fake.commands("up")]
        self.assertEqual(started[-1], "Pi Setup AP")

    def test_failed_attempt_on_separate_radio_leaves_hotspot_alone(self) -> None:
        fake = FakeNmcli(failing_up={"setup-Ufficio-prova"}, wifi_devices=("wlan1",))
        service = make_service(hotspot_interface="wlan0")
        payload = {**PSK_PAYLOAD, "wifi_interface": "wlan1"}

        with patch("services.network_manager.subprocess.run", fake):
            result = service.configure_wifi(payload)

        self.assertFalse(result.success)
        started = [call[2] for call in fake.commands("up")]
        self.assertNotIn("Pi Setup AP", started)

    def test_successful_attempt_replaces_old_profile(self) -> None:
        fake = FakeNmcli({"setup-Ufficio"})
        service = make_service()

        with patch("services.network_manager.subprocess.run", fake):
            result = service.configure_wifi(PSK_PAYLOAD)

        self.assertTrue(result.success)
        self.assertEqual(result.connection_name, "setup-Ufficio")
        self.assertEqual(fake.connections, {"setup-Ufficio"})
        # The new profile is activated before the old one is removed.
        order = [call[:3] for call in fake.calls if call[:2] in (["connection", "up"], ["connection", "delete"])]
        self.assertLess(
            order.index(["connection", "up", "setup-Ufficio-prova"]),
            order.index(["connection", "delete", "setup-Ufficio"]),
        )

    def test_success_reports_limited_connectivity(self) -> None:
        fake = FakeNmcli(connectivity="none")
        service = make_service()

        with patch("services.network_manager.subprocess.run", fake):
            result = service.configure_wifi(PSK_PAYLOAD)

        self.assertTrue(result.success)
        self.assertIn("limitata", result.message)

    def test_error_message_never_contains_the_password(self) -> None:
        fake = FakeNmcli(failing_up={"setup-Ufficio-prova"})
        service = make_service()

        with patch("services.network_manager.subprocess.run", fake):
            result = service.configure_wifi(PSK_PAYLOAD)

        self.assertNotIn("nuova-password", result.message)


if __name__ == "__main__":
    unittest.main()
