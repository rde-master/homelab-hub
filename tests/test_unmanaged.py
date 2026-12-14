import re

from fastapi.testclient import TestClient

from app import models, unmanaged
from app.main import app
from app.targets.base import AdapterError, RemoteObject
from app.targets.npm import NPMAdapter
from app.targets.pihole import PiholeAdapter

from .conftest import make_entry, make_target


def _login(client, capsys):
    password = re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)
    client.post("/login", data={"username": "admin", "password": password})


def _install(monkeypatch, stores, deleted):
    class FakeNPM(NPMAdapter):
        def list_state(self):
            return list(stores.get(self.target_id, []))

        def delete(self, remote_id):
            deleted.append((self.target_id, remote_id))
            stores[self.target_id] = [o for o in stores[self.target_id] if o.remote_id != remote_id]

    class FakePihole(PiholeAdapter):
        def list_state(self):
            return list(stores.get(self.target_id, []))

        def delete(self, remote_id):
            deleted.append((self.target_id, remote_id))
            stores[self.target_id] = [o for o in stores[self.target_id] if o.remote_id != remote_id]

    monkeypatch.setattr("app.unmanaged.build_adapter",
                        lambda t: (FakeNPM if t["kind"] == "npm" else FakePihole)(t))


def _npm_obj(rid, name, aliases=()):
    return RemoteObject(rid, name, {"forward_scheme": "http", "forward_host": "10.0.0.5", "forward_port": 80},
                        aliases=list(aliases) or [name])


def test_scan_separates_mapped_known_name_and_unknown(monkeypatch):
    stores, deleted = {}, []
    _install(monkeypatch, stores, deleted)
    npm = make_target("npm")
    mapped = make_entry(name="a.int.example.invalid")
    make_entry(name="b.int.example.invalid")
    models.upsert_mapping(mapped["id"], npm["id"], "1")
    stores[npm["id"]] = [
        _npm_obj("1", "a.int.example.invalid"),
        _npm_obj("2", "b.int.example.invalid"),
        _npm_obj("3", "fremd.example.invalid"),
    ]

    (group,) = unmanaged.scan()

    assert [r["name"] for r in group["unknown"]] == ["fremd.example.invalid"]
    assert [r["name"] for r in group["name_known"]] == ["b.int.example.invalid"]
    assert group["total"] == 3


def test_scan_reports_unreachable_target(monkeypatch):
    stores, deleted = {}, []
    _install(monkeypatch, stores, deleted)
    npm = make_target("npm")

    class Boom(NPMAdapter):
        def list_state(self):
            raise AdapterError("nicht erreichbar")

    monkeypatch.setattr("app.unmanaged.build_adapter", lambda t: Boom(t))

    (group,) = unmanaged.scan()

    assert group["error"] == "nicht erreichbar" and group["unknown"] == []


def test_delete_removes_only_still_unmanaged_objects(monkeypatch):
    stores, deleted = {}, []
    _install(monkeypatch, stores, deleted)
    pi = make_target("pihole")
    make_entry(type="host", name="eigen", target_address="10.0.0.9")
    stores[pi["id"]] = [
        RemoteObject("10.0.0.1 fremd", "fremd", {"ip": "10.0.0.1"}),
        RemoteObject("10.0.0.2 eigen", "eigen", {"ip": "10.0.0.2"}),
    ]

    result = unmanaged.delete([(pi["id"], "10.0.0.1 fremd"), (pi["id"], "10.0.0.2 eigen"),
                               (pi["id"], "gibt-es-nicht")])

    assert result["deleted"] == ["fremd"]
    assert len(result["skipped"]) == 2
    assert deleted == [(pi["id"], "10.0.0.1 fremd")]


def test_delete_never_touches_mapped_object(monkeypatch):
    stores, deleted = {}, []
    _install(monkeypatch, stores, deleted)
    npm = make_target("npm")
    entry = make_entry(name="x.int.example.invalid")
    models.upsert_mapping(entry["id"], npm["id"], "1")
    stores[npm["id"]] = [_npm_obj("1", "umbenannt.example.invalid")]

    result = unmanaged.delete([(npm["id"], "1")])

    assert result["deleted"] == [] and deleted == []


def test_route_requires_confirmation_and_deletes(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        stores, deleted = {}, []
        _install(monkeypatch, stores, deleted)
        pi = make_target("pihole")
        stores[pi["id"]] = [RemoteObject("10.0.0.1 fremd", "fremd", {"ip": "10.0.0.1"})]

        page = client.get("/unmanaged")
        assert "fremd" in page.text and "nicht im Hub" in page.text

        client.post("/unmanaged/delete", data={"obj": f"{pi['id']}|10.0.0.1 fremd"}, follow_redirects=False)
        assert deleted == []

        resp = client.post("/unmanaged/delete", data={"obj": f"{pi['id']}|10.0.0.1 fremd", "confirm": "on"},
                           follow_redirects=False)
        assert resp.status_code == 303
        assert deleted == [(pi["id"], "10.0.0.1 fremd")]
        events = [a["event"] for a in models.list_audit(category="sync", limit=20)]
        assert "fremdobjekt_geloescht" in events
