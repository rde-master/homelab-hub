"""Backup-Überwachung: Jobs, Speicher und Sicherungen aus Proxmox, Bewertung je Gast."""
import re
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import backup, models, settings
from app.main import app
from app.sources.proxmox import ProxmoxAdapter
from tests.conftest import make_entry

NOW = time.time()
H = 3600


def _pve():
    return {
        "/api2/json/nodes": [{"node": "pve1", "status": "online"}, {"node": "pve2", "status": "offline"}],
        "/api2/json/cluster/status": [{"type": "node", "name": "pve1", "ip": "10.0.0.2"}],
        "/api2/json/cluster/resources": [
            {"type": "qemu", "vmid": 100, "name": "web", "node": "pve1", "status": "running"},
            {"type": "lxc", "vmid": 101, "name": "db", "node": "pve1", "status": "running"},
            {"type": "lxc", "vmid": 102, "name": "alt", "node": "pve1", "status": "running"},
            {"type": "qemu", "vmid": 103, "name": "frei", "node": "pve1", "status": "stopped"},
            {"type": "qemu", "vmid": 9000, "name": "vorlage", "node": "pve1", "status": "stopped", "template": 1},
            {"type": "lxc", "vmid": 104, "name": "kaputt", "node": "pve1", "status": "running"},
        ],
        "/api2/json/cluster/backup": [
            {"id": "backup-daily", "schedule": "02:00", "storage": "pbs", "all": 1, "exclude": "103,9000",
             "mode": "snapshot", "enabled": 1, "prune-backups": "keep-daily=7,keep-weekly=4", "next-run": int(NOW + 5 * H)},
            {"id": "backup-off", "schedule": "sun 03:00", "storage": "pbs", "vmid": "103", "enabled": 0},
        ],
        "/api2/json/storage": [
            {"storage": "pbs", "type": "pbs", "content": "backup", "server": "10.0.0.9", "datastore": "store1"},
            {"storage": "local", "type": "dir", "content": "iso,vztmpl"},
        ],
        "/api2/json/nodes/pve1/storage/pbs/status": {"total": 1000, "used": 400, "avail": 600, "active": 1},
        "/api2/json/nodes/pve1/storage/pbs/content": [
            {"vmid": 100, "ctime": int(NOW - 3 * H), "size": 50, "verification": {"state": "ok"}},
            {"vmid": 100, "ctime": int(NOW - 27 * H), "size": 48},
            {"vmid": 101, "ctime": int(NOW - 4 * H), "size": 10, "verification": {"state": "failed"}},
            {"vmid": 102, "ctime": int(NOW - 80 * H), "size": 10},
            {"vmid": 103, "ctime": int(NOW - 400 * H), "size": 10},
            {"vmid": 104, "ctime": int(NOW - 26 * H), "size": 10},
            {"vmid": 555, "ctime": int(NOW - 900 * H), "size": 10},
        ],
        "/api2/json/nodes/pve1/tasks": [
            {"upid": "UPID:pve1:1", "starttime": int(NOW - 3.5 * H), "endtime": int(NOW - 3 * H), "status": "job errors",
             "id": "", "user": "root@pam"},
            {"upid": "UPID:pve1:0", "starttime": int(NOW - 27.5 * H), "endtime": int(NOW - 27 * H), "status": "OK", "id": ""},
        ],
        "/api2/json/nodes/pve1/tasks/UPID:pve1:1/log": [
            {"n": 1, "t": "INFO: Finished Backup of VM 100 (00:01:00)"},
            {"n": 2, "t": "ERROR: Backup of VM 104 failed - unable to open file"},
        ],
        "/api2/json/cluster/backup-info/not-backed-up": [{"vmid": 103}],
    }


_LIVE: dict = {}


@pytest.fixture
def pve(monkeypatch):
    data = _LIVE
    data.clear()
    data.update(_pve())

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path in data:
            return httpx.Response(200, json={"data": data[request.url.path]})
        return httpx.Response(500, json={"data": None})

    monkeypatch.setattr("app.backup.build_source_adapter", lambda row: ProxmoxAdapter(
        row, client=httpx.Client(base_url=row["url"], transport=httpx.MockTransport(handle))))
    sid = models.create_source(kind="proxmox", label="pve", url="https://pve.invalid:8006", username="root@pam!x",
                               secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
    return sid


def test_interval_from_proxmox_schedules():
    cases = {"daily": 24, "02:00": 24, "21:30": 24, "sat 02:00": 168, "mon..fri 21:00": 72, "mon,wed,fri 01:00": 72,
             "*/6:00": 6, "0/4:00": 4, "02,14:00": 12, "hourly": 1, "weekly": 168, "*-*-01 03:00": 744,
             "sun..sat 02:00": 24, "": None, "kauderwelsch": None}
    for schedule, expected in cases.items():
        assert backup.interval_hours(schedule) == expected, schedule


def test_collect_and_evaluate(pve):
    assert backup.refresh() == []
    data = backup.overview(now=NOW)
    by_id = {g["vmid"]: g for g in data["guests"]}
    assert by_id[100]["state"] == "ok" and by_id[100]["backup_count"] == 2
    assert by_id[101]["state"] == "warn" and "Verifizierung" in by_id[101]["reason"]
    assert by_id[102]["state"] == "error" and "zu alt" in by_id[102]["reason"]   # 80 Std > 24 + 6
    assert by_id[103]["state"] == "warn" and "Job deaktiviert" in by_id[103]["reason"]
    assert by_id[104]["state"] == "error" and "unable to open file" in by_id[104]["reason"]
    assert by_id[9000]["state"] == "none" and by_id[9000]["template"]
    assert by_id[555]["orphan"]

    assert data["overall"] == "error"
    assert data["counts"] == {"error": 2, "warn": 2, "ok": 1, "none": 0}
    assert data["kpi"]["guests"] == 5 and data["kpi"]["uncovered"] == 1
    pbs = data["storages"][0]
    assert pbs["type"] == "pbs" and pbs["count"] == 7 and pbs["used"] == 400
    daily = next(j for j in data["jobs"] if j["id"] == "backup-daily")
    assert sorted(daily["guests"]) == [100, 101, 102, 104] and daily["state"] == "error"
    assert data["tasks"][0]["failed"] == [104]
    assert sum(d["count"] for d in by_id[100]["days"]) == 2

    # Karenz hochsetzen: 80 Std alte Sicherung ist dann in Ordnung.
    settings.set("backup_grace_hours", "60")
    assert {g["vmid"]: g for g in backup.overview(now=NOW)["guests"]}[102]["state"] == "ok"


def test_entry_mapping_and_tab_indicator(pve):
    web = make_entry(type="host", name="web.int.example.invalid", target_address="10.0.0.20", target_port=None, scheme=None)
    node = make_entry(type="host", name="pve1.int.example.invalid", target_address="10.0.0.2", target_port=None, scheme=None)
    other = make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.0.50", target_port=None, scheme=None)
    assert backup.entry_link(web)["title"] == "noch kein Backup-Stand abgerufen"
    backup.refresh()

    info = backup.for_entry(web)
    assert info["kind"] == "guest" and info["guest"]["vmid"] == 100
    assert backup.entry_link(web)["state"] == "ok"
    node_info = backup.for_entry(node)
    assert node_info["kind"] == "node" and node_info["counts"]["error"] == 2
    assert backup.entry_link(node)["state"] == "error"
    assert backup.for_entry(other) is None and backup.entry_link(other)["state"] == "none"


def test_failed_refresh_keeps_previous_state(pve, monkeypatch):
    backup.refresh()
    first = models.get_backup_snapshot(pve)
    monkeypatch.setattr("app.backup.collect", lambda source: (_ for _ in ()).throw(RuntimeError("weg")))
    assert backup.refresh() == ["pve: weg"]
    snap = models.get_backup_snapshot(pve)
    assert snap["status"] == "failed" and snap["data"] and snap["collected_at"] == first["collected_at"]


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_routes_dashboard_tab_and_settings(pve, capsys):
    web = make_entry(type="host", name="web.int.example.invalid", target_address="10.0.0.20", target_port=None, scheme=None)
    with TestClient(app) as client:
        _login(client, capsys)
        assert "Noch kein Stand" in client.get("/backup").text
        resp = client.post("/backup/refresh", data={"next": f"/entries/{web['id']}#backup"}, follow_redirects=False)
        assert resp.headers["location"].startswith(f"/entries/{web['id']}?msg=") and resp.headers["location"].endswith("#backup")

        page = client.get("/backup").text
        assert "Backups fehlen" in page and "store1" in page and "backup-daily" in page and "Handlungsbedarf" in page
        assert 'href="/backup"' in page  # Menüpunkt

        tab = client.get(f"/entries/{web['id']}/tab/backup").text
        assert "Aktuell gesichert" in tab and "backup-daily" in tab and "keep-daily=7" in tab
        edit = client.get(f"/entries/{web['id']}").text
        assert 'data-tab="backup"' in edit and 'data-state="ok"' in edit

        # Proxmox-Host selbst: Kennzahlen über die Gäste auf diesem Host
        node = make_entry(type="host", name="pve1.int.example.invalid", target_address="10.0.0.2", target_port=None, scheme=None)
        tab = client.get(f"/entries/{node['id']}/tab/backup").text
        assert tab.count('class="kpi"') == 5 and "Proxmox-Host" in tab and 'class="kpi" data-tone="error"' in tab
        assert client.get("/backup").text.count('class="kpi"') == 8

        client.post("/backup/settings", data={"backup_refresh_minutes": "2", "backup_grace_hours": "12"})
        assert settings.get("backup_refresh_minutes") == "5" and settings.get("backup_grace_hours") == "12"
        assert client.post("/backup/refresh", data={"next": "https://evil.invalid"},
                           follow_redirects=False).headers["location"].startswith("/backup?")


def test_hint_when_token_cannot_see_backups(pve, capsys):
    """PVEAuditor sieht Jobs und Speicher, aber Proxmox filtert die Sicherungen still heraus."""
    content = _LIVE.pop("/api2/json/nodes/pve1/storage/pbs/content")
    _LIVE["/api2/json/nodes/pve1/storage/pbs/content"] = []
    backup.refresh()
    data = backup.overview(now=NOW)
    assert data["storages"][0]["hidden"] and data["kpi"]["backups"] == 0
    hint = data["hints"][0]   # eigener Hinweis mit den Befehlen zum Kopieren, Token-ID der Quelle eingesetzt
    assert hint["kinds"] == ["hidden"] and "VM.Backup" in hint["texts"][0] and hint["title"].startswith("pve: ")
    assert [c["command"] for c in hint["commands"]] == [
        'pveum role add HubBackupRead --privs "Datastore.Audit Datastore.AllocateSpace VM.Audit VM.Backup"',
        "pveum acl modify / --tokens 'root@pam!x' --users 'root@pam' --roles PVEAuditor,HubBackupRead",
        "pveum user token permissions 'root@pam' 'x' --path /"]
    assert not any("pveum" in e for e in data["errors"])
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/backup").text
        assert "keine Rechte?" in page and "dem API-Token fehlen Rechte" in page
        # jeder Befehl mit Kopier-Knopf — im Hinweis und im festen Abschnitt „Rechte für das API-Token“
        assert page.count("data-copy=\"pveum acl modify / --tokens &#39;root@pam!x&#39; --users &#39;root@pam&#39; "
                          "--roles PVEAuditor,HubBackupRead\"") == 2
        assert 'id="rechte"' in page
        # auch im Formular der Quelle, mit ihrer Token-ID
        form = client.get(f"/sources/{pve}").text
        assert "Befehle für die Rechte" in form and "pveum user token permissions &#39;root@pam&#39; &#39;x&#39; --path /" in form
        assert "user@realm!tokenname" in client.get("/sources/proxmox/new").text

    _LIVE["/api2/json/nodes/pve1/storage/pbs/content"] = content
    backup.refresh()
    data = backup.overview(now=NOW)
    assert not data["storages"][0]["hidden"] and data["hints"] == []
    assert [g["commands"][1]["command"] for g in data["grants"]] == [hint["commands"][1]["command"]]   # bleibt als Abschnitt


def test_hint_when_jobs_are_forbidden(pve):
    """403 auf /cluster/backup: dem Token fehlt Sys.Audit — Hinweis mit der Zeile, die es behebt."""
    del _LIVE["/api2/json/cluster/backup"]
    del _LIVE["/api2/json/cluster/backup-info/not-backed-up"]
    original = backup.build_source_adapter

    def forbidden(row):
        adapter = original(row)
        real = adapter.api

        def api(path):
            if path.startswith("/cluster/backup"):
                raise backup.SourceError(f"Proxmox {row['label']}: /api2/json{path} -> 403")
            return real(path)
        adapter.api = api
        return adapter

    backup.build_source_adapter = forbidden
    try:
        backup.refresh()
    finally:
        backup.build_source_adapter = original
    data = backup.overview(now=NOW)
    assert "Proxmox pve: /api2/json/cluster/backup -> 403" in data["errors"]   # Quelle nur einmal genannt
    assert [h["kinds"] for h in data["hints"]] == [["forbidden"]]   # ein Hinweis je Quelle
    assert "Sys.Audit" in data["hints"][0]["texts"][0] and "PVEAuditor,HubBackupRead" in data["hints"][0]["commands"][1]["command"]
