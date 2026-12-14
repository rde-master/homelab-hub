"""UniFi-Quelladapter — offizielle, lokale Network-Integration-API.

Nicht die interne, undokumentierte Session-API der Web-Oberfläche
(`/api/auth/login` + Cookie), sondern die von Ubiquiti dokumentierte
API, die direkt auf dem Controller läuft (kein Cloud-Zugriff, kein
Ubiquiti-Konto nötig — passt zu Homelab Hub, das ohne Internetzugriff
funktionieren muss). Voraussetzung ist ein UniFi-OS-Gerät (UDM, UDM Pro,
Cloud Gateway, …) mit Network-Anwendung ab Version 8. Der API-Key wird
in der Network-Oberfläche unter Einstellungen → Control-Plane →
Integrationen erzeugt und geht als Header `X-API-KEY` mit — keine
Anmeldung, kein Cookie, kein CSRF.

**Hinweis:** Ohne Zugriff auf eine echte Instanz zur Probe (anders als
bei der NPM-API, siehe `findings npm api.md`) sind die Feldnamen der
Client-Objekte nach bestem Wissen benannt, aber nicht verifiziert. Die
Feld-Auslese ist deshalb bewusst tolerant (mehrere plausible Namen pro
Wert) — schlägt trotzdem etwas fehl, sollte kurz die tatsächliche
JSON-Antwort von `/sites/{id}/clients` mitgeteilt werden, dann lässt
sich das gezielt korrigieren.
"""
from __future__ import annotations

from typing import Any, Optional

import httpx

from app.sources.base import Candidate, SourceAdapter, SourceError
from app import progress

API_BASE = "/proxy/network/integration/v1"
# Die offizielle Integration-API kennt weder Switch-Ports von Clients noch die
# Port-Belegung. Beides liefert nur die interne Network-API, die denselben
# API-Key akzeptiert (an einer UCG Ultra / Network 9 verifiziert).
LEGACY_BASE = "/proxy/network/api/s"
PAGE_LIMIT = 200


def _first(d: dict, *keys: str) -> Optional[Any]:
    for k in keys:
        if d.get(k):
            return d[k]
    return None


class UnifiAdapter(SourceAdapter):
    kind = "unifi"

    def __init__(self, source_row: dict, client: Optional[httpx.Client] = None):
        super().__init__(source_row)
        self._client = client or httpx.Client(base_url=self.url, verify=self.verify_tls, timeout=10.0,
                                              event_hooks=progress.http_hooks(source_row.get("label") or "UniFi"))

    def close(self) -> None:
        self._client.close()

    def _headers(self) -> dict:
        return {"X-API-KEY": self.secret, "Accept": "application/json"}

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        try:
            resp = self._client.get(f"{API_BASE}{path}", headers=self._headers(), params=params)
        except httpx.HTTPError as exc:
            raise SourceError(f"UniFi {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code == 401:
            raise SourceError(f"UniFi {self.label}: API-Key ungültig oder abgelehnt (401)")
        if resp.status_code >= 400:
            raise SourceError(f"UniFi {self.label}: {path} -> {resp.status_code}")
        return resp.json()

    def _get_all(self, path: str) -> list[dict]:
        """Sammelt alle Seiten ein (offset/limit-Paginierung laut API)."""
        items: list[dict] = []
        offset = 0
        while True:
            data = self._get(path, params={"offset": offset, "limit": PAGE_LIMIT})
            page = data.get("data", [])
            items.extend(page)
            total = data.get("totalCount", len(items))
            offset += len(page)
            if not page or offset >= total:
                break
        return items

    def test_connection(self) -> tuple[bool, str]:
        try:
            self._get("/sites")
            return True, "ok"
        except SourceError as exc:
            return False, str(exc)

    def list_candidates(self) -> list[Candidate]:
        candidates: list[Candidate] = []
        for site in self._get_all("/sites"):
            site_id = site.get("id")
            site_label = _first(site, "name", "internalReference") or str(site_id)
            for c in self._get_all(f"/sites/{site_id}/clients"):
                mac = _first(c, "macAddress", "mac")
                ip = _first(c, "ipAddress", "ip")
                name = _first(c, "name", "hostname", "displayName") or (
                    f"client-{mac.replace(':', '')[-6:]}" if mac else "client"
                )
                wired = str(c.get("type", "")).upper() == "WIRED"
                candidates.append(Candidate(
                    name=name,
                    group=site_label,
                    status="kabelgebunden" if wired else "WLAN",
                    ip=ip,
                    mac=mac,
                    note=f"UniFi {self.label}: Site {site_label}",
                    ref=mac.lower() if mac else None,
                    extra={"site": site_id, "wired": wired},
                ))
        return candidates


    # --- Netzwerk-Infrastruktur (Router, Switches, Access Points, Ports) ---------

    def _legacy(self, site: str, path: str) -> list[dict]:
        try:
            resp = self._client.get(f"{LEGACY_BASE}/{site}{path}", headers=self._headers())
        except httpx.HTTPError as exc:
            raise SourceError(f"UniFi {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code in (401, 403):
            raise SourceError(f"UniFi {self.label}: Die interne Network-API lehnt den API-Key ab "
                              f"({resp.status_code}) — ohne sie sind keine Switch-Ports auslesbar.")
        if resp.status_code >= 400:
            raise SourceError(f"UniFi {self.label}: {path} -> {resp.status_code}")
        return resp.json().get("data", [])

    def network_snapshot(self) -> dict:
        """Geräte (mit Port-Tabelle und Uplink) und verbundene Clients (mit
        Switch-MAC und Port bzw. Access-Point) aller Sites."""
        devices: list[dict] = []
        clients: list[dict] = []
        for site in self._get_all("/sites"):
            ref = site.get("internalReference") or "default"
            devices += [normalize_device(d) for d in self._legacy(ref, "/stat/device")]
            clients += [normalize_client(c) for c in self._legacy(ref, "/stat/sta")]
        return {"devices": devices, "clients": clients}


def _mac(value: Optional[str]) -> Optional[str]:
    return value.lower() if value else None


def normalize_device(d: dict) -> dict:
    uplink = d.get("uplink") or {}
    ports = [{
        "idx": p.get("port_idx"), "up": bool(p.get("up")), "speed": p.get("speed") or 0,
        "name": p.get("name"), "poe_power": float(p.get("poe_power") or 0), "uplink": bool(p.get("is_uplink")),
    } for p in d.get("port_table") or [] if p.get("port_idx") is not None]
    return {
        "mac": _mac(d.get("mac")), "name": d.get("name") or d.get("model") or d.get("mac"),
        "ip": d.get("ip"), "model": d.get("model"), "type": d.get("type"),
        "online": d.get("state") == 1, "version": (d.get("version") or "").rsplit(".", 1)[0] or None,
        "uplink_mac": _mac(uplink.get("uplink_mac")), "uplink_port": uplink.get("uplink_remote_port"),
        "own_port": uplink.get("port_idx"), "wireless_uplink": uplink.get("type") == "wireless",
        "ports": ports,
    }


def normalize_client(c: dict) -> dict:
    return {
        "mac": _mac(c.get("mac")), "ip": c.get("ip"), "name": c.get("name") or c.get("hostname"),
        "wired": bool(c.get("is_wired")), "sw_mac": _mac(c.get("sw_mac")), "sw_port": c.get("sw_port"),
        "ap_mac": _mac(c.get("ap_mac")),
    }
