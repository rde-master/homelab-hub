"""Reiter „Hardware & Netz“: Erkennung der Art, Proxmox-Daten, Docker,
SSH-Fakten und der Weg im Netz (UniFi)."""
import json
import re
import stat

import httpx
from fastapi.testclient import TestClient

from app import ansible, hardware, models, network, settings
from app.main import app
from app.sources.proxmox import ProxmoxAdapter
from tests.test_dockhand_routes import _FakeDockhandClient


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


GiB = 1024 ** 3
PVE = {
    "/api2/json/cluster/status": [{"type": "cluster", "name": "lab"}, {"type": "node", "name": "pve1", "ip": "10.0.0.2"}],
    "/api2/json/cluster/resources": [
        {"type": "lxc", "vmid": 101, "name": "grafana", "node": "pve1", "status": "running"},
        {"type": "qemu", "vmid": 200, "name": "win11", "node": "pve1", "status": "running"},
        {"type": "storage", "storage": "local"},
    ],
    "/api2/json/nodes/pve1/lxc/101/config": {
        "hostname": "grafana", "cores": 2, "memory": 2048, "swap": 512, "ostype": "debian", "onboot": 1, "unprivileged": 1,
        "rootfs": "local-lvm:vm-101-disk-0,size=8G", "mp0": "tank:subvol-101-disk-1,mp=/data,size=100G",
        "net0": "name=eth0,bridge=vmbr0,hwaddr=BC:24:11:AA:BB:CC,ip=dhcp,tag=20,type=veth", "tags": "monitoring;prod"},
    "/api2/json/nodes/pve1/lxc/101/status/current": {"status": "running", "uptime": 90000, "cpu": 0.12, "maxmem": 2 * GiB,
                                                     "mem": GiB, "maxdisk": 8 * GiB, "disk": 3 * GiB, "netin": 5000, "netout": 7000},
    "/api2/json/nodes/pve1/lxc/101/interfaces": [{"name": "lo", "inet": "127.0.0.1/8"},
                                                 {"name": "eth0", "hwaddr": "bc:24:11:aa:bb:cc", "inet": "10.1.2.5/24"}],
    "/api2/json/nodes/pve1/qemu/200/config": {"name": "win11", "cores": 4, "sockets": 1, "memory": 8192, "cpu": "host",
                                             "scsi0": "local-lvm:vm-200-disk-0,size=64G,ssd=1", "ide2": "local:iso/win.iso,media=cdrom",
                                             "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr0", "bios": "ovmf",
                                             "hostpci0": "0000:01:00,pcie=1,x-vga=1", "usb0": "host=046d:c52b"},
    "/api2/json/nodes/pve1/qemu/200/status/current": {"status": "running", "maxmem": 8 * GiB, "mem": 5 * GiB, "cpu": 0.3},
    "/api2/json/nodes/pve1/qemu/200/agent/get-osinfo": {"result": {"pretty-name": "Windows 11 Pro"}},
    "/api2/json/nodes/pve1/qemu/200/agent/network-get-interfaces": {"result": [
        {"name": "Ethernet", "hardware-address": "bc:24:11:00:00:01",
         "ip-addresses": [{"ip-address-type": "ipv4", "ip-address": "10.1.2.9"}]}]},
    "/api2/json/nodes/pve1/status": {
        "cpuinfo": {"model": "Intel(R) Core(TM) i5-12600H", "sockets": 1, "cores": 12, "cpus": 16, "mhz": "2700.000"},
        "memory": {"total": 64 * GiB, "used": 20 * GiB}, "rootfs": {"total": 100 * GiB, "used": 10 * GiB},
        "pveversion": "pve-manager/9.0.3", "current-kernel": {"release": "6.14.8-2-pve"}, "uptime": 3_000_000,
        "cpu": 0.05, "loadavg": ["0.5", "0.4", "0.3"]},
    "/api2/json/nodes/pve1/network": [
        {"iface": "enp1s0", "type": "eth", "active": 1},
        {"iface": "vmbr0", "type": "bridge", "active": 1, "bridge_ports": "enp1s0", "cidr": "10.0.0.2/24", "gateway": "10.0.0.1"}],
    "/api2/json/nodes/pve1/hardware/pci": [
        {"id": "0000:00:02.0", "class": "0x030000", "vendor_name": "Intel Corporation", "device_name": "Alder Lake-P GT2", "iommugroup": 0},
        {"id": "0000:01:00.0", "class": "0x030000", "vendor_name": "NVIDIA Corporation", "device_name": "GA106 [GeForce RTX 3060]", "iommugroup": 12},
        {"id": "0000:03:00.0", "class": "0x020000", "vendor_name": "Intel Corporation", "device_name": "Ethernet Controller X710"},
        {"id": "0000:00:1f.0", "class": "0x060100", "vendor_name": "Intel Corporation", "device_name": "ISA bridge"}],
    "/api2/json/nodes/pve1/hardware/usb": [
        {"class": 9, "manufacturer": "Linux Foundation", "product": "3.0 root hub", "vendid": "1d6b", "prodid": "0003"},
        {"class": 0, "manufacturer": "Logitech", "product": "Unifying Receiver", "vendid": "046d", "prodid": "c52b", "speed": "12"}],
    "/api2/json/nodes/pve1/disks/smart": {"health": "PASSED", "type": "text",
                                          "text": "Temperature:   41 Celsius\nPower On Hours:   8,760\nData Units Written:  1,234 [6.32 TB]\n"},
    "/api2/json/nodes/pve1/disks/list": [
        {"devpath": "/dev/nvme0n1", "model": "Samsung 980 PRO", "type": "nvme", "size": 1000 * GiB, "health": "PASSED", "wearout": 97}],
}


class FakeProxmox:
    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in PVE:
            return httpx.Response(200, json={"data": PVE[path]})
        return httpx.Response(500, json={"data": None})


def _pve_source():
    sid = models.create_source(kind="proxmox", label="pve", url="https://pve.invalid:8006", username="root@pam!x",
                               secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
    return sid


def _patch_proxmox(monkeypatch):
    fake = FakeProxmox()
    monkeypatch.setattr("app.hardware.build_source_adapter", lambda row: ProxmoxAdapter(
        row, client=httpx.Client(base_url=row["url"], transport=httpx.MockTransport(fake.handle))))


SNAP = {
    "devices": [
        {"mac": "aa:00:00:00:00:01", "name": "Router", "ip": "10.0.0.1", "model": "UDM-Pro", "type": "udm", "online": True,
         "version": "4.1", "uplink_mac": None, "uplink_port": None, "own_port": None, "wireless_uplink": False,
         "ports": [{"idx": 9, "up": True, "speed": 10000, "name": "SFP+", "poe_power": 0, "uplink": False}]},
        {"mac": "aa:00:00:00:00:02", "name": "Switch Keller", "ip": "10.0.0.3", "model": "USW-24", "type": "usw", "online": True,
         "version": "7.0", "uplink_mac": "aa:00:00:00:00:01", "uplink_port": 9, "own_port": 25, "wireless_uplink": False,
         "ports": [{"idx": 5, "up": True, "speed": 2500, "name": "Port 5", "poe_power": 0, "uplink": False},
                   {"idx": 25, "up": True, "speed": 10000, "name": "SFP", "poe_power": 0, "uplink": True}]},
    ],
    "clients": [{"mac": "58:47:ca:00:00:01", "ip": "10.0.0.2", "name": "pve1", "wired": True,
                 "sw_mac": "aa:00:00:00:00:02", "sw_port": 5, "ap_mac": None}],
}


def _patch_unifi(monkeypatch):
    models.create_source(kind="unifi", label="unifi", url="https://unifi.invalid", username=None,
                         secret=settings.encrypt_secret("k"), verify_tls=0, enabled=1)
    monkeypatch.setattr(network, "snapshots", lambda sources: ([{**SNAP, "source": sources[0]}], []))


def _host(name, address, **opts):
    return models.get_entry(models.create_entry(type="host", name=name, enabled=1, explicit_dns=0, target_address=address,
                                                target_port=None, scheme=None, options=json.dumps(opts) if opts else None,
                                                note=None))


def test_lxc_with_node_and_network_path(monkeypatch):
    _pve_source()
    _patch_proxmox(monkeypatch)
    _patch_unifi(monkeypatch)
    entry = _host("host.grafana.home.lan", "10.1.2.5")

    hw = hardware.collect(entry)

    assert hw["kind"] == "lxc" and hardware.KIND_LABELS[hw["kind"]] == "LXC-Container auf Proxmox"
    g = hw["guest"]
    assert g["vcpus"] == 2 and g["memory_total"] == 2 * GiB and g["tags"] == ["monitoring", "prod"]
    assert [d["key"] for d in g["disks"]] == ["rootfs", "mp0"] and g["disks"][1]["mount"] == "/data"
    assert g["nics"][0]["ipv4"] == ["10.1.2.5"] and g["nics"][0]["vlan"] == "20"
    node = hw["node"]
    assert node["cpu_model"].startswith("Intel") and node["disks"][0]["model"] == "Samsung 980 PRO"
    assert node["bridges"]["vmbr0"]["ports"] == ["enp1s0"]
    kinds = [h["kind"] for h in hw["path"]]
    assert kinds == ["router", "switch", "node", "lxc"]
    assert hw["path"][1]["link"]["label"] == "Port 9 → 25 · 10 Gbit/s"     # Router-Port → Switch-Uplink
    assert hw["path"][2]["link"]["label"] == "Port 5 · 2,5 Gbit/s"           # Switch-Port → Proxmox-Host
    assert "NIC enp1s0" in hw["path"][2]["lines"] and "Bridge vmbr0" in hw["path"][2]["lines"]
    assert hw["path"][3]["link"]["label"] == "eth0 @ vmbr0 · VLAN 20"


def test_vm_found_by_ip_and_node_itself(monkeypatch):
    _pve_source()
    _patch_proxmox(monkeypatch)
    vm = hardware.collect(_host("windows.home.lan", "10.1.2.9"))
    node = hardware.collect(_host("pve1.home.lan", "10.0.0.2"))

    assert vm["kind"] == "qemu" and vm["guest"]["vmid"] == 200
    assert vm["guest"]["os"] == "Windows 11 Pro" and vm["guest"]["agent"] is True
    assert [d["key"] for d in vm["guest"]["disks"]] == ["scsi0"]                 # CD-Laufwerk ausgeblendet
    assert vm["guest"]["nics"][0]["model"] == "virtio" and vm["guest"]["nics"][0]["ipv4"] == ["10.1.2.9"]
    gpu = vm["guest"]["passthrough"][0]
    assert gpu["name"] == "NVIDIA Corporation GA106 [GeForce RTX 3060]" and gpu["primary_gpu"] and gpu["category"] == "Grafik"
    n = vm["node"]
    assert [p["category"] for p in n["pci"]] == ["Grafik", "Grafik", "Netzwerk"]           # Bridges ausgeblendet
    assert n["usb"] == [{"name": "Logitech Unifying Receiver", "id": "046d:c52b", "speed": "12"}]  # Hub ausgeblendet
    assert n["disks"][0]["temperature"] == 41 and n["disks"][0]["power_on_hours"] == 8760
    assert node["kind"] == "proxmox_node" and node["guest"] is None and node["node"]["cpu_threads"] == 16
    assert any("UniFi-Quelle" in n for n in node["notes"])


def test_bare_metal_server_and_docker_service(monkeypatch):
    fake = _FakeDockhandClient(environments=[{"id": 1, "name": "docker01", "host": "10.0.0.50"}],
                               containers_by_env={1: [{"id": "abc", "name": "grafana", "image": "grafana/grafana:11", "state": "running"}]},
                               inspect_by_id={"abc": {"Name": "/grafana", "Config": {"Image": "grafana/grafana:11"},
                                                      "State": {"Status": "running", "Health": {"Status": "healthy"}},
                                                      "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "Memory": GiB, "NanoCpus": 1_500_000_000},
                                                      "NetworkSettings": {"Networks": {"monitoring": {"IPAddress": "172.18.0.4"}},
                                                                          "Ports": {"3000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "3000"}]}},
                                                      "Mounts": [{"Type": "volume", "Name": "grafana-data", "Destination": "/var/lib/grafana"}]}})
    monkeypatch.setattr("app.hardware.build_dockhand_client", lambda row: fake)
    dh = models.create_dockhand_connection(label="dh", url="http://dh.invalid", secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
    host = _host("docker01.home.lan", "10.0.0.50", docker_connection_id=dh, docker_environment_id=1)
    service = models.get_entry(models.create_entry(
        type="service", name="grafana.home.lan", enabled=1, explicit_dns=0, target_address="10.0.0.50", target_port=3000,
        scheme="http", options=json.dumps({"dockhand_connection_id": dh, "dockhand_container_id": "abc"}), note=None))

    server = hardware.collect(host)
    docker = hardware.collect(service)

    assert server["kind"] == "server" and server["docker_containers"][0]["name"] == "grafana"
    assert docker["kind"] == "docker" and docker["host_entry_id"] == host["id"]
    c = docker["container"]
    assert c["cpu_limit"] == 1.5 and c["memory_limit"] == GiB and c["health"] == "healthy"
    assert c["networks"][0]["ip"] == "172.18.0.4" and c["ports"][0]["host"] == "3000"
    assert [h["kind"] for h in docker["path"]] == ["server", "docker", "service"]


def test_docker_service_is_found_by_name_after_the_container_was_recreated(monkeypatch):
    asked = []

    class _Counting(_FakeDockhandClient):
        def list_containers(self, env_id):
            asked.append(env_id)
            return super().list_containers(env_id)

    grafana = {"id": "neu", "name": "grafana", "image": "grafana/grafana:11", "state": "running"}
    fake = _Counting(environments=[{"id": 1, "name": "andere"}, {"id": 2, "name": "docker01", "host": "10.0.0.50"}],
                     containers_by_env={1: [{**grafana, "id": "fremd"}], 2: [grafana]},
                     inspect_by_id={"neu": {"Name": "/grafana", "Config": {"Image": "grafana/grafana:11"}, "State": {"Status": "running"}}})
    monkeypatch.setattr("app.hardware.build_dockhand_client", lambda row: fake)
    dh = models.create_dockhand_connection(label="dh", url="http://dh.invalid", secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
    service = models.get_entry(models.create_entry(
        type="service", name="grafana.home.lan", enabled=1, explicit_dns=0, target_address="10.0.0.50", target_port=3000,
        scheme="http", note=None, options=json.dumps({"dockhand_connection_id": dh, "dockhand_container_id": "alt",
                                                      "dockhand_container_name": "grafana", "dockhand_environment_id": 2})))

    docker = hardware.collect(service)

    assert docker["kind"] == "docker" and docker["container"]["environment"] == "docker01" and not docker["errors"]
    assert asked == [2]   # die gemerkte Umgebung zuerst — der gleichnamige Container der anderen wird gar nicht erst gefragt


def test_gather_facts_parses_minimal_callback(monkeypatch, tmp_path):
    facts = {"ansible_facts": {
        "ansible_system_vendor": "Intel Corporation", "ansible_product_name": "NUC12WSHi5", "ansible_processor": ["0", "GenuineIntel", "12th Gen Intel(R) Core(TM) i5-1240P"],
        "ansible_processor_count": 1, "ansible_processor_cores": 12, "ansible_processor_vcpus": 16, "ansible_memtotal_mb": 32000,
        "ansible_distribution": "Debian", "ansible_distribution_version": "13", "ansible_virtualization_role": "host",
        "ansible_devices": {"nvme0n1": {"model": "WD SN850", "size": "1.82 TB", "rotational": "0"}, "loop0": {"size": "0"}},
        "ansible_mounts": [{"mount": "/", "fstype": "ext4", "size_total": 100, "size_available": 40}],
        "ansible_interfaces": ["lo", "enp86s0", "veth123"], "ansible_enp86s0": {"macaddress": "48:21:0b:00:00:01", "active": True,
                                                                              "speed": 2500, "type": "ether", "ipv4": {"address": "10.0.0.60"}},
        "ansible_default_ipv4": {"address": "10.0.0.60", "gateway": "10.0.0.1"}}}
    script = tmp_path / "ansible"
    (tmp_path / "setup.txt").write_text("nuc.home.lan | SUCCESS => " + json.dumps(facts) + "\n")
    (tmp_path / "shell.txt").write_text("nuc.home.lan | CHANGED | rc=0 >>\n" + LSPCI_SAMPLE)
    script.write_text(f"#!/bin/sh\ncase \"$*\" in *setup*) cat {tmp_path}/setup.txt;; *) cat {tmp_path}/shell.txt;; esac\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ANSIBLE_BIN", str(script))
    cred = models.get_ansible_credential(models.create_ansible_credential(label="root", username="root",
                                                                          secret=settings.encrypt_secret("pw")))
    entry = _host("nuc.home.lan", "10.0.0.60")

    result = ansible.gather_facts(entry, cred)

    assert result["product"] == "NUC12WSHi5" and result["cpu_model"].startswith("12th Gen")
    assert [d["name"] for d in result["disks"]] == ["nvme0n1"]
    assert [i["name"] for i in result["interfaces"]] == ["enp86s0"] and result["interfaces"][0]["speed"] == 2500
    assert result["gpus"][0]["name"] == "NVIDIA GeForce RTX 3060" and result["memory_slots"] == 2
    assert result["memory_modules"] == [{"slot": "DIMM 0", "size": "16 GB", "type": "DDR5", "speed": "4800 MT/s",
                                         "manufacturer": "Crucial", "part": "CT16G48C40S5.M8A1", "form": "SODIMM"}]

    (tmp_path / "setup.txt").write_text("")
    script.write_text("#!/bin/sh\necho 'nuc.home.lan | UNREACHABLE! => {\"msg\": \"Failed to connect to the host via ssh: Permission denied\", \"unreachable\": true}'\n")
    try:
        ansible.gather_facts(entry, cred)
        assert False, "hätte AnsibleError werfen müssen"
    except ansible.AnsibleError as exc:
        assert "Permission denied" in str(exc)


def test_tab_reads_cache_only_and_refresh_is_manual(monkeypatch, capsys):
    monkeypatch.setattr(ansible._executor, "submit", lambda fn, *args: fn(*args))
    monkeypatch.setattr(ansible, "gather_facts", lambda entry, cred: {"vendor": "Dell Inc.", "product": "OptiPlex 7090",
                                                                       "board": "Dell Inc. 0X8DXD A00", "cpu_model": "i7-10700",
                                                                       "cpu_cores": 8, "cpu_threads": 16, "memory_mb": 32768,
                                                                       "interfaces": [], "disks": [], "mounts": [], "pci": [],
                                                                       "virtualization_role": "host"})
    calls = []
    monkeypatch.setattr("app.hardware.build_source_adapter", lambda row: calls.append(row) or (_ for _ in ()).throw(AssertionError("live")))
    with TestClient(app) as client:
        _login(client, capsys)
        _pve_source()
        cred = models.create_ansible_credential(label="root", username="root", secret=settings.encrypt_secret("pw"))
        host = _host("server.home.lan", "10.0.0.70")
        page = client.get(f"/entries/{host['id']}").text
        empty = client.get(f"/entries/{host['id']}/tab/hardware").text
        assert not calls  # Öffnen fragt nichts ab
        _patch_proxmox(monkeypatch)
        resp = client.post(f"/entries/{host['id']}/hardware/refresh", data={"credential_id": cred}, follow_redirects=False)
        monkeypatch.setattr("app.hardware.build_source_adapter", lambda row: (_ for _ in ()).throw(AssertionError("live")))
        cached = client.get(f"/entries/{host['id']}/tab/hardware").text
        again = client.get(f"/entries/{host['id']}/tab/hardware").text

    assert 'data-tab="hardware"' in page
    assert "Noch nicht ausgelesen" in empty and "Jetzt auslesen" in empty
    assert resp.headers["location"].endswith("#hardware")
    assert "Eigenständiger Server" in cached and "OptiPlex 7090" in cached and "0X8DXD" in cached and "32 GiB" in cached
    assert "Aktualisieren" in cached and cached == again
    assert models.get_hardware_cache(host["id"])["status"] == "success"


def test_refresh_failure_keeps_previous_state(monkeypatch):
    host = _host("server.home.lan", "10.0.0.70")
    models.set_hardware_cache(host["id"], "success", data={"kind": "server", "path": []})
    monkeypatch.setattr(hardware, "collect", lambda entry: (_ for _ in ()).throw(RuntimeError("kaputt")))
    hardware.refresh(host["id"])
    row = models.get_hardware_cache(host["id"])
    assert row["status"] == "failed" and "kaputt" in row["error"] and row["data"] == {"kind": "server", "path": []}


def test_parse_hardware_real_lxc_output():
    from pathlib import Path
    text = (Path(__file__).parent / "fixtures" / "hardware_script_lxc.txt").read_text()
    hw = ansible.parse_hardware(text)
    categories = [p["category"] for p in hw["pci"]]
    assert categories.count("Grafik") == 1 and categories.count("Netzwerk") == 5 and categories.count("Speicher-Controller") == 3
    assert {"sensor": "coretemp", "label": "Package id 0", "celsius": 87.0} in hw["temperatures"]
    assert [t["sensor"] for t in hw["temperatures"] if t["label"] == "Composite"] == ["nvme 1", "nvme 2", "nvme 3"]
    assert [d["name"] for d in hw["drives"]] == ["nvme0n1", "nvme2n1", "nvme1n1"]  # ZFS-Volumes ausgeblendet
    assert hw["memory_modules"] == [] and hw["usb"] == []


LSPCI_SAMPLE = """##lspci
00:02.0 "VGA compatible controller [0300]" "Intel Corporation [8086]" "Alder Lake-P GT2 [46a6]" -r0c -p00 "Intel Corporation [8086]" "Device [3024]"
01:00.0 "VGA compatible controller [0300]" "NVIDIA Corporation [10de]" "GA106 [GeForce RTX 3060] [2503]" -ra1 -p00 "Gigabyte [1458]" "Device [4074]"
00:1f.0 "ISA bridge [0601]" "Intel Corporation [8086]" "Device [5182]" -r01 -p00 "Intel Corporation [8086]" "Device [3024]"
##lsusb
Bus 001 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub
Bus 001 Device 003: ID 046d:c52b Logitech, Inc. Unifying Receiver
##dmidecode
# dmidecode 3.4
Handle 0x0010, DMI type 17, 92 bytes
Memory Device
\tSize: 16 GB
\tForm Factor: SODIMM
\tLocator: DIMM 0
\tType: DDR5
\tSpeed: 5600 MT/s
\tManufacturer: Crucial
\tPart Number: CT16G48C40S5.M8A1
\tConfigured Memory Speed: 4800 MT/s

Handle 0x0011, DMI type 17, 92 bytes
Memory Device
\tSize: No Module Installed
\tLocator: DIMM 1
##nvidia
NVIDIA GeForce RTX 3060, 12288, 550.54.14, 45, 3
##hwmon
##lsblk
{"blockdevices": [{"name": "nvme0n1", "model": "WD SN850", "size": "1.8T", "type": "disk", "tran": "nvme", "rota": false}]}
##end
"""


def test_parse_hardware_with_tools():
    hw = ansible.parse_hardware(LSPCI_SAMPLE)
    assert [(p["category"], p["vendor"], p["device"]) for p in hw["pci"]] == [
        ("Grafik", "Intel Corporation", "Alder Lake-P GT2"), ("Grafik", "NVIDIA Corporation", "GA106 [GeForce RTX 3060]")]
    assert hw["usb"] == [{"id": "046d:c52b", "name": "Logitech, Inc. Unifying Receiver"}]
    assert hw["gpus"] == [{"name": "NVIDIA GeForce RTX 3060", "memory_mb": "12288", "driver": "550.54.14",
                           "temperature": "45", "utilization": "3"}]
    assert hw["drives"][0]["transport"] == "nvme"


def test_tab_renders_full_facts(capsys):
    """Rendert den Reiter mit allen SSH-Angaben (PCI ohne Namen, RAM-Module, GPU, Temperaturen)."""
    from pathlib import Path
    real = ansible.parse_hardware((Path(__file__).parent / "fixtures" / "hardware_script_lxc.txt").read_text())
    tools = ansible.parse_hardware(LSPCI_SAMPLE)
    with TestClient(app) as client:
        _login(client, capsys)
        lxc = _host("lxc.home.lan", "10.0.0.81")
        bare = _host("bare.home.lan", "10.0.0.82")
        models.set_host_facts(lxc["id"], "success", facts={**real, "virtualization": "lxc", "virtualization_role": "guest"})
        models.set_host_facts(bare["id"], "success", facts={**tools, "board": "ASRock B550M Pro4", "virtualization_role": "host"})
        for e in (lxc, bare):
            models.set_hardware_cache(e["id"], "success", data={"kind": "server", "path": []})
        lxc_tab = client.get(f"/entries/{lxc['id']}/tab/hardware")
        bare_tab = client.get(f"/entries/{bare['id']}/tab/hardware")

    assert lxc_tab.status_code == 200 and "pciutils" in lxc_tab.text and "Package id 0" in lxc_tab.text
    assert "Prozessor, Geräte und Festplatten unten sind die des Hosts" in lxc_tab.text
    assert bare_tab.status_code == 200 and "ASRock B550M Pro4" in bare_tab.text and "CT16G48C40S5" in bare_tab.text
    assert "NVIDIA GeForce RTX 3060" in bare_tab.text and "pciutils" not in bare_tab.text
