"""Übersicht als 3D-Karte: Bereiche (Proxmox-Host, eigenständig, ohne Maschine, extern),
Maschinen mit ihren Diensten, Zustände, Kennzahlen — und die Seite selbst."""
import json
import re

from fastapi.testclient import TestClient

from app import models, overview, settings, update_status
from app.main import app
from tests.conftest import make_entry
from tests.test_dockhand_routes import _login


def _host(name, address, **options):
    return make_entry(type="host", name=name, target_address=address, target_port=None, scheme=None,
                      options=json.dumps(options) if options else None)


def _build(kuma=None):
    kuma = kuma or {}
    return overview.build(kuma_for=lambda e: kuma.get(e["name"]),
                          entry_url=lambda e: f"https://{e['name']}" if e["type"] == "service" else None)


def _seed():
    node = _host("pve1.int.example.invalid", "10.0.0.2")
    web = _host("web.int.example.invalid", "10.0.0.20", proxmox_source_id=1, proxmox_node="pve1")
    _host("db.int.example.invalid", "10.0.0.21", proxmox_source_id=1, proxmox_node="pve1")
    nas = _host("nas.int.example.invalid", "10.0.0.30")
    make_entry(name="shop.int.example.invalid", target_address="10.0.0.20", target_port=8080)
    make_entry(name="blog.int.example.invalid", target_address="web.int.example.invalid", target_port=8081, enabled=0)
    make_entry(name="pve.int.example.invalid", target_address="10.0.0.2", target_port=8006)
    make_entry(name="kamera.int.example.invalid", target_address="10.0.0.77", target_port=80)
    models.create_entry(type="service", name="status.example.org", enabled=1, explicit_dns=0, target_address="",
                        target_port=None, scheme="https", options=None, note=None, external=1)
    return node, web, nas


def test_groups_machines_and_services():
    node, web, nas = _seed()
    data = _build()
    groups = {g["id"]: g for g in data["groups"]}
    assert list(groups) == ["pve-pve1", "standalone", "loose", "external"]

    pve = groups["pve-pve1"]
    assert pve["kind"] == "proxmox" and pve["label"] == "pve1"
    # der Proxmox-Host selbst steht vorn und ist als solcher erkannt (über den Namen)
    assert [m["short"] for m in pve["machines"]] == ["pve1", "db", "web"]
    assert pve["machines"][0]["kind"] == "node" and pve["node_machine"] == f"m{node['id']}"
    assert [s["short"] for s in pve["machines"][0]["services"]] == ["pve"]
    shop, blog = pve["machines"][2]["services"]   # nach Adresse und nach Name zugeordnet
    assert (shop["short"], shop["open"], shop["state"]) == ("shop", "https://shop.int.example.invalid", "none")
    assert blog["state"] == "off" and not blog["enabled"]
    assert pve["machines"][2]["hub"] == f"/entries/{web['id']}" and f"from_host={web['id']}" in pve["machines"][2]["new_service"]
    assert pve["services"] == 3

    assert [m["key"] for m in groups["standalone"]["machines"]] == [f"m{nas['id']}"]
    loose = groups["loose"]["machines"][0]   # Dienst ohne Maschine: Platzhalter je Adresse
    assert loose["id"] is None and loose["name"] == "10.0.0.77" and loose["kind"] == "address"
    assert "address=10.0.0.77" in loose["new_machine"] and len(loose["services"]) == 1
    external = groups["external"]["machines"][0]
    assert external["name"] == "status.example.org" and external["services"][0]["external"]

    assert data["stats"]["machines"] == 4 and data["stats"]["services"] == 5 and data["stats"]["groups"] == 4
    assert data["attention"] == [] and data["stats"]["monitored"] == 0


def test_states_attention_and_stats(monkeypatch):
    _, web, nas = _seed()
    info = {"count": 3, "security": 2, "reboot": True, "reachable": True, "checked": None, "check_error": None,
            "system": "nas", "system_id": 1, "dashboard_id": 1}
    monkeypatch.setattr(update_status, "host_update_info", lambda e: info if e["id"] == nas["id"] else None)
    monkeypatch.setattr(update_status, "host_container_updates", lambda e: {
        "count": 2, "containers": [{"name": "immich", "image": "immich:release"}, {"name": "redis", "image": "redis:7"}],
        "total": 5, "environment": "NAS", "environment_id": 3, "connection_id": 1, "linked": True} if e["id"] == nas["id"] else None)
    monkeypatch.setattr(update_status, "service_container", lambda e: {
        "id": "c1", "name": "pve-ui", "image": "pve:1", "state": "running", "environment": "PVE", "environment_id": 1,
        "connection_id": 1, "has_update": True} if e["name"].startswith("pve.") else None)
    down = {"label": "offline", "variant": "error", "status": 0, "detail": "seit 5 min", "monitor_url": "https://kuma/1"}
    up = {"label": "online", "variant": "success", "status": 1, "detail": "20 ms", "monitor_url": None}
    data = _build({"shop.int.example.invalid": down, "web.int.example.invalid": up, "db.int.example.invalid": up})
    machines = {m["short"]: m for g in data["groups"] for m in g["machines"]}

    assert machines["web"]["state"] == "ok" and machines["web"]["services"][0]["state"] == "error"
    assert machines["web"]["services"][0]["badges"][0]["href"] == "https://kuma/1"
    nas_view = machines["nas"]
    assert nas_view["state"] == "warn"
    assert [b["label"] for b in nas_view["badges"]] == ["3 Paket-Updates", "Neustart nötig", "2 Container-Updates", "Docker"]
    assert "immich, redis" in nas_view["badges"][2]["title"] and nas_view["updates"] == 5
    assert nas_view["pkg_updates"]["security"] == 2 and nas_view["container_updates"]["environment"] == "NAS"
    assert machines["pve1"]["services"][0]["container"]["image"] == "pve:1"
    assert machines["pve1"]["services"][0]["state"] == "warn"
    # schlimmstes zuerst; der Dienst verweist auf seine Maschine
    assert [(a["name"].split(".")[0], a["state"]) for a in data["attention"]] == [("shop", "error"), ("nas", "warn"), ("pve", "warn")]
    assert data["attention"][0]["key"] == f"m{web['id']}" and data["attention"][0]["reason"] == "nicht erreichbar"
    stats = data["stats"]
    assert (stats["online"], stats["offline"], stats["monitored"], stats["updates"], stats["attention"]) == (2, 1, 3, 2, 3)
    assert (stats["update_packages"], stats["update_containers"]) == (3, 3)   # 2 auf der NAS + 1 am Dienst
    pve = data["groups"][0]
    assert pve["counts"]["error"] == 1 and pve["counts"]["warn"] == 1 and pve["counts"]["ok"] == 1


def test_node_from_hardware_cache():
    guest = _host("app.int.example.invalid", "10.0.0.40")
    models.set_hardware_cache(guest["id"], "success", data={
        "kind": "lxc", "node": {"name": "pve9", "ip": "10.0.0.9", "source": "Keller"}, "guest": {"vmid": 100, "type": "lxc"}})
    node = _host("host-pve9.int.example.invalid", "10.0.0.9")   # über die Adresse des Nodes erkannt
    group = _build()["groups"][0]
    assert group["id"] == "pve-pve9" and group["sub"] == "Proxmox-Host · 10.0.0.9 · Keller"
    assert group["node_machine"] == f"m{node['id']}"
    assert [(m["short"], m["kind"]) for m in group["machines"]] == [("host-pve9", "node"), ("app", "lxc")]


def test_home_page_and_list(capsys):
    _, web, _ = _seed()
    with TestClient(app) as client:
        _login(client, capsys)
        home = client.get("/")
        assert home.status_code == 200 and 'id="h3d-stage"' in home.text
        data = json.loads(re.search(r'<script type="application/json" id="h3d-data">(.*?)</script>', home.text, re.S).group(1))
        assert [g["id"] for g in data["groups"]] == ["pve-pve1", "standalone", "loose", "external"]
        assert re.search(r'src="/static/home3d\.js\?v=[0-9a-f]+"', home.text)
        assert 'href="/list?type=host"' in home.text and ">Liste<" in home.text.replace("</svg>", ">")
        assert "Erreichbar" not in home.text   # Kachel nur mit Uptime Kuma

        listing = client.get("/list")
        assert "shop.int.example.invalid" in listing.text and 'id="entries-table"' in listing.text
        assert 'href="/list?type=service"' in listing.text
        # Löschen führt zurück zur Liste
        resp = client.post(f"/entries/{web['id']}/delete", follow_redirects=False)
        assert resp.headers["location"].startswith("/list")


def test_host_label_skips_prefix():
    """Maschinen heißen host.<name>.<zone> — aufs Schild gehört <name>, nicht „host“."""
    settings.set("host_prefix", "host.")
    _host("host.nas.home.example.invalid", "10.0.0.30")
    _host("host.web.home.example.invalid", "10.0.0.31")
    make_entry(name="grafana.home.example.invalid", target_address="10.0.0.31", target_port=3000)
    machines = _build()["groups"][0]["machines"]
    assert [m["short"] for m in machines] == ["nas", "web"]
    assert machines[1]["services"][0]["short"] == "grafana"
    # auch ohne (bzw. nach geändertem) Präfix in den Einstellungen
    settings.set("host_prefix", "")
    assert [m["short"] for m in _build()["groups"][0]["machines"]] == ["nas", "web"]
    assert overview._short("10.0.0.5") == "10.0.0.5" and overview._short("host-pve9.int.invalid") == "host-pve9"
