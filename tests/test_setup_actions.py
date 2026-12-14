"""Maschine einrichten: Docker und Hawser per Ansible, Environment in Dockhand per API."""
import json
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from app import ansible, models, settings, setup_actions
from app.dockhand import DockhandClient
from app.main import app
from tests.conftest import make_entry
from tests.test_ansible import _credential, _login, _repo, fake_ansible, gitlab  # noqa: F401  (Fixtures)


class FakeDockhand:
    def __init__(self):
        self.environments = [{"id": 1, "name": "alt", "connectionType": "socket"}]
        self.calls = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        path = request.url.path
        if path == "/api/environments" and request.method == "GET":
            return httpx.Response(200, json=self.environments)
        if path == "/api/environments" and request.method == "POST":
            env = {"id": len(self.environments) + 1, **body}
            self.environments.append(env)
            return httpx.Response(200, json={"id": env["id"], "name": env["name"], "connectionType": env["connectionType"]})
        if path.startswith("/api/environments/") and request.method == "PUT":
            return httpx.Response(200, json={"id": int(path.split("/")[3])})
        if path == "/api/hawser/tokens":
            return httpx.Response(200, json={"token": "edge-token-from-dockhand-123", "tokenId": 7, "message": "ok"})
        if path.endswith("/test"):
            return httpx.Response(200, json={"success": True, "info": {"serverVersion": "27.3", "containers": 4}})
        return httpx.Response(404, json={"error": "nope"})


@pytest.fixture
def dockhand(monkeypatch):
    fake = FakeDockhand()
    builder = lambda row: DockhandClient(row, client=httpx.Client(  # noqa: E731
        base_url=row["url"], transport=httpx.MockTransport(fake.handle)))
    monkeypatch.setattr("app.setup_actions.build_dockhand_client", builder)
    cid = models.create_dockhand_connection(label="dh", url="https://dockhand.example.invalid",
                                            secret=settings.encrypt_secret("dh_x"), verify_tls=1, enabled=1)
    fake.connection = models.get_dockhand_connection(cid)
    return fake


@pytest.fixture
def no_submit(monkeypatch):
    monkeypatch.setattr("app.ansible.submit", lambda run_id: None)


def _host():
    return make_entry(type="host", name="docker1.int.example.invalid", target_address="10.0.0.40",
                      target_port=None, scheme=None)


def test_builtin_playbooks_are_valid_and_listed():
    found = ansible.list_playbooks(ansible.builtin_dir())
    assert {"docker_install.yml", "hawser_install.yml"} <= set(found)
    for name in ("docker_install.yml", "hawser_install.yml"):
        text = (ansible.builtin_dir() / name).read_text()
        assert ansible.playbook_content_error(text) is None
        assert yaml.safe_load(text)[0]["hosts"] == "all"


def test_resolve_builtin_and_repo_playbook(gitlab):  # noqa: F811
    assert setup_actions.resolve("docker") == (None, "builtin:docker_install.yml")
    repo = _repo(gitlab)
    settings.set("setup_hawser_playbook", f"{repo['id']}:site.yml")
    assert setup_actions.resolve("hawser") == (repo, "site.yml")
    models.update_ansible_repo(repo["id"], enabled=0)
    with pytest.raises(setup_actions.SetupError):
        setup_actions.resolve("hawser")
    assert setup_actions.describe("hawser")["error"]


def test_standard_environment_gets_generated_token(dockhand):
    env, token = setup_actions.create_hawser_environment(dockhand.connection, name="docker1", mode="standard",
                                                         host="10.0.0.40", port=2376)
    assert len(token) >= 32
    post = next(c for c in dockhand.calls if c[0] == "POST" and c[1] == "/api/environments")
    assert post[2] == {"name": "docker1", "connectionType": "hawser-standard", "host": "10.0.0.40", "port": 2376,
                       "protocol": "http"}
    assert ("PUT", f"/api/environments/{env['id']}", {"hawserToken": token}) in dockhand.calls


def test_edge_environment_token_from_dockhand_and_existing_name_conflict(dockhand):
    env, token = setup_actions.create_hawser_environment(dockhand.connection, name="edge1", mode="edge", host="x")
    assert token == "edge-token-from-dockhand-123"
    assert ("POST", "/api/hawser/tokens", {"name": "Homelab Hub · edge1", "environmentId": env["id"]}) in dockhand.calls
    assert setup_actions.edge_url(dockhand.connection) == "wss://dockhand.example.invalid/api/hawser/connect"
    with pytest.raises(setup_actions.SetupError, match="schon als socket"):
        setup_actions.create_hawser_environment(dockhand.connection, name="ALT", mode="standard", host="x")


def test_extra_vars_are_encrypted_passed_and_masked(gitlab, fake_ansible):  # noqa: F811
    host = _host()
    cred = _credential()
    run_id = ansible.create_run(repo=None, playbook="builtin:hawser_install.yml", credential=cred,
                                hosts=[ansible.entry_host(host)], check_mode=False, trigger="manual",
                                extra_vars={"hawser_token": "super-secret-token-value", "hawser_port": 2376})
    run = models.get_ansible_run(run_id)
    assert "super-secret" not in run["extra_vars"]
    assert ansible.run_extra_vars(run)["hawser_token"] == "super-secret-token-value"
    ansible.execute_run(run_id)
    output = models.get_ansible_run(run_id)["output"]
    assert "VARS:" in output and "super-secret-token-value" not in output and "hawser_port" in output


def test_routes_docker_and_hawser_setup(dockhand, no_submit, capsys):
    host = _host()
    cred = _credential()
    with TestClient(app) as client:
        _login(client, capsys)
        form = client.get(f"/entries/{host['id']}").text
        assert f"/entries/{host['id']}/setup/docker" in form and f"/entries/{host['id']}/setup/hawser" in form

        assert "docker_install.yml" in client.get(f"/entries/{host['id']}/setup/docker").text
        assert "SSH-Zugangsdaten wählen" in client.post(f"/entries/{host['id']}/setup/docker", data={}).text
        resp = client.post(f"/entries/{host['id']}/setup/docker", data={"credential_id": cred["id"]},
                           follow_redirects=False)
        run = models.get_ansible_run(int(resp.headers["location"].rsplit("/", 1)[1]))
        assert run["playbook"] == "builtin:docker_install.yml" and "docker1" in run["hosts"]

        resp = client.post(f"/entries/{host['id']}/setup/hawser", data={
            "credential_id": cred["id"], "connection_id": dockhand.connection["id"], "name": "docker1",
            "mode": "standard", "host": "10.0.0.40", "port": "2376", "install": "on"}, follow_redirects=False)
        run = models.get_ansible_run(int(resp.headers["location"].rsplit("/", 1)[1]))
        extra = ansible.run_extra_vars(run)
        assert run["playbook"] == "builtin:hawser_install.yml" and extra["hawser_mode"] == "standard"
        put = next(c for c in dockhand.calls if c[0] == "PUT" and c[2] == {"hawserToken": extra["hawser_token"]})
        opts = json.loads(models.get_entry(host["id"])["options"])
        assert opts["docker_connection_id"] == dockhand.connection["id"] and put[1].endswith(f"/{opts['docker_environment_id']}")
        assert json.loads(run["hosts"])[0]["docker"] is True

        page = client.get(f"/entries/{host['id']}/setup/hawser").text
        assert "Verbunden mit" not in page and "Environment-ID" in page
        resp = client.post(f"/entries/{host['id']}/setup/hawser/test", follow_redirects=False)
        assert "Docker+27.3" in resp.headers["location"] or "Docker%2027.3" in resp.headers["location"]

        # Ohne Installation: Token des laufenden Hawser ist Pflicht
        page = client.post(f"/entries/{host['id']}/setup/hawser", data={
            "connection_id": dockhand.connection["id"], "name": "docker1", "mode": "standard"}).text
        assert "Token des schon laufenden Hawser" in page


def test_ansible_view_defines_setup_playbooks(gitlab, capsys, monkeypatch):  # noqa: F811
    path = Path(gitlab.removeprefix("file://")) / "infra" / "ansible.git"
    import subprocess
    subprocess.run(["git", "config", "receive.denyCurrentBranch", "updateInstead"], cwd=path, check=True)
    repo = _repo(gitlab, secret=settings.encrypt_secret("tok"))
    cred = _credential()
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/ansible/playbooks").text
        assert "Einrichtungs-Playbooks" in page and "docker_install.yml" in page
        client.post("/ansible/setup-playbooks", data={"docker": f"{repo['id']}:site.yml", "hawser": "bogus",
                                                      "credential_id": str(cred["id"])})
        assert settings.get("setup_docker_playbook") == f"{repo['id']}:site.yml"
        assert settings.get("setup_hawser_playbook") == "builtin:hawser_install.yml"
        assert setup_actions.default_credential()["id"] == cred["id"]

        resp = client.post("/ansible/setup-playbooks/copy", data={"action": "hawser", "repo": repo["id"]},
                           follow_redirects=False)
        assert "msg=" in resp.headers["location"]
        assert (path / "playbooks" / "hawser_install.yml").exists()
        assert settings.get("setup_hawser_playbook") == f"{repo['id']}:playbooks/hawser_install.yml"
