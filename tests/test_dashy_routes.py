import json
import re

from fastapi.testclient import TestClient

from app import dashy, models, settings
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


class _FakeDashy:
    def __init__(self, board, fail=None):
        self.board = board
        self.fail = fail
        self.added = []
        self.removed = []

    def read_dashboard(self):
        if self.fail:
            raise dashy.DashyError(self.fail)
        return self.board

    def add_items(self, target, items):
        self.added.append((target, items))
        return "Ziel"

    def remove_item(self, filename, section_index, item_index, url):
        self.removed.append((filename, section_index, item_index, url))

    def close(self):
        pass


BOARD = {"files": ["conf.yml"], "title": "Homelab", "pages": [
    {"name": "Homelab", "file": "conf.yml", "path": "conf.yml", "editable": True, "error": None, "sections": [
        {"name": "Monitoring", "items": [
            {"title": "Grafana", "url": "https://grafana.home.lan"},
            {"title": "Proxmox", "url": "https://10.1.0.2:8006"},
            {"title": "GitHub", "url": "https://github.com"},
        ]},
    ]},
    {"name": "Fern", "file": None, "path": "https://x/fern.yml", "editable": False, "error": "nur anzeigbar",
     "sections": []},
]}


def _setup(monkeypatch, fake):
    monkeypatch.setattr("app.main.build_dashy_client", lambda row: fake)
    settings.set("managed_zone", "home.lan")
    settings.set("host_prefix", "")
    cid = models.create_dashy_connection(label="dashy", url="http://dashy.invalid:4000",
                                         secret=settings.encrypt_secret("t"), verify_tls=0, enabled=1)
    ids = {
        "grafana": models.create_entry(type="service", name="grafana.home.lan", enabled=1, explicit_dns=0,
                                       target_address="10.1.2.5", target_port=3000, scheme="https",
                                       options=None, note=None),
        "prom": models.create_entry(type="service", name="prometheus.home.lan", enabled=1, explicit_dns=0,
                                    target_address="10.1.2.5", target_port=9090, scheme="http",
                                    options=None, note=None),
        "status": models.create_entry(type="service", name="status.example.com", enabled=1, explicit_dns=0,
                                      target_address="", target_port=8443, scheme="https", options=None,
                                      note=None, external=1),
        "nas": models.create_entry(type="host", name="host.nas.home.lan", enabled=1, explicit_dns=0,
                                   target_address="10.1.0.20", target_port=None, scheme=None,
                                   options=None, note=None),
    }
    return cid, ids


def test_browse_shows_structure_matches_missing_and_adoption(monkeypatch, capsys):
    fake = _FakeDashy(BOARD)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        resp = client.get(f"/dashy/{cid}/browse")

    text = resp.text
    missing, board = text.split('id="dashboard"', 1)
    # Grafana steht schon drauf, die anderen fehlen
    assert "grafana.home.lan" not in missing.split("Noch nicht auf dem Dashboard", 1)[1]
    assert f'name="entry_ids" value="{ids["prom"]}"' in missing
    assert f'name="entry_ids" value="{ids["status"]}"' in missing
    assert "https://status.example.com:8443" in missing          # externer Port gehört zur URL
    assert f'name="entry_ids" value="{ids["nas"]}"' not in missing  # Maschine: URL erst im Einzelformular
    # Übernahme unbekannter Dashy-Einträge: als Dienst oder extern
    assert "external=1&amp;name=github.com" in board
    github_row = board.split("https://github.com", 1)[1].split("</tr>", 1)[0]
    assert "als Dienst" not in github_row  # fremde Domain: nur extern
    assert "address=10.1.0.2&amp;port=8006&amp;scheme=https" in board
    assert "nur lesend" in board
    # Ziel-Auswahl enthält bestehende Sektion, neue Sektion, neue Seite
    assert "Monitoring" in missing and "neue Sektion" in missing and "neue Seite" in missing


def test_bulk_add_builds_items_and_passes_target(monkeypatch, capsys):
    fake = _FakeDashy(BOARD)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        target = json.dumps({"mode": "section", "file": "conf.yml", "index": 0, "name": "Monitoring"})
        resp = client.post(f"/dashy/{cid}/add", data={
            "entry_ids": [ids["prom"], ids["status"]], "target": target, "icon_mode": "hl", "status_check": "on",
        }, follow_redirects=False)

    assert resp.status_code == 303 and "hinzugefuegt:2" in resp.headers["location"]
    sent_target, items = fake.added[0]
    assert sent_target == {"mode": "section", "file": "conf.yml", "index": 0, "name": "Monitoring"}
    by_title = {i["title"]: i for i in items}
    assert by_title["Prometheus"]["url"] == "http://prometheus.home.lan"
    assert by_title["Prometheus"]["icon"] == "hl-prometheus"
    assert by_title["Status"]["url"] == "https://status.example.com:8443"
    assert "statusCheckAllowInsecure" not in by_title["Status"]  # extern: echtes Zertifikat erwartet


def test_single_add_new_page_with_custom_fields(monkeypatch, capsys):
    fake = _FakeDashy(BOARD)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        page = client.get(f"/dashy/{cid}/add?entry_id={ids['nas']}")
        client.post(f"/dashy/{cid}/add", data={
            "entry_id": ids["nas"], "target": json.dumps({"mode": "new_page"}), "new_page": "Server",
            "new_section": "Speicher", "title": "NAS", "item_url": "https://10.1.0.20:5001",
            "icon_mode": "custom", "icon": "si-synology", "description": "Synology",
        })

    assert "hl-nas" in page.text
    target, items = fake.added[0]
    assert target == {"mode": "new_page", "page": "Server", "section": "Speicher"}
    assert items == [{"title": "NAS", "url": "https://10.1.0.20:5001", "icon": "si-synology", "target": "newtab",
                      "description": "Synology"}]  # Status-Check abgewählt


def test_new_section_needs_name(monkeypatch, capsys):
    fake = _FakeDashy(BOARD)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, ids = _setup(monkeypatch, fake)
        resp = client.post(f"/dashy/{cid}/add", data={
            "entry_ids": [ids["prom"]], "target": json.dumps({"mode": "new_section", "file": "conf.yml"}),
        }, follow_redirects=False)

    assert "error=" in resp.headers["location"] and fake.added == []


def test_remove_passes_position_and_url(monkeypatch, capsys):
    fake = _FakeDashy(BOARD)
    with TestClient(app) as client:
        _login(client, capsys)
        cid, _ = _setup(monkeypatch, fake)
        resp = client.post(f"/dashy/{cid}/remove", data={"file": "conf.yml", "section_index": "0",
                                                         "item_index": "2", "url": "https://github.com"},
                           follow_redirects=False)

    assert resp.headers["location"].endswith("msg=entfernt")
    assert fake.removed == [("conf.yml", 0, 2, "https://github.com")]


def test_browse_reports_disabled_api(monkeypatch, capsys):
    fake = _FakeDashy(BOARD, fail="dashy: REST-API ist in Dashy nicht eingeschaltet — ENABLE_API=true")
    with TestClient(app) as client:
        _login(client, capsys)
        cid, _ = _setup(monkeypatch, fake)
        resp = client.get(f"/dashy/{cid}/browse")

    assert resp.status_code == 200 and "ENABLE_API=true" in resp.text
