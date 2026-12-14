import re

from fastapi.testclient import TestClient

from app import models
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_topology_page_requires_login():
    with TestClient(app) as client:
        resp = client.get("/topology", follow_redirects=False)
        assert resp.status_code == 303


def test_topology_data_empty(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/topology/data")
        assert resp.status_code == 200
        assert resp.json() == {"nodes": [], "edges": []}


def test_topology_connects_service_to_matching_host(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        host_id = models.create_entry(
            type="host", name="nas.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
        )
        service_id = models.create_entry(
            type="service", name="app.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.5", target_port=8080, scheme="http", options=None, note=None,
        )

        data = client.get("/topology/data").json()

        node_ids = {n["id"] for n in data["nodes"]}
        assert f"entry-{host_id}" in node_ids
        assert f"entry-{service_id}" in node_ids
        host_node = next(n for n in data["nodes"] if n["id"] == f"entry-{host_id}")
        service_node = next(n for n in data["nodes"] if n["id"] == f"entry-{service_id}")
        assert host_node["group"] == "host"
        assert service_node["group"] == "service"
        assert {"from": f"entry-{service_id}", "to": f"entry-{host_id}"} in data["edges"]
        # kein virtueller Knoten noetig, da ein passender Host existiert
        assert not any(n["id"].startswith("virtual-") for n in data["nodes"])


def test_topology_creates_virtual_node_for_unmanaged_target(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        service_id = models.create_entry(
            type="service", name="app.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.9", target_port=8080, scheme="http", options=None, note=None,
        )

        data = client.get("/topology/data").json()

        virtual_nodes = [n for n in data["nodes"] if n["group"] == "unmanaged"]
        assert len(virtual_nodes) == 1
        assert virtual_nodes[0]["label"] == "10.0.0.9"
        assert {"from": f"entry-{service_id}", "to": virtual_nodes[0]["id"]} in data["edges"]


def test_topology_dedupes_virtual_node_for_shared_unmanaged_target(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_entry(type="service", name="a.int.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.9", target_port=80, scheme="http", options=None, note=None)
        models.create_entry(type="service", name="b.int.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.9", target_port=81, scheme="http", options=None, note=None)

        data = client.get("/topology/data").json()

        virtual_nodes = [n for n in data["nodes"] if n["group"] == "unmanaged"]
        assert len(virtual_nodes) == 1
        assert len(data["edges"]) == 2


def test_topology_marks_disabled_entries(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        host_id = models.create_entry(
            type="host", name="nas.int.invalid", enabled=0, explicit_dns=0,
            target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
        )

        data = client.get("/topology/data").json()

        node = next(n for n in data["nodes"] if n["id"] == f"entry-{host_id}")
        assert node["group"] == "disabled"


def test_topology_data_loads_update_status_once_when_cache_is_empty(monkeypatch):
    import re
    from fastapi.testclient import TestClient
    from app import models, update_status
    from app.main import app
    from tests.conftest import make_entry

    calls = []
    def fake_refresh():
        calls.append(1)
        update_status._cache["dashboard:1:systems"] = [{"hostname": "a.int.example.invalid", "updateCount": 3}]
        update_status._last_refresh = 1.0
        return {"errors": []}
    monkeypatch.setattr(update_status, "refresh", fake_refresh)
    make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")

    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), TestClient(app) as client:
        pw = re.search(r"Passwort: (\S+)", buf.getvalue()).group(1)
        client.post("/login", data={"username": "admin", "password": pw})
        first = client.get("/topology/data").json()
        client.get("/topology/data")

    assert first["nodes"][0]["hasUpdate"] is True
    assert len(calls) == 1
