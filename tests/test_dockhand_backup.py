"""Dockhand-Backups aus dem Hub (app/dockhand_backup.py, Backup-Teil von app/dockhand.py).
Dockhand wird mit respx nachgebildet — die drei Antwortformen lang laufender Aufrufe
(SSE-Stream, Job zum Abfragen, direkte JSON-Antwort) sind einzeln abgedeckt."""
import json
import re

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response

from app import backup_runs, dockhand_backup, models, settings
from app.dockhand import DockhandClient, _read_sse
from app.routes.dockhand_backup import _restore_body

BASE = "http://dockhand.invalid:3000"


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(DockhandClient, "poll_interval", 0)


def _connection():
    cid = models.create_dockhand_connection(label="dh", url=BASE, secret=settings.encrypt_secret("dh_tok"),
                                            verify_tls=0, enabled=1)
    return models.get_dockhand_connection(cid)


def _sse(*events):
    body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
    return Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


CONFIG = {"id": 7, "targetName": "nextcloud", "type": "stack", "environmentId": 1, "destinationId": 2,
          "allVolumes": True, "stopBeforeBackup": True, "schedule": "",
          "retention": {"keepLast": 3, "keepDaily": 7}}


def test_read_sse_collects_progress_and_result():
    lines = ["event: progress", 'data: {"message": "Snapshot läuft", "percent": 40}', "",
             ": kommentar", "data: freier Text", "",
             "event: result", 'data: {"status": "success", "snapshotId": "abc"}', ""]
    seen = []
    result = _read_sse(iter(lines), seen.append, None)
    assert seen == [{"message": "Snapshot läuft", "percent": 40}, "freier Text"]
    assert result == {"status": "success", "snapshotId": "abc"}


def test_read_sse_without_result_is_an_error():
    assert _read_sse(iter(["event: progress", "data: {}", ""]), None, None)["status"] == "error"


def test_progress_text_and_result_status():
    assert dockhand_backup.progress_text({"message": "Volumes sichern", "percent": 50}) == "Volumes sichern (50 %)"
    assert dockhand_backup.progress_text({"level": "error", "message": "kaputt"}).startswith("FEHLER")
    assert dockhand_backup.progress_text({"x": 1}) == '{"x": 1}'
    assert dockhand_backup.result_status({"status": "success"}) == ("success", None)
    assert dockhand_backup.result_status({"status": "warning", "message": "1 Volume übersprungen"}) == ("partial", "1 Volume übersprungen")
    assert dockhand_backup.result_status({"status": "skipped"})[0] == "skipped"
    assert dockhand_backup.result_status({"success": False, "error": "nope"}) == ("failed", "nope")


def test_config_and_snapshot_views_read_varied_fields():
    view = dockhand_backup.config_view(CONFIG)
    assert (view["id"], view["target"], view["type"], view["stop_before"]) == (7, "nextcloud", "stack", True)
    assert view["retention"]["keepLast"] == 3
    snap = dockhand_backup.snapshot_view({"short_id": "a1b2", "id": "a1b2c3d4e5", "time": "2026-12-10T03:00:00Z",
                                          "summary": {"total_bytes_processed": 2048}, "tags": ["dockhand:configid=7"]})
    assert snap["short"] == "a1b2" and snap["size"] == 2048 and snap["time"].startswith("2026-12-10T03:00")
    assert dockhand_backup.snapshot_view({"snapshotId": "x", "createdAt": 1765335600000})["time"].startswith("2025-12-10")


@respx.mock
def test_long_call_polls_a_job():
    respx.post(f"{BASE}/api/backup/configs/7/run").mock(return_value=Response(200, json={"jobId": "j1"}))
    respx.get(f"{BASE}/api/jobs/j1").mock(side_effect=[
        Response(200, json={"status": "running", "lines": ["Start"]}),
        Response(200, json={"status": "running", "lines": ["Start", "Volumes"]}),
        Response(200, json={"status": "done", "lines": ["Start", "Volumes", "fertig"], "result": {"status": "success"}}),
    ])
    client = DockhandClient(_connection())
    seen = []
    assert client.long_call("POST", "/api/backup/configs/7/run", on_progress=seen.append) == {"status": "success"}
    assert seen == ["Start", "Volumes", "fertig"]


@respx.mock
def test_long_call_returns_direct_json_and_unwraps_lists():
    respx.get(f"{BASE}/api/backup/snapshots").mock(return_value=Response(200, json={"snapshots": [{"id": "s1"}]}))
    client = DockhandClient(_connection())
    assert client.backup_snapshots(config_id=7) == [{"id": "s1"}]
    assert respx.calls.last.request.url.params["configId"] == "7"


@respx.mock
def test_backup_run_is_recorded_with_full_log():
    conn = _connection()
    respx.get(f"{BASE}/api/backup/configs/7").mock(return_value=Response(200, json=CONFIG))
    run_route = respx.post(f"{BASE}/api/backup/configs/7/run").mock(return_value=_sse(
        ("progress", {"message": "Stoppe Stack"}), ("progress", {"message": "restic backup", "percent": 0.5}),
        ("result", {"status": "success", "snapshotId": "abc123"})))

    run_id = dockhand_backup.start_backup(conn["id"], 7, "manual", "admin", background=False)

    run = models.get_backup_run(run_id)
    assert run["status"] == "success" and run["kind"] == "dockhand_backup" and run["label"] == "nextcloud"
    assert run["summary"]["result"]["snapshotId"] == "abc123"
    log = backup_runs.read_log(run_id)[0]
    assert "Stoppe Stack" in log and "restic backup (50 %)" in log and "Container wird vorher gestoppt" in log
    assert run_route.calls.last.request.headers["authorization"] == "Bearer dh_tok"
    schedule = models.find_dockhand_backup_schedule(conn["id"], 7)
    assert schedule["last_run_id"] == run_id and schedule["label"] == "nextcloud"


@respx.mock
def test_backup_warning_and_error_results():
    conn = _connection()
    respx.get(f"{BASE}/api/backup/configs/7").mock(return_value=Response(200, json=CONFIG))
    respx.post(f"{BASE}/api/backup/configs/7/run").mock(side_effect=[
        _sse(("result", {"status": "warning", "message": "Volume cache übersprungen"})),
        Response(409, json={"error": "backup already running"}),
    ])
    first = dockhand_backup.start_backup(conn["id"], 7, background=False)
    second = dockhand_backup.start_backup(conn["id"], 7, background=False)
    assert models.get_backup_run(first)["status"] == "partial"
    failed = models.get_backup_run(second)
    assert failed["status"] == "failed" and "already running" in failed["error"]


@respx.mock
def test_state_explains_disabled_backup_feature():
    conn = _connection()
    respx.get(f"{BASE}/api/environments").mock(return_value=Response(200, json=[{"id": 1, "name": "nas"}]))
    respx.get(f"{BASE}/api/backup/destinations").mock(return_value=Response(404, json={"error": "Not found"}))
    assert "FEAT_BACKUPS_ENABLED" in dockhand_backup.state(conn["id"])["error"]


@respx.mock
def test_save_schedule_clears_dockhands_own_cron():
    conn = _connection()
    respx.get(f"{BASE}/api/backup/configs/7").mock(return_value=Response(200, json={**CONFIG, "schedule": "0 3 * * *"}))
    put = respx.put(f"{BASE}/api/backup/configs/7").mock(return_value=Response(200, json=CONFIG))

    dockhand_backup.adopt_schedule(conn["id"], 7, "admin")

    assert json.loads(put.calls.last.request.content) == {"schedule": ""}
    schedule = models.find_dockhand_backup_schedule(conn["id"], 7)
    assert schedule["cron"] == "0 3 * * *" and schedule["enabled"] == 1


def test_scheduled_run_skips_without_cron(monkeypatch):
    conn = _connection()
    sid = models.upsert_dockhand_backup_schedule(conn["id"], 7, cron="", enabled=1, label="x")
    called = []
    monkeypatch.setattr(dockhand_backup, "start_backup", lambda *a, **k: called.append(a))
    dockhand_backup.run_scheduled(sid)
    assert not called


@respx.mock
def test_restore_and_delete_runs():
    conn = _connection()
    restore = respx.post(f"{BASE}/api/backup/restore").mock(return_value=_sse(
        ("progress", {"message": "Volume pgdata"}), ("result", {"status": "success"})))
    batch = respx.post(f"{BASE}/api/backup/snapshots/batch-delete").mock(
        return_value=Response(200, json={"success": True, "deleted": ["a"], "skipped": ["b"]}))

    rid = dockhand_backup.start_restore(conn["id"], {"destinationId": 2, "snapshotId": "abc", "mode": "new-location"},
                                        "Wiederherstellen", "admin", background=False)
    did = dockhand_backup.start_delete(conn["id"], 2, ["a", "b"], "2 löschen", "admin", background=False)

    assert models.get_backup_run(rid)["status"] == "success"
    assert json.loads(restore.calls.last.request.content)["snapshotId"] == "abc"
    assert models.get_backup_run(did)["status"] == "partial"
    assert json.loads(batch.calls.last.request.content) == {"destinationId": 2, "snapshotIds": ["a", "b"]}
    assert "übersprungen: b" in backup_runs.read_log(did)[0]


class _Form(dict):
    def getlist(self, key):
        value = self.get(key)
        return value if isinstance(value, list) else ([value] if value is not None else [])


def test_restore_body_from_form():
    body, problem = _restore_body(_Form(destination_id="2", snapshot_id="abc", mode="in-place", target_type="stack",
                                        target_name="nextcloud", volume_destinations="pgdata=volume:pg-clone\nup=/srv/up",
                                        post_restore="start", restore_secrets="on"))
    assert problem and "bestätigen" in problem
    assert body["volumeDestinations"] == [{"volume": "pgdata", "kind": "volume", "target": "pg-clone"},
                                          {"volume": "up", "kind": "path", "target": "/srv/up"}]
    assert body["postRestore"] == "start" and body["restoreSecrets"] is True and body["targetType"] == "stack"
    body, problem = _restore_body(_Form(destination_id="2", snapshot_id="abc", mode="in-place", confirm_overwrite="on"))
    assert problem is None and body["confirmOverwrite"] is True


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


@respx.mock
def test_pages_and_config_create(capsys):
    from app.main import app
    conn = _connection()
    respx.get(f"{BASE}/api/environments").mock(return_value=Response(200, json=[{"id": 1, "name": "nas"}]))
    respx.get(f"{BASE}/api/backup/destinations").mock(return_value=Response(200, json=[{"id": 2, "name": "NAS", "repository": "/mnt/r"}]))
    respx.get(f"{BASE}/api/backup/configs").mock(return_value=Response(200, json=[CONFIG]))
    respx.get(f"{BASE}/api/stacks").mock(return_value=Response(200, json=[{"name": "nextcloud"}]))
    respx.get(f"{BASE}/api/containers").mock(return_value=Response(200, json=[{"id": "c1", "name": "redis"}]))
    respx.get(f"{BASE}/api/backup/destinations/2").mock(return_value=Response(200, json={"id": 2, "name": "NAS"}))
    respx.get(f"{BASE}/api/backup/snapshots").mock(return_value=Response(200, json=[{"id": "abc123", "time": "2026-12-10T03:00:00Z"}]))
    create = respx.post(f"{BASE}/api/backup/configs").mock(return_value=Response(201, json={**CONFIG, "id": 9, "targetName": "redis"}))
    respx.get(f"{BASE}/api/backup/configs/9").mock(return_value=Response(200, json={**CONFIG, "id": 9}))
    respx.post(f"{BASE}/api/backup/restore/preview").mock(return_value=Response(200, json={"volumes": ["pgdata"]}))

    with TestClient(app) as client:
        _login(client, capsys)
        assert client.get("/backup/dockhand", follow_redirects=False).headers["location"] == f"/backup/dockhand/{conn['id']}"
        page = client.get(f"/backup/dockhand/{conn['id']}")
        assert page.status_code == 200 and "nextcloud" in page.text and "/mnt/r" in page.text
        form = client.get(f"/backup/dockhand/{conn['id']}/configs/new")
        assert form.status_code == 200 and 'value="redis"' in form.text

        saved = client.post(f"/backup/dockhand/{conn['id']}/configs", data={
            "type": "container", "environment_id": "1", "target": "redis", "destination_id": "2", "all_volumes": "on",
            "keepLast": "5", "cron": "30 2 * * *", "hub_enabled": "on", "enabled": "on"}, follow_redirects=False)
        assert saved.status_code == 303, saved.text
        sent = json.loads(create.calls.last.request.content)
        assert sent["schedule"] == "" and sent["targetName"] == "redis" and sent["retention"] == {"keepLast": 5}
        assert models.find_dockhand_backup_schedule(conn["id"], 9)["cron"] == "30 2 * * *"

        snaps = client.get(f"/backup/dockhand/{conn['id']}/snapshots?destination=2")
        assert snaps.status_code == 200 and "abc123" in snaps.text
        preview = client.post(f"/backup/dockhand/{conn['id']}/restore", data={
            "destination_id": "2", "snapshot_id": "abc123", "mode": "new-location", "action": "preview"})
        assert preview.status_code == 200 and "pgdata" in preview.text
        assert client.get(f"/backup/dockhand/{conn['id']}/restore?destination=2&snapshot=abc123").status_code == 200
        assert client.get("/backup/history?art=dockhand").status_code == 200
