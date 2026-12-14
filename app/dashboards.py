"""Integration mit dem Linux Update Dashboard
(https://github.com/TheDuffman85/linux-update-dashboard).

Anders als die Zieladapter (app/targets/, automatischer Abgleich) und die
Quelladapter (app/sources/, reine Anzeige) ist das hier eine dritte Rolle:
Homelab Hub prüft, ob einer der eigenen `host`-Einträge dort schon unter
seinem Hostnamen oder seiner IP existiert, zeigt den Update-Stand und bietet
— nur auf Klick, nie automatisch — an, ihn anzulegen bzw. von einer IP auf
den verwalteten Domainnamen umzustellen.

**Zwei Arten der Anmeldung (laut API.md des Projekts):**

- **API-Token** (`Authorization: Bearer ludash_…`, im Dashboard unter
  Einstellungen → API-Tokens, read-only genügt): für alles Lesende —
  Systeme und deren Update-Stand. Kein Login, deshalb auch kein
  Login-Limit (das Dashboard erlaubt nur 5 Anmeldungen pro Minute; vorher
  hat jede Abfrage eine neue Anmeldung gebraucht → „too many requests“).
- **Benutzername/Passwort** (Sitzungscookie): nur noch für das, was Tokens
  ausdrücklich verwehrt ist — Systeme anlegen/ändern (`POST/PUT
  /api/systems`, „API tokens cannot configure SSH connections“) und die
  SSH-Zugangsdaten auflisten (`/api/credentials`). Die Anmeldung braucht
  ein Double-Submit-CSRF-Token (Cookie `ludash_csrf`, Header
  `X-CSRF-Token`); das Konto darf kein TOTP haben. Die Sitzung wird je
  Verbindung im Speicher gehalten und wiederverwendet, statt sich bei
  jeder Abfrage neu anzumelden; lehnt das Dashboard sie ab (401), folgt
  genau eine neue Anmeldung.

Ohne Token läuft auch das Lesen über die Sitzung (wie bisher, aber mit
wiederverwendeter Sitzung).

**Anlegen/Ändern braucht eine `credentialId`** (eine im Dashboard
hinterlegte SSH-Zugangsdaten-Referenz) — sie wird beim Anlegen aus der
Liste ausgewählt, nie geraten. Beim Umstellen von IP auf Domainnamen
werden Name, Port, Credential und Host-Key-Prüfung des bestehenden
Systems unverändert mitgeschickt (`port` bekäme sonst den Standardwert 22).
"""
from __future__ import annotations

import threading
from typing import Any, Optional

import httpx
from app import progress

CSRF_COOKIE = "ludash_csrf"
CSRF_HEADER = "X-CSRF-Token"

# Angemeldete Sitzungen je Verbindung (Cookies), damit nicht jede Abfrage
# eine neue Anmeldung braucht. Nur im Speicher; nach einem Neustart wird
# beim ersten Bedarf neu angemeldet.
# Schlüssel: (Verbindung, Adresse, Benutzer) — ändert sich eins davon, wird
# die alte Sitzung nie weiterverwendet.
_sessions: dict[tuple[int, str, str], dict[str, str]] = {}
_sessions_lock = threading.Lock()


def forget_session(dashboard_id: int) -> None:
    """Gemerkte Sitzungen einer Verbindung verwerfen (z.B. nach geänderten Zugangsdaten)."""
    with _sessions_lock:
        for key in [k for k in _sessions if k[0] == dashboard_id]:
            del _sessions[key]


class DashboardError(Exception):
    """Dashboard war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class DashboardAuthError(DashboardError):
    """Anmeldung ist fehlgeschlagen (falsches Passwort, TOTP aktiv, ...)."""


class LinuxUpdateDashboard:
    kind = "linux_update_dashboard"

    def __init__(self, row: dict, client: Optional[httpx.Client] = None):
        self.dashboard_id = row["id"]
        self.label = row["label"]
        self.url = row["url"].rstrip("/")
        self.username = row.get("username") or ""
        self.verify_tls = bool(row["verify_tls"])
        self._secret_encrypted = row.get("secret") or ""
        self._token_encrypted = row.get("api_token") or ""
        self._client = client or httpx.Client(base_url=self.url, verify=self.verify_tls, timeout=10.0,
                                              event_hooks=progress.http_hooks(self.label))
        self._session_key = (self.dashboard_id, self.url, self.username)
        with _sessions_lock:
            remembered = dict(_sessions.get(self._session_key) or {})
        for name, value in remembered.items():
            self._client.cookies.set(name, value)
        self._logged_in = bool(remembered)

    @property
    def _secret(self) -> str:
        from app import settings
        return settings.decrypt_secret(self._secret_encrypted) if self._secret_encrypted else ""

    @property
    def _token(self) -> str:
        from app import settings
        return settings.decrypt_secret(self._token_encrypted) if self._token_encrypted else ""

    @property
    def has_token(self) -> bool:
        return bool(self._token_encrypted)

    @property
    def has_login(self) -> bool:
        return bool(self.username and self._secret_encrypted)

    def close(self) -> None:
        self._client.close()

    # --- Anmeldung per Sitzung ----------------------------------------------------

    def _csrf_token(self) -> str:
        token = self._client.cookies.get(CSRF_COOKIE)
        if not token:
            try:
                self._client.get("/api/health")
            except httpx.HTTPError as exc:
                raise DashboardError(f"{self.label}: nicht erreichbar ({exc})") from exc
            token = self._client.cookies.get(CSRF_COOKIE)
        if not token:
            raise DashboardError(f"{self.label}: kein CSRF-Cookie erhalten")
        return token

    def _login(self) -> None:
        if self._logged_in:
            return
        if not self.has_login:
            raise DashboardAuthError(f"{self.label}: dafür braucht es Benutzername und Passwort eines Dashboard-Kontos "
                                     "(API-Tokens dürfen keine Systeme anlegen oder ändern)")
        token = self._csrf_token()
        try:
            resp = self._client.post(
                "/api/auth/login",
                json={"username": self.username, "password": self._secret},
                headers={CSRF_HEADER: token},
            )
        except httpx.HTTPError as exc:
            raise DashboardError(f"{self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code == 429:
            raise DashboardAuthError(f"{self.label}: zu viele Anmeldungen (das Dashboard erlaubt 5 pro Minute) — "
                                     "kurz warten; für Abfragen besser einen API-Token hinterlegen")
        if resp.status_code != 200:
            raise DashboardAuthError(f"{self.label}: Anmeldung fehlgeschlagen ({_error_text(resp)})")
        self._logged_in = True
        with _sessions_lock:
            _sessions[self._session_key] = {c.name: c.value for c in self._client.cookies.jar}

    def _session_request(self, method: str, path: str, **kwargs: Any) -> dict:
        for attempt in (1, 2):
            self._login()
            headers = dict(kwargs.get("headers") or {})
            if method in ("POST", "PUT", "DELETE", "PATCH"):
                headers[CSRF_HEADER] = self._client.cookies.get(CSRF_COOKIE, "")
            try:
                resp = self._client.request(method, path, **{**kwargs, "headers": headers})
            except httpx.HTTPError as exc:
                raise DashboardError(f"{self.label}: nicht erreichbar ({exc})") from exc
            if resp.status_code == 401 and attempt == 1:
                # Gemerkte Sitzung abgelaufen — einmal neu anmelden.
                with _sessions_lock:
                    _sessions.pop(self._session_key, None)
                self._client.cookies.clear()
                self._logged_in = False
                continue
            return self._json(resp, method, path)
        raise DashboardAuthError(f"{self.label}: Sitzung abgelehnt")

    # --- Abfragen per API-Token --------------------------------------------------

    def _token_request(self, method: str, path: str, **kwargs: Any) -> dict:
        try:
            resp = self._client.request(method, path, headers={"Authorization": f"Bearer {self._token}"}, **kwargs)
        except httpx.HTTPError as exc:
            raise DashboardError(f"{self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code in (401, 403):
            raise DashboardAuthError(f"{self.label}: API-Token abgelehnt ({_error_text(resp) or resp.status_code}) — "
                                     "Token im Dashboard prüfen (abgelaufen, gelöscht?)")
        return self._json(resp, method, path)

    def _json(self, resp: httpx.Response, method: str, path: str) -> dict:
        if resp.status_code == 429:
            raise DashboardError(f"{self.label}: zu viele Anfragen (429) — kurz warten"
                                 + ("" if self.has_token else "; mit API-Token entfällt die Anmeldung je Abfrage"))
        if resp.status_code >= 400:
            raise DashboardError(f"{self.label}: {method} {path} -> {resp.status_code} {_error_text(resp)}")
        try:
            return resp.json()
        except ValueError as exc:
            raise DashboardError(f"{self.label}: {method} {path} lieferte kein JSON") from exc

    def _read(self, path: str) -> dict:
        """Lesend: per Token, wenn hinterlegt, sonst per Sitzung."""
        if self.has_token:
            return self._token_request("GET", path)
        return self._session_request("GET", path)

    # --- öffentliche Methoden --------------------------------------------------------

    def test_connection(self) -> tuple[bool, str]:
        """Prüft Token (Systeme lesen) und — falls hinterlegt — die Anmeldung."""
        results, ok = [], True
        if self.has_token:
            try:
                count = len(self._token_request("GET", "/api/systems").get("systems", []))
                results.append(f"API-Token: ok, {count} Systeme")
            except DashboardError as exc:
                ok = False
                results.append(f"API-Token: {exc}")
        if self.has_login:
            try:
                self._session_request("GET", "/api/credentials")
                results.append("Anmeldung: ok")
            except DashboardError as exc:
                ok = False
                results.append(f"Anmeldung: {exc}")
        else:
            results.append("Anmeldung: keine Zugangsdaten — Anlegen/Umstellen von Systemen nicht möglich")
        if not self.has_token and not self.has_login:
            return False, "Weder API-Token noch Zugangsdaten hinterlegt"
        return ok, " — ".join(results)

    def list_systems(self) -> list[dict]:
        return self._read("/api/systems").get("systems", [])

    def list_credentials(self) -> list[dict]:
        return self._session_request("GET", "/api/credentials").get("credentials", [])

    def create_system(self, name: str, hostname: str, credential_id: int, port: int = 22) -> int:
        data = self._session_request("POST", "/api/systems", json={
            "name": name, "hostname": hostname, "credentialId": credential_id, "port": port,
        })
        return data["id"]

    def rename_system_hostname(self, system_id: int, new_hostname: str) -> None:
        current = self._session_request("GET", f"/api/systems/{system_id}")["system"]
        self._session_request("PUT", f"/api/systems/{system_id}", json={
            "name": current["name"],
            "hostname": new_hostname,
            "port": current["port"],
            "credentialId": current["credentialId"],
            "hostKeyVerificationEnabled": bool(current.get("hostKeyVerificationEnabled", 1)),
        })


def _error_text(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("error", ""))
    except (ValueError, AttributeError):
        return resp.text[:200] if resp.text else ""


def build_dashboard(row: dict) -> LinuxUpdateDashboard:
    return LinuxUpdateDashboard(row)
