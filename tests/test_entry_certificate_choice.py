import re

import respx
from fastapi.testclient import TestClient
from httpx import Response

from app import models, settings
from app.main import app
from app.targets.npm import certificate_key

from .conftest import make_target

NPM_A = "http://npm-a.invalid:81"
NPM_B = "http://npm-b.invalid:81"


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _mock_login_and_certs(base, certs):
    respx.post(f"{base}/api/tokens").mock(return_value=Response(200, json={"token": "t"}))
    respx.get(f"{base}/api/nginx/certificates").mock(return_value=Response(200, json=certs))


@respx.mock
def test_new_service_form_lists_deduplicated_certificates_across_targets(capsys):
    make_target("npm", label="npm-a", url=NPM_A)
    make_target("npm", label="npm-b", url=NPM_B)
    _mock_login_and_certs(NPM_A, [
        {"id": 1, "domain_names": ["*.int.example.invalid"]},
        {"id": 2, "domain_names": ["special.example.invalid"]},
    ])
    _mock_login_and_certs(NPM_B, [
        {"id": 9, "domain_names": ["*.int.example.invalid"]},  # gleiches Zertifikat, andere ID
    ])

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/entries/new?type=service")

    assert resp.status_code == 200
    # dedupliziert: nur einmal aufgeführt trotz zweier Ziele
    assert resp.text.count("*.int.example.invalid</option") == 0  # gerendert mit Zielen im Label
    assert "*.int.example.invalid" in resp.text
    assert "special.example.invalid" in resp.text
    assert "npm-a" in resp.text and "npm-b" in resp.text


@respx.mock
def test_unreachable_npm_target_is_skipped_not_fatal(capsys):
    make_target("npm", label="npm-down", url="http://npm-down.invalid:81")
    respx.post("http://npm-down.invalid:81/api/tokens").mock(return_value=Response(500))

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/entries/new?type=service")

    assert resp.status_code == 200
    assert "Automatisch (empfohlen)" in resp.text


@respx.mock
def test_saving_service_with_certificate_override_persists_and_is_used(capsys):
    npm_target = make_target("npm", label="npm-a", url=NPM_A)
    _mock_login_and_certs(NPM_A, [
        {"id": 1, "domain_names": ["*.int.example.invalid"]},
        {"id": 2, "domain_names": ["app.int.example.invalid"]},
    ])
    respx.get(f"{NPM_A}/api/nginx/proxy-hosts").mock(return_value=Response(200, json=[]))
    create_route = respx.post(f"{NPM_A}/api/nginx/proxy-hosts").mock(return_value=Response(201, json={"id": 55}))

    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        resp = client.post("/entries/new", data={
            "type": "service", "name": "app.int.example.invalid", "enabled": "on",
            "target_address": "10.0.0.5", "target_port": "8080", "scheme": "http",
            "certificate_domain": certificate_key(["*.int.example.invalid"]),
            f"target_{npm_target['id']}": "on",
        }, follow_redirects=False)
        assert resp.status_code == 303

        entry = models.get_entry_by_name("app.int.example.invalid")
        assert entry is not None
        import json
        assert json.loads(entry["options"])["certificate_domain"] == certificate_key(["*.int.example.invalid"])

        from app import reconcile
        settings.set("dry_run", "0")
        result = reconcile.run("test")
        assert result["counters"]["created"] == 1

    sent = create_route.calls.last.request.content
    import json
    body = json.loads(sent)
    assert body["certificate_id"] == 1
