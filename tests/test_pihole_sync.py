"""Pi-hole-Sync (Master → Replikas), Stand der Instanzen, Gravity und Update."""
import json
import re
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from app import ansible, models, pihole_sync, settings
from app.main import app
from tests.conftest import make_entry, make_target
from tests.fake_pihole import FakePihole


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


MASTER = dict(
    groups=[{"id": 0, "name": "Default", "comment": "The default group", "enabled": True},
            {"id": 3, "name": "Kinder", "comment": "strenger", "enabled": True}],
    lists=[{"id": 1, "address": "https://lists.example/ads.txt", "type": "block", "comment": None, "groups": [0],
            "enabled": True, "status": 2},
           {"id": 2, "address": "https://lists.example/kids.txt", "type": "block", "comment": "nur Kinder",
            "groups": [3], "enabled": True, "status": 4}],
    domains=[{"id": 1, "domain": r"(\.|^)tracker/[a-z]+$", "type": "deny", "kind": "regex", "comment": "",
              "groups": [0, 3], "enabled": True},
             {"id": 2, "domain": "ok.example", "type": "allow", "kind": "exact", "comment": None, "groups": [0],
              "enabled": True}],
    clients=[{"id": 1, "client": "10.0.0.50", "comment": "Tablet", "groups": [3]}],
    config={"dns": {"upstreams": ["1.1.1.1", "9.9.9.9"], "hosts": ["10.0.0.1 master-only.lan"], "dnssec": True}},
)
REPLICA = dict(
    groups=[{"id": 0, "name": "Default", "comment": "The default group", "enabled": True},
            {"id": 7, "name": "Kinder", "comment": "alt", "enabled": True},
            {"id": 8, "name": "Gäste", "comment": None, "enabled": True}],
    lists=[{"id": 9, "address": "https://lists.example/ads.txt", "type": "block", "comment": "", "groups": [0],
            "enabled": True, "status": 2},
           {"id": 10, "address": "https://lists.example/old.txt", "type": "block", "comment": None, "groups": [0],
            "enabled": True, "status": 2}],
    config={"dns": {"upstreams": ["9.9.9.9"], "hosts": ["10.0.0.2 replica-only.lan"], "dnssec": True}},
)


@pytest.fixture
def piholes(monkeypatch):
    """Zwei Pi-hole-Ziele (Master + Replika) mit Fake-API; Aufträge laufen synchron."""
    master_t = make_target("pihole", label="ph-master", url="http://ph1.lan")
    replica_t = make_target("pihole", label="ph-replica", url="http://ph2.lan")
    fakes = {master_t["id"]: FakePihole(**MASTER), replica_t["id"]: FakePihole(**REPLICA)}
    monkeypatch.setattr(pihole_sync, "build_api",
                        lambda t: pihole_sync.PiholeApi(t, client=fakes[t["id"]].client(t["url"])))
    monkeypatch.setattr(pihole_sync._executor, "submit", lambda fn, *args: fn(*args))
    settings.set("pihole_master_target_id", str(master_t["id"]))
    return master_t, replica_t, fakes


def test_sync_mirrors_master_and_maps_groups_by_name(piholes):
    master_t, replica_t, fakes = piholes
    settings.set("pihole_sync_items", "groups,adlists,domains,clients,config_dns")
    job_id = pihole_sync.start_sync(trigger="test")
    job = models.get_pihole_job(job_id)
    replica = fakes[replica_t["id"]]
    kids_id = next(g["id"] for g in replica.groups if g["name"] == "Kinder")

    assert job["status"] == "success", job["output"]
    assert kids_id == 7  # vorhandene Gruppe behält ihre eigene ID
    assert {g["name"]: g["comment"] for g in replica.groups} == {"Default": "The default group", "Kinder": "strenger"}
    lists = {a["address"]: a for a in replica.lists}
    assert set(lists) == {"https://lists.example/ads.txt", "https://lists.example/kids.txt"}
    assert lists["https://lists.example/kids.txt"]["groups"] == [7]
    regex = next(d for d in replica.domains if d["kind"] == "regex")
    assert regex["domain"] == r"(\.|^)tracker/[a-z]+$" and regex["groups"] == [0, 7]
    assert replica.clients[0]["client"] == "10.0.0.50" and replica.clients[0]["groups"] == [7]
    # Konfiguration: Upstreams übernommen, lokale DNS-Einträge unangetastet.
    assert replica.config["dns"]["upstreams"] == ["1.1.1.1", "9.9.9.9"]
    assert replica.config["dns"]["hosts"] == ["10.0.0.2 replica-only.lan"]
    # Listen geändert → Gravity auf der Replika, nie auf dem Master; Sitzungen abgemeldet.
    assert replica.gravity_runs == 1 and fakes[master_t["id"]].gravity_runs == 0
    assert not fakes[master_t["id"]].writes
    assert replica.sessions_open == 0 and fakes[master_t["id"]].sessions_open == 0

    # Zweiter Lauf: nichts mehr zu tun.
    writes_before = len(replica.writes)
    second = models.get_pihole_job(pihole_sync.start_sync(trigger="test"))
    assert "bereits synchron" in second["output"]
    assert len(replica.writes) == writes_before


def test_dry_run_only_reports(piholes):
    _, replica_t, fakes = piholes
    job = models.get_pihole_job(pihole_sync.start_sync(trigger="test", dry_run=True))
    summary = json.loads(job["summary"])[str(replica_t["id"])]

    assert job["status"] == "success"
    assert not fakes[replica_t["id"]].writes
    assert "Liste löschen: https://lists.example/old.txt · block" in job["output"]
    assert summary["delete"] >= 2  # alte Liste und Gruppe „Gäste“


def test_sync_without_master_fails_cleanly(piholes):
    settings.set("pihole_master_target_id", "")
    job = models.get_pihole_job(pihole_sync.start_sync(trigger="test"))
    assert job["status"] == "failed" and "Kein Master" in job["output"]


def test_excluded_replica_is_not_touched(piholes):
    _, replica_t, fakes = piholes
    settings.set("pihole_sync_excluded", str(replica_t["id"]))
    job = models.get_pihole_job(pihole_sync.start_sync(trigger="test"))
    assert job["status"] == "failed" and "Keine Replikas" in job["output"]
    assert not fakes[replica_t["id"]].writes


def test_overview_reports_versions_gravity_and_drift(piholes):
    master_t, replica_t, fakes = piholes
    fakes[replica_t["id"]].version["core"]["remote"]["version"] = "v6.5"
    fakes[replica_t["id"]].gravity_last = int(time.time()) - 20 * 86400
    fakes[master_t["id"]].gravity_last = int(time.time()) - 3600
    data = pihole_sync.overview()
    rows = {r["target"]["id"]: r for r in data["rows"]}

    master, replica = rows[master_t["id"]], rows[replica_t["id"]]
    assert master["role"] == "master" and not master["version"]["outdated"] and not master["gravity_stale"]
    assert master["lists_failed"] == ["https://lists.example/kids.txt"]
    assert replica["role"] == "replica" and replica["version"]["outdated"] and replica["gravity_stale"]
    assert replica["counts"]["create"] >= 1 and replica["counts"]["delete"] >= 1


def test_settings_allow_exactly_one_master(capsys, piholes):
    master_t, replica_t, _ = piholes
    third = make_target("pihole", label="ph3", url="http://ph3.lan")
    with TestClient(app) as client:
        _login(client, capsys)
        client.post("/pihole/settings", data={
            "master": str(replica_t["id"]), f"include_{master_t['id']}": "on",
            "item_groups": "on", "item_adlists": "on", "pihole_sync_interval_minutes": "1",
        })
        bad = client.post("/pihole/settings", data={"master": "9999"}, follow_redirects=False)

    assert pihole_sync.master_id() == replica_t["id"]
    assert pihole_sync.selected_items() == ["groups", "adlists"]
    assert pihole_sync.excluded_ids() == {third["id"]}  # nicht eingeschaltet → ausgenommen
    assert settings.get("pihole_sync_interval_minutes") == "5"  # Untergrenze
    assert "error=" in bad.headers["location"]


def test_pages_render(capsys, piholes):
    _, replica_t, _ = piholes
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/pihole")
        status = client.get("/pihole/status")
        gravity = client.post("/pihole/gravity", data={"target_id": str(replica_t["id"])}, follow_redirects=False)
        job_page = client.get(gravity.headers["location"])
        targets = client.get("/targets")

    assert page.status_code == 200 and "Pi-hole-Sync" in page.text
    assert status.status_code == 200 and "ph-replica" in status.text and "Abweichung" in status.text
    assert "built-in method" not in status.text and "geändert" in status.text
    assert gravity.headers["location"].startswith("/pihole/jobs/")
    assert job_page.status_code == 200 and "Done." in job_page.text and "\x1b" not in job_page.text
    assert ">Master</a>" in targets.text


def test_update_starts_rollout_with_builtin_ansible(capsys, piholes, monkeypatch):
    _, replica_t, _ = piholes
    from app import pihole_update
    submitted = []
    monkeypatch.setattr(pihole_update._executor, "submit", lambda fn, *args: submitted.append(args))
    make_entry(type="host", name="ph2.lan", target_address="10.0.0.2", target_port=None, scheme=None)
    with TestClient(app) as client:
        _login(client, capsys)
        missing = client.post("/pihole/update", data={"target_id": replica_t["id"]}, follow_redirects=False)
        cred = models.create_ansible_credential(label="root", username="root", secret=settings.encrypt_secret("pw"))
        settings.set("pihole_update_credential_id", str(cred))
        ok = client.post("/pihole/update", data={"target_id": replica_t["id"]}, follow_redirects=False)

    assert "Zugangsdaten" in missing.headers["location"] and len(submitted) == 1
    job_id = submitted[0][0]
    assert ok.headers["location"] == f"/pihole/jobs/{job_id}"
    steps = pihole_update.steps_of(models.get_pihole_job(job_id))
    assert [(s["label"], s["method"]) for s in steps] == [("ph-replica", "ansible")]


def test_builtin_playbook_is_valid_and_paths_are_confined():
    path = ansible.resolve_builtin("builtin:pihole_update.yml")
    play = yaml.safe_load(path.read_text())
    assert play[0]["become"] is True
    assert any(t.get("ansible.builtin.command") == "pihole -up" for t in play[0]["tasks"])
    with pytest.raises(ansible.AnsibleError):
        ansible.resolve_builtin("builtin:../main.py")


def test_plan_handles_default_group_and_comment_normalisation():
    master = {"groups": [{"id": 0, "name": "Default", "comment": None, "enabled": True}],
              "adlists": [{"address": "a", "type": "block", "comment": None, "groups": [0], "enabled": True}]}
    replica = {"groups": [{"id": 0, "name": "Default", "comment": "", "enabled": True}],
               "adlists": [{"address": "a", "type": "block", "comment": "", "groups": [0], "enabled": True}]}
    assert pihole_sync.plan(master, replica, ["groups", "adlists"]) == []
