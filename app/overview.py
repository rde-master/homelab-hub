"""Übersicht als 3D-Karte des Heimnetzes.

Bereitet den Bestand so auf, wie ihn die Startseite zeichnet:

    Bereich (Plattform)  →  Maschine (Turm)  →  Dienst (Stockwerk)

Bereiche sind die Proxmox-Hosts (mit ihren Gästen), dazu „Eigenständige
Geräte“, „Ohne Maschine“ (Dienste, deren Ziel-Adresse keiner Maschine
gehört — je Adresse ein Platzhalter-Turm) und „Extern“.

Gelesen wird nur aus dem Bestand und den Zwischenspeichern (Hardware,
Backup, Update-Stand, Uptime Kuma) — die Seite löst keine Abfragen bei
Proxmox oder Dockhand aus.

Zustand je Turm/Stockwerk:
    error  nicht erreichbar (Uptime Kuma) oder Backup fehlt/fehlgeschlagen
    warn   Updates verfügbar, Backup-Warnung, Monitor wartet
    ok     erreichbar bzw. gesichert, nichts offen
    none   keine Überwachung verknüpft
    off    deaktiviert
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional
from urllib.parse import urlencode

from app import backup, dependencies, github, hardware, models, settings, update_status, wol

STATE_ORDER = {"error": 4, "warn": 3, "ok": 2, "none": 1, "off": 0}
KIND_LABELS = {"node": "Proxmox-Host", "lxc": "LXC-Container", "qemu": "Virtuelle Maschine", "docker": "Docker",
               "server": "Server", "address": "Adresse ohne Maschine", "host": "Maschine"}
MAX_ATTENTION = 14


def _opts(entry: dict) -> dict:
    raw = entry.get("options")
    if not raw:
        return {}
    return raw if isinstance(raw, dict) else json.loads(raw)


def _short(name: str, prefix: str = "") -> str:
    """Kurzname fürs Schild: erster Teil des FQDN (IP-Adressen bleiben ganz). Bei Maschinen
    zählt das Präfix aus den Einstellungen nicht mit — aus `host.nas.home.example` wird
    `nas`, nicht `host`."""
    rest = name
    if prefix and rest.lower().startswith(prefix.lower()) and len(rest) > len(prefix):
        rest = rest[len(prefix):]
    parts = rest.split(".")
    if parts[0].isdigit() or ":" in name:
        return name
    if rest is name and parts[0].lower() in ("host", "srv") and len(parts) > 1 and parts[1]:
        return parts[1]   # Präfix inzwischen aus den Einstellungen entfernt, Name trägt es noch
    return parts[0]


def _worst(states: list[str]) -> str:
    return max(states, key=lambda s: STATE_ORDER[s], default="none")


def _kuma_part(kuma: Optional[dict]) -> tuple[Optional[str], Optional[dict]]:
    """(Zustand, Abzeichen) aus dem Uptime-Kuma-Status; Zustand None = nicht überwacht."""
    if not kuma:
        return None, None
    status = kuma.get("status")
    state = {0: "error", 1: "ok", 2: "warn", 3: "warn"}.get(status, "none")
    tone = {"error": "error", "ok": "success", "warn": "warning"}.get(state, "neutral")
    return state, {"label": kuma.get("label") or "unbekannt", "tone": tone, "title": kuma.get("detail") or "Uptime Kuma",
                   "href": kuma.get("monitor_url")}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _service_view(entry: dict, kuma_for: Callable, entry_url: Callable, containers: Optional[set] = None) -> dict:
    badges, states, reasons = [], [], []
    kuma_state, kuma_badge = _kuma_part(kuma_for(entry))
    if kuma_badge:
        badges.append(kuma_badge)
        states.append(kuma_state)
        if kuma_state == "error":
            reasons.append("nicht erreichbar")
    container = update_status.service_container(entry)
    has_update = bool(container and container["has_update"])
    if has_update:
        badges.append({"label": "Update", "tone": "warning",
                       "title": "Neues Image laut Dockhand" + (f": {container['image']}" if container.get("image") else "")})
        states.append("warn")
        reasons.append("Update verfügbar")
        if containers is not None:
            containers.add((container["connection_id"], container["environment_id"], container["name"]))
    release = github.state(entry)
    if release and release["has_update"]:
        has_update = True
        badges.append({"label": "Neue Version", "tone": "warning", "href_hub": f"/entries/{entry['id']}#github",
                       "title": f"{release['latest']} auf GitHub ({release['repo']}), installiert {release['installed']}"})
        states.append("warn")
        reasons.append(f"neue Version {release['latest']}")
    if not entry["enabled"]:
        state = "off"
        badges.append({"label": "deaktiviert", "tone": "neutral"})
    else:
        state = _worst(states)
    return {"id": entry["id"], "name": entry["name"], "short": _short(entry["name"]), "port": entry.get("target_port"),
            "address": entry.get("target_address"), "open": entry_url(entry), "state": state, "badges": badges,
            "reasons": reasons, "enabled": bool(entry["enabled"]), "external": bool(entry.get("external")),
            "reach": kuma_state, "has_update": has_update,
            "image_update": bool(container and container["has_update"]),
            "container": {"name": container["name"], "image": container["image"],
                          "environment": container["environment"]} if container else None,
            "github": {"repo": release["repo"], "url": release["url"], "latest": release["latest"],
                       "installed": release["installed"], "release_url": release["release_url"],
                       "has_update": release["has_update"]} if release else None}


def _only_affected(view: dict) -> bool:
    """Steht der Eintrag nur wegen eines Ausfalls dessen da, was er braucht? Dann wird er nicht
    eigens aufgeführt — es sei denn, er hat daneben noch ein eigenes Anliegen (Update, Backup)."""
    if not view.get("affected_by"):
        return False
    own = [r for r in view["reasons"] if not r.startswith(("betroffen:", "Ursache:")) and r != "nicht erreichbar"]
    return not own


def build(kuma_for: Callable[[dict], Optional[dict]], entry_url: Callable[[dict], Optional[str]]) -> dict[str, Any]:
    """Alles für die 3D-Übersicht: Bereiche mit Maschinen und Diensten, Kennzahlen, Handlungsbedarf."""
    entries = models.list_entries()
    hosts = [e for e in entries if e["type"] == "host"]
    services = [e for e in entries if e["type"] == "service"]
    host_prefix = settings.get("host_prefix") or ""

    backup_data = None
    if models.list_sources(kind="proxmox", enabled_only=True):
        try:
            backup_data = backup.overview()
        except Exception:  # die Übersicht darf an einem kaputten Backup-Stand nicht scheitern
            backup_data = None

    # --- Maschine → Proxmox-Host ---------------------------------------------------
    nodes: dict[str, dict] = {}   # node (klein) → {"name", "ip", "source"}

    def note_node(name: Optional[str], ip: Optional[str] = None, source: Optional[str] = None) -> Optional[str]:
        if not name:
            return None
        info = nodes.setdefault(str(name).lower(), {"name": str(name), "ip": None, "source": None})
        info["ip"] = info["ip"] or ip
        info["source"] = info["source"] or source
        return str(name).lower()

    for snap in (backup_data or {}).get("sources") or []:
        for node in ((snap.get("snapshot") or {}).get("data") or {}).get("nodes") or []:
            note_node(node.get("name"), node.get("ip"), snap["source"]["label"])

    facts: dict[int, dict] = {}
    for h in hosts:
        opts = _opts(h)
        cache = models.get_hardware_cache(h["id"]) or {}
        data = cache.get("data") or {}
        node = data.get("node") or {}
        kind = data.get("kind") if data.get("kind") in ("lxc", "qemu", "proxmox_node", "docker", "server") else None
        bk = backup.for_entry(h, backup_data) if backup_data else None
        fact = {"kind": kind, "node": None, "is_node": kind == "proxmox_node", "backup": bk, "opts": opts}
        if node.get("name"):
            fact["node"] = note_node(node["name"], node.get("ip"), node.get("source"))
        if opts.get("proxmox_node") and not fact["is_node"]:
            fact["node"] = note_node(opts["proxmox_node"]) or fact["node"]
        if bk and bk["kind"] == "guest" and not fact["node"]:
            fact["node"] = note_node(bk["guest"].get("node"))
            fact["kind"] = fact["kind"] or bk["guest"].get("type")
        if bk and bk["kind"] == "node":
            fact["is_node"], fact["node"] = True, note_node(bk["node"]["name"], bk["node"].get("ip"))
        facts[h["id"]] = fact
    # Proxmox-Hosts, die nur über Namen/Adresse erkennbar sind (kein Hardware-Stand)
    node_by_ip = {info["ip"]: key for key, info in nodes.items() if info["ip"]}
    for h in hosts:
        fact = facts[h["id"]]
        if fact["node"] or h.get("external"):
            continue
        key = node_by_ip.get(str(h.get("target_address") or "")) or next(
            (n for n in hardware._short_names(h) if n in nodes), None)
        if key:
            fact["is_node"], fact["node"] = True, key

    # --- Dienste je Maschine --------------------------------------------------------
    by_key: dict[str, dict] = {}
    for h in hosts:
        for key in {str(h.get("target_address") or "").lower(), h["name"].lower()} - {""}:
            by_key.setdefault(key, h)
    host_services: dict[int, list[dict]] = {h["id"]: [] for h in hosts}
    update_containers: set[tuple] = set()   # Container mit Image-Update, jeder nur einmal gezählt
    loose: dict[tuple[bool, str], list[dict]] = {}
    for s in services:
        view = _service_view(s, kuma_for, entry_url, update_containers)
        host = by_key.get(str(s.get("target_address") or "").lower())
        if host:
            host_services[host["id"]].append(view)
        else:
            loose.setdefault((bool(s.get("external")), str(s.get("target_address") or s["name"])), []).append(view)

    wake_mac = wol.resolver()   # MAC-Adresse je Maschine für Wake-on-LAN

    # --- Maschinen ------------------------------------------------------------------
    def machine_view(h: dict) -> dict:
        fact = facts[h["id"]]
        badges, states, reasons = [], [], []
        kuma_state, kuma_badge = _kuma_part(kuma_for(h))
        if kuma_badge:
            badges.append(kuma_badge)
            states.append(kuma_state)
            if kuma_state == "error":
                reasons.append("nicht erreichbar")
        pkg = update_status.host_update_info(h)
        docker = update_status.host_container_updates(h)
        if pkg and pkg["count"]:
            text = _plural(pkg["count"], "Paket-Update")
            badges.append({"label": text, "tone": "warning", "href_hub": f"/entries/{h['id']}#updates",
                           "title": "Ausstehende Paket-Updates laut Update Dashboard"
                                    + (f", davon {pkg['security']} sicherheitsrelevant" if pkg["security"] else "")})
            states.append("warn")
            reasons.append(text + (f" ({pkg['security']} Sicherheit)" if pkg["security"] else ""))
        if pkg and pkg["reboot"]:
            badges.append({"label": "Neustart nötig", "tone": "warning", "title": "Laut Update Dashboard steht ein Neustart aus"})
        if docker and docker["count"]:
            text = _plural(docker["count"], "Container-Update")
            names = [c["name"] for c in docker["containers"]]
            badges.append({"label": text, "tone": "warning",
                           "title": "Neues Image laut Dockhand: " + ", ".join(names)})
            states.append("warn")
            reasons.append(f"{text}: " + ", ".join(names[:3]) + (f" + {len(names) - 3}" if len(names) > 3 else ""))
            update_containers.update((docker["connection_id"], docker["environment_id"], n) for n in names)
        updates = (pkg["count"] if pkg else 0) + (docker["count"] if docker else 0)
        bk = fact["backup"]
        backup_info = None
        if bk and bk["kind"] == "guest":
            g = bk["guest"]
            if g["state"] != "none":
                backup_info = {"state": g["state"], "reason": g.get("reason") or ""}
                tone = {"ok": "success", "warn": "warning", "error": "error"}[g["state"]]
                badges.append({"label": "Backup " + {"ok": "ok", "warn": "Warnung", "error": "Fehler"}[g["state"]],
                               "tone": tone, "title": g.get("reason") or "", "href_hub": f"/entries/{h['id']}#backup"})
                states.append(g["state"])
                if g["state"] != "ok":
                    reasons.append("Backup: " + (g.get("reason") or g["state"]))
        if docker or fact["opts"].get("docker_connection_id"):
            badges.append({"label": "Docker", "tone": "info",
                           "title": "Docker-Host" + (f" · Dockhand-Umgebung {docker['environment']}"
                                                     + (f" · {docker['total']} Container" if docker["total"] is not None else "")
                                                     if docker else " (Dockhand verknüpft)")})
        own = sorted(host_services[h["id"]], key=lambda s: (s["port"] or 0, s["name"]))
        if not h["enabled"]:
            state = "off"
            badges.append({"label": "deaktiviert", "tone": "neutral"})
        else:
            state = _worst(states)
        kind = "node" if fact["is_node"] else (fact["kind"] or "host")
        if kind == "proxmox_node":
            kind = "node"
        return {"id": h["id"], "key": f"m{h['id']}", "name": h["name"], "short": _short(h["name"], host_prefix),
                "address": h.get("target_address"), "kind": kind, "kind_label": KIND_LABELS.get(kind, "Maschine"),
                "state": state, "badges": badges, "reasons": reasons, "enabled": bool(h["enabled"]),
                "reach": kuma_state, "has_update": bool(updates), "updates": updates, "backup": backup_info,
                "pkg_updates": {"count": pkg["count"], "security": pkg["security"], "reboot": pkg["reboot"],
                                "checked": pkg["checked"], "system": pkg["system"]} if pkg else None,
                "container_updates": {"count": docker["count"], "containers": docker["containers"],
                                      "environment": docker["environment"], "total": docker["total"]} if docker else None,
                "note": h.get("note") or "", "services": own, "hub": f"/entries/{h['id']}",
                "ansible": f"/ansible/run?host={h['id']}",
                "wake": f"/entries/{h['id']}/wake" if wake_mac(h) else None,
                "new_service": "/entries/new?" + urlencode({"type": "service", "from_host": h["id"],
                                                            "address": h.get("target_address") or h["name"]})}

    groups: dict[str, dict] = {}

    def group(gid: str, kind: str, label: str, sub: str) -> dict:
        return groups.setdefault(gid, {"id": gid, "kind": kind, "label": label, "sub": sub, "machines": [],
                                       "node_machine": None})

    for h in sorted(hosts, key=lambda e: e["name"]):
        fact = facts[h["id"]]
        view = machine_view(h)
        if h.get("external"):
            target = group("external", "external", "Extern", "außerhalb des eigenen Netzes")
        elif fact["node"]:
            info = nodes[fact["node"]]
            sub = "Proxmox-Host" + (f" · {info['ip']}" if info["ip"] else "") + (
                f" · {info['source']}" if info["source"] else "")
            target = group(f"pve-{fact['node']}", "proxmox", info["name"], sub)
            if fact["is_node"]:
                target["node_machine"] = view["key"]
        else:
            target = group("standalone", "standalone", "Eigenständige Geräte", "ohne Proxmox-Host")
        target["machines"].append(view)
    for (external, address), items in sorted(loose.items()):
        target = group("external", "external", "Extern", "außerhalb des eigenen Netzes") if external else group(
            "loose", "loose", "Ohne Maschine", "Dienste, deren Ziel keiner Maschine gehört")
        items.sort(key=lambda s: (s["port"] or 0, s["name"]))
        only = items[0] if external and len(items) == 1 else None
        target["machines"].append({
            "id": None, "key": f"a{'x' if external else ''}-{address}", "name": only["name"] if only else address,
            "short": only["short"] if only else _short(address), "address": address, "kind": "address",
            "kind_label": "Externer Dienst" if external else KIND_LABELS["address"], "state": "none", "badges": [],
            "reasons": [], "enabled": True, "note": "", "services": items, "hub": None, "ansible": None,
            "reach": None, "has_update": False, "updates": 0, "backup": None,
            "pkg_updates": None, "container_updates": None, "new_service": None,
            "new_machine": None if external else "/entries/new?" + urlencode({"type": "host", "address": address})})

    order = {"proxmox": 0, "standalone": 1, "loose": 2, "external": 3}
    result = sorted(groups.values(), key=lambda g: (order[g["kind"]], g["label"].lower()))
    dependencies.apply(result, _worst)   # wer braucht wen, was ist von einem Ausfall mit betroffen
    for g in result:
        # der Proxmox-Host selbst zuerst, dann nach Name
        g["machines"].sort(key=lambda m: (m["key"] != g["node_machine"], m["name"]))
        states = [_worst([m["state"]] + [s["state"] for s in m["services"]]) for m in g["machines"]]
        g["counts"] = {s: states.count(s) for s in STATE_ORDER}
        g["services"] = sum(len(m["services"]) for m in g["machines"])

    # --- Kennzahlen und Handlungsbedarf -----------------------------------------------
    machines = [m for g in result for m in g["machines"]]
    all_services = [s for m in machines for s in m["services"]]
    things = [m for m in machines if m["id"]] + all_services
    attention = []
    for g in result:
        for m in g["machines"]:
            # Folgen eines Ausfalls stehen bei ihrer Ursache („betrifft auch …“), nicht einzeln
            if m["state"] in ("error", "warn") and m["id"] and not _only_affected(m):
                attention.append({"key": m["key"], "service": None, "name": m["name"], "what": m["kind_label"],
                                  "state": m["state"], "reason": ", ".join(m["reasons"]) or m["state"]})
            for s in m["services"]:
                if s["state"] in ("error", "warn") and not _only_affected(s):
                    attention.append({"key": m["key"], "service": s["id"], "name": s["name"], "what": "Dienst",
                                      "state": s["state"], "reason": ", ".join(s["reasons"]) or s["state"]})
    attention.sort(key=lambda a: (-STATE_ORDER[a["state"]], a["name"]))
    backups = None
    if backup_data and backup_data.get("has_data"):
        backups = {"counts": backup_data["counts"], "overall": backup_data["overall"]}
    stats = {
        "machines": len(hosts), "services": len(services), "groups": len(result),
        "online": sum(1 for t in things if t["reach"] == "ok"),
        "offline": sum(1 for t in things if t["reach"] == "error"),
        "monitored": sum(1 for t in things if t["reach"] is not None),
        "updates": sum(1 for t in things if t["has_update"]),
        "update_packages": sum((m["pkg_updates"] or {}).get("count", 0) for m in machines),
        "update_containers": len(update_containers),
        "attention": len(attention), "backup": backups,
    }
    return {"groups": result, "stats": stats, "attention": attention[:MAX_ATTENTION],
            "attention_more": max(0, len(attention) - MAX_ATTENTION), "update_status": update_status.status(entries)}
