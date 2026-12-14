import json

import respx
from httpx import Response

from app.targets.base import NoCertificateError
from app.targets.npm import NPMAdapter, certificate_key
from app.targets.pihole import PiholeAdapter

from .conftest import make_entry, make_target


NPM_BASE = "http://npm.invalid:81"
PIHOLE_BASE = "http://pihole.invalid"


def _mock_npm_login():
    respx.post(f"{NPM_BASE}/api/tokens").mock(
        return_value=Response(200, json={"token": "tok-1", "expires": "2099-01-01T00:00:00.000Z"})
    )


@respx.mock
def test_npm_create_with_matching_certificate():
    _mock_npm_login()
    respx.get(f"{NPM_BASE}/api/nginx/certificates").mock(
        return_value=Response(200, json=[{"id": 5, "domain_names": ["*.int.example.invalid"]}])
    )
    create_route = respx.post(f"{NPM_BASE}/api/nginx/proxy-hosts").mock(
        return_value=Response(201, json={"id": 42})
    )

    target = make_target("npm", url=NPM_BASE)
    adapter = NPMAdapter(target)
    entry = make_entry(name="app.int.example.invalid")

    remote_id = adapter.create(entry)

    assert remote_id == "42"
    sent = json.loads(create_route.calls.last.request.content)
    assert sent["domain_names"] == ["app.int.example.invalid"]
    assert sent["certificate_id"] == 5
    assert sent["access_list_id"] == 0
    assert sent["trust_forwarded_proto"] is False
    assert "owner_user_id" not in sent
    assert "meta" not in sent


@respx.mock
def test_npm_create_without_certificate_raises():
    _mock_npm_login()
    respx.get(f"{NPM_BASE}/api/nginx/certificates").mock(return_value=Response(200, json=[]))

    target = make_target("npm", url=NPM_BASE)
    adapter = NPMAdapter(target)
    entry = make_entry(name="app.int.example.invalid")

    try:
        adapter.create(entry)
        assert False, "hätte NoCertificateError werfen müssen"
    except NoCertificateError:
        pass


@respx.mock
def test_npm_certificate_prefers_exact_over_wildcard():
    _mock_npm_login()
    respx.get(f"{NPM_BASE}/api/nginx/certificates").mock(
        return_value=Response(200, json=[
            {"id": 1, "domain_names": ["*.int.example.invalid"]},
            {"id": 2, "domain_names": ["app.int.example.invalid"]},
        ])
    )
    target = make_target("npm", url=NPM_BASE)
    adapter = NPMAdapter(target)

    cert_id, candidates = adapter.find_certificate_id("app.int.example.invalid")

    assert cert_id == 2
    assert len(candidates) == 2


@respx.mock
def test_npm_manual_certificate_override_wins_over_automatic_match():
    _mock_npm_login()
    respx.get(f"{NPM_BASE}/api/nginx/certificates").mock(
        return_value=Response(200, json=[
            {"id": 1, "domain_names": ["*.int.example.invalid"]},
            {"id": 2, "domain_names": ["app.int.example.invalid"]},
        ])
    )
    create_route = respx.post(f"{NPM_BASE}/api/nginx/proxy-hosts").mock(
        return_value=Response(201, json={"id": 42})
    )

    target = make_target("npm", url=NPM_BASE)
    adapter = NPMAdapter(target)
    # ohne Override würde der exakte Treffer (id 2) gewinnen; die manuelle
    # Auswahl soll stattdessen das Wildcard-Zertifikat erzwingen.
    entry = make_entry(name="app.int.example.invalid",
                       options={"certificate_domain": certificate_key(["*.int.example.invalid"])})

    adapter.create(entry)

    sent = json.loads(create_route.calls.last.request.content)
    assert sent["certificate_id"] == 1


@respx.mock
def test_npm_manual_certificate_override_without_match_raises():
    _mock_npm_login()
    respx.get(f"{NPM_BASE}/api/nginx/certificates").mock(
        return_value=Response(200, json=[{"id": 1, "domain_names": ["*.int.example.invalid"]}])
    )
    target = make_target("npm", url=NPM_BASE)
    adapter = NPMAdapter(target)
    entry = make_entry(name="app.int.example.invalid",
                       options={"certificate_domain": certificate_key(["other.example.invalid"])})

    try:
        adapter.create(entry)
        assert False, "hätte NoCertificateError werfen müssen"
    except NoCertificateError:
        pass


def test_certificate_key_ignores_order():
    assert certificate_key(["b.example.invalid", "a.example.invalid"]) == \
        certificate_key(["a.example.invalid", "b.example.invalid"])


@respx.mock
def test_npm_token_renewed_on_401():
    login_route = respx.post(f"{NPM_BASE}/api/tokens").mock(
        side_effect=[
            Response(200, json={"token": "old"}),
            Response(200, json={"token": "new"}),
        ]
    )
    calls = {"n": 0}

    def hosts_side_effect(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return Response(401, json={"error": "expired"})
        return Response(200, json=[])

    respx.get(f"{NPM_BASE}/api/nginx/proxy-hosts").mock(side_effect=hosts_side_effect)

    target = make_target("npm", url=NPM_BASE)
    adapter = NPMAdapter(target)
    ok, _ = adapter.test_connection()

    assert ok is True
    assert login_route.call_count == 2


def _pihole_login_route():
    return respx.post(f"{PIHOLE_BASE}/api/auth").mock(
        return_value=Response(200, json={"session": {"sid": "sid-1", "csrf": "csrf-1"}})
    )


@respx.mock
def test_pihole_list_state_parses_ip_and_name():
    _pihole_login_route()
    respx.get(f"{PIHOLE_BASE}/api/config/dns/hosts").mock(
        return_value=Response(200, json={"config": {"dns": {"hosts": ["10.0.0.5 nas.int.example.invalid"]}}})
    )
    target = make_target("pihole", url=PIHOLE_BASE, username=None)
    adapter = PiholeAdapter(target)

    state = adapter.list_state()

    assert len(state) == 1
    assert state[0].name == "nas.int.example.invalid"
    assert state[0].fields["ip"] == "10.0.0.5"
    assert state[0].remote_id == "10.0.0.5 nas.int.example.invalid"


@respx.mock
def test_pihole_update_is_delete_then_create_in_order():
    _pihole_login_route()
    order = []

    def delete_side_effect(request):
        order.append("delete")
        return Response(200, json={})

    def put_side_effect(request):
        order.append("create")
        return Response(200, json={})

    respx.delete(url__regex=r".*/api/config/dns/hosts/.*").mock(side_effect=delete_side_effect)
    respx.put(url__regex=r".*/api/config/dns/hosts/.*").mock(side_effect=put_side_effect)

    target = make_target("pihole", url=PIHOLE_BASE, username=None)
    adapter = PiholeAdapter(target)
    entry = make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.0.6",
                       target_port=None, scheme=None)

    new_remote_id = adapter.update(entry, "10.0.0.5 nas.int.example.invalid")

    assert order == ["delete", "create"]
    assert new_remote_id == "10.0.0.6 nas.int.example.invalid"


@respx.mock
def test_pihole_sends_no_body_value_in_path_only():
    _pihole_login_route()
    put_route = respx.put(url__regex=r".*/api/config/dns/hosts/.*").mock(return_value=Response(200, json={}))

    target = make_target("pihole", url=PIHOLE_BASE, username=None)
    adapter = PiholeAdapter(target)
    entry = make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.0.6",
                       target_port=None, scheme=None)

    adapter.create(entry)

    request = put_route.calls.last.request
    assert request.content == b""
    assert "10.0.0.6%20nas.int.example.invalid" in str(request.url)


@respx.mock
def test_pihole_close_logs_out_session():
    _pihole_login_route()
    respx.get(f"{PIHOLE_BASE}/api/config/dns/hosts").mock(
        return_value=Response(200, json={"config": {"dns": {"hosts": []}}})
    )
    logout = respx.delete(f"{PIHOLE_BASE}/api/auth").mock(return_value=Response(204))
    adapter = PiholeAdapter(make_target("pihole", url=PIHOLE_BASE, username=None))

    adapter.list_state()
    adapter.close()

    assert logout.call_count == 1
    assert logout.calls.last.request.headers["X-FTL-SID"] == "sid-1"


@respx.mock
def test_pihole_close_without_login_makes_no_request():
    logout = respx.delete(f"{PIHOLE_BASE}/api/auth").mock(return_value=Response(204))
    adapter = PiholeAdapter(make_target("pihole", url=PIHOLE_BASE, username=None))

    adapter.close()

    assert logout.call_count == 0


@respx.mock
def test_pihole_close_survives_failed_logout():
    import httpx
    _pihole_login_route()
    respx.get(f"{PIHOLE_BASE}/api/config/dns/hosts").mock(
        return_value=Response(200, json={"config": {"dns": {"hosts": []}}})
    )
    respx.delete(f"{PIHOLE_BASE}/api/auth").mock(side_effect=httpx.ConnectError("weg"))
    adapter = PiholeAdapter(make_target("pihole", url=PIHOLE_BASE, username=None))

    adapter.list_state()
    adapter.close()  # darf nicht werfen
