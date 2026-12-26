"""IP-Adressen für Neues vormerken: eigene Zählung und Kennzeichnung, nächste freie
Adresse, Einlösen beim Anlegen des Eintrags, Zustände und Handlungsbedarf."""
import re
import sqlite3
from datetime import date

from fastapi.testclient import TestClient

from app import attention, ipam, models, network, settings
from app.main import app
from tests.conftest import make_entry
from tests.test_network import _snapshot


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _category(**overrides):
    fields, error = ipam.validate_category({"name": "Server", "network": "10.0.0.0/24", "range_start": "10.0.0.10",
                                            "range_end": "10.0.0.29", **overrides})
    assert error is None, error
    return models.create_ip_category(**fields)


def _plan(address, label="neuer NAS", **extra):
    fields, error = ipam.validate_reservation({"address": address, "label": label, "kind": "planned", **extra})
    assert error is None, error
    return models.create_ip_reservation(**fields)


def test_validate_planned_fields():
    fields, _ = ipam.validate_reservation({"address": "10.0.0.5", "label": "x", "kind": "planned",
                                           "planned_type": "service", "due": "2027-01-31", "mac": "AA"})
    assert (fields["kind"], fields["planned_type"], fields["due"]) == ("planned", "service", "2027-01-31")
    assert ipam.validate_reservation({"address": "10.0.0.5", "label": "x", "kind": "planned", "due": "morgen"})[1]
    fixed, _ = ipam.validate_reservation({"address": "10.0.0.5", "label": "x", "due": "2027-01-31"})
    assert fixed["kind"] == "fixed" and fixed["due"] is None and fixed["planned_type"] is None
    weird, _ = ipam.validate_reservation({"address": "10.0.0.5", "label": "x", "kind": "planned", "planned_type": "rakete"})
    assert weird["planned_type"] == "host"


def test_planned_is_counted_and_marked_separately():
    cid = _category()
    make_entry(type="host", name="srv", target_address="10.0.0.10", target_port=None, scheme=None)
    models.create_ip_reservation(address="10.0.0.11", label="Drucker")
    _plan("10.0.0.12")
    _plan("10.0.0.20", address_end="10.0.0.21", label="Cluster")
    _plan("10.9.9.9", label="außerhalb")

    s = ipam.detail(cid, include_unifi=False)
    by_ip = {a["ip"]: a for a in s["addresses"]}
    assert (s["used"], s["reserved"], s["planned"], s["free"]) == (1, 1, 3, 20 - 5)
    assert by_ip["10.0.0.12"]["status"] == "planned" and by_ip["10.0.0.11"]["status"] == "reserved"
    assert by_ip["10.0.0.12"]["label"] == "neuer NAS"
    assert s["next_free"] == ["10.0.0.13"]
    assert ipam.free_addresses(cid, 3) == ["10.0.0.13", "10.0.0.14", "10.0.0.15"]
    data = ipam.overview(include_unifi=False)
    assert data["totals"]["planned"] == 3 and data["orphans"] == []  # Vormerkung außerhalb ist kein „ohne Kategorie“
    assert [p["label"] for p in data["planned"]] == ["neuer NAS", "Cluster", "außerhalb"]
    assert data["planned"][0]["category"]["id"] == cid and data["planned"][2]["category"] is None


def test_states_open_fulfilled_partial_overdue_busy(monkeypatch):
    _category()
    _plan("10.0.0.12", label="offen", due="2999-01-01")
    _plan("10.0.0.13", label="eingelöst")
    _plan("10.0.0.14", address_end="10.0.0.15", label="halb")
    _plan("10.0.0.16", label="spät", due="2020-01-01")
    _plan("10.0.0.6", label="besetzt")   # 10.0.0.6 hat im UniFi-Schnappschuss ein Handy
    make_entry(type="host", name="neu", target_address="10.0.0.13", target_port=None, scheme=None)
    make_entry(name="dienst", target_address="10.0.0.14")
    models.create_source(kind="unifi", label="Unifi", url="https://unifi.invalid", username=None,
                         secret=settings.encrypt_secret("k"), verify_tls=0, enabled=1)
    snap = _snapshot()
    snap["clients"][3]["ip"] = "10.0.0.6"
    monkeypatch.setattr(network, "snapshots", lambda sources: ([snap], []))

    usage, _ = ipam.collect_usage()
    states = {p["label"]: p["state"] for p in ipam.planned_list(usage, models.list_ip_categories(), today=date(2026, 6, 1))}
    assert states == {"offen": "open", "eingelöst": "fulfilled", "halb": "partial", "spät": "overdue", "besetzt": "busy"}
    assert usage[(4, int(ipam.parse_ip("10.0.0.13")))]["fulfilled"] is True
    assert usage[(4, int(ipam.parse_ip("10.0.0.6")))]["planned_busy"] is True


def test_routes_reserve_next_free_several_and_refuse_clashes(capsys):
    cid = _category()
    make_entry(type="host", name="srv", target_address="10.0.0.10", target_port=None, scheme=None)
    with TestClient(app) as client:
        _login(client, capsys)
        one = client.post("/ipam/reservations/new", data={"kind": "planned", "category_id": cid, "label": "NAS",
                                                          "planned_type": "host", "due": "2027-02-01", "next": "/ipam"},
                          follow_redirects=False)
        three = client.post("/ipam/reservations/new", data={"kind": "planned", "category_id": cid, "label": "k8s",
                                                            "count": "3", "planned_type": "host"}, follow_redirects=False)
        clash = client.post("/ipam/reservations/new", data={"kind": "planned", "address": "10.0.0.12", "label": "x"},
                            follow_redirects=False)
        used = client.post("/ipam/reservations/new", data={"kind": "planned", "address": "10.0.0.10", "label": "x"},
                           follow_redirects=False)
        too_many = client.post("/ipam/reservations/new", data={"kind": "planned", "category_id": cid, "label": "x",
                                                               "count": "30"}, follow_redirects=False)
        fixed = client.post("/ipam/reservations/new", data={"kind": "fixed", "address": "10.0.0.29", "label": "Drucker"},
                            follow_redirects=False)
        page = client.get("/ipam")
        detail = client.get(f"/ipam/{cid}")

    plans = [r for r in models.list_ip_reservations() if r["kind"] == "planned"]
    assert "Vorgemerkt" in one.headers["location"]
    assert [(r["address"], r["label"]) for r in plans] == [
        ("10.0.0.11", "NAS"), ("10.0.0.12", "k8s (1/3)"), ("10.0.0.13", "k8s (2/3)"), ("10.0.0.14", "k8s (3/3)")]
    assert plans[0]["due"] == "2027-02-01" and plans[0]["created_by"] == "admin"
    assert "error=" in clash.headers["location"] and "error=" in used.headers["location"]
    assert "error=" in too_many.headers["location"] and "nur+noch" in too_many.headers["location"]
    assert "Reserviert" in fixed.headers["location"]
    assert page.status_code == 200
    assert page.text.count('data-planned="') == 4 and "Für Neues vorgemerkt" in page.text
    assert "Feste Reservierungen" in page.text and "Drucker" in page.text
    assert detail.status_code == 200 and "vorgemerkt</span>" in detail.text and "Nächste freie vormerken" in detail.text
    assert "/entries/new?type=host&amp;address=10.0.0.11" in page.text


def test_creating_the_entry_redeems_the_plan(capsys):
    _category()
    _plan("10.0.0.15", label="NAS neu")
    _plan("10.0.0.16", address_end="10.0.0.17", label="Bereich")
    with TestClient(app) as client:
        _login(client, capsys)
        form = client.get("/entries/new?type=host")
        resp = client.post("/entries/new", data={"type": "host", "name": "nas", "target_address": "10.0.0.15",
                                                 "enabled": "on"}, follow_redirects=False)
    assert "data-planned-choices" in form.text and 'data-ip="10.0.0.15"' in form.text
    assert 'data-ip="10.0.0.16"' not in form.text  # Bereiche nicht als Einzeladresse anbieten
    assert resp.status_code == 303
    assert [r["label"] for r in models.list_ip_reservations()] == ["Bereich"]
    assert any(e["event"] == "vormerkung_eingeloest" for e in models.list_audit(limit=10))


def test_attention_offers_cleanup_and_overdue(capsys):
    _category()
    fulfilled = _plan("10.0.0.13", label="schon da")
    _plan("10.0.0.14", label="zu spät", due="2020-01-01")
    _plan("10.0.0.15", label="läuft noch")
    make_entry(type="host", name="da", target_address="10.0.0.13", target_port=None, scheme=None)
    from app.main import _overview_data
    items = [i for i in attention.collect(_overview_data()[0]) if i["what"] == "IP-Vormerkung"]
    assert [i["title"] for i in items] == ["schon da", "zu spät"]
    assert items[0]["action"]["url"] == f"/ipam/reservations/{fulfilled}/delete"
    assert items[1]["href"].startswith("/entries/new?type=host&address=10.0.0.14")
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post(items[0]["action"]["url"], data=items[0]["action"]["fields"], follow_redirects=False)
    assert resp.headers["location"].startswith("/attention?msg=")
    assert models.get_ip_reservation(fulfilled) is None


def test_old_reservations_table_is_migrated(tmp_path, monkeypatch):
    db = tmp_path / "alt.db"
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE ip_reservations (id INTEGER PRIMARY KEY, address TEXT NOT NULL, address_end TEXT,
                    label TEXT NOT NULL, mac TEXT, note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute("INSERT INTO ip_reservations (address, label, created_at, updated_at) VALUES ('10.0.0.9', 'DHCP', 'x', 'x')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("DOMAINHUB_DB_PATH", str(db))
    models.init_db()
    models.init_db()
    assert models.list_ip_reservations()[0]["kind"] == "fixed"
