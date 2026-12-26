"""IP-Adressverwaltung: Kategorien (Netze bzw. Bereiche daraus), manuelle
Reservierungen und die Frage, welche Adresse wovon belegt ist.

Belegt ist eine Adresse durch
- einen Eintrag (Maschine oder Dienst) mit dieser Zieladresse,
- eine manuelle Reservierung (einzelne Adresse oder Bereich, z.B. DHCP-Pool),
- eine Vormerkung für etwas Neues, das es noch nicht gibt (Art `planned`):
  Sie hält die Adresse frei, bis der Eintrag angelegt ist — dann gilt sie als
  eingelöst (beim Anlegen im Hub wird sie automatisch aufgehoben),
- einen UniFi-Client, den der Hub nicht kennt (nur wenn UniFi eingerichtet).

Netz- und Broadcast-Adresse eines IPv4-Netzes zählen nicht als nutzbar
(außer bei /31 und /32). Liegt eine Adresse in mehreren Kategorien, gehört
sie zur kleinsten — so lassen sich Unterbereiche eines Netzes (z.B. „Server“
in 192.168.1.0/24) als eigene Kategorie führen.
"""
from __future__ import annotations

import ipaddress
from datetime import date
from typing import Any, Optional

from app import hardware, models, network

COLORS = ["primary", "secondary", "accent", "info", "success", "warning", "error", "neutral"]
# Was auf eine vorgemerkte Adresse kommen soll: (Bezeichnung, Symbol, Eintragsart für „Eintrag anlegen“)
PLANNED_TYPES = {"host": ("Maschine", "server", "host"), "service": ("Dienst", "globe", "service"),
                 "device": ("Gerät", "smartphone", "host")}
PLANNED_STATES = {"open": ("offen", "secondary"), "fulfilled": ("eingelöst", "success"),
                  "busy": ("im Netz schon benutzt", "error"), "overdue": ("überfällig", "warning"),
                  "partial": ("teilweise eingelöst", "info")}
MAX_LISTED_FREE = 1024  # so viele freie Einzeladressen höchstens auflisten

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_ip(value: Optional[str]) -> Optional[IPAddress]:
    try:
        return ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None


def validate_category(fields: dict) -> tuple[Optional[dict], Optional[str]]:
    """Formularwerte prüfen und normalisieren. Gibt (Felder, Fehler) zurück."""
    name = (fields.get("name") or "").strip()
    if not name:
        return None, "Name ist Pflicht."
    try:
        net = ipaddress.ip_network((fields.get("network") or "").strip(), strict=False)
    except ValueError:
        return None, "Netz bitte als CIDR angeben, z.B. 192.168.1.0/24."
    first, last = usable_bounds(net)
    start = (fields.get("range_start") or "").strip()
    end = (fields.get("range_end") or "").strip()
    start_ip = parse_ip(start) if start else first
    end_ip = parse_ip(end) if end else last
    if start_ip is None or end_ip is None:
        return None, "Bereichsanfang und -ende müssen IP-Adressen sein."
    if start_ip not in net or end_ip not in net:
        return None, f"Bereich muss innerhalb von {net} liegen."
    if int(start_ip) > int(end_ip):
        return None, "Bereichsanfang liegt hinter dem Bereichsende."
    gateway = (fields.get("gateway") or "").strip()
    if gateway and parse_ip(gateway) is None:
        return None, "Gateway muss eine IP-Adresse sein."
    vlan_raw = str(fields.get("vlan") or "").strip()
    vlan = None
    if vlan_raw:
        if not vlan_raw.isdigit() or not 1 <= int(vlan_raw) <= 4094:
            return None, "VLAN muss zwischen 1 und 4094 liegen."
        vlan = int(vlan_raw)
    color = fields.get("color") if fields.get("color") in COLORS else "primary"
    return {
        "name": name, "network": str(net),
        "range_start": str(start_ip) if start else None, "range_end": str(end_ip) if end else None,
        "gateway": gateway or None, "vlan": vlan, "color": color,
        "note": (fields.get("note") or "").strip() or None,
        "virtual": 1 if str(fields.get("virtual") or "") in ("1", "on", "true") else 0,
    }, None


def validate_reservation(fields: dict) -> tuple[Optional[dict], Optional[str]]:
    """Feste Reservierung (`kind` fixed) oder Vormerkung für Neues (`kind` planned,
    mit `planned_type` und optional `due` als JJJJ-MM-TT)."""
    label = (fields.get("label") or "").strip()
    if not label:
        return None, "Bezeichnung ist Pflicht."
    start = parse_ip(fields.get("address"))
    if start is None:
        return None, "Adresse muss eine IP-Adresse sein."
    end_raw = (fields.get("address_end") or "").strip()
    end = parse_ip(end_raw) if end_raw else None
    if end_raw and end is None:
        return None, "Bereichsende muss eine IP-Adresse sein."
    if end is not None and (end.version != start.version or int(end) < int(start)):
        return None, "Bereichsende muss hinter der Adresse liegen."
    kind = "planned" if fields.get("kind") == "planned" else "fixed"
    planned_type = due = None
    if kind == "planned":
        planned_type = fields.get("planned_type") if fields.get("planned_type") in PLANNED_TYPES else "host"
        due = (fields.get("due") or "").strip() or None
        if due:
            try:
                due = date.fromisoformat(due).isoformat()
            except ValueError:
                return None, "Geplant bis: bitte ein Datum angeben."
    return {
        "address": str(start), "address_end": str(end) if end is not None and end != start else None,
        "label": label, "mac": (fields.get("mac") or "").strip().lower() or None,
        "note": (fields.get("note") or "").strip() or None,
        "kind": kind, "planned_type": planned_type, "due": due,
    }, None


def taken_by_reservation(address: str, address_end: Optional[str] = None) -> Optional[dict]:
    """Erste vorhandene Reservierung/Vormerkung, die sich mit dem Bereich überschneidet."""
    start = parse_ip(address)
    end = parse_ip(address_end) or start
    if start is None:
        return None
    for r in models.list_ip_reservations():
        rs = parse_ip(r["address"])
        re_ = parse_ip(r["address_end"]) or rs
        if rs is None or rs.version != start.version:
            continue
        if int(rs) <= int(end) and int(start) <= int(re_):
            return r
    return None


def usable_bounds(net: ipaddress.IPv4Network | ipaddress.IPv6Network) -> tuple[IPAddress, IPAddress]:
    if net.version == 4 and net.prefixlen < 31:
        return net.network_address + 1, net.broadcast_address - 1
    return net.network_address, net.broadcast_address


def category_bounds(cat: dict) -> tuple[int, int]:
    net = ipaddress.ip_network(cat["network"], strict=False)
    first, last = usable_bounds(net)
    start = parse_ip(cat.get("range_start")) or first
    end = parse_ip(cat.get("range_end")) or last
    return int(start), int(end)


def _ip_str(version: int, value: int) -> str:
    return str(ipaddress.IPv4Address(value) if version == 4 else ipaddress.IPv6Address(value))


# --- Belegung sammeln ------------------------------------------------------

def _kind_label(kind: Optional[str]) -> Optional[str]:
    if not kind or kind == "unknown":
        return None
    return {"lxc": "LXC", "qemu": "VM", "proxmox_node": "Proxmox-Host", "docker": "Docker",
            "server": "Server", "service": "Dienst"}.get(kind, hardware.KIND_LABELS.get(kind, kind))


def _proxmox_link(cache: Optional[dict], ip: str, host_by_ip: dict[str, dict]) -> Optional[dict]:
    """Verbindung einer Maschine zu ihrem Proxmox-Host aus dem Hardware-
    Zwischenspeicher: Host, VMID, Bridge mit physischen Ports, VLAN."""
    if not cache:
        return None
    if cache.get("status") != "success" or not cache.get("data"):
        return {"missing": True, "status": cache.get("status"), "collected_at": cache.get("collected_at")}
    data = cache["data"]
    node, guest = data.get("node"), data.get("guest")
    if not node:
        return None
    link: dict[str, Any] = {
        "node": node.get("name"), "node_ip": node.get("ip"), "source": node.get("source"),
        "node_entry": host_by_ip.get(str(node.get("ip") or "")), "collected_at": cache.get("collected_at"),
        "self": data.get("kind") == "proxmox_node",
    }
    bridges = node.get("bridges") or {}
    if guest:
        nics = guest.get("nics") or []
        nic = next((n for n in nics if ip in (n.get("ipv4") or [])), nics[0] if nics else None)
        bridge = bridges.get((nic or {}).get("bridge") or "") or {}
        link.update({
            "vmid": guest.get("vmid"), "type": "LXC" if guest.get("type") == "lxc" else "VM",
            "status": guest.get("status"), "nic": (nic or {}).get("name"),
            "bridge": (nic or {}).get("bridge"), "vlan": (nic or {}).get("vlan"),
            "ports": [p for p in bridge.get("ports") or [] if p],
        })
    else:
        bridge = next((b for b in bridges.values() if str(b.get("address") or "").split("/")[0] == ip), None) \
            or next((b for b in bridges.values() if b.get("address")), None) or {}
        link.update({"bridge": bridge.get("name"), "ports": [p for p in bridge.get("ports") or [] if p]})
    return link


def collect_usage(include_unifi: bool = True) -> tuple[dict[tuple[int, int], dict], list[str]]:
    """Je Adresse (Version, Wert) alles, was sie belegt. Zweiter Wert:
    Warnungen (z.B. UniFi nicht erreichbar)."""
    usage: dict[tuple[int, int], dict] = {}

    def slot(ip: IPAddress) -> dict:
        return usage.setdefault((ip.version, int(ip)), {
            "ip": str(ip), "version": ip.version, "value": int(ip),
            "hosts": [], "services": [], "reservations": [], "planned": [], "clients": [],
        })

    entries = models.list_entries()
    host_by_ip = {str(e["target_address"]): {"id": e["id"], "name": e["name"]}
                  for e in entries if e["type"] == "host" and e["target_address"]}
    for e in entries:
        ip = parse_ip(e["target_address"])
        if ip is None:
            continue
        item = {"id": e["id"], "name": e["name"], "enabled": bool(e["enabled"]), "note": e["note"],
                "external": bool(e.get("external")), "port": e["target_port"], "scheme": e["scheme"]}
        if e["type"] == "host":
            cache = models.get_hardware_cache(e["id"])
            item["kind"] = _kind_label(((cache or {}).get("data") or {}).get("kind"))
            item["proxmox"] = _proxmox_link(cache, str(ip), host_by_ip)
            slot(ip)["hosts"].append(item)
        else:
            slot(ip)["services"].append(item)

    for r in models.list_ip_reservations():
        start = parse_ip(r["address"])
        if start is None:
            continue
        end = parse_ip(r["address_end"]) or start
        # Bereiche werden nicht einzeln aufgefächert, wenn sie riesig sind.
        if int(end) - int(start) > 65535:
            end = type(start)(int(start) + 65535)
        bucket = "planned" if r.get("kind") == "planned" else "reservations"
        for value in range(int(start), int(end) + 1):
            slot(type(start)(value))[bucket].append(r)

    warnings: list[str] = []
    if include_unifi:
        sources = models.list_sources(kind="unifi", enabled_only=True)
        if sources:
            snaps, warnings = network.snapshots(sources)
            net = network.Network(snaps) if snaps else None
            for snap in snaps:
                for c in snap["clients"]:
                    ip = parse_ip(c.get("ip"))
                    if ip is None:
                        continue
                    up = net.uplink_info(c["ip"], c.get("name")) if net else None
                    slot(ip)["clients"].append({
                        "name": c.get("name"), "mac": c.get("mac"), "wired": c.get("wired"),
                        "uplink": up, "source": snap["source"]["label"],
                    })
            for snap in snaps:
                for d in snap["devices"]:
                    ip = parse_ip(d.get("ip"))
                    if ip is None:
                        continue
                    slot(ip)["clients"].append({
                        "name": d.get("name"), "mac": d.get("mac"), "wired": True, "uplink": None,
                        "source": snap["source"]["label"], "device": network.TYPE_LABELS.get(d.get("type"), "Netzgerät"),
                    })

    for u in usage.values():
        u["status"] = ("used" if u["hosts"] or u["services"] else
                       "reserved" if u["reservations"] else
                       "planned" if u["planned"] else "seen")
        # Vormerkung + Eintrag: eingelöst; Vormerkung + fremdes Gerät im Netz: Adresse ist gar nicht frei.
        u["fulfilled"] = bool(u["planned"]) and u["status"] == "used"
        u["planned_busy"] = u["status"] == "planned" and bool(u["clients"])
        u["conflict"] = len(u["hosts"]) > 1 or len({c["mac"] for c in u["clients"] if c.get("mac")}) > 1
        u["label"] = (u["hosts"][0]["name"] if u["hosts"] else
                      u["reservations"][0]["label"] if u["reservations"] else
                      u["planned"][0]["label"] if u["planned"] else
                      u["services"][0]["name"] if u["services"] else
                      (u["clients"][0]["name"] or u["clients"][0]["mac"]) if u["clients"] else u["ip"])
    return usage, warnings


# --- Auswertung je Kategorie ----------------------------------------------

def assign(categories: list[dict], usage: dict) -> tuple[dict[int, list[dict]], list[dict]]:
    """Adressen den Kategorien zuordnen (die kleinste passende gewinnt).
    Zweiter Wert: belegte Adressen ohne Kategorie."""
    bounds = []
    for cat in categories:
        version = ipaddress.ip_network(cat["network"], strict=False).version
        lo, hi = category_bounds(cat)
        bounds.append((cat["id"], version, lo, hi))
    by_cat: dict[int, list[dict]] = {c["id"]: [] for c in categories}
    orphans = []
    for (version, value), u in sorted(usage.items()):
        matches = [b for b in bounds if b[1] == version and b[2] <= value <= b[3]]
        if matches:
            best = min(matches, key=lambda b: b[3] - b[2])
            by_cat[best[0]].append(u)
        elif u["status"] not in ("reserved", "planned"):
            orphans.append(u)
    return by_cat, orphans


def free_blocks(version: int, lo: int, hi: int, taken: list[int],
                spans: Optional[list[tuple[int, int]]] = None) -> list[dict]:
    """Zusammenhängende freie Bereiche zwischen `lo` und `hi`; `taken` sind
    belegte Einzeladressen, `spans` belegte Bereiche (Unterkategorien)."""
    intervals = sorted([(v, v) for v in set(taken)] + list(spans or []))
    blocks, cursor = [], lo
    for a, b in intervals:
        if b < lo or a > hi:
            continue
        if a > cursor:
            blocks.append((cursor, a - 1))
        cursor = max(cursor, b + 1)
    if cursor <= hi:
        blocks.append((cursor, hi))
    return [{"start": _ip_str(version, a), "end": _ip_str(version, b), "size": b - a + 1} for a, b in blocks]


def children_of(cat: dict, categories: list[dict]) -> list[dict]:
    """Andere, kleinere Kategorien, die ganz innerhalb von `cat` liegen."""
    version = ipaddress.ip_network(cat["network"], strict=False).version
    lo, hi = category_bounds(cat)
    found = []
    for c in categories:
        if c["id"] == cat["id"] or ipaddress.ip_network(c["network"], strict=False).version != version:
            continue
        clo, chi = category_bounds(c)
        if lo <= clo and chi <= hi and (chi - clo) < (hi - lo):
            found.append(c)
    return found


def _merged_spans(children: list[dict]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for a, b in sorted(category_bounds(c) for c in children):
        if merged and a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def summarize(cat: dict, addresses: list[dict], children: Optional[list[dict]] = None) -> dict:
    """Kennzahlen einer Kategorie. Adressen in Unterkategorien zählen dort,
    nicht hier — weder als frei noch als belegt."""
    version = ipaddress.ip_network(cat["network"], strict=False).version
    lo, hi = category_bounds(cat)
    spans = _merged_spans(children or [])
    delegated = sum(b - a + 1 for a, b in spans)
    size = hi - lo + 1 - delegated
    gateway = parse_ip(cat.get("gateway"))
    gateway_value = int(gateway) if gateway is not None and lo <= int(gateway) <= hi else None
    if gateway_value is not None and any(a <= gateway_value <= b for a, b in spans):
        gateway_value = None
    taken = [a["value"] for a in addresses]
    if gateway_value is not None:
        taken.append(gateway_value)
    used = sum(1 for a in addresses if a["status"] == "used")
    reserved = sum(1 for a in addresses if a["status"] == "reserved")
    planned = sum(1 for a in addresses if a["status"] == "planned")
    seen = sum(1 for a in addresses if a["status"] == "seen")
    gw_extra = 1 if gateway_value is not None and gateway_value not in {a["value"] for a in addresses} else 0
    free = size - len(addresses) - gw_extra
    blocks = free_blocks(version, lo, hi, taken, spans)
    return {
        "category": cat, "version": version,
        "start": _ip_str(version, lo), "end": _ip_str(version, hi), "size": size,
        "used": used + gw_extra, "reserved": reserved, "planned": planned, "seen": seen, "free": free,
        "percent": round(100 * (size - free) / size) if size else 0,
        "percent_used": round(100 * (used + gw_extra) / size, 1) if size else 0,
        "percent_reserved": round(100 * reserved / size, 1) if size else 0,
        "percent_planned": round(100 * planned / size, 1) if size else 0,
        "percent_seen": round(100 * seen / size, 1) if size else 0,
        "next_free": [blocks[0]["start"]] if blocks else [],
        "free_blocks": blocks,
        "addresses": addresses,
        "hosts": sum(len(a["hosts"]) for a in addresses),
        "services": sum(len(a["services"]) for a in addresses),
        "conflicts": sum(1 for a in addresses if a["conflict"]),
        "gateway": str(gateway) if gateway is not None else None,
        "delegated": delegated, "children": children or [], "spans": spans,
        "proxmox_nodes": proxmox_nodes(addresses) if cat.get("virtual") else [],
    }


def proxmox_nodes(addresses: list[dict]) -> list[dict]:
    """Proxmox-Hosts, auf denen die Maschinen des Bereichs laufen, mit
    Anzahl der Gäste; Maschinen ohne bekannten Host unter node=None."""
    nodes: dict[Optional[str], dict] = {}
    for a in addresses:
        for h in a["hosts"]:
            link = h.get("proxmox") or {}
            if link.get("self"):
                continue
            name = link.get("node") if not link.get("missing") else None
            n = nodes.setdefault(name, {"node": name, "node_ip": link.get("node_ip"),
                                        "node_entry": link.get("node_entry"), "guests": 0,
                                        "bridges": set()})
            n["guests"] += 1
            if link.get("bridge"):
                n["bridges"].add(link["bridge"])
    result = [{**n, "bridges": sorted(n["bridges"])} for n in nodes.values()]
    return sorted(result, key=lambda n: (n["node"] is None, n["node"] or ""))


def overview(include_unifi: bool = True) -> dict[str, Any]:
    categories = models.list_ip_categories()
    usage, warnings = collect_usage(include_unifi)
    by_cat, orphans = assign(categories, usage)
    summaries = [summarize(c, by_cat[c["id"]], children_of(c, categories)) for c in categories]
    plans = planned_list(usage, categories)
    return {
        "summaries": summaries, "orphans": orphans, "warnings": warnings,
        "suggestions": suggest_networks(orphans), "planned": plans,
        "totals": {
            "categories": len(categories),
            "size": sum(s["size"] for s in summaries),
            "used": sum(s["used"] for s in summaries),
            "reserved": sum(s["reserved"] for s in summaries),
            "planned": len(plans),
            "planned_open": sum(1 for p in plans if p["state"] in ("open", "overdue", "partial")),
            "planned_attention": sum(1 for p in plans if p["state"] in ("fulfilled", "busy", "overdue")),
            "seen": sum(s["seen"] for s in summaries),
            "free": sum(s["free"] for s in summaries),
            "orphans": len(orphans),
        },
    }


def detail(category_id: int, include_unifi: bool = True) -> Optional[dict]:
    cat = models.get_ip_category(category_id)
    if not cat:
        return None
    categories = models.list_ip_categories()
    usage, warnings = collect_usage(include_unifi)
    by_cat, _ = assign(categories, usage)
    summary = summarize(cat, by_cat[cat["id"]], children_of(cat, categories))
    summary["warnings"] = warnings
    summary["full_list_possible"] = summary["size"] <= MAX_LISTED_FREE
    return summary


def full_list(summary: dict) -> list[dict]:
    """Jede Adresse des Bereichs, frei oder belegt (nur für kleine Bereiche).
    Unterkategorien erscheinen als eine Zeile je Bereich."""
    version = summary["version"]
    lo, hi = category_bounds(summary["category"])
    by_value = {a["value"]: a for a in summary["addresses"]}
    gateway = parse_ip(summary.get("gateway"))
    child_at = {category_bounds(c)[0]: c for c in summary["children"]}
    rows = []
    value = lo - 1
    while value < hi:
        value += 1
        span = next(((a, b) for a, b in summary["spans"] if a <= value <= b), None)
        if span:
            names = [c for start, c in sorted(child_at.items()) if span[0] <= start <= span[1]]
            rows.append({"ip": _ip_str(version, span[0]), "ip_end": _ip_str(version, span[1]), "value": span[0],
                         "status": "child", "children": names, "size": span[1] - span[0] + 1})
            value = span[1]
            continue
        if value in by_value:
            rows.append(by_value[value])
        elif gateway is not None and int(gateway) == value:
            rows.append({"ip": _ip_str(version, value), "value": value, "status": "gateway",
                         "hosts": [], "services": [], "reservations": [], "planned": [], "clients": [], "conflict": False,
                         "label": "Gateway"})
        else:
            rows.append({"ip": _ip_str(version, value), "value": value, "status": "free"})
    return rows


def suggest_networks(orphans: list[dict]) -> list[dict]:
    """/24-Netze (IPv4), in denen belegte Adressen ohne Kategorie liegen."""
    counts: dict[str, int] = {}
    for o in orphans:
        if o["version"] != 4:
            continue
        net = ipaddress.ip_network(f"{o['ip']}/24", strict=False)
        counts[str(net)] = counts.get(str(net), 0) + 1
    return [{"network": n, "count": c} for n, c in sorted(counts.items(), key=lambda kv: -kv[1])]


def next_free_in(category_id: int) -> Optional[str]:
    """Erste freie Adresse einer Kategorie (ohne UniFi, schnell)."""
    d = detail(category_id, include_unifi=False)
    return d["next_free"][0] if d and d["next_free"] else None


# --- Vormerkungen für Neues --------------------------------------------------

def category_of(ip: IPAddress, categories: list[dict]) -> Optional[dict]:
    """Kleinste Kategorie, in der die Adresse liegt."""
    best = None
    for c in categories:
        if ipaddress.ip_network(c["network"], strict=False).version != ip.version:
            continue
        lo, hi = category_bounds(c)
        if lo <= int(ip) <= hi and (best is None or hi - lo < best[0]):
            best = (hi - lo, c)
    return best[1] if best else None


def planned_list(usage: dict, categories: list[dict], today: Optional[date] = None) -> list[dict]:
    """Alle Vormerkungen mit Zustand: offen, eingelöst (ein Eintrag benutzt die Adresse),
    im Netz schon benutzt (fremdes Gerät), überfällig (Datum vorbei) bzw. teilweise eingelöst."""
    today = today or date.today()
    out = []
    for r in models.list_ip_reservations():
        if r.get("kind") != "planned":
            continue
        start = parse_ip(r["address"])
        if start is None:
            continue
        end = parse_ip(r["address_end"]) or start
        size = int(end) - int(start) + 1
        slots = [usage.get((start.version, v)) for v in range(int(start), min(int(end), int(start) + 4095) + 1)]
        slots = [u for u in slots if u]
        entries = [h for u in slots for h in (u["hosts"] + u["services"])]
        used = sum(1 for u in slots if u["status"] == "used")
        busy = [c for u in slots if u["status"] == "planned" for c in u["clients"]]
        overdue = bool(r.get("due")) and r["due"] < today.isoformat()
        if used and used >= size:
            state = "fulfilled"
        elif busy:
            state = "busy"
        elif overdue:
            state = "overdue"
        elif used:
            state = "partial"
        else:
            state = "open"
        label, icon, entry_type = PLANNED_TYPES.get(r.get("planned_type") or "host", PLANNED_TYPES["host"])
        cat = category_of(start, categories)
        out.append({**r, "size": size, "state": state, "state_label": PLANNED_STATES[state][0],
                    "state_variant": PLANNED_STATES[state][1], "type_label": label, "type_icon": icon,
                    "entry_type": entry_type, "entries": entries, "clients": busy, "used": used,
                    "category": cat, "overdue": overdue})
    order = {"busy": 0, "fulfilled": 1, "overdue": 2, "partial": 3, "open": 4}
    out.sort(key=lambda p: (order[p["state"]], p.get("due") or "9999", p["address"]))
    return out


def planned_state() -> list[dict]:
    """Vormerkungen ohne UniFi-Abfrage (schnell) — für Handlungsbedarf und Eintragsformular."""
    usage, _ = collect_usage(include_unifi=False)
    return planned_list(usage, models.list_ip_categories())


MAX_PLANNED_AT_ONCE = 32


def create_reservations(values: dict, category_id: Optional[int] = None, count: int = 1,
                        actor: Optional[str] = None) -> tuple[list[dict], Optional[str]]:
    """Feste Reservierung oder Vormerkung anlegen (Formular der IP-Seite und MCP). Eine Vormerkung
    ohne Adresse, aber mit Kategorie nimmt die nächste(n) freie(n) Adresse(n) dort (`count`, höchstens
    MAX_PLANNED_AT_ONCE). Zurück: (angelegte Felder, Fehler) — bei einem Fehler wird nichts angelegt."""
    from app import audit
    planned = values.get("kind") == "planned"
    count = max(1, min(MAX_PLANNED_AT_ONCE, int(count or 1)))
    if planned and not str(values.get("address") or "").strip() and category_id is not None:
        category = models.get_ip_category(category_id)
        if not category:
            return [], "Kategorie nicht gefunden."
        addresses = free_addresses(category["id"], count)
        if len(addresses) < count:
            return [], f"In „{category['name']}“ sind nur noch {len(addresses)} Adressen frei."
    else:
        addresses = [str(values.get("address") or "")]
    checked = []
    usage = None
    for index, address in enumerate(addresses):
        label = values.get("label") or ""
        if len(addresses) > 1:
            label = f"{label.strip()} ({index + 1}/{len(addresses)})"
        fields, error = validate_reservation({**values, "address": address, "label": label})
        if error:
            return [], error
        if planned:
            clash = taken_by_reservation(fields["address"], fields["address_end"])
            if clash:
                what = "vorgemerkt" if clash.get("kind") == "planned" else "reserviert"
                return [], f"{fields['address']} ist schon {what}: {clash['label']}"
            if usage is None:
                usage, _ = collect_usage(include_unifi=False)
            start = parse_ip(fields["address"])
            end = parse_ip(fields["address_end"]) or start
            busy = next((u for v in range(int(start), min(int(end), int(start) + 4095) + 1)
                         if (u := usage.get((start.version, v))) and u["status"] == "used"), None)
            if busy:
                return [], f"{busy['ip']} ist schon belegt: {busy['label']}"
        checked.append(fields)
    for fields in checked:
        models.create_ip_reservation(**fields, created_by=actor)
    first = checked[0]
    audit.log("ipam", "vormerkung_angelegt" if planned else "reservierung_angelegt", actor=actor,
              label=values.get("label"), adressen=[c["address"] for c in checked], address_end=first["address_end"],
              art=first["planned_type"], bis=first["due"])
    return checked, None


def free_addresses(category_id: int, count: int = 1) -> list[str]:
    """Die ersten `count` freien Adressen einer Kategorie (ohne UniFi)."""
    d = detail(category_id, include_unifi=False)
    found: list[str] = []
    if not d:
        return found
    for block in d["free_blocks"]:
        first = parse_ip(block["start"])
        for offset in range(min(block["size"], count - len(found))):
            found.append(str(type(first)(int(first) + offset)))
        if len(found) >= count:
            break
    return found


def redeem(address: Optional[str]) -> list[dict]:
    """Ein Eintrag mit dieser Adresse wurde angelegt: passende Einzel-Vormerkungen aufheben.
    Zurück: die aufgehobenen Vormerkungen."""
    ip = parse_ip(address)
    if ip is None:
        return []
    done = []
    for r in models.list_ip_reservations():
        if r.get("kind") == "planned" and not r["address_end"] and parse_ip(r["address"]) == ip:
            models.delete_ip_reservation(r["id"])
            done.append(r)
    return done
