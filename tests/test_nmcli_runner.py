from __future__ import annotations

import subprocess
import unittest
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import patch

from services.network_manager import NetworkManagerError, NetworkManagerService


def make_service(**overrides: object) -> NetworkManagerService:
    values: dict[str, object] = {
        "client_wifi_interface": "wlan0",
        "hotspot_interface": "wlan0",
        "connection_wait_seconds": 45,
        "nmcli_timeout_seconds": 7,
    }
    values.update(overrides)
    return NetworkManagerService(SimpleNamespace(**values))  # type: ignore[arg-type]


class NmcliRunnerTests(unittest.TestCase):
    def test_timeout_becomes_network_manager_error(self) -> None:
        service = make_service()
        with patch(
            "services.network_manager.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["nmcli"], 45),
        ):
            with self.assertRaises(NetworkManagerError) as raised:
                service._run_nmcli("connection", "up", "setup-Ufficio", timeout=45)

        self.assertIn("45 secondi", str(raised.exception))
        # A traceback in the log must not show the command, with its passwords.
        self.assertTrue(raised.exception.__suppress_context__)

    def test_timeout_is_raised_even_when_check_is_false(self) -> None:
        service = make_service()
        with patch(
            "services.network_manager.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["nmcli"], 7),
        ):
            with self.assertRaises(NetworkManagerError):
                service._run_nmcli("connection", "down", "x", check=False)

    def test_missing_nmcli_becomes_network_manager_error(self) -> None:
        service = make_service()
        with patch(
            "services.network_manager.subprocess.run",
            side_effect=FileNotFoundError("nmcli"),
        ):
            with self.assertRaises(NetworkManagerError):
                service._run_nmcli("radio", "wifi", "on")

    def test_every_call_gets_the_default_timeout(self) -> None:
        service = make_service(nmcli_timeout_seconds=7)
        with patch(
            "services.network_manager.subprocess.run",
            return_value=CompletedProcess(["nmcli"], 0, stdout="", stderr=""),
        ) as run:
            service._run_nmcli("device", "status")

        self.assertEqual(run.call_args.kwargs["timeout"], 7)

    def test_default_timeout_without_config_value(self) -> None:
        service = NetworkManagerService(SimpleNamespace())  # type: ignore[arg-type]
        with patch(
            "services.network_manager.subprocess.run",
            return_value=CompletedProcess(["nmcli"], 0, stdout="", stderr=""),
        ) as run:
            service._run_nmcli("device", "status")

        self.assertEqual(run.call_args.kwargs["timeout"], 20)

    def test_internet_check_timeout_means_no_internet(self) -> None:
        service = make_service()
        with patch(
            "services.network_manager.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["nmcli"], 10),
        ):
            self.assertFalse(service.internet_available())


class SecretRedactionTests(unittest.TestCase):
    def test_password_is_not_in_error_message_or_output(self) -> None:
        service = make_service()
        secret = "Segreta-123!"
        failure = CompletedProcess(
            ["nmcli"],
            2,
            stdout="",
            stderr=f"Error: failed to modify wifi-sec.psk: '{secret}' is not valid.",
        )
        with patch("services.network_manager.subprocess.run", return_value=failure):
            with self.assertRaises(NetworkManagerError) as raised:
                service._run_nmcli(
                    "connection",
                    "modify",
                    "setup-Ufficio",
                    "wifi-sec.key-mgmt",
                    "wpa-psk",
                    "wifi-sec.psk",
                    secret,
                )

        error = raised.exception
        for text in (str(error), error.stderr, error.stdout):
            self.assertNotIn(secret, text)
        self.assertIn("***", error.stderr)

    def test_enterprise_secrets_are_redacted(self) -> None:
        service = make_service()
        failure = CompletedProcess(
            ["nmcli"], 2, stdout="pw1 pw2", stderr="pw1 rejected, pw2 rejected"
        )
        with patch("services.network_manager.subprocess.run", return_value=failure):
            with self.assertRaises(NetworkManagerError) as raised:
                service._run_nmcli(
                    "connection",
                    "modify",
                    "setup-Aziendale",
                    "802-1x.password",
                    "pw1",
                    "802-1x.private-key-password",
                    "pw2",
                )

        self.assertEqual(raised.exception.stderr, "*** rejected, *** rejected")
        self.assertEqual(raised.exception.stdout, "*** ***")

    def test_error_message_does_not_list_command_values(self) -> None:
        service = make_service()
        failure = CompletedProcess(["nmcli"], 2, stdout="", stderr="")
        with patch("services.network_manager.subprocess.run", return_value=failure):
            with self.assertRaises(NetworkManagerError) as raised:
                service._run_nmcli(
                    "connection", "modify", "Pi Setup AP", "wifi-sec.psk", "HotspotPass1"
                )

        self.assertNotIn("HotspotPass1", str(raised.exception))
        self.assertTrue(str(raised.exception).startswith("nmcli connection modify"))


if __name__ == "__main__":
    unittest.main()
