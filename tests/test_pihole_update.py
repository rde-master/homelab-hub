"""Pi-hole-Updates: Versionsstand, Weg (Ansible/Dockhand), Rollout nacheinander mit Abbruch,
Seiten und Einbindung in Handlungsbedarf, Meldungen und den Updates-Reiter der Maschine."""
import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import ansible, attention, homeassistant, models, pihole_sync, pihole_update, settings, update_status
from app.main import app
from tests.conftest import make_entry, make_target
from tests.fake_pihole import FakePihole

OLD = {"core": {"local": {"version": "v6.0.4"}, "remote": {"version": "v6.0.5"}},
       "web": {"local": {"version": "v6.1"}, "remote": {"version": "v6.1"}},
       "ftl": {"local": {"version": "v6.1"}, "remote": {"version": "v6.2"}},
       "docker": {"local": None, "remote": None}}
NEW = {"core": {"local": {"version": "v6.0.5"}, "remote": {"version": "v6.0.5"}},
       "web": {"local": {"version": "v6.1"}, "remote": {"version": "v6.1"}},
       "ftl": {"local": {"version": "v6.2"}, "remote": {"version": "v6.2"}},
       "docker": {"local": None, "remote": None}}


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


@pytest.fixture
def fleet(monkeypatch):
    """Master + zwei Replikas, alle veraltet, je eine Maschine; Rollout läuft synchron und ohne Pausen."""
    import copy
    targets = {name: make_target("pihole", label=name, url=f"http://{name}.lan") for name in ("ph-a", "ph-b", "ph-c")}
    fakes = {t["id"]: FakePihole(version=copy.deepcopy(OLD)) for t in targets.values()}
    monkeypatch.setattr(pihole_sync, "build_api",
                        lambda t: pihole_sync.PiholeApi(t, client=fakes[t["id"]].client(t["url"])))
    monkeypatch.setattr(pihole_update._executor, "submit", lambda fn, *args: fn(*args))
    monkeypatch.setattr(pihole_update, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(pihole_update, "POLL_SECONDS", 0)
    monkeypatch.setattr(pihole_update, "HEALTH_TIMEOUT", 0)
    # Master ist „ph-a“ — alphabetisch vorn, muss trotzdem zuletzt drankommen.
    settings.set("pihole_master_target_id", str(targets["ph-a"]["id"]))
    for name in targets:
        make_entry(type="host", name=f"{name}.lan", target_address=f"10.0.9.{len(name)}", target_port=None, scheme=None)
    cred = models.create_ansible_credential(label="root", username="root", secret=settings.encrypt_secret("pw"))
    settings.set("pihole_update_credential_id", str(cred))
    return targets, fakes


def _fake_ansible(monkeypatch, fakes, targets, fail_on=()):
    """execute_run: `pihole -up` gelingt (Fake bekommt die neue Version) oder scheitert."""
    calls = []
    by_host = {f"{name}.lan": t["id"] for name, t in targets.items()}

    def execute(run_id):
        run = models.get_ansible_run(run_id)
        host = json.loads(run["hosts"])[0]["name"]
        calls.append(host)
        if host in fail_on:
            models.update_ansible_run(run_id, status="failed", output="TASK [pihole -up]\nfatal: kaputt\n")
            return
        fakes[by_host[host]].version = json.loads(json.dumps(NEW))
        models.update_ansible_run(run_id, status="success", output="ok\n")

    monkeypatch.setattr(ansible, "execute_run", execute)
    return calls


def test_old_database_gets_update_kind(tmp_path, monkeypatch):
    db = tmp_path / "alt.db"
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE pihole_jobs (
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('sync', 'gravity')),
        target_id INTEGER, trigger TEXT NOT NULL, actor TEXT, dry_run INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL, summary TEXT, output TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, finished_at TEXT)""")
    conn.execute("INSERT INTO pihole_jobs (kind, trigger, status, created_at) VALUES ('sync', 'alt', 'success', '2026-01-01')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("DOMAINHUB_DB_PATH", str(db))
    models.init_db()
    models.init_db()  # zweimal: die Migration läuft nur einmal

    job_id = models.create_pihole_job(kind="update", target_id=None, trigger="t", actor=None, status="queued",
                                      created_at=models.now())
    assert models.get_pihole_job(1)["trigger"] == "alt"
    assert models.get_pihole_job(job_id)["kind"] == "update"


def test_rows_and_plan_put_master_last(fleet):
    targets, _ = fleet
    assert pihole_update.refresh() == 3
    rows = pihole_update.rows()
    assert [r["target"]["label"] for r in rows] == ["ph-b", "ph-c", "ph-a"]
    assert [r["role"] for r in rows] == ["replica", "replica", "master"]
    assert all(r["outdated"] and r["method"]["kind"] == "ansible" for r in rows)
    assert rows[0]["text"] == "Core v6.0.4 → v6.0.5 · FTL v6.1 → v6.2"
    assert [s["label"] for s in pihole_update.plan([targets["ph-a"]["id"], targets["ph-c"]["id"]])] == ["ph-c", "ph-a"]


def test_method_needs_machine_and_credential_or_dockhand(fleet, monkeypatch):
    targets, _ = fleet
    target = targets["ph-b"]
    assert pihole_update.method_for(target, {})["kind"] == "ansible"
    settings.set("pihole_update_credential_id", "")
    none = pihole_update.method_for(target, {})
    assert none["kind"] == "none" and "Zugangsdaten" in none["reason"]
    docker = pihole_update.method_for(target, {"docker": "2025.06.0"})
    assert docker["kind"] == "none" and "Dockhand" in docker["reason"]
    monkeypatch.setattr(pihole_update, "_pihole_container",
                        lambda entry: (1, {"id": 2, "name": "lab"}, {"id": "abc", "name": "pihole", "image": "pihole/pihole"}))
    found = pihole_update.method_for(target, {"docker": "2025.06.0"})
    assert found["kind"] == "docker" and found["container"]["environment_id"] == 2


def test_rollout_updates_replicas_first_then_master(fleet, monkeypatch):
    targets, fakes = fleet
    calls = _fake_ansible(monkeypatch, fakes, targets)
    pihole_update.refresh()
    job_id = pihole_update.start_rollout(trigger="test", actor="admin", gravity=True)
    job = models.get_pihole_job(job_id)
    steps = pihole_update.steps_of(job)

    assert calls == ["ph-b.lan", "ph-c.lan", "ph-a.lan"]
    assert job["status"] == "success", job["output"]
    assert [s["status"] for s in steps] == ["success"] * 3
    assert steps[0]["message"] == "Core v6.0.4 → v6.0.5 · FTL v6.1 → v6.2 → Core v6.0.5 · Web v6.1 · FTL v6.2"
    run = models.get_ansible_run(steps[0]["run_id"])
    assert run["trigger"] == "pihole-update" and run["playbook"] == "builtin:pihole_update.yml"
    assert pihole_update.options_of(job)["gravity"] is True
    assert not any(r["outdated"] for r in pihole_update.rows())  # neuer Stand gemerkt
    assert pihole_update.problems() == []


def test_rollout_aborts_after_failure_and_spares_master(fleet, monkeypatch):
    targets, fakes = fleet
    calls = _fake_ansible(monkeypatch, fakes, targets, fail_on=("ph-c.lan",))
    pihole_update.refresh()
    job = models.get_pihole_job(pihole_update.start_rollout(trigger="test"))
    steps = {s["label"]: s for s in pihole_update.steps_of(job)}

    assert calls == ["ph-b.lan", "ph-c.lan"]
    assert job["status"] == "failed"
    assert steps["ph-b"]["status"] == "success"
    assert steps["ph-c"]["status"] == "failed" and "fatal: kaputt" in steps["ph-c"]["message"]
    assert steps["ph-a"]["status"] == "aborted"
    assert "Rollout abgebrochen" in job["output"]


def test_rollout_skips_current_and_unreachable_stops(fleet, monkeypatch):
    targets, fakes = fleet
    calls = _fake_ansible(monkeypatch, fakes, targets)
    fakes[targets["ph-b"]["id"]].version = json.loads(json.dumps(NEW))
    job = models.get_pihole_job(pihole_update.start_rollout(trigger="test", only_outdated=True))
    assert [s["status"] for s in pihole_update.steps_of(job)] == ["current", "success", "success"]
    assert calls == ["ph-c.lan", "ph-a.lan"]

    # Nach dem Update antwortet das Pi-hole nicht mehr → Fehler, Rest bleibt unangetastet.
    for fake in fakes.values():
        fake.version = json.loads(json.dumps(OLD))
    broken = targets["ph-b"]["id"]

    def execute(run_id):
        models.update_ansible_run(run_id, status="success")
        fakes[broken].handle = lambda request: (_ for _ in ()).throw(pihole_sync.httpx.ConnectError("weg"))

    monkeypatch.setattr(ansible, "execute_run", execute)
    job = models.get_pihole_job(pihole_update.start_rollout(trigger="test", only_outdated=False))
    steps = pihole_update.steps_of(job)
    assert [s["status"] for s in steps] == ["failed", "aborted", "aborted"]
    assert "antwortet nach dem Update nicht mehr" in steps[0]["message"]


def test_rollout_via_dockhand(fleet, monkeypatch):
    targets, fakes = fleet
    for fake in fakes.values():
        fake.version["docker"] = {"local": "2025.06.0", "remote": "2025.07.0"}
    monkeypatch.setattr(pihole_update, "_pihole_container",
                        lambda entry: (1, {"id": 2, "name": "lab"}, {"id": "c-" + entry["name"], "name": entry["name"],
                                                                     "image": "pihole/pihole:latest"}))
    started = []

    def start(connection_id, environment_id, ids, names, actor=None):
        started.append(names[0])
        target_id = next(t["id"] for n, t in targets.items() if f"{n}.lan" == names[0])
        fakes[target_id].version = {**json.loads(json.dumps(NEW)), "docker": {"local": "2025.07.0", "remote": "2025.07.0"}}
        update_status._jobs[(1, 2)] = {"state": "done", "error": None}
        return True

    monkeypatch.setattr(update_status, "start_container_update", start)
    job = models.get_pihole_job(pihole_update.start_rollout(trigger="test", target_ids=[targets["ph-b"]["id"]]))
    step = pihole_update.steps_of(job)[0]
    assert started == ["ph-b.lan"]
    assert job["status"] == "success" and step["method"] == "docker" and "Docker 2025.07.0" in step["after"]


def test_only_one_rollout_at_a_time(fleet):
    models.create_pihole_job(kind="update", target_id=None, trigger="x", actor=None, status="running",
                             created_at=models.now(), summary=json.dumps({"steps": [], "options": {}}))
    assert pihole_update.start_rollout(trigger="test") is None


def test_pages_settings_and_routes(capsys, fleet, monkeypatch):
    targets, fakes = fleet
    calls = _fake_ansible(monkeypatch, fakes, targets)
    pihole_update.refresh()
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/pihole/updates")
        nav = client.get("/pihole")
        bad = client.post("/pihole/updates/settings", data={"pihole_auto_update_cron": "jeden tag"},
                          follow_redirects=False)
        good = client.post("/pihole/updates/settings",
                           data={"pihole_auto_update": "on", "pihole_auto_update_cron": "30 4 * * *",
                                 "pihole_version_check_hours": "999", "pihole_update_snapshot": "on",
                                 "pihole_update_credential_id": settings.get("pihole_update_credential_id")},
                           follow_redirects=False)
        nothing = client.post("/pihole/update", data={"target_id": "999"}, follow_redirects=False)
        started = client.post("/pihole/update", data={"target_id": "outdated", "snapshot_sent": "1"},
                              follow_redirects=False)
        job_page = client.get(started.headers["location"])
        done = client.post("/pihole/update", data={"target_id": "outdated"}, follow_redirects=False)
        after = client.get("/pihole/updates")
        run_page = client.get(f"/ansible/runs/{pihole_update.steps_of(models.list_pihole_update_jobs(1)[0])[0]['run_id']}")

    assert page.status_code == 200
    text = page.text
    cards = re.findall(r'data-rollout-step="([^"]+)"', text)
    assert cards == ["ph-b", "ph-c", "ph-a"]
    assert "v6.0.4 <span class=\"font-semibold text-warning\">→ v6.0.5</span>" in text and "Replika" in text
    assert 'href="/pihole/updates"' in nav.text
    assert "error=" in bad.headers["location"]
    assert good.headers["location"].startswith("/pihole/updates?msg=")
    assert settings.get_bool("pihole_auto_update") and settings.get("pihole_auto_update_cron") == "30 4 * * *"
    assert settings.get_int("pihole_version_check_hours") == 168 and settings.get_bool("pihole_update_snapshot")
    assert "error=" in nothing.headers["location"]
    assert re.fullmatch(r"/pihole/jobs/\d+", started.headers["location"])
    assert calls == ["ph-b.lan", "ph-c.lan", "ph-a.lan"]
    # snapshot_sent ohne Haken: Snapshot ausdrücklich aus, obwohl die Vorgabe an ist
    assert pihole_update.options_of(models.list_pihole_update_jobs(1)[0])["snapshot"] is False
    assert job_page.status_code == 200 and "ph-a" in job_page.text and "aktualisiert" in job_page.text
    assert "msg=" in done.headers["location"]  # alles aktuell — nichts zu tun
    assert after.status_code == 200 and "aktualisiert" in after.text
    assert run_page.status_code == 200 and "Pi-hole-Update" in run_page.text


def test_attention_alerts_and_machine_tab(capsys, fleet):
    targets, _ = fleet
    pihole_update.refresh()
    expected = {f"pihole|{t['id']}|updates" for t in targets.values()}
    assert {p["id"] for p in pihole_update.problems()} == expected
    alerts = homeassistant.problems({"groups": []})
    assert {p["id"] for p in alerts} == expected and all(set(p) == {"id", "kind", "state", "name", "what", "reason",
                                                                       "path"} for p in alerts)
    entry = next(e for e in models.list_entries(type_="host") if e["name"] == "ph-b.lan")
    with TestClient(app) as client:
        _login(client, capsys)
        attention.reset()
        tiles = client.get("/attention").text
        tab = client.get(f"/entries/{entry['id']}/tab/updates")
        ok = client.post("/pihole/update", data={"target_id": targets["ph-b"]["id"], "next": "attention"},
                         follow_redirects=False)

    assert "Pi-hole aktualisieren" in tiles and "Update verfügbar" in tiles
    assert tab.status_code == 200 and "ph-b" in tab.text and "Core v6.0.4 → v6.0.5" in tab.text
    assert ok.status_code == 303


def test_failed_rollout_shows_in_attention_once(fleet, monkeypatch):
    targets, fakes = fleet
    _fake_ansible(monkeypatch, fakes, targets, fail_on=("ph-b.lan",))
    pihole_update.refresh()
    pihole_update.start_rollout(trigger="test")
    from app.main import _overview_data
    items = attention.collect(_overview_data()[0])
    runs = [i for i in items if i["group"] == "runs"]
    assert [i["title"] for i in runs] == ["Pi-hole-Update"]
    assert "ph-b" in runs[0]["reason"] and runs[0]["action"]["fields"]["target_id"] == "outdated"
