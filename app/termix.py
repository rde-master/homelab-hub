"""Integration mit Termix (https://github.com/Termix-SSH/Termix),
einem selbst gehosteten SSH-Verbindungsmanager.

Dieselbe dritte Rolle wie beim Linux Update Dashboard (app/dashboards.py):
Homelab Hub schreibt hierhin, aber nur auf Klick, nie automatisch. Für
jeden eigenen `host`-Eintrag prüft die Vergleichsseite, ob dort schon ein
Host unter dem Domainnamen oder der IP existiert, und bietet Anlegen bzw.
Umstellen auf den Domainnamen an.

**Authentifizierung per API-Key**, nicht per Sitzung — anders als beim
Update Dashboard erlaubt Termix laut Quellcode
(server/routes/host.ts, server/utils/auth-manager.ts,
server/routes/user-api-key-routes.ts) auch für Anlegen/Ändern von Hosts
einen Bearer-Token: Ein API-Key wird unter Settings → API Keys erzeugt
(Format `tmx_...`), das Präfix wird von der Middleware erkannt und direkt
gegen die gespeicherten Schlüssel geprüft — kein CSRF, keine Sitzung.
Der hinter dem Key stehende Benutzer braucht die Rechte `hosts.view`,
`hosts.create`, `hosts.edit` und `credentials.view`.

**Zugangsdaten per Referenz, nicht inline.** `POST /host/db/host`
akzeptiert zwar auch inline `username`/`password`, aber Termix
verschlüsselt Zugangsdaten pro Benutzer mit einem Schlüssel, der laut
Code (`DataCrypto.getUserDataKey`) offenbar erst bei einer echten
Passwort-Anmeldung im Server-Prozess entsteht — für einen reinen
API-Key-Zugriff ist nicht sichergestellt, dass dieser Schlüssel im
Server bereits vorliegt. Deshalb verweist Homelab Hub beim Anlegen
ausschließlich auf eine in Termix bereits existierende Zugangsdaten-
Referenz (`credentialId`, über `GET /credentials` gelesen) statt selbst
ein Passwort einzutragen — dieselbe, aus genau diesem Grund gewählte
Lösung wie beim Update Dashboard.

**Ausdrücklich unverifiziert:** Wie bei UniFi und dem Update Dashboard
beruht das auf einer Prüfung des Quellcodes, nicht auf einem Test gegen
eine echte Instanz. Liefert `GET /host/db/host` oder `GET /credentials`
trotz vorhandener Daten eine leere Liste, spricht das laut obigem
Verschlüsselungsmechanismus dafür, dass sich der verwendete Termix-
Benutzer seit dem letzten Server-Neustart noch nicht per Passwort
angemeldet hat — kein Homelab-Hub-Fehler, sondern (mutmaßlich) eine
Eigenschaft von Termix' Verschlüsselung.
"""
from __future__ import annotations

from typing import Any, Optional

import httpx
from app import progress


class TermixError(Exception):
    """Termix war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class TermixAuthError(TermixError):
    """API-Key ungültig, abgelaufen oder ohne die nötigen Rechte."""


def _error_text(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("error", ""))
    except ValueError:
        return ""


class TermixClient:
    kind = "termix"

    def __init__(self, row: dict, client: Optional[httpx.Client] = None):
        self.connection_id = row["id"]
        self.label = row["label"]
        self.url = row["url"].rstrip("/")
        self.verify_tls = bool(row["verify_tls"])
        self._secret_encrypted = row["secret"]
        self._client = client or httpx.Client(base_url=self.url, verify=self.verify_tls, timeout=10.0,
                                              event_hooks=progress.http_hooks(self.label))

    @property
    def _api_key(self) -> str:
        from app import settings
        return settings.decrypt_for(self._secret_encrypted, TermixError, self.label)

    def close(self) -> None:
        self._client.close()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._api_key}"}

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = self._client.request(method, path, headers=self._headers(), **kwargs)
        except httpx.HTTPError as exc:
            raise TermixError(f"{self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code == 401:
            raise TermixAuthError(f"{self.label}: API-Key ungültig oder abgelehnt")
        if resp.status_code == 403:
            raise TermixAuthError(f"{self.label}: fehlende Rechte ({_error_text(resp)})")
        if resp.status_code >= 400:
            raise TermixError(f"{self.label}: {method} {path} -> {resp.status_code} {_error_text(resp)}")
        return resp

    def test_connection(self) -> tuple[bool, str]:
        try:
            self._request("GET", "/host/db/host")
            return True, "ok"
        except TermixError as exc:
            return False, str(exc)

    def list_hosts(self) -> list[dict]:
        return self._request("GET", "/host/db/host").json()

    def list_credentials(self) -> list[dict]:
        return self._request("GET", "/credentials").json()

    def create_host(self, name: str, ip: str, port: int, credential_id: int) -> int:
        payload = {
            "name": name, "ip": ip, "port": port,
            "authType": "credential", "credentialId": credential_id,
        }
        data = self._request("POST", "/host/db/host", json=payload).json()
        return data["id"]

    def rename_host_ip(self, host_id: int, new_ip: str) -> None:
        host = self._request("GET", f"/host/db/host/{host_id}").json()
        payload: dict[str, Any] = {
            "name": host.get("name"),
            "ip": new_ip,
            "port": host.get("port") or 22,
        }
        if host.get("credentialId"):
            payload["authType"] = "credential"
            payload["credentialId"] = host["credentialId"]
        elif host.get("authType"):
            payload["authType"] = host["authType"]
            if host.get("username"):
                payload["username"] = host["username"]
        self._request("PUT", f"/host/db/host/{host_id}", json=payload)


def build_termix_client(row: dict) -> TermixClient:
    return TermixClient(row)
