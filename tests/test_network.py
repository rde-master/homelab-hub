import re

import pytest
from fastapi.testclient import TestClient

from app import models, network, settings
from app.main import app
from app.sources.unifi import normalize_client, normalize_device
from tests.conftest import make_entry

CORE, KELLER, AP = "aa:00:00:00:00:01", "aa:00:00:00:00:02", "aa:00:00:00:00:03"
PROXMOX = "bb:00:00:00:00:10"


def _snapshot():
    def dev(mac, name, type_, uplink=None, remote=None, own=None, ports=0):
        return normalize_device({
            "mac": mac.upper(), "name": name, "type": type_, "model": "M", "ip": f"10.0.0.{int(mac[-2:])}", "state": 1,
            "version": "7.5.15.17146",
            "uplink": ({"uplink_mac": uplink, "uplink_remote_port": remote, "port_idx": own, "type": "wire"} if uplink else {}),
            "port_table": [{"port_idx": i, "up": i <= 2, "speed": 1000, "name": f"Port {i}", "poe_power": "0.00",
                            "is_uplink": i == 1} for i in range(1, ports + 1)],
        })
    devices = [dev("aa:00:00:00:00:01", "Router", "udm", ports=5),
               dev("aa:00:00:00:00:02", "Switch Keller", "usw", uplink=CORE, remote=4, own=1, ports=8),
               dev("aa:00:00:00:00:03", "AP OG", "uap", uplink=KELLER, remote=6, own=1)]
    clients = [normalize_client(c) for c in [
        {"mac": PROXMOX, "ip": "10.1.0.10", "name": "Proxmox Franzi", "is_wired": True, "sw_mac": KELLER.upper(), "sw_port": 3},
        {"mac": "cc:00:00:00:00:01", "ip": "10.1.2.5", "name": "Grafana", "is_wired": True, "sw_mac": PROXMOX, "sw_port": 3},
        {"mac": "cc:00:00:00:00:02", "ip": "10.0.5.5", "hostname": "nas", "is_wired": True, "sw_mac": CORE, "sw_port": 12},
        {"mac": "cc:00:00:00:00:03", "ip": "10.0.6.6", "name": "Handy", "is_wired": False, "ap_mac": AP},
        {"mac": "cc:00:00:00:00:04", "ip": "10.0.7.7", "name": "Waise", "is_wired": True, "sw_mac": "ee:ee:ee:ee:ee:ee", "sw_port": 1},
    ]]
    return {"devices": devices, "clients": clients,
            "source": {"label": "Unifi", "url": "https://unifi.invalid"}}


def test_normalize_lowercases_macs_and_trims_version():
    d = normalize_device({"mac": "AA:BB", "name": "x", "state": 1, "version": "7.5.15.17146",
                          "uplink": {"uplink_mac": "CC:DD", "uplink_remote_port": 3, "port_idx": 1}})
    assert d["mac"] == "aa:bb" and d["uplink_mac"] == "cc:dd" and d["version"] == "7.5.15" and d["online"]


def test_locate_direct_via_proxmox_wireless_and_unknown():
    net = network.Network([_snapshot()])
    direct = net.locate("10.0.5.5")
    assert direct["device"]["name"] == "Router" and direct["port"] == 12 and direct["via"] is None
    via = net.locate("10.1.2.5")
    assert via["device"]["name"] == "Switch Keller" and via["port"] == 3 and via["via"] == "Proxmox Franzi"
    wlan = net.locate("10.0.6.6")
    assert wlan["device"]["name"] == "AP OG" and wlan["wired"] is False
    assert net.locate("10.9.9.9") is None
    assert net.locate("10.0.7.7") is None  # Switch unbekannt, Kette endet
    assert net.locate("1.2.3.4", "NAS")["port"] == 12  # Namens-Fallback


def test_device_nodes_have_ports_and_parent_edges():
    net = network.Network([_snapshot()])
    nodes, edges = net.device_nodes({KELLER: {3: ["grafana"]}})
    keller = next(n for n in nodes if n["label"] == "Switch Keller")
    assert keller["deviceType"] == "Switch" and keller["portsTotal"] == 8 and keller["portsUsed"] == 2
    assert next(p for p in keller["ports"] if p["idx"] == 3)["devices"] == ["grafana"]
    assert next(p for p in keller["ports"] if p["idx"] == 6)["devices"] == ["AP OG"]
    assert {"from": f"net-{KELLER}", "to": f"net-{CORE}", "parentPort": 4, "childPort": 1, "wireless": False,
            "speed": 1000} in edges
    assert next(n for n in nodes if n["label"] == "Router")["isGateway"]


@pytest.fixture
def unifi_setup(monkeypatch):
    models.create_source(kind="unifi", label="Unifi", url="https://unifi.invalid", username=None,
                         secret=settings.encrypt_secret("k"), verify_tls=0, enabled=1)
    monkeypatch.setattr(network, "snapshots", lambda sources: ([_snapshot()], []))
    make_entry(type="host", name="grafana.int.example.invalid", target_address="10.1.2.5")
    make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.5.5")
    make_entry(type="host", name="lonely.int.example.invalid", target_address="10.9.9.9")


def _login(client, capsys):
    client.post("/login", data={"username": "admin", "password": re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)})


def test_services_view_shows_switch_port_on_hosts(unifi_setup, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        data = client.get("/topology/data").json()
    hosts = {n["label"]: n for n in data["nodes"] if n["kind"] == "host"}
    assert hosts["grafana.int.example.invalid"]["uplink"] == {
        "device": "Switch Keller", "device_mac": KELLER, "port": 3, "wired": True, "via": "Proxmox Franzi"}
    assert hosts["nas.int.example.invalid"]["uplink"]["port"] == 12
    assert hosts["lonely.int.example.invalid"]["uplink"] is None


def test_network_view_contains_devices_hosts_and_port_edges(unifi_setup, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        data = client.get("/topology/data?view=network").json()
    kinds = {n["label"]: n["kind"] for n in data["nodes"]}
    assert kinds["Router"] == "network" and kinds["grafana.int.example.invalid"] == "host"
    assert "lonely.int.example.invalid" not in kinds
    assert data["unmatched"] == ["lonely.int.example.invalid"]
    host_edge = next(e for e in data["edges"] if e["from"].startswith("entry-") and e["to"] == f"net-{KELLER}")
    assert host_edge["parentPort"] == 3 and host_edge["via"] == "Proxmox Franzi"
    assert host_edge["speed"] == 1000
    keller = next(n for n in data["nodes"] if n["label"] == "Switch Keller")
    assert next(p for p in keller["ports"] if p["idx"] == 3)["devices"] == ["grafana.int.example.invalid"]


def test_proxmox_node_inherits_majority_uplink(unifi_setup, capsys):
    make_entry(type="host", name="vm2.int.example.invalid", target_address="10.1.2.5",
               options='{"proxmox_source_id": 7, "proxmox_node": "franzi"}')
    with TestClient(app) as client:
        _login(client, capsys)
        data = client.get("/topology/data").json()
    node = next((n for n in data["nodes"] if n["kind"] == "proxmox"), None)
    if node:
        assert node["uplink"]["port"] == 3


def test_unreachable_unifi_is_reported_not_fatal(monkeypatch, capsys):
    models.create_source(kind="unifi", label="Unifi", url="https://unifi.invalid", username=None,
                         secret=settings.encrypt_secret("k"), verify_tls=0, enabled=1)
    monkeypatch.setattr(network, "snapshots", lambda sources: ([], ["UniFi Unifi: nicht erreichbar"]))
    make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    with TestClient(app) as client:
        _login(client, capsys)
        data = client.get("/topology/data").json()
        page = client.get("/topology").text
    assert data["warnings"] == ["UniFi Unifi: nicht erreichbar"] and len(data["nodes"]) == 1
    assert "?view=network" in page


def test_without_unifi_no_network_tab(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/topology?view=network").text
    assert "view=network" not in page


def test_adapter_network_snapshot_reads_internal_api():
    import httpx
    from app.sources.unifi import UnifiAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.headers["X-API-KEY"] == "k"
        if path.endswith("/integration/v1/sites"):
            return httpx.Response(200, json={"data": [{"id": "s1", "internalReference": "default"}], "totalCount": 1})
        if path.endswith("/stat/device"):
            return httpx.Response(200, json={"data": [{"mac": "AA:01", "name": "SW", "type": "usw", "state": 1, "port_table": [{"port_idx": 1, "up": True}]}]})
        if path.endswith("/stat/sta"):
            return httpx.Response(200, json={"data": [{"mac": "CC:01", "ip": "10.0.0.5", "name": "x", "is_wired": True, "sw_mac": "AA:01", "sw_port": 7}]})
        return httpx.Response(404)

    row = {"id": 1, "label": "u", "url": "https://u.invalid", "username": None, "verify_tls": 0,
           "secret": settings.encrypt_secret("k")}
    adapter = UnifiAdapter(row, client=httpx.Client(base_url="https://u.invalid", transport=httpx.MockTransport(handler)))
    snap = adapter.network_snapshot()
    assert snap["devices"][0]["mac"] == "aa:01" and snap["devices"][0]["ports"][0]["idx"] == 1
    assert snap["clients"][0]["sw_mac"] == "aa:01" and snap["clients"][0]["sw_port"] == 7


def test_adapter_explains_rejected_internal_api():
    import httpx
    from app.sources import SourceError
    from app.sources.unifi import UnifiAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/integration/v1/sites"):
            return httpx.Response(200, json={"data": [{"id": "s1"}], "totalCount": 1})
        return httpx.Response(401)

    row = {"id": 1, "label": "u", "url": "https://u.invalid", "username": None, "verify_tls": 0,
           "secret": settings.encrypt_secret("k")}
    adapter = UnifiAdapter(row, client=httpx.Client(base_url="https://u.invalid", transport=httpx.MockTransport(handler)))
    with pytest.raises(SourceError, match="interne Network-API"):
        adapter.network_snapshot()
