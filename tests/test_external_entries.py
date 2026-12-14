import json
import re
import sqlite3

from fastapi.testclient import TestClient

from app import models, settings
from app.main import _entry_url, app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_migration_adds_external_column_to_existing_database(tmp_path, monkeypatch):
    db = tmp_path / "alt.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE entries (id INTEGER PRIMARY KEY, type TEXT NOT NULL, name TEXT NOT NULL UNIQUE,
            enabled INTEGER NOT NULL DEFAULT 1, explicit_dns INTEGER NOT NULL DEFAULT 0, target_address TEXT NOT NULL,
            target_port INTEGER, scheme TEXT, options TEXT, note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO entries (type, name, target_address, created_at, updated_at) "
                     "VALUES ('host', 'alt.lan', '10.0.0.1', 'x', 'x')")
    monkeypatch.setenv("DOMAINHUB_DB_PATH", str(db))

    models.init_db()

    assert models.get_entry_by_name("alt.lan")["external"] == 0


def test_external_service_may_live_outside_managed_zone(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "home.lan")
        resp = client.post("/entries/new", data={
            "type": "service", "external": "1", "name": "Status.Example.com", "name_mode": "full",
            "target_address": "", "target_port": "", "scheme": "https", "enabled": "on",
            "explicit_dns": "on"}, follow_redirects=False)

    from app.main import _validate_name
    assert "innerhalb der verwalteten Zone" in _validate_name("github.com")
    assert _validate_name("github.com", external=True) is None
    assert resp.status_code == 303
    entry = models.get_entry_by_name("status.example.com")
    assert entry["external"] == 1 and entry["explicit_dns"] == 0
    assert entry["target_port"] is None and entry["target_address"] == ""
    assert json.loads(entry["options"] or "{}") == {}


def test_external_name_must_be_a_hostname(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/entries/new", data={
            "type": "host", "external": "1", "name": "kein host!", "target_address": "", "enabled": "on"})
    assert "gültiger Hostname" in resp.text


def test_external_host_without_address_uses_its_name(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        client.post("/entries/new", data={"type": "host", "external": "1", "name": "vps01.example.com",
                                          "target_address": "", "enabled": "on"})
    assert models.get_entry_by_name("vps01.example.com")["target_address"] == "vps01.example.com"


def test_edit_keeps_external_and_full_name(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "home.lan")
        eid = models.create_entry(type="service", name="status.example.com", enabled=1, explicit_dns=0,
                                  target_address="", target_port=None, scheme="https", options=None,
                                  note=None, external=1)
        form = client.get(f"/entries/{eid}")
        client.post(f"/entries/{eid}", data={"type": "service", "name": "status2.example.com",
                                             "name_mode": "short", "scheme": "https", "target_port": "8443",
                                             "target_address": "", "enabled": "on"})

    assert "Externer Dienst" in form.text and "Ziele</h2>" not in form.text
    entry = models.get_entry(eid)
    assert entry["name"] == "status2.example.com" and entry["external"] == 1 and entry["target_port"] == 8443


def test_entry_url_includes_nonstandard_port_only_for_external():
    base = {"type": "service", "name": "a.example.com", "scheme": "https"}
    assert _entry_url({**base, "external": 1, "target_port": 8443}) == "https://a.example.com:8443"
    assert _entry_url({**base, "external": 1, "target_port": 443}) == "https://a.example.com"
    assert _entry_url({**base, "external": 0, "target_port": 3000}) == "https://a.example.com"  # über den Proxy
    assert _entry_url({"type": "host", "name": "x"}) is None


def test_overview_and_external_page_are_separate(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_entry(type="service", name="intern.home.lan", enabled=1, explicit_dns=0,
                            target_address="10.0.0.5", target_port=80, scheme="http", options=None, note=None)
        models.create_entry(type="service", name="status.example.com", enabled=1, explicit_dns=0,
                            target_address="", target_port=None, scheme="https", options=None, note=None,
                            external=1)
        overview = client.get("/list")
        external = client.get("/external")

    assert "intern.home.lan" in overview.text and "status.example.com" not in overview.text
    assert "status.example.com" in external.text and "intern.home.lan" not in external.text
    assert "https://status.example.com" in external.text


def test_topology_marks_external_and_skips_empty_address(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        host = models.create_entry(type="host", name="vps.example.com", enabled=1, explicit_dns=0,
                                   target_address="203.0.113.5", target_port=None, scheme=None,
                                   options=None, note=None, external=1)
        on_vps = models.create_entry(type="service", name="app.example.com", enabled=1, explicit_dns=0,
                                     target_address="203.0.113.5", target_port=443, scheme="https",
                                     options=None, note=None, external=1)
        alone = models.create_entry(type="service", name="status.example.com", enabled=1, explicit_dns=0,
                                    target_address="", target_port=None, scheme="https", options=None,
                                    note=None, external=1)
        data = client.get("/topology/data").json()

    nodes = {n["id"]: n for n in data["nodes"]}
    assert nodes[f"entry-{host}"]["external"] is True
    assert {"from": f"entry-{on_vps}", "to": f"entry-{host}"} in data["edges"]
    assert not [e for e in data["edges"] if e["from"] == f"entry-{alone}"]
    assert not [n for n in data["nodes"] if n.get("kind") == "unmanaged"]
