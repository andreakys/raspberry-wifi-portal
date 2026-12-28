"""The pages of the portal, with a simulated network behind them."""

from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

import app as portal
from services.network_manager import ConfigureResult, NetworkManagerError
from services.web_security import LoginThrottle, safe_local_path, secrets_match

STATUS = {
    "hotspot_interface": "wlan0",
    "hotspot_interface_label": "wlan0 - Wi-Fi integrata",
    "hotspot_active": False,
    "hotspot_ssid": "Pi-Setup",
    "portal_address": "192.168.4.1",
    "client_wifi_interface": "wlan0",
    "client_wifi_interface_label": "wlan0 - Wi-Fi integrata",
    "client_wifi_interface_state": "disconnected",
    "wifi_interfaces": [
        {"name": "wlan0", "display_name": "wlan0", "state": "disconnected", "client_selectable": True}
    ],
    "wifi_interface_names": ["wlan0"],
    "wifi_interface_labels": ["wlan0"],
    "wifi_interface_count": 1,
    "device_state": "disconnected",
    "lan_connected": True,
    "board_temperature": {"level": "normal", "display": "50.0 C", "status": "", "guidance": ""},
    "connectivity": "connected",
    "interfaces": [
        {
            "name": "eth0",
            "display_name": "eth0",
            "type": "ethernet",
            "state": "connected",
            "configurable": True,
            "ipv4_addresses": ["192.168.1.9/24"],
            "dns": [],
        }
    ],
    "managed_connections": [{"name": "setup-Casa", "type": "wifi"}],
}
NETWORKS = [{"ssid": "<b>Bar</b>", "security": "WPA2 802.1X", "signal": "70"}]


class RouteTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._states = [
            (state, copy.deepcopy(state))
            for state in (
                portal.provisioning_state,
                portal.recovery_runtime,
                portal.recovery_state,
                portal.wifi_scan_state,
            )
        ]
        self.manager = portal.network_manager
        for name, value in {
            "current_status": copy.deepcopy(STATUS),
            "list_networks": NETWORKS,
            "hotspot_active": False,
            "ensure_hotspot": None,
            "stop_hotspot": None,
        }.items():
            patcher = patch.object(self.manager, name, return_value=value)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        for target, name in ((portal, "Thread"), (portal, "login_throttle")):
            replacement = LoginThrottle() if name == "login_throttle" else None
            patcher = patch.object(target, name, replacement) if replacement else patch.object(target, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.client = portal.app.test_client()

    def tearDown(self) -> None:
        for state, saved in self._states:
            state.clear()
            state.update(saved)

    def sign_in(self) -> None:
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "gettone"

    def post(self, path: str, **data: str):
        return self.client.post(path, data={"csrf_token": "gettone", **data})


class LoginTests(RouteTestCase):
    def login(self, password: str, **options):
        return self.client.post("/login", data={"portal_password": password, **options})

    def test_pages_require_login(self) -> None:
        self.assertEqual(self.client.get("/").status_code, 302)
        self.assertEqual(self.client.get("/documents/diagnostics.txt").status_code, 302)
        self.assertEqual(self.client.get("/api/status").status_code, 401)
        self.assertEqual(self.client.post("/system/reboot").status_code, 302)

    def test_login_and_accented_wrong_password(self) -> None:
        self.assertEqual(self.login("sbagliàta").status_code, 401)
        self.assertEqual(self.login(portal.config.portal_password).status_code, 302)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_too_many_attempts_are_blocked(self) -> None:
        for _ in range(5):
            response = self.login("sbagliata")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.login(portal.config.portal_password).status_code, 429)

    def test_redirect_never_leaves_the_portal(self) -> None:
        for target in ("//evil.example", "/\\evil.example", "https://evil.example"):
            response = self.login(portal.config.portal_password, next=target)
            self.assertEqual(response.headers["Location"], "/")
            self.client.post("/logout")


class ProtectionTests(RouteTestCase):
    def test_form_without_token_is_refused(self) -> None:
        self.sign_in()
        with patch.object(self.manager, "reboot_system") as reboot:
            response = self.client.post("/system/reboot", data={})
        reboot.assert_not_called()
        self.assertEqual(response.status_code, 303)
        self.assertIn("riprova", self.client.get("/").get_data(as_text=True))

    def test_every_form_carries_the_token(self) -> None:
        self.sign_in()
        page = self.client.get("/").get_data(as_text=True)
        self.assertEqual(page.count('value="gettone"'), page.count('method="post"'))

    def test_headers(self) -> None:
        response = self.client.get("/login")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("no-store", response.headers["Cache-Control"])


class PageTests(RouteTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sign_in()

    def test_index_escapes_networks_and_does_not_rescan(self) -> None:
        page = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("<b>Bar</b>", page)
        self.assertIn('data-security="WPA2 802.1X"', page)
        self.assertEqual(self.list_networks.call_args.kwargs, {"rescan": False})

    def test_network_manager_failure_is_a_readable_page(self) -> None:
        self.current_status.side_effect = NetworkManagerError("nmcli: nessuna risposta")
        with patch.object(portal.app.logger, "error"):
            page = self.client.get("/")
            api = self.client.get("/api/status")
        self.assertEqual(page.status_code, 503)
        self.assertIn("nessuna risposta", page.get_data(as_text=True))
        self.assertEqual(api.status_code, 503)
        self.assertEqual(api.get_json()["error"], "network-manager")

    def test_documents(self) -> None:
        for path in ("/access-sheet", "/quick-guide", "/documents/portal-qr.svg",
                     "/documents/access-sheet.pdf", "/documents/quick-guide.pdf", "/api/status"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_diagnostics_hide_passwords_and_survive_a_stuck_network(self) -> None:
        self.current_status.side_effect = NetworkManagerError("bloccato")
        portal.recovery_state["last_error"] = f"errore {portal.config.hotspot_password}"
        with patch("services.diagnostics._run", return_value=portal.config.portal_password):
            text = self.client.get("/documents/diagnostics.txt").get_data(as_text=True)
        self.assertIn("bloccato", text)
        self.assertNotIn(portal.config.hotspot_password, text)
        self.assertNotIn(portal.config.portal_password, text)

    def test_portal_url_includes_a_custom_port(self) -> None:
        with patch.object(portal, "config", portal.config.__class__(port=8080)):
            self.assertEqual(portal._portal_url("192.168.4.1"), "http://192.168.4.1:8080")
        with patch.object(portal, "config", portal.config.__class__(port=80)):
            self.assertEqual(portal._portal_url("192.168.4.1"), "http://192.168.4.1")


class CommandTests(RouteTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sign_in()

    def configure(self, **data: str):
        with patch.object(self.manager, "validate_configuration", return_value=None):
            return self.post(
                "/configure",
                **{"ssid": " Bar ", "wifi_interface": "wlan0", "security_mode": "psk", **data},
            )

    def test_configuration_keeps_password_spaces_and_shows_the_outcome(self) -> None:
        response = self.configure(psk_password=" segreta 1 ", enterprise_password="altra")
        self.assertEqual(response.status_code, 200)
        self.assertIn("/api/provisioning", response.get_data(as_text=True))
        payload = self.Thread.call_args.kwargs["args"][0]
        self.assertEqual((payload["ssid"], payload["password"]), ("Bar", " segreta 1 "))
        self.assertEqual(self.configure().status_code, 409)

        result = ConfigureResult(False, "Rete non trovata.", "setup-Bar", interface="wlan0")
        with (
            patch.object(self.manager, "configure_wifi", return_value=result),
            patch.object(portal.time, "sleep"),
        ):
            portal._apply_configuration(payload)
        self.assertEqual(self.client.get("/api/provisioning").get_json()["state"], "error")
        self.assertIn("Rete non trovata.", self.client.get("/").get_data(as_text=True))

    def test_static_ip_runs_in_background_and_links_the_new_address(self) -> None:
        data = {"interface": "eth0", "ip_mode": "static", "ip_address": "10.0.0.5/24"}
        with patch.object(
            self.manager, "validate_interface_ipv4_configuration", return_value=None
        ):
            response = self.post("/network/ipv4", **data)
        self.assertIn("http://10.0.0.5", response.get_data(as_text=True))
        with (
            patch.object(self.manager, "configure_interface_ipv4", return_value="cavo"),
            patch.object(portal.time, "sleep"),
        ):
            portal._apply_ipv4_configuration(data)
        self.assertIn("10.0.0.5/24 applicato", portal.provisioning_state["message"])

    def test_hotspot_buttons(self) -> None:
        self.assertEqual(self.post("/hotspot/restart").status_code, 303)
        self.ensure_hotspot.assert_called_once()
        self.assertEqual(self.post("/hotspot/stop").status_code, 303)
        self.stop_hotspot.assert_called_once()

    def test_keeping_an_active_hotspot_does_not_restart_it(self) -> None:
        self.hotspot_active.return_value = True
        self.post("/hotspot/restart")
        self.ensure_hotspot.assert_not_called()
        self.assertGreater(portal.recovery_runtime["manual_hotspot_until"], 0)

    def test_hotspot_cannot_be_stopped_without_another_way_in(self) -> None:
        self.current_status.return_value["lan_connected"] = False
        self.assertEqual(self.post("/hotspot/stop").status_code, 409)
        self.stop_hotspot.assert_not_called()

    def test_busy_network_does_not_block_the_page_forever(self) -> None:
        with (
            patch.object(portal, "network_operation_lock") as lock,
            patch.object(portal.app.logger, "error"),
        ):
            lock.acquire.return_value = False
            response = self.post("/hotspot/restart")
        self.assertEqual(response.status_code, 500)
        self.assertIn("in corso", response.get_data(as_text=True))

    def test_delete_connection(self) -> None:
        with patch.object(self.manager, "delete_managed_connection") as delete:
            self.assertEqual(
                self.post("/network/connections/delete", connection_name="setup-Casa").status_code,
                303,
            )
        delete.assert_called_once_with("setup-Casa")


class SecurityHelperTests(unittest.TestCase):
    def test_throttle_unlocks_after_the_wait(self) -> None:
        now = [100.0]
        throttle = LoginThrottle(3, 60, clock=lambda: now[0])
        for _ in range(3):
            throttle.record_failure("a")
        self.assertEqual(throttle.seconds_locked("a"), 60)
        self.assertEqual(throttle.seconds_locked("b"), 0)
        now[0] += 60
        self.assertEqual(throttle.seconds_locked("a"), 0)
        throttle.record_failure("a")
        self.assertEqual(throttle.seconds_locked("a"), 0)

    def test_helpers(self) -> None:
        self.assertTrue(secrets_match("perché", "perché"))
        self.assertFalse(secrets_match("", ""))
        self.assertEqual(safe_local_path("/access-sheet?a=1"), "/access-sheet?a=1")
        self.assertEqual(safe_local_path("/a\nb"), "/")


if __name__ == "__main__":
    unittest.main()
