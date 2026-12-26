"""Container-Assistent: Profile, Prüfung des Formulars, Proxmox-Konfiguration,
Ablauf des Auftrags (mit nachgebautem Proxmox, Ansible, Dockhand und Kuma) und Seiten."""
import re

import pytest
from fastapi.testclient import TestClient

from app import attention, ipam, models, provision, settings
from app.main import app
from tests.conftest import make_entry

TEMPLATE = "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst"


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


class FakePve:
    """Gerade genug Proxmox für den Assistenten."""

    def __init__(self):
        self.created, self.actions, self.guests = [], [], [{"vmid": 100, "name": "alt"}]
        self.fail_create = False

    def close(self):
        pass

    def list_nodes(self):
        return ["pve1"]

    def storages(self, node):
        return [{"storage": "local", "type": "dir", "content": ["vztmpl", "iso"]},
                {"storage": "local-lvm", "type": "lvmthin", "content": ["rootdir", "images"], "avail": 10, "total": 20}]

    def templates(self, node, storage):
        return [{"volid": TEMPLATE, "size": 123}]

    def bridges(self, node):
        return ["vmbr0", "vmbr1"]

    def next_vmid(self):
        return 120

    def permissions(self, path):
        return {"VM.Allocate": 1} if path == "/vms" else {"Datastore.AllocateSpace": 1}

    def cluster_guests(self):
        return self.guests

    def create_lxc(self, node, params):
        self.created.append((node, params))
        return "UPID:create"

    def guest_action(self, node, vmid, kind, action):
        self.actions.append((node, vmid, kind, action))
        return "UPID:start"

    def task_status(self, node, upid):
        if upid == "UPID:create" and self.fail_create:
            return {"status": "stopped", "exitstatus": "unable to create CT 120 - storage full"}
        return {"status": "stopped", "exitstatus": "OK"}

    def node_ips(self):
        return {"pve1": "10.0.0.2"}


@pytest.fixture
def pve(monkeypatch):
    fake = FakePve()
    monkeypatch.setattr(provision, "build_source_adapter", lambda source: fake)
    fake.source_id = models.create_source(kind="proxmox", label="keller", url="https://pve.invalid:8006",
                                          username="hub@pve!hub", secret=settings.encrypt_secret("s"),
                                          verify_tls=0, enabled=1)
    return fake


@pytest.fixture
def net():
    fields, error = ipam.validate_category({"name": "Server", "network": "10.0.0.0/24", "range_start": "10.0.0.10",
                                            "range_end": "10.0.0.29", "gateway": "10.0.0.1", "vlan": "20"})
    assert error is None, error
    return models.create_ip_category(**fields)


def _plan(address, label="neuer Docker-Host"):
    fields, error = ipam.validate_reservation({"address": address, "label": label, "kind": "planned"})
    assert error is None, error
    return models.create_ip_reservation(**fields)


def _credential(kind="password", username="root", secret="geheim-pw", public_key=None):
    return models.get_ansible_credential(models.create_ansible_credential(
        label=f"{username}-{kind}", username=username, kind=kind, secret=settings.encrypt_secret(secret),
        public_key=public_key))


def _form(pve, cred, **overrides):
    form = {"source_id": str(pve.source_id), "node": "pve1", "hostname": "docker2", "template": TEMPLATE,
            "storage": "local-lvm", "cores": "2", "memory": "2048", "swap": "512", "disk": "16", "vmid": "",
            "bridge": "vmbr0", "ip": "10.0.0.12", "prefix": "24", "gateway": "10.0.0.1", "vlan": "20",
            "credential_id": str(cred["id"]), "after_entry": "on", "onboot": "on"}
    form.update(overrides)
    return {k: v for k, v in form.items() if v is not None}


# --- Profile ------------------------------------------------------------------------------

def test_default_profiles_are_seeded_once_and_validated():
    assert [p["name"] for p in models.list_lxc_profiles()] == ["Klein", "Mittel", "Groß"]
    models.delete_lxc_profile(models.list_lxc_profiles()[0]["id"])
    models.init_db()   # erneuter Start legt Gelöschtes nicht wieder an
    assert [p["name"] for p in models.list_lxc_profiles()] == ["Mittel", "Groß"]

    fields, error = provision.validate_profile({"name": " Docker ", "cores": "3", "memory": "3072", "swap": "0",
                                                "disk": "40", "note": ""})
    assert error is None and fields == {"name": "Docker", "note": None, "cores": 3, "memory": 3072, "swap": 0, "disk": 40}
    assert provision.validate_profile({"name": "x", "cores": "0", "memory": "1", "swap": "0", "disk": "1"})[1]
    assert provision.validate_profile({"name": "", "cores": "1"})[1]


# --- Formular -------------------------------------------------------------------------------

def test_validate_happy_path_and_dependencies(pve, net):
    cred = _credential()
    params, error = provision.validate(_form(pve, cred, after_docker="on", node_credential_id=str(cred["id"]),
                                             dockhand_connection_id="0"), "docker2.example.invalid")
    assert error == "Für Docker + Dockhand bitte eine Dockhand-Verbindung wählen."
    params, error = provision.validate(_form(pve, cred, after_ssh="on", node_credential_id=str(cred["id"])),
                                       "docker2.example.invalid")
    assert error is None, error
    assert params["after"] == {"entry": True, "ssh": True, "docker": False, "kuma": False}
    assert (params["ip"], params["prefix"], params["gateway"], params["vlan"]) == ("10.0.0.12", 24, "10.0.0.1", 20)
    assert params["name"] == "docker2.example.invalid" and "secret" not in str(params)
    assert [s["id"] for s in provision.plan_steps({**params, "start": True})] == \
        ["check", "create", "start", "entry", "rootssh", "ssh"]


def test_validate_rejects(pve, net):
    root, other = _credential(), _credential(username="ansible")
    full = "docker2.example.invalid"
    assert "ein neuer Container kennt anfangs nur root" in provision.validate(_form(pve, other), full)[1]
    assert "DHCP" in provision.validate(_form(pve, root, ip="dhcp"), full)[1]
    params, error = provision.validate(_form(pve, root, ip="dhcp", after_entry=None), full)
    assert error is None and params["ip"] == "dhcp" and params["prefix"] is None
    assert "Knoten wählen" in provision.validate(_form(pve, root, after_ssh="on"), full)[1]   # Passwort → Knoten-Zugang
    short = _credential(secret="abc")
    assert "mindestens 5 Zeichen" in provision.validate(_form(pve, short), full)[1]
    assert "Gateway" in provision.validate(_form(pve, root, gateway="10.0.1.1"), full)[1]
    assert "Hostname" in provision.validate(_form(pve, root, hostname="Docker_2"), full)[1]

    make_entry(type="host", name=full, target_address="10.0.0.30", target_port=None, scheme=None)
    assert "gibt es schon" in provision.validate(_form(pve, root), full)[1]
    make_entry(type="host", name="belegt", target_address="10.0.0.13", target_port=None, scheme=None)
    assert "schon belegt" in provision.validate(_form(pve, root, ip="10.0.0.13"), "x.example.invalid")[1]
    pid = _plan("10.0.0.14")
    assert "vorgemerkt" in provision.validate(_form(pve, root, ip="10.0.0.14"), "x.example.invalid")[1]
    params, error = provision.validate(_form(pve, root, ip="10.0.0.14", planned_id=str(pid)), "x.example.invalid")
    assert error is None and params["planned_id"] == pid


def test_lxc_config_network_features_and_access(pve, net):
    cred = _credential()
    params, _ = provision.validate(_form(pve, cred), "docker2.example.invalid")
    config = provision.lxc_config({**params, "after": {**params["after"], "docker": True}, "keyctl": True}, 120, cred, "admin")
    assert config["net0"] == "name=eth0,bridge=vmbr0,ip=10.0.0.12/24,gw=10.0.0.1,tag=20"
    assert config["features"] == "nesting=1,keyctl=1" and config["unprivileged"] == 1 and config["start"] == 0
    assert config["password"] == "geheim-pw" and "ssh-public-keys" not in config
    assert (config["rootfs"], config["onboot"], config["tags"]) == ("local-lvm:16", 1, "homelab-hub")

    key = _credential(kind="ssh_key", secret="-----BEGIN KEY-----", public_key="ssh-ed25519 AAAA hub")
    config = provision.lxc_config({**params, "ip": "dhcp", "vlan": None}, 121, key, None)
    assert config["net0"] == "name=eth0,bridge=vmbr0,ip=dhcp" and "features" not in config
    assert config["ssh-public-keys"] == "ssh-ed25519 AAAA hub\n" and "password" not in config


def test_node_options_and_ip_choices(pve, net):
    data = provision.node_options(pve.source_id, "pve1")
    assert [s["id"] for s in data["storages"]] == ["local-lvm"] and data["storages"][0]["allowed"]
    assert data["templates"][0]["name"] == "debian-12-standard_12.7-1_amd64.tar.zst"
    assert data["vmid"] == 120 and data["bridges"] == ["vmbr0", "vmbr1"]
    assert "VM.Config.Disk" in data["missing"] and data["commands"]   # nur VM.Allocate vergeben
    assert "hub@pve!hub" in data["commands"][1]["command"]

    pid = _plan("10.0.0.15")
    choices = provision.ip_choices()
    assert choices["planned"] == [{"ip": "10.0.0.15", "label": "neuer Docker-Host", "note": None, "planned_id": pid,
                                   "type": "host", "category_id": net, "category": "Server", "prefix": 24,
                                   "gateway": "10.0.0.1", "vlan": 20}]
    assert choices["free"][0]["addresses"][:2] == ["10.0.0.10", "10.0.0.11"]


# --- Ablauf ---------------------------------------------------------------------------------

def _run(params, actor="admin"):
    params = {**params, "start": True}
    job_id = models.create_provision_job(label=params["hostname"], status="queued", source_id=params["source_id"],
                                         node=params["node"], vmid=params.get("vmid"), params=__import__("json").dumps(params),
                                         steps=__import__("json").dumps(provision.plan_steps(params)), actor=actor)
    provision.run(job_id)
    return models.get_provision_job(job_id)


def test_run_creates_starts_and_redeems_planned_ip(pve, net, monkeypatch):
    cred = _credential(kind="ssh_key", secret="k", public_key="ssh-ed25519 AAAA hub")
    pid = _plan("10.0.0.12")
    params, error = provision.validate(_form(pve, cred, planned_id=str(pid), after_ssh="on"), "docker2.example.invalid")
    assert error is None, error
    runs = []

    def fake_execute(run_id):
        runs.append(models.get_ansible_run(run_id))
        models.update_ansible_run(run_id, status="success", output="ok")

    monkeypatch.setattr(provision.ansible, "execute_run", fake_execute)
    monkeypatch.setattr(provision, "wait_for_ssh", lambda address: address == "10.0.0.12")
    job = _run(params)

    steps = provision.steps_of(job)
    assert job["status"] == "success", job["output"]
    assert [s["id"] for s in steps] == ["check", "create", "start", "entry", "ssh"]   # Schlüssel: kein rootssh
    assert all(s["status"] == "success" for s in steps)
    assert job["vmid"] == 120 and pve.created[0][1]["vmid"] == 120
    assert pve.actions == [("pve1", 120, "lxc", "start")]
    entry = models.get_entry(job["entry_id"])
    assert entry["name"] == "docker2.example.invalid" and entry["target_address"] == "10.0.0.12"
    assert '"source_ref": "120"' in entry["options"] and '"proxmox_node": "pve1"' in entry["options"]
    assert "eingelöst" in steps[3]["message"]
    assert models.get_ip_reservation(pid) is None or ipam.planned_state(models.get_ip_reservation(pid),
                                                                       ipam.collect_usage(include_unifi=False)[0]) != "open"
    assert runs[0]["playbook"] == provision.BOOTSTRAP_PLAYBOOK and runs[0]["trigger"] == "container-assistent"


def test_run_failure_keeps_container_and_aborts_the_rest(pve, net, monkeypatch, capsys):
    cred = _credential()
    params, _ = provision.validate(_form(pve, cred), "docker2.example.invalid")
    pve.fail_create = True
    job = _run(params)
    steps = {s["id"]: s for s in provision.steps_of(job)}
    assert job["status"] == "failed"
    assert steps["check"]["status"] == "success" and steps["create"]["status"] == "failed"
    assert "storage full" in steps["create"]["message"]
    assert steps["start"]["status"] == steps["entry"]["status"] == "aborted"
    assert job["entry_id"] is None and models.get_entry_by_name("docker2.example.invalid") is None
    assert pve.actions == []

    attention.reset()
    items = [i for i in attention.collect({"groups": []}) if i["href"] == f"/lxc/jobs/{job['id']}"]
    assert items and "storage full" in items[0]["reason"]

    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/lxc/jobs/{job['id']}")
    assert page.status_code == 200 and "storage full" in page.text and "nicht ausgeführt" in page.text


def test_run_vmid_clash_stops_before_creating(pve, net):
    cred = _credential()
    params, _ = provision.validate(_form(pve, cred, vmid="100"), "docker2.example.invalid")
    job = _run(params)
    assert job["status"] == "failed" and "VM-ID 100" in provision.steps_of(job)[0]["message"]
    assert pve.created == []


def test_orphaned_jobs_are_failed_on_startup(pve):
    job_id = models.create_provision_job(label="x", status="running", source_id=pve.source_id, node="pve1", vmid=None,
                                         params="{}", steps='[{"id": "create", "label": "Container anlegen", '
                                                          '"status": "running"}]', actor=None)
    models.fail_orphaned_provision_jobs()
    assert models.get_provision_job(job_id)["status"] == "failed"


# --- Seiten ---------------------------------------------------------------------------------

def test_pages_render_and_profiles_crud(pve, net, capsys):
    pid = _plan("10.0.0.16", label="Neuer Host")
    _credential()
    with TestClient(app) as client:
        _login(client, capsys)

        page = client.get(f"/lxc/new?ip=10.0.0.16&name=neuer-host&planned={pid}")
        assert page.status_code == 200
        assert 'value="pve1"' in page.text or "pve1" in page.text
        assert "10.0.0.16" in page.text and "Neuer Host" in page.text and "Mittel" in page.text
        assert "/lxc/new" in client.get("/").text   # Navigation

        assert client.get("/lxc/new/options?source_id=x&node=").status_code == 400
        options = client.get(f"/lxc/new/options?source_id={pve.source_id}&node=pve1").json()
        assert options["vmid"] == 120

        # Fehler im Formular: Seite kommt mit Meldung und den Eingaben zurück
        bad = client.post("/lxc/new", data={"source_id": str(pve.source_id), "node": "pve1", "hostname": "Böse"})
        assert bad.status_code == 200 and "Hostname" in bad.text

        assert client.post("/lxc/profiles", data={"name": "Docker", "cores": "4", "memory": "8192", "swap": "0",
                                                  "disk": "64"}).status_code in (200, 303)
        profile = next(p for p in models.list_lxc_profiles() if p["name"] == "Docker")
        assert "Docker" in client.get("/lxc/profiles").text
        assert "bearbeiten" in client.get(f"/lxc/profiles?edit={profile['id']}").text
        client.post("/lxc/profiles", data={"profile_id": str(profile["id"]), "name": "Docker groß", "cores": "8",
                                           "memory": "8192", "swap": "0", "disk": "64"})
        assert models.get_lxc_profile(profile["id"])["cores"] == 8
        error = client.post("/lxc/profiles", data={"name": "x", "cores": "999", "memory": "1", "swap": "0", "disk": "1"})
        assert "Kerne" in error.text
        client.post(f"/lxc/profiles/{profile['id']}/delete")
        assert models.get_lxc_profile(profile["id"]) is None

        ipam_page = client.get("/ipam")
        assert f"/lxc/new?ip=10.0.0.16" in ipam_page.text and f"planned={pid}" in ipam_page.text
