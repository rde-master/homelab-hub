import re

from fastapi.testclient import TestClient

from app import models, settings
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_new_host_form_shows_prefix_and_zone_as_fixed_decoration(capsys):
    settings.set("managed_zone", "home.example.net")
    settings.set("host_prefix", "host.")

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/entries/new?type=host")

    assert resp.status_code == 200
    assert '<span class="label">host.</span>' in resp.text
    assert '<span class="label">.home.example.net</span>' in resp.text
    assert 'name="name_mode" value="short"' in resp.text


def test_new_service_form_shows_only_zone_no_host_prefix(capsys):
    settings.set("managed_zone", "home.example.net")
    settings.set("host_prefix", "host.")

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/entries/new?type=service")

    assert resp.status_code == 200
    assert '<span class="label">.home.example.net</span>' in resp.text
    assert '<span class="label">host.</span>' not in resp.text


def test_creating_host_composes_prefix_and_zone(capsys):
    settings.set("managed_zone", "home.example.net")
    settings.set("host_prefix", "host.")

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/entries/new", data={
            "type": "host", "name": "nas01", "enabled": "on", "target_address": "10.0.0.5",
        }, follow_redirects=False)

    assert resp.status_code == 303
    entry = models.get_entry_by_name("host.nas01.home.example.net")
    assert entry is not None
    assert entry["target_address"] == "10.0.0.5"


def test_creating_service_composes_zone_without_host_prefix(capsys):
    settings.set("managed_zone", "home.example.net")
    settings.set("host_prefix", "host.")

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/entries/new", data={
            "type": "service", "name": "app", "enabled": "on",
            "target_address": "10.0.0.6", "target_port": "8080", "scheme": "http",
        }, follow_redirects=False)

    assert resp.status_code == 303
    entry = models.get_entry_by_name("app.home.example.net")
    assert entry is not None


def test_creating_entry_without_zone_or_prefix_uses_name_verbatim(capsys):
    settings.set("managed_zone", "")
    settings.set("host_prefix", "")

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/entries/new", data={
            "type": "host", "name": "plain-name", "enabled": "on", "target_address": "10.0.0.7",
        }, follow_redirects=False)

    assert resp.status_code == 303
    assert models.get_entry_by_name("plain-name") is not None


def test_edit_form_decomposes_matching_existing_name(capsys):
    settings.set("managed_zone", "home.example.net")
    settings.set("host_prefix", "host.")
    entry_id = models.create_entry(
        type="host", name="host.nas01.home.example.net", enabled=1, explicit_dns=0,
        target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
    )

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get(f"/entries/{entry_id}")

    assert resp.status_code == 200
    assert 'name="name_mode" value="short"' in resp.text
    assert 'value="nas01"' in resp.text


def test_edit_form_falls_back_to_full_name_when_pattern_no_longer_matches(capsys):
    entry_id = models.create_entry(
        type="host", name="legacy-name.other-zone.invalid", enabled=1, explicit_dns=0,
        target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
    )
    settings.set("managed_zone", "home.example.net")
    settings.set("host_prefix", "host.")

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get(f"/entries/{entry_id}")

    assert resp.status_code == 200
    assert 'name="name_mode" value="full"' in resp.text
    assert 'value="legacy-name.other-zone.invalid"' in resp.text


def test_editing_in_short_mode_recomposes_name(capsys):
    settings.set("managed_zone", "home.example.net")
    settings.set("host_prefix", "host.")
    entry_id = models.create_entry(
        type="host", name="host.nas01.home.example.net", enabled=1, explicit_dns=0,
        target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
    )

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post(f"/entries/{entry_id}", data={
            "name": "nas02", "name_mode": "short", "enabled": "on", "target_address": "10.0.0.5",
        }, follow_redirects=False)

    assert resp.status_code == 303
    assert models.get_entry(entry_id)["name"] == "host.nas02.home.example.net"


def test_editing_in_full_mode_uses_value_verbatim(capsys):
    entry_id = models.create_entry(
        type="host", name="legacy-name.other-zone.invalid", enabled=1, explicit_dns=0,
        target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
    )
    # keine Zone gesetzt: die neue, ebenfalls fremde Domain bleibt gültig --
    # dieser Test prüft nur, dass name_mode=full nicht neu zusammengesetzt wird.
    settings.set("managed_zone", "")
    settings.set("host_prefix", "host.")

    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post(f"/entries/{entry_id}", data={
            "name": "still-legacy.other-zone.invalid", "name_mode": "full",
            "enabled": "on", "target_address": "10.0.0.5",
        }, follow_redirects=False)

    assert resp.status_code == 303
    assert models.get_entry(entry_id)["name"] == "still-legacy.other-zone.invalid"
