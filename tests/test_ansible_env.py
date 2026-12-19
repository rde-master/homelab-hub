"""Ansible braucht ein beschreibbares Zuhause — im Container zeigte HOME nach
dem Rechte-Abgeben noch auf /root („Unable to create local directories“)."""
import os

from app import ansible


def test_env_points_ansible_to_writable_dirs(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "gibt-es-nicht"))
    monkeypatch.setenv("SECRET_KEY", "geheim")
    env = ansible.ansible_env(ANSIBLE_NOCOLOR="1")

    assert "SECRET_KEY" not in env and env["ANSIBLE_NOCOLOR"] == "1"
    for key in ("HOME", "ANSIBLE_HOME", "ANSIBLE_LOCAL_TEMP"):
        assert os.path.isdir(env[key]) and os.access(env[key], os.W_OK), key
    assert env["ANSIBLE_HOME"].startswith(str(ansible.work_dir()))


def test_env_keeps_a_writable_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ansible.ansible_env()["HOME"] == str(tmp_path)
