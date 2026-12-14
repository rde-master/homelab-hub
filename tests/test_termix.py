import json

import httpx
import respx
from httpx import Response

from app import models, settings
from app.termix import TermixAuthError, TermixClient, TermixError

TERMIX_BASE = "http://termix.invalid:8080"


def make_connection(label="termix", secret="tmx_abc123", verify_tls=0):
    cid = models.create_termix_connection(
        label=label, url=TERMIX_BASE, secret=settings.encrypt_secret(secret),
        verify_tls=verify_tls, enabled=1,
    )
    return models.get_termix_connection(cid)


@respx.mock
def test_uses_bearer_api_key_header():
    route = respx.get(f"{TERMIX_BASE}/host/db/host").mock(return_value=Response(200, json=[]))
    connection = make_connection(secret="tmx_secrettoken")
    client = TermixClient(connection)

    ok, message = client.test_connection()

    assert ok is True
    assert route.calls.last.request.headers["authorization"] == "Bearer tmx_secrettoken"


@respx.mock
def test_invalid_api_key_reported_as_auth_error():
    respx.get(f"{TERMIX_BASE}/host/db/host").mock(return_value=Response(401, json={"error": "Invalid API key"}))
    connection = make_connection()
    client = TermixClient(connection)

    ok, message = client.test_connection()

    assert ok is False
    assert "API-Key" in message


@respx.mock
def test_forbidden_reports_missing_permissions():
    respx.get(f"{TERMIX_BASE}/host/db/host").mock(
        return_value=Response(403, json={"error": "Insufficient permissions"})
    )
    connection = make_connection()
    client = TermixClient(connection)

    try:
        client.list_hosts()
        assert False, "hätte TermixAuthError werfen müssen"
    except TermixAuthError as exc:
        assert "Insufficient permissions" in str(exc)


@respx.mock
def test_list_hosts_returns_plain_array():
    respx.get(f"{TERMIX_BASE}/host/db/host").mock(
        return_value=Response(200, json=[{"id": 3, "name": "nas", "ip": "10.0.0.5", "port": 22}])
    )
    connection = make_connection()
    hosts = TermixClient(connection).list_hosts()

    assert hosts == [{"id": 3, "name": "nas", "ip": "10.0.0.5", "port": 22}]


@respx.mock
def test_create_host_sends_credential_auth_type():
    create_route = respx.post(f"{TERMIX_BASE}/host/db/host").mock(
        return_value=Response(200, json={"id": 12, "name": "nas", "ip": "nas.example.invalid"})
    )
    connection = make_connection()
    host_id = TermixClient(connection).create_host(
        name="nas.example.invalid", ip="nas.example.invalid", port=22, credential_id=7,
    )

    assert host_id == 12
    body = json.loads(create_route.calls.last.request.content)
    assert body == {
        "name": "nas.example.invalid", "ip": "nas.example.invalid", "port": 22,
        "authType": "credential", "credentialId": 7,
    }


@respx.mock
def test_rename_host_ip_preserves_existing_fields():
    respx.get(f"{TERMIX_BASE}/host/db/host/9").mock(return_value=Response(200, json={
        "id": 9, "name": "nas", "ip": "10.0.0.5", "port": 2222, "credentialId": 4, "authType": "credential",
    }))
    put_route = respx.put(f"{TERMIX_BASE}/host/db/host/9").mock(return_value=Response(200, json={"id": 9}))

    connection = make_connection()
    TermixClient(connection).rename_host_ip(9, "nas.example.invalid")

    body = json.loads(put_route.calls.last.request.content)
    assert body == {
        "name": "nas", "ip": "nas.example.invalid", "port": 2222,
        "authType": "credential", "credentialId": 4,
    }


@respx.mock
def test_rename_host_ip_falls_back_to_inline_auth_type_without_credential():
    respx.get(f"{TERMIX_BASE}/host/db/host/9").mock(return_value=Response(200, json={
        "id": 9, "name": "nas", "ip": "10.0.0.5", "port": 22, "credentialId": None,
        "authType": "agent", "username": "root",
    }))
    put_route = respx.put(f"{TERMIX_BASE}/host/db/host/9").mock(return_value=Response(200, json={"id": 9}))

    connection = make_connection()
    TermixClient(connection).rename_host_ip(9, "nas.example.invalid")

    body = json.loads(put_route.calls.last.request.content)
    assert body["authType"] == "agent"
    assert body["username"] == "root"
    assert "credentialId" not in body


@respx.mock
def test_list_credentials():
    respx.get(f"{TERMIX_BASE}/credentials").mock(return_value=Response(200, json=[
        {"id": 1, "name": "root-key", "authType": "key", "username": "root"},
    ]))
    connection = make_connection()
    credentials = TermixClient(connection).list_credentials()

    assert credentials[0]["name"] == "root-key"


@respx.mock
def test_unreachable_raises_termix_error():
    respx.get(f"{TERMIX_BASE}/host/db/host").mock(side_effect=httpx.ConnectError("boom"))
    connection = make_connection()
    ok, message = TermixClient(connection).test_connection()

    assert ok is False
