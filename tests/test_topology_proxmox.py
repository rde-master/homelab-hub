import re

from fastapi.testclient import TestClient

from app import models
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_topology_adds_proxmox_node_for_linked_host(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        source_id = models.create_source(
            kind="proxmox", label="pve-cluster", url="https://pve.invalid:8006",
            username="root@pam!x", secret="irrelevant-for-this-test", verify_tls=0, enabled=1,
        )
        entry_id = models.create_entry(
            type="host", name="nas.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
        )
        models.update_entry(entry_id, options={"proxmox_source_id": source_id, "proxmox_node": "pve1"})

        data = client.get("/topology/data").json()

        proxmox_nodes = [n for n in data["nodes"] if n["group"] == "proxmox"]
        assert len(proxmox_nodes) == 1
        assert proxmox_nodes[0]["label"] == "pve1"
        assert "pve-cluster" in proxmox_nodes[0]["title"]
        assert {"from": f"entry-{entry_id}", "to": proxmox_nodes[0]["id"]} in data["edges"]


def test_topology_dedupes_shared_proxmox_node(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        source_id = models.create_source(
            kind="proxmox", label="pve-cluster", url="https://pve.invalid:8006",
            username="root@pam!x", secret="x", verify_tls=0, enabled=1,
        )
        e1 = models.create_entry(type="host", name="a.int.invalid", enabled=1, explicit_dns=0,
                                 target_address="10.0.0.1", target_port=None, scheme=None, options=None, note=None)
        e2 = models.create_entry(type="host", name="b.int.invalid", enabled=1, explicit_dns=0,
                                 target_address="10.0.0.2", target_port=None, scheme=None, options=None, note=None)
        models.update_entry(e1, options={"proxmox_source_id": source_id, "proxmox_node": "pve1"})
        models.update_entry(e2, options={"proxmox_source_id": source_id, "proxmox_node": "pve1"})

        data = client.get("/topology/data").json()

        proxmox_nodes = [n for n in data["nodes"] if n["group"] == "proxmox"]
        assert len(proxmox_nodes) == 1
        edges_to_proxmox = [edge for edge in data["edges"] if edge["to"] == proxmox_nodes[0]["id"]]
        assert len(edges_to_proxmox) == 2


def test_topology_host_without_proxmox_link_has_no_proxmox_node(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_entry(type="host", name="a.int.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.1", target_port=None, scheme=None, options=None, note=None)

        data = client.get("/topology/data").json()

        assert not [n for n in data["nodes"] if n["group"] == "proxmox"]


def test_host_form_persists_proxmox_link(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        from app import settings
        settings.set("managed_zone", "")
        resp = client.post("/entries/new", data={
            "type": "host", "name": "nas03", "enabled": "on", "target_address": "10.0.0.11",
            "proxmox_node": "4:pve2",
        }, follow_redirects=False)

        assert resp.status_code == 303
        entry = models.get_entry_by_name("nas03")
        import json
        opts = json.loads(entry["options"])
        assert opts == {"proxmox_source_id": 4, "proxmox_node": "pve2"}


def test_topology_nodes_carry_kind_for_column_layout(capsys):
    # Die Topologie ordnet Spalten nach `kind` — `group` reicht dafür nicht,
    # weil es für deaktivierte Maschinen *und* Dienste „disabled“ lautet.
    with TestClient(app) as client:
        _login(client, capsys)
        source_id = models.create_source(
            kind="proxmox", label="pve", url="https://pve.invalid:8006",
            username="root@pam!x", secret="x", verify_tls=0, enabled=1,
        )
        host_id = models.create_entry(type="host", name="a.int.invalid", enabled=0, explicit_dns=0,
                                      target_address="10.0.0.1", target_port=None, scheme=None, options=None, note=None)
        models.update_entry(host_id, options={"proxmox_source_id": source_id, "proxmox_node": "pve1"})
        models.create_entry(type="service", name="app.int.invalid", enabled=0, explicit_dns=0,
                            target_address="10.0.0.1", target_port=80, scheme="http", options=None, note=None)
        models.create_entry(type="service", name="ext.int.invalid", enabled=1, explicit_dns=0,
                            target_address="10.9.9.9", target_port=80, scheme="http", options=None, note=None)

        data = client.get("/topology/data").json()

    kinds = {n["label"]: (n["kind"], n["group"]) for n in data["nodes"]}
    assert kinds["pve1"] == ("proxmox", "proxmox")
    assert kinds["a.int.invalid"] == ("host", "disabled")
    assert kinds["app.int.invalid"] == ("service", "disabled")
    assert kinds["10.9.9.9"] == ("unmanaged", "unmanaged")
