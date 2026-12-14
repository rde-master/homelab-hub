"""Was Proxmox, UniFi und Dockhand kennen, der Hub aber (noch) nicht.

Für die 3D-Übersicht: Alles Gefundene, das im Bestand fehlt, steht dort als
durchsichtiges Kästchen — ein Klick zeigt, woher es stammt, und führt mit
vorbelegtem Formular zum Anlegen.

    Proxmox   Hosts und ihre Gäste (LXC, VM)        → Maschine auf der Plattform des Hosts
    UniFi     Router, Switches, Access Points und
              verbundene Geräte                     → Maschine im Bereich „Netzwerk“
    Dockhand  Container                             → Dienst auf der Maschine ihrer Umgebung

Proxmox und UniFi werden im Hintergrund gelesen (`refresh`: kurz nach dem
Start, danach im Takt des Update-Stands, auf Wunsch über „Neu einlesen“)
und im Speicher gehalten; die Container stammen aus dem ohnehin geladenen
Update-Stand (app/update_status.py). Die Seite selbst fragt nichts ab.

„Erfasst“ ist eine Maschine, wenn ein Eintrag fest mit dem Fund verknüpft
ist (Quelle + VM-ID bzw. MAC), dieselbe Adresse trägt oder so heißt. Was
zwei Quellen melden (ein Proxmox-Gast ist auch UniFi-Client), erscheint nur
einmal — bei Proxmox. Ein Container ist erfasst, wenn ein Dienst mit ihm
verknüpft ist.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Optional
from urllib.parse import urlencode

from app import devices, notify, progress

# source_id → {"kind", "label", "candidates": [...], "nodes": {name: ip}, "devices": [...], "error": None};
# wird nach jedem Abruf als Ganzes ersetzt, nie verändert (die Übersicht liest ohne Sperre)
_cache: dict[int, dict] = {}
_last_refresh: Optional[float] = None
_lock = threading.Lock()

KIND_LABELS = {"node": "Proxmox-Host", "lxc": "LXC-Container", "qemu": "Virtuelle Maschine", "docker": "Docker-Umgebung",
               "router": "Router", "switch": "Switch", "ap": "Access Point", "modem": "LTE-Modem", "netdev": "Netzwerkgerät",
               "client": "Gerät im Netz", "wifi": "Gerät im WLAN"}
_UNIFI_KINDS = {"usw": "switch", "uap": "ap", "udm": "router", "ugw": "router", "uxg": "router", "ucg": "router", "umbb": "modem"}
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def reset() -> None:
    """Alles vergessen (Tests)."""
    global _cache, _last_refresh
    _cache = {}
    _last_refresh = None


def loaded() -> bool:
    return _last_refresh is not None


def age() -> Optional[str]:
    """Wie alt der gelesene Stand ist („vor 5 Minuten“) — `None`, solange nichts gelesen wurde."""
    from app import update_status
    return update_status.age_label(_last_refresh) if _last_refresh else None


def _sources() -> list[dict]:
    from app import models
    return [s for s in models.list_sources(enabled_only=True) if s["kind"] in ("proxmox", "unifi")]


def refresh() -> list[str]:
    """Liest alle aktiven Proxmox- und UniFi-Quellen neu. Fällt eine aus, bleibt ihr
    letzter Stand stehen; zurück kommen die Fehlermeldungen."""
    from app.sources import SourceError, build_source_adapter

    global _cache, _last_refresh
    with _lock:
        sources = _sources()
        progress.plan(len(sources))
        fresh: dict[int, dict] = {}
        arrived: list[dict] = []   # neu im Netz aufgetauchte Geräte (app/devices.py)
        for source in sources:
            what = "Proxmox" if source["kind"] == "proxmox" else "UniFi"
            progress.phase(f"{what} „{source['label']}“: " + ("Hosts und Gäste" if what == "Proxmox" else "Geräte im Netz") + " lesen")
            row = {"kind": source["kind"], "label": source["label"], "candidates": [], "nodes": {}, "devices": [], "error": None}
            adapter = build_source_adapter(source)
            try:
                row["candidates"] = [{"name": c.name, "group": c.group, "status": c.status, "ip": c.ip, "mac": c.mac,
                                      "note": c.note, "ref": c.ref, "extra": dict(c.extra)} for c in adapter.list_candidates()]
                if source["kind"] == "proxmox":
                    row["nodes"] = dict(adapter.node_ips())
                    for node in adapter.list_nodes():
                        row["nodes"].setdefault(node, None)
                else:
                    try:
                        row["devices"] = adapter.network_snapshot()["devices"]
                    except SourceError as exc:   # ohne die interne API fehlen nur Switches und Access Points
                        row["error"] = str(exc)
                    arrived += devices.record(source["id"], row["candidates"], row["devices"])
                progress.note(f"{len(row['candidates']) + len(row['devices'])} gefunden")
            except SourceError as exc:
                row = {**(_cache.get(source["id"]) or row), "error": str(exc)}
                progress.fail(str(exc))
            finally:
                adapter.close()
                progress.tick()
            fresh[source["id"]] = row
        _cache = fresh
        _last_refresh = time.time()
        if arrived:
            progress.note(f"{len(arrived)} neue(s) Gerät(e) im Netz: " + ", ".join(str(d["name"] or d["mac"]) for d in arrived[:8]))
            notify.changed()   # Handlungsbedarf neu zählen, Home Assistant und Pushover gleich bedienen
        return [row["error"] for row in fresh.values() if row["error"]]


def run_scheduled() -> None:
    """Hintergrundlauf: darf nie eine Ausnahme nach außen tragen."""
    from app import audit
    try:
        refresh()
    except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
        audit.log("system", "bestandssuche_fehler", fehler=str(exc))


# --- Abgleich mit dem Bestand ---------------------------------------------------------------

def _low(value: Any) -> str:
    return str(value or "").strip().lower()


def suggest_name(label: Any) -> str:
    """Namensvorschlag aus einer frei vergebenen Bezeichnung („Wohnzimmer TV (alt)“ → „wohnzimmer-tv“)."""
    name = re.sub(r"\([^)]*\)", " ", str(label or "")).lower().translate(_UMLAUTS)
    name = re.sub(r"[^a-z0-9.-]", "", re.sub(r"[\s_]+", "-", name.strip()))
    return re.sub(r"-{2,}", "-", name).strip("-.")


def _origin(what: str, label: Any) -> str:
    """„Proxmox Keller“ — aber nicht „Dockhand Dockhand“, wenn die Verbindung schon so heißt."""
    label = str(label or "").strip()
    return label if what.lower() in label.lower() else f"{what} {label}".strip()


def _new(kind: str, **params: Any) -> str:
    return "/entries/new?" + urlencode({"type": kind, **{k: v for k, v in params.items() if v not in (None, "")}})


class _Known:
    """Was der Bestand schon enthält — nach Verknüpfung, Adresse und Name."""

    def __init__(self, hosts: list[dict]):
        from app import hardware, update_status
        self.refs: set[tuple[Any, str]] = set()   # (Quelle: ID oder Name, Kennung)
        self.keys: set[str] = set()
        for h in hosts:
            opts = update_status._entry_options(h)
            if opts.get("source_id") and opts.get("source_ref"):
                self.refs.add((int(opts["source_id"]), _low(opts["source_ref"])))
            guest = ((_hardware_cache(h["id"]) or {}).get("data") or {}).get("guest") or {}
            if guest.get("vmid") is not None and guest.get("source"):
                self.refs.add((guest["source"], str(guest["vmid"])))
            self.keys.add(_low(h.get("target_address")))
            self.keys |= hardware._short_names(h)
        self.keys.discard("")

    def has(self, source: tuple[int, str], ref: Any, ip: Any, name: Any) -> bool:
        if ref and any((s, _low(ref)) in self.refs for s in source):
            return True
        return bool(({_low(ip), _low(name), suggest_name(name)} - {""}) & self.keys)


def _hardware_cache(entry_id: int) -> Optional[dict]:
    from app import models
    return models.get_hardware_cache(entry_id)


def _ghost(key: str, name: str, kind: str, source: str, address: Any, status: Any, facts: list, add: str, **more: Any) -> dict:
    short = name if re.fullmatch(r"[\d.]+", name or "") else (name or "?")
    return {"ghost": True, "key": key, "id": None, "name": name or "?", "short": short, "address": address or None,
            "kind": kind, "kind_label": KIND_LABELS.get(kind, "Maschine"), "source": source, "status": status,
            "facts": [f for f in facts if f[1] not in (None, "")], "add": add, **more}


def view(groups: list[dict]) -> dict:
    """Alles Nichterfasste, passend zu den Bereichen der Übersicht (`overview.build()["groups"]`):
    `groups` — Kästchen je vorhandenem Bereich, `new_groups` — Bereiche, die es nur
    hier gibt, `services` — nicht erfasste Container je Maschine (Schlüssel des Turms)."""
    from app import models, update_status

    hosts = models.list_entries(type_="host")
    known = _Known(hosts)
    existing = {g["id"]: g for g in groups}
    by_group: dict[str, list[dict]] = {}
    new_groups: dict[str, dict] = {}
    by_address: dict[str, dict] = {}   # Adresse → Kästchen (für die Container einer Docker-Umgebung)
    counts = {"proxmox": 0, "unifi": 0, "docker": 0, "container": 0}

    def put(gid: str, ghost: dict, kind: str, label: str, sub: str, compact: bool = False) -> None:
        if gid not in existing:
            new_groups.setdefault(gid, {"id": gid, "kind": kind, "label": label, "sub": sub, "compact": compact})
        by_group.setdefault(gid, []).append(ghost)
        if ghost["address"]:
            by_address.setdefault(_low(ghost["address"]), ghost)

    # --- Proxmox: Hosts und Gäste ---
    seen: set[str] = set()   # Adressen und MACs, die Proxmox schon zeigt
    rows = sorted(_cache.items())
    for source_id, row in rows:
        if row["kind"] != "proxmox":
            continue
        origin, source = _origin("Proxmox", row["label"]), (source_id, row["label"])
        for node, ip in sorted(row["nodes"].items()):
            gid = f"pve-{_low(node)}"
            seen.update({_low(ip), _low(node)} - {""})
            recorded = (existing.get(gid) or {}).get("node_machine") or known.has(source, None, ip, node)
            if not recorded:
                put(gid, _ghost(f"x-n{source_id}-{_low(node)}", node, "node", origin, ip, "online",
                                [("Adresse", ip, True), ("Quelle", origin)],
                                _new("host", name=suggest_name(node), address=ip, note=f"{origin}: Host {node}")),
                    "proxmox", node, "Proxmox-Host" + (f" · {ip}" if ip else "") + f" · {row['label']}")
                counts["proxmox"] += 1
        for c in row["candidates"]:
            node, extra = c["group"], c["extra"]
            seen.update({_low(c["ip"]), _low(c["mac"])} - {""})
            if known.has(source, c["ref"], c["ip"], c["name"]):
                continue
            kind = extra.get("type") if extra.get("type") in ("lxc", "qemu") else "lxc"
            ip = row["nodes"].get(node)
            put(f"pve-{_low(node)}",
                _ghost(f"x-p{source_id}-{c['ref']}", c["name"], kind, origin, c["ip"], c["status"],
                       [("Adresse", c["ip"], True), ("VM-ID", str(extra.get("vmid") or c["ref"] or "")),
                        ("Zustand", c["status"]), ("MAC", c["mac"], True), ("Host", node), ("Quelle", origin)],
                       _new("host", name=suggest_name(c["name"]), address=c["ip"], note=c["note"], source_id=source_id,
                            source_ref=c["ref"], proxmox_key=f"{source_id}:{node}")),
                "proxmox", node, "Proxmox-Host" + (f" · {ip}" if ip else "") + f" · {row['label']}")
            counts["proxmox"] += 1

    # --- UniFi: Netzwerkgeräte und verbundene Geräte ---
    unifi = [(sid, row) for sid, row in rows if row["kind"] == "unifi"]
    for source_id, row in unifi:
        origin, source = _origin("UniFi", row["label"]), (source_id, row["label"])
        gid = f"unifi-{source_id}"
        label = "Netzwerk" if len(unifi) == 1 else f"Netzwerk · {row['label']}"
        sub = f"{origin} · Geräte, die der Hub nicht führt"
        found: list[dict] = []
        for d in row["devices"]:
            seen_here = {_low(d.get("ip")), _low(d.get("mac"))} - {""}
            if seen_here & seen or known.has(source, d.get("mac"), d.get("ip"), d.get("name")):
                seen.update(seen_here)
                continue
            seen.update(seen_here)
            kind = _UNIFI_KINDS.get(d.get("type"), "netdev")
            ports = [p for p in d.get("ports") or []]
            found.append(_ghost(
                f"x-u{source_id}-{_low(d.get('mac'))}", str(d.get("name") or d.get("model") or d.get("mac")), kind, origin,
                d.get("ip"), "online" if d.get("online") else "offline",
                [("Adresse", d.get("ip"), True), ("Modell", d.get("model")), ("Zustand", "online" if d.get("online") else "offline"),
                 ("Ports", f"{sum(1 for p in ports if p.get('up'))} von {len(ports)} belegt" if ports else None),
                 ("Firmware", d.get("version")), ("MAC", d.get("mac"), True), ("Quelle", origin)],
                _new("host", name=suggest_name(d.get("name") or d.get("model")), address=d.get("ip"),
                     note=f"{origin}: {KIND_LABELS[kind]}" + (f" {d['model']}" if d.get("model") else ""),
                     source_id=source_id, source_ref=d.get("mac")), rank=0))
        for c in row["candidates"]:
            seen_here = {_low(c["ip"]), _low(c["mac"])} - {""}
            if seen_here & seen or known.has(source, c["ref"], c["ip"], c["name"]):
                continue
            seen.update(seen_here)
            wired = bool(c["extra"].get("wired"))
            found.append(_ghost(
                f"x-u{source_id}-{_low(c['mac']) or suggest_name(c['name'])}", c["name"], "client" if wired else "wifi", origin,
                c["ip"], c["status"],
                [("Adresse", c["ip"], True), ("Verbindung", c["status"]), ("MAC", c["mac"], True), ("Quelle", origin)],
                _new("host", name=suggest_name(c["name"]), address=c["ip"], note=c["note"], source_id=source_id,
                     source_ref=c["ref"]), rank=1 if wired else 2))
        found.sort(key=lambda g: (g.pop("rank"), _low(g["name"])))
        for ghost in found:
            put(gid, ghost, "network", label, sub, compact=True)
        counts["unifi"] += len(found)

    # --- Dockhand: Container, die noch kein Dienst sind ---
    services: dict[str, list[dict]] = {}
    labels = {c["id"]: c["label"] for c in models.list_dockhand_connections()}
    owners = update_status.container_owners()
    env_host: dict[tuple[int, Any], dict] = {}
    for h in hosts:
        found_env = update_status.host_environment(h)
        if found_env:
            env_host.setdefault((found_env[0], found_env[1]["id"]), h)
    for connection_id, env in sorted(update_status._all_envs(), key=lambda pair: (pair[0], _low(pair[1]["name"]))):
        free = [c for c in env["containers"] or [] if not owners(connection_id, env["id"], c)]
        if not free:
            continue
        origin = _origin("Dockhand", labels.get(connection_id))
        host = env_host.get((connection_id, env["id"]))
        address = env.get("host") or env.get("public_ip")
        if host:
            key, address = f"m{host['id']}", host.get("target_address") or host["name"]
        else:
            ghost = by_address.get(_low(address)) if address else None
            if ghost is None:   # die Umgebung selbst ist noch keine Maschine
                ghost = _ghost(f"x-d{connection_id}-{env['id']}", env["name"], "docker", origin, address, None,
                               [("Adresse", address, True), ("Container", str(len(env["containers"] or []))), ("Quelle", origin)],
                               _new("host", name=suggest_name(env["name"]), address=address,
                                    note=f"{origin}: Umgebung {env['name']}"))
                put("standalone", ghost, "standalone", "Eigenständige Geräte", "ohne Proxmox-Host")
                counts["docker"] += 1
            ghost["add"] += "&" + urlencode({"docker_key": f"{connection_id}:{env['id']}"})
            ghost["facts"].append(("Docker", f"{origin} · {env['name']}"))
            ghost["docker"] = env["name"]
            key = ghost["key"]
        for c in sorted(free, key=lambda c: (not c["ports"], _low(c["name"]))):
            port = c["ports"][0] if c["ports"] else None
            services.setdefault(key, []).append({
                "ghost": True, "id": f"c{connection_id}-{env['id']}-{c['name']}", "name": c["name"], "short": c["name"],
                "port": port, "address": address, "image": c["image"], "status": c["state"], "environment": env["name"],
                "source": origin,
                "add": _new("service", name=suggest_name(c["name"]), address=address, port=port,
                            from_host=host["id"] if host else None, note=f"{origin}: {c['image'] or c['name']}",
                            dockhand_connection_id=connection_id, dockhand_container_id=c["id"],
                            dockhand_environment_id=env["id"], dockhand_container_name=c["name"])})
            counts["container"] += 1

    for gid, ghosts in by_group.items():
        if gid.startswith("pve-"):   # der Host zuerst, dann Laufendes vor Gestopptem
            ghosts.sort(key=lambda g: (g["kind"] != "node", g["status"] != "running", _low(g["name"])))
    order = {"proxmox": 0, "standalone": 1, "network": 2}
    configured = bool(_sources()) or bool(models.list_dockhand_connections(enabled_only=True))
    return {
        "groups": by_group, "services": services,
        "new_groups": sorted(new_groups.values(), key=lambda g: (order.get(g["kind"], 9), _low(g["label"]))),
        "counts": counts, "total": sum(counts.values()),
        "configured": configured, "loaded": loaded() or not _sources(),
        "age": update_status.age_label(_last_refresh) if _last_refresh else None,
        "errors": [row["error"] for _, row in rows if row["error"]],
    }
