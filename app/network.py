"""Netzwerk-Infrastruktur aus UniFi: Router, Switches, Access Points und
die Frage, an welchem Port welcher Switch eine Maschine steckt.

Gelesen wird nur, auf Anforderung (Topologie), mit kurzem Zwischenspeicher —
ein Aufruf bei jedem Laden wäre langsam und bei einem nicht erreichbaren
Controller unzuverlässig. Auch Fehler werden kurz gemerkt.

Die Zuordnung Eintrag → Port läuft über die IP (zweiter Versuch: Name) des
UniFi-Clients. Hängt eine Maschine an einem Proxmox-Host (VMs/LXCs teilen
sich dessen Port), meldet UniFi als „Switch“ die MAC des Proxmox-Hosts, der
selbst nur ein Client ist; `locate` folgt dieser Kette bis zum echten Switch
und vermerkt den Zwischenschritt in `via`.
"""
from __future__ import annotations

import time
from typing import Optional

from app.sources import SourceError, build_source_adapter

CACHE_TTL_SECONDS = 60
GATEWAY_TYPES = {"udm", "ugw", "uxg", "ucg"}
TYPE_LABELS = {"usw": "Switch", "uap": "Access Point", "udm": "Router", "ugw": "Router", "uxg": "Router",
               "ucg": "Router", "umbb": "LTE-Modem"}

_cache: dict[int, tuple[float, Optional[dict], Optional[str]]] = {}


def clear_cache() -> None:
    _cache.clear()


def snapshots(sources: list[dict]) -> tuple[list[dict], list[str]]:
    """Schnappschüsse aller aktiven UniFi-Quellen; unerreichbare werden als
    Fehlertext gemeldet, die übrigen bleiben nutzbar."""
    found, errors = [], []
    for source in sources:
        cached = _cache.get(source["id"])
        if cached is None or time.time() - cached[0] > CACHE_TTL_SECONDS:
            adapter = build_source_adapter(source)
            try:
                data, error = adapter.network_snapshot(), None
            except SourceError as exc:
                data, error = None, str(exc)
            finally:
                adapter.close()
            cached = (time.time(), data, error)
            _cache[source["id"]] = cached
        _, data, error = cached
        if data:
            found.append({**data, "source": source})
        if error:
            errors.append(error)
    return found, errors


class Network:
    def __init__(self, snaps: list[dict]):
        self.devices: dict[str, dict] = {}
        self.clients_by_mac: dict[str, dict] = {}
        self.clients_by_ip: dict[str, dict] = {}
        self.clients_by_name: dict[str, dict] = {}
        for snap in snaps:
            for d in snap["devices"]:
                self.devices[d["mac"]] = {**d, "source_label": snap["source"]["label"], "source_url": snap["source"]["url"]}
            for c in snap["clients"]:
                if c["mac"]:
                    self.clients_by_mac[c["mac"]] = c
                if c["ip"]:
                    self.clients_by_ip[c["ip"]] = c
                if c["name"]:
                    self.clients_by_name.setdefault(c["name"].lower(), c)

    def locate(self, ip: Optional[str], name: Optional[str] = None) -> Optional[dict]:
        """`{"device", "port", "wired", "via"}` — `None`, wenn UniFi die
        Maschine nicht kennt oder die Kette nicht bis zu einem Gerät führt."""
        client = self.clients_by_ip.get(ip or "") or self.clients_by_name.get((name or "").lower())
        if not client:
            return None
        if not client["wired"]:
            ap = self.devices.get(client["ap_mac"] or "")
            return {"device": ap, "port": None, "wired": False, "via": None} if ap else None
        mac, port, via = client["sw_mac"], client["sw_port"], None
        for _ in range(4):
            if mac in self.devices:
                return {"device": self.devices[mac], "port": port, "wired": True, "via": via}
            hop = self.clients_by_mac.get(mac or "")
            if not hop or not hop["sw_mac"]:
                return None
            via = via or hop["name"] or hop["ip"]
            mac, port = hop["sw_mac"], hop["sw_port"]
        return None

    def chain_to_gateway(self, mac: str) -> list[dict]:
        """Geräte vom Router bis zu `mac` (einschließlich), je mit dem Port,
        an dem das nächste Gerät der Kette steckt (`port_down`), dem
        eigenen Uplink-Port (`port_up`) und der Geschwindigkeit dieser
        Verbindung."""
        chain: list[dict] = []
        device = self.devices.get(mac)
        seen = set()
        while device and device["mac"] not in seen:
            seen.add(device["mac"])
            chain.append(device)
            device = self.devices.get(device["uplink_mac"] or "")
        chain.reverse()
        result = []
        for i, d in enumerate(chain):
            child = chain[i + 1] if i + 1 < len(chain) else None
            result.append({
                "device": d, "type_label": TYPE_LABELS.get(d["type"], d["type"] or "Gerät"),
                "is_gateway": d["type"] in GATEWAY_TYPES,
                "port_up": d["own_port"], "wireless_up": d["wireless_uplink"],
                "port_down": child["uplink_port"] if child else None,
                "speed_down": (self.port_speed(d["mac"], child["uplink_port"]) or self.port_speed(child["mac"], child["own_port"]))
                if child else None,
            })
        return result

    def uplink_info(self, ip: Optional[str], name: Optional[str] = None) -> Optional[dict]:
        found = self.locate(ip, name)
        if not found:
            return None
        return {"device": found["device"]["name"], "device_mac": found["device"]["mac"], "port": found["port"],
                "wired": found["wired"], "via": found["via"]}

    def port_speed(self, mac: str, idx: Optional[int]) -> Optional[int]:
        """Verhandelte Geschwindigkeit (Mbit/s) eines Ports, `None` ohne Link."""
        device = self.devices.get(mac)
        if not device or idx is None:
            return None
        for port in device["ports"]:
            if port["idx"] == idx:
                return port["speed"] or None
        return None

    def device_nodes(self, port_labels: dict[str, dict[int, list[str]]]) -> tuple[list[dict], list[dict]]:
        """Knoten und Kanten (Kind → Eltern) der Geräte. `port_labels`:
        je Geräte-MAC, welche Maschinen an welchem Port stecken."""
        nodes, edges = [], []
        for d in sorted(self.devices.values(), key=lambda x: x["name"].lower()):
            labels = {**{p: list(v) for p, v in port_labels.get(d["mac"], {}).items()}}
            for child in self.devices.values():
                if child["uplink_mac"] == d["mac"] and child["uplink_port"]:
                    labels.setdefault(child["uplink_port"], []).append(child["name"])
            used = sum(1 for p in d["ports"] if p["up"])
            nodes.append({
                "id": f"net-{d['mac']}", "label": d["name"], "kind": "network", "group": "network",
                "deviceType": TYPE_LABELS.get(d["type"], d["type"] or "Gerät"), "isGateway": d["type"] in GATEWAY_TYPES,
                "address": d["ip"], "model": d["model"], "online": d["online"], "version": d["version"],
                "portsUsed": used, "portsTotal": len(d["ports"]), "enabled": True,
                "ports": [{"idx": p["idx"], "up": p["up"], "speed": p["speed"], "uplink": p["uplink"],
                           "poe": p["poe_power"], "devices": labels.get(p["idx"], [])} for p in d["ports"]],
                "url": d["source_url"].rstrip("/") + "/network/default/devices",
                "title": f"{TYPE_LABELS.get(d['type'], 'Gerät')} · {d['model'] or ''} · {d['ip'] or ''}",
            })
            parent = self.devices.get(d["uplink_mac"] or "")
            if parent:
                speed = self.port_speed(parent["mac"], d["uplink_port"]) or self.port_speed(d["mac"], d["own_port"])
                edges.append({"from": f"net-{d['mac']}", "to": f"net-{parent['mac']}",
                              "parentPort": d["uplink_port"], "childPort": d["own_port"],
                              "wireless": d["wireless_uplink"], "speed": speed})
        return nodes, edges
