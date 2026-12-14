"""Pi-hole-v6-Adapter.

Ein DNS-Record hat keine ID — er *ist* die Zeichenkette `ip name`. Eine
Änderung ist deshalb immer Löschen plus Anlegen, in dieser Reihenfolge.
Das Wildcard in `misc.dnsmasq_lines` bleibt außen vor und wird nie
angefasst.
"""
from __future__ import annotations

from typing import Any, Optional
from urllib.parse import quote

import httpx

from app.targets.base import AdapterError, AuthError, RemoteObject, TargetAdapter
from app import progress


class PiholeAdapter(TargetAdapter):
    kind = "pihole"

    def __init__(self, target_row: dict, client: Optional[httpx.Client] = None):
        super().__init__(target_row)
        self._client = client or httpx.Client(base_url=self.url, timeout=10.0,
                                              event_hooks=progress.http_hooks(target_row.get("label") or "Pi-hole"))
        self._sid: Optional[str] = None
        self._csrf: Optional[str] = None

    def close(self) -> None:
        """Meldet die Sitzung ab und schließt die Verbindung. Ohne Abmeldung
        bleibt jede Sitzung bis zu ihrem Ablauf belegt, und Pi-hole erlaubt
        nur eine begrenzte Zahl gleichzeitig (Antwort 429, „API seats
        exceeded“) — spätestens nach einigen Seitenaufrufen wäre es nicht
        mehr erreichbar."""
        if self._sid is not None:
            try:
                self._client.request("DELETE", "/api/auth", headers={"X-FTL-SID": self._sid})
            except httpx.HTTPError:
                pass
            self._sid = None
        self._client.close()

    def applies_to(self, entry: dict) -> bool:
        if entry["type"] == "host":
            return True
        return entry["type"] == "service" and bool(entry.get("explicit_dns"))

    # --- Anmeldung -------------------------------------------------------

    def _login(self) -> None:
        try:
            resp = self._client.post("/api/auth", json={"password": self.secret})
        except httpx.HTTPError as exc:
            raise AdapterError(f"Pi-hole {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code != 200:
            raise AuthError(f"Pi-hole {self.label}: Anmeldung fehlgeschlagen ({resp.status_code})")
        session = resp.json().get("session", {})
        self._sid = session.get("sid")
        self._csrf = session.get("csrf")
        if not self._sid or not self._csrf:
            raise AuthError(f"Pi-hole {self.label}: Antwort ohne SID/CSRF")

    def _headers(self) -> dict:
        if self._sid is None:
            self._login()
        return {"X-FTL-SID": self._sid, "X-FTL-CSRF": self._csrf}

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = self._client.request(method, path, headers=self._headers(), **kwargs)
        except httpx.HTTPError as exc:
            raise AdapterError(f"Pi-hole {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code == 401:
            self._sid = None
            resp = self._client.request(method, path, headers=self._headers(), **kwargs)
        return resp

    # --- Lesen -------------------------------------------------------------

    def test_connection(self) -> tuple[bool, str]:
        try:
            resp = self._request("GET", "/api/config/dns/hosts")
            resp.raise_for_status()
            return True, "ok"
        except (AdapterError, httpx.HTTPStatusError) as exc:
            return False, str(exc)

    @staticmethod
    def _extract_lines(data: dict) -> list[str]:
        node: Any = data
        for key in ("config", "dns", "hosts"):
            if isinstance(node, dict) and key in node:
                node = node[key]
            else:
                return []
        return node if isinstance(node, list) else []

    def list_state(self) -> list[RemoteObject]:
        resp = self._request("GET", "/api/config/dns/hosts")
        resp.raise_for_status()
        objects = []
        for line in self._extract_lines(resp.json()):
            parts = line.split(" ", 1)
            if len(parts) != 2:
                continue
            ip, name = parts
            objects.append(RemoteObject(remote_id=line, name=name, fields={"ip": ip}))
        return objects

    def needs_update(self, entry: dict, current: RemoteObject) -> bool:
        return current.fields.get("ip") != entry["target_address"]

    # --- Schreiben -----------------------------------------------------

    @staticmethod
    def _line_for(entry: dict) -> str:
        return f"{entry['target_address']} {entry['name']}"

    def create(self, entry: dict) -> str:
        line = self._line_for(entry)
        resp = self._request("PUT", f"/api/config/dns/hosts/{quote(line, safe='')}")
        resp.raise_for_status()
        return line

    def update(self, entry: dict, remote_id: str) -> str:
        self.delete(remote_id)
        return self.create(entry)

    def delete(self, remote_id: str) -> None:
        resp = self._request("DELETE", f"/api/config/dns/hosts/{quote(remote_id, safe='')}")
        resp.raise_for_status()
