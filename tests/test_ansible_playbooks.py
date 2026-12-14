"""Playbooks im Hub anlegen, bearbeiten, löschen — als Commit nach GitLab."""
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app import ansible, models
from app.main import app
from tests.test_ansible import _credential, _login, _repo, gitlab  # noqa: F401  (Fixture)


@pytest.fixture
def remote(gitlab):  # noqa: F811
    """Das Test-„GitLab“ nimmt Pushes auf den ausgecheckten Branch an."""
    path = Path(gitlab.removeprefix("file://")) / "infra" / "ansible.git"
    subprocess.run(["git", "config", "receive.denyCurrentBranch", "updateInstead"], cwd=path, check=True)
    return gitlab, path


@pytest.fixture
def real_ansible(monkeypatch):
    binary = Path(sys.executable).parent / "ansible-playbook"
    binary = str(binary) if binary.exists() else shutil.which("ansible-playbook")
    if not binary:
        pytest.skip("ansible-playbook nicht installiert")
    monkeypatch.setenv("ANSIBLE_PLAYBOOK_BIN", binary)


def _log(path: Path) -> str:
    return subprocess.run(["git", "log", "--format=%an|%s"], cwd=path, capture_output=True, text=True).stdout


def test_path_and_content_rules():
    assert ansible.playbook_path_error("playbooks/update.yml") is None
    for bad in ("", "x.txt", "/abs.yml", "../x.yml", "a/../x.yml", ".git/x.yml", ".hidden/x.yml",
                "roles/x/tasks/main.yml", "a b.yml"):
        assert ansible.playbook_path_error(bad), bad
    assert ansible.playbook_content_error(ansible.PLAYBOOK_TEMPLATE) is None
    assert "Zeile" in ansible.playbook_content_error("- hosts: all\n  tasks: [\n")
    assert "Liste von Plays" in ansible.playbook_content_error("foo: bar\n")


def test_create_edit_delete_push_to_gitlab(remote):
    url, path = remote
    repo = _repo(url)
    ansible.sync_repo(repo)

    ansible.save_playbook(repo, "playbooks/neu.yml", ansible.PLAYBOOK_TEMPLATE, author="admin", create=True)
    assert (path / "playbooks" / "neu.yml").read_text() == ansible.PLAYBOOK_TEMPLATE
    assert _log(path).splitlines()[0] == "admin (Homelab Hub)|Playbook anlegen: playbooks/neu.yml"
    with pytest.raises(ansible.AnsibleError, match="schon"):
        ansible.save_playbook(repo, "playbooks/neu.yml", ansible.PLAYBOOK_TEMPLATE, author="admin", create=True)

    base = ansible.content_hash(ansible.read_playbook(repo, "site.yml"))
    ansible.save_playbook(repo, "site.yml", "- hosts: all\r\n  tasks: []", author="admin",
                          message="leer", base_hash=base)
    assert (path / "site.yml").read_text() == "- hosts: all\n  tasks: []\n"
    assert _log(path).splitlines()[0] == "admin (Homelab Hub)|leer"

    # Jemand ändert die Datei in GitLab — die alte Fassung im Editor überschreibt das nicht.
    (path / "site.yml").write_text("- hosts: web\n  tasks: []\n")
    subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "fremd"], cwd=path, check=True)
    with pytest.raises(ansible.AnsibleError, match="geändert"):
        ansible.save_playbook(repo, "site.yml", "- hosts: db\n", author="admin", base_hash=base)
    assert "web" in (path / "site.yml").read_text()

    ansible.delete_playbook(repo, "playbooks/neu.yml", author="admin")
    assert not (path / "playbooks" / "neu.yml").exists()
    assert "playbooks/neu.yml" not in ansible.list_playbooks(ansible.repo_dir(repo["id"]))


def test_rejected_push_leaves_checkout_clean(gitlab):  # noqa: F811  (Ziel nimmt keinen Push an)
    repo = _repo(gitlab)
    ansible.sync_repo(repo)
    before = ansible.current_commit(repo["id"])
    with pytest.raises(ansible.AnsibleError):
        ansible.save_playbook(repo, "x.yml", "- hosts: all\n", author="admin", create=True)
    assert ansible.current_commit(repo["id"]) == before
    assert not (ansible.repo_dir(repo["id"]) / "x.yml").exists()


def test_push_error_messages():
    with pytest.raises(ansible.AnsibleError, match="write_repository"):
        ansible._push_error("remote: You are not allowed to push code to this project.\nfatal: ... 403")
    with pytest.raises(ansible.AnsibleError, match="geschützt"):
        ansible._push_error("remote: GitLab: You are not allowed to push code to protected branches on this project.")
    with pytest.raises(ansible.AnsibleError, match="inzwischen"):
        ansible._push_error("! [rejected] HEAD -> main (fetch first)")


def test_syntax_check_does_not_save(remote, real_ansible):
    url, path = remote
    repo = _repo(url)
    ok, out = ansible.syntax_check(repo, "check.yml", "- hosts: all\n  tasks:\n    - ansible.builtin.ping:\n")
    assert ok, out
    ok, out = ansible.syntax_check(repo, "check.yml", "- hosts: all\n  tasks:\n    - gibtsnicht.modul.x:\n")
    assert not ok and "gibtsnicht" in out
    assert not list(ansible.repo_dir(repo["id"]).glob(".hub-check-*"))
    assert not (path / "check.yml").exists()


def test_routes_overview_editor_and_save(remote, real_ansible, capsys):
    url, path = remote
    repo = _repo(url)
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/ansible/playbooks").text
        assert "site.yml" in page and "sub/docker.yaml" in page and "pihole_update.yml" in page
        assert "vars.yml" not in page

        assert "Neues Playbook" in client.get(f"/ansible/playbooks/new?repo={repo['id']}").text
        resp = client.post("/ansible/playbooks/save", data={
            "repo": repo["id"], "create": "1", "path": "web.yml", "content": "- hosts: all\n  tasks: []\n",
            "message": "", "action": "save"}, follow_redirects=False)
        assert resp.status_code == 303 and "msg=" in resp.headers["location"]
        assert (path / "web.yml").exists()

        edit = client.get(f"/ansible/playbooks/edit?repo={repo['id']}&path=web.yml").text
        assert "In GitLab speichern" in edit and "hosts: all" in edit
        bad = client.post("/ansible/playbooks/save", data={
            "repo": repo["id"], "create": "0", "path": "web.yml", "content": "- hosts: [\n", "action": "save"})
        assert "Kein gültiges YAML" in bad.text and "- hosts: [" in bad.text

        check = client.post("/ansible/playbooks/save", data={
            "repo": repo["id"], "create": "0", "path": "web.yml", "content": "- hosts: all\n  tasks: []\n",
            "action": "check"})
        assert "Syntaxprüfung bestanden" in check.text

        builtin = client.get("/ansible/playbooks/edit?builtin=1&path=pihole_update.yml").text
        assert "nur lesbar" in builtin and "In GitLab speichern" not in builtin

        _credential()
        run_form = client.get(f"/ansible/run?repo={repo['id']}&playbook={quote('sub/docker.yaml')}").text
        assert 'value="sub/docker.yaml" selected' in run_form

        client.post("/ansible/playbooks/delete", data={"repo": repo["id"], "path": "web.yml"})
        assert not (path / "web.yml").exists()
        assert {a["event"] for a in models.list_audit(category="ansible")} >= {
            "playbook_angelegt", "playbook_geloescht"}


def test_overview_with_existing_runs_shows_last_run(remote, capsys):
    """Regression: /ansible/playbooks brach mit KeyError 'repo_id' ab, sobald es Läufe gab."""
    url, _ = remote
    repo = _repo(url)
    ansible.sync_repo(repo)
    cred = _credential()
    for playbook, status in (("site.yml", "failed"), ("site.yml", "success"),
                             (ansible.BUILTIN_PREFIX + "pihole_update.yml", "success")):
        run_id = ansible.create_run(repo=None if ansible.is_builtin(playbook) else repo, playbook=playbook,
                                    credential=cred, hosts=[], check_mode=False, trigger="manual")
        models.update_ansible_run(run_id, status=status)
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/ansible/playbooks")
        assert resp.status_code == 200
        assert resp.text.count("erfolgreich") >= 2   # site.yml (neuester Lauf) und pihole_update.yml
        assert "fehlgeschlagen" not in resp.text
