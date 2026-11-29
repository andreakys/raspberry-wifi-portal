from __future__ import annotations

import copy
import time
import unittest
from unittest.mock import patch

import app as portal
from services.network_manager import NetworkManagerError


class _StopLoop(Exception):
    pass


class AppStateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._provisioning = copy.deepcopy(portal.provisioning_state)
        self._runtime = copy.deepcopy(portal.recovery_runtime)
        self._recovery = copy.deepcopy(portal.recovery_state)

    def tearDown(self) -> None:
        portal.provisioning_state.clear()
        portal.provisioning_state.update(self._provisioning)
        portal.recovery_runtime.clear()
        portal.recovery_runtime.update(self._runtime)
        portal.recovery_state.clear()
        portal.recovery_state.update(self._recovery)


class ProvisioningStateTests(AppStateTestCase):
    def start_provisioning(self) -> None:
        portal.provisioning_state["state"] = "running"
        portal.recovery_runtime["provisioning_started_at"] = time.monotonic()

    def test_unexpected_error_never_leaves_state_running(self) -> None:
        self.start_provisioning()
        with patch.object(
            portal.network_manager, "configure_wifi", side_effect=RuntimeError("boom")
        ), patch.object(portal.app.logger, "exception"):
            portal._apply_configuration({"ssid": "Ufficio"})

        self.assertEqual(portal.provisioning_state["state"], "error")
        self.assertFalse(portal._provisioning_in_progress(time.monotonic()))

    def test_network_manager_error_never_leaves_state_running(self) -> None:
        self.start_provisioning()
        error = NetworkManagerError("nmcli connection up: timeout", stderr="")
        with patch.object(
            portal.network_manager, "configure_wifi", side_effect=error
        ), patch.object(portal.app.logger, "exception"):
            portal._apply_configuration({"ssid": "Ufficio"})

        self.assertEqual(portal.provisioning_state["state"], "error")
        self.assertIn("timeout", portal.provisioning_state["message"])

    def test_stuck_provisioning_stops_blocking_recovery(self) -> None:
        portal.provisioning_state["state"] = "running"
        portal.recovery_runtime["provisioning_started_at"] = (
            time.monotonic() - portal.config.provisioning_max_seconds - 1
        )

        self.assertIsNone(portal._protected_recovery_reason(time.monotonic()))
        self.assertEqual(portal.provisioning_state["state"], "error")

    def test_recent_provisioning_still_protects_recovery(self) -> None:
        self.start_provisioning()
        self.assertEqual(
            portal._protected_recovery_reason(time.monotonic()), "provisioning"
        )

    def test_second_configuration_is_refused_while_one_is_running(self) -> None:
        self.start_provisioning()
        client = portal.app.test_client()
        with client.session_transaction() as session:
            session["authenticated"] = True

        with patch.object(
            portal, "_render_index", return_value=("in corso", 409)
        ) as render, patch.object(portal, "Thread") as thread:
            response = client.post("/configure", data={"ssid": "Ufficio"})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(render.call_args.kwargs["status_code"], 409)
        thread.assert_not_called()


class RecoveryMonitorTests(AppStateTestCase):
    def test_monitor_survives_unexpected_errors_and_feeds_watchdog(self) -> None:
        with patch.object(
            portal, "_run_recovery_cycle", side_effect=ValueError("parse error")
        ), patch.object(
            portal.time, "sleep", side_effect=_StopLoop
        ), patch.object(
            portal.systemd_notify, "ping_watchdog"
        ) as ping, patch.object(portal.app.logger, "exception"):
            with self.assertRaises(_StopLoop):
                portal._run_recovery_monitor()

        self.assertEqual(portal.recovery_state["reason"], "monitor-error")
        ping.assert_called_once()


class HotspotActivityTests(AppStateTestCase):
    def test_request_from_hotspot_marks_portal_in_use(self) -> None:
        portal.recovery_runtime["last_hotspot_request_at"] = None
        client = portal.app.test_client()
        client.get("/login", environ_base={"REMOTE_ADDR": "192.168.4.23"})

        self.assertTrue(portal._hotspot_in_use(time.monotonic()))

    def test_request_from_lan_does_not_mark_portal_in_use(self) -> None:
        portal.recovery_runtime["last_hotspot_request_at"] = None
        client = portal.app.test_client()
        client.get("/login", environ_base={"REMOTE_ADDR": "10.0.0.15"})

        self.assertFalse(portal._hotspot_in_use(time.monotonic()))

    def test_old_activity_expires(self) -> None:
        portal.recovery_runtime["last_hotspot_request_at"] = (
            time.monotonic() - portal.config.hotspot_activity_hold_seconds - 1
        )
        self.assertFalse(portal._hotspot_in_use(time.monotonic()))


if __name__ == "__main__":
    unittest.main()
