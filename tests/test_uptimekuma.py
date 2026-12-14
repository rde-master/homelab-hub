import socket
import threading
import time

import pytest
import respx
from httpx import Response

from app import models, settings, uptimekuma
from app.uptimekuma import UptimeKumaAuthError, UptimeKumaClient, UptimeKumaError

BASE = "http://kuma.invalid:3001"

METRICS = '''# HELP monitor_status Monitor Status (1 = UP, 0= DOWN, 2= PENDING, 3= MAINTENANCE)
# TYPE monitor_status gauge
monitor_status{monitor_id="1",monitor_name="Grafana",monitor_type="http",monitor_url="https://grafana.home.lan",monitor_hostname="null",monitor_port="null"} 1
monitor_status{monitor_id="2",monitor_name="NAS \\"alt\\"",monitor_type="ping",monitor_url="https://",monitor_hostname="nas.home.lan",monitor_port="null"} 0
monitor_response_time{monitor_id="1",monitor_name="Grafana",monitor_type="http",monitor_url="https://grafana.home.lan",monitor_hostname="null",monitor_port="null"} 23
monitor_response_time{monitor_id="2",monitor_name="NAS",monitor_type="ping",monitor_url="https://",monitor_hostname="nas.home.lan",monitor_port="null"} -1
monitor_cert_days_remaining{monitor_id="1",monitor_name="Grafana",monitor_type="http",monitor_url="https://grafana.home.lan",monitor_hostname="null",monitor_port="null"} 9
monitor_uptime_ratio{monitor_id="1",monitor_name="Grafana",monitor_type="http",monitor_url="https://grafana.home.lan",monitor_hostname="null",monitor_port="null",window="1d"} 0.9987
process_cpu_seconds_total 12.5
'''


def make_connection(api_key=None, username="admin", password="pw", url=BASE):
    cid = models.create_uptimekuma_connection(
        label="kuma", url=url, username=username, secret=settings.encrypt_secret(password),
        api_key=settings.encrypt_secret(api_key) if api_key else None, verify_tls=0, enabled=1,
    )
    return models.get_uptimekuma_connection(cid)


# --- /metrics -----------------------------------------------------------------

def test_parse_metrics_collects_values_per_monitor():
    data = uptimekuma.parse_metrics(METRICS)

    assert set(data) == {1, 2}
    assert data[1]["status"] == 1 and data[1]["response_ms"] == 23
    assert data[1]["cert_days"] == 9 and data[1]["uptime_1d"] == pytest.approx(0.9987)
    assert data[2]["status"] == 0 and data[2]["response_ms"] is None  # -1 = keine Antwort
    assert data[2]["name"] == 'NAS "alt"'


def test_describe_status_warns_about_expiring_certificate():
    info = uptimekuma.parse_metrics(METRICS)[1]
    described = uptimekuma.describe_status(info)

    assert described["label"] == "online" and described["variant"] == "success"
    assert described["cert_warning"] is True
    assert "23 ms" in described["detail"] and "99.9 % (24 h)" in described["detail"]


def test_describe_status_without_metrics_means_paused():
    assert uptimekuma.describe_status(None)["label"] == "pausiert / keine Daten"


@respx.mock
def test_metrics_use_user_login_without_api_key():
    route = respx.get(f"{BASE}/metrics").mock(return_value=Response(200, text=METRICS))
    client = UptimeKumaClient(make_connection(username="admin", password="geheim"))

    client.fetch_metrics()

    import base64
    assert route.calls.last.request.headers["authorization"] == "Basic " + base64.b64encode(b"admin:geheim").decode()


@respx.mock
def test_metrics_prefer_api_key():
    route = respx.get(f"{BASE}/metrics").mock(return_value=Response(200, text=METRICS))
    client = UptimeKumaClient(make_connection(api_key="uk1_abc"))

    client.fetch_metrics()

    import base64
    assert route.calls.last.request.headers["authorization"] == "Basic " + base64.b64encode(b"domainhub:uk1_abc").decode()


@respx.mock
def test_metrics_401_without_api_key_explains_api_key_mode():
    respx.get(f"{BASE}/metrics").mock(return_value=Response(401))
    with pytest.raises(UptimeKumaAuthError, match="API-Keys aktiv"):
        UptimeKumaClient(make_connection()).fetch_metrics()


@respx.mock
def test_status_cache_limits_requests_and_remembers_errors():
    uptimekuma.clear_cache()
    ok = make_connection()
    broken = make_connection(url="http://kaputt.invalid:3001")
    ok_route = respx.get(f"{BASE}/metrics").mock(return_value=Response(200, text=METRICS))
    broken_route = respx.get("http://kaputt.invalid:3001/metrics").mock(return_value=Response(500))

    first, errors = uptimekuma.statuses([ok, broken])
    second, _ = uptimekuma.statuses([ok, broken])

    assert first[(ok["id"], 1)]["status"] == 1
    assert len(errors) == 1 and "500" in errors[0]
    assert ok_route.call_count == 1 and broken_route.call_count == 1  # zweiter Aufruf aus dem Speicher
    assert first == second
    uptimekuma.clear_cache()


# --- Zuordnung und Monitor-Vorgaben -----------------------------------------------

def _entry(type_, name, address, port=None, scheme="http"):
    return {"id": 1, "type": type_, "name": name, "target_address": address, "target_port": port, "scheme": scheme}


def test_match_service_by_url_host_and_host_by_ip():
    service = _entry("service", "grafana.home.lan", "10.1.2.5", 3000)
    host = _entry("host", "host.grafana.home.lan", "10.1.2.5", None, None)
    entries = [service, host]

    assert uptimekuma.match_entry({"type": "http", "url": "https://Grafana.home.lan/login"}, entries) is service
    assert uptimekuma.match_entry({"type": "http", "url": "http://10.1.2.5:3000"}, entries) is service
    assert uptimekuma.match_entry({"type": "ping", "hostname": "10.1.2.5"}, entries) is host
    assert uptimekuma.match_entry({"type": "ping", "hostname": "host.grafana.home.lan"}, entries) is host
    assert uptimekuma.match_entry({"type": "http", "url": "http://10.1.2.5:9999"}, entries) is None
    assert uptimekuma.match_entry({"type": "group", "name": "x"}, entries) is None


def test_payload_follows_web_interface_defaults():
    http = uptimekuma.build_monitor_payload("http", "Grafana", url="https://grafana.home.lan", interval=60,
                                            parent=4, notification_ids=[2])
    ping = uptimekuma.build_monitor_payload("ping", "NAS", hostname="nas.home.lan")
    port = uptimekuma.build_monitor_payload("port", "SSH", hostname="nas.home.lan", port=22)

    assert http["accepted_statuscodes"] == ["200-299"]  # Pflicht, sonst lehnt der Server ab
    assert http["timeout"] == 48 and http["url"] == "https://grafana.home.lan"
    assert http["parent"] == 4 and http["notificationIDList"] == {"2": True}
    assert ping["timeout"] == 10 and ping["hostname"] == "nas.home.lan" and ping["ping_count"] == 3
    assert port["port"] == 22 and port["type"] == "port"
    with pytest.raises(ValueError):
        uptimekuma.build_monitor_payload("dns", "x")


# --- Socket.IO gegen einen echten Server im Test -------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def fake_kuma():
    """Minimaler Socket.IO-Server mit dem Ablauf aus Uptime Kuma 2.5:
    `monitorList` und `notificationList` kommen *vor* der Login-Bestätigung."""
    import socketio
    import uvicorn

    sio = socketio.AsyncServer(async_mode="asgi")
    state = {"added": [], "twofa": False, "monitors": {
        "5": {"id": 5, "name": "Grafana", "type": "http", "url": "https://grafana.home.lan", "active": True},
        "9": {"id": 9, "name": "Homelab", "type": "group", "active": True},
    }}

    @sio.on("login")
    async def login(sid, data):
        if data.get("password") != "pw":
            return {"ok": False, "msg": "authIncorrectCreds"}
        if state["twofa"]:
            return {"tokenRequired": True}
        await sio.emit("monitorList", state["monitors"], to=sid)
        await sio.emit("notificationList", [{"id": 3, "name": "Telegram", "isDefault": True},
                                            {"id": 4, "name": "Mail", "isDefault": False}], to=sid)
        return {"ok": True, "token": "jwt"}

    @sio.on("add")
    async def add(sid, monitor):
        if not isinstance(monitor.get("accepted_statuscodes"), list):
            return {"ok": False, "msg": "Accepted status codes are not all strings"}
        state["added"].append(monitor)
        return {"ok": True, "msg": "successAdded", "monitorID": 40 + len(state["added"])}

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(socketio.ASGIApp(sio), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    state["url"] = f"http://127.0.0.1:{port}"
    yield state
    server.should_exit = True
    thread.join(timeout=5)


def test_session_logs_in_lists_monitors_and_adds(fake_kuma):
    client = UptimeKumaClient(make_connection(url=fake_kuma["url"]))
    with client.session() as session:
        assert set(session.monitors) == {5, 9}
        assert [g["name"] for g in session.groups()] == ["Homelab"]
        assert session.default_notification_ids() == [3]
        monitor_id = session.add_monitor(uptimekuma.build_monitor_payload("ping", "NAS", hostname="nas.home.lan"))

    assert monitor_id == 41
    assert fake_kuma["added"][0]["hostname"] == "nas.home.lan"


def test_session_rejects_wrong_password(fake_kuma):
    client = UptimeKumaClient(make_connection(url=fake_kuma["url"], password="falsch"))
    with pytest.raises(UptimeKumaAuthError, match="authIncorrectCreds"):
        with client.session():
            pass


def test_session_explains_two_factor(fake_kuma):
    fake_kuma["twofa"] = True
    client = UptimeKumaClient(make_connection(url=fake_kuma["url"]))
    with pytest.raises(UptimeKumaAuthError, match="Zwei-Faktor"):
        with client.session():
            pass


def test_session_unreachable_raises_kuma_error():
    client = UptimeKumaClient(make_connection(url=f"http://127.0.0.1:{_free_port()}"))
    with pytest.raises(UptimeKumaError, match="Socket.IO"):
        with client.session():
            pass
