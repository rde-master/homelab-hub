"""Container-Assistent: neuen LXC-Container auf Proxmox anlegen und einrichten.

Der Assistent (Seite /lxc/new) sammelt Ziel (Proxmox-Quelle und Knoten),
Template, Ressourcen (aus frei anlegbaren Profilen, Tabelle lxc_profiles),
Netzwerk und Zugang. Die IP-Adresse kommt bevorzugt aus den Vormerkungen der
IP-Verwaltung (app/ipam.py); Präfix, Gateway und VLAN stammen aus ihrer
Kategorie. Danach läuft ein Auftrag (Tabelle provision_jobs) Schritt für
Schritt im Hintergrund:

1. Prüfen — Adresse, VM-ID und Name noch frei
2. Container anlegen (Proxmox-API, unprivilegiert; mit Docker „nesting“)
3. Starten
4. Eintrag im Hub — Maschine mit der IP, verknüpft mit dem Gast; eine
   Vormerkung auf der Adresse ist damit eingelöst
5. Root-SSH freischalten — nur mit Passwort-Zugangsdaten (Debian erlaubt
   root standardmäßig nur per Schlüssel), über `pct exec` auf dem Knoten
6. SSH & Python — wartet auf SSH, installiert Python für Ansible
7. Docker installieren, 8. Dockhand verbinden (Hawser)
9. Uptime-Kuma-Monitor (Ping auf den Namen)

Schlägt ein Schritt fehl, bleiben die übrigen aus; der Container bleibt
stehen (nie automatisch löschen) — das Protokoll sagt, wie es weitergeht.
Zugangsdaten stehen nie im Auftrag, nur ihre ID.
"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable, Optional

from app import ansible, audit, ipam, models, notify, settings, setup_actions, update_status
from app.sources import SourceError, build_source_adapter

CREATE_TIMEOUT = 900.0   # Template entpacken kann dauern
START_TIMEOUT = 120.0
SSH_TIMEOUT = 180.0
POLL_SECONDS = 2.0
BOOTSTRAP_PLAYBOOK = ansible.BUILTIN_PREFIX + "lxc_bootstrap.yml"
TRIGGER = "container-assistent"
_HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_BRIDGE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
_TEMPLATE = re.compile(r"^[A-Za-z0-9_.-]+:vztmpl/[^\s,]+$")

STEP_LABELS = {"check": "Prüfen", "create": "Container anlegen", "start": "Starten", "entry": "Eintrag im Hub",
               "rootssh": "Root-SSH freischalten", "ssh": "SSH & Python", "docker": "Docker installieren",
               "hawser": "Dockhand verbinden", "kuma": "Uptime-Kuma-Monitor"}
STEP_ICONS = {"check": "list-checks", "create": "box", "start": "power", "entry": "server", "rootssh": "key-round",
              "ssh": "terminal", "docker": "container", "hawser": "link", "kuma": "heart-pulse"}
STATUS_LABELS = {"pending": "wartet", "running": "läuft", "success": "erledigt", "failed": "fehlgeschlagen",
                 "aborted": "nicht ausgeführt", "skipped": "übersprungen"}
STATUS_VARIANT = {"pending": "neutral", "running": "info", "success": "success", "failed": "error",
                  "aborted": "neutral", "skipped": "neutral"}
LIMITS = {"cores": (1, 64), "memory": (64, 262144), "swap": (0, 65536), "disk": (1, 10000)}

# Rechte, die das Token zum Anlegen braucht (Pfad → Rechte), und die Befehle dafür.
NEEDED_VMS = ("VM.Allocate", "VM.Config.Disk", "VM.Config.CPU", "VM.Config.Memory", "VM.Config.Network",
              "VM.Config.Options", "VM.PowerMgmt")
NEEDED_STORAGE = ("Datastore.AllocateSpace",)

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="provision")


class ProvisionError(Exception):
    pass


def available() -> bool:
    return bool(models.list_sources(kind="proxmox", enabled_only=True))


def grant_commands(source: Optional[dict]) -> list[dict]:
    """Befehle für den Proxmox-Host, die dem Token das Anlegen von Containern erlauben.
    Wie bei den Gast-Aktionen: Rollen ergänzen, Leserechte (PVEAuditor) bleiben erhalten."""
    token = str((source or {}).get("username") or "").strip()
    if "!" not in token:
        token = "user@realm!tokenname"
    user, name = token.split("!", 1)
    who = f"--tokens '{token}' --users '{user}'"
    return [
        {"label": "1. Rollen anlegen", "note": "einmal je Proxmox — gibt es sie schon, meldet Proxmox das nur",
         "command": 'pveum role add HubGuestCreate --privs "VM.Allocate VM.Audit VM.Backup VM.PowerMgmt VM.Snapshot '
                    'VM.Config.Disk VM.Config.CPU VM.Config.Memory VM.Config.Network VM.Config.Options"\n'
                    'pveum role add HubStorageUse --privs "Datastore.Audit Datastore.AllocateSpace"'},
        {"label": "2. Rechte vergeben", "note": "Gäste, Storages und — ab Proxmox VE 8 — die Netzwerk-Bridges",
         "command": f"pveum acl modify /vms {who} --roles PVEAuditor,HubGuestCreate\n"
                    f"pveum acl modify /storage {who} --roles PVEAuditor,HubStorageUse\n"
                    f"pveum acl modify /sdn/zones {who} --roles PVEAuditor,PVESDNUser"},
        {"label": "3. Prüfen", "note": "in der Ausgabe müssen VM.Allocate und VM.Config.* stehen",
         "command": f"pveum user token permissions '{user}' '{name}' --path /vms"},
    ]


# --- Profile --------------------------------------------------------------------------

def validate_profile(form: Any) -> tuple[Optional[dict], Optional[str]]:
    name = str(form.get("name") or "").strip()
    if not name:
        return None, "Bitte einen Namen für das Profil angeben."
    fields: dict[str, Any] = {"name": name[:60], "note": str(form.get("note") or "").strip()[:200] or None}
    labels = {"cores": "Kerne", "memory": "RAM (MB)", "swap": "Swap (MB)", "disk": "Disk (GB)"}
    for key, (low, high) in LIMITS.items():
        raw = str(form.get(key) or "").strip()
        if not raw.isdigit() or not low <= int(raw) <= high:
            return None, f"{labels[key]}: bitte eine Zahl von {low} bis {high}."
        fields[key] = int(raw)
    return fields, None


# --- Auswahl für den Assistenten -------------------------------------------------------

def targets() -> list[dict]:
    """Proxmox-Quellen mit ihren Knoten (oder dem Fehler)."""
    out = []
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        adapter = build_source_adapter(source)
        try:
            out.append({"source": source, "nodes": adapter.list_nodes(), "error": None})
        except SourceError as exc:
            out.append({"source": source, "nodes": [], "error": str(exc)})
        finally:
            adapter.close()
    return out


def node_options(source_id: int, node: str) -> dict:
    """Storages, Templates, Bridges, nächste VM-ID und fehlende Rechte eines Knotens."""
    source = models.get_source(source_id)
    if not source or source["kind"] != "proxmox":
        raise ProvisionError("Proxmox-Quelle nicht gefunden.")
    adapter = build_source_adapter(source)
    try:
        storages = adapter.storages(node)
        rootfs = [{"id": s["storage"], "type": s.get("type"), "avail": s.get("avail"), "total": s.get("total")}
                  for s in storages if "rootdir" in s["content"]]
        templates = []
        for s in storages:
            if "vztmpl" in s["content"]:
                for t in adapter.templates(node, s["storage"]):
                    volid = str(t.get("volid") or "")
                    templates.append({"volid": volid, "name": volid.split("/")[-1], "size": t.get("size"),
                                      "storage": s["storage"]})
        templates.sort(key=lambda t: t["name"].lower())
        bridges = adapter.bridges(node)
        vmid = adapter.next_vmid()
        granted = adapter.permissions("/vms")
        missing = [p for p in NEEDED_VMS if granted is not None and not granted.get(p)]
        for s in rootfs:
            perms = adapter.permissions(f"/storage/{s['id']}")
            s["allowed"] = perms is None or all(perms.get(p) for p in NEEDED_STORAGE)
        if rootfs and not any(s["allowed"] for s in rootfs):
            missing += [p for p in NEEDED_STORAGE if p not in missing]
    except SourceError as exc:
        raise ProvisionError(str(exc)) from exc
    finally:
        adapter.close()
    return {"storages": rootfs, "templates": templates, "bridges": bridges, "vmid": vmid, "missing": missing,
            "commands": grant_commands(source) if missing else []}


def _category_net(cat: Optional[dict]) -> dict:
    if not cat:
        return {"category_id": None, "category": None, "prefix": None, "gateway": None, "vlan": None}
    net = ipaddress.ip_network(cat["network"], strict=False)
    return {"category_id": cat["id"], "category": cat["name"], "prefix": net.prefixlen,
            "gateway": cat.get("gateway"), "vlan": cat.get("vlan")}


def ip_choices(free_per_category: int = 6) -> dict:
    """Vorgemerkte Adressen (offen, einzeln) und je Kategorie die ersten freien — mit Netzdaten."""
    usage, _ = ipam.collect_usage(include_unifi=False)
    categories = models.list_ip_categories()
    planned = []
    for p in ipam.planned_list(usage, categories):
        if p["state"] in ("open", "overdue") and not p["address_end"] and ipam.parse_ip(p["address"]).version == 4:
            planned.append({"ip": p["address"], "label": p["label"], "note": p.get("note"), "planned_id": p["id"],
                            "type": p.get("planned_type"), **_category_net(p["category"])})
    free = []
    by_cat, _ = ipam.assign(categories, usage)
    for cat in categories:
        if ipaddress.ip_network(cat["network"], strict=False).version != 4:
            continue
        summary = ipam.summarize(cat, by_cat[cat["id"]], ipam.children_of(cat, categories))
        addresses: list[str] = []
        for block in summary["free_blocks"]:
            first = ipaddress.ip_address(block["start"])
            addresses += [str(first + i) for i in range(min(block["size"], free_per_category - len(addresses)))]
            if len(addresses) >= free_per_category:
                break
        if addresses:
            free.append({**_category_net(cat), "addresses": addresses, "free": summary["free"]})
    return {"planned": planned, "free": free}


# --- Prüfen -------------------------------------------------------------------------------

def _int(form: Any, key: str, default: Optional[int] = None) -> Optional[int]:
    raw = str(form.get(key) or "").strip()
    return int(raw) if raw.isdigit() else default


def validate(form: Any, full_name: str) -> tuple[Optional[dict], Optional[str]]:
    """Formular → Parameter des Auftrags (ohne Geheimnisse). `full_name` ist der fertige
    Name des Hub-Eintrags (mit Präfix und Zone, wie im Eintragsformular)."""
    source = models.get_source(_int(form, "source_id") or 0)
    if not source or source["kind"] != "proxmox" or not source["enabled"]:
        return None, "Bitte eine Proxmox-Quelle wählen."
    node = str(form.get("node") or "").strip()
    if not node or not re.fullmatch(r"[A-Za-z0-9_.-]+", node):
        return None, "Bitte einen Proxmox-Knoten wählen."
    hostname = str(form.get("hostname") or "").strip().lower()
    if not _HOSTNAME.fullmatch(hostname):
        return None, "Hostname: nur Kleinbuchstaben, Ziffern und „-“, höchstens 63 Zeichen, nicht mit „-“ am Rand."
    template = str(form.get("template") or "").strip()
    if not _TEMPLATE.fullmatch(template):
        return None, "Bitte ein Template wählen."
    storage = str(form.get("storage") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", storage):
        return None, "Bitte einen Storage für die Festplatte wählen."
    params: dict[str, Any] = {"source_id": source["id"], "source": source["label"], "node": node,
                              "hostname": hostname, "name": full_name, "template": template, "storage": storage}
    labels = {"cores": "Kerne", "memory": "RAM", "swap": "Swap", "disk": "Disk"}
    for key, (low, high) in LIMITS.items():
        value = _int(form, key)
        if value is None or not low <= value <= high:
            return None, f"{labels[key]}: bitte eine Zahl von {low} bis {high}."
        params[key] = value
    vmid = _int(form, "vmid")
    if str(form.get("vmid") or "").strip() and (vmid is None or not 100 <= vmid <= 999999999):
        return None, "VM-ID: eine Zahl ab 100 — oder leer lassen für die nächste freie."
    params["vmid"] = vmid
    bridge = str(form.get("bridge") or "vmbr0").strip()
    if not _BRIDGE.fullmatch(bridge):
        return None, "Bitte eine gültige Bridge angeben (z.B. vmbr0)."
    params["bridge"] = bridge

    after = {k: form.get(f"after_{k}") == "on" for k in ("entry", "ssh", "docker", "kuma")}
    if after["docker"]:
        after["ssh"] = True       # Docker braucht SSH und Python
    if after["docker"] or after["kuma"] or after["ssh"]:
        after["entry"] = True     # … und eine bekannte Maschine
    params["after"] = after
    params["onboot"] = form.get("onboot") == "on"
    params["keyctl"] = form.get("keyctl") == "on"

    ip_raw = str(form.get("ip") or "").strip() or str(form.get("ip_manual") or "").strip()
    if ip_raw == "dhcp":
        if any(after.values()):
            return None, ("Mit DHCP kennt der Hub die Adresse nicht — Eintrag, SSH, Docker und Monitor brauchen eine "
                          "feste IP. Bitte eine Adresse wählen oder die Schritte danach abwählen.")
        params.update(ip="dhcp", prefix=None, gateway=None, vlan=None, planned_id=None)
    else:
        ip = ipam.parse_ip(ip_raw)
        if ip is None or ip.version != 4:
            return None, "Bitte eine IPv4-Adresse wählen oder eingeben."
        prefix = _int(form, "prefix")
        if prefix is None or not 1 <= prefix <= 32:
            return None, "Präfix (z.B. 24) fehlt — die Adresse liegt in keiner Kategorie mit Netz."
        gateway_raw = str(form.get("gateway") or "").strip()
        gateway = ipam.parse_ip(gateway_raw) if gateway_raw else None
        if gateway_raw and (gateway is None or gateway.version != 4):
            return None, "Gateway muss eine IPv4-Adresse sein."
        if gateway is not None and gateway not in ipaddress.ip_network(f"{ip}/{prefix}", strict=False):
            return None, f"Gateway {gateway} liegt nicht im Netz {ipaddress.ip_network(f'{ip}/{prefix}', strict=False)}."
        vlan = _int(form, "vlan")
        if str(form.get("vlan") or "").strip() and (vlan is None or not 1 <= vlan <= 4094):
            return None, "VLAN: 1 bis 4094 oder leer."
        params.update(ip=str(ip), prefix=prefix, gateway=str(gateway) if gateway else None, vlan=vlan,
                      planned_id=_int(form, "planned_id"))

    credential = models.get_ansible_credential(_int(form, "credential_id") or 0)
    if not credential:
        return None, "Bitte Zugangsdaten für root wählen (Ansible → Zugangsdaten)."
    if credential["username"] != "root":
        return None, f"„{credential['label']}“ gilt für {credential['username']} — ein neuer Container kennt anfangs nur root."
    if credential["kind"] == "ssh_key" and not credential.get("public_key"):
        return None, f"Zu „{credential['label']}“ ist kein öffentlicher Schlüssel hinterlegt."
    if credential["kind"] != "ssh_key" and len(settings.decrypt_secret(credential["secret"]) or "") < 5:
        return None, "Proxmox verlangt für root ein Passwort mit mindestens 5 Zeichen."
    params["credential_id"] = credential["id"]
    params["credential_kind"] = credential["kind"]
    if after["ssh"] and credential["kind"] != "ssh_key":
        node_credential = models.get_ansible_credential(_int(form, "node_credential_id") or 0)
        if not node_credential:
            return None, ("Mit Passwort-Zugangsdaten muss der Hub root-SSH im Container über den Proxmox-Knoten "
                          "freischalten — bitte Zugangsdaten für den Knoten wählen.")
        params["node_credential_id"] = node_credential["id"]
    if after["docker"]:
        connection = models.get_dockhand_connection(_int(form, "dockhand_connection_id") or 0)
        if not connection:
            return None, "Für Docker + Dockhand bitte eine Dockhand-Verbindung wählen."
        params["dockhand_connection_id"] = connection["id"]
    if after["kuma"]:
        connection = models.get_uptimekuma_connection(_int(form, "kuma_connection_id") or 0)
        if not connection:
            return None, "Für den Monitor bitte eine Uptime-Kuma-Verbindung wählen."
        params["kuma_connection_id"] = connection["id"]
    if after["entry"] and models.get_entry_by_name(full_name):
        return None, f"Einen Eintrag „{full_name}“ gibt es schon — bitte einen anderen Hostnamen wählen."
    clash = _address_clash(params)
    if clash:
        return None, clash
    return params, None


def _address_clash(params: dict) -> Optional[str]:
    """Ist die Adresse noch frei — oder für genau diesen Container vorgemerkt?"""
    if params.get("ip") in (None, "dhcp"):
        return None
    usage, _ = ipam.collect_usage(include_unifi=False)
    ip = ipam.parse_ip(params["ip"])
    slot = usage.get((ip.version, int(ip)))
    if not slot:
        return None
    if slot["status"] == "used":
        return f"{ip} ist schon belegt: {slot['label']}"
    if slot["status"] == "reserved":
        return f"{ip} ist fest reserviert: {slot['label']}"
    if slot["status"] == "planned" and params.get("planned_id") not in {p["id"] for p in slot["planned"]}:
        return f"{ip} ist vorgemerkt für „{slot['planned'][0]['label']}“ — diese Vormerkung oben auswählen."
    return None


def plan_steps(params: dict) -> list[dict]:
    after = params.get("after") or {}
    ids = ["check", "create"]
    if params.get("start", True):
        ids.append("start")
    if after.get("entry"):
        ids.append("entry")
    if after.get("ssh"):
        if params.get("credential_kind") != "ssh_key":
            ids.append("rootssh")
        ids.append("ssh")
    if after.get("docker"):
        ids += ["docker", "hawser"]
    if after.get("kuma"):
        ids.append("kuma")
    return [{"id": i, "label": STEP_LABELS[i], "status": "pending", "message": "", "run_id": None,
             "started": None, "finished": None} for i in ids]


# --- Auftrag --------------------------------------------------------------------------------

def start(params: dict, actor: Optional[str]) -> int:
    params = {**params, "start": True}
    job_id = models.create_provision_job(label=params["hostname"], status="queued", source_id=params["source_id"],
                                         node=params["node"], vmid=params.get("vmid"), params=json.dumps(params),
                                         steps=json.dumps(plan_steps(params)), actor=actor)
    audit.log("sources", "container_anlage_gestartet", actor=actor, name=params["hostname"], knoten=params["node"],
              ip=params.get("ip"), template=params["template"].split("/")[-1],
              danach=[k for k, v in (params.get("after") or {}).items() if v])
    _executor.submit(run, job_id)
    return job_id


def steps_of(job: Optional[dict]) -> list[dict]:
    try:
        return json.loads(job["steps"] or "[]") if job else []
    except ValueError:
        return []


def params_of(job: Optional[dict]) -> dict:
    try:
        return json.loads(job["params"] or "{}") if job else {}
    except ValueError:
        return {}


class _Ctx:
    """Zustand eines laufenden Auftrags."""

    def __init__(self, job: dict):
        self.job = job
        self.params = params_of(job)
        self.steps = steps_of(job)
        self.actor = job.get("actor")
        self.vmid: Optional[int] = self.params.get("vmid")
        self.entry: Optional[dict] = None

    def log(self, text: str) -> None:
        models.append_provision_output(self.job["id"], text if text.endswith("\n") else text + "\n")

    def save(self) -> None:
        models.update_provision_job(self.job["id"], steps=json.dumps(self.steps), vmid=self.vmid,
                                    entry_id=(self.entry or {}).get("id"))

    def adapter(self):
        source = models.get_source(self.params["source_id"])
        if not source:
            raise ProvisionError("Die Proxmox-Quelle gibt es nicht mehr.")
        return build_source_adapter(source)

    def credential(self, key: str = "credential_id") -> dict:
        found = models.get_ansible_credential(int(self.params.get(key) or 0))
        if not found:
            raise ProvisionError("Die gewählten Zugangsdaten gibt es nicht mehr.")
        return found


def _wait_task(adapter: Any, node: str, upid: Optional[str], timeout: float, ctx: _Ctx, what: str) -> None:
    if not upid:
        return
    deadline, last = time.monotonic() + timeout, 0.0
    while True:
        task = adapter.task_status(node, upid)
        if task.get("status") == "stopped":
            if str(task.get("exitstatus") or "OK") != "OK":
                raise ProvisionError(f"Proxmox: {what} gescheitert — {task.get('exitstatus')}")
            return
        if time.monotonic() >= deadline:
            raise ProvisionError(f"Proxmox: {what} dauert länger als {int(timeout)} s — in Proxmox nachsehen")
        if time.monotonic() - last > 30:
            ctx.log(f"  … {what} läuft noch")
            last = time.monotonic()
        time.sleep(POLL_SECONDS)


def _step_check(ctx: _Ctx) -> str:
    p = ctx.params
    clash = _address_clash(p)
    if clash:
        raise ProvisionError(clash)
    if p["after"].get("entry") and models.get_entry_by_name(p["name"]):
        raise ProvisionError(f"Einen Eintrag „{p['name']}“ gibt es inzwischen schon.")
    adapter = ctx.adapter()
    try:
        guests = adapter.cluster_guests()
        if ctx.vmid is None:
            ctx.vmid = adapter.next_vmid()
        if any(int(g.get("vmid", -1)) == ctx.vmid for g in guests):
            raise ProvisionError(f"VM-ID {ctx.vmid} ist inzwischen vergeben — bitte eine andere wählen.")
        if any(str(g.get("name") or "").lower() == p["hostname"] for g in guests):
            ctx.log(f"  Hinweis: in Proxmox heißt schon ein Gast „{p['hostname']}“")
    finally:
        adapter.close()
    return f"VM-ID {ctx.vmid}, Adresse {p['ip']} frei"


def lxc_config(params: dict, vmid: int, credential: dict, actor: Optional[str]) -> dict:
    """Parameter für POST /nodes/{node}/lxc."""
    p = params
    if p["ip"] == "dhcp":
        net = f"name=eth0,bridge={p['bridge']},ip=dhcp"
    else:
        net = f"name=eth0,bridge={p['bridge']},ip={p['ip']}/{p['prefix']}"
        if p.get("gateway"):
            net += f",gw={p['gateway']}"
    if p.get("vlan"):
        net += f",tag={p['vlan']}"
    config: dict[str, Any] = {
        "vmid": vmid, "hostname": p["hostname"], "ostemplate": p["template"], "rootfs": f"{p['storage']}:{p['disk']}",
        "cores": p["cores"], "memory": p["memory"], "swap": p["swap"], "net0": net, "unprivileged": 1,
        "onboot": 1 if p.get("onboot") else 0, "start": 0, "tags": "homelab-hub",
        "description": f"Angelegt von Homelab Hub (Container-Assistent) am {datetime.now():%d.%m.%Y %H:%M}"
                       + (f" durch {actor}" if actor else ""),
    }
    features = (["nesting=1"] if p["after"].get("docker") else []) + (["keyctl=1"] if p.get("keyctl") else [])
    if features:
        config["features"] = ",".join(features)
    if credential["kind"] == "ssh_key":
        config["ssh-public-keys"] = credential["public_key"].strip() + "\n"
    else:
        config["password"] = settings.decrypt_secret(credential["secret"])
    return config


def _step_create(ctx: _Ctx) -> str:
    p = ctx.params
    config = lxc_config(p, ctx.vmid, ctx.credential(), ctx.actor)
    adapter = ctx.adapter()
    try:
        ctx.log(f"  {p['template'].split('/')[-1]} → {p['storage']} ({p['disk']} GB), {p['cores']} Kern(e), "
                f"{p['memory']} MB RAM, {config['net0']}" + (f", Features {config['features']}" if config.get("features") else ""))
        upid = adapter.create_lxc(p["node"], config)
        _wait_task(adapter, p["node"], upid, CREATE_TIMEOUT, ctx, "Anlegen")
    finally:
        adapter.close()
    audit.log("sources", "container_angelegt", actor=ctx.actor, name=p["hostname"], vmid=ctx.vmid, knoten=p["node"])
    return f"LXC {ctx.vmid} „{p['hostname']}“ auf {p['node']}"


def _step_start(ctx: _Ctx) -> str:
    p = ctx.params
    adapter = ctx.adapter()
    try:
        upid = adapter.guest_action(p["node"], ctx.vmid, "lxc", "start")
        _wait_task(adapter, p["node"], upid, START_TIMEOUT, ctx, "Starten")
    finally:
        adapter.close()
    return "läuft"


def _step_entry(ctx: _Ctx) -> str:
    p = ctx.params
    options = {"source_id": p["source_id"], "source_ref": str(ctx.vmid),
               "proxmox_source_id": p["source_id"], "proxmox_node": p["node"]}
    entry_id = models.create_entry(type="host", name=p["name"], enabled=1, explicit_dns=0, target_address=p["ip"],
                                   target_port=None, scheme=None, options=options, external=0,
                                   note=f"LXC {ctx.vmid} auf {p['node']} — angelegt vom Container-Assistenten")
    ctx.entry = models.get_entry(entry_id)
    try:
        update_status.sync_links()
    except Exception:  # noqa: BLE001 - nur die Zuordnung zum Update-Dashboard
        pass
    audit.log("entries", "eintrag_angelegt", actor=ctx.actor, name=p["name"], type="host", ausloeser=TRIGGER)
    redeemed = ipam.redeem(p["ip"])
    for plan in redeemed:
        audit.log("ipam", "vormerkung_eingeloest", actor=ctx.actor, label=plan["label"], address=plan["address"],
                  eintrag=p["name"])
    return p["name"] + (f" — Vormerkung „{redeemed[0]['label']}“ eingelöst" if redeemed else "") + \
        " (DNS folgt mit dem nächsten Abgleich)"


def _ansible(ctx: _Ctx, step: dict, repo: Optional[dict], playbook: str, credential: dict, hosts: list[dict],
             extra: Optional[dict] = None) -> None:
    run_id = ansible.create_run(repo=repo, playbook=playbook, credential=credential, hosts=hosts, check_mode=False,
                                trigger=TRIGGER, actor=ctx.actor, extra_vars=extra)
    step["run_id"] = run_id
    ctx.save()
    ctx.log(f"  Ansible-Lauf #{run_id}: {playbook.replace(ansible.BUILTIN_PREFIX, '')}")
    ansible.execute_run(run_id)
    run = models.get_ansible_run(run_id) or {}
    if run.get("status") != "success":
        tail = [line for line in (run.get("output") or "").splitlines() if line.strip()][-5:]
        raise ProvisionError("Ansible-Lauf fehlgeschlagen" + (": " + " | ".join(tail)[-400:] if tail else ""))


def _node_hosts(ctx: _Ctx) -> list[dict]:
    p = ctx.params
    adapter = ctx.adapter()
    try:
        node_ip = adapter.node_ips().get(p["node"])
    finally:
        adapter.close()
    node_entry = next((e for e in models.list_entries(type_="host") if node_ip and str(e["target_address"]) == node_ip), None)
    return [setup_actions.node_host({"node": p["node"], "node_ip": node_ip, "node_entry": node_entry})]


def _step_rootssh(ctx: _Ctx, step: dict) -> str:
    repo, playbook = setup_actions.resolve("rootssh")
    _ansible(ctx, step, repo, playbook, ctx.credential("node_credential_id"), _node_hosts(ctx),
             {"hub_vmid": ctx.vmid, "hub_root_ssh": "enable"})
    return "root darf sich per Passwort anmelden"


def wait_for_ssh(address: str, timeout: float = SSH_TIMEOUT, port: int = 22) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection((address, port), timeout=3):
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(POLL_SECONDS)


def _step_ssh(ctx: _Ctx, step: dict) -> str:
    p = ctx.params
    ctx.log(f"  warte auf SSH unter {p['ip']} …")
    if not wait_for_ssh(p["ip"]):
        raise ProvisionError(f"SSH unter {p['ip']} antwortet nicht nach {int(SSH_TIMEOUT)} s — "
                             "läuft openssh-server im Template? Stimmen Bridge, VLAN und Gateway?")
    _ansible(ctx, step, None, BOOTSTRAP_PLAYBOOK, ctx.credential(), [ansible.entry_host(ctx.entry)])
    return "Anmeldung klappt, Python bereit"


def _step_docker(ctx: _Ctx, step: dict) -> str:
    repo, playbook = setup_actions.resolve("docker")
    _ansible(ctx, step, repo, playbook, ctx.credential(), [ansible.entry_host(ctx.entry)])
    return "Docker läuft"


def _step_hawser(ctx: _Ctx, step: dict) -> str:
    p = ctx.params
    connection = models.get_dockhand_connection(p["dockhand_connection_id"])
    if not connection:
        raise ProvisionError("Die Dockhand-Verbindung gibt es nicht mehr.")
    try:
        environment, token = setup_actions.create_hawser_environment(connection, name=p["hostname"], mode="standard",
                                                                     host=p["ip"])
    except setup_actions.SetupError as exc:
        raise ProvisionError(str(exc)) from exc
    entry = models.get_entry(ctx.entry["id"])
    opts = json.loads(entry.get("options") or "{}")
    opts.update(docker_connection_id=connection["id"], docker_environment_id=int(environment["id"]))
    models.update_entry(entry["id"], options=opts)
    ctx.entry = models.get_entry(entry["id"])
    ctx.log(f"  Environment „{p['hostname']}“ in Dockhand „{connection['label']}“ angelegt und verknüpft")
    repo, playbook = setup_actions.resolve("hawser")
    _ansible(ctx, step, repo, playbook, ctx.credential(), [ansible.entry_host(ctx.entry)],
             {"hawser_token": token, "hawser_mode": "standard", "hawser_port": setup_actions.HAWSER_PORT,
              "hawser_agent_name": p["hostname"]})
    ok, message = setup_actions.test_environment(connection, int(environment["id"]))
    ctx.log(f"  Verbindungstest: {message}")
    return message if ok else f"Hawser installiert; Dockhand meldet noch: {message}"


def _step_kuma(ctx: _Ctx) -> str:
    from app import uptimekuma
    p = ctx.params
    connection = models.get_uptimekuma_connection(p["kuma_connection_id"])
    if not connection:
        raise ProvisionError("Die Uptime-Kuma-Verbindung gibt es nicht mehr.")
    client = uptimekuma.build_uptimekuma_client(connection)
    try:
        with client.session() as session:
            payload = uptimekuma.build_monitor_payload("ping", name=p["name"], hostname=p["name"],
                                                       notification_ids=session.default_notification_ids())
            monitor_id = session.add_monitor(payload)
    except uptimekuma.UptimeKumaError as exc:
        raise ProvisionError(str(exc)) from exc
    finally:
        client.close()
    entry = models.get_entry(ctx.entry["id"])
    opts = json.loads(entry.get("options") or "{}")
    opts.update(kuma_connection_id=connection["id"], kuma_monitor_id=int(monitor_id))
    models.update_entry(entry["id"], options=opts)
    uptimekuma.clear_cache(connection["id"])
    audit.log("uptimekuma", "monitore_angelegt", actor=ctx.actor, label=connection["label"], angelegt=[p["name"]], fehler=[])
    return f"Ping auf {p['name']} in „{connection['label']}“"


_RUNNERS: dict[str, Callable[..., str]] = {
    "check": lambda ctx, step: _step_check(ctx), "create": lambda ctx, step: _step_create(ctx),
    "start": lambda ctx, step: _step_start(ctx), "entry": lambda ctx, step: _step_entry(ctx),
    "rootssh": _step_rootssh, "ssh": _step_ssh, "docker": _step_docker, "hawser": _step_hawser,
    "kuma": lambda ctx, step: _step_kuma(ctx),
}


def run(job_id: int) -> None:
    job = models.get_provision_job(job_id)
    if not job:
        return
    ctx = _Ctx(job)
    p = ctx.params
    models.update_provision_job(job_id, status="running")
    ctx.log(f"Neuer LXC-Container „{p['hostname']}“ auf {p['node']} ({p['source']}), "
            f"{p['ip'] if p['ip'] == 'dhcp' else p['ip'] + '/' + str(p['prefix'])}")
    failed = False
    try:
        for index, step in enumerate(ctx.steps):
            if failed:
                step["status"] = "aborted"
                continue
            ctx.log(f"\n[{index + 1}/{len(ctx.steps)}] {step['label']}")
            step.update(status="running", started=models.now())
            ctx.save()
            try:
                step["message"] = _RUNNERS[step["id"]](ctx, step)
                step.update(status="success", finished=models.now())
                ctx.log(f"  ✓ {step['message']}")
            except (ProvisionError, SourceError, ansible.AnsibleError) as exc:
                step.update(status="failed", message=str(exc), finished=models.now())
                ctx.log(f"  FEHLER: {exc}")
                failed = True
            ctx.save()
    except Exception as exc:  # noqa: BLE001 - der Auftrag braucht in jedem Fall einen Endzustand
        failed = True
        ctx.log(f"\nUnerwarteter Fehler: {type(exc).__name__}: {exc}")
        for step in ctx.steps:
            if step["status"] in ("pending", "running"):
                step["status"] = "failed" if step["status"] == "running" else "aborted"
    finally:
        done = [s for s in ctx.steps if s["status"] == "success"]
        if failed and any(s["id"] == "create" for s in done):
            ctx.log(f"\nDer Container LXC {ctx.vmid} bleibt bestehen. Den fehlgeschlagenen Schritt beheben und in der "
                    "Maschine nachholen (Reiter „Docker & Proxmox“ / Uptime Kuma) — oder den Container in Proxmox löschen.")
        ctx.log(f"\n{len(done)} von {len(ctx.steps)} Schritten erledigt" + (" — abgebrochen" if failed else ""))
        models.update_provision_job(job_id, status="failed" if failed else "success", finished_at=models.now(),
                                    steps=json.dumps(ctx.steps), vmid=ctx.vmid, entry_id=(ctx.entry or {}).get("id"))
        audit.log("sources", "container_anlage_beendet", actor=ctx.actor, name=p["hostname"], vmid=ctx.vmid,
                  status="failed" if failed else "success",
                  ergebnis={s["label"]: STATUS_LABELS.get(s["status"], s["status"]) for s in ctx.steps})
        try:
            notify.changed()
        except Exception:  # noqa: BLE001
            pass
