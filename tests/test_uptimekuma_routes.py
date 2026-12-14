import json
import re

import pytest
from fastapi.testclient import TestClient

from app import models, settings, uptimekuma
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


class _FakeSession:
    def __init__(self, fake):
        self.fake = fake
        self.monitors = fake.monitors
        self.notifications = [{"id": 3, "name": "Telegram", "isDefault": True}]

    def __enter__(self):
        if self.fake.fail_login:
            raise uptimekuma.UptimeKumaAuthError("kuma: Anmeldung abgelehnt (authIncorrectCreds)")
        return self

    def __exit__(self, *exc):
        pass

    def groups(self):
        return [m for m in self.monitors.values() if m.get("type") == "group"]

    def default_notification_ids(self):
        return [3]

    def add_monitor(self, payload):
        self.fake.added.append(payload)
        return 100 + len(self.fake.added)


class _FakeKuma:
    def __init__(self, monitors=None, metrics=None, fail_login=False):
        self.monitors = monitors or {}
        self.metrics = metrics or {}
        self.fail_login = fail_login
        self.added = []

    def fetch_metrics(self):
        return self.metrics

    def session(self):
        return _FakeSession(self)

    def close(self):
        pass


MONITORS = {
    5: {"id": 5, "name": "Grafana", "type": "http", "url": "https://grafana.home.invalid", "active": True},
    6: {"id": 6, "name": "NAS ping", "type": "ping", "hostname": "10.0.0.20", "active": True},
    7: {"id": 7, "name": "Router", "type": "ping", "hostname": "10.0.0.1", "active": False},
    9: {"id": 9, "name": "Gruppe-X", "type": "group", "active": True},
}
METRICS = {5: {"id": 5, "status": 0, "response_ms": None, "cert_days": 5, "uptime_1d": 0.5, "name": "Grafana"},
           6: {"id": 6, "status": 1, "response_ms": 3, "cert_days": None, "uptime_1d": 1.0, "name": "NAS ping"}}


@pytest.fixture(autouse=True)
def _clean_cache():
    uptimekuma.clear_cache()
    yield
    uptimekuma.clear_cache()


def _setup(monkeypatch, fake):
    monkeypatch.setattr("app.main.build_uptimekuma_client", lambda row: fake)
    monkeypatch.setattr("app.uptimekuma.build_uptimekuma_client", lambda row: fake)
    connection_id = models.create_uptimekuma_connection(
        label="kuma", url="http://kuma.invalid:3001", username="admin",
        secret=settings.encrypt_secret("pw"), api_key=None, verify_tls=0, enabled=1,
    )
    ids = {
        "service": models.create_entry(type="service", name="grafana.home.invalid", enabled=1, explicit_dns=0,
                                       target_address="10.0.0.5", target_port=3000, scheme="https",
                                       options=None, note=None),
        "nas": models.create_entry(type="host", name="host.nas.home.invalid", enabled=1, explicit_dns=0,
                                   target_address="10.0.0.20", target_port=None, scheme=None,
                                   options=None, note=None),
        "plain": models.create_entry(type="host", name="host.plain.home.invalid", enabled=1, explicit_dns=0,
                                     target_address="10.0.0.30", target_port=None, scheme=None,
                                     options=None, note=None),
    }
    return connection_id, ids


def _opts(entry_id):
    return json.loads(models.get_entry(entry_id)["options"] or "{}")


def test_browse_suggests_matches_offers_creation_and_lists_unknown(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        resp = client.get(f"/uptimekuma/{cid}/browse")

    text = resp.text
    assert resp.status_code == 200
    assert f'value="{ids["service"]}:5"' in text          # Dienst ↔ HTTP-Monitor per Domainname
    assert f'value="{ids["nas"]}:6"' in text              # Maschine ↔ Ping per IP
    assert f'name="entry_ids" value="{ids["plain"]}"' in text  # ohne Monitor → anlegbar
    assert "Alle 2 Treffer verknüpfen" in text
    unknown = text.split("Nur in Uptime Kuma", 1)[1]
    assert "Router" in unknown and "Gruppe-X" not in unknown  # Gruppen sind keine Kandidaten
    assert "kuma_connection_id=" in unknown and "kuma_monitor_id=7" in unknown


def test_single_link_button_links_only_that_entry(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        client.post(f"/uptimekuma/{cid}/link", data={"link": f"{ids['nas']}:6"})

    assert _opts(ids["nas"]) == {"kuma_connection_id": cid, "kuma_monitor_id": 6}
    assert _opts(ids["service"]) == {}


def test_bulk_create_uses_defaults_links_and_default_notifications(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        resp = client.post(f"/uptimekuma/{cid}/create", data={
            "entry_ids": [ids["plain"], ids["service"]], "parent": "9", "interval": "120",
        }, follow_redirects=False)

    assert resp.status_code == 303 and "monitore_angelegt:2" in resp.headers["location"]
    by_name = {p["name"]: p for p in fake.added}
    assert by_name["host.plain.home.invalid"]["type"] == "ping"
    assert by_name["host.plain.home.invalid"]["hostname"] == "host.plain.home.invalid"
    assert by_name["grafana.home.invalid"]["type"] == "http"
    assert by_name["grafana.home.invalid"]["url"] == "https://grafana.home.invalid"
    assert all(p["parent"] == 9 and p["interval"] == 120 and p["notificationIDList"] == {"3": True}
               for p in fake.added)
    assert _opts(ids["plain"])["kuma_connection_id"] == cid
    assert {_opts(ids["plain"])["kuma_monitor_id"], _opts(ids["service"])["kuma_monitor_id"]} == {101, 102}


def test_single_create_with_port_monitor_and_unknown_group_ignored(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        form_page = client.get(f"/uptimekuma/{cid}/create?entry_id={ids['plain']}")
        resp = client.post(f"/uptimekuma/{cid}/create", data={
            "entry_id": ids["plain"], "kind": "port", "name": "SSH plain", "hostname": "10.0.0.30",
            "port": "22", "interval": "60", "parent": "12345",
        }, follow_redirects=False)

    assert "Telegram" in form_page.text  # Standard-Benachrichtigung wird angekündigt
    assert resp.headers["location"] == f"/entries/{ids['plain']}?msg=monitore_angelegt:1"
    payload = fake.added[0]
    assert (payload["type"], payload["hostname"], payload["port"]) == ("port", "10.0.0.30", 22)
    assert payload["parent"] is None  # keine bekannte Gruppe → keine


def test_login_failure_is_reported_and_nothing_linked(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS, fail_login=True)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        resp = client.post(f"/uptimekuma/{cid}/create", data={"entry_ids": [ids["plain"]]},
                           follow_redirects=False)

    assert "authIncorrectCreds" in resp.headers["location"]
    assert _opts(ids["plain"]) == {}


def test_overview_and_topology_show_status(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        client.post(f"/uptimekuma/{cid}/link", data={"link": [f"{ids['service']}:5", f"{ids['nas']}:6"]})
        overview = client.get("/list")
        topo = client.get("/topology/data").json()

    assert "Erreichbar" in overview.text
    assert "offline" in overview.text and "Zert. 5 T" in overview.text
    assert "von 2 überwachten" in overview.text
    status = {n["label"]: n.get("kumaStatus") for n in topo["nodes"]}
    assert status["grafana.home.invalid"] == 0
    assert status["host.nas.home.invalid"] == 1
    assert status["host.plain.home.invalid"] is None
    title = next(n["title"] for n in topo["nodes"] if n["label"] == "grafana.home.invalid")
    assert "Uptime Kuma: offline" in title


def test_editing_entry_keeps_kuma_link_and_unlink_removes_it(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        cid, ids = _setup(monkeypatch, fake)
        client.post(f"/uptimekuma/{cid}/link", data={"link": f"{ids['nas']}:6"})
        edit_page = client.get(f"/entries/{ids['nas']}/tab/kuma")
        client.post(f"/entries/{ids['nas']}", data={
            "type": "host", "name": "host.nas.home.invalid", "name_mode": "full", "enabled": "on",
            "target_address": "10.0.0.21",
            "kuma_connection_id": str(cid), "kuma_monitor_id": "6",
        })
        kept = _opts(ids["nas"])
        client.post(f"/entries/{ids['nas']}/kuma/unlink")

    assert "Monitor öffnen" in edit_page.text and "online" in edit_page.text
    assert kept == {"kuma_connection_id": cid, "kuma_monitor_id": 6}
    assert models.get_entry(ids["nas"])["target_address"] == "10.0.0.21"
    assert _opts(ids["nas"]) == {}


def test_adopting_monitor_creates_linked_entry(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")
        cid, _ = _setup(monkeypatch, fake)
        form = client.get(f"/entries/new?type=host&name=router&address=10.0.0.1"
                          f"&kuma_connection_id={cid}&kuma_monitor_id=7")
        client.post("/entries/new", data={
            "type": "host", "name": "router", "name_mode": "short", "enabled": "on",
            "target_address": "10.0.0.1", "kuma_connection_id": str(cid), "kuma_monitor_id": "7",
        })

    assert f'name="kuma_monitor_id" value="7"' in form.text
    entry = models.get_entry_by_name("router")
    assert json.loads(entry["options"]) == {"kuma_connection_id": cid, "kuma_monitor_id": 7}


def test_disabled_connection_shows_no_status(monkeypatch, capsys):
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        client.post(f"/uptimekuma/{cid}/link", data={"link": f"{ids['nas']}:6"})
        models.update_uptimekuma_connection(cid, enabled=0)
        overview = client.get("/list")

    assert "Erreichbar" not in overview.text


def test_api_key_only_connection_compares_via_metrics(monkeypatch, capsys):
    # Nur API-Key: Anmeldung per Socket.IO geht nicht, Vergleich/Verknüpfen
    # laufen trotzdem über die Monitorliste aus /metrics; Anlegen ist aus.
    metrics = {5: {"id": 5, "name": "Grafana", "type": "http", "url": "https://grafana.home.invalid",
                   "hostname": "", "port": "", "status": 1, "response_ms": 9, "cert_days": None, "uptime_1d": 1.0},
               8: {"id": 8, "name": "Drucker", "type": "ping", "url": "", "hostname": "10.0.0.99",
                   "port": "", "status": 0, "response_ms": None, "cert_days": None, "uptime_1d": None}}
    fake = _FakeKuma({}, metrics, fail_login=True)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        resp = client.get(f"/uptimekuma/{cid}/browse")

    assert resp.status_code == 200
    assert "Nur lesend" in resp.text
    assert f'value="{ids["service"]}:5"' in resp.text           # Treffer trotzdem da
    assert "Drucker" in resp.text.split("Nur in Uptime Kuma", 1)[1]
    assert 'name="entry_ids"' not in resp.text and "Ausgewählte anlegen" not in resp.text


def test_connection_can_be_created_with_api_key_only(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/uptimekuma/new", data={"label": "k", "url": "http://kuma.invalid:3001",
                                                    "api_key": "uk1_x"}, follow_redirects=False)
        missing = client.post("/uptimekuma/new", data={"label": "k", "url": "http://kuma.invalid:3001"})

    assert resp.status_code == 303
    connection = models.list_uptimekuma_connections()[0]
    assert connection["username"] == "" and connection["secret"] == "" and connection["api_key"]
    assert "API-Key oder Benutzername und Passwort" in missing.text


def test_session_without_credentials_explains_api_key_limit():
    from app.uptimekuma import KumaSession, UptimeKumaAuthError
    with pytest.raises(UptimeKumaAuthError, match="API-Key reicht dafür nicht"):
        with KumaSession("http://kuma.invalid", "", "", False, "kuma"):
            pass
