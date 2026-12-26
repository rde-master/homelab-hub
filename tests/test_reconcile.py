import pytest

from app import models, reconcile, settings
from app.targets.base import AdapterError, RemoteObject, TargetAdapter

from .conftest import make_entry, make_target


@pytest.fixture
def fake_registry(monkeypatch):
    stores: dict[int, dict[str, RemoteObject]] = {}
    fail_flags: dict[int, bool] = {}

    class FakeAdapter(TargetAdapter):
        def __init__(self, target_row):
            super().__init__(target_row)
            self.kind = target_row["kind"]
            self._tid = target_row["id"]
            stores.setdefault(self._tid, {})
            self._counter = 1000

        def test_connection(self):
            return (not fail_flags.get(self._tid, False), "ok")

        def applies_to(self, entry):
            if self.kind == "npm":
                return entry["type"] == "service"
            return entry["type"] == "host" or (entry["type"] == "service" and entry["explicit_dns"])

        def list_state(self):
            if fail_flags.get(self._tid, False):
                raise AdapterError("nicht erreichbar (simuliert)")
            return list(stores[self._tid].values())

        def needs_update(self, entry, current):
            return current.fields.get("addr") != entry["target_address"]

        def create(self, entry):
            self._counter += 1
            rid = str(self._counter)
            stores[self._tid][rid] = RemoteObject(rid, entry["name"], {"addr": entry["target_address"]})
            return rid

        def update(self, entry, remote_id):
            stores[self._tid][remote_id] = RemoteObject(remote_id, entry["name"], {"addr": entry["target_address"]})
            return remote_id

        def delete(self, remote_id):
            stores[self._tid].pop(remote_id, None)

    def fake_build_adapter(target_row):
        return FakeAdapter(target_row)

    monkeypatch.setattr("app.reconcile.build_adapter", fake_build_adapter)
    settings.set("dry_run", "0")
    return {"stores": stores, "fail_flags": fail_flags}


def test_missing_creates(fake_registry):
    target = make_target("npm")
    entry = make_entry()

    result = reconcile.run("test")

    assert result["status"] == "success"
    assert result["counters"]["created"] == 1
    mapping = models.get_mapping(entry["id"], target["id"])
    assert mapping is not None
    assert fake_registry["stores"][target["id"]][mapping["remote_id"]].name == entry["name"]


def test_identical_is_skipped(fake_registry):
    make_target("npm")
    make_entry()

    reconcile.run("t1")
    result = reconcile.run("t2")

    assert result["counters"]["created"] == 0
    assert result["counters"]["updated"] == 0


def test_deviating_is_updated(fake_registry):
    make_target("npm")
    entry = make_entry()

    reconcile.run("t1")
    models.update_entry(entry["id"], target_address="10.0.0.99")
    result = reconcile.run("t2")

    assert result["counters"]["updated"] == 1


def test_disabled_entry_is_removed_remotely(fake_registry):
    target = make_target("npm")
    entry = make_entry()
    # weitere Einträge, damit das Deaktivieren eines einzelnen nicht die
    # Abbruchschwelle (Anteil gelöschter Mappings) auslöst
    make_entry(name="b.int.example.invalid")
    make_entry(name="c.int.example.invalid")

    reconcile.run("t1")
    models.update_entry(entry["id"], enabled=0)
    result = reconcile.run("t2")

    assert result["counters"]["deleted"] == 1
    assert models.get_mapping(entry["id"], target["id"]) is None


def test_mapping_present_but_remote_missing_is_recreated(fake_registry):
    target = make_target("npm")
    entry = make_entry()

    reconcile.run("t1")
    mapping = models.get_mapping(entry["id"], target["id"])
    del fake_registry["stores"][target["id"]][mapping["remote_id"]]

    result = reconcile.run("t2")

    assert result["counters"]["created"] == 1
    new_mapping = models.get_mapping(entry["id"], target["id"])
    assert new_mapping["remote_id"] in fake_registry["stores"][target["id"]]


def test_exclusion_removes_only_that_target(fake_registry):
    t1 = make_target("npm", label="a")
    t2 = make_target("npm", label="b")
    entry = make_entry()

    reconcile.run("t1")
    models.set_exclusions(entry["id"], {t1["id"]})
    reconcile.run("t2")

    assert models.get_mapping(entry["id"], t1["id"]) is None
    assert models.get_mapping(entry["id"], t2["id"]) is not None


def test_exclusion_lifted_recreates(fake_registry):
    t1 = make_target("npm")
    entry = make_entry()
    models.set_exclusions(entry["id"], {t1["id"]})

    reconcile.run("t1")
    assert models.get_mapping(entry["id"], t1["id"]) is None

    models.set_exclusions(entry["id"], set())
    reconcile.run("t2")

    assert models.get_mapping(entry["id"], t1["id"]) is not None


def test_new_target_gets_all_unexcluded_entries(fake_registry):
    make_entry(name="a.int.example.invalid")
    make_entry(name="b.int.example.invalid")
    make_target("npm")

    result = reconcile.run("t1")

    assert result["counters"]["created"] == 2


def test_entry_without_exclusions_applies_regardless_of_target_count(fake_registry):
    entry = make_entry()
    t1 = make_target("npm", label="a")
    reconcile.run("t1")
    t2 = make_target("npm", label="b")
    reconcile.run("t2")

    assert models.get_mapping(entry["id"], t1["id"]) is not None
    assert models.get_mapping(entry["id"], t2["id"]) is not None


def test_unmanaged_objects_are_reported_not_touched(fake_registry):
    target = make_target("npm")
    fake_registry["stores"].setdefault(target["id"], {})["999"] = RemoteObject(
        "999", "manuell.int.example.invalid", {"addr": "1.2.3.4"}
    )

    result = reconcile.run("t1")

    assert "999" in fake_registry["stores"][target["id"]]
    assert result["counters"]["unmanaged"] == 1


def test_abort_when_deleting_more_than_threshold(fake_registry):
    make_target("npm")
    entries = [make_entry(name=f"e{i}.int.example.invalid") for i in range(4)]
    reconcile.run("seed")
    assert models.count_mappings() == 4

    for e in entries:
        models.update_entry(e["id"], enabled=0)
    settings.set("abort_threshold", "0.5")

    result = reconcile.run("t2")

    assert result["status"] == "aborted"
    assert models.count_mappings() == 4


def test_unreachable_target_is_partial_others_still_sync(fake_registry):
    t_bad = make_target("npm", label="bad")
    t_good = make_target("npm", label="good")
    entry = make_entry()
    fake_registry["fail_flags"][t_bad["id"]] = True

    result = reconcile.run("t1")

    assert result["status"] == "partial"
    assert models.get_mapping(entry["id"], t_good["id"]) is not None
    assert models.get_mapping(entry["id"], t_bad["id"]) is None


def test_dry_run_makes_no_remote_calls(fake_registry):
    target = make_target("npm")
    entry = make_entry()
    settings.set("dry_run", "1")

    result = reconcile.run("t1")

    assert result["status"] == "success"
    assert models.get_mapping(entry["id"], target["id"]) is None
    assert len(fake_registry["stores"][target["id"]]) == 0


def test_overlapping_run_is_prevented(fake_registry, monkeypatch):
    monkeypatch.setattr("app.models.any_run_active", lambda: True)

    result = reconcile.run("t1")

    assert result["status"] == "skipped"


def test_remove_entry_everywhere_cleans_up_before_hard_delete(fake_registry):
    target = make_target("npm")
    entry = make_entry()
    reconcile.run("t1")
    mapping = models.get_mapping(entry["id"], target["id"])
    assert mapping["remote_id"] in fake_registry["stores"][target["id"]]

    reconcile.remove_entry_everywhere(entry["id"])

    assert mapping["remote_id"] not in fake_registry["stores"][target["id"]]
    assert models.get_mapping(entry["id"], target["id"]) is None


def test_external_entries_are_never_synced(fake_registry):
    # Externe Dienste/Maschinen gehören nie in NPM oder Pi-hole.
    npm = make_target("npm", label="npm")
    pihole = make_target("pihole", label="pihole")
    make_entry(name="status.example.com", external=1, target_address="")
    make_entry(type="host", name="vps.example.com", external=1, target_address="203.0.113.5",
               target_port=None, scheme=None)

    result = reconcile.run("test")

    assert result["counters"]["created"] == 0
    assert fake_registry["stores"][npm["id"]] == {} and fake_registry["stores"][pihole["id"]] == {}


def test_entry_turned_external_is_removed_from_targets(fake_registry):
    target = make_target("npm")
    entry = make_entry()
    reconcile.run("t1")
    assert fake_registry["stores"][target["id"]]

    with models.connect() as conn:
        conn.execute("UPDATE entries SET external = 1 WHERE id = ?", (entry["id"],))
    settings.set("abort_threshold", "1")  # 1 von 1 löschen = 100 %, sonst greift der Schutz
    result = reconcile.run("t2")

    assert result["counters"]["deleted"] == 1
    assert fake_registry["stores"][target["id"]] == {}


def test_only_entry_touches_just_that_entry(fake_registry):
    npm, pihole = make_target("npm", label="npm"), make_target("pihole", label="pi")
    mine = make_entry(name="mine.int.example.invalid", explicit_dns=1)
    other = make_entry(name="other.int.example.invalid", explicit_dns=1)
    fake_registry["stores"].setdefault(npm["id"], {})["999"] = RemoteObject("999", "fremd", {"addr": "1.2.3.4"})

    result = reconcile.run("eintrag", dry_run=False, only_entry_id=mine["id"])
    assert result["counters"]["created"] == 2 and result["counters"]["unmanaged"] == 0
    assert models.get_mapping(mine["id"], npm["id"]) and models.get_mapping(mine["id"], pihole["id"])
    assert models.get_mapping(other["id"], npm["id"]) is None          # der andere bleibt, wie er ist
    assert "999" in fake_registry["stores"][npm["id"]]

    # Abschalten entfernt ihn sofort — die Abbruchschwelle gilt für einen einzelnen Eintrag nicht
    settings.set("abort_threshold", "0.1")
    models.update_entry(mine["id"], enabled=0)
    result = reconcile.run("eintrag", dry_run=False, only_entry_id=mine["id"])
    assert result["status"] == "success" and result["counters"]["deleted"] == 2
    assert models.get_mapping(mine["id"], npm["id"]) is None
