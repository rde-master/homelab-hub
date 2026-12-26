"""Proxmox-VE-Quelladapter.

Authentifizierung über API-Token (`Authorization: PVEAPIToken=user@realm!tokenid=secret`),
bewusst statt Ticket+CSRF — das Token braucht keine Erneuerung und keinen
CSRF-Schutz. `username` speichert `user@realm!tokenid`, `secret` das Token selbst.

Gelesen wird überall; **geschrieben** nur an drei Stellen: Gäste starten,
herunterfahren, neu starten, stoppen und Snapshots anlegen auf Klick
(`guest_action`, `create_snapshot`, siehe app/proxmox_actions.py), die
Snapshot-Zeitpläne, die Snapshots anlegen und ihre eigenen alten wieder
löschen (`create_snapshot`, `delete_snapshot`, siehe app/snapshots.py), und
der Container-Assistent, der einen neuen LXC-Container anlegt (`create_lxc`,
siehe app/provision.py).

Bei VMs liefert nur der laufende QEMU-Guest-Agent eine IP. Ist er nicht
verfügbar, bleibt `ip` leer statt eines Fehlers — das ist der erwartete
Normalfall bei vielen VMs, kein Grund, die ganze Quelle als kaputt zu
behandeln.
"""
from __future__ import annotations

import re
from typing import Any, Optional

import httpx

from app.sources.base import Candidate, SourceAdapter, SourceError
from app import progress


def _parse_net0(net0: str) -> tuple[Optional[str], Optional[str]]:
    """Parst z.B. 'name=eth0,bridge=vmbr0,hwaddr=AA:BB:...,ip=10.0.0.5/24,ip6=...'."""
    fields = {}
    for part in net0.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            fields[k] = v
    ip = fields.get("ip")
    if ip and ip != "dhcp":
        ip = ip.split("/")[0]
    else:
        ip = None
    return ip, fields.get("hwaddr")


class ProxmoxAdapter(SourceAdapter):
    kind = "proxmox"

    def __init__(self, source_row: dict, client: Optional[httpx.Client] = None):
        super().__init__(source_row)
        self._client = client or httpx.Client(base_url=self.url, verify=self.verify_tls, timeout=10.0,
                                              event_hooks=progress.http_hooks(source_row.get("label") or "Proxmox"))

    def close(self) -> None:
        self._client.close()

    def _headers(self) -> dict:
        return {"Authorization": f"PVEAPIToken={self.username}={self.secret}"}

    def _get(self, path: str) -> Any:
        try:
            resp = self._client.get(path, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SourceError(f"Proxmox {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code >= 400:
            raise SourceError(f"Proxmox {self.label}: {path} -> {resp.status_code}")
        return resp.json().get("data")

    def _post(self, path: str, data: Optional[dict] = None) -> Any:
        try:
            resp = self._client.post(path, headers=self._headers(), data=data or {})
        except httpx.HTTPError as exc:
            raise SourceError(f"Proxmox {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code in (401, 403):
            raise SourceError(f"Proxmox {self.label}: dem API-Token fehlt das Recht dafür ({resp.status_code})")
        if resp.status_code >= 400:
            try:
                body = resp.json()
                detail = "; ".join(f"{k}: {v}" for k, v in (body.get("errors") or {}).items()) or str(body.get("message") or "")
            except ValueError:
                detail = ""
            detail = detail.strip() or resp.reason_phrase
            raise SourceError(f"Proxmox {self.label}: abgelehnt ({resp.status_code}{': ' + detail[:200] if detail else ''})")
        return resp.json().get("data")

    # --- Gäste steuern (app/proxmox_actions.py) -------------------------------------------

    GUEST_ACTIONS = ("start", "shutdown", "reboot", "stop")

    def guest_status(self, node: str, vmid: int, gtype: str) -> dict:
        return self._get(f"/api2/json/nodes/{node}/{gtype}/{vmid}/status/current") or {}

    def guest_action(self, node: str, vmid: int, gtype: str, action: str) -> Optional[str]:
        """Gast starten, herunterfahren, neu starten oder stoppen. Zurück: Kennung der Aufgabe (UPID)."""
        if action not in self.GUEST_ACTIONS or gtype not in ("lxc", "qemu"):
            raise SourceError(f"Proxmox {self.label}: unbekannte Aktion")
        return self._post(f"/api2/json/nodes/{node}/{gtype}/{int(vmid)}/status/{action}")

    def guest_snapshots(self, node: str, vmid: int, gtype: str) -> list[dict]:
        """Snapshots des Gasts, neueste zuerst (ohne den Eintrag „current“)."""
        rows = [r for r in (self._get(f"/api2/json/nodes/{node}/{gtype}/{int(vmid)}/snapshot") or []) if r.get("name") != "current"]
        return sorted(rows, key=lambda r: r.get("snaptime") or 0, reverse=True)

    def create_snapshot(self, node: str, vmid: int, gtype: str, name: str, description: str = "") -> Optional[str]:
        if gtype not in ("lxc", "qemu"):
            raise SourceError(f"Proxmox {self.label}: unbekannte Art von Gast")
        data = {"snapname": name}
        if description:
            data["description"] = description
        return self._post(f"/api2/json/nodes/{node}/{gtype}/{int(vmid)}/snapshot", data)

    def delete_snapshot(self, node: str, vmid: int, gtype: str, name: str) -> Optional[str]:
        """Snapshot löschen — nur für die Aufbewahrung der Zeitpläne (app/snapshots.py), die
        ausschließlich ihre eigenen Snapshots abräumt."""
        if gtype not in ("lxc", "qemu"):
            raise SourceError(f"Proxmox {self.label}: unbekannte Art von Gast")
        path = f"/api2/json/nodes/{node}/{gtype}/{int(vmid)}/snapshot/{name}"
        try:
            resp = self._client.delete(path, headers=self._headers())
        except httpx.HTTPError as exc:
            raise SourceError(f"Proxmox {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code in (401, 403):
            raise SourceError(f"Proxmox {self.label}: dem API-Token fehlt das Recht dafür ({resp.status_code})")
        if resp.status_code >= 400:
            raise SourceError(f"Proxmox {self.label}: Snapshot {name} nicht gelöscht ({resp.status_code})")
        return resp.json().get("data")

    # --- Neuer LXC-Container (app/provision.py) ---------------------------------------------

    def storages(self, node: str) -> list[dict]:
        """Aktive Storages des Knotens mit Inhaltsarten (`content` als Liste) und freiem Platz."""
        rows = self._get(f"/api2/json/nodes/{node}/storage?enabled=1") or []
        return [{**r, "content": [c for c in str(r.get("content") or "").split(",") if c]}
                for r in rows if r.get("active", 1)]

    def templates(self, node: str, storage: str) -> list[dict]:
        """Vorhandene LXC-Templates (vztmpl) eines Storages."""
        return self._get(f"/api2/json/nodes/{node}/storage/{storage}/content?content=vztmpl") or []

    def bridges(self, node: str) -> list[str]:
        rows = self._get(f"/api2/json/nodes/{node}/network?type=any_bridge") or []
        return sorted(str(r.get("iface")) for r in rows if r.get("iface"))

    def next_vmid(self) -> int:
        return int(self._get("/api2/json/cluster/nextid"))

    def permissions(self, path: str) -> Optional[dict]:
        """Rechte des Tokens auf einem Pfad (z.B. /vms) — `None`, wenn Proxmox sie nicht verrät."""
        try:
            data = self._get(f"/api2/json/access/permissions?path={path}")
        except SourceError:
            return None
        found = data.get(path) if isinstance(data, dict) else None
        return found if isinstance(found, dict) else None

    def create_lxc(self, node: str, params: dict) -> Optional[str]:
        """Neuen LXC-Container anlegen. Zurück: Kennung der Aufgabe (UPID)."""
        return self._post(f"/api2/json/nodes/{node}/lxc", params)

    def task_status(self, node: str, upid: str) -> dict:
        """Stand einer Aufgabe: {"status": running|stopped, "exitstatus": "OK" | Fehlertext}."""
        return self._get(f"/api2/json/nodes/{node}/tasks/{upid}/status") or {}

    def guest_privileges(self, vmid: int) -> Optional[dict]:
        """Rechte des Tokens auf dem Gast — `None`, wenn Proxmox sie nicht verrät."""
        try:
            data = self._get(f"/api2/json/access/permissions?path=/vms/{int(vmid)}")
        except SourceError:
            return None
        found = data.get(f"/vms/{int(vmid)}") if isinstance(data, dict) else None
        return found if isinstance(found, dict) else None

    def api(self, path: str) -> Any:
        """Lesender GET auf einen beliebigen API-Pfad unter /api2/json (für die
        Backup-Überwachung, siehe app/backup.py)."""
        return self._get(f"/api2/json{path}")

    def test_connection(self) -> tuple[bool, str]:
        try:
            self._get("/api2/json/version")
            return True, "ok"
        except SourceError as exc:
            return False, str(exc)

    # Was die Backup-Überwachung auf „/“ braucht (siehe app/backup.py, grant_commands)
    NEEDED_PRIVILEGES = ("Sys.Audit", "Datastore.Audit", "Datastore.AllocateSpace", "VM.Audit", "VM.Backup")

    def missing_privileges(self) -> Optional[list[str]]:
        """Rechte, die dem Token auf „/“ für die Backup-Überwachung fehlen — `None`,
        wenn Proxmox die eigenen Rechte nicht verrät (alte Version, Fehler)."""
        try:
            data = self._get("/api2/json/access/permissions?path=/")
        except SourceError:
            return None
        if not isinstance(data, dict):
            return None
        granted = data.get("/") if isinstance(data.get("/"), dict) else {}
        return [p for p in self.NEEDED_PRIVILEGES if not granted.get(p)]

    def list_nodes(self) -> list[str]:
        """Nur die Node-Namen — für die Diagnose, wenn `list_candidates()`
        leer bleibt: Proxmox liefert bei fehlenden Rechten auf
        `/nodes/{node}/lxc` bzw. `/qemu` stillschweigend eine leere Liste
        statt eines Fehlers. Sind Nodes sichtbar, aber keine Gäste, liegt
        es fast immer am Token (Privilege Separation / fehlende Rolle),
        nicht an einer falschen Adresse.
        """
        return [n["node"] for n in (self._get("/api2/json/nodes") or [])]

    def _lxc_network(self, node: str, vmid: int, status: str) -> tuple[Optional[str], Optional[str]]:
        if status == "running":
            try:
                interfaces = self._get(f"/api2/json/nodes/{node}/lxc/{vmid}/interfaces") or []
                for iface in interfaces:
                    if iface.get("name") == "lo":
                        continue
                    ip = iface.get("inet")
                    if ip:
                        return ip.split("/")[0], iface.get("hwaddr")
            except SourceError:
                pass
        try:
            config = self._get(f"/api2/json/nodes/{node}/lxc/{vmid}/config") or {}
        except SourceError:
            return None, None
        net0 = config.get("net0")
        if net0:
            return _parse_net0(net0)
        return None, None

    def _qemu_network(self, node: str, vmid: int, status: str) -> tuple[Optional[str], Optional[str]]:
        if status != "running":
            return None, None
        try:
            data = self._get(f"/api2/json/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces")
        except SourceError:
            return None, None
        for iface in (data or {}).get("result", []):
            if iface.get("name") in ("lo", None):
                continue
            for addr in iface.get("ip-addresses", []):
                if addr.get("ip-address-type") == "ipv4":
                    return addr.get("ip-address"), iface.get("hardware-address")
        return None, None

    def list_candidates(self) -> list[Candidate]:
        nodes = self._get("/api2/json/nodes") or []
        candidates: list[Candidate] = []

        for node_info in nodes:
            node = node_info["node"]

            for lxc in self._get(f"/api2/json/nodes/{node}/lxc") or []:
                vmid = lxc["vmid"]
                status = lxc.get("status", "unknown")
                ip, mac = self._lxc_network(node, vmid, status)
                candidates.append(Candidate(
                    name=lxc.get("name") or f"ct{vmid}",
                    group=node,
                    status=status,
                    ip=ip,
                    mac=mac,
                    note=f"Proxmox {self.label}: LXC {vmid} auf {node} ({status})",
                    ref=str(vmid),
                    extra={"type": "lxc", "vmid": vmid, "node": node},
                ))

            for qemu in self._get(f"/api2/json/nodes/{node}/qemu") or []:
                vmid = qemu["vmid"]
                status = qemu.get("status", "unknown")
                ip, mac = self._qemu_network(node, vmid, status)
                candidates.append(Candidate(
                    name=qemu.get("name") or f"vm{vmid}",
                    group=node,
                    status=status,
                    ip=ip,
                    mac=mac,
                    note=f"Proxmox {self.label}: VM {vmid} auf {node} ({status})",
                    ref=str(vmid),
                    extra={"type": "qemu", "vmid": vmid, "node": node},
                ))

        return candidates

    # --- Hardware & Ressourcen (Reiter „Hardware & Netz“) ---

    def cluster_guests(self) -> list[dict]:
        """Alle Gäste des Clusters in einem Aufruf (Name, VM-ID, Node, Typ, Status)."""
        return [g for g in (self._get("/api2/json/cluster/resources?type=vm") or []) if g.get("type") in ("lxc", "qemu")]

    def node_ips(self) -> dict[str, str]:
        """Node → IP aus /cluster/status (auch bei Einzel-Node ohne Cluster)."""
        result = {}
        try:
            for item in self._get("/api2/json/cluster/status") or []:
                if item.get("type") == "node" and item.get("ip"):
                    result[item["name"]] = item["ip"]
        except SourceError:
            pass
        return result

    def guest_interfaces(self, node: str, vmid: int, gtype: str) -> list[dict]:
        """IP-Adressen je Schnittstelle aus dem laufenden Gast (LXC direkt,
        VM nur mit QEMU-Guest-Agent). Leer, wenn nicht verfügbar."""
        try:
            if gtype == "lxc":
                return [{"name": i.get("name"), "mac": (i.get("hwaddr") or "").lower() or None,
                         "ipv4": [i["inet"].split("/")[0]] if i.get("inet") else [],
                         "ipv6": [i["inet6"].split("/")[0]] if i.get("inet6") else []}
                        for i in self._get(f"/api2/json/nodes/{node}/lxc/{vmid}/interfaces") or [] if i.get("name") != "lo"]
            data = self._get(f"/api2/json/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces") or {}
            return [{"name": i.get("name"), "mac": (i.get("hardware-address") or "").lower() or None,
                     "ipv4": [a["ip-address"] for a in i.get("ip-addresses", []) if a.get("ip-address-type") == "ipv4"],
                     "ipv6": [a["ip-address"] for a in i.get("ip-addresses", []) if a.get("ip-address-type") == "ipv6"]}
                    for i in data.get("result", []) if i.get("name") not in ("lo", None)]
        except SourceError:
            return []

    def guest_details(self, node: str, vmid: int, gtype: str) -> dict:
        base = f"/api2/json/nodes/{node}/{gtype}/{vmid}"
        config = self._get(f"{base}/config") or {}
        status = self._get(f"{base}/status/current") or {}
        details = {"node": node, "vmid": vmid, "type": gtype, "config": config, "status": status,
                   "disks": guest_disks(config), "nics": guest_nics(config), "os": None, "agent": False,
                   "passthrough": guest_passthrough(config, gtype)}
        if status.get("status") == "running":
            details["interfaces"] = self.guest_interfaces(node, vmid, gtype)
            if gtype == "qemu":
                try:
                    osinfo = (self._get(f"{base}/agent/get-osinfo") or {}).get("result") or {}
                    details["os"] = osinfo.get("pretty-name") or osinfo.get("name")
                    details["agent"] = True
                except SourceError:
                    pass
        else:
            details["interfaces"] = []
        if gtype == "lxc":
            details["os"] = config.get("ostype")
        return details

    def node_details(self, node: str) -> dict:
        """Status, Netzwerk, Festplatten (mit SMART), PCI- und USB-Geräte eines Nodes."""
        details = {"node": node, "status": {}, "network": [], "disks": [], "pci": [], "usb": [], "errors": []}
        for key, path in (("status", "status"), ("network", "network"), ("disks", "disks/list"),
                          ("pci", "hardware/pci"), ("usb", "hardware/usb")):
            try:
                details[key] = self._get(f"/api2/json/nodes/{node}/{path}") or details[key]
            except SourceError as exc:
                if key not in ("pci", "usb"):  # ältere Versionen/fehlendes Recht: nur Zusatzinfo
                    details["errors"].append(str(exc))
        for disk in details["disks"]:
            if disk.get("devpath"):
                try:
                    disk["smart"] = parse_smart(self._get(f"/api2/json/nodes/{node}/disks/smart?disk={disk['devpath']}") or {})
                except SourceError:
                    disk["smart"] = {}
        return details


# --- Hardware & Ressourcen ----------------------------------------------------------
# Für den Reiter „Hardware & Netz“: Gäste (LXC/VM) mit Konfiguration und
# Auslastung, Proxmox-Nodes mit CPU, Speicher, Festplatten und
# Netzwerkports. Alles nur lesend; Teilfehler (z.B. fehlendes Recht auf
# /disks/list oder kein Guest-Agent) lassen das Übrige stehen.

_DISK_KEY = re.compile(r"^(rootfs|mp\d+|scsi\d+|virtio\d+|sata\d+|ide\d+|efidisk\d+|tpmstate\d+)$")
_NET_KEY = re.compile(r"^net\d+$")
_NIC_MODELS = ("virtio", "e1000", "e1000e", "rtl8139", "vmxnet3", "ne2k_pci", "pcnet", "i82551", "i82557b", "i82559er")


def parse_options(value: str) -> dict:
    """„local-lvm:vm-101-disk-0,size=8G,ssd=1“ → {"_": "local-lvm:vm-101-disk-0", "size": "8G", "ssd": "1"}."""
    result: dict[str, str] = {}
    for i, part in enumerate(str(value).split(",")):
        if "=" in part:
            key, val = part.split("=", 1)
            result[key.strip()] = val.strip()
        elif i == 0:
            result["_"] = part.strip()
    return result


def guest_disks(config: dict) -> list[dict]:
    disks = []
    for key in sorted(config, key=lambda k: (k != "rootfs", k)):
        if not _DISK_KEY.match(key):
            continue
        opts = parse_options(config[key])
        if opts.get("media") == "cdrom" or opts.get("_", "").startswith("none"):
            continue
        volume = opts.get("_", "")
        disks.append({"key": key, "storage": volume.split(":")[0] if ":" in volume else volume,
                      "volume": volume, "size": opts.get("size"), "mount": opts.get("mp") or ("/" if key == "rootfs" else None),
                      "ssd": opts.get("ssd") == "1", "backup": opts.get("backup", "1") != "0"})
    return disks


def guest_nics(config: dict) -> list[dict]:
    nics = []
    for key in sorted(config):
        if not _NET_KEY.match(key):
            continue
        opts = parse_options(config[key])
        model = next((m for m in _NIC_MODELS if m in opts), None)
        nics.append({"key": key, "name": opts.get("name") or key, "bridge": opts.get("bridge"),
                     "mac": (opts.get("hwaddr") or (opts.get(model) if model else None) or "").lower() or None,
                     "model": model or opts.get("type"), "vlan": opts.get("tag"), "ip": opts.get("ip"),
                     "gateway": opts.get("gw"), "firewall": opts.get("firewall") == "1", "rate": opts.get("rate")})
    return nics


def parse_smart(data: dict) -> dict:
    """Temperatur und Betriebsstunden aus /disks/smart (SATA: Attribute,
    NVMe: Text)."""
    result: dict[str, Any] = {"health": data.get("health")}
    for attr in data.get("attributes") or []:
        name, raw = str(attr.get("name") or ""), str(attr.get("raw") or "")
        number = re.match(r"\s*(\d+)", raw.replace(",", ""))
        if not number:
            continue
        if name in ("Temperature_Celsius", "Airflow_Temperature_Cel") and "temperature" not in result:
            result["temperature"] = int(number.group(1))
        elif name == "Power_On_Hours":
            result["power_on_hours"] = int(number.group(1))
    text = str(data.get("text") or "")
    temp = re.search(r"^Temperature:\s+(\d+)\s+Celsius", text, re.M)
    hours = re.search(r"^Power On Hours:\s+([\d,.]+)", text, re.M)
    written = re.search(r"^Data Units Written:\s+[\d,.]+\s+\[([^\]]+)\]", text, re.M)
    if temp:
        result["temperature"] = int(temp.group(1))
    if hours:
        result["power_on_hours"] = int(re.sub(r"[,.]", "", hours.group(1)))
    if written:
        result["written"] = written.group(1)
    return result


def guest_passthrough(config: dict, gtype: str) -> list[dict]:
    """An den Gast durchgereichte Geräte: PCI (`hostpciN`, z.B. Grafikkarte),
    USB (`usbN`) bzw. bei LXC Gerätedateien (`devN`)."""
    found = []
    for key in sorted(config):
        value = str(config[key])
        if re.match(r"^hostpci\d+$", key):
            opts = parse_options(value)
            device = opts.get("_") or opts.get("host") or ""
            found.append({"key": key, "kind": "PCI", "device": device or None, "mapping": opts.get("mapping"),
                          "primary_gpu": opts.get("x-vga") == "1", "pcie": opts.get("pcie") == "1"})
        elif re.match(r"^usb\d+$", key) and gtype == "qemu":
            opts = parse_options(value)
            found.append({"key": key, "kind": "USB", "device": opts.get("host") or opts.get("_"), "mapping": opts.get("mapping")})
        elif re.match(r"^dev\d+$", key) and gtype == "lxc":
            found.append({"key": key, "kind": "Gerät", "device": parse_options(value).get("_") or value, "mapping": None})
    return found
