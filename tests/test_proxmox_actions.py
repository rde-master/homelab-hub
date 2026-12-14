"""Proxmox-Gäste steuern: Gast finden, Rechte, Aktionen als Aufgabe, Snapshots, Reiter und Routen."""
import json
import re
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from app import models, proxmox_actions, settings
from app import main as main_module
from app.main import app
from app.sources.proxmox import ProxmoxAdapter
from tests.conftest import make_entry
from tests.test_dockhand_routes import _login


class FakeProxmox:
    def __init__(self):
        self.guests = [{"vmid": 105, "name": "web", "node": "pve1", "type": "lxc", "status": "running"},
                       {"vmid": 200, "name": "win", "node": "pve1", "type": "qemu", "status": "stopped"}]
        self.privileges = {"VM.Audit": 1, "VM.PowerMgmt": 1, "VM.Snapshot": 1}
        self.snapshots = {105: [{"name": "alt", "snaptime": 1700000000, "description": "vor dem Umbau\n"}]}
        self.posts: list[tuple[str, dict]] = []
        self.task = {"status": "stopped", "exitstatus": "OK"}
        self.deny = False
        self.clock = 1800000000          # Zeitstempel für neu angelegte Snapshots

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api2/json")
        if request.headers.get("authorization") != "PVEAPIToken=hub@pve!hub=geheim":
            return httpx.Response(401)

        def ok(data):
            return httpx.Response(200, json={"data": data})
        if request.method == "DELETE":
            found = re.fullmatch(r"/nodes/pve1/(lxc|qemu)/(\d+)/snapshot/([^/]+)", path)
            if self.deny or not found:
                return httpx.Response(403 if self.deny else 404, json={"data": None})
            self.posts.append(("DELETE " + path, {}))
            vmid = int(found.group(2))
            self.snapshots[vmid] = [s for s in self.snapshots.get(vmid, []) if s["name"] != found.group(3)]
            return ok(f"UPID:pve1:{len(self.posts):08X}:task")
        if request.method == "POST":
            if self.deny:
                return httpx.Response(403, json={"data": None})
            self.posts.append((path, {k: v[0] for k, v in parse_qs(request.content.decode()).items()}))
            found = re.fullmatch(r"/nodes/pve1/(lxc|qemu)/(\d+)/(status/(start|shutdown|reboot|stop)|snapshot)", path)
            if not found:
                return httpx.Response(501, json={"message": "nicht nachgestellt"})
            vmid = int(found.group(2))
            if found.group(3) == "snapshot":
                name = self.posts[-1][1]["snapname"]
                if any(s["name"] == name for s in self.snapshots.get(vmid, [])):
                    return httpx.Response(400, json={"data": None, "message": "snapshot name already used"})
                self.snapshots.setdefault(vmid, []).append({"name": name, "snaptime": self.clock,
                                                            "description": self.posts[-1][1].get("description", "")})
            else:
                guest = next(g for g in self.guests if g["vmid"] == vmid)
                guest["status"] = "running" if found.group(4) in ("start", "reboot") else "stopped"
            return ok(f"UPID:pve1:{len(self.posts):08X}:task")
        if path == "/cluster/status":
            return ok([{"type": "cluster", "name": "lab"}, {"type": "node", "name": "pve1", "ip": "10.0.0.2"}])
        if path == "/cluster/resources":
            return ok(self.guests)
        if path == "/access/permissions":
            return ok({request.url.params["path"]: self.privileges})
        found = re.fullmatch(r"/nodes/pve1/(lxc|qemu)/(\d+)/(status/current|snapshot)", path)
        if found:
            vmid = int(found.group(2))
            if found.group(3) == "snapshot":
                return ok(self.snapshots.get(vmid, []) + [{"name": "current", "description": "You are here!"}])
            guest = next(g for g in self.guests if g["vmid"] == vmid)
            return ok({"status": guest["status"], "uptime": 3700 if guest["status"] == "running" else 0})
        if re.fullmatch(r"/nodes/pve1/tasks/[^/]+/status", path):
            return ok(self.task)
        return httpx.Response(404)


@pytest.fixture
def pve(monkeypatch):
    fake = FakeProxmox()
    source_id = models.create_source(kind="proxmox", label="keller", url="https://pve.invalid:8006", username="hub@pve!hub",
                                     secret=settings.encrypt_secret("geheim"), verify_tls=0, enabled=1)
    monkeypatch.setattr(proxmox_actions, "build_source_adapter", lambda row: ProxmoxAdapter(
        row, client=httpx.Client(base_url="https://pve.invalid:8006", transport=httpx.MockTransport(fake.handle))))
    monkeypatch.setattr(proxmox_actions, "WAIT_SECONDS", 0)            # Tests warten nicht auf Aufgaben
    monkeypatch.setattr(proxmox_actions, "SNAPSHOT_WAIT_SECONDS", 0)
    fake.source_id = source_id
    return fake


def _host(name="host.web.int.example.invalid", address="10.0.0.20", **options):
    return make_entry(type="host", name=name, target_address=address, target_port=None, scheme=None,
                      options=json.dumps(options) if options else None)


def test_view_shows_guest_state_snapshots_and_fitting_actions(pve):
    settings.set("host_prefix", "host.")
    web = _host()
    data = proxmox_actions.view(web)
    assert data["guest"]["label"] == "LXC 105 „web“ auf pve1" and data["guest"]["status_label"] == "läuft"
    assert [a["id"] for a in data["actions"] if a["fits"]] == ["shutdown", "reboot", "stop"]
    assert data["snapshots"] == [{"name": "alt", "description": "vor dem Umbau", "time": 1700000000, "ram": False}]
    assert data["missing"] == [] and data["commands"] == [] and proxmox_actions.link(web)["state"] == "ok"

    # über die VM-ID aus der Übernahme, auch wenn der Name nicht passt; ausgeschalteter Gast
    win = _host("anders.int.example.invalid", "10.0.0.99", source_id=pve.source_id, source_ref="200")
    data = proxmox_actions.view(win)
    assert data["guest"]["type"] == "qemu" and [a["id"] for a in data["actions"] if a["fits"]] == ["start"]
    assert proxmox_actions.link(win) == {"state": "warn", "title": "VM 200 „win“ auf pve1 — aus"}

    # der Proxmox-Host selbst und fremde Maschinen: kein Gast, keine Knöpfe
    node = _host("pve1.int.example.invalid", "10.0.0.2")
    assert proxmox_actions.view(node)["guest"] is None and proxmox_actions.link(node)["state"] == "none"
    assert proxmox_actions.view(_host("fremd.int.example.invalid", "10.9.9.9"))["guest"] is None
    assert pve.posts == []                                            # bis hierher wurde nur gelesen


def test_missing_rights_disable_buttons_and_name_the_commands(pve):
    settings.set("host_prefix", "host.")
    pve.privileges = {"VM.Audit": 1}
    data = proxmox_actions.view(_host())
    assert data["missing"] == ["VM.PowerMgmt", "VM.Snapshot"] and data["can_snapshot"] is False
    assert not any(a["allowed"] for a in data["actions"])
    assert "pveum acl modify /vms --tokens 'hub@pve!hub' --users 'hub@pve' --roles PVEAuditor,HubGuestControl" in data["commands"][1]["command"]
    assert "VM.Backup" in data["commands"][0]["command"]          # sonst verlöre die Backup-Überwachung ihre Sicht auf /vms


def test_actions_run_as_tasks_and_report_their_outcome(pve):
    settings.set("host_prefix", "host.")
    web = _host()
    done = proxmox_actions.run(web, "shutdown")
    assert done["done"] is True and done["text"] == "LXC 105 „web“ auf pve1 heruntergefahren."
    assert pve.posts == [("/nodes/pve1/lxc/105/status/shutdown", {})]
    assert proxmox_actions.view(web)["guest"]["status"] == "stopped"

    pve.task = {"status": "running"}
    still = proxmox_actions.run(web, "start")
    assert still["done"] is None and "läuft noch" in still["text"]

    pve.task = {"status": "stopped", "exitstatus": "command 'lxc-stop' failed: exit code 1"}
    with pytest.raises(proxmox_actions.ActionError, match="lxc-stop"):
        proxmox_actions.run(web, "stop")
    pve.deny = True
    with pytest.raises(proxmox_actions.ActionError, match="fehlt das Recht"):
        proxmox_actions.run(web, "reboot")
    with pytest.raises(proxmox_actions.ActionError, match="Unbekannte Aktion"):
        proxmox_actions.run(web, "destroy")
    with pytest.raises(proxmox_actions.ActionError, match="keinen Gast"):
        proxmox_actions.run(_host("fremd.int.example.invalid", "10.9.9.9"), "start")


def test_snapshots_get_a_valid_name(pve):
    settings.set("host_prefix", "host.")
    web = _host()
    named = proxmox_actions.snapshot(web, "vor dem Umbau 2", "Beschreibung")
    assert named["name"] == "vor-dem-Umbau-2" and named["done"] is True
    assert pve.posts[-1] == ("/nodes/pve1/lxc/105/snapshot", {"snapname": "vor-dem-Umbau-2", "description": "Beschreibung"})
    auto = proxmox_actions.snapshot(web)
    assert re.fullmatch(r"hub-\d{8}-\d{6}", auto["name"])
    with pytest.raises(proxmox_actions.ActionError, match="mit einem Buchstaben"):
        proxmox_actions.snapshot(web, "2024")
    with pytest.raises(proxmox_actions.ActionError, match="already used"):
        proxmox_actions.snapshot(web, "alt")
    assert sorted(s["name"] for s in proxmox_actions.view(web)["snapshots"]) == sorted(["alt", "vor-dem-Umbau-2", auto["name"]])


def test_tab_routes_and_snapshot_before_package_update(pve, monkeypatch, capsys):
    started = []
    monkeypatch.setattr("app.main.ansible.submit", lambda run_id: started.append(run_id))
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("host_prefix", "host.")
        web = _host()
        service = make_entry()
        tab = client.get(f"/entries/{web['id']}/tab/proxmox")
        acted = client.post(f"/entries/{web['id']}/proxmox/action", data={"action": "reboot"}, follow_redirects=False)
        bad = client.post(f"/entries/{web['id']}/proxmox/action", data={"action": "loeschen"}, follow_redirects=False)
        snap = client.post(f"/entries/{web['id']}/proxmox/snapshot", data={"name": "", "description": "von Hand"}, follow_redirects=False)
        wrong = client.post(f"/entries/{service['id']}/proxmox/action", data={"action": "stop"}, follow_redirects=False)
        links = client.get(f"/entries/{web['id']}/links").json()

        credential = models.create_ansible_credential(label="root", kind="password", username="root",
                                                      secret=settings.encrypt_secret("pw"), become_method="sudo")
        models.set_hardware_cache(web["id"], "success", {"kind": "lxc"})
        offered = main_module._tab_updates(web)["snapshot_possible"]
        before = len(pve.posts)
        with_snapshot = client.post(f"/entries/{web['id']}/updates/packages",
                                    data={"credential_id": str(credential), "snapshot": "on"}, follow_redirects=False)
        after_ok = list(pve.posts[before:])
        pve.deny = True
        refused = client.post(f"/entries/{web['id']}/updates/packages",
                              data={"credential_id": str(credential), "snapshot": "on"}, follow_redirects=False)

    assert tab.status_code == 200 and "LXC-Container" in tab.text and "VM-ID 105" in tab.text and "Herunterfahren" in tab.text
    assert 'value="start"' not in tab.text and 'value="shutdown"' in tab.text    # nur was zum Zustand passt
    assert "msg=" in acted.headers["location"] and acted.headers["location"].endswith("#proxmox")
    assert "error=" in bad.headers["location"] and "msg=" in snap.headers["location"]
    assert wrong.headers["location"] == "/" and links["proxmox"]["state"] == "ok"
    assert offered is True
    assert len(after_ok) == 1 and after_ok[0][0].endswith("/snapshot") and after_ok[0][1]["snapname"].startswith("vor-update-")
    assert with_snapshot.headers["location"].startswith("/ansible/runs/") and len(started) == 1
    assert "Snapshot+ist+gescheitert" in refused.headers["location"] and len(started) == 1     # ohne Snapshot kein Update
    events = [a["event"] for a in models.list_audit(category="sources")]
    assert {"gast_reboot", "gast_aktion_fehlgeschlagen", "snapshot_angelegt"} <= set(events)
