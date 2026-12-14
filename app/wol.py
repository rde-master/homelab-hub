"""Wake-on-LAN: eine schlafende Maschine über ihr Netzwerk aufwecken.

Gesendet wird das übliche „Magic Packet“ (sechsmal 0xFF, dann sechzehnmal die
MAC-Adresse) per UDP an Port 9 — an die Broadcast-Adresse des Netzes der Maschine
und an 255.255.255.255, je dreimal.

**Woher die MAC-Adresse kommt** (`resolver()`), in dieser Reihenfolge: von Hand an
der Maschine eingetragen; die Verknüpfung mit einem UniFi-Gerät (dort ist die MAC
die Kennung); was UniFi zuletzt unter der Adresse der Maschine gesehen hat
(app/devices.py).

**Grenzen:** Das Paket ist ein Broadcast und bleibt im eigenen Netzsegment. Der Hub
muss also im selben Netz stehen wie die Maschine — im Docker-Container nur mit
`network_mode: host`; mit dem üblichen Bridge-Netz kommt das Paket nicht im
Heimnetz an. Die Maschine selbst muss Wake-on-LAN eingeschaltet haben (BIOS,
Netzwerkkarte). Ob sie aufwacht, lässt sich nicht bestätigen; das zeigt danach die
Erreichbarkeit.
"""
from __future__ import annotations

import ipaddress
import json
import socket
from typing import Any, Callable, Optional

from app import devices, models

PORT = 9
REPEAT = 3


def packet(mac: str) -> bytes:
    clean = devices.clean_mac(mac)
    if not clean:
        raise ValueError("keine gültige MAC-Adresse")
    return b"\xff" * 6 + bytes.fromhex(clean.replace(":", "")) * 16


def _options(entry: dict) -> dict:
    raw = entry.get("options")
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def resolver() -> Callable[[dict], Optional[dict]]:
    """Liefert eine Funktion Maschine → {"mac", "origin"} (oder `None`). Die Nachschlagelisten
    werden einmal geladen — die Übersicht fragt für jede Maschine."""
    unifi = {s["id"] for s in models.list_sources(kind="unifi")}
    by_ip = {}
    for d in models.list_net_devices():   # zuletzt Gesehenes zuerst
        if d["ip"]:
            by_ip.setdefault(d["ip"], d["mac"])

    def mac_for(entry: dict) -> Optional[dict]:
        if entry.get("type") != "host" or entry.get("external"):
            return None
        opts = _options(entry)
        manual = devices.clean_mac(opts.get("wol_mac"))
        if manual:
            return {"mac": manual, "origin": "von Hand eingetragen"}
        linked = devices.clean_mac(opts.get("source_ref")) if opts.get("source_id") in unifi else None
        if linked:
            return {"mac": linked, "origin": "aus der Verknüpfung mit UniFi"}
        seen = by_ip.get(str(entry.get("target_address") or "").strip())
        return {"mac": seen, "origin": "zuletzt von UniFi unter dieser Adresse gesehen"} if seen else None

    return mac_for


def mac_for(entry: dict) -> Optional[dict]:
    return resolver()(entry)


def _network(ip: ipaddress.IPv4Address) -> ipaddress.IPv4Network:
    """Das Netz der Adresse: das kleinste passende aus der IP-Verwaltung, sonst /24."""
    best: Optional[ipaddress.IPv4Network] = None
    for cat in models.list_ip_categories():
        try:
            net = ipaddress.ip_network(str(cat.get("network") or ""), strict=False)
        except ValueError:
            continue
        if net.version == 4 and ip in net and net.prefixlen < 31 and (best is None or net.prefixlen > best.prefixlen):
            best = net
    return best or ipaddress.ip_network(f"{ip}/24", strict=False)


def targets(address: Any) -> tuple[list[str], Optional[ipaddress.IPv4Network]]:
    """Wohin gesendet wird: (Broadcast-Adressen, Netz der Maschine oder `None` ohne IPv4-Adresse)."""
    try:
        ip = ipaddress.ip_address(str(address or "").strip())
    except ValueError:
        return ["255.255.255.255"], None
    if ip.version != 4:
        return ["255.255.255.255"], None
    net = _network(ip)
    return [str(net.broadcast_address), "255.255.255.255"], net


def _local_address(target: str) -> Optional[ipaddress.IPv4Address]:
    """Mit welcher eigenen Adresse der Hub die Maschine erreichen würde (es wird nichts gesendet)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((target, PORT))
        return ipaddress.ip_address(probe.getsockname()[0])
    except (OSError, ValueError):
        return None
    finally:
        probe.close()


def wake(entry: dict) -> dict:
    """Aufweck-Paket senden. Zurück: {"mac", "origin", "sent": [Adressen], "errors": [...],
    "same_net": True/False/None} — `same_net` False heißt: der Hub steht nicht im Netz der
    Maschine, das Paket kommt dort vermutlich nicht an."""
    found = mac_for(entry)
    if not found:
        raise ValueError("Für diese Maschine ist keine MAC-Adresse bekannt — an der Maschine eintragen.")
    data = packet(found["mac"])
    addresses, net = targets(entry.get("target_address"))
    result: dict = {**found, "sent": [], "errors": [], "same_net": None}
    if net is not None:
        local = _local_address(str(net.broadcast_address - 1))
        result["same_net"] = None if local is None else local in net
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for address in addresses:
            try:
                for _ in range(REPEAT):
                    sock.sendto(data, (address, PORT))
                result["sent"].append(address)
            except OSError as exc:
                result["errors"].append(f"{address}: {exc.strerror or exc}")
    finally:
        sock.close()
    return result
