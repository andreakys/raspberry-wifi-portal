from __future__ import annotations

import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.network_manager import NetworkManagerService
from tests.fake_nmcli import FakeNmcli

PASSWORD = "nuova-password"
PSK_PAYLOAD = {
    "ssid": "Ufficio",
    "wifi_interface": "wlan0",
    "security_mode": "psk",
    "password": PASSWORD,
}


class ServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.keyfile_directory = Path(directory.name)

    def make_service(self, hotspot_interface: str = "wlan0") -> NetworkManagerService:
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
        service = NetworkManagerService(config)  # type: ignore[arg-type]
        service.keyfile_directory = self.keyfile_directory
        return service

    def configure(self, fake: FakeNmcli, payload=PSK_PAYLOAD, **options):
        with patch("services.network_manager.subprocess.run", fake):
            return self.make_service(**options).configure_wifi(payload)


class ConfigureWifiTests(ServiceTestCase):
    def test_working_profile_survives_a_wrong_password(self) -> None:
        fake = FakeNmcli({"setup-Ufficio": "Ufficio"}, failing_up={"setup-Ufficio-prova"})
        result = self.configure(fake)

        self.assertFalse(result.success)
        self.assertIn("controlla la password", result.message)
        self.assertIn("setup-Ufficio", fake.connections)
        self.assertNotIn("setup-Ufficio-prova", fake.connections)
        self.assertNotIn("setup-Ufficio", [call[2] for call in fake.commands("delete")])

    def test_failed_attempt_on_shared_radio_restores_hotspot(self) -> None:
        fake = FakeNmcli(failing_up={"setup-Ufficio-prova"})
        self.configure(fake)
        self.assertEqual(fake.active, {"wlan0": "Pi Setup AP"})

    def test_failed_attempt_returns_to_the_network_in_use(self) -> None:
        fake = FakeNmcli(
            {"setup-Casa": "Casa"},
            failing_up={"setup-Ufficio-prova"},
            active={"wlan0": "setup-Casa"},
        )
        result = self.configure(fake)

        self.assertFalse(result.success)
        self.assertEqual(fake.active, {"wlan0": "setup-Casa"})
        self.assertIn("collegamento precedente", result.message)

    def test_failed_attempt_on_separate_radio_leaves_hotspot_alone(self) -> None:
        fake = FakeNmcli(failing_up={"setup-Ufficio-prova"}, wifi_devices=("wlan1",))
        result = self.configure(fake, {**PSK_PAYLOAD, "wifi_interface": "wlan1"})

        self.assertFalse(result.success)
        self.assertNotIn("Pi Setup AP", [call[2] for call in fake.commands("up")])

    def test_successful_attempt_replaces_old_profile(self) -> None:
        fake = FakeNmcli({"setup-Ufficio": "Ufficio"})
        result = self.configure(fake)

        self.assertTrue(result.success)
        self.assertEqual(result.connection_name, "setup-Ufficio")
        self.assertEqual(fake.connections, {"setup-Ufficio"})
        self.assertEqual(fake.profiles["setup-Ufficio"]["autoconnect"], "yes")
        # The new profile is activated before the old one is removed.
        order = [call[:3] for call in fake.calls if call[:2] in (["connection", "up"], ["connection", "delete"])]
        self.assertLess(
            order.index(["connection", "up", "setup-Ufficio-prova"]),
            order.index(["connection", "delete", "setup-Ufficio"]),
        )

    def test_similar_ssid_does_not_overwrite_another_network(self) -> None:
        fake = FakeNmcli({"setup-Rete-1": "Rete 1"})
        result = self.configure(fake, {**PSK_PAYLOAD, "ssid": "Rete?1"})

        self.assertTrue(result.success)
        self.assertIn("setup-Rete-1", fake.connections)
        self.assertNotEqual(result.connection_name, "setup-Rete-1")
        self.assertEqual(len(fake.connections), 2)

    def test_network_named_like_a_trial_is_not_deleted(self) -> None:
        fake = FakeNmcli({"setup-Ufficio-prova": "Ufficio-prova"})
        self.configure(fake)
        self.assertEqual(fake.connections, {"setup-Ufficio", "setup-Ufficio-prova"})

    def test_success_reports_limited_connectivity(self) -> None:
        result = self.configure(FakeNmcli(connectivity="connected (local only)"))
        self.assertTrue(result.success)
        self.assertIn("limitata", result.message)

    def test_password_is_never_on_a_command_line_or_in_messages(self) -> None:
        for failing in (set(), {"setup-Ufficio-prova"}):
            fake = FakeNmcli(failing_up=failing)
            result = self.configure(fake)
            arguments = " ".join(argument for call in fake.calls for argument in call)
            self.assertNotIn(PASSWORD, arguments)
            self.assertNotIn("HotspotPass1", arguments)
            self.assertNotIn(PASSWORD, result.message)
            self.assertIn(f"psk={PASSWORD}", fake.keyfiles[0])

    def test_keyfiles_are_readable_only_by_the_owner(self) -> None:
        self.configure(FakeNmcli())
        files = list(self.keyfile_directory.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)

    def test_rejected_keyfile_is_reported_and_removed(self) -> None:
        fake = FakeNmcli(reject_keyfiles=True, wifi_devices=("wlan1",))
        result = self.configure(fake, {**PSK_PAYLOAD, "wifi_interface": "wlan1"})
        self.assertFalse(result.success)
        self.assertIn("non ha accettato", result.message)
        self.assertEqual(list(self.keyfile_directory.iterdir()), [])


class HotspotProfileTests(ServiceTestCase):
    def test_profile_is_installed_once_and_replaces_the_old_one(self) -> None:
        fake = FakeNmcli({"Pi Setup AP": "Pi-Setup"})
        service = self.make_service()
        with patch("services.network_manager.subprocess.run", fake):
            service.ensure_hotspot()
            service.ensure_hotspot()

        self.assertEqual(len(fake.commands("load")), 1)
        self.assertEqual(len(fake.commands("up")), 2)
        self.assertIn(["connection", "delete", "uuid-Pi Setup AP"], fake.calls)

    def test_hotspot_starts_even_if_keyfiles_are_refused(self) -> None:
        fake = FakeNmcli(reject_keyfiles=True)
        with patch("services.network_manager.subprocess.run", fake):
            self.make_service().ensure_hotspot()
        self.assertEqual(fake.active, {"wlan0": "Pi Setup AP"})
        self.assertEqual(fake.profiles["Pi Setup AP"]["802-11-wireless.mode"], "ap")


class UnfinishedTrialTests(ServiceTestCase):
    def test_only_abandoned_trials_are_removed(self) -> None:
        fake = FakeNmcli({"setup-A-prova": "A", "setup-B-prova": "B-prova"})
        fake.profiles["setup-A-prova"]["autoconnect"] = "no"
        with patch("services.network_manager.subprocess.run", fake):
            removed = self.make_service().remove_unfinished_trials()
        self.assertEqual(removed, ["setup-A-prova"])
        self.assertEqual(fake.connections, {"setup-B-prova"})


class ValidationTests(ServiceTestCase):
    def error(self, **changes: str) -> str:
        with patch("services.network_manager.subprocess.run", FakeNmcli()):
            return self.make_service().validate_configuration({**PSK_PAYLOAD, **changes}) or ""

    def test_limits(self) -> None:
        self.assertEqual(self.error(), "")
        self.assertIn("32 caratteri", self.error(ssid="x" * 33))
        self.assertIn("almeno 8", self.error(password="corta"))
        self.assertIn("63 caratteri", self.error(password="x" * 64))
        self.assertEqual(self.error(password="a1" * 32), "")
        self.assertIn("rete temporanea", self.error(ssid="Pi-Setup"))

    def test_missing_certificate_is_explained(self) -> None:
        message = self.error(
            security_mode="enterprise",
            enterprise_eap="peap",
            identity="utente",
            ca_cert="/percorso/inesistente.pem",
        )
        self.assertIn("File non trovato", message)


if __name__ == "__main__":
    unittest.main()
