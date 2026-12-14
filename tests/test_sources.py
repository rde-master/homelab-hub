import respx
from httpx import Response

from app import models, settings
from app.sources.proxmox import ProxmoxAdapter
from app.sources.unifi import UnifiAdapter

from .conftest import make_target  # noqa: F401  (kept for parity with other test modules)


PROXMOX_BASE = "http://proxmox.invalid:8006"
UNIFI_BASE = "https://unifi.invalid"


def make_source(kind, label="s", url=None, username="admin", secret="pw", verify_tls=0):
    default_url = PROXMOX_BASE if kind == "proxmox" else UNIFI_BASE
    sid = models.create_source(
        kind=kind, label=label, url=url or default_url, username=username,
        secret=settings.encrypt_secret(secret), verify_tls=verify_tls, enabled=1,
    )
    return models.get_source(sid)


@respx.mock
def test_proxmox_running_lxc_uses_interfaces_endpoint():
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes").mock(
        return_value=Response(200, json={"data": [{"node": "pve1"}]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/lxc").mock(
        return_value=Response(200, json={"data": [{"vmid": 101, "name": "nas", "status": "running"}]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/lxc/101/interfaces").mock(
        return_value=Response(200, json={"data": [
            {"name": "lo", "inet": "127.0.0.1/8"},
            {"name": "eth0", "inet": "10.0.0.20/24", "hwaddr": "aa:bb:cc:dd:ee:ff"},
        ]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/qemu").mock(return_value=Response(200, json={"data": []}))

    source = make_source("proxmox")
    adapter = ProxmoxAdapter(source)
    candidates = adapter.list_candidates()

    assert len(candidates) == 1
    c = candidates[0]
    assert c.name == "nas"
    assert c.ip == "10.0.0.20"
    assert c.mac == "aa:bb:cc:dd:ee:ff"
    assert c.group == "pve1"
    assert c.extra["type"] == "lxc"


@respx.mock
def test_proxmox_stopped_lxc_falls_back_to_config_net0():
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes").mock(
        return_value=Response(200, json={"data": [{"node": "pve1"}]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/lxc").mock(
        return_value=Response(200, json={"data": [{"vmid": 102, "name": "backup", "status": "stopped"}]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/lxc/102/config").mock(
        return_value=Response(200, json={"data": {
            "net0": "name=eth0,bridge=vmbr0,hwaddr=11:22:33:44:55:66,ip=10.0.0.30/24,ip6=auto"
        }})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/qemu").mock(return_value=Response(200, json={"data": []}))

    source = make_source("proxmox")
    adapter = ProxmoxAdapter(source)
    candidates = adapter.list_candidates()

    assert len(candidates) == 1
    assert candidates[0].ip == "10.0.0.30"
    assert candidates[0].mac == "11:22:33:44:55:66"


@respx.mock
def test_proxmox_qemu_with_guest_agent_reports_ip():
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes").mock(
        return_value=Response(200, json={"data": [{"node": "pve1"}]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/lxc").mock(return_value=Response(200, json={"data": []}))
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/qemu").mock(
        return_value=Response(200, json={"data": [{"vmid": 201, "name": "win10", "status": "running"}]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/qemu/201/agent/network-get-interfaces").mock(
        return_value=Response(200, json={"data": {"result": [
            {"name": "lo", "ip-addresses": [{"ip-address": "127.0.0.1", "ip-address-type": "ipv4"}]},
            {"name": "eth0", "hardware-address": "de:ad:be:ef:00:01",
             "ip-addresses": [{"ip-address": "10.0.0.40", "ip-address-type": "ipv4"}]},
        ]}})
    )

    source = make_source("proxmox")
    adapter = ProxmoxAdapter(source)
    candidates = adapter.list_candidates()

    assert len(candidates) == 1
    assert candidates[0].ip == "10.0.0.40"
    assert candidates[0].mac == "de:ad:be:ef:00:01"


@respx.mock
def test_proxmox_qemu_without_guest_agent_has_no_ip_but_no_crash():
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes").mock(
        return_value=Response(200, json={"data": [{"node": "pve1"}]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/lxc").mock(return_value=Response(200, json={"data": []}))
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/qemu").mock(
        return_value=Response(200, json={"data": [{"vmid": 202, "name": "no-agent", "status": "running"}]})
    )
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes/pve1/qemu/202/agent/network-get-interfaces").mock(
        return_value=Response(500, json={"data": None})
    )

    source = make_source("proxmox")
    adapter = ProxmoxAdapter(source)
    candidates = adapter.list_candidates()

    assert len(candidates) == 1
    assert candidates[0].ip is None
    assert candidates[0].name == "no-agent"


UNIFI_API = f"{UNIFI_BASE}/proxy/network/integration/v1"


@respx.mock
def test_unifi_uses_api_key_header_not_login():
    login_route = respx.post(f"{UNIFI_BASE}/api/auth/login")
    sites_route = respx.get(f"{UNIFI_API}/sites").mock(
        return_value=Response(200, json={"data": [{"id": "s1", "name": "Zuhause"}], "totalCount": 1})
    )
    respx.get(f"{UNIFI_API}/sites/s1/clients").mock(
        return_value=Response(200, json={"data": [
            {"macAddress": "aa:bb:cc:00:11:22", "ipAddress": "10.0.0.50", "name": "Laptop", "type": "WIRED"},
        ], "totalCount": 1})
    )

    source = make_source("unifi", secret="my-api-key")
    adapter = UnifiAdapter(source)
    candidates = adapter.list_candidates()

    assert not login_route.called
    request = sites_route.calls.last.request
    assert request.headers["x-api-key"] == "my-api-key"
    assert len(candidates) == 1
    c = candidates[0]
    assert c.name == "Laptop"
    assert c.ip == "10.0.0.50"
    assert c.group == "Zuhause"
    assert c.status == "kabelgebunden"


@respx.mock
def test_unifi_invalid_api_key_reported_as_error():
    respx.get(f"{UNIFI_API}/sites").mock(return_value=Response(401, json={}))

    source = make_source("unifi")
    adapter = UnifiAdapter(source)
    ok, message = adapter.test_connection()

    assert ok is False
    assert "API-Key" in message


@respx.mock
def test_unifi_paginates_through_all_clients():
    respx.get(f"{UNIFI_API}/sites").mock(
        return_value=Response(200, json={"data": [{"id": "s1", "name": "Büro"}], "totalCount": 1})
    )
    page1 = [{"macAddress": f"aa:bb:cc:00:00:{i:02x}", "ipAddress": f"10.0.0.{i}", "name": f"c{i}", "type": "WIRED"}
             for i in range(200)]
    page2 = [{"macAddress": "aa:bb:cc:00:01:00", "ipAddress": "10.0.1.0", "name": "last", "type": "WIRELESS"}]
    respx.get(f"{UNIFI_API}/sites/s1/clients").mock(side_effect=[
        Response(200, json={"data": page1, "totalCount": 201}),
        Response(200, json={"data": page2, "totalCount": 201}),
    ])

    source = make_source("unifi")
    adapter = UnifiAdapter(source)
    candidates = adapter.list_candidates()

    assert len(candidates) == 201
    assert candidates[-1].name == "last"


@respx.mock
def test_proxmox_list_nodes_for_diagnostics():
    respx.get(f"{PROXMOX_BASE}/api2/json/nodes").mock(
        return_value=Response(200, json={"data": [{"node": "pve1"}, {"node": "pve2"}]})
    )
    source = make_source("proxmox")
    adapter = ProxmoxAdapter(source)

    assert adapter.list_nodes() == ["pve1", "pve2"]


@respx.mock
def test_unifi_client_without_name_falls_back_to_mac_based_name():
    respx.get(f"{UNIFI_API}/sites").mock(
        return_value=Response(200, json={"data": [{"id": "s1", "name": "default"}], "totalCount": 1})
    )
    respx.get(f"{UNIFI_API}/sites/s1/clients").mock(
        return_value=Response(200, json={"data": [
            {"macAddress": "aa:bb:cc:dd:ee:ff", "ipAddress": "10.0.0.52", "type": "WIRELESS"},
        ], "totalCount": 1})
    )

    source = make_source("unifi")
    adapter = UnifiAdapter(source)
    candidates = adapter.list_candidates()

    assert candidates[0].name == "client-ddeeff"


@respx.mock
def test_connection_test_names_missing_token_rights(capsys):
    import re

    from fastapi.testclient import TestClient

    from app.main import app

    source = make_source("proxmox")
    respx.get(f"{PROXMOX_BASE}/api2/json/version").mock(return_value=Response(200, json={"data": {"version": "8"}}))
    rights = respx.get(f"{PROXMOX_BASE}/api2/json/access/permissions").mock(
        return_value=Response(200, json={"data": {"/": {"Sys.Audit": 1, "VM.Audit": 1, "Datastore.Audit": 1}}}))

    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)})
        page = client.post(f"/sources/{source['id']}/test", follow_redirects=True).text
        assert "fehlen Rechte" in page and "Datastore.AllocateSpace, VM.Backup" in page and 'id="rechte" open' in page

        rights.mock(return_value=Response(200, json={"data": {"/": {p: 1 for p in (
            "Sys.Audit", "VM.Audit", "Datastore.Audit", "Datastore.AllocateSpace", "VM.Backup")}}}))
        assert "alle Rechte für die Backup-Überwachung" in client.post(f"/sources/{source['id']}/test", follow_redirects=True).text

        # alte Proxmox-Version ohne diese Abfrage: Test bleibt einfach „ok“
        rights.mock(return_value=Response(501))
        assert "fehlen Rechte" not in client.post(f"/sources/{source['id']}/test", follow_redirects=True).text
