import respx
from httpx import Response

from app import models, settings
from app.dockhand import DockhandAuthError, DockhandClient, first_published_port

DOCKHAND_BASE = "http://dockhand.invalid:3000"


def make_connection(label="dockhand", secret="dh_abc123", verify_tls=0):
    cid = models.create_dockhand_connection(
        label=label, url=DOCKHAND_BASE, secret=settings.encrypt_secret(secret),
        verify_tls=verify_tls, enabled=1,
    )
    return models.get_dockhand_connection(cid)


def test_first_published_port_reads_first_binding():
    inspect = {"NetworkSettings": {"Ports": {
        "80/tcp": None,
        "8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}],
    }}}
    assert first_published_port(inspect) == 8080


def test_first_published_port_none_when_nothing_published():
    inspect = {"NetworkSettings": {"Ports": {"80/tcp": None}}}
    assert first_published_port(inspect) is None


def test_first_published_port_handles_missing_network_settings():
    assert first_published_port({}) is None


@respx.mock
def test_uses_bearer_token_header():
    route = respx.get(f"{DOCKHAND_BASE}/api/environments").mock(return_value=Response(200, json=[]))
    connection = make_connection(secret="dh_secrettoken")
    client = DockhandClient(connection)

    ok, _ = client.test_connection()

    assert ok is True
    assert route.calls.last.request.headers["authorization"] == "Bearer dh_secrettoken"


@respx.mock
def test_invalid_token_reported_as_auth_error():
    respx.get(f"{DOCKHAND_BASE}/api/environments").mock(return_value=Response(401, json={"error": "Invalid token"}))
    connection = make_connection()
    ok, message = DockhandClient(connection).test_connection()

    assert ok is False
    assert "API-Token" in message


@respx.mock
def test_list_containers_passes_env_and_all_params():
    route = respx.get(f"{DOCKHAND_BASE}/api/containers").mock(
        return_value=Response(200, json=[{"id": "abc", "name": "nginx", "image": "nginx:latest",
                                          "state": "running", "status": "Up 1 hour"}])
    )
    connection = make_connection()
    containers = DockhandClient(connection).list_containers(3)

    assert containers[0]["name"] == "nginx"
    request = route.calls.last.request
    assert request.url.params["env"] == "3"
    assert request.url.params["all"] == "true"


@respx.mock
def test_pending_updates_by_container_merges_across_environments():
    respx.get(f"{DOCKHAND_BASE}/api/environments").mock(return_value=Response(200, json=[
        {"id": 1, "name": "env1"}, {"id": 2, "name": "env2"},
    ]))
    respx.get(f"{DOCKHAND_BASE}/api/containers/pending-updates", params={"env": "1"}).mock(
        return_value=Response(200, json={"environmentId": 1, "pendingUpdates": [
            {"containerId": "c1", "containerName": "a", "currentImage": "a:1", "checkedAt": "now", "hasImageUpdate": True},
        ]})
    )
    respx.get(f"{DOCKHAND_BASE}/api/containers/pending-updates", params={"env": "2"}).mock(
        return_value=Response(200, json={"environmentId": 2, "pendingUpdates": [
            {"containerId": "c2", "containerName": "b", "currentImage": "b:1", "checkedAt": "now", "hasImageUpdate": False},
        ]})
    )
    connection = make_connection()
    merged = DockhandClient(connection).pending_updates_by_container()

    assert merged == {"c1": True, "c2": False}


@respx.mock
def test_forbidden_reports_missing_permissions():
    respx.get(f"{DOCKHAND_BASE}/api/environments").mock(
        return_value=Response(403, json={"error": "Insufficient scope"})
    )
    connection = make_connection()
    try:
        DockhandClient(connection).list_environments()
        assert False, "hätte DockhandAuthError werfen müssen"
    except DockhandAuthError as exc:
        assert "Insufficient scope" in str(exc)
