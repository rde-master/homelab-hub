from app import adopt, models
from app.targets.base import RemoteObject, TargetAdapter

from .conftest import make_target


def _install_fake_adapter(monkeypatch, stores):
    class FakeAdapter(TargetAdapter):
        def __init__(self, target_row):
            super().__init__(target_row)
            self._tid = target_row["id"]

        def test_connection(self):
            return True, "ok"

        def applies_to(self, entry):
            return entry["type"] == "service"

        def list_state(self):
            return list(stores.get(self._tid, {}).values())

        def needs_update(self, entry, current):
            return False

        def create(self, entry):
            raise NotImplementedError

        def update(self, entry, remote_id):
            raise NotImplementedError

        def delete(self, remote_id):
            raise NotImplementedError

    monkeypatch.setattr("app.adopt.build_adapter", lambda t: FakeAdapter(t))


def test_adopt_finds_matches_on_all_targets_without_duplicates(monkeypatch):
    stores = {}
    _install_fake_adapter(monkeypatch, stores)

    t1 = make_target("npm", label="a")
    t2 = make_target("npm", label="b")
    stores[t1["id"]] = {
        "10": RemoteObject("10", "svc.int.example.invalid",
                           {"forward_host": "10.0.0.5", "forward_port": 80, "forward_scheme": "http"})
    }
    stores[t2["id"]] = {
        "20": RemoteObject("20", "svc.int.example.invalid",
                           {"forward_host": "10.0.0.5", "forward_port": 80, "forward_scheme": "http"})
    }

    candidates = adopt.list_candidates(t1["id"])
    assert len(candidates) == 1
    assert candidates[0]["name"] == "svc.int.example.invalid"

    selected = [{**c, "type": c["suggested_type"]} for c in candidates]
    created = adopt.adopt(selected)
    assert len(created) == 1
    entry_id = created[0]
    assert models.get_mapping(entry_id, t1["id"])["remote_id"] == "10"
    assert models.get_mapping(entry_id, t2["id"])["remote_id"] == "20"

    # zweiter Scan findet nichts mehr Neues
    assert adopt.list_candidates(t1["id"]) == []

    # erneute Übernahme derselben Kandidaten legt kein Duplikat an
    created_again = adopt.adopt(selected)
    assert created_again == []
    assert len(models.list_entries()) == 1


def _npm_remote(**over):
    fields = {
        "forward_scheme": "http", "forward_host": "10.0.0.5", "forward_port": 80,
        "certificate_id": 0, "ssl_forced": True, "hsts_enabled": False,
        "http2_support": True, "block_exploits": True, "allow_websocket_upgrade": True,
        "advanced_config": "", "enabled": True,
    }
    fields.update(over)
    return fields


def _install_npm_adapter(monkeypatch, stores, certs=()):
    from app.targets.npm import NPMAdapter

    class Fake(NPMAdapter):
        def __init__(self, row):
            super().__init__(row)

        def list_state(self):
            return list(stores.get(self.target_id, {}).values())

        def list_certificates(self):
            return list(certs)

    monkeypatch.setattr("app.adopt.build_adapter", lambda t: Fake(t))


def test_adopt_reads_npm_options(monkeypatch):
    stores = {}
    _install_npm_adapter(monkeypatch, stores)
    t = make_target("npm")
    stores[t["id"]] = {"1": RemoteObject("1", "svc.int.example.invalid", _npm_remote())}

    candidates = adopt.list_candidates(t["id"])
    assert candidates[0]["options"]["force_ssl"] is True
    assert candidates[0]["options"]["websockets"] is True

    created = adopt.adopt([{**c, "type": "service", "options": c["options_json"]} for c in candidates])
    import json
    opts = json.loads(models.get_entry(created[0])["options"])
    assert opts["force_ssl"] is True and opts["websockets"] is True


def test_adopt_ignores_unknown_option_keys():
    created = adopt.adopt([{
        "type": "service", "name": "x.int.example.invalid", "target_address": "10.0.0.1",
        "options": '{"force_ssl": true, "evil": 1}',
    }])
    import json
    assert json.loads(models.get_entry(created[0])["options"]) == {"force_ssl": True}


def test_compare_existing_reports_differences_and_in_sync(monkeypatch):
    from .conftest import make_entry
    stores = {}
    _install_npm_adapter(monkeypatch, stores)
    t = make_target("npm")
    make_entry(name="a.int.example.invalid", target_address="10.0.0.5", target_port=80,
               options={"force_ssl": True, "websockets": True})
    make_entry(name="b.int.example.invalid", target_address="10.0.0.9", target_port=80,
               options={"force_ssl": True, "websockets": True})
    stores[t["id"]] = {
        "1": RemoteObject("1", "a.int.example.invalid", _npm_remote()),
        "2": RemoteObject("2", "b.int.example.invalid", _npm_remote(hsts_enabled=True)),
        "3": RemoteObject("3", "unbekannt.int.example.invalid", _npm_remote()),
    }

    rows, in_sync = adopt.compare_existing([t["id"]])
    assert in_sync == 1
    assert [r["name"] for r in rows] == ["b.int.example.invalid"]
    labels = {d["label"] for d in rows[0]["diffs"]}
    assert labels == {"Ziel-Adresse", "HSTS"}


def test_sync_from_target_updates_entry_and_keeps_foreign_options(monkeypatch):
    from .conftest import make_entry
    stores = {}
    _install_npm_adapter(monkeypatch, stores)
    t = make_target("npm")
    entry = make_entry(name="a.int.example.invalid", target_address="10.0.0.9", target_port=81,
                       options={"hsts": True, "docker_connection_id": 3})
    stores[t["id"]] = {"1": RemoteObject("1", "a.int.example.invalid", _npm_remote())}

    assert adopt.sync_from_target(entry["id"], t["id"]) is True

    import json
    updated = models.get_entry(entry["id"])
    opts = json.loads(updated["options"])
    assert updated["target_address"] == "10.0.0.5" and updated["target_port"] == 80
    assert opts["hsts"] is False and opts["force_ssl"] is True
    assert opts["docker_connection_id"] == 3
    assert models.get_mapping(entry["id"], t["id"])["remote_id"] == "1"
    rows, _ = adopt.compare_existing([t["id"]])
    assert rows == []


def test_pihole_diff_and_sync(monkeypatch):
    from .conftest import make_entry
    _install_fake_adapter(monkeypatch, {})
    from app.targets.pihole import PiholeAdapter

    class FakePihole(PiholeAdapter):
        def list_state(self):
            return [RemoteObject("10.0.0.7 h.int.example.invalid", "h.int.example.invalid", {"ip": "10.0.0.7"})]

    monkeypatch.setattr("app.adopt.build_adapter", lambda t: FakePihole(t))
    t = make_target("pihole")
    entry = make_entry(type="host", name="h.int.example.invalid", target_address="10.0.0.8",
                       target_port=None, scheme=None)

    rows, _ = adopt.compare_existing([t["id"]])
    assert rows[0]["diffs"] == [{"label": "Ziel-Adresse", "soll": "10.0.0.8", "ist": "10.0.0.7"}]
    assert adopt.sync_from_target(entry["id"], t["id"])
    assert models.get_entry(entry["id"])["target_address"] == "10.0.0.7"
