"""Kennzahl-Karten über den Integrationsseiten (Proxmox, UniFi, Dockhand, Update-Dashboard,
Uptime Kuma, Termix, Dashy) — dargestellt von `ui.kpis` in `_ui.html`.

Gerechnet wird aus der Datenbank und aus dem, was der Hub ohnehin vorhält: Update-Stand
(`update_status`), Backup-Stand (`backup`), Uptime-Kuma-Status und UniFi-Schnappschuss
(beide 60 Sekunden zwischengespeichert, wie auf Übersicht und Topologie). Nur Termix hat
keinen solchen Speicher; dessen Hostliste wird hier fünf Minuten gemerkt.

Eine nicht erreichbare Gegenstelle darf die Seite nie verhindern: jede Funktion fängt
alles ab und zeigt dann „nicht abrufbar“ in der Karte. Ohne Verbindung gibt es keine
Karten — dann steht auf der Seite nur der leere Zustand.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Optional

from app import backup, models, network, settings, update_status, uptimekuma
from app.termix import TermixError, build_termix_client

log = logging.getLogger(__name__)

TERMIX_TTL_SECONDS = 300
_termix_cache: dict[int, tuple[float, Optional[list[dict]], Optional[str]]] = {}


def reset() -> None:
    _termix_cache.clear()


def card(label: str, value: Any, icon: str, tone: str = "neutral", desc: str = "", href: Optional[str] = None) -> dict:
    return {"label": label, "value": value, "icon": icon, "tone": tone, "desc": desc, "href": href}


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _opts(entry: dict) -> dict:
    raw = entry.get("options")
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def _connections(rows: list[dict], label: str = "Verbindungen", icon: str = "link-2") -> dict:
    active = sum(1 for r in rows if r["enabled"])
    off = len(rows) - active
    return card(label, active if not off else f"{active} / {len(rows)}", icon, "primary" if active else "neutral",
                f"{off} deaktiviert" if off else ("aktiv" if active == 1 else "alle aktiv"))


def _unavailable(label: str, icon: str, desc: str = "nicht abrufbar") -> dict:
    return card(label, "—", icon, "neutral", desc)


def _why_empty(rows: list[dict], otherwise: str = "nicht abrufbar") -> str:
    """Warum es zu einer Verbindung nichts zu zeigen gibt."""
    if not any(r["enabled"] for r in rows):
        return "Verbindung deaktiviert"
    return "wird geladen" if update_status.last_refresh() is None else otherwise


def _safe(build: Callable[[], list[dict]], rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    try:
        return build()
    except Exception:  # Kennzahlen sind Beiwerk — die Seite muss auch ohne sie kommen
        log.exception("Kennzahlen nicht berechenbar")
        return [_connections(rows)]


# --- Proxmox und UniFi ---------------------------------------------------------

def proxmox(sources: list[dict]) -> list[dict]:
    def build() -> list[dict]:
        cards = [_connections(sources, "Quellen", "server")]
        ids = {s["id"] for s in sources}
        adopted = sum(1 for e in models.list_entries(type_="host") if _opts(e).get("source_id") in ids)
        data = backup.overview() if any(s["enabled"] for s in sources) else None
        if not data or not data["has_data"]:
            return cards + [
                _unavailable("Gäste", "container", "noch kein Stand — wird kurz nach dem Start gelesen"),
                card("Im Hub", adopted, "import", "primary" if adopted else "neutral", "aus Proxmox übernommene Maschinen"),
            ]
        nodes = sorted({n["name"] for s in data["sources"]
                        for n in ((s["snapshot"] or {}).get("data") or {}).get("nodes") or [] if n.get("name")})
        guests = data["guests"]
        lxc = sum(1 for g in guests if g.get("type") == "lxc")
        known = sum(1 for g in guests if g.get("entry"))
        counts, missing = data["counts"], len(guests) - known
        rated = counts["ok"] + counts["warn"] + counts["error"]
        tone = {"error": "error", "warn": "warning", "ok": "success"}.get(data["overall"], "neutral")
        return cards + [
            card("Proxmox-Hosts", len(nodes), "hard-drive", "primary" if nodes else "neutral", ", ".join(nodes) or "keiner gelesen"),
            card("Gäste", len(guests), "container", "info" if guests else "neutral", f"{lxc} LXC · {len(guests) - lxc} VMs"),
            card("Im Hub", f"{known} / {len(guests)}", "import", "success" if guests and not missing else "neutral",
                 f"{missing} noch nicht übernommen" if missing else "alle als Maschine angelegt"),
            card("Backup", f"{counts['ok']} / {rated}", "archive", tone,
                 (_n(counts["error"], "Fehler", "Fehler") if counts["error"]
                  else (_n(counts["warn"], "Warnung", "Warnungen") if counts["warn"] else "alle gesichert")), "/backup"),
        ]
    return _safe(build, sources)


def unifi(sources: list[dict]) -> list[dict]:
    def build() -> list[dict]:
        cards = [_connections(sources, "Quellen", "wifi")]
        ids = {s["id"] for s in sources}
        hosts = models.list_entries(type_="host")
        adopted = sum(1 for e in hosts if _opts(e).get("source_id") in ids)
        active = [s for s in sources if s["enabled"]]
        snaps, errors = network.snapshots(active) if active else ([], [])
        if not snaps:
            cards.append(_unavailable("Clients", "network", "nicht abrufbar" if errors else "Quelle deaktiviert"))
        else:
            devices = [d for s in snaps for d in s.get("devices") or []]
            clients = [c for s in snaps for c in s.get("clients") or []]
            offline = sum(1 for d in devices if not d.get("online"))
            wired = sum(1 for c in clients if c.get("wired"))
            addresses = {str(h["target_address"]) for h in hosts if h["target_address"]}
            known = sum(1 for c in clients if c.get("ip") and str(c["ip"]) in addresses)
            cards += [
                card("Netzwerkgeräte", len(devices), "waypoints", "warning" if offline else ("primary" if devices else "neutral"),
                     f"{offline} offline" if offline else "Switches, Access Points, Gateway", "/topology"),
                card("Clients", len(clients), "network", "info" if clients else "neutral",
                     f"{len(clients) - wired} WLAN · {wired} Kabel"),
                card("Davon im Hub", known, "server", "success" if known else "neutral",
                     f"{len(clients) - known} ohne Eintrag" if len(clients) - known else "alle als Maschine angelegt"),
            ]
        cards.append(card("Übernommen", adopted, "import", "primary" if adopted else "neutral", "aus UniFi angelegte Maschinen"))
        return cards
    return _safe(build, sources)


# --- Dockhand und Update Dashboard (aus dem Update-Stand) -------------------------

def dockhand(connections: list[dict]) -> list[dict]:
    def build() -> list[dict]:
        cards = [_connections(connections)]
        ids = {c["id"] for c in connections}
        linked = sum(1 for e in models.list_entries(type_="service") if _opts(e).get("dockhand_container_id"))
        link_card = card("Verknüpft", linked, "link", "success" if linked else "neutral",
                         "Dienst mit Container" if linked == 1 else "Dienste mit Container")
        envs = [env for cid, env in update_status._all_envs() if cid in ids]
        if not envs:
            return cards + [_unavailable("Umgebungen", "layers", _why_empty(connections)), link_card]
        containers = [c for env in envs for c in env["containers"] or []]
        running = sum(1 for c in containers if c.get("state") == "running")
        pending = sum(len(env["pending"]) for env in envs)
        affected = sum(1 for env in envs if env["pending"])
        failed = sum(1 for env in envs if env.get("error"))
        return cards + [
            card("Umgebungen", len(envs), "layers", "warning" if failed else "info",
                 f"{failed} nicht abrufbar" if failed else "Docker-Hosts"),
            card("Container", len(containers), "container", "info" if containers else "neutral",
                 f"{running} laufen" + (f" · {len(containers) - running} gestoppt" if len(containers) - running else "")),
            card("Updates", pending, "package-check", "warning" if pending else "success",
                 f"in {_n(affected, 'Umgebung', 'Umgebungen')}" if pending else "alle Images aktuell",
                 "/attention#updates" if pending else None),
            link_card,
        ]
    return _safe(build, connections)


def dashboards(rows: list[dict]) -> list[dict]:
    def build() -> list[dict]:
        cards = [_connections(rows)]
        ids = {r["id"] for r in rows}
        systems = [s for did, s in update_status._systems() if did in ids]
        if not systems:
            return cards + [_unavailable("Systeme", "server", _why_empty(rows))]
        free = [s for s in update_status.unassigned(models.list_entries())["systems"] if s["dashboard_id"] in ids]
        packages = sum(int(s.get("updateCount") or 0) for s in systems)
        behind = sum(1 for s in systems if int(s.get("updateCount") or 0))
        security = sum(int(s.get("securityCount") or 0) for s in systems)
        reboot = sum(1 for s in systems if s.get("needsReboot"))
        return cards + [
            card("Systeme", len(systems), "server", "primary",
                 f"{len(free)} ohne Maschine im Hub" if free else "alle einer Maschine zugeordnet",
                 "/updates/assign" if free else None),
            card("Paket-Updates", packages, "package-check", "warning" if packages else "success",
                 f"auf {_n(behind, 'System', 'Systemen')}" if packages else "alles aktuell",
                 "/attention#updates" if packages else None),
            card("Sicherheit", security, "shield-check", "error" if security else "success",
                 "Sicherheits-Updates offen" if security else "keine offen"),
            card("Neustart nötig", reboot, "rotate-ccw", "warning" if reboot else "neutral",
                 "nach Kernel- oder Bibliotheks-Update" if reboot else "nirgends"),
        ]
    return _safe(build, rows)


# --- Uptime Kuma -----------------------------------------------------------------

def uptimekuma_cards(connections: list[dict]) -> list[dict]:
    def build() -> list[dict]:
        cards = [_connections(connections)]
        linked = sum(1 for e in models.list_entries() if _opts(e).get("kuma_monitor_id"))
        total = len(models.list_entries())
        link_card = card("Verknüpft", f"{linked} / {total}", "link", "success" if linked else "neutral",
                         "Einträge mit Monitor")
        active = [c for c in connections if c["enabled"]]
        status_map, errors = uptimekuma.statuses(active) if active else ({}, [])
        if not status_map:
            why = "nicht abrufbar" if errors else ("keine aktiven Monitore" if active else "Verbindung deaktiviert")
            return cards + [_unavailable("Monitore", "activity", why), link_card]
        states = [info.get("status") for info in status_map.values()]
        down = [info.get("name") or "?" for info in status_map.values() if info.get("status") == 0]
        other = sum(1 for s in states if s not in (0, 1))
        return cards + [
            card("Monitore", len(states), "activity", "primary", f"{other} ausstehend oder in Wartung" if other else "aktiv überwacht"),
            card("Online", states.count(1), "circle-check", "success" if states.count(1) else "neutral", "antworten"),
            card("Offline", len(down), "heart-pulse", "error" if down else "success",
                 ", ".join(sorted(down)[:3]) + (" …" if len(down) > 3 else "") if down else "alles erreichbar",
                 "/attention#offline" if down else None),
            link_card,
        ]
    return _safe(build, connections)


# --- Termix ----------------------------------------------------------------------

def _termix_hosts(connection: dict, builder: Callable) -> tuple[Optional[list[dict]], Optional[str]]:
    cached = _termix_cache.get(connection["id"])
    if cached and time.time() - cached[0] < TERMIX_TTL_SECONDS:
        return cached[1], cached[2]
    client = builder(connection)
    try:
        hosts, error = client.list_hosts(), None
    except TermixError as exc:
        hosts, error = None, str(exc)
    finally:
        client.close()
    _termix_cache[connection["id"]] = (time.time(), hosts, error)
    return hosts, error


def forget_termix(connection_id: Optional[int] = None) -> None:
    """Nach Anlegen oder Umstellen eines Hosts: die gemerkte Liste verwerfen."""
    if connection_id is None:
        _termix_cache.clear()
    else:
        _termix_cache.pop(connection_id, None)


def termix(connections: list[dict], builder: Callable = build_termix_client) -> list[dict]:
    def build() -> list[dict]:
        cards = [_connections(connections)]
        known: set[str] = set()
        total, reached = 0, False
        for connection in connections:
            if not connection["enabled"]:
                continue
            hosts, _ = _termix_hosts(connection, builder)
            if hosts is None:
                continue
            reached = True
            total += len(hosts)
            known |= {str(h.get("ip")) for h in hosts if h.get("ip")}
        if not reached:
            why = "nicht abrufbar" if any(c["enabled"] for c in connections) else "Verbindung deaktiviert"
            return cards + [_unavailable("SSH-Hosts", "square-terminal", why)]
        machines = [e for e in models.list_entries(type_="host") if e["enabled"]]
        by_name = [e for e in machines if e["name"] in known]
        by_ip = [e for e in machines if e["name"] not in known and e["target_address"] and str(e["target_address"]) in known]
        missing = len(machines) - len(by_name) - len(by_ip)
        return cards + [
            card("SSH-Hosts", total, "square-terminal", "primary" if total else "neutral", "in Termix angelegt"),
            card("Hinterlegt", f"{len(by_name)} / {len(machines)}", "circle-check",
                 "success" if by_name else "neutral", "Maschinen mit Domainnamen"),
            card("Nur mit IP", len(by_ip), "shuffle", "warning" if by_ip else "neutral",
                 "auf Domainnamen umstellen" if by_ip else "keine"),
            card("Fehlen", missing, "plus", "info" if missing else "success",
                 "noch nicht in Termix" if missing else "alle Maschinen angelegt"),
        ]
    return _safe(build, connections)


# --- Dashy -----------------------------------------------------------------------

def dashy(connections: list[dict], format_time: Callable[[Optional[str]], str] = str) -> list[dict]:
    def build() -> list[dict]:
        cards = [_connections(connections)]
        newest = [b[0] for b in (models.list_dashy_backups(c["id"]) for c in connections) if b]
        summary = models.dashy_backup_summary()
        count = sum(summary.get(c["id"], {}).get("count", 0) for c in connections)
        last = max((b["created_at"] for b in newest), default=None)
        if newest:
            items = sum(int(b["stats"].get("items") or 0) for b in newest)
            sections = sum(int(b["stats"].get("sections") or 0) for b in newest)
            files = sum(int(b["stats"].get("files") or 0) for b in newest)
            cards.append(card("Einträge", items, "layout-grid", "secondary" if items else "neutral",
                              f"{_n(sections, 'Sektion', 'Sektionen')} in {_n(files, 'Datei', 'Dateien')} · Stand der letzten Sicherung"))
        else:
            cards.append(_unavailable("Einträge", "layout-grid", "bekannt ab der ersten Sicherung"))
        hours = settings.get_int("dashy_backup_hours")
        cards += [
            card("Sicherungen", count, "archive", "success" if count else "warning",
                 f"letzte {format_time(last)}" if last else "noch keine angelegt"),
            card("Automatisch", f"alle {hours} Std" if hours else "aus", "clock", "primary" if hours else "neutral",
                 f"behält die letzten {settings.get_int('dashy_backup_keep')}" if hours else "nur von Hand"),
        ]
        return cards
    return _safe(build, connections)
