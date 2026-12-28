from __future__ import annotations

import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from services.network_manager import NetworkManagerError, NetworkManagerService
from tests.test_configure_wifi import ServiceTestCase
from tests.test_nmcli_output import DEVICE_SHOW


def completed(stdout: str = "", returncode: int = 0, stderr: str = "") -> CompletedProcess[str]:
    return CompletedProcess(["nmcli"], returncode, stdout, stderr)


class InterfaceStatusTests(ServiceTestCase):
    def test_interfaces_come_from_a_single_device_query(self) -> None:
        calls: list[tuple[str, ...]] = []

        def run(*args: str, **_: object) -> CompletedProcess[str]:
            calls.append(args)
            if "device" in args:
                return completed(DEVICE_SHOW)
            return completed("ipv4.method:auto\n802-11-wireless.ssid:Rete: Uno\n")

        service = self.make_service()
        with patch.object(service, "_run_nmcli", side_effect=run):
            ethernet, wifi = service.list_ip_interfaces()

        self.assertEqual(len([call for call in calls if "device" in call]), 1)
        self.assertEqual(len(calls), 3)
        self.assertEqual(ethernet["mac_address"], "CA:C1:05:BC:A2:E6")
        self.assertEqual(ethernet["ipv4_method"], "auto")
        self.assertIsNone(ethernet["ssid"])
        self.assertEqual(wifi["ssid"], "Rete: Uno")
        self.assertTrue(wifi["configurable"])


class StaticIpValidationTests(ServiceTestCase):
    def error(self, address: str, gateway: str = "", dns: str = "") -> str:
        service = self.make_service()
        interfaces = [{"name": "eth0", "configurable": True}]
        with patch.object(service, "list_ip_interfaces", return_value=interfaces):
            return (
                service.validate_interface_ipv4_configuration(
                    {
                        "interface": "eth0",
                        "ip_mode": "static",
                        "ip_address": address,
                        "gateway": gateway,
                        "dns": dns,
                    }
                )
                or ""
            )

    def test_valid_settings(self) -> None:
        self.assertEqual(self.error("192.168.1.50/24", "192.168.1.1", "1.1.1.1; 8.8.8.8"), "")
        self.assertEqual(self.error("192.168.1.50/24"), "")

    def test_wrong_settings_are_explained(self) -> None:
        self.assertIn("prefisso", self.error("192.168.1.50"))
        self.assertIn("/30", self.error("192.168.1.50/32"))
        self.assertIn("riservato", self.error("192.168.1.0/24"))
        self.assertIn("riservato", self.error("192.168.1.255/24"))
        self.assertIn("non appartiene", self.error("192.168.1.50/24", "192.168.2.1"))
        self.assertIn("coincidere", self.error("192.168.1.50/24", "192.168.1.50"))
        self.assertIn("1.1.1.x", self.error("192.168.1.50/24", dns="8.8.8.8 1.1.1.x"))


class StaticIpRollbackTests(ServiceTestCase):
    PAYLOAD = {
        "interface": "eth0",
        "ip_mode": "static",
        "ip_address": "10.0.0.5/24",
        "gateway": "10.0.0.1",
        "dns": "",
    }

    def run_with(self, service: NetworkManagerService, up_results: list[int]) -> list[tuple[str, ...]]:
        calls: list[tuple[str, ...]] = []

        def run(*args: str, **_: object) -> CompletedProcess[str]:
            calls.append(args)
            if args[:2] == ("connection", "up") and up_results.pop(0):
                raise NetworkManagerError("nmcli connection up: comando non riuscito.", stderr="boom")
            if "show" in args:
                return completed(
                    "ipv4.method:manual\nipv4.addresses:192.168.1.9/24\n"
                    "ipv4.gateway:192.168.1.1\nipv4.dns:1.1.1.1\nconnection.autoconnect:yes\n"
                )
            return completed()

        with (
            patch.object(service, "validate_interface_ipv4_configuration", return_value=None),
            patch.object(service, "_connection_for_interface", return_value=("cavo", False)),
            patch.object(service, "_run_nmcli", side_effect=run),
        ):
            service.configure_interface_ipv4(self.PAYLOAD)
        return calls

    def test_success_keeps_the_new_settings(self) -> None:
        calls = self.run_with(self.make_service(), [0])
        self.assertEqual(len([call for call in calls if call[1] == "modify"]), 1)

    def test_failure_restores_the_previous_settings(self) -> None:
        service = self.make_service()
        with patch.object(
            service, "_apply_connection_settings", wraps=service._apply_connection_settings
        ) as apply, self.assertRaises(NetworkManagerError) as raised:
            self.run_with(service, [1, 0])

        self.assertIn("ripristinata", str(raised.exception))
        self.assertIn("boom", str(raised.exception))
        self.assertEqual(apply.call_args.args[2]["ipv4.addresses"], "192.168.1.9/24")
        self.assertEqual(apply.call_args.args[2]["ipv4.method"], "manual")


if __name__ == "__main__":
    unittest.main()
