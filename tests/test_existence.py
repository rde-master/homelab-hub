import re

from fastapi.testclient import TestClient

from app import existence, models, settings
from app.main import app
from app.targets.base import RemoteObject
from app.targets.npm import NPMAdapter
from app.targets.pihole import PiholeAdapter

from .conftest import make_entry, make_target


def _login(client, capsys):
    password = re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)
    client.post("/login", data={"username": "admin", "password": password})


def _npm_fields(**over):
    f = {"forward_scheme": "http", "forward_host": "10.0.0.5", "forward_port": 80, "certificate_id": 0,
         "ssl_forced": False, "hsts_enabled": False, "http2_support": True, "block_exploits": True,
         "allow_websocket_upgrade": False, "advanced_config": "", "enabled": True}
    f.update(over)
    return f


def _install(monkeypatch, stores):
    class FakeNPM(NPMAdapter):
        def list_state(self):
            return list(stores.get(self.target_id, []))

        def list_certificates(self):
            return []

    class FakePihole(PiholeAdapter):
        def list_state(self):
            return list(stores.get(self.target_id, []))

    monkeypatch.setattr("app.existence.build_adapter",
                        lambda t: (FakeNPM if t["kind"] == "npm" else FakePihole)(t))
    monkeypatch.setattr("app.adopt.build_adapter",
                        lambda t: (FakeNPM if t["kind"] == "npm" else FakePihole)(t))


def test_finds_existing_by_name_and_additional_domain(monkeypatch):
    stores = {}
    _install(monkeypatch, stores)
    npm = make_target("npm")
    stores[npm["id"]] = [RemoteObject("7", "andere.int.example.invalid", _npm_fields(),
                                      aliases=["andere.int.example.invalid", "app.int.example.invalid"])]
    entry = make_entry(name="app.int.example.invalid")

    result = existence.check_entry(entry)

    assert result["checked"] == 1
    assert [f["remote_id"] for f in result["findings"]] == ["7"]
    assert result["findings"][0]["linked"] is False


def test_nothing_found_and_unreachable_target_is_reported(monkeypatch):
    from app.targets import AdapterError
    stores = {}
    _install(monkeypatch, stores)
    ok, broken = make_target("npm", label="ok"), make_target("pihole", label="kaputt")
    stores[ok["id"]] = []

    class Boom(PiholeAdapter):
        def list_state(self):
            raise AdapterError("nicht erreichbar")

    real = existence.build_adapter
    monkeypatch.setattr("app.existence.build_adapter",
                        lambda t: Boom(t) if t["id"] == broken["id"] else real(t))
    entry = make_entry(type="host", name="h.int.example.invalid", target_address="10.0.0.9")

    result = existence.check_entry(entry)

    assert result["findings"] == []
    assert result["errors"] == ["kaputt: nicht erreichbar"]


def test_pihole_different_ip_is_reported_as_difference(monkeypatch):
    stores = {}
    _install(monkeypatch, stores)
    pi = make_target("pihole")
    stores[pi["id"]] = [RemoteObject("10.0.0.7 h.int.example.invalid", "h.int.example.invalid", {"ip": "10.0.0.7"})]
    entry = make_entry(type="host", name="h.int.example.invalid", target_address="10.0.0.9")

    finding = existence.check_entry(entry)["findings"][0]

    assert finding["diffs"] == [{"label": "Ziel-Adresse", "soll": "10.0.0.9", "ist": "10.0.0.7"}]


def test_link_creates_mapping_but_not_for_object_owned_by_other_entry(monkeypatch):
    stores = {}
    _install(monkeypatch, stores)
    npm = make_target("npm")
    stores[npm["id"]] = [RemoteObject("7", "app.int.example.invalid", _npm_fields())]
    entry = make_entry(name="app.int.example.invalid")
    other = make_entry(name="other.int.example.invalid")

    models.upsert_mapping(other["id"], npm["id"], "7")
    assert existence.link(entry["id"], npm["id"], "7") is False

    models.delete_mapping(other["id"], npm["id"])
    assert existence.link(entry["id"], npm["id"], "7") is True
    assert models.get_mapping(entry["id"], npm["id"])["remote_id"] == "7"
    assert existence.check_entry(entry)["findings"][0]["linked"] is True


def test_link_rejects_object_with_other_name(monkeypatch):
    stores = {}
    _install(monkeypatch, stores)
    npm = make_target("npm")
    stores[npm["id"]] = [RemoteObject("7", "fremd.int.example.invalid", _npm_fields())]
    entry = make_entry(name="app.int.example.invalid")

    assert existence.link(entry["id"], npm["id"], "7") is False


def test_creating_entry_redirects_to_check_when_name_exists_on_target(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")
        stores = {}
        _install(monkeypatch, stores)
        pi = make_target("pihole")
        stores[pi["id"]] = [RemoteObject("10.0.0.7 nas", "nas", {"ip": "10.0.0.7"})]

        resp = client.post("/entries/new", data={"type": "host", "name": "nas", "target_address": "10.0.0.9",
                                                 "enabled": "on", f"target_{pi['id']}": "on"},
                           follow_redirects=False)
        entry = models.get_entry_by_name("nas")
        assert resp.headers["location"].endswith(f"/entries/{entry['id']}/check?new=1")

        page = client.get(resp.headers["location"])
        assert "Es gibt diesen Namen schon auf einem Ziel" in page.text
        assert "Verknüpfen" in page.text

        done = client.post(f"/entries/{entry['id']}/check/link",
                           data={"target_id": str(pi["id"]), "remote_id": "10.0.0.7 nas", "mode": "link"},
                           follow_redirects=False)
        assert done.status_code == 303
        assert models.get_mapping(entry["id"], pi["id"]) is not None


def test_creating_entry_goes_to_entry_page_when_nothing_exists(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")
        stores = {}
        _install(monkeypatch, stores)
        pi = make_target("pihole")
        stores[pi["id"]] = []

        resp = client.post("/entries/new", data={"type": "host", "name": "neu", "target_address": "10.0.0.9",
                                                 "enabled": "on"}, follow_redirects=False)

        assert resp.headers["location"].endswith("?msg=angelegt")
