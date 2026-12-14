"""Datei-Backup (app/file_backup.py) und die Lauf-Historie (app/backup_runs.py).

rclone selbst wird durch ein kleines Skript ersetzt (`fake_rclone`), das jeden Aufruf samt
der rclone-Umgebung mitschreibt und je Unterbefehl die vorgegebene Ausgabe liefert."""
import json
import re
import stat
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import attention, backup_runs, file_backup, homeassistant, models, settings

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
scenario = json.load(open(os.environ["FAKE_RCLONE_SCENARIO"]))
calls = os.environ["FAKE_RCLONE_CALLS"]
with open(calls, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": {{k: v for k, v in os.environ.items() if k.startswith("RCLONE_")}},
                        "stdin": sys.stdin.read() if sys.argv[1:2] == ["obscure"] else None}}) + "\n")
cmd = sys.argv[1]
if cmd == "obscure":
    print("OBSCURED")
    sys.exit(0)
step = scenario.get(cmd, {{}})
if isinstance(step, list):
    count = sum(1 for line in open(calls) if json.loads(line)["argv"][:1] == [cmd]) - 1
    step = step[min(count, len(step) - 1)]
for line in step.get("lines", []):
    sys.stderr.write(json.dumps(line) + "\n")
if "stdout" in step:
    sys.stdout.write(step["stdout"])
sys.exit(step.get("code", 0))
'''


@pytest.fixture
def fake_rclone(tmp_path, monkeypatch):
    script = tmp_path / "rclone"
    script.write_text(FAKE.format())
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    scenario = tmp_path / "scenario.json"
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("RCLONE_BIN", str(script))
    monkeypatch.setenv("FAKE_RCLONE_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_RCLONE_CALLS", str(calls))

    class Fake:
        def set(self, **steps):
            scenario.write_text(json.dumps(steps))

        def calls(self):
            if not calls.exists():
                return []
            return [json.loads(line) for line in calls.read_text().splitlines()]

    fake = Fake()
    fake.set()
    return fake


def _host(name="nas01.int.example", address="10.0.0.5"):
    eid = models.create_entry(type="host", name=name, enabled=1, explicit_dns=0, target_address=address,
                              target_port=None, scheme=None, options=None, note=None)
    return models.get_entry(eid)


def _credential(kind="password", secret="sshpass-123"):
    cid = models.create_ansible_credential(label="root", kind=kind, username="backup",
                                           secret=settings.encrypt_secret(secret), become_secret=None)
    return models.get_ansible_credential(cid)


def _smb_share(**overrides):
    fields = dict(label="NAS", kind="smb", host="nas.int.example", share="backup", username="hub",
                  secret=settings.encrypt_secret("smbpass-456"), domain="", port=None, local_path="", base_dir="homelab")
    fields.update(overrides)
    return models.get_backup_share(models.create_backup_share(**fields))


def _job(entry, credential, share, **overrides):
    fields = dict(name="Dateien nas01", enabled=1, entry_id=entry["id"], credential_id=credential["id"],
                  share_id=share["id"], ssh_port=22, paths=["/etc", "/opt/stacks"], excludes=["*.tmp"],
                  target_dir="nas01", cron="0 2 * * *", keep_days=30, use_sudo=0, skip_links=0, bwlimit="")
    fields.update(overrides)
    return models.get_file_backup_job(models.create_file_backup_job(**fields))


# --- Eingaben -------------------------------------------------------------------------

def test_clean_source_path():
    assert file_backup.clean_source_path("/etc/") == ("/etc", None)
    assert file_backup.clean_source_path("  /opt//stacks ") == ("/opt/stacks", None)
    assert file_backup.clean_source_path("etc")[1]
    assert file_backup.clean_source_path("/opt/../etc")[1]
    assert file_backup.clean_source_path("/")[1]
    assert file_backup.clean_source_path("") == (None, None)


def test_clean_dir_keeps_only_harmless_names():
    assert file_backup.clean_dir("nas01") == "nas01"
    assert file_backup.clean_dir("../x/ y z/") == "x/y-z"
    assert file_backup.clean_dir("a\\b") == "a/b"


def test_build_commands_smb_mirror_with_versions_dir():
    share = _smb_share()
    job = {"paths": ["/etc", "/opt/stacks"], "target_dir": "nas01", "excludes": ["*.tmp"], "bwlimit": "10M"}
    commands = file_backup.build_commands(job, share, "2026-12-11_020000")
    path, argv = commands[1]
    assert path == "/opt/stacks"
    assert argv[1:5] == ["sync", "hubsrc:/opt/stacks", "hubdst:backup/homelab/nas01/current/opt/stacks", "--backup-dir"]
    assert argv[5] == "hubdst:backup/homelab/nas01/versions/2026-12-11_020000/opt/stacks"
    assert "--use-json-log" in argv and "-v" in argv
    assert argv[argv.index("--exclude") + 1] == "*.tmp"
    assert argv[argv.index("--bwlimit") + 1] == "10M"
    assert "--dry-run" not in argv
    assert "--dry-run" in file_backup.build_commands(job, share, "x", dry_run=True)[0][1]


def test_build_commands_nfs_uses_local_path():
    share = {"kind": "nfs", "local_path": "/mnt/backup/", "base_dir": "", "share": "/volume1/backup", "host": "nas"}
    _, argv = file_backup.build_commands({"paths": ["/etc"], "target_dir": "h"}, share, "S")[0]
    assert argv[3] == "/mnt/backup/h/current/etc"
    assert argv[5] == "/mnt/backup/h/versions/S/etc"


def test_parse_record_counts_and_formats():
    counts = file_backup.new_counts()
    lines = [
        {"level": "info", "msg": "Copied (new)", "object": "hosts", "time": "2026-12-11T02:00:01Z"},
        {"level": "info", "msg": "Copied (replaced existing)", "object": "fstab"},
        {"level": "info", "msg": "Moved (server-side) to: versions/x/fstab", "object": "fstab"},
        {"level": "info", "msg": "Deleted", "object": "old.conf"},
        {"level": "error", "msg": "Failed to copy: permission denied", "object": "shadow"},
        {"level": "notice", "msg": "Skipped copy as --dry-run is set (size 12)", "object": "a"},
        {"level": "notice", "msg": "1 MiB / 2 MiB, 50%", "stats": {"bytes": 1048576, "checks": 7}},
    ]
    texts = [file_backup.parse_record(json.dumps(line), counts)[0] for line in lines]
    assert texts[0].strip() == "hosts: Copied (new)"
    assert texts[4].startswith("FEHLER") and "shadow" in texts[4]
    assert counts["copied"] == 2 and counts["versioned"] == 1 and counts["deleted"] == 1
    assert counts["errors"] == 1 and counts["planned"] == 1
    assert counts["bytes"] == 1048576 and counts["checks"] == 7
    assert file_backup.parse_record("kein json", counts) == ("kein json", None)


def test_parse_record_strips_object_prefix_of_newer_rclone():
    text, _ = file_backup.parse_record(json.dumps({"level": "info", "msg": "hosts: Copied (new)", "object": "hosts"}),
                                       file_backup.new_counts())
    assert text.strip() == "hosts: Copied (new)"


# --- Lauf ------------------------------------------------------------------------------

def test_run_mirrors_each_path_and_writes_full_log(fake_rclone):
    fake_rclone.set(sync={"lines": [{"level": "info", "msg": "Copied (new)", "object": "hosts"},
                                    {"level": "info", "msg": "Deleted", "object": "alt.conf"}]},
                    lsjson={"stdout": "[]"})
    job = _job(_host(), _credential(), _smb_share())

    run_id = file_backup.start_run(job["id"], "manual", "admin", background=False)

    run = models.get_backup_run(run_id)
    assert run["status"] == "success", backup_runs.read_log(run_id)[0]
    assert run["summary"]["copied"] == 2 and run["summary"]["deleted"] == 2
    assert models.get_file_backup_job(job["id"])["last_run_id"] == run_id
    log, _ = backup_runs.read_log(run_id)
    assert "hosts: Copied (new)" in log and "── /opt/stacks" in log and "Ergebnis: erfolgreich" in log

    syncs = [c for c in fake_rclone.calls() if c["argv"][0] == "sync"]
    assert [c["argv"][1] for c in syncs] == ["hubsrc:/etc", "hubsrc:/opt/stacks"]
    env = syncs[0]["env"]
    assert env["RCLONE_CONFIG_HUBSRC_TYPE"] == "sftp" and env["RCLONE_CONFIG_HUBSRC_HOST"] == "10.0.0.5"
    assert env["RCLONE_CONFIG_HUBSRC_PASS"] == "OBSCURED" and env["RCLONE_CONFIG_HUBDST_PASS"] == "OBSCURED"
    assert env["RCLONE_CONFIG_HUBDST_TYPE"] == "smb" and env["RCLONE_CONFIG_HUBDST_USER"] == "hub"
    # Passwörter nur über stdin an „rclone obscure“ — nie in der Kommandozeile
    obscured = [c["stdin"] for c in fake_rclone.calls() if c["argv"][0] == "obscure"]
    assert sorted(obscured) == ["smbpass-456", "sshpass-123"]
    assert all("sshpass-123" not in " ".join(c["argv"]) for c in fake_rclone.calls())


def test_ssh_key_goes_to_a_temporary_key_file(fake_rclone):
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + "A" * 70 + "\n-----END OPENSSH PRIVATE KEY-----"
    job = _job(_host(), _credential(kind="ssh_key", secret=key), _smb_share(), use_sudo=1)

    run_id = file_backup.start_run(job["id"], "manual", background=False)

    env = [c for c in fake_rclone.calls() if c["argv"][0] == "sync"][0]["env"]
    assert env["RCLONE_CONFIG_HUBSRC_KEY_FILE"].endswith("id_key")
    assert "RCLONE_CONFIG_HUBSRC_PASS" not in env
    assert env["RCLONE_CONFIG_HUBSRC_SERVER_COMMAND"].startswith("sudo -n sh -c")
    assert models.get_backup_run(run_id)["status"] == "success"


def test_failed_rclone_marks_run_failed_or_partial(fake_rclone):
    fake_rclone.set(sync=[{"lines": [{"level": "error", "msg": "couldn't connect SSH: auth failed"}], "code": 7},
                          {"lines": [{"level": "info", "msg": "Copied (new)", "object": "a"},
                                     {"level": "error", "msg": "Failed to copy", "object": "b"}], "code": 1}])
    job = _job(_host(), _credential(), _smb_share())

    run_id = file_backup.start_run(job["id"], "schedule", background=False)

    run = models.get_backup_run(run_id)
    assert run["status"] == "failed"     # schlechtester Teilschritt
    assert run["summary"]["errors"] == 2
    assert "Code 7" in backup_runs.read_log(run_id)[0]


def test_dry_run_skips_pruning_and_keeps_last_run(fake_rclone):
    fake_rclone.set(sync={"lines": [{"level": "notice", "msg": "Skipped copy as --dry-run is set", "object": "a"}]})
    job = _job(_host(), _credential(), _smb_share())

    run_id = file_backup.start_run(job["id"], "manual", dry_run=True, background=False)

    assert models.get_backup_run(run_id)["summary"]["planned"] == 2
    assert not [c for c in fake_rclone.calls() if c["argv"][0] in ("lsjson", "purge")]
    assert models.get_file_backup_job(job["id"])["last_run_id"] is None


def test_prune_removes_only_old_version_dirs(fake_rclone, tmp_path):
    now = datetime(2026, 12, 11, 3, 0)
    old = (now - timedelta(days=40)).strftime(file_backup.STAMP_FORMAT)
    young = (now - timedelta(days=3)).strftime(file_backup.STAMP_FORMAT)
    fake_rclone.set(lsjson={"stdout": json.dumps([{"Name": old}, {"Name": young}, {"Name": "fremd"}])})
    run_id = backup_runs.create("file", "x", "manual")
    log = backup_runs.RunLog(run_id)
    counts = file_backup.new_counts()

    status = file_backup.prune_versions("hubdst:backup/h", 30, file_backup.base_env(tmp_path), log, run_id, counts, now)

    purged = [c["argv"][1] for c in fake_rclone.calls() if c["argv"][0] == "purge"]
    assert status == "success" and purged == [f"hubdst:backup/h/versions/{old}"] and counts["pruned"] == 1


def test_missing_nfs_mount_fails_with_clear_message(fake_rclone):
    share = models.get_backup_share(models.create_backup_share(
        label="NFS", kind="nfs", host="nas", share="/v", username="", secret=None, domain="", port=None,
        local_path="/does/not/exist", base_dir=""))
    job = _job(_host(), _credential(), share)

    run_id = file_backup.start_run(job["id"], "manual", background=False)

    run = models.get_backup_run(run_id)
    assert run["status"] == "failed" and "nicht eingehängt" in run["error"]


def test_second_start_while_running_is_refused(fake_rclone):
    job = _job(_host(), _credential(), _smb_share())
    backup_runs.create("file", job["name"], "manual", job_id=job["id"])
    assert file_backup.start_run(job["id"], "manual") is None


def test_secrets_are_redacted_in_log():
    run_id = backup_runs.create("file", "x", "manual")
    log = backup_runs.RunLog(run_id, ["geheim-123"])
    log.line("Fehler mit geheim-123 drin")
    log.close()
    assert "geheim-123" not in backup_runs.read_log(run_id)[0]


def test_read_log_keeps_split_utf8_for_next_read():
    run_id = backup_runs.create("file", "x", "manual")
    backup_runs.log_path(run_id).write_bytes("ä".encode())
    text, end = backup_runs.read_log(run_id, 0, 1)
    assert text == "" and end == 0
    assert backup_runs.read_log(run_id, 0) == ("ä", 2)


def test_cancel_queued_run():
    run_id = backup_runs.create("file", "x", "manual", job_id=1)
    assert backup_runs.cancel(run_id)
    assert models.get_backup_run(run_id)["status"] == "cancelled"


def test_orphaned_runs_fail_after_restart():
    run_id = backup_runs.create("file", "x", "manual", job_id=1)
    backup_runs.start(run_id)
    assert backup_runs.fail_orphaned() == 1
    assert models.get_backup_run(run_id)["status"] == "failed"
    assert "neu gestartet" in backup_runs.read_log(run_id)[0]


def test_cleanup_keeps_last_run_per_job():
    old_a = backup_runs.create("file", "a", "manual", job_id=1)
    last_a = backup_runs.create("file", "a", "manual", job_id=1)
    for rid in (old_a, last_a):
        backup_runs.finish(rid, "success")
    with models.connect() as conn:
        conn.execute("UPDATE backup_runs SET created_at = '2000-01-01T00:00:00+00:00'")
    assert backup_runs.cleanup() == 1
    assert models.get_backup_run(old_a) is None and models.get_backup_run(last_a)
    assert not backup_runs.log_path(old_a).exists()


# --- Meldungen ----------------------------------------------------------------------

def test_failed_run_shows_in_attention_and_notifications():
    mem: dict = {}
    homeassistant._run_events(mem)[1]   # erster Durchgang merkt sich nur den Stand
    mem.update(homeassistant._run_events(mem)[1])
    run_id = backup_runs.create("file", "Dateien nas01", "schedule", job_id=3)
    backup_runs.finish(run_id, "failed", error="auth failed")

    events, _ = homeassistant._run_events(mem)

    assert [e["kind"] for e in events] == ["backup_run"]
    assert "auth failed" in events[0]["reason"] and events[0]["path"] == f"/backup/runs/{run_id}"
    attention.reset()
    found = [i for i in attention.collect({"groups": []}) if i["href"] == f"/backup/runs/{run_id}"]
    assert found and found[0]["group"] == "backup"


def test_backup_run_kind_is_default_for_all_ways():
    for key in ("ha_notify_kinds", "email_kinds", "pushover_kinds"):
        assert "backup_run" in settings.get(key).split(",")


# --- Oberfläche -------------------------------------------------------------------------

def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_pages_and_job_form_flow(fake_rclone, capsys):
    from app.main import app
    entry, credential, share = _host(), _credential(), _smb_share()
    with TestClient(app) as client:
        _login(client, capsys)
        assert client.get("/backup/files").status_code == 200
        assert "Job für diese Maschine" in client.get(f"/entries/{entry['id']}/tab/backup").text
        form = client.get(f"/backup/files/jobs/new?entry={entry['id']}")
        assert form.status_code == 200 and "Dateien nas01" in form.text

        bad = client.post("/backup/files/jobs", data={"name": "x", "entry_id": entry["id"], "credential_id": credential["id"],
                                                       "share_id": share["id"], "paths": "relativ", "cron": "0 2 * * *"})
        assert "absoluten Pfad" in bad.text
        saved = client.post("/backup/files/jobs", data={
            "name": "Konfig", "entry_id": entry["id"], "credential_id": credential["id"], "share_id": share["id"],
            "paths": "/etc\n/etc/\n/home", "excludes": "*.tmp", "cron": "0 2 * * *", "keep_days": "14", "enabled": "on"},
            follow_redirects=False)
        assert saved.status_code == 303
        job = models.list_file_backup_jobs()[0]
        assert job["paths"] == ["/etc", "/home"] and job["target_dir"] == "nas01" and job["keep_days"] == 14
        from app import scheduler
        assert scheduler.file_backup_next_run(job["id"]) is not None

        started = client.post(f"/backup/files/jobs/{job['id']}/run", data={}, follow_redirects=False)
        run_id = int(started.headers["location"].rsplit("/", 1)[1])
        assert backup_runs.wait_until(lambda: models.get_backup_run(run_id)["status"] in backup_runs.FINISHED, 20)
        page = client.get(f"/backup/runs/{run_id}")
        assert page.status_code == 200 and "Datei-Backup" in page.text
        out = client.get(f"/backup/runs/{run_id}/output?offset=0").json()
        assert out["finished"] and "Ergebnis" in out["text"]
        assert client.get(f"/backup/runs/{run_id}/log").status_code == 200
        history = client.get("/backup/history?art=file")
        assert history.status_code == 200 and "Konfig" in history.text
        assert client.get("/backup/history?status=failed").status_code == 200


def test_share_form_nfs_shows_compose_snippet(capsys):
    from app.main import app
    with TestClient(app) as client:
        _login(client, capsys)
        assert client.get("/backup/files/shares/new?kind=nfs").status_code == 200
        response = client.post("/backup/files/shares", data={"label": "NAS NFS", "kind": "nfs", "host": "nas",
                                                             "share": "/volume1/backup", "local_path": "/mnt/backup"})
        assert response.status_code == 200 and "type: nfs" in response.text and "addr=nas" in response.text
        missing = client.post("/backup/files/shares", data={"label": "SMB", "kind": "smb", "host": ""})
        assert "Server und Freigabename" in missing.text
