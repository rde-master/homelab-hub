"""Snapshots: Stand lesen, Rhythmus bewerten, Zeitpläne mit Aufbewahrung, Meldungen und Seite."""
import json
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import attention, homeassistant, models, settings, snapshots
from app.main import app
from app.sources.proxmox import ProxmoxAdapter
from tests.test_dockhand_routes import _login
from tests.test_proxmox_actions import FakeProxmox

NOW = 1_800_000_000.0
H = 3600


@pytest.fixture
def pve(monkeypatch):
    fake = FakeProxmox()
    fake.source_id = models.create_source(kind="proxmox", label="keller", url="https://pve.invalid:8006",
                                          username="hub@pve!hub", secret=settings.encrypt_secret("geheim"),
                                          verify_tls=0, enabled=1)
    monkeypatch.setattr(snapshots, "build_source_adapter", lambda row: ProxmoxAdapter(
        row, client=httpx.Client(base_url="https://pve.invalid:8006", transport=httpx.MockTransport(fake.handle))))
    monkeypatch.setattr(snapshots, "TASK_WAIT_SECONDS", 0)
    return fake


def _schedule(**fields):
    base = {"name": "Täglich", "enabled": 1, "source_id": None, "selection": "all", "vmids": [], "exclude": [],
            "running_only": 1, "interval_hours": 24, "keep": 2}
    return models.get_snapshot_schedule(models.create_snapshot_schedule(**{**base, **fields}))


def _guest(times, status="running", vmid=105):
    return {"vmid": vmid, "name": "web", "status": status, "error": None,
            "snapshots": [{"name": f"s{i}", "time": int(t)} for i, t in enumerate(sorted(times, reverse=True))]}


def test_rhythm_is_detected_from_the_gaps():
    assert snapshots.rhythm([NOW, NOW - H, NOW - 2 * H, NOW - 3 * H]) == 1
    assert snapshots.rhythm([NOW, NOW - 24 * H, NOW - 49 * H, NOW - 72 * H]) == 24
    assert snapshots.rhythm([NOW, NOW - H, NOW - 2 * H]) is None                        # zu wenige
    assert snapshots.rhythm([NOW, NOW - 3 * H, NOW - 9 * H, NOW - 10 * H]) is None      # ungleichmäßig (von Hand)
    # vier Viertelstunden-Snapshots und ein alter Einzel-Snapshot dahinter: Rhythmus 15 Minuten
    quarter = [NOW - i * 0.25 * H for i in range(4)] + [NOW - 2 * 365 * 24 * H]
    assert snapshots.rhythm(quarter) == 0.25
    assert snapshots.rhythm([NOW - i * 900 * H for i in range(5)]) is None               # seltener als alle zwei Wochen
    assert snapshots.interval_text(1) == "stündlich" and snapshots.interval_text(0.25) == "alle 15 Minuten"
    assert snapshots.interval_text(5.92389) == "alle 6 Stunden" and snapshots.interval_text(24.3) == "täglich"
    assert snapshots.interval_text(72) == "alle 3 Tage" and snapshots.interval_text(168) == "wöchentlich"


def test_evaluation_without_schedule():
    settings.set("snapshot_grace_hours", "1")
    regular = [NOW - 0.2 * H - i * H for i in range(5)]
    assert snapshots.evaluate(_guest(regular), 1, [], NOW)["state"] == "ok"
    stopped_rhythm = [t - 10 * H for t in regular]
    warn = snapshots.evaluate(_guest(stopped_rhythm), 1, [], NOW)
    assert warn["state"] == "warn" and "ausgeblieben" in warn["reason"] and "stündlich" in warn["reason"]
    assert snapshots.evaluate(_guest(stopped_rhythm, status="stopped"), 1, [], NOW)["state"] == "none"
    assert snapshots.evaluate(_guest([NOW - 5 * 24 * H]), 1, [], NOW)["reason"] == "keine regelmäßigen Snapshots"


def test_evaluation_with_schedule():
    schedule = _schedule(interval_hours=24)
    plan = [schedule]
    assert snapshots.evaluate(_guest([NOW - 3 * H]), 1, plan, NOW)["state"] == "ok"
    late = snapshots.evaluate(_guest([NOW - 30 * H]), 1, plan, NOW)
    assert late["state"] == "error" and "zu alt" in late["reason"]
    fresh = snapshots.evaluate(_guest([]), 1, plan, time.time())
    assert fresh["state"] == "none" and "ersten Lauf" in fresh["reason"]   # gerade angelegt: erst den Lauf abwarten

    ran = (datetime.fromtimestamp(NOW, timezone.utc) - timedelta(hours=1)).isoformat()
    models.update_snapshot_schedule(schedule["id"], last_run_at=ran, last_result={"ok": [], "failed": {"105": "storage full"}})
    failed = snapshots.evaluate(_guest([NOW - 3 * H]), 1, models.list_snapshot_schedules(), NOW)
    assert failed["state"] == "error" and "storage full" in failed["reason"]

    # nicht erfasst: andere Auswahl, ausgenommen, gestoppt bei „nur laufende“
    assert snapshots.covers(_schedule(selection="vmids", vmids=[200]), 1, {"vmid": 105, "status": "running"}) is False
    assert snapshots.covers(_schedule(exclude=[105]), 1, {"vmid": 105, "status": "running"}) is False
    assert snapshots.covers(_schedule(), 1, {"vmid": 105, "status": "stopped"}) is False
    assert snapshots.covers({**_schedule(running_only=0), "source_id": 1}, 1, {"vmid": 105, "status": "stopped"}) is True
    assert snapshots.covers({**_schedule(), "source_id": 2}, 1, {"vmid": 105, "status": "running"}) is False


def test_refresh_reads_guests_and_their_snapshots(pve):
    assert snapshots.refresh() == []
    data = models.get_snapshot_cache(pve.source_id)["data"]
    web = next(g for g in data["guests"] if g["vmid"] == 105)
    assert web["snapshots"] == [{"name": "alt", "time": 1700000000, "description": "vor dem Umbau", "ram": False}]
    view = snapshots.overview(NOW)
    assert view["has_data"] and {g["vmid"] for g in view["guests"]} == {105, 200} and view["overall"] == "none"


def test_schedule_creates_snapshots_and_prunes_only_its_own(pve):
    schedule = _schedule(keep=2)
    pve.snapshots[105] = [{"name": "fremd", "snaptime": 1}, {"name": "hubauto999-20260101-0000", "snaptime": 2}]
    names = []
    for i in range(4):
        pve.clock = int(NOW + i * 24 * H)
        result = snapshots.run_schedule(models.get_snapshot_schedule(schedule["id"]), now=NOW + i * 24 * H)
        assert result["ok"] == [105] and result["failed"] == {}          # 200 ist gestoppt: nicht erfasst
        names.append(snapshots.snapshot_name(schedule["id"], NOW + i * 24 * H))
    left = [s["name"] for s in pve.snapshots[105]]
    assert left == ["fremd", "hubauto999-20260101-0000"] + names[2:]      # die zwei neuesten eigenen, fremde unberührt
    assert all(re.fullmatch(rf"hubauto{schedule['id']}-\d{{8}}-\d{{4}}", n) for n in names)
    stored = models.get_snapshot_schedule(schedule["id"])
    assert stored["last_result"]["ok"] == [105] and stored["last_result"]["pruned"] == 1 and stored["last_run_at"]
    assert models.get_snapshot_cache(pve.source_id)                       # danach wurde der Stand neu gelesen

    assert snapshots.due(stored, NOW + 3 * 24 * H + 3600) is False
    assert snapshots.due(stored, datetime.fromisoformat(stored["last_run_at"]).timestamp() + 24 * H) is True
    assert snapshots.due({**stored, "enabled": 0}, NOW + 10 * 24 * H) is False


def test_failed_snapshot_is_recorded_and_reported(pve):
    schedule = _schedule()
    pve.deny = True
    result = snapshots.run_schedule(schedule)
    assert result["ok"] == [] and "fehlt das Recht" in result["failed"]["105"]
    pve.deny = False
    snapshots.refresh()
    problems = snapshots.problems()
    assert [(p["kind"], p["state"], p["name"]) for p in problems] == [("snapshot", "error", "web")]
    assert "fehlgeschlagen" in problems[0]["reason"]

    items = [i for i in attention.collect({"groups": []}) if i["group"] == "snapshots"]
    assert [i["title"] for i in items] == ["web"]
    assert "snapshot" in homeassistant.KINDS and any(p["kind"] == "snapshot" for p in homeassistant.problems({"groups": []}))

    # Meldung und Entwarnung laufen über die gemeinsame Erkennung
    mem = {"primed": True, "problems": {}}
    events, mem["problems"] = homeassistant.detect(mem, {"groups": []})
    assert [(e["type"], e["kind"]) for e in events] == [("problem", "snapshot")]
    assert events[0]["title"] == "Homelab Hub: Snapshot-Problem: web"
    snapshots.run_schedule(models.get_snapshot_schedule(schedule["id"]))
    events, _ = homeassistant.detect(mem, {"groups": []})
    assert [(e["type"], e["title"]) for e in events] == [("recovered", "Homelab Hub: Snapshots wieder in Ordnung: web")]


def test_due_schedules_run_in_the_background(pve):
    _schedule(name="a")
    _schedule(name="b", enabled=0)
    assert snapshots.run_due() == 1
    assert snapshots.run_due() == 0                                       # gerade gelaufen


def test_page_schedule_form_and_settings(pve, monkeypatch, capsys):
    started = []
    monkeypatch.setattr("app.scheduler.run_snapshot_schedule_now", lambda sid, actor=None: started.append(sid))
    with TestClient(app) as client:
        _login(client, capsys)
        empty = client.get("/snapshots")
        snapshots.refresh()
        page = client.get("/snapshots?neu=1")
        bad = client.post("/snapshots/schedules", data={"name": "", "interval_hours": "24", "keep": "7"}, follow_redirects=False)
        none_chosen = client.post("/snapshots/schedules", data={"name": "x", "interval_hours": "24", "keep": "7",
                                                                "selection": "vmids"}, follow_redirects=False)
        created = client.post("/snapshots/schedules", data={"name": "Web stündlich", "interval_hours": "1", "keep": "24",
                                                            "selection": "vmids", "vmid": ["105"], "enabled": "on",
                                                            "running_only": "on"}, follow_redirects=False)
        schedule = models.list_snapshot_schedules()[0]
        edit = client.get(f"/snapshots?edit={schedule['id']}")
        changed = client.post("/snapshots/schedules", data={"id": str(schedule["id"]), "name": "Web", "interval_hours": "6",
                                                            "keep": "0", "selection": "all", "exclude": ["200"]},
                              follow_redirects=False)
        ran = client.post(f"/snapshots/schedules/{schedule['id']}/run", follow_redirects=False)
        listing = client.get("/snapshots")
        stored = models.get_snapshot_schedule(schedule["id"])
        saved = client.post("/snapshots/settings", data={"snapshot_refresh_minutes": "2", "snapshot_grace_hours": "3"},
                            follow_redirects=False)
        deleted = client.post(f"/snapshots/schedules/{schedule['id']}/delete", follow_redirects=False)
        nav = client.get("/list").text

    assert empty.status_code == 200 and "Noch kein Stand" in empty.text
    assert "Neuer Zeitplan" in page.text and 'name="vmid" value="105"' in page.text and "pveum acl modify /vms" in page.text
    assert "error=" in bad.headers["location"] and "error=" in none_chosen.headers["location"]
    assert "msg=" in created.headers["location"] and schedule["vmids"] == [105] and schedule["interval_hours"] == 1
    assert "Zeitplan bearbeiten" in edit.text and 'value="105" checked' in edit.text
    assert (stored["name"], stored["interval_hours"], stored["keep"], stored["selection"], stored["exclude"], stored["enabled"]) == \
        ("Web", 6, 0, "all", [200], 0)
    assert started == [schedule["id"]] and "msg=" in ran.headers["location"]
    assert "Zeitpläne des Hubs" in listing.text and "alle 6 Stunden" in listing.text and "pausiert" in listing.text
    assert settings.get("snapshot_refresh_minutes") == "5" and settings.get("snapshot_grace_hours") == "3"
    assert "msg=" in deleted.headers["location"] and models.list_snapshot_schedules() == []
    assert 'href="/snapshots"' in nav
