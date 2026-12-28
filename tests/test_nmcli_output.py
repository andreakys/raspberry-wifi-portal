from __future__ import annotations

import unittest

from services.nm_keyfile import client_keyfile, escape_value
from services.nmcli_output import (
    normalize_mac_address,
    parse_device_state,
    parse_devices,
    split_terse,
)

# Captured from NetworkManager 1.46, with a second radio block added by hand.
DEVICE_SHOW = """GENERAL.DEVICE:eth0
GENERAL.TYPE:ethernet
GENERAL.HWADDR:ca:c1:05:bc:a2:e6
GENERAL.STATE:100 (connected)
GENERAL.CONNECTION:cavo: a:b
IP4.ADDRESS[1]:10.9.0.2/24
IP4.ADDRESS[2]:10.9.0.3/24
IP4.GATEWAY:10.9.0.1
IP4.DNS[1]:1.1.1.1
IP4.DNS[2]:8.8.8.8

GENERAL.DEVICE:wlan0
GENERAL.TYPE:wifi
GENERAL.HWADDR:(unknown)
GENERAL.STATE:70 (connecting (getting IP configuration))
GENERAL.CONNECTION:setup-Ufficio
IP4.GATEWAY:
"""


class NmcliOutputTests(unittest.TestCase):
    def test_terse_fields_keep_escaped_colons(self) -> None:
        self.assertEqual(
            split_terse(r"eth0:connected:cavo\: a\:b\\"), ["eth0", "connected", "cavo: a:b\\"]
        )

    def test_device_states(self) -> None:
        for text, expected in {
            "100 (connected)": "connected",
            "100 (connected (externally))": "connected",
            "connected (externally)": "connected",
            "connecting (getting IP configuration)": "connecting",
            "60 (connecting (need authentication))": "connecting",
            "30 (disconnected)": "disconnected",
            "120 (connection failed)": "failed",
            "connection failed": "failed",
            "unavailable": "unavailable",
            "": "unknown",
        }.items():
            self.assertEqual(parse_device_state(text), expected, text)

    def test_devices(self) -> None:
        ethernet, wifi = parse_devices(DEVICE_SHOW)
        self.assertEqual(ethernet["connection"], "cavo: a:b")
        self.assertEqual(ethernet["ipv4_addresses"], ["10.9.0.2/24", "10.9.0.3/24"])
        self.assertEqual(ethernet["dns"], ["1.1.1.1", "8.8.8.8"])
        self.assertEqual(ethernet["mac_address"], "CA:C1:05:BC:A2:E6")
        self.assertEqual(wifi["state"], "connecting")
        self.assertIsNone(wifi["gateway"])
        self.assertIsNone(wifi["mac_address"])

    def test_mac_address(self) -> None:
        self.assertEqual(normalize_mac_address(r"dc\:a6\:32\:01\:02\:03"), "DC:A6:32:01:02:03")
        self.assertIsNone(normalize_mac_address("not-a-mac"))


class KeyfileTests(unittest.TestCase):
    def test_escaping(self) -> None:
        self.assertEqual(escape_value(r" a\b "), r"\sa\\b\s")
        self.assertEqual(escape_value("a\nb"), r"a\nb")
        self.assertEqual(escape_value(" "), r"\s")

    def test_newline_cannot_add_settings(self) -> None:
        text = client_keyfile(
            name="setup-x",
            uuid="u",
            interface="wlan0",
            payload={"ssid": "x", "security_mode": "psk", "password": "abc\n[ipv4]\nmethod=manual"},
        )
        self.assertEqual(text.count("\n[ipv4]\n"), 1)

    def test_enterprise_profile(self) -> None:
        text = client_keyfile(
            name="setup-x",
            uuid="u",
            interface="wlan0",
            payload={
                "ssid": "x",
                "security_mode": "enterprise",
                "enterprise_eap": "TTLS",
                "identity": "utente@azienda.it",
                "password": "segreta",
                "phase2_auth": "pap",
            },
        )
        for line in ("key-mgmt=wpa-eap", "eap=ttls;", "phase2-auth=pap", "password=segreta"):
            self.assertIn(line, text)
        self.assertNotIn("ca-cert", text)


if __name__ == "__main__":
    unittest.main()
