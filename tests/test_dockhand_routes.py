import re

from fastapi.testclient import TestClient

from app import models, settings
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


class _FakeDockhandClient:
    def __init__(self, environments=None, containers_by_env=None, inspect_by_id=None):
        self._environments = environments or []
        self._containers_by_env = containers_by_env or {}
        self._inspect_by_id = inspect_by_id or {}

    def list_environments(self):
        return self._environments

    def list_containers(self, env_id):
        return self._containers_by_env.get(env_id, [])

    def inspect_container(self, container_id, environment_id=None):
        return self._inspect_by_id.get(container_id, {})

    def close(self):
        pass


def _make_connection():
    return models.create_dockhand_connection(
        label="dh1", url="http://dockhand.invalid:3000",
        secret=settings.encrypt_secret("dh_x"), verify_tls=0, enabled=1,
    )


def test_browse_shows_containers_with_port_from_inspect(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        fake = _FakeDockhandClient(
            environments=[{"id": 1, "name": "env1", "host": "10.0.0.20"}],
            containers_by_env={1: [{"id": "c1", "name": "nginx", "image": "nginx:latest",
                                    "state": "running", "status": "Up 1 hour"}]},
            inspect_by_id={"c1": {"NetworkSettings": {"Ports": {"80/tcp": [{"HostPort": "8080"}]}}}},
        )
        monkeypatch.setattr("app.main.build_dockhand_client", lambda row: fake)
        connection_id = _make_connection()

        resp = client.get(f"/dockhand/{connection_id}/browse")

        assert resp.status_code == 200
        assert "nginx" in resp.text
        assert "name=nginx" in resp.text
        assert "address=10.0.0.20" in resp.text
        assert "port=8080" in resp.text
        assert f"dockhand_connection_id={connection_id}" in resp.text
        assert "dockhand_container_id=c1" in resp.text
        assert "dockhand_environment_id=1" in resp.text and "dockhand_container_name=nginx" in resp.text


def test_browse_marks_already_adopted_container(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        connection_id = _make_connection()
        models.create_entry(
            type="service", name="nginx.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.20", target_port=8080, scheme="http",
            options={"dockhand_connection_id": connection_id, "dockhand_container_id": "c1"}, note=None,
        )
        fake = _FakeDockhandClient(
            environments=[{"id": 1, "name": "env1", "host": "10.0.0.20"}],
            containers_by_env={1: [{"id": "c1", "name": "nginx", "image": "nginx:latest",
                                    "state": "running", "status": "Up 1 hour"}]},
        )
        monkeypatch.setattr("app.main.build_dockhand_client", lambda row: fake)

        resp = client.get(f"/dockhand/{connection_id}/browse")

        assert resp.status_code == 200
        assert "bereits übernommen" in resp.text


def test_browse_marks_adopted_container_by_name_after_it_was_recreated(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        connection_id = _make_connection()
        models.create_entry(
            type="service", name="nginx.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.20", target_port=8080, scheme="http", note=None,
            options={"dockhand_connection_id": connection_id, "dockhand_container_id": "alte-id",
                     "dockhand_container_name": "nginx", "dockhand_environment_id": 1},
        )
        nginx = {"id": "neue-id", "name": "nginx", "image": "nginx:latest", "state": "running", "status": "Up 1 minute"}
        fake = _FakeDockhandClient(environments=[{"id": 1, "name": "env1", "host": "10.0.0.20"},
                                                 {"id": 2, "name": "env2", "host": "10.0.0.21"}],
                                   containers_by_env={1: [nginx], 2: [{**nginx, "id": "x1"}]})
        monkeypatch.setattr("app.main.build_dockhand_client", lambda row: fake)

        text = client.get(f"/dockhand/{connection_id}/browse").text

        # der gleichnamige Container der anderen Umgebung ist ein anderer und bleibt übernehmbar
        assert text.count("bereits übernommen") == 1 and "dockhand_environment_id=2" in text
        assert "dockhand_environment_id=1" not in text


def test_adopting_container_stores_dockhand_link(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        resp = client.post("/entries/new", data={
            "type": "service", "name": "nginx", "enabled": "on",
            "target_address": "10.0.0.20", "target_port": "8080", "scheme": "http",
            "dockhand_connection_id": "5", "dockhand_container_id": "c1",
        }, follow_redirects=False)

        assert resp.status_code == 303
        entry = models.get_entry_by_name("nginx")
        assert entry is not None
        import json
        opts = json.loads(entry["options"])
        assert opts["dockhand_connection_id"] == 5
        assert opts["dockhand_container_id"] == "c1"


def test_host_form_persists_docker_link(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        resp = client.post("/entries/new", data={
            "type": "host", "name": "nas01", "enabled": "on", "target_address": "10.0.0.9",
            "docker_enabled": "on", "docker_environment": "2:7",
        }, follow_redirects=False)

        assert resp.status_code == 303
        entry = models.get_entry_by_name("nas01")
        import json
        opts = json.loads(entry["options"])
        assert opts == {"docker_connection_id": 2, "docker_environment_id": 7}


def test_host_form_without_docker_checkbox_has_no_options(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        resp = client.post("/entries/new", data={
            "type": "host", "name": "nas02", "enabled": "on", "target_address": "10.0.0.10",
            "docker_environment": "2:7",  # gesetzt, aber Schalter nicht aktiviert
        }, follow_redirects=False)

        assert resp.status_code == 303
        entry = models.get_entry_by_name("nas02")
        assert entry["options"] is None
