import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import ansible, models, scheduler, settings
from app.main import app
from tests.conftest import make_entry


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


@pytest.fixture
def gitlab(tmp_path):
    """Lokales Git-Projekt, erreichbar als file://<tmp>/gitlab/infra/ansible.git"""
    repo = tmp_path / "gitlab" / "infra" / "ansible.git"
    repo.mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True,
                                    env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    git("init", "-q", "-b", "main")
    (repo / "site.yml").write_text("- hosts: all\n  tasks:\n    - ping:\n")
    (repo / "sub").mkdir()
    (repo / "sub" / "docker.yaml").write_text("- hosts: docker\n  tasks: []\n")
    (repo / "roles" / "x" / "tasks").mkdir(parents=True)
    (repo / "roles" / "x" / "tasks" / "main.yml").write_text("- name: x\n  ping:\n")
    (repo / "vars.yml").write_text("foo: bar\n")
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    return f"file://{tmp_path / 'gitlab'}"


@pytest.fixture
def fake_ansible(tmp_path, monkeypatch):
    script = tmp_path / "fake-ansible-playbook"
    script.write_text(
        '#!/bin/sh\n'
        'inv=""; vars=""\n'
        'while [ $# -gt 0 ]; do case "$1" in -i) inv="$2"; shift;; --extra-vars) vars="${2#@}"; shift;; esac; shift; done\n'
        'echo "INVENTORY:"; cat "$inv"\n'
        'echo "VARS: $(cat "$vars")"\n'
        'echo "VARSFILE=$vars"; ls -l "$vars" | cut -c1-10\n'
        '[ -n "$FAKE_FAIL" ] && exit 2\nexit 0\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ANSIBLE_PLAYBOOK_BIN", str(script))
    return script


def _repo(gitlab, **kw):
    return models.get_ansible_repo(models.create_ansible_repo(
        label="gl", url=gitlab, project="infra/ansible", branch="main", verify_tls=1, enabled=1, **kw))


def _credential(password="geheim-pw", become=None):
    return models.get_ansible_credential(models.create_ansible_credential(
        label="root", username="root", secret=settings.encrypt_secret(password),
        become_secret=settings.encrypt_secret(become) if become else None))


def test_inventory_has_groups_and_only_given_hosts():
    text = ansible.build_inventory([
        {"name": "a.int", "address": "10.0.0.1", "docker": True, "proxmox_node": "pve-1"},
        {"name": "b.int", "address": "10.0.0.2", "docker": False, "proxmox_node": None},
    ])
    assert "a.int ansible_host=10.0.0.1" in text
    assert "[homelab_hub]\na.int\nb.int" in text
    assert "[domainhub:children]\nhomelab_hub" in text
    assert "[docker]\na.int" in text
    assert "[proxmox_pve_1]\na.int" in text


def test_inventory_is_accepted_by_ansible(tmp_path):
    """Gegen Ansibles eigenen Parser: ein ungültiger Gruppenname (z.B. mit
    Leerzeichen) lässt Ansible das ganze Inventar verwerfen."""
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    binary = shutil.which("ansible-inventory") or str(Path(sys.executable).parent / "ansible-inventory")
    if not Path(binary).exists():
        pytest.skip("ansible-inventory nicht installiert")
    inventory = tmp_path / "inventory.ini"
    inventory.write_text(ansible.build_inventory([
        {"name": "a.int", "address": "10.0.0.1", "docker": True, "proxmox_node": "pve 1"},
        {"name": "b.int", "address": "10.0.0.2", "docker": False, "proxmox_node": None},
    ]))
    done = subprocess.run([binary, "-i", str(inventory), "--list"], capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "ANSIBLE_INVENTORY_UNPARSED_FAILED": "True", "HOME": str(tmp_path)})
    assert done.returncode == 0, done.stderr
    data = json.loads(done.stdout)
    assert data["homelab_hub"]["hosts"] == ["a.int", "b.int"]
    assert "homelab_hub" in data["domainhub"]["children"]
    assert data["proxmox_pve_1"]["hosts"] == ["a.int"]


def test_entry_host_falls_back_to_name_when_no_address():
    entry = make_entry(type="host", name="vps.example.com", target_address="", options=json.dumps({"docker_connection_id": 1}))
    host = ansible.entry_host(entry)
    assert host["address"] == "vps.example.com" and host["docker"] is True


def test_validate_cron():
    assert ansible.validate_cron("0 3 * * *") is None
    assert ansible.validate_cron("nonsense") is not None
    assert ansible.validate_cron("61 3 * * *") is not None


def test_sync_and_list_playbooks(gitlab):
    repo = _repo(gitlab)
    commit = ansible.sync_repo(repo)
    assert re.fullmatch(r"[0-9a-f]{12}", commit)
    assert ansible.list_playbooks(ansible.repo_dir(repo["id"])) == ["site.yml", "sub/docker.yaml"]
    assert ansible.current_commit(repo["id"]) == commit


def test_resolve_playbook_rejects_escape(gitlab):
    repo = _repo(gitlab)
    ansible.sync_repo(repo)
    root = ansible.repo_dir(repo["id"])
    with pytest.raises(ansible.AnsibleError):
        ansible.resolve_playbook(root, "../../etc/passwd")
    with pytest.raises(ansible.AnsibleError):
        ansible.resolve_playbook(root, "missing.yml")


def test_sync_failure_never_leaks_token():
    repo = models.get_ansible_repo(models.create_ansible_repo(
        label="x", url="file:///does-not-exist", project="p", branch="main", verify_tls=1, enabled=1,
        secret=settings.encrypt_secret("glpat-TOPSECRET")))
    with pytest.raises(ansible.AnsibleError) as exc:
        ansible.sync_repo(repo)
    assert "TOPSECRET" not in str(exc.value)


def _start(repo, credential, entries, check_mode=False, playbook="site.yml"):
    run_id = ansible.create_run(repo=repo, playbook=playbook, credential=credential,
                                hosts=[ansible.entry_host(e) for e in entries], check_mode=check_mode, trigger="manual")
    ansible.execute_run(run_id)
    return models.get_ansible_run(run_id)


def test_execute_run_success_masks_password_and_cleans_up(gitlab, fake_ansible):
    repo, cred = _repo(gitlab), _credential(become="sudo-pw-123")
    host = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")

    run = _start(repo, cred, [host])

    assert run["status"] == "success" and run["exit_code"] == 0
    assert run["commit_id"]
    assert "a.int.example.invalid ansible_host=10.0.0.5" in run["output"]
    assert "geheim-pw" not in run["output"] and "sudo-pw-123" not in run["output"]
    assert '"ansible_password": "***"' in run["output"]
    assert "-rw-------" in run["output"]
    varfile = re.search(r"VARSFILE=(\S+)", run["output"]).group(1)
    assert not Path(varfile).exists()


def test_execute_run_only_contains_selected_hosts(gitlab, fake_ansible):
    repo, cred = _repo(gitlab), _credential()
    a = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    make_entry(type="host", name="b.int.example.invalid", target_address="10.0.0.6")
    run = _start(repo, cred, [a])
    assert "b.int.example.invalid" not in run["output"]


def test_execute_run_failure_exit_code(gitlab, fake_ansible, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "1")
    repo, cred = _repo(gitlab), _credential()
    run = _start(repo, cred, [make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")])
    assert run["status"] == "failed" and run["exit_code"] == 2


def test_execute_run_missing_playbook_fails_cleanly(gitlab, fake_ansible):
    repo, cred = _repo(gitlab), _credential()
    run = _start(repo, cred, [make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")],
                 playbook="nope.yml")
    assert run["status"] == "failed" and "nope.yml" in run["output"]


def test_execute_run_without_ansible_installed(gitlab, monkeypatch):
    monkeypatch.setenv("ANSIBLE_PLAYBOOK_BIN", "/nonexistent/ansible-playbook")
    repo, cred = _repo(gitlab), _credential()
    run = _start(repo, cred, [make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")])
    assert run["status"] == "failed" and "nicht installiert" in run["output"]


def test_check_mode_adds_flags(gitlab, tmp_path, monkeypatch):
    script = tmp_path / "echo-args"
    script.write_text('#!/bin/sh\necho "ARGS: $@"\n')
    script.chmod(0o755)
    monkeypatch.setenv("ANSIBLE_PLAYBOOK_BIN", str(script))
    repo, cred = _repo(gitlab), _credential()
    run = _start(repo, cred, [make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")],
                 check_mode=True)
    assert "--check --diff" in run["output"]


def test_orphaned_runs_are_failed(gitlab):
    repo, cred = _repo(gitlab), _credential()
    run_id = ansible.create_run(repo=repo, playbook="site.yml", credential=cred, hosts=[], check_mode=False,
                                trigger="manual")
    models.update_ansible_run(run_id, status="running")
    assert models.fail_orphaned_ansible_runs() == 1
    assert models.get_ansible_run(run_id)["status"] == "failed"


def test_run_scheduled_runs_enabled_hosts_and_skips_overlap(gitlab, fake_ansible):
    repo, cred = _repo(gitlab), _credential()
    a = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    off = make_entry(type="host", name="off.int.example.invalid", target_address="10.0.0.9", enabled=0)
    schedule_id = models.create_ansible_schedule(
        label="nachts", repo_id=repo["id"], playbook="site.yml", credential_id=cred["id"],
        entry_ids=json.dumps([a["id"], off["id"]]), cron="0 3 * * *", check_mode=0, enabled=1)

    run_id = ansible.run_scheduled(schedule_id)

    run = models.get_ansible_run(run_id)
    assert run["status"] == "success" and run["trigger"] == "schedule" and run["schedule_id"] == schedule_id
    assert "off.int.example.invalid" not in run["output"]
    assert models.get_ansible_schedule(schedule_id)["last_run_id"] == run_id

    models.update_ansible_run(run_id, status="running")
    assert ansible.run_scheduled(schedule_id) is None


def test_run_scheduled_ignores_disabled_schedule(gitlab, fake_ansible):
    repo, cred = _repo(gitlab), _credential()
    a = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    schedule_id = models.create_ansible_schedule(
        label="x", repo_id=repo["id"], playbook="site.yml", credential_id=cred["id"],
        entry_ids=json.dumps([a["id"]]), cron="0 3 * * *", check_mode=0, enabled=0)
    assert ansible.run_scheduled(schedule_id) is None


def test_scheduler_registers_only_enabled_schedules(gitlab):
    repo, cred = _repo(gitlab), _credential()
    ids = []
    for enabled in (1, 0):
        ids.append(models.create_ansible_schedule(
            label=f"s{enabled}", repo_id=repo["id"], playbook="site.yml", credential_id=cred["id"],
            entry_ids="[]", cron="0 3 * * *", check_mode=0, enabled=enabled))
    scheduler._scheduler.start(paused=True)
    try:
        scheduler.sync_ansible_jobs()
        job_ids = {j.id for j in scheduler._scheduler.get_jobs() if j.id.startswith("ansible-")}
        assert job_ids == {f"ansible-{ids[0]}"}
        models.delete_ansible_schedule(ids[0])
        scheduler.sync_ansible_jobs()
        assert not [j for j in scheduler._scheduler.get_jobs() if j.id.startswith("ansible-")]
    finally:
        scheduler._scheduler.shutdown(wait=False)


# --- Routen ----------------------------------------------------------------------

def test_credential_is_stored_encrypted_and_never_shown(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/ansible/credentials/new", data={"label": "root", "username": "root",
                                                             "secret": "supergeheim", "become_secret": "sudopw"})
        assert resp.status_code == 200
        stored = models.list_ansible_credentials()[0]
        assert "supergeheim" not in stored["secret"]
        assert settings.decrypt_secret(stored["secret"]) == "supergeheim"
        assert settings.decrypt_secret(stored["become_secret"]) == "sudopw"
        page = client.get(f"/ansible/credentials/{stored['id']}")
        assert "supergeheim" not in page.text and "sudopw" not in page.text

        client.post(f"/ansible/credentials/{stored['id']}", data={"label": "root2", "username": "root", "secret": ""})
        assert settings.decrypt_secret(models.list_ansible_credentials()[0]["secret"]) == "supergeheim"


def test_credential_in_use_by_schedule_cannot_be_deleted(gitlab, capsys):
    repo, cred = _repo(gitlab), _credential()
    models.create_ansible_schedule(label="s", repo_id=repo["id"], playbook="site.yml", credential_id=cred["id"],
                                   entry_ids="[]", cron="0 3 * * *", check_mode=0, enabled=1)
    with TestClient(app) as client:
        _login(client, capsys)
        client.post(f"/ansible/credentials/{cred['id']}/delete")
        assert models.get_ansible_credential(cred["id"]) is not None


def test_repo_token_stored_encrypted(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        bad = client.post("/ansible/repos/new", data={"label": "gl", "url": "file:///etc", "project": "x"})
        assert "http://" in bad.text and models.list_ansible_repos() == []
        client.post("/ansible/repos/new", data={"label": "gl", "url": "https://gitlab.invalid", "project": "infra/ansible",
                                                "branch": "main", "secret": "glpat-abc", "verify_tls": "on"})
        repo = models.list_ansible_repos()[0]
        assert "glpat-abc" not in repo["secret"]
        assert "glpat-abc" not in client.get(f"/ansible/repos/{repo['id']}").text


def test_project_path_must_not_contain_file_or_url():
    assert ansible.project_path_error("ansible/playbooks") is None
    assert ansible.project_path_error("gruppe/sub/projekt") is None
    assert ansible.project_path_error("ansible/playbooks.git/test.yml")
    assert ansible.project_path_error("ansible/test.yml")
    assert ansible.project_path_error("https://gitlab.x/a/b")
    assert ansible.project_path_error("nurprojekt")


def test_sign_in_redirect_gets_readable_error(tmp_path, monkeypatch):
    class Done:
        returncode = 128
        stdout = ""
        stderr = "fatal: unable to update url base from redirection: redirect: https://gl/users/sign_in"
    monkeypatch.setattr(ansible.subprocess, "run", lambda *a, **k: Done())
    with pytest.raises(ansible.AnsibleError, match="Access-Token"):
        ansible._git(["fetch"], tmp_path, {}, [])


def test_repo_sync_route_lists_playbooks(gitlab, capsys):
    repo = _repo(gitlab)
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post(f"/ansible/repos/{repo['id']}/sync")
        assert "2 Playbook(s) gefunden" in resp.text
        assert "site.yml" in resp.text and "sub/docker.yaml" in resp.text


def test_start_run_via_route(gitlab, fake_ansible, monkeypatch, capsys):
    monkeypatch.setattr(ansible, "submit", ansible.execute_run)
    repo, cred = _repo(gitlab), _credential()
    host = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    with TestClient(app) as client:
        _login(client, capsys)
        form = client.get(f"/ansible/run?host={host['id']}")
        assert "site.yml" in form.text and "a.int.example.invalid" in form.text
        assert re.search(rf'value="{host["id"]}"[^>]*checked', form.text)

        resp = client.post("/ansible/run", data={"repo_id": repo["id"], "playbook": "site.yml",
                                                 "credential_id": cred["id"], "entry_id": [host["id"]]})
        assert resp.status_code == 200
        run = models.list_ansible_runs()[0]
        assert run["status"] == "success" and run["actor"] == "admin"
        assert "a.int.example.invalid" in resp.text

        data = client.get(f"/ansible/runs/{run['id']}/output?offset=0").json()
        assert data["finished"] and "INVENTORY" in data["text"]


def test_start_run_requires_host_and_valid_playbook(gitlab, capsys):
    repo, cred = _repo(gitlab), _credential()
    ansible.sync_repo(repo)
    host = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    with TestClient(app) as client:
        _login(client, capsys)
        no_host = client.post("/ansible/run", data={"repo_id": repo["id"], "playbook": "site.yml",
                                                    "credential_id": cred["id"]})
        assert "mindestens eine Maschine" in no_host.text
        bad = client.post("/ansible/run", data={"repo_id": repo["id"], "playbook": "../x.yml",
                                                "credential_id": cred["id"], "entry_id": [host["id"]]})
        assert "gibt es im Repository nicht" in bad.text
        assert models.list_ansible_runs() == []


def test_schedule_create_validates_cron_and_registers_job(gitlab, capsys):
    repo, cred = _repo(gitlab), _credential()
    ansible.sync_repo(repo)
    host = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    data = {"label": "nachts", "repo_id": repo["id"], "playbook": "site.yml", "credential_id": cred["id"],
            "entry_id": [host["id"]], "cron": "0 3 * * *"}
    with TestClient(app) as client:
        _login(client, capsys)
        bad = client.post("/ansible/schedules/new", data={**data, "cron": "bogus"})
        assert "Ungültiger Cron-Ausdruck" in bad.text
        assert models.list_ansible_schedules() == []

        ok = client.post("/ansible/schedules/new", data=data)
        assert ok.status_code == 200 and "nachts" in ok.text
        schedule = models.list_ansible_schedules()[0]
        assert json.loads(schedule["entry_ids"]) == [host["id"]]
        assert schedule["enabled"] == 1
        assert scheduler._scheduler.get_job(f"ansible-{schedule['id']}") is not None

        client.post(f"/ansible/schedules/{schedule['id']}", data={**data, "cron": "0 4 * * *"})
        assert scheduler._scheduler.get_job(f"ansible-{schedule['id']}") is None
        assert models.get_ansible_schedule(schedule["id"])["enabled"] == 0


def test_rerun_creates_new_run_with_same_settings(gitlab, fake_ansible, monkeypatch, capsys):
    monkeypatch.setattr(ansible, "submit", ansible.execute_run)
    repo, cred = _repo(gitlab), _credential()
    host = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    original = _start(repo, cred, [host], check_mode=True)
    models.update_entry(host["id"], target_address="10.0.0.99")
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post(f"/ansible/runs/{original['id']}/rerun")
        assert resp.status_code == 200
        runs = models.list_ansible_runs()
        assert len(runs) == 2
        new = models.get_ansible_run(runs[0]["id"])
        assert new["id"] != original["id"] and new["status"] == "success"
        assert new["playbook"] == "site.yml" and new["check_mode"] == 1 and new["actor"] == "admin"
        assert "ansible_host=10.0.0.99" in new["output"]


def test_rerun_fails_politely_when_credentials_deleted(gitlab, capsys):
    repo, cred = _repo(gitlab), _credential()
    host = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    run_id = ansible.create_run(repo=repo, playbook="site.yml", credential=cred, hosts=[ansible.entry_host(host)],
                                check_mode=False, trigger="manual")
    models.update_ansible_run(run_id, status="success")
    models.delete_ansible_credential(cred["id"])
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post(f"/ansible/runs/{run_id}/rerun")
        assert "gelöscht" in resp.text
        assert len(models.list_ansible_runs()) == 1


def test_host_edit_page_shows_ansible_history_and_start_button(gitlab, capsys):
    repo, cred = _repo(gitlab), _credential()
    mine = make_entry(type="host", name="a.int.example.invalid", target_address="10.0.0.5")
    other = make_entry(type="host", name="b.int.example.invalid", target_address="10.0.0.6")
    for host, playbook in ((mine, "mein.yml"), (other, "fremd.yml")):
        run_id = ansible.create_run(repo=repo, playbook=playbook, credential=cred, hosts=[ansible.entry_host(host)],
                                    check_mode=False, trigger="manual")
        models.update_ansible_run(run_id, status="success")
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/entries/{mine['id']}").text
        assert "Ansible-Historie" in page and "mein.yml" in page and "fremd.yml" not in page
        assert f"/ansible/run?host={mine['id']}" in page and "nochmal" in page
        service = make_entry(type="service", name="svc.example.invalid")
        assert "Ansible-Historie" not in client.get(f"/entries/{service['id']}").text
