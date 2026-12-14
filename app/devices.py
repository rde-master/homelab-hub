"""Geräte im Netz: jedes Gerät, das UniFi sieht, wird gemerkt — und was neu auftaucht, gemeldet.

Die Bestandssuche (app/discover.py) liest UniFi ohnehin regelmäßig. Nach jedem
gelungenen Abruf hält `record()` fest, was verbunden ist (Schlüssel ist die
MAC-Adresse): Bekanntes bekommt Name, Adresse und „zuletzt gesehen“ nachgeführt,
Unbekanntes wird als **neu** markiert.

- **Erster Abruf einer Quelle:** Alles, was dann im Netz ist, gilt als bekannt —
  sonst stünden beim Einrichten alle Geräte auf einmal als neu da.
- **Neu** bleibt ein Gerät, bis man es abhakt („kenne ich“) oder als Maschine in
  den Hub aufnimmt (über die MAC-Verknüpfung, die Adresse oder den Namen erkannt).
- **Gemeldet** wird über Handlungsbedarf und — wenn dort gewählt — über Home
  Assistant und Pushover (`events()`, Art „device“).
- **Private WLAN-Adressen:** Handys melden sich je Netz mit einer zufälligen
  MAC-Adresse an. Die bleibt je Netz normalerweise gleich; wechselt ein Gerät sie,
  erscheint es als neues Gerät. Solche Adressen sind gekennzeichnet.

Nichts hier fragt ein fremdes System ab.
"""
from __future__ import annotations

from typing import Any, Optional
from urllib.parse import urlencode

from app import models, settings

KIND_LABELS = {"client": "Kabel", "wifi": "WLAN", "switch": "Switch", "ap": "Access Point", "router": "Router",
               "modem": "LTE-Modem", "netdev": "Netzwerkgerät"}


def watching() -> bool:
    return settings.get_bool("devices_watch")


def clean_mac(value: Any) -> Optional[str]:
    """MAC-Adresse in einheitlicher Schreibweise (aa:bb:cc:dd:ee:ff) — `None`, wenn es keine ist."""
    digits = "".join(c for c in str(value or "").lower() if c in "0123456789abcdef")
    if len(digits) != 12 or not set(str(value).lower()) <= set("0123456789abcdef:-. "):
        return None
    return ":".join(digits[i:i + 2] for i in range(0, 12, 2))


def is_private(mac: Any) -> bool:
    """Zufällige („private“) Adresse, wie Handys sie je WLAN vergeben (lokal verwaltetes Bit gesetzt)."""
    mac = clean_mac(mac)
    return bool(mac) and mac[1] in "26ae"


def _primed() -> set[int]:
    return {int(p) for p in settings.get("devices_primed").split(",") if p.strip().isdigit()}


def record(source_id: int, candidates: list[dict], infrastructure: list[dict]) -> list[dict]:
    """Nach einem gelungenen UniFi-Abruf: Gesehenes festhalten. Zurück kommen die neu
    aufgetauchten Geräte (leer beim ersten Abruf der Quelle und bei abgeschalteter Meldung)."""
    from app import discover

    seen: dict[str, dict] = {}
    for d in infrastructure:
        mac = clean_mac(d.get("mac"))
        if mac:
            seen[mac] = {"mac": mac, "name": str(d.get("name") or d.get("model") or "") or None, "ip": d.get("ip") or None,
                         "kind": discover._UNIFI_KINDS.get(d.get("type"), "netdev")}
    for c in candidates:
        mac = clean_mac(c.get("mac"))
        if mac and mac not in seen:
            seen[mac] = {"mac": mac, "name": c.get("name") or None, "ip": c.get("ip") or None,
                         "kind": "client" if (c.get("extra") or {}).get("wired") else "wifi"}
    existing = {s["id"] for s in models.list_sources()}
    primed = _primed() & existing
    first = source_id not in primed
    created = models.record_net_devices(source_id, list(seen.values()),
                                        "known" if first or not watching() else "new")
    if first:
        settings.set("devices_primed", ",".join(str(i) for i in sorted(primed | {source_id})))
    fresh = [d for d in created if d["status"] == "new"]
    if fresh:
        settle()
        still_new = {d["id"] for d in models.list_net_devices("new")}
        fresh = [d for d in fresh if d["id"] in still_new]
    return fresh


def settle() -> int:
    """Neue Geräte, die inzwischen als Maschine im Hub stehen, gelten als bekannt. Zurück: Anzahl."""
    from app import discover

    fresh = models.list_net_devices("new")
    if not fresh:
        return 0
    labels = {s["id"]: s["label"] for s in models.list_sources()}
    known = discover._Known([e for e in models.list_entries() if e["type"] == "host"])
    done = [d["id"] for d in fresh
            if known.has((d["source_id"], labels.get(d["source_id"], "")), d["mac"], d["ip"], d["name"])]
    return models.set_net_device_status(done, "known") if done else 0


def _view(d: dict, labels: dict[int, str]) -> dict:
    name = d["name"] or d["mac"]
    return {**d, "name": name, "kind_label": KIND_LABELS.get(d["kind"], "Gerät"), "private": is_private(d["mac"]),
            "source": labels.get(d["source_id"]) or "",
            "add": "/entries/new?" + urlencode({k: v for k, v in {
                "type": "host", "name": _suggest(name), "address": d["ip"], "source_id": d["source_id"],
                "source_ref": d["mac"], "note": f"UniFi {labels.get(d['source_id']) or ''}: {KIND_LABELS.get(d['kind'], 'Gerät')}".strip(),
            }.items() if v not in (None, "")})}


def _suggest(name: str) -> str:
    from app import discover
    return discover.suggest_name(name)


def overview() -> dict:
    """Für die Seite: neue und bekannte Geräte, lesbar aufbereitet."""
    labels = {s["id"]: s["label"] for s in models.list_sources()}
    rows = [_view(d, labels) for d in models.list_net_devices()]
    fresh = sorted((r for r in rows if r["status"] == "new"), key=lambda r: r["first_seen"], reverse=True)
    return {"new": fresh, "known": [r for r in rows if r["status"] != "new"], "total": len(rows),
            "sources": bool(models.list_sources(kind="unifi", enabled_only=True)), "watching": watching()}


def new_count() -> int:
    return len(models.list_net_devices("new"))


def acknowledge(device_ids: Optional[list[int]] = None) -> int:
    """„Kenne ich“ — für die genannten Geräte, ohne Angabe für alle neuen."""
    return models.set_net_device_status(device_ids, "known")


def lookup_mac(ip: Any) -> Optional[str]:
    """MAC-Adresse zu einer IP-Adresse aus dem, was zuletzt gesehen wurde (für Wake-on-LAN)."""
    ip = str(ip or "").strip()
    if not ip:
        return None
    return next((d["mac"] for d in models.list_net_devices() if d["ip"] == ip), None)


def events(mem: dict) -> list[dict]:
    """Neu aufgetauchte Geräte seit dem letzten Mal, als Ereignisse für Benachrichtigungen.
    Führt die Marke `device_mark` in `mem` fort; beim ersten Mal wird nur die Marke gesetzt."""
    first = "device_mark" not in mem
    mark = int(mem.get("device_mark") or 0)
    mem["device_mark"] = models.max_net_device_id()
    if first:
        return []
    out = []
    for d in sorted(models.list_net_devices("new"), key=lambda d: d["id"]):
        if d["id"] <= mark:
            continue
        name = d["name"] or d["mac"]
        facts = [d["ip"], d["mac"], KIND_LABELS.get(d["kind"], "")] + (["private Adresse"] if is_private(d["mac"]) else [])
        out.append({"type": "problem", "kind": "device", "id": f"device|{d['mac']}", "state": "warn", "name": name,
                    "what": "Neues Gerät", "path": "/devices", "reason": " · ".join(f for f in facts if f),
                    "title": f"Homelab Hub: neues Gerät im Netz — {name}"})
    return out
