"""IP-Adressverwaltung: Kategorien, Belegung durch Einträge, Reservierungen
und UniFi-Clients, freie Bereiche."""
import re

from fastapi.testclient import TestClient

from app import ipam, models, network, settings
from app.main import app
from tests.conftest import make_entry
from tests.test_network import _snapshot


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _category(**overrides):
    fields, error = ipam.validate_category({"name": "Server", "network": "10.0.0.0/24", **overrides})
    assert error is None, error
    return models.create_ip_category(**fields)


def test_validate_category_rules():
    assert ipam.validate_category({"name": "", "network": "10.0.0.0/24"})[1]
    assert ipam.validate_category({"name": "x", "network": "kein netz"})[1]
    assert "innerhalb" in ipam.validate_category({"name": "x", "network": "10.0.0.0/24", "range_start": "10.0.1.5"})[1]
    assert ipam.validate_category({"name": "x", "network": "10.0.0.0/24", "range_start": "10.0.0.50",
                                   "range_end": "10.0.0.10"})[1]
    assert ipam.validate_category({"name": "x", "network": "10.0.0.0/24", "vlan": "5000"})[1]
    fields, _ = ipam.validate_category({"name": "x", "network": "10.0.0.7/24", "color": "bogus"})
    assert fields["network"] == "10.0.0.0/24" and fields["color"] == "primary"


def test_summary_counts_hosts_services_reservations_and_gateway():
    host = make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.0.10", target_port=None, scheme=None)
    make_entry(name="app.int.example.invalid", target_address="10.0.0.10")
    make_entry(name="other.int.example.invalid", target_address="10.0.0.20")
    make_entry(type="host", name="ext", target_address="hostname.invalid", target_port=None, scheme=None)
    models.create_ip_reservation(address="10.0.0.100", address_end="10.0.0.109", label="DHCP", mac=None, note=None)
    cid = _category(gateway="10.0.0.1")

    s = ipam.detail(cid, include_unifi=False)
    assert (s["start"], s["end"], s["size"]) == ("10.0.0.1", "10.0.0.254", 254)
    # .10 und .20 belegt, Gateway .1 zählt mit, 10 Adressen reserviert
    assert s["used"] == 3 and s["reserved"] == 10 and s["free"] == 254 - 3 - 10
    assert s["hosts"] == 1 and s["services"] == 2
    ten = next(a for a in s["addresses"] if a["ip"] == "10.0.0.10")
    assert ten["hosts"][0]["id"] == host["id"] and ten["label"] == "nas.int.example.invalid"
    assert s["next_free"] == ["10.0.0.2"]
    assert {"start": "10.0.0.110", "end": "10.0.0.254", "size": 145} in s["free_blocks"]


def test_smallest_category_wins_and_orphans_are_listed():
    make_entry(type="host", name="srv", target_address="10.0.0.15", target_port=None, scheme=None)
    make_entry(type="host", name="pc", target_address="10.0.0.200", target_port=None, scheme=None)
    make_entry(type="host", name="iot", target_address="10.9.0.5", target_port=None, scheme=None)
    whole = _category(name="Heimnetz")
    servers = _category(name="Server", range_start="10.0.0.10", range_end="10.0.0.49")

    data = ipam.overview(include_unifi=False)
    by_id = {s["category"]["id"]: s for s in data["summaries"]}
    assert [a["ip"] for a in by_id[servers]["addresses"]] == ["10.0.0.15"]
    assert [a["ip"] for a in by_id[whole]["addresses"]] == ["10.0.0.200"]
    assert by_id[servers]["size"] == 40
    # Der Server-Bereich zählt nur dort, nicht noch einmal als frei im Heimnetz
    assert by_id[whole]["size"] == 254 - 40 and by_id[whole]["free"] == 254 - 40 - 1
    assert by_id[whole]["next_free"] == ["10.0.0.1"]
    assert {"start": "10.0.0.50", "end": "10.0.0.199", "size": 150} in by_id[whole]["free_blocks"]
    assert data["totals"]["size"] == 254
    rows = ipam.full_list(ipam.detail(whole, include_unifi=False))
    child = next(r for r in rows if r["status"] == "child")
    assert (child["ip"], child["ip_end"], child["children"][0]["id"]) == ("10.0.0.10", "10.0.0.49", servers)
    assert len(rows) == 254 - 40 + 1
    assert [o["ip"] for o in data["orphans"]] == ["10.9.0.5"]
    assert data["suggestions"] == [{"network": "10.9.0.0/24", "count": 1}]
    assert ipam.detail(whole, include_unifi=False)["children"][0]["id"] == servers


def test_conflict_when_two_hosts_share_an_ip():
    make_entry(type="host", name="a", target_address="10.0.0.5", target_port=None, scheme=None)
    make_entry(type="host", name="b", target_address="10.0.0.5", target_port=None, scheme=None)
    cid = _category()
    assert ipam.detail(cid, include_unifi=False)["conflicts"] == 1


def test_full_list_and_small_networks():
    cid = _category(network="10.0.0.0/29", gateway="10.0.0.1")
    s = ipam.detail(cid, include_unifi=False)
    rows = ipam.full_list(s)
    assert [r["status"] for r in rows] == ["gateway"] + ["free"] * 5
    single = _category(name="Einzeln", network="10.5.5.5/32")
    assert ipam.detail(single, include_unifi=False)["size"] == 1


def test_unifi_clients_count_as_seen(monkeypatch):
    models.create_source(kind="unifi", label="Unifi", url="https://unifi.invalid", username=None,
                         secret=settings.encrypt_secret("k"), verify_tls=0, enabled=1)
    monkeypatch.setattr(network, "snapshots", lambda sources: ([_snapshot()], []))
    make_entry(type="host", name="nas", target_address="10.0.5.5", target_port=None, scheme=None)
    cid = _category(network="10.0.0.0/16")
    s = ipam.detail(cid)
    nas = next(a for a in s["addresses"] if a["ip"] == "10.0.5.5")
    assert nas["status"] == "used" and nas["clients"][0]["uplink"]["device"] == "Router"
    handy = next(a for a in s["addresses"] if a["ip"] == "10.0.6.6")
    assert handy["status"] == "seen" and handy["label"] == "Handy"
    router = next(a for a in s["addresses"] if a["ip"] == "10.0.0.1")
    assert router["clients"][0]["device"] == "Router"


def test_routes_create_reserve_and_render(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        make_entry(type="host", name="nas.int.example.invalid", target_address="192.168.1.10", target_port=None, scheme=None)
        assert client.get("/ipam").status_code == 200

        resp = client.post("/ipam/new", data={"name": "LAN", "network": "192.168.1.0/24", "range_start": "",
                                              "range_end": "", "gateway": "192.168.1.1", "vlan": "", "color": "success",
                                              "note": ""}, follow_redirects=False)
        assert resp.status_code == 303
        cid = int(re.search(r"/ipam/(\d+)", resp.headers["location"]).group(1))

        bad = client.post("/ipam/new", data={"name": "x", "network": "nope"})
        assert "CIDR" in bad.text

        resp = client.post("/ipam/reservations/new", data={"address": "192.168.1.50", "label": "Drucker",
                                                           "next": f"/ipam/{cid}"}, follow_redirects=False)
        assert resp.headers["location"].startswith(f"/ipam/{cid}?msg=")

        page = client.get(f"/ipam/{cid}")
        assert "nas.int.example.invalid" in page.text and "Drucker" in page.text and "192.168.1.2" in page.text
        assert client.get(f"/ipam/{cid}?all=1").text.count("reservieren") > 200
        assert client.get(f"/ipam/{cid}/next-free").json() == {"address": "192.168.1.2"}
        overview = client.get("/ipam").text
        assert "LAN" in overview and "251" in overview  # 254 − Gateway − NAS − Drucker

        rid = models.list_ip_reservations()[0]["id"]
        client.post(f"/ipam/reservations/{rid}/delete", data={"next": "https://evil.invalid"})
        assert models.list_ip_reservations() == []

        assert client.post(f"/ipam/{cid}/edit", data={"name": "LAN neu", "network": "192.168.1.0/24",
                                                      "color": "info"}).status_code == 200
        assert models.get_ip_category(cid)["name"] == "LAN neu"
        client.post(f"/ipam/{cid}/delete")
        assert models.list_ip_categories() == []
        assert any(a["category"] == "ipam" for a in models.list_audit())


def _cache_guest(entry_id, ip, vmid=101, node="pve1", node_ip="10.0.0.2"):
    models.set_hardware_cache(entry_id, "success", data={
        "kind": "qemu",
        "guest": {"type": "qemu", "vmid": vmid, "node": node, "status": "running",
                  "nics": [{"name": "net0", "bridge": "vmbr1", "vlan": "20", "ipv4": [ip]}]},
        "node": {"name": node, "ip": node_ip, "source": "PVE",
                 "bridges": {"vmbr1": {"name": "vmbr1", "ports": ["enp3s0"], "address": None}}},
    })


def test_virtual_category_shows_proxmox_connection(capsys):
    node = make_entry(type="host", name="pve1", target_address="10.0.0.2", target_port=None, scheme=None)
    vm = make_entry(type="host", name="vm-web", target_address="10.0.0.30", target_port=None, scheme=None)
    make_entry(type="host", name="ohne-stand", target_address="10.0.0.31", target_port=None, scheme=None)
    _cache_guest(vm["id"], "10.0.0.30")
    models.set_hardware_cache(node["id"], "success", data={
        "kind": "proxmox_node", "guest": None,
        "node": {"name": "pve1", "ip": "10.0.0.2", "bridges": {"vmbr0": {"name": "vmbr0", "ports": ["eno1"], "address": "10.0.0.2/24"}}}})

    plain = _category(name="LAN")
    assert ipam.detail(plain, include_unifi=False)["proxmox_nodes"] == []

    fields, _ = ipam.validate_category({"name": "VMs", "network": "10.0.0.0/24", "range_start": "10.0.0.20",
                                        "range_end": "10.0.0.40", "virtual": "1"})
    assert fields["virtual"] == 1
    cid = models.create_ip_category(**fields)
    s = ipam.detail(cid, include_unifi=False)
    link = next(a for a in s["addresses"] if a["ip"] == "10.0.0.30")["hosts"][0]["proxmox"]
    assert link["node"] == "pve1" and link["vmid"] == 101 and link["bridge"] == "vmbr1"
    assert link["ports"] == ["enp3s0"] and link["vlan"] == "20" and link["node_entry"]["id"] == node["id"]
    assert [(n["node"], n["guests"]) for n in s["proxmox_nodes"]] == [("pve1", 1), (None, 1)]
    host_link = next(a for a in ipam.collect_usage(False)[0].values() if a["ip"] == "10.0.0.2")["hosts"][0]["proxmox"]
    assert host_link["self"] and host_link["bridge"] == "vmbr0" and host_link["ports"] == ["eno1"]

    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/ipam/{cid}").text
        assert "Proxmox-Host" in page and "VM 101" in page and "vmbr1" in page and "enp3s0" in page
        assert "kein Proxmox-Host bekannt" in page
        assert "Proxmox-Host</th>" not in client.get(f"/ipam/{plain}").text
        assert "virtuell" in client.get("/ipam").text
        assert 'name="virtual" value="1" checked' in client.get(f"/ipam/{cid}/edit").text
