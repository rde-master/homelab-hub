"""Hardware, Ressourcen und Netzwerk-Weg eines Eintrags (Reiter „Hardware & Netz“).

Jede Quelle liefert, was sie am zuverlässigsten weiß:

- **Proxmox-API** — für LXC/VM: zugewiesene Kerne, RAM, Disks,
  Netzwerkkarten (Bridge, VLAN, MAC), Auslastung, Betriebssystem; für den
  physischen Node: CPU-Modell, Speicher, echte Festplatten (Modell, Typ,
  Zustand) und Netzwerkports samt Bridges.
- **Dockhand** — für Docker-Container: Image, Status, Limits, Netzwerke,
  Ports, Volumes; dazu die Maschine, auf der Docker läuft.
- **Ansible-Fakten per SSH** (`setup`, auf Klick) — für Server ohne API
  (Bare Metal) die einzige Quelle; für alle anderen die Innenansicht
  (Betriebssystem, Belegung der Dateisysteme). In einem LXC sieht Ansible
  CPU-Modell und Festplatten des Hosts, das wird so gekennzeichnet.
- **UniFi** — der Weg im Netz: Router → Switch(es) mit Ports und
  Geschwindigkeit → Maschine.

**Zwischengespeichert:** Ausgelesen wird nur auf Klick (`refresh`, im
Hintergrund); der Stand liegt in `hardware_cache` (Proxmox, Dockhand,
UniFi-Weg) bzw. `host_facts` (SSH) und wird beim Öffnen des Reiters nur
gelesen (`view`).

Art des Eintrags: Proxmox-Gast gefunden → LXC bzw. VM; IP eines
Proxmox-Nodes → Proxmox-Host; Dienst mit Dockhand-Container → Docker;
sonst eigenständiger Server. Alles nur lesend; jede Quelle darf ausfallen,
ohne dass die anderen fehlen.
"""
from __future__ import annotations

from typing import Any, Optional

from app import ansible, audit, models, network, progress, settings, update_status
from app.ansible import pci_class
from app.dockhand import DockhandError, build_dockhand_client
from app.sources import SourceError, build_source_adapter

KIND_LABELS = {
    "lxc": "LXC-Container auf Proxmox",
    "qemu": "Virtuelle Maschine auf Proxmox",
    "proxmox_node": "Proxmox-Host (physischer Server)",
    "docker": "Docker-Container",
    "server": "Eigenständiger Server",
    "unknown": "Ohne eigene Adresse",
}
MAX_GUEST_SCAN = 80


def _opts(entry: dict) -> dict:
    import json
    raw = entry.get("options")
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}") or {}
    except ValueError:
        return {}


def _short_names(entry: dict) -> set[str]:
    name = entry["name"].lower()
    first = name.split(".")[0]
    names = {name, first}
    prefix = (settings.get("host_prefix") or "").lower()
    if prefix and name.startswith(prefix):
        names.add(name[len(prefix):].split(".")[0])
    if first.startswith(("host-", "srv-")):
        names.add(first.split("-", 1)[1])
    return names


def host_entry_for_service(entry: dict) -> Optional[dict]:
    """Maschine, auf der ein Dienst läuft (gleiche Ziel-Adresse)."""
    address = str(entry.get("target_address") or "").lower()
    if not address:
        return None
    for host in models.list_entries(type_="host"):
        if address in (str(host["target_address"]).lower(), host["name"].lower()):
            return host
    return None


# --- Proxmox ---------------------------------------------------------------------------

def _find_guest(adapter, entry: dict, opts: dict, source_id: int) -> Optional[dict]:
    """Gast zum Eintrag: VM-ID aus der Übernahme, sonst Name, sonst IP/MAC."""
    guests = adapter.cluster_guests()
    if opts.get("source_id") == source_id and str(opts.get("source_ref") or "").isdigit():
        vmid = int(opts["source_ref"])
        found = next((g for g in guests if int(g.get("vmid", -1)) == vmid), None)
        if found:
            return found
    names = _short_names(entry)
    found = next((g for g in guests if str(g.get("name") or "").lower() in names), None)
    if found:
        return found
    address = str(entry.get("target_address") or "")
    if not address:
        return None
    node_filter = opts.get("proxmox_node") if opts.get("proxmox_source_id") == source_id else None
    candidates = [g for g in guests if g.get("status") == "running" and (not node_filter or g.get("node") == node_filter)]
    for guest in candidates[:MAX_GUEST_SCAN]:
        for iface in adapter.guest_interfaces(guest["node"], int(guest["vmid"]), guest["type"]):
            if address in iface["ipv4"] or address in iface["ipv6"]:
                return guest
    return None


def _node_view(details: dict, node_ip: Optional[str]) -> dict:
    status = details.get("status") or {}
    cpu = status.get("cpuinfo") or {}
    memory = status.get("memory") or {}
    rootfs = status.get("rootfs") or {}
    nics = []
    bridges = {}
    for iface in sorted(details.get("network") or [], key=lambda i: (i.get("type") != "eth", i.get("iface") or "")):
        kind = iface.get("type")
        if kind not in ("eth", "bond", "bridge", "vlan", "OVSBridge", "OVSPort", "OVSBond"):
            continue
        item = {"name": iface.get("iface"), "type": kind, "active": bool(iface.get("active")),
                "address": iface.get("cidr") or iface.get("address"), "gateway": iface.get("gateway"),
                "ports": (iface.get("bridge_ports") or iface.get("slaves") or "").split(), "comment": iface.get("comments")}
        nics.append(item)
        if kind in ("bridge", "OVSBridge"):
            bridges[item["name"]] = item
    disks = [{"device": d.get("devpath"), "model": d.get("model"), "type": d.get("type"), "size": d.get("size"),
              "health": d.get("health"), "wearout": d.get("wearout"), "serial": d.get("serial"), "used": d.get("used"),
              "temperature": (d.get("smart") or {}).get("temperature"),
              "power_on_hours": (d.get("smart") or {}).get("power_on_hours"), "written": (d.get("smart") or {}).get("written")}
             for d in details.get("disks") or []]
    pci = []
    for dev in details.get("pci") or []:
        category = pci_class(str(dev.get("class") or ""))
        if category:
            pci.append({"slot": dev.get("id"), "category": category, "vendor": dev.get("vendor_name") or dev.get("vendor"),
                        "device": dev.get("device_name") or dev.get("device"),
                        "subsystem": dev.get("subsystem_device_name") if dev.get("subsystem_device_name") not in (None, "Device") else None,
                        "iommu": dev.get("iommugroup")})
    usb = [{"name": " ".join(x for x in (u.get("manufacturer"), u.get("product")) if x) or f"{u.get('vendid')}:{u.get('prodid')}",
            "id": f"{u.get('vendid')}:{u.get('prodid')}", "speed": u.get("speed")}
           for u in details.get("usb") or [] if str(u.get("class")) != "9"]  # 9 = Hub
    boot = status.get("boot-info") or {}
    return {
        "name": details["node"], "ip": node_ip, "cpu_model": cpu.get("model"), "cpu_sockets": cpu.get("sockets"),
        "cpu_cores": cpu.get("cores"), "cpu_threads": cpu.get("cpus"), "cpu_mhz": cpu.get("mhz"),
        "cpu_usage": status.get("cpu"), "loadavg": status.get("loadavg"),
        "memory_total": memory.get("total"), "memory_used": memory.get("used"),
        "rootfs_total": rootfs.get("total"), "rootfs_used": rootfs.get("used"),
        "kernel": (status.get("current-kernel") or {}).get("release") or status.get("kversion"),
        "pve": status.get("pveversion"), "uptime": status.get("uptime"),
        "nics": nics, "bridges": bridges, "disks": disks, "errors": details.get("errors") or [],
        "pci": pci, "usb": usb, "boot_mode": {"efi": "UEFI", "legacy-bios": "BIOS (Legacy)"}.get(boot.get("mode"), boot.get("mode")),
        "secure_boot": bool(boot.get("secureboot")),
    }


def _guest_view(details: dict) -> dict:
    config, status = details["config"], details["status"]
    gtype = details["type"]
    cores = config.get("cores") or (1 if gtype == "lxc" else 1)
    sockets = config.get("sockets") or 1
    ips = {i["name"]: i for i in details.get("interfaces") or []}
    nics = []
    for nic in details["nics"]:
        live = ips.get(nic["name"]) or next((i for i in ips.values() if nic["mac"] and i["mac"] == nic["mac"]), None)
        nics.append({**nic, "ipv4": (live or {}).get("ipv4") or ([nic["ip"].split("/")[0]] if nic.get("ip") and nic["ip"] != "dhcp" else []),
                     "dhcp": nic.get("ip") == "dhcp"})
    return {
        "type": gtype, "vmid": details["vmid"], "node": details["node"], "name": config.get("hostname") or config.get("name"),
        "status": status.get("status"), "uptime": status.get("uptime"), "cpu_usage": status.get("cpu"),
        "vcpus": (cores * sockets) if gtype == "qemu" else cores, "cpu_type": config.get("cpu"),
        "cpu_limit": config.get("cpulimit"), "memory_total": status.get("maxmem"), "memory_used": status.get("mem"),
        "swap": config.get("swap"), "disk_total": status.get("maxdisk"), "disk_used": status.get("disk") or None,
        "netin": status.get("netin"), "netout": status.get("netout"),
        "disks": details["disks"], "nics": nics, "os": details.get("os"), "agent": details.get("agent"),
        "onboot": str(config.get("onboot", "0")) == "1", "unprivileged": str(config.get("unprivileged", "0")) == "1",
        "tags": [t for t in str(config.get("tags") or "").replace(",", ";").split(";") if t],
        "description": config.get("description"),
        "features": config.get("features"), "bios": config.get("bios"), "machine": config.get("machine"),
        "passthrough": details.get("passthrough") or [],
    }


def _name_passthrough(guest: dict, node: dict) -> None:
    """Durchgereichte PCI-Geräte mit den Namen aus der PCI-Liste des Hosts benennen."""
    for item in guest["passthrough"]:
        if item["kind"] != "PCI" or not item.get("device"):
            continue
        slot = item["device"].lower()
        slot = slot if slot.count(":") >= 2 else f"0000:{slot}"
        match = next((p for p in node["pci"] if str(p["slot"]).lower().startswith(slot)), None)
        if match:
            item["name"] = f"{match['vendor']} {match['device']}"
            item["category"] = match["category"]


def _proxmox(entry: dict, opts: dict, result: dict) -> None:
    address = str(entry.get("target_address") or "")
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        adapter = build_source_adapter(source)
        try:
            node_ips = adapter.node_ips()
            node_for_ip = next((n for n, ip in node_ips.items() if address and ip == address), None)
            if node_for_ip and entry["type"] == "host":
                result["kind"] = "proxmox_node"
                result["node"] = _node_view(adapter.node_details(node_for_ip), node_ips.get(node_for_ip))
                result["node"]["source"] = source["label"]
                return
            guest = _find_guest(adapter, entry, opts, source["id"])
            if guest:
                details = adapter.guest_details(guest["node"], int(guest["vmid"]), guest["type"])
                result["kind"] = guest["type"]
                result["guest"] = _guest_view(details)
                result["guest"]["source"] = source["label"]
                result["node"] = _node_view(adapter.node_details(guest["node"]), node_ips.get(guest["node"]))
                result["node"]["source"] = source["label"]
                _name_passthrough(result["guest"], result["node"])
                return
        except SourceError as exc:
            result["errors"].append(str(exc))
        finally:
            adapter.close()


# --- Docker ----------------------------------------------------------------------------

def _container_view(inspect: dict, container: dict, env: dict, connection: dict) -> dict:
    state = inspect.get("State") or {}
    host_config = inspect.get("HostConfig") or {}
    config = inspect.get("Config") or {}
    networks = (inspect.get("NetworkSettings") or {}).get("Networks") or {}
    ports = []
    for container_port, bindings in ((inspect.get("NetworkSettings") or {}).get("Ports") or {}).items():
        for b in bindings or []:
            ports.append({"host": b.get("HostPort"), "host_ip": b.get("HostIp"), "container": container_port})
        if not bindings:
            ports.append({"host": None, "host_ip": None, "container": container_port})
    nano = host_config.get("NanoCpus") or 0
    return {
        "name": (inspect.get("Name") or container.get("name") or "").lstrip("/"), "id": (inspect.get("Id") or container.get("id") or "")[:12],
        "image": config.get("Image") or container.get("image"), "status": state.get("Status") or container.get("state"),
        "health": (state.get("Health") or {}).get("Status"), "started": state.get("StartedAt"),
        "restart": (host_config.get("RestartPolicy") or {}).get("Name"),
        "cpu_limit": nano / 1e9 if nano else None, "memory_limit": host_config.get("Memory") or None,
        "network_mode": host_config.get("NetworkMode"),
        "networks": [{"name": n, "ip": v.get("IPAddress"), "mac": v.get("MacAddress"), "gateway": v.get("Gateway")}
                     for n, v in networks.items()],
        "ports": ports,
        "mounts": [{"type": m.get("Type"), "source": m.get("Source") or m.get("Name"), "target": m.get("Destination"),
                    "rw": m.get("RW", True)} for m in inspect.get("Mounts") or []],
        "environment": env.get("name"), "env_host": env.get("host") or env.get("publicIp"), "connection": connection["label"],
    }


def _docker(entry: dict, opts: dict, result: dict) -> None:
    link = update_status.options_link(opts)
    if not link:
        return
    connection = models.get_dockhand_connection(link["connection"])
    if not connection or not connection["enabled"]:
        return
    client = build_dockhand_client(connection)
    try:
        environments = client.list_environments()
        # erst die gemerkte Umgebung (dort trägt der Container seinen Namen), dann — für alte
        # Verknüpfungen und umbenannte Container — alle übrigen über die ID
        environments.sort(key=lambda env: env["id"] != link["environment"])
        for env in environments:
            found = update_status.pick(link, [(env["id"], client.list_containers(env["id"]))])
            if found:
                container = found[1]
                result["container"] = _container_view(client.inspect_container(container["id"], env["id"]), container, env, connection)
                result["kind"] = "docker"
                return
        result["errors"].append("Der verknüpfte Docker-Container wurde in Dockhand nicht gefunden.")
    except DockhandError as exc:
        result["errors"].append(str(exc))
    finally:
        client.close()


def _docker_host(opts: dict, result: dict) -> None:
    """Container auf einer Maschine mit verknüpftem Dockhand-Environment."""
    connection_id, env_id = opts.get("docker_connection_id"), opts.get("docker_environment_id")
    if not connection_id or env_id is None:
        return
    connection = models.get_dockhand_connection(int(connection_id))
    if not connection or not connection["enabled"]:
        return
    client = build_dockhand_client(connection)
    try:
        result["docker_containers"] = sorted(
            ({"name": c.get("name"), "image": c.get("image"), "state": c.get("state")} for c in client.list_containers(int(env_id))),
            key=lambda c: (c["state"] != "running", c["name"] or ""))
    except DockhandError as exc:
        result["errors"].append(str(exc))
    finally:
        client.close()


# --- Netzwerk-Weg ------------------------------------------------------------------------

def _speed_label(mbit: Optional[int]) -> Optional[str]:
    if not mbit:
        return None
    return f"{mbit / 1000:g} Gbit/s".replace(".", ",") if mbit >= 1000 else f"{mbit} Mbit/s"


def _link(port_from=None, port_to=None, speed=None, wireless=False, label=None) -> dict:
    parts = []
    if wireless:
        parts.append("WLAN")
    if port_from:
        parts.append(f"Port {port_from}" + (f" → {port_to}" if port_to else ""))
    elif port_to:
        parts.append(f"→ Port {port_to}")
    if label:
        parts.append(label)
    if speed:
        parts.append(_speed_label(speed))
    return {"label": " · ".join(p for p in parts if p), "speed": speed, "wireless": wireless}


def _physical_nic(result: dict) -> Optional[dict]:
    """Netzwerkkarte des physischen Hosts, über die der Eintrag ins Netz geht."""
    node, guest, facts = result.get("node"), result.get("guest"), (result.get("facts") or {}).get("facts") or {}
    if node:
        bridge_name = (guest["nics"][0]["bridge"] if guest and guest["nics"] else None)
        bridge = node["bridges"].get(bridge_name) if bridge_name else None
        if not bridge and not guest:
            bridge = next((b for b in node["bridges"].values() if b["address"]), None)
        physical = [p for p in (bridge["ports"] if bridge else []) if p]
        return {"bridge": bridge["name"] if bridge else bridge_name, "ports": physical,
                "address": bridge["address"] if bridge else None}
    for iface in facts.get("interfaces") or []:
        if facts.get("default_ipv4") and iface.get("ipv4") == facts["default_ipv4"]:
            return {"name": iface["name"], "speed": iface.get("speed"), "mac": iface.get("mac"),
                    "ports": iface.get("bridge_ports") or []}
    return None


def network_path(entry: dict, result: dict) -> list[dict]:
    """Hops vom Router bis zum Eintrag, je mit der Verbindung zum vorherigen."""
    sources = models.list_sources(kind="unifi", enabled_only=True)
    hops: list[dict] = []
    net = None
    if sources:
        snaps, errors = network.snapshots(sources)
        result["errors"] += errors
        net = network.Network(snaps) if snaps else None
    node, guest, container = result.get("node"), result.get("guest"), result.get("container")
    host_entry = result.get("host_entry") or entry
    ips = [ip for ip in (str(host_entry.get("target_address") or ""), node["ip"] if node else None) if ip]
    located = None
    if net:
        for ip in ips:
            located = net.locate(ip, host_entry["name"])
            if located:
                break
    if located:
        chain = net.chain_to_gateway(located["device"]["mac"])
        previous = None
        for step in chain:
            d = step["device"]
            hops.append({
                "kind": "router" if step["is_gateway"] else ("ap" if d["type"] == "uap" else "switch"),
                "icon": "waypoints" if step["is_gateway"] else ("wifi" if d["type"] == "uap" else "network"),
                "title": d["name"], "subtitle": step["type_label"] + (f" · {d['model']}" if d["model"] else ""),
                "lines": [x for x in (d["ip"], f"Firmware {d['version']}" if d["version"] else None) if x],
                "link": _link(previous["port_down"], step["port_up"], previous["speed_down"], step["wireless_up"]) if previous else None,
            })
            previous = step
        attach = _link(located["port"], None, net.port_speed(located["device"]["mac"], located["port"]),
                       not located["wired"], f"über {located['via']}" if located.get("via") and not node else None)
    else:
        attach = None
        if net:
            result["notes"].append("UniFi kennt die Adresse dieser Maschine nicht — der Weg im Netz endet hier.")
        elif not sources:
            result["notes"].append("Für den Weg im Netz (Router → Switch → Port) eine UniFi-Quelle anlegen.")
    nic = _physical_nic(result)
    if node:
        lines = [x for x in (node["ip"], f"NIC {', '.join(nic['ports'])}" if nic and nic["ports"] else None,
                             f"Bridge {nic['bridge']}" if nic and nic.get("bridge") else None) if x]
        hops.append({"kind": "node", "icon": "server", "title": node["name"], "subtitle": "Proxmox-Host",
                     "lines": lines + ([node["cpu_model"]] if node.get("cpu_model") else []), "link": attach,
                     "entry": None if result["kind"] != "proxmox_node" else entry})
        attach = None
    if guest:
        first = guest["nics"][0] if guest["nics"] else {}
        hops.append({
            "kind": guest["type"], "icon": "container" if guest["type"] == "lxc" else "server",
            "title": guest["name"] or host_entry["name"], "subtitle": f"{'LXC' if guest['type'] == 'lxc' else 'VM'} {guest['vmid']}",
            "lines": [x for x in (", ".join(first.get("ipv4") or []) or None, f"MAC {first['mac']}" if first.get("mac") else None) if x],
            "link": _link(label=" · ".join(x for x in (f"{first.get('name') or 'net0'} @ {first['bridge']}" if first.get("bridge") else None,
                                                       f"VLAN {first['vlan']}" if first.get("vlan") else None) if x)),
            "entry": host_entry})
    elif not node and (result["kind"] in ("server", "docker") or result.get("host_entry")):
        facts = (result.get("facts") or {}).get("facts") or {}
        hops.append({
            "kind": "server", "icon": "server", "title": host_entry["name"],
            "subtitle": " ".join(x for x in (facts.get("vendor"), facts.get("product")) if x and x not in ("To Be Filled By O.E.M.", "Default string")) or "Server",
            "lines": [x for x in (host_entry.get("target_address"), f"NIC {nic['name']}" if nic and nic.get("name") else None) if x],
            "link": attach if attach else (_link(label=_speed_label(nic["speed"])) if nic and nic.get("speed") else None),
            "entry": host_entry})
    if container:
        net0 = container["networks"][0] if container["networks"] else {}
        published = [p for p in container["ports"] if p["host"]]
        hops.append({
            "kind": "docker", "icon": "container", "title": container["name"], "subtitle": "Docker-Container",
            "lines": [x for x in (container["image"], f"{net0.get('name')} · {net0.get('ip')}" if net0.get("ip") else net0.get("name")) if x],
            "link": _link(label=", ".join(f"{p['host']}→{p['container']}" for p in published[:3]) or container.get("network_mode")),
            "entry": None})
    if entry["type"] == "service":
        port = entry.get("target_port")
        hops.append({
            "kind": "service", "icon": "globe", "title": entry["name"], "subtitle": "Dienst",
            "lines": [x for x in (f"{entry.get('scheme') or 'http'}://{entry.get('target_address') or entry['name']}{(':' + str(port)) if port else ''}",) if x],
            "link": _link(label=f"Port {port}" if port else None), "entry": None})
    return hops


# --- Zusammenführen -----------------------------------------------------------------------

def collect(entry: dict) -> dict:
    """Liest alle Quellen außer SSH neu und gibt einen speicherbaren Stand
    zurück (Einträge nur als ID). SSH-Fakten fließen aus `host_facts` ein
    (Netzwerkkarte des Servers im Weg)."""
    opts = _opts(entry)
    result: dict[str, Any] = {"kind": "server", "guest": None, "node": None, "container": None, "docker_containers": None,
                              "host_entry": None, "errors": [], "notes": [], "facts": None, "machine_kind": None}
    target = entry
    if entry["type"] == "service":
        _docker(entry, opts, result)
        host = host_entry_for_service(entry)
        if host:
            result["host_entry"] = host
            target = host
            if result["kind"] != "docker":
                result["kind"] = "service"
    if target["type"] == "host":
        target_opts = _opts(target)
        machine: dict[str, Any] = {"kind": "server", "guest": None, "node": None, "errors": result["errors"]}
        _proxmox(target, target_opts, machine)
        result["guest"], result["node"] = machine["guest"], machine["node"]
        result["machine_kind"] = machine["kind"]
        if entry["type"] == "host":
            result["kind"] = machine["kind"]
        _docker_host(target_opts, result)
        result["facts"] = models.get_host_facts(target["id"])
    if not str(target.get("target_address") or "").strip() and entry["type"] == "host" and not result["guest"]:
        result["kind"] = "unknown" if not entry.get("external") else "server"
    path = network_path(entry, result)
    for hop in path:
        hop["entry_id"] = (hop.pop("entry", None) or {}).get("id")
    host = result.pop("host_entry")
    result.pop("facts")
    return {**result, "path": path, "host_entry_id": host["id"] if host else None,
            "facts_target_id": target["id"] if target["type"] == "host" else None}


def refresh(entry_id: int, credential_id: Optional[int] = None, tracker: Optional[progress.Tracker] = None) -> None:
    """Hintergrundauftrag „Jetzt auslesen“: zuerst SSH (falls Zugangsdaten
    gewählt), dann alle übrigen Quellen; Ergebnis in die Datenbank.
    `tracker`: der Fortschritt, den der Browser mitführt (app/progress.py)."""
    with progress.adopt(tracker):
        _refresh(entry_id, credential_id)


def _refresh(entry_id: int, credential_id: Optional[int] = None) -> None:
    entry = models.get_entry(entry_id)
    if not entry:
        return
    try:
        target = host_entry_for_service(entry) if entry["type"] == "service" else entry
        credential = models.get_ansible_credential(credential_id) if credential_id else None
        if credential and target:
            models.set_host_facts(target["id"], "running", credential_id=credential["id"])
            progress.phase(f"SSH: Hardware von {target['name']} auslesen", f"mit den Zugangsdaten „{credential['label']}“")
            try:
                with progress.step("Ansible sammelt die Fakten — wartet auf die Maschine"):
                    facts = ansible.gather_facts(target, credential)
                models.set_host_facts(target["id"], "success", credential_id=credential["id"], facts=facts)
            except ansible.AnsibleError as exc:
                models.set_host_facts(target["id"], "failed", credential_id=credential["id"], error=str(exc))
                progress.fail(str(exc))
        progress.phase("Proxmox, Dockhand und UniFi nach dieser Maschine fragen")
        data = collect(entry)
        for problem in data.get("errors") or []:
            progress.note(str(problem), state="error")
        progress.phase("Stand speichern")
        models.set_hardware_cache(entry_id, "success", data=data)
        audit.log("entries", "hardware_ausgelesen", name=entry["name"], ssh=bool(credential))
    except Exception as exc:  # der Stand muss immer aus „running“ herauskommen
        models.set_hardware_cache(entry_id, "failed", error=f"{type(exc).__name__}: {exc}")
        progress.fail(f"{type(exc).__name__}: {exc}")


def view(entry: dict) -> dict:
    """Gespeicherter Stand für den Reiter — fragt keine externe Quelle ab."""
    cache = models.get_hardware_cache(entry["id"])
    data = dict((cache or {}).get("data") or {})
    host = models.get_entry(data["host_entry_id"]) if data.get("host_entry_id") else (
        host_entry_for_service(entry) if entry["type"] == "service" else None)
    target = host if entry["type"] == "service" else entry
    if target and target["type"] != "host":
        target = None
    facts = models.get_host_facts(target["id"]) if target else None
    kind = data.get("kind")
    return {
        **{"guest": None, "node": None, "container": None, "docker_containers": None, "errors": [], "notes": [], "path": []},
        **data,
        "cache": cache, "loaded": bool(data), "running": bool(cache and cache["status"] == "running") or bool(facts and facts["status"] == "running"),
        "host_entry": host, "facts": facts, "facts_target": target,
        "kind_label": KIND_LABELS.get(kind, "Dienst") if kind else None,
        "machine_label": KIND_LABELS.get(data.get("machine_kind") or "", None),
        "credentials": models.list_ansible_credentials(),
    }
