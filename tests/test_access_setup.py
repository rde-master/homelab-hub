"""Zugang zu Debian ohne root-Passwort-Login: Become über su, SSH-Schlüssel als
Zugangsdaten, Schlüssel verteilen, sudo installieren, root-SSH im LXC über den
Proxmox-Host freischalten."""
import json
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import ansible, models, settings, setup_actions
from app.main import app
from tests.conftest import make_entry
from tests.test_ansible import _credential, _login, fake_ansible  # noqa: F401  (Fixture)


def _key_credential(label="hub-key", username="root"):
    private, public = ansible.generate_keypair("test")
    cid = models.create_ansible_credential(label=label, kind="ssh_key", username=username,
                                           secret=settings.encrypt_secret(private), public_key=public)
    return models.get_ansible_credential(cid), private


def _host(name="deb1.int.example.invalid", address="10.0.0.60"):
    return make_entry(type="host", name=name, target_address=address, target_port=None, scheme=None)


@pytest.fixture
def no_submit(monkeypatch):
    monkeypatch.setattr("app.ansible.submit", lambda run_id: None)


def test_keypair_and_pasted_key():
    private, public = ansible.generate_keypair("hub")
    assert private.startswith("-----BEGIN OPENSSH PRIVATE KEY-----") and public.startswith("ssh-ed25519 ")
    assert ansible.public_key_for(private, "hub") == public
    with pytest.raises(ansible.AnsibleError, match="kein lesbarer"):
        ansible.public_key_for("das ist kein schlüssel")

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    locked = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"geheim")).decode()
    with pytest.raises(ansible.AnsibleError, match="Passphrase"):
        ansible.public_key_for(locked)


def test_connection_vars_password_su_and_key(tmp_path):
    pw = models.get_ansible_credential(models.create_ansible_credential(
        label="deb", username="hans", secret=settings.encrypt_secret("hans-pw"), become_method="su",
        become_secret=settings.encrypt_secret("root-pw")))
    variables, secrets, become = ansible.connection_vars(pw, tmp_path)
    assert variables == {"ansible_user": "hans", "ansible_password": "hans-pw", "ansible_become_method": "su",
                         "ansible_become_password": "root-pw"}
    assert become and set(secrets) == {"hans-pw", "root-pw"}

    key, private = _key_credential()
    variables, secrets, become = ansible.connection_vars(key, tmp_path)
    keyfile = Path(variables["ansible_ssh_private_key_file"])
    assert "ansible_password" not in variables and not become
    assert keyfile.read_text().strip() == private.strip()
    assert stat.S_IMODE(os.stat(keyfile).st_mode) == 0o600


def test_run_with_key_credential_hides_key(fake_ansible):  # noqa: F811
    key, private = _key_credential()
    host = _host()
    run_id = ansible.create_run(repo=None, playbook="builtin:sudo_install.yml", credential=key,
                                hosts=[ansible.entry_host(host)], check_mode=False, trigger="manual")
    ansible.execute_run(run_id)
    run = models.get_ansible_run(run_id)
    assert run["status"] == "success"
    assert "ansible_ssh_private_key_file" in run["output"]
    assert private.splitlines()[1] not in run["output"]


def test_credential_routes(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.post("/ansible/credentials/new", data={
            "kind": "password", "label": "deb", "username": "hans", "secret": "x", "become_method": "su"}).text
        assert "root-Passwort als Become-Passwort" in page

        resp = client.post("/ansible/credentials/new", data={
            "kind": "password", "label": "deb", "username": "hans", "secret": "x", "become_method": "su",
            "become_secret": "root-pw"}, follow_redirects=False)
        deb = models.get_ansible_credential(int(resp.headers["location"].split("/")[3].split("?")[0]))
        assert deb["become_method"] == "su" and deb["kind"] == "password"

        resp = client.post("/ansible/credentials/new", data={
            "kind": "ssh_key", "label": "Hub Key", "username": "root", "key_mode": "generate"}, follow_redirects=False)
        cid = int(resp.headers["location"].split("/")[3].split("?")[0])
        key = models.get_ansible_credential(cid)
        assert key["public_key"].startswith("ssh-ed25519 ") and key["public_key"].endswith("homelab-hub-hub-key")
        assert key["public_key"] in client.get(f"/ansible/credentials/{cid}").text

        # Bearbeiten ohne neuen Schlüssel behält ihn
        client.post(f"/ansible/credentials/{cid}", data={"kind": "ssh_key", "label": "Hub Key", "username": "root",
                                                          "key_mode": "keep"})
        assert models.get_ansible_credential(cid)["secret"] == key["secret"]

        private, public = ansible.generate_keypair()
        client.post(f"/ansible/credentials/{cid}", data={"kind": "ssh_key", "label": "Hub Key", "username": "root",
                                                          "key_mode": "paste", "private_key": private})
        assert models.get_ansible_credential(cid)["public_key"].split()[1] == public.split()[1]

        bad = client.post("/ansible/credentials/new", data={"kind": "ssh_key", "label": "x", "username": "root",
                                                            "key_mode": "paste", "private_key": "quatsch"}).text
        assert "kein lesbarer" in bad
        listing = client.get("/ansible/credentials").text
        assert "SSH-Schlüssel" in listing and "su" in listing


def test_setup_sudo_and_sshkey(no_submit, capsys):
    host = _host()
    login = _credential()
    key, _ = _key_credential(username="root")
    with TestClient(app) as client:
        _login(client, capsys)
        edit = client.get(f"/entries/{host['id']}").text
        for action in ("sudo", "sshkey", "rootssh"):
            assert f"/entries/{host['id']}/setup/{action}" in edit

        resp = client.post(f"/entries/{host['id']}/setup/sudo", data={"credential_id": login["id"], "nopasswd": "on"},
                           follow_redirects=False)
        run = models.get_ansible_run(int(resp.headers["location"].rsplit("/", 1)[1]))
        assert run["playbook"] == "builtin:sudo_install.yml"
        assert ansible.run_extra_vars(run) == {"hub_sudo_nopasswd": True}

        assert "SSH-Schlüssel“ wählen" in client.post(f"/entries/{host['id']}/setup/sshkey",
                                                     data={"credential_id": login["id"]}).text
        resp = client.post(f"/entries/{host['id']}/setup/sshkey", data={
            "credential_id": login["id"], "key_credential_id": key["id"], "key_user": ""}, follow_redirects=False)
        run = models.get_ansible_run(int(resp.headers["location"].rsplit("/", 1)[1]))
        assert run["playbook"] == "builtin:ssh_key_deploy.yml" and run["credential_id"] == login["id"]
        assert ansible.run_extra_vars(run) == {"hub_public_key": key["public_key"], "hub_key_user": "root"}


def test_setup_rootssh_runs_on_proxmox_host(no_submit, capsys, monkeypatch):
    host = _host()
    node = make_entry(type="host", name="pve1.int.example.invalid", target_address="10.0.0.2",
                      target_port=None, scheme=None)
    pve_root = _credential(password="pve-root-pw")
    found = {"source": {"id": 1, "label": "pve"}, "node": "pve1", "vmid": 120, "type": "lxc", "name": "deb1",
             "status": "running", "node_ip": "10.0.0.2", "node_entry": models.get_entry(node["id"])}
    monkeypatch.setattr("app.setup_actions.find_lxc", lambda entry: (found, None))
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/entries/{host['id']}/setup/rootssh").text
        assert "LXC <b>120</b>" in page and "pve1" in page

        resp = client.post(f"/entries/{host['id']}/setup/rootssh", data={"credential_id": pve_root["id"],
                                                                         "mode": "enable"}, follow_redirects=False)
        run = models.get_ansible_run(int(resp.headers["location"].rsplit("/", 1)[1]))
        assert run["playbook"] == "builtin:root_ssh_lxc.yml"
        assert [h["name"] for h in json.loads(run["hosts"])] == ["pve1.int.example.invalid"]
        assert ansible.run_extra_vars(run) == {"hub_vmid": 120, "hub_root_ssh": "enable"}

        resp = client.post(f"/entries/{host['id']}/setup/rootssh", data={"credential_id": pve_root["id"],
                                                                         "mode": "disable"}, follow_redirects=False)
        run = models.get_ansible_run(int(resp.headers["location"].rsplit("/", 1)[1]))
        assert ansible.run_extra_vars(run)["hub_root_ssh"] == "disable"

        found.update(type="qemu", node_entry=None)
        assert "keine LXC" in client.post(f"/entries/{host['id']}/setup/rootssh",
                                         data={"credential_id": pve_root["id"]}).text.replace("kein LXC", "keine LXC")
    assert setup_actions.node_host({**found, "node_entry": None}) == {
        "name": "pve1", "address": "10.0.0.2", "docker": False, "proxmox_node": None}


def test_find_lxc_via_proxmox(monkeypatch):
    host = _host()
    models.create_source(kind="proxmox", label="pve", url="https://pve.invalid:8006", username="root@pam!x",
                         secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)

    class Adapter:
        def cluster_guests(self):
            return [{"vmid": 120, "name": "deb1", "node": "pve1", "type": "lxc", "status": "running"}]

        def guest_interfaces(self, node, vmid, gtype):
            return []

        def node_ips(self):
            return {"pve1": "10.0.0.2"}

        def close(self):
            pass

    monkeypatch.setattr("app.sources.build_source_adapter", lambda row: Adapter())
    found, error = setup_actions.find_lxc(host)
    assert error is None and found["vmid"] == 120 and found["node"] == "pve1" and found["node_ip"] == "10.0.0.2"
    other, error = setup_actions.find_lxc(_host("unbekannt.int.example.invalid", "10.0.0.99"))
    assert other is None and "Kein passender Container" in error
