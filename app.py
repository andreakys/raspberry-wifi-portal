from __future__ import annotations

import ipaddress
import logging
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
from threading import Lock, RLock, Thread

from flask import (
    Flask,
    Response,
    flash,
    get_flashed_messages,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

from config import load_config
from services.hotspot_recovery import (
    RecoveryDecision,
    RecoveryObservation,
    RecoveryTimings,
    decide_hotspot_recovery,
)
from services.diagnostics import build_diagnostics
from services.network_manager import NetworkManagerError, NetworkManagerService
from services.network_status_tcp import NetworkStatusTcpServer, build_network_status_line
from services import systemd_notify
from services.scan_policy import (
    can_pause_hotspot_without_losing_page,
    hotspot_blocks_scan,
)
from services.user_documents import (
    build_access_sheet_pdf,
    build_portal_qr_svg,
    build_quick_guide_pdf,
)
from services.web_security import LoginThrottle, safe_local_path, secrets_match

config = load_config()
network_manager = NetworkManagerService(config)
app = Flask(__name__)
app.secret_key = config.portal_session_secret
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=config.session_hours),
    MAX_CONTENT_LENGTH=64 * 1024,
)
login_throttle = LoginThrottle()
# How long a request waits for another network operation before giving up.
USER_OPERATION_WAIT_SECONDS = 20
# "kind" tells whether the operation is a Wi-Fi setup or an IPv4 change.
provisioning_state = {
    "state": "idle",
    "kind": None,
    "message": "Nessuna configurazione in corso.",
    "connection_name": None,
    "connectivity": None,
    "interface": None,
    "finished_at": None,
}
provisioning_lock = Lock()
recovery_state = {
    "state": "starting",
    "message": "Monitoraggio rete in avvio.",
    "reason": None,
    "seconds_without_network": 0,
    "hotspot_reactivation_count": 0,
    "hotspot_active": False,
    "next_action": None,
    "seconds_until_action": None,
    "last_transition_at": None,
    "last_error": None,
}
recovery_lock = Lock()
scan_lock = Lock()
network_operation_lock = RLock()
recovery_runtime = {
    "suspend_until": 0.0,
    "manual_hotspot_until": 0.0,
    "no_access_since": None,
    "last_client_connection": None,
    "last_access_kind": None,
    "wifi_healthy_since": None,
    "lan_connected_since": None,
    "hotspot_active_since": None,
    "last_client_retry_at": None,
    "last_hotspot_request_at": None,
    "provisioning_started_at": None,
    # Changes with every operation requested by a person: a decision taken by
    # the monitor before or during that operation is outdated and is dropped.
    "user_operations": 0,
}
recovery_timings = RecoveryTimings(
    wifi_client_stable_seconds=config.wifi_client_stable_seconds,
    lan_stable_seconds=config.lan_stable_seconds,
    no_access_hotspot_delay_seconds=config.no_access_hotspot_delay_seconds,
    hotspot_client_retry_interval_seconds=config.hotspot_client_retry_interval_seconds,
    hotspot_minimum_up_seconds=config.hotspot_minimum_up_seconds,
    boot_connection_grace_seconds=config.boot_connection_grace_seconds,
    reconnect_grace_seconds=config.reconnect_grace_seconds,
    disconnect_hotspot_threshold_seconds=config.disconnect_hotspot_threshold_seconds,
)
wifi_scan_state = {
    "state": "idle",
    "message": "Nessuna scansione avviata.",
    "networks": [],
    "started_at": None,
    "completed_at": None,
    "last_error": None,
}


ITALIAN_LABELS = {
    "connected": "connessa",
    "connecting": "in collegamento",
    "disconnected": "non connessa",
    "unavailable": "non disponibile",
    "unmanaged": "non gestita",
    "deactivating": "in chiusura",
    "failed": "errore",
    "unknown": "sconosciuto",
    "auto": "DHCP",
    "manual": "statico",
    "shared": "hotspot",
}
CONNECTIVITY_LABELS = {
    "connected": "Completa",
    "connected (site only)": "Limitata (senza Internet)",
    "connected (local only)": "Solo rete locale",
    "connecting": "In collegamento",
    "disconnected": "Assente",
}


@app.template_filter("italiano")
def italian_label(value: object) -> str:
    """Translate NetworkManager words for the pages; the API keeps them as is."""
    return ITALIAN_LABELS.get(str(value), str(value or ""))


@app.template_filter("connettivita")
def connectivity_label(value: object) -> str:
    return CONNECTIVITY_LABELS.get(str(value), str(value or "n/d"))


def _company_details() -> dict[str, str]:
    return {
        "name": config.company_name,
        "address": config.company_address,
        "registration": config.company_registration,
        "email": config.company_email,
    }


@app.context_processor
def inject_company_details() -> dict[str, object]:
    return {"company": _company_details()}


def _portal_url(address: str) -> str:
    port = "" if config.port == 80 else f":{config.port}"
    return f"http://{address}{port}"


def _csrf_token() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(24)
    return str(session["csrf_token"])


@app.context_processor
def inject_csrf_token() -> dict[str, object]:
    return {"csrf_token": _csrf_token}


@contextmanager
def _user_operation(timeout: float = -1) -> Iterator[None]:
    """Run a network change asked by a person, one at a time."""
    if not network_operation_lock.acquire(timeout=timeout):
        raise NetworkManagerError(
            "Un'altra operazione di rete e' in corso: riprova tra qualche secondo."
        )
    try:
        # Counted at both ends: what the monitor reads halfway is outdated too.
        recovery_runtime["user_operations"] += 1
        yield
    finally:
        recovery_runtime["user_operations"] += 1
        network_operation_lock.release()


def _access_sheet(status: dict[str, object]) -> dict[str, object]:
    portal_url = _portal_url(str(status["portal_address"]))
    interfaces = status.get("interfaces", [])
    if not isinstance(interfaces, list):
        interfaces = []

    return {
        "portal_url": portal_url,
        "hotspot_ssid": config.hotspot_ssid,
        "hotspot_password": config.hotspot_password,
        "portal_password": config.portal_password,
        "portal_title": config.portal_title,
        "company": _company_details(),
        "network_interfaces": [
            {
                "name": interface.get("name", ""),
                "display_name": interface.get("display_name", ""),
                "type": interface.get("type", ""),
                "mac_address": interface.get("mac_address"),
            }
            for interface in interfaces
            if isinstance(interface, dict)
        ],
    }


def _request_from_hotspot_network() -> bool:
    remote_addr = request.remote_addr or ""
    try:
        client_address = ipaddress.ip_address(remote_addr)
        hotspot_network = ipaddress.ip_network(config.hotspot_address, strict=False)
    except ValueError:
        return False
    return client_address in hotspot_network


def _can_scan_without_losing_page(status: dict[str, object]) -> bool:
    return can_pause_hotspot_without_losing_page(
        status, _request_from_hotspot_network()
    )


def _networks_are_only_hotspot(networks: list[dict[str, str]]) -> bool:
    visible_ssids = {network.get("ssid", "") for network in networks if network.get("ssid")}
    return not visible_ssids or visible_ssids == {config.hotspot_ssid}


def _scan_state_snapshot() -> dict[str, object]:
    with scan_lock:
        return {
            **wifi_scan_state,
            "networks": list(wifi_scan_state["networks"]),
        }


def _set_scan_state(**updates: object) -> None:
    with scan_lock:
        wifi_scan_state.update(updates)


def _choose_visible_networks(live_networks: list[dict[str, str]], scan_limited: bool) -> list[dict[str, str]]:
    scan_state = _scan_state_snapshot()
    cached_networks = scan_state.get("networks", [])
    if (
        scan_limited
        and scan_state.get("state") == "completed"
        and isinstance(cached_networks, list)
        and cached_networks
        and _networks_are_only_hotspot(live_networks)
    ):
        return cached_networks
    return live_networks


def _begin_scan() -> bool:
    """Mark a full scan as running; False when one is already in progress."""
    with scan_lock:
        if wifi_scan_state["state"] == "running":
            return False
        wifi_scan_state.update(
            state="running",
            message=(
                "Scansione reti in corso: l'hotspot viene spento per pochi secondi "
                "e verra' riattivato automaticamente."
            ),
            started_at=int(time.time()),
            completed_at=None,
            last_error=None,
        )
    return True


def _run_full_wifi_scan_cycle(wifi_interface: str) -> None:
    _pause_hotspot_recovery(config.hotspot_cooldown_seconds, "manual-full-scan")
    try:
        # Leave the browser the time to receive the answer before Pi-Setup drops.
        time.sleep(2)
        visible_networks = _scan_networks_with_hotspot_paused(wifi_interface)
    except Exception as error:  # noqa: BLE001 - a scan left "running" would block recovery
        app.logger.exception("Scansione Wi-Fi non riuscita")
        _set_scan_state(
            state="error",
            message="Scansione non riuscita; hotspot riattivato se possibile.",
            completed_at=int(time.time()),
            last_error=getattr(error, "detail", str(error)),
        )
        return
    _set_scan_state(
        state="completed",
        message=f"Scansione terminata: {len(visible_networks)} reti trovate.",
        networks=visible_networks,
        completed_at=int(time.time()),
        last_error=None,
    )


def _scan_networks_with_hotspot_paused(wifi_interface: str | None = None) -> list[dict[str, str]]:
    with _user_operation():
        hotspot_was_active = network_manager.hotspot_active()
        try:
            if hotspot_was_active:
                network_manager.stop_hotspot()
                time.sleep(3)
            network_manager.ensure_wifi_enabled()
            networks = network_manager.list_networks(wifi_interface)
        except BaseException:
            if hotspot_was_active:
                try:
                    network_manager.ensure_hotspot()
                except NetworkManagerError as error:
                    app.logger.warning("Pi-Setup non riattivato: %s", error.detail)
            raise
        if hotspot_was_active:
            try:
                network_manager.ensure_hotspot()
            except NetworkManagerError as error:
                # Keep the list just found: the monitor will retry the hotspot.
                app.logger.warning("Pi-Setup non riattivato: %s", error.detail)
        return [
            network for network in networks if network.get("ssid") != config.hotspot_ssid
        ]


def _is_authenticated() -> bool:
    return bool(session.get("authenticated"))


def _safe_next(default: str = "/") -> str:
    return safe_local_path(request.values.get("next", default), default)


@app.before_request
def record_hotspot_activity():
    if _request_from_hotspot_network():
        recovery_runtime["last_hotspot_request_at"] = time.monotonic()


@app.before_request
def require_portal_login():
    if request.endpoint in {"login", "login_submit", "static"}:
        return None

    if _is_authenticated():
        return None

    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "login-required"}), 401

    return redirect(url_for("login", next=request.full_path if request.query_string else request.path))


@app.before_request
def check_csrf_token():
    if request.method != "POST" or request.endpoint in {None, "login_submit"}:
        return None
    # Another site can send a form, not JSON: the browser would ask us first.
    if request.is_json:
        return None
    if secrets_match(request.form.get("csrf_token", ""), str(session.get("csrf_token", ""))):
        return None
    flash("La pagina era scaduta e il comando non e' stato eseguito: riprova.", "error")
    return redirect(url_for("index"), code=303)


@app.after_request
def add_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.endpoint != "static":
        # Pages contain passwords and live data.
        response.headers["Cache-Control"] = "private, no-store"
    return response


@app.errorhandler(NetworkManagerError)
def network_manager_unavailable(error: NetworkManagerError):
    app.logger.error("Richiesta non completata: %s", error.detail)
    if request.is_json or request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "network-manager", "message": error.detail}), 503
    return (
        _render_status_page(
            title="Rete non disponibile",
            eyebrow="Errore",
            message=(
                "NetworkManager, il programma che gestisce la rete, non ha risposto "
                "correttamente. Riprova tra un minuto."
            ),
            detail=error.detail,
        ),
        503,
    )


def _render_status_page(
    *,
    title: str,
    message: str,
    eyebrow: str = "Esito configurazione",
    **context: object,
) -> str:
    return render_template(
        "status.html",
        page_title=config.portal_title,
        app_version=config.app_version,
        hotspot_ssid=config.hotspot_ssid,
        status_title=title,
        status_eyebrow=eyebrow,
        message=message,
        **context,
    )


def _back_to_index(message: str):
    """Answer a successful POST so that reloading the page does not repeat it."""
    flash(message, "success")
    return redirect(url_for("index"), code=303)


def _set_recovery_state(**updates: object) -> None:
    with recovery_lock:
        transition_changed = (
            updates.get("state", recovery_state["state"]) != recovery_state["state"]
            or updates.get("reason", recovery_state["reason"]) != recovery_state["reason"]
        )
        recovery_state.update(updates)
        if transition_changed or recovery_state["last_transition_at"] is None:
            recovery_state["last_transition_at"] = int(time.time())
        message = recovery_state["message"]
        last_error = recovery_state["last_error"]
    if transition_changed:
        app.logger.info(
            "Gestione automatica: %s%s",
            message,
            f" Dettaglio: {last_error}" if last_error else "",
        )


def _recovery_state_snapshot() -> dict[str, object]:
    with recovery_lock:
        return dict(recovery_state)


def _pause_hotspot_recovery(seconds: int, reason: str) -> None:
    recovery_runtime["suspend_until"] = max(recovery_runtime["suspend_until"], time.monotonic() + seconds)
    _set_recovery_state(
        state="cooldown",
        reason=reason,
        message=f"Recovery hotspot sospeso per {seconds} secondi.",
        next_action=None,
        seconds_until_action=seconds,
    )


def _bootstrap_network_manager() -> None:
    try:
        network_manager.ensure_wifi_enabled()
    except NetworkManagerError:
        _set_recovery_state(
            state="warning",
            reason="wifi-enable-failed",
            message="Impossibile attivare subito il Wi-Fi; il monitor continuera' a riprovare.",
        )
        return

    try:
        removed_trials = network_manager.remove_unfinished_trials()
        if removed_trials:
            app.logger.info(
                "Rimossi profili di prova interrotti: %s", ", ".join(removed_trials)
            )
        migrated_connections = network_manager.apply_client_interface_policy()
        if migrated_connections:
            app.logger.info(
                "Profili Wi-Fi associati automaticamente alla radio client: %s",
                ", ".join(migrated_connections),
            )
    except NetworkManagerError as error:
        detail = error.detail
        app.logger.warning(
            "Associazione automatica dei profili Wi-Fi alla radio client non riuscita: %s",
            detail,
        )

    try:
        # Apply a name or password changed in portal.env since the last start.
        if network_manager.hotspot_active():
            network_manager.ensure_hotspot()
    except NetworkManagerError as error:
        app.logger.warning("Aggiornamento di Pi-Setup non riuscito: %s", error.detail)


def _render_index(
    error_message: str | None = None,
    network_message: str | None = None,
    network_error: str | None = None,
    status_code: int = 200,
):
    status = network_manager.current_status()
    for category, message in get_flashed_messages(with_categories=True):
        if category == "error":
            network_error = network_error or message
        else:
            network_message = network_message or message
    try:
        # Known results only: a new scan takes seconds and has its own button.
        live_networks = network_manager.list_networks(rescan=False)
    except NetworkManagerError:
        live_networks = []
    scan_limited = hotspot_blocks_scan(status)
    scan_can_pause_safely = _can_scan_without_losing_page(status)
    networks = _choose_visible_networks(live_networks, scan_limited)
    return (
        render_template(
            "index.html",
            page_title=config.portal_title,
            app_version=config.app_version,
            hotspot_ssid=config.hotspot_ssid,
            portal_address=status["portal_address"],
            status=status,
            networks=networks,
            scan_limited=scan_limited,
            scan_can_pause_safely=scan_can_pause_safely,
            request_via_hotspot=_request_from_hotspot_network(),
            full_scan=_scan_state_snapshot(),
            recovery=_recovery_state_snapshot(),
            provisioning=_provisioning_snapshot(),
            portal_location=_portal_url(str(status["portal_address"])).removeprefix("http://"),
            manual_hotspot_minutes=max(
                1, config.manual_hotspot_hold_seconds // 60
            ),
            access_sheet=_access_sheet(status),
            error_message=error_message,
            network_message=network_message,
            network_error=network_error,
        ),
        status_code,
    )


def _provisioning_snapshot() -> dict[str, object]:
    with provisioning_lock:
        return dict(provisioning_state)


def _begin_provisioning(kind: str, message: str, interface: str) -> bool:
    """Reserve the single configuration slot; False when it is taken."""
    now = time.monotonic()
    with provisioning_lock:
        if _provisioning_in_progress(now):
            return False
        recovery_runtime["provisioning_started_at"] = now
        provisioning_state.update(
            state="running",
            kind=kind,
            message=message,
            connection_name=None,
            connectivity=None,
            interface=interface,
            finished_at=None,
        )
    return True


def _finish_provisioning(success: bool, message: str, **details: object) -> None:
    with provisioning_lock:
        recovery_runtime["provisioning_started_at"] = None
        provisioning_state.update(
            state="success" if success else "error",
            message=message,
            connection_name=details.get("connection_name"),
            connectivity=details.get("connectivity"),
            finished_at=int(time.time()),
        )
    app.logger.info("Configurazione %s: %s", "riuscita" if success else "non riuscita", message)
    if success:
        recovery_runtime["suspend_until"] = time.monotonic()
    else:
        _pause_hotspot_recovery(
            config.hotspot_cooldown_seconds,
            "post-provisioning-error",
        )


def _apply_configuration(payload: dict[str, str]) -> None:
    try:
        # Leave the browser the time to receive the answer before Pi-Setup drops.
        time.sleep(1)
        with _user_operation():
            result = network_manager.configure_wifi(payload)
    except Exception as error:  # noqa: BLE001 - the state must never stay "running"
        app.logger.exception("Configurazione Wi-Fi interrotta da un errore imprevisto")
        detail = getattr(error, "detail", "") or str(error) or "errore imprevisto."
        _finish_provisioning(False, f"Configurazione non completata: {detail}")
        return
    _finish_provisioning(
        result.success,
        result.message,
        connection_name=result.connection_name,
        connectivity=result.connectivity,
    )


def _apply_ipv4_configuration(payload: dict[str, str]) -> None:
    interface = payload.get("interface", "")
    try:
        time.sleep(1)
        with _user_operation():
            connection_name = network_manager.configure_interface_ipv4(payload)
    except NetworkManagerError as error:
        _finish_provisioning(False, error.detail)
        return
    except Exception as error:  # noqa: BLE001 - the state must never stay "running"
        app.logger.exception("Configurazione IPv4 interrotta da un errore imprevisto")
        _finish_provisioning(False, f"Configurazione non completata: {error}")
        return
    if payload.get("ip_mode", "").lower() == "dhcp":
        message = f"DHCP applicato a {interface}."
    else:
        message = f"Indirizzo {payload.get('ip_address')} applicato a {interface}."
    _finish_provisioning(True, message, connection_name=connection_name)


def _wifi_client_is_healthy(status: dict[str, object]) -> bool:
    return bool(status.get("active_client_connection")) and (
        status.get("device_state") == "connected"
    )


def _network_is_recovering(status: dict[str, object]) -> bool:
    return status.get("device_state") == "connecting"


def _elapsed_seconds(started_at: object, now: float) -> int:
    if not isinstance(started_at, (int, float)):
        return 0
    return max(0, int(now - float(started_at)))


def _update_recovery_runtime(status: dict[str, object], now: float) -> None:
    wifi_client_healthy = _wifi_client_is_healthy(status)
    lan_connected = bool(status.get("lan_connected"))
    hotspot_active = bool(status.get("hotspot_active"))

    if wifi_client_healthy:
        if recovery_runtime["wifi_healthy_since"] is None:
            recovery_runtime["wifi_healthy_since"] = now
        recovery_runtime["last_client_connection"] = status.get(
            "active_client_connection"
        )
        recovery_runtime["last_access_kind"] = "wifi"
    else:
        recovery_runtime["wifi_healthy_since"] = None

    if lan_connected:
        if recovery_runtime["lan_connected_since"] is None:
            recovery_runtime["lan_connected_since"] = now
        if not wifi_client_healthy:
            recovery_runtime["last_access_kind"] = "lan"
    else:
        recovery_runtime["lan_connected_since"] = None

    if wifi_client_healthy or lan_connected:
        recovery_runtime["no_access_since"] = None
    elif recovery_runtime["no_access_since"] is None:
        recovery_runtime["no_access_since"] = now

    if hotspot_active:
        if recovery_runtime["hotspot_active_since"] is None:
            recovery_runtime["hotspot_active_since"] = now
    else:
        recovery_runtime["hotspot_active_since"] = None


def _provisioning_in_progress(now: float) -> bool:
    if provisioning_state["state"] != "running":
        return False
    started_at = recovery_runtime["provisioning_started_at"]
    if not isinstance(started_at, (int, float)):
        return True
    if now - float(started_at) <= config.provisioning_max_seconds:
        return True
    # Safety net: a provisioning attempt can never block recovery forever.
    provisioning_state["state"] = "error"
    provisioning_state["message"] = (
        "Configurazione non conclusa entro il tempo massimo: "
        "la gestione automatica dell'hotspot e' stata ripristinata."
    )
    recovery_runtime["provisioning_started_at"] = None
    return False


def _hotspot_in_use(now: float) -> bool:
    last_request = recovery_runtime["last_hotspot_request_at"]
    if not isinstance(last_request, (int, float)):
        return False
    return now - float(last_request) < config.hotspot_activity_hold_seconds


def _protected_recovery_reason(now: float) -> str | None:
    if _provisioning_in_progress(now):
        return "provisioning"
    if _scan_state_snapshot().get("state") == "running":
        return "wifi-scan"
    if now < float(recovery_runtime["suspend_until"]):
        return "cooldown"
    return None


def _recovery_observation(
    status: dict[str, object],
    now: float,
) -> RecoveryObservation:
    last_retry_at = recovery_runtime["last_client_retry_at"]
    return RecoveryObservation(
        hotspot_active=bool(status.get("hotspot_active")),
        wifi_client_healthy=_wifi_client_is_healthy(status),
        lan_connected=bool(status.get("lan_connected")),
        has_separate_wifi_interfaces=bool(
            status.get("has_separate_wifi_interfaces")
        ),
        managed_wifi_client_configured=bool(
            status.get("managed_wifi_client_configured")
        ),
        network_recovering=_network_is_recovering(status),
        hotspot_active_for=_elapsed_seconds(
            recovery_runtime["hotspot_active_since"], now
        ),
        wifi_client_stable_for=_elapsed_seconds(
            recovery_runtime["wifi_healthy_since"], now
        ),
        lan_stable_for=_elapsed_seconds(
            recovery_runtime["lan_connected_since"], now
        ),
        no_access_for=_elapsed_seconds(
            recovery_runtime["no_access_since"], now
        ),
        seconds_since_client_retry=(
            _elapsed_seconds(last_retry_at, now)
            if isinstance(last_retry_at, (int, float))
            else None
        ),
        last_access_kind=(
            str(recovery_runtime["last_access_kind"])
            if recovery_runtime["last_access_kind"]
            else None
        ),
        manual_hold_remaining=max(
            0,
            int(float(recovery_runtime["manual_hotspot_until"]) - now),
        ),
        protected_reason=_protected_recovery_reason(now),
        hotspot_in_use=_hotspot_in_use(now),
    )


def _pending_action(decision: RecoveryDecision) -> str | None:
    if decision.state in {"wifi-stabilizing", "lan-stabilizing"}:
        return "stop-hotspot"
    if decision.state == "waiting-hotspot":
        return "start-hotspot"
    if decision.reason == "single-radio-retry-wait":
        return "retry-client"
    return None


def _publish_recovery_decision(
    decision: RecoveryDecision,
    observation: RecoveryObservation,
) -> None:
    state = decision.state
    _set_recovery_state(
        state=state,
        reason=decision.reason,
        message=decision.message,
        seconds_without_network=observation.no_access_for,
        hotspot_active=observation.hotspot_active,
        next_action=(
            decision.action
            if decision.action != "none"
            else _pending_action(decision)
        ),
        seconds_until_action=decision.seconds_until_action,
        last_error=None,
    )


def _start_hotspot_automatically(now: float) -> None:
    with network_operation_lock:
        network_manager.ensure_hotspot()
    recovery_runtime["hotspot_active_since"] = now
    recovery_runtime["manual_hotspot_until"] = 0.0
    _set_recovery_state(
        state="hotspot-reactivated",
        reason="no-alternate-access",
        message="Pi-Setup attivato automaticamente: nessun accesso alternativo disponibile.",
        seconds_without_network=0,
        hotspot_active=True,
        next_action=None,
        seconds_until_action=None,
        hotspot_reactivation_count=int(
            recovery_state["hotspot_reactivation_count"]
        )
        + 1,
        last_error=None,
    )


def _stop_hotspot_for_stable_access(
    status: dict[str, object],
    reason: str,
) -> None:
    reconnected_profile: str | None = None
    with network_operation_lock:
        network_manager.stop_hotspot()
        if (
            not _wifi_client_is_healthy(status)
            and bool(status.get("managed_wifi_client_configured"))
        ):
            reconnected_profile = network_manager.reconnect_managed_wifi(
                str(status.get("client_wifi_interface") or config.client_wifi_interface),
                preferred_connection=(
                    str(recovery_runtime["last_client_connection"])
                    if recovery_runtime["last_client_connection"]
                    else None
                ),
            )

    recovery_runtime["hotspot_active_since"] = None
    recovery_runtime["manual_hotspot_until"] = 0.0
    message = "Pi-Setup spento automaticamente: collegamento alternativo stabile."
    if reconnected_profile:
        message += f" Riconnesso il profilo {reconnected_profile}."
    _set_recovery_state(
        state="hotspot-stopped",
        reason=reason,
        message=message,
        hotspot_active=False,
        next_action=None,
        seconds_until_action=None,
        last_error=None,
    )


def _retry_single_radio_client(status: dict[str, object], now: float) -> None:
    recovery_runtime["last_client_retry_at"] = now
    _set_recovery_state(
        state="retrying-client",
        reason="single-radio-client-retry",
        message="Pi-Setup sospeso brevemente: tentativo di connessione Wi-Fi salvata.",
        hotspot_active=False,
        next_action=None,
        seconds_until_action=None,
        last_error=None,
    )

    connection_name: str | None = None
    retry_error: NetworkManagerError | None = None
    with network_operation_lock:
        try:
            network_manager.stop_hotspot()
            recovery_runtime["hotspot_active_since"] = None
            connection_name = network_manager.reconnect_managed_wifi(
                str(status.get("client_wifi_interface") or config.client_wifi_interface),
                preferred_connection=(
                    str(recovery_runtime["last_client_connection"])
                    if recovery_runtime["last_client_connection"]
                    else None
                ),
            )
        except NetworkManagerError as error:
            retry_error = error

        if connection_name is None:
            network_manager.ensure_hotspot()

    if connection_name:
        recovered_at = time.monotonic()
        recovery_runtime["wifi_healthy_since"] = recovered_at
        recovery_runtime["last_client_connection"] = connection_name
        recovery_runtime["last_access_kind"] = "wifi"
        recovery_runtime["no_access_since"] = None
        _set_recovery_state(
            state="client-recovered",
            reason="single-radio-client-recovered",
            message=f"Connessione Wi-Fi ripristinata con il profilo {connection_name}.",
            hotspot_active=False,
            next_action=None,
            seconds_until_action=None,
            last_error=None,
        )
        return

    recovery_runtime["hotspot_active_since"] = time.monotonic()
    detail = ""
    if retry_error:
        detail = retry_error.detail
    _set_recovery_state(
        state="hotspot-restored",
        reason="single-radio-client-retry-failed",
        message="Rete salvata non disponibile: Pi-Setup e' stato riattivato.",
        hotspot_active=True,
        next_action="retry-client",
        seconds_until_action=config.hotspot_client_retry_interval_seconds,
        last_error=detail or None,
    )


def _run_recovery_cycle() -> None:
    now = time.monotonic()
    user_operations = recovery_runtime["user_operations"]

    try:
        status = network_manager.current_status()
    except NetworkManagerError as error:
        detail = error.detail
        _set_recovery_state(
            state="warning",
            reason="status-error",
            message="Errore nel controllo dello stato rete; nuovo tentativo al prossimo ciclo.",
            last_error=detail,
        )
        return

    _update_recovery_runtime(status, now)
    observation = _recovery_observation(status, now)
    decision = decide_hotspot_recovery(observation, recovery_timings)
    _publish_recovery_decision(decision, observation)

    if decision.action == "none":
        return

    try:
        with network_operation_lock:
            # While waiting for the lock a person may have changed the network:
            # in that case look again instead of undoing their operation.
            if (
                recovery_runtime["user_operations"] != user_operations
                or _protected_recovery_reason(time.monotonic())
            ):
                return
            if decision.action == "start-hotspot":
                _start_hotspot_automatically(now)
            elif decision.action == "stop-hotspot":
                _stop_hotspot_for_stable_access(status, decision.reason)
            elif decision.action == "retry-client":
                _retry_single_radio_client(status, now)
    except NetworkManagerError as error:
        detail = error.detail
        if decision.action == "retry-client":
            try:
                network_manager.ensure_hotspot()
                recovery_runtime["hotspot_active_since"] = time.monotonic()
            except NetworkManagerError:
                pass
        _set_recovery_state(
            state="warning",
            reason=f"{decision.action}-failed",
            message="Operazione automatica hotspot non riuscita; nuovo tentativo al prossimo ciclo.",
            last_error=detail,
            seconds_without_network=observation.no_access_for,
            next_action=decision.action,
            seconds_until_action=config.recovery_check_interval_seconds,
        )


def _run_recovery_monitor() -> None:
    while True:
        try:
            _run_recovery_cycle()
        except Exception as error:  # noqa: BLE001 - the monitor must never die
            app.logger.exception("Errore imprevisto nel monitor di recovery")
            _set_recovery_state(
                state="warning",
                reason="monitor-error",
                message="Errore imprevisto nel monitor rete; nuovo tentativo al prossimo ciclo.",
                last_error=str(error),
            )
        # The watchdog is fed only after a complete cycle: if the monitor
        # hangs, systemd restarts the service.
        systemd_notify.ping_watchdog()
        time.sleep(config.recovery_check_interval_seconds)


def _run_watchdog_heartbeat() -> None:
    while True:
        systemd_notify.ping_watchdog()
        time.sleep(15)


def _start_background_threads() -> None:
    if config.auto_recovery_enabled:
        monitor = Thread(target=_run_recovery_monitor, daemon=True, name="hotspot-recovery")
        monitor.start()
    elif systemd_notify.watchdog_enabled():
        heartbeat = Thread(target=_run_watchdog_heartbeat, daemon=True, name="watchdog-heartbeat")
        heartbeat.start()

    if config.network_status_tcp_enabled:
        status_server = NetworkStatusTcpServer(
            lambda: build_network_status_line(network_manager.tcp_status_snapshot()),
            port=config.network_status_tcp_port,
            interval_seconds=config.network_status_tcp_interval_seconds,
            logger=app.logger,
        )
        tcp_thread = Thread(
            target=status_server.serve_forever,
            daemon=True,
            name="network-status-tcp",
        )
        tcp_thread.start()


@app.get("/login")
def login():
    if _is_authenticated():
        return redirect(_safe_next())

    return render_template(
        "login.html",
        page_title=config.portal_title,
        app_version=config.app_version,
        hotspot_ssid=config.hotspot_ssid,
        error_message=None,
        next_url=_safe_next(),
    )


@app.post("/login")
def login_submit():
    client = request.remote_addr or "sconosciuto"
    seconds_locked = login_throttle.seconds_locked(client)
    if not seconds_locked:
        if secrets_match(request.form.get("portal_password", ""), config.portal_password):
            login_throttle.record_success(client)
            session.clear()
            session.permanent = True
            session["authenticated"] = True
            return redirect(_safe_next())
        login_throttle.record_failure(client)
        app.logger.warning("Password portale errata da %s", client)
        seconds_locked = login_throttle.seconds_locked(client)

    return (
        render_template(
            "login.html",
            page_title=config.portal_title,
            app_version=config.app_version,
            hotspot_ssid=config.hotspot_ssid,
            error_message=(
                f"Troppi tentativi errati: riprova tra {seconds_locked} secondi."
                if seconds_locked
                else "Password portale non valida."
            ),
            next_url=_safe_next(),
        ),
        429 if seconds_locked else 401,
    )


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.post("/system/reboot")
def reboot_system():
    try:
        network_manager.reboot_system()
    except NetworkManagerError as error:
        return _render_index(network_error=error.detail, status_code=500)

    return _render_status_page(
        title="Riavvio in corso",
        eyebrow="Sistema",
        message=(
            "Il dispositivo si sta riavviando. Attendi circa un minuto prima di "
            "ricollegarti al portale."
        ),
    )


@app.get("/")
def index():
    return _render_index()


@app.get("/access-sheet")
def access_sheet():
    status = network_manager.current_status()
    return render_template(
        "access_sheet.html",
        page_title=config.portal_title,
        app_version=config.app_version,
        status=status,
        access_sheet=_access_sheet(status),
    )


@app.get("/documents/portal-qr.svg")
def portal_qr():
    status = network_manager.current_status()
    return Response(
        build_portal_qr_svg(_access_sheet(status)["portal_url"]),
        mimetype="image/svg+xml",
    )


@app.get("/documents/access-sheet.pdf")
def access_sheet_pdf():
    status = network_manager.current_status()
    pdf = build_access_sheet_pdf(
        config.portal_title,
        config.app_version,
        _access_sheet(status),
    )
    return send_file(
        BytesIO(pdf),
        mimetype="application/pdf",
        as_attachment=True,
        download_name="vt-network-manager-scheda-accesso.pdf",
    )


@app.get("/quick-guide")
def quick_guide():
    status = network_manager.current_status()
    return render_template(
        "quick_guide.html",
        page_title=config.portal_title,
        app_version=config.app_version,
        access_sheet=_access_sheet(status),
    )


@app.get("/documents/quick-guide.pdf")
def quick_guide_pdf():
    status = network_manager.current_status()
    pdf = build_quick_guide_pdf(
        config.portal_title,
        config.app_version,
        _access_sheet(status),
    )
    return send_file(
        BytesIO(pdf),
        mimetype="application/pdf",
        as_attachment=True,
        download_name="vt-network-manager-guida-rapida.pdf",
    )


@app.get("/documents/diagnostics.txt")
def diagnostics():
    """A text file to send to support, also when NetworkManager is stuck."""
    try:
        status: dict[str, object] = network_manager.current_status()
    except NetworkManagerError as error:
        status = {"errore": error.detail}
    text = build_diagnostics(
        {
            "versione": config.app_version,
            "rete": status,
            "gestione automatica": _recovery_state_snapshot(),
            "ultima configurazione": _provisioning_snapshot(),
            "ultima scansione": {
                key: value
                for key, value in _scan_state_snapshot().items()
                if key != "networks"
            },
        },
        hidden_values=[
            config.hotspot_password,
            config.portal_password,
            config.portal_session_secret,
        ],
    )
    return send_file(
        BytesIO(text.encode("utf-8")),
        mimetype="text/plain; charset=utf-8",
        as_attachment=True,
        download_name=f"vt-network-manager-diagnostica-{time.strftime('%Y%m%d-%H%M')}.txt",
    )


@app.get("/api/status")
def api_status():
    return jsonify(
        {
            "network": network_manager.current_status(),
            "app": {
                "title": config.portal_title,
                "version": config.app_version,
            },
            "provisioning": _provisioning_snapshot(),
            "recovery": _recovery_state_snapshot(),
            "full_scan": _scan_state_snapshot(),
        }
    )


@app.get("/api/networks")
def api_networks():
    status = network_manager.current_status()
    wifi_interface = (
        request.args.get("wifi_interface", "").strip()
        or str(status.get("client_wifi_interface") or config.client_wifi_interface)
    )
    scan_limited = bool(status.get("hotspot_active")) and status.get("hotspot_interface") == wifi_interface
    if _provisioning_in_progress(time.monotonic()):
        message = "Una configurazione di rete e' in corso: attendi l'esito."
        return jsonify({"networks": [], "mode": "error", "message": message}), 409

    if scan_limited and _can_scan_without_losing_page(status):
        try:
            _pause_hotspot_recovery(config.hotspot_cooldown_seconds, "lan-full-scan")
            networks = _scan_networks_with_hotspot_paused(wifi_interface)
            _set_scan_state(
                state="completed",
                message=(
                    f"Scansione via LAN terminata: {len(networks)} reti trovate. "
                    "La pagina e' rimasta raggiungibile tramite la LAN cablata."
                ),
                networks=networks,
                completed_at=int(time.time()),
                last_error=None,
            )
            return jsonify(
                {
                    "networks": networks,
                    "mode": "lan-full-scan",
                    "message": "Scansione eseguita tramite LAN cablata.",
                }
            )
        except NetworkManagerError as error:
            detail = error.detail
            _set_scan_state(
                state="error",
                message="Scansione via LAN non riuscita; hotspot riattivato se possibile.",
                completed_at=int(time.time()),
                last_error=detail,
            )
            return jsonify({"networks": [], "mode": "error", "message": detail}), 500

    try:
        networks = network_manager.list_networks(wifi_interface)
    except NetworkManagerError as error:
        return jsonify({"networks": [], "mode": "error", "message": error.detail}), 500
    return jsonify({"networks": networks, "mode": "live-scan"})


@app.get("/api/networks/full-scan")
def api_full_scan_state():
    return jsonify(_scan_state_snapshot())


@app.post("/api/networks/full-scan")
def api_start_full_scan():
    status = network_manager.current_status()
    payload = request.get_json(silent=True) or request.form
    wifi_interface = (
        str(payload.get("wifi_interface", "")).strip()
        or str(status.get("client_wifi_interface") or config.client_wifi_interface)
    )
    if wifi_interface not in status.get("wifi_interface_names", []):
        return jsonify(
            {
                "ok": False,
                "error": "invalid-wifi-interface",
                "message": "Seleziona una interfaccia Wi-Fi valida.",
            }
        ), 400

    if not hotspot_blocks_scan(status, wifi_interface):
        return jsonify(
            {
                "ok": False,
                "error": "full-scan-not-needed",
                "message": "La radio selezionata non richiede lo spegnimento temporaneo dell'hotspot.",
            }
        ), 400

    if _provisioning_in_progress(time.monotonic()):
        return jsonify(
            {
                "ok": False,
                "error": "provisioning-running",
                "message": "Una configurazione di rete e' in corso: attendi l'esito.",
            }
        ), 409

    if not _begin_scan():
        return jsonify({"ok": True, "scan": _scan_state_snapshot()})

    worker = Thread(
        target=_run_full_wifi_scan_cycle,
        args=(wifi_interface,),
        daemon=True,
        name=f"wifi-full-scan-{wifi_interface}",
    )
    worker.start()
    return jsonify(
        {
            "ok": True,
            "scan": _scan_state_snapshot(),
            "message": (
                f"Scansione avviata su {wifi_interface}. "
                f"Il telefono perdera' {config.hotspot_ssid} per alcuni secondi."
            ),
        }
    )


@app.post("/configure")
def configure():
    # Spaces are legal in a password: never strip them.
    payload = {
        key: value if "password" in key else value.strip()
        for key, value in request.form.items()
    }
    payload["password"] = payload.get(
        "enterprise_password" if payload.get("security_mode") == "enterprise" else "psk_password",
        "",
    )
    busy_message = (
        "Una configurazione di rete e' gia' in corso: attendi l'esito "
        "prima di inviarne un'altra."
    )
    if _provisioning_in_progress(time.monotonic()):
        return _render_index(error_message=busy_message, status_code=409)

    validation_error = network_manager.validate_configuration(payload)
    if validation_error:
        return _render_index(error_message=validation_error, status_code=400)

    target_interface = payload.get("wifi_interface", "")
    shared_radio = target_interface in {"", config.hotspot_interface}
    if shared_radio:
        message = (
            "Il dispositivo sta disattivando l'hotspot temporaneo "
            "e sta provando la nuova rete."
        )
    else:
        message = (
            "Il dispositivo sta provando la nuova rete sulla radio client; "
            f"{config.hotspot_ssid} restera' attivo fino alla verifica della connessione."
        )
    if not _begin_provisioning("wifi", message, target_interface):
        return _render_index(error_message=busy_message, status_code=409)

    Thread(target=_apply_configuration, args=(payload.copy(),), daemon=True).start()

    return _render_status_page(
        title="Prova della nuova rete in corso",
        message=message,
        pending=True,
        loses_hotspot=shared_radio and _request_from_hotspot_network(),
        interface_label=network_manager.interface_display_name(target_interface),
    )


@app.get("/api/provisioning")
def api_provisioning():
    return jsonify(_provisioning_snapshot())


@app.get("/api/recovery")
def api_recovery():
    return jsonify(_recovery_state_snapshot())


@app.post("/hotspot/restart")
def restart_hotspot():
    now = time.monotonic()
    try:
        with _user_operation(USER_OPERATION_WAIT_SECONDS):
            # Restarting an active hotspot would disconnect whoever is using it.
            if not network_manager.hotspot_active():
                network_manager.ensure_hotspot()
            recovery_runtime["manual_hotspot_until"] = (
                time.monotonic() + config.manual_hotspot_hold_seconds
            )
    except NetworkManagerError as error:
        detail = error.detail
        if request.is_json:
            return jsonify({"ok": False, "message": detail}), 500
        return _render_index(network_error=detail, status_code=500)

    recovery_runtime["hotspot_active_since"] = now
    _set_recovery_state(
        state="manual-hotspot",
        reason="manual-hold",
        message="Pi-Setup attivato manualmente.",
        hotspot_active=True,
        next_action="automatic-management",
        seconds_until_action=config.manual_hotspot_hold_seconds,
        last_error=None,
    )
    if request.is_json:
        return jsonify({"ok": True, "status": network_manager.current_status()})
    return _back_to_index(
        "Pi-Setup attivo per almeno "
        f"{config.manual_hotspot_hold_seconds // 60} minuti."
    )


@app.post("/hotspot/stop")
def stop_hotspot():
    status = network_manager.current_status()
    alternate_access = bool(status.get("lan_connected")) or (
        _wifi_client_is_healthy(status)
        and status.get("active_client_interface")
        != status.get("hotspot_interface")
    )
    if not alternate_access:
        message = (
            "Pi-Setup non puo' essere spento manualmente: "
            "non e' disponibile un collegamento LAN o Wi-Fi alternativo."
        )
        if request.is_json:
            return jsonify({"ok": False, "message": message}), 409
        return _render_index(network_error=message, status_code=409)

    with _user_operation(USER_OPERATION_WAIT_SECONDS):
        network_manager.stop_hotspot()
    recovery_runtime["hotspot_active_since"] = None
    recovery_runtime["manual_hotspot_until"] = 0.0
    _set_recovery_state(
        state="hotspot-stopped",
        reason="manual-stop",
        message="Pi-Setup spento manualmente; collegamento alternativo disponibile.",
        hotspot_active=False,
        next_action=None,
        seconds_until_action=None,
        last_error=None,
    )
    if request.is_json:
        return jsonify({"ok": True, "status": network_manager.current_status()})
    return _back_to_index("Pi-Setup spento manualmente.")


@app.post("/network/ipv4")
def configure_network_ipv4():
    payload = {key: value.strip() for key, value in request.form.items()}
    validation_error = network_manager.validate_interface_ipv4_configuration(payload)
    if validation_error:
        return _render_index(network_error=validation_error, status_code=400)

    interface = payload.get("interface", "")
    static = payload.get("ip_mode", "").lower() == "static"
    message = (
        f"Il dispositivo sta applicando la configurazione IP a {interface}. "
        "Se non funziona, viene ripristinata quella precedente."
    )
    # In background: the change can cut the very connection used by this page.
    if not _begin_provisioning("ipv4", message, interface):
        return _render_index(
            network_error="Una configurazione di rete e' gia' in corso: attendi l'esito.",
            status_code=409,
        )
    Thread(target=_apply_ipv4_configuration, args=(payload,), daemon=True).start()

    return _render_status_page(
        title="Configurazione IP in corso",
        message=message,
        pending=True,
        interface_label=interface,
        new_url=(
            _portal_url(payload["ip_address"].split("/", 1)[0]) if static else None
        ),
        address_may_change=not static,
    )


@app.post("/network/connections/delete")
def delete_network_connection():
    connection_name = request.form.get("connection_name", "").strip()
    try:
        with _user_operation(USER_OPERATION_WAIT_SECONDS):
            network_manager.delete_managed_connection(connection_name)
    except NetworkManagerError as error:
        detail = error.detail
        return _render_index(network_error=detail, status_code=400)

    return _back_to_index(f"Connessione eliminata: {connection_name}.")


def _serve() -> None:
    if config.debug and config.host in {"127.0.0.1", "localhost"}:
        # The interactive debugger can run any code: only ever on localhost.
        app.run(host=config.host, port=config.port, debug=True, use_reloader=False)
        return
    try:
        from waitress import serve
    except ImportError:
        app.logger.warning("waitress non installato: uso il server di sviluppo di Flask")
        app.run(host=config.host, port=config.port)
        return
    serve(app, host=config.host, port=config.port, threads=8, ident=None)


def main() -> None:
    # systemd adds date and time to every line of the journal.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    app.logger.setLevel(logging.INFO)
    app.logger.info("VT Network Manager %s in avvio", config.app_version)
    _bootstrap_network_manager()
    _start_background_threads()
    systemd_notify.ready()
    _serve()


if __name__ == "__main__":
    main()
