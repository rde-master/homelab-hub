"""Nginx-Proxy-Manager-Adapter.

Referenz sind die Erkundungsergebnisse aus `findings npm api.md`
(Erststellung eines Wegwerf-Hosts gegen eine echte Instanz), nicht die
offizielle Dokumentation — die ist laut Plan unzuverlässig.

Wichtige Punkte daraus:
- Pflichtfelder bei POST: domain_names, forward_scheme, forward_host,
  forward_port. Alles andere bekommt von NPM einen Standardwert.
- PUT ist echtes Merge/Patch. Wir senden trotzdem beim Update immer den
  vollständigen Feldsatz — robuster gegenüber künftigen NPM-Versionen.
- `owner_user_id` wird serverseitig aus dem Token gesetzt und nie
  mitgeschickt. `meta` wird nie mitgeschickt (enthält Laufzeitdaten).
  `access_list_id` bleibt in Version 1 immer 0.
- `trust_forwarded_proto` existiert real, ist aber in Version 1 nicht
  einstellbar und wird fest auf False gesetzt.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

import httpx

from app.targets.base import AdapterError, AuthError, NoCertificateError, RemoteObject, TargetAdapter
from app import progress

TOKEN_LIFETIME_SECONDS = 23 * 3600  # Token gilt 24h, wir erneuern etwas früher


def _entry_options(entry: dict) -> dict:
    raw = entry.get("options")
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    return json.loads(raw)


def _domain_matches_cert(name: str, domain_names: list[str]) -> bool:
    for d in domain_names:
        if d == name:
            return True
        if d.startswith("*."):
            suffix = d[1:]  # ".example.com"
            if name.endswith(suffix) and name.count(".") == d.count("."):
                return True
    return False


def certificate_key(domain_names: list[str]) -> str:
    """Kennung für ein Zertifikat, unabhängig von seiner NPM-internen
    (pro Instanz unterschiedlichen) ID — für die manuelle Auswahl in der
    Oberfläche und deren Speicherung in `entries.options`.
    """
    return ",".join(sorted(domain_names))


class NPMAdapter(TargetAdapter):
    kind = "npm"

    def __init__(self, target_row: dict, client: Optional[httpx.Client] = None):
        super().__init__(target_row)
        self._client = client or httpx.Client(base_url=self.url, timeout=10.0,
                                              event_hooks=progress.http_hooks(target_row.get("label") or "Nginx Proxy Manager"))
        self._token: Optional[str] = None
        self._token_issued_at: float = 0.0

    def close(self) -> None:
        self._client.close()

    def applies_to(self, entry: dict) -> bool:
        return entry["type"] == "service"

    # --- Anmeldung ---------------------------------------------------

    def _token_valid(self) -> bool:
        return self._token is not None and (time.time() - self._token_issued_at) < TOKEN_LIFETIME_SECONDS

    def _login(self) -> None:
        try:
            resp = self._client.post(
                "/api/tokens", json={"identity": self.username, "secret": self.secret}
            )
        except httpx.HTTPError as exc:
            raise AdapterError(f"NPM {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code != 200:
            raise AuthError(f"NPM {self.label}: Anmeldung fehlgeschlagen ({resp.status_code})")
        self._token = resp.json()["token"]
        self._token_issued_at = time.time()

    def _headers(self) -> dict:
        if not self._token_valid():
            self._login()
        return {"Authorization": f"Bearer {self._token}"}

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = self._client.request(method, path, headers=self._headers(), **kwargs)
        except httpx.HTTPError as exc:
            raise AdapterError(f"NPM {self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code == 401:
            self._token = None
            resp = self._client.request(method, path, headers=self._headers(), **kwargs)
        return resp

    # --- Lesen ---------------------------------------------------------

    def test_connection(self) -> tuple[bool, str]:
        try:
            resp = self._request("GET", "/api/nginx/proxy-hosts")
            resp.raise_for_status()
            return True, "ok"
        except (AdapterError, httpx.HTTPStatusError) as exc:
            return False, str(exc)

    def list_certificates(self) -> list[dict]:
        resp = self._request("GET", "/api/nginx/certificates")
        resp.raise_for_status()
        return resp.json()

    def find_certificate_id(
        self, name: str, override_key: Optional[str] = None
    ) -> tuple[Optional[int], list[dict]]:
        certs = self.list_certificates()
        if override_key:
            matches = [c for c in certs if certificate_key(c.get("domain_names", [])) == override_key]
            return (matches[0]["id"] if matches else None), matches
        candidates = [c for c in certs if _domain_matches_cert(name, c.get("domain_names", []))]
        if not candidates:
            return None, []
        exact = [c for c in candidates if name in c.get("domain_names", [])]
        chosen = exact[0] if exact else candidates[0]
        return chosen["id"], candidates

    def list_state(self) -> list[RemoteObject]:
        resp = self._request("GET", "/api/nginx/proxy-hosts")
        resp.raise_for_status()
        objects = []
        for h in resp.json():
            domains = h.get("domain_names", [])
            name = domains[0] if domains else ""
            objects.append(RemoteObject(remote_id=str(h["id"]), name=name, fields=self._normalize(h),
                                       aliases=list(domains)))
        return objects

    @staticmethod
    def _normalize(h: dict) -> dict:
        return {
            "forward_scheme": h.get("forward_scheme"),
            "forward_host": h.get("forward_host"),
            "forward_port": h.get("forward_port"),
            "certificate_id": h.get("certificate_id") or 0,
            "ssl_forced": bool(h.get("ssl_forced")),
            "hsts_enabled": bool(h.get("hsts_enabled")),
            "http2_support": bool(h.get("http2_support")),
            "block_exploits": bool(h.get("block_exploits")),
            "allow_websocket_upgrade": bool(h.get("allow_websocket_upgrade")),
            "advanced_config": h.get("advanced_config") or "",
            "enabled": bool(h.get("enabled", True)),
        }

    def _desired_fields(self, entry: dict, cert_id: Optional[int]) -> dict:
        options = _entry_options(entry)
        return {
            "forward_scheme": entry["scheme"] or "http",
            "forward_host": entry["target_address"],
            "forward_port": entry["target_port"],
            "certificate_id": cert_id or 0,
            "ssl_forced": bool(options.get("force_ssl", False)),
            "hsts_enabled": bool(options.get("hsts", False)),
            "http2_support": bool(options.get("http2", True)),
            "block_exploits": bool(options.get("block_exploits", True)),
            "allow_websocket_upgrade": bool(options.get("websockets", False)),
            "advanced_config": options.get("advanced_config", "") or "",
            "enabled": bool(entry["enabled"]),
        }

    # --- Abgleich mit bestehenden Einträgen (nur Lesen) -------------------

    def _certificates_cached(self) -> list[dict]:
        if getattr(self, "_cert_cache", None) is None:
            self._cert_cache = self.list_certificates()
        return self._cert_cache

    def _auto_certificate_id(self, name: str, override: Optional[str] = None) -> int:
        certs = self._certificates_cached()
        if override:
            matches = [c for c in certs if certificate_key(c.get("domain_names", [])) == override]
            return matches[0]["id"] if matches else 0
        candidates = [c for c in certs if _domain_matches_cert(name, c.get("domain_names", []))]
        if not candidates:
            return 0
        exact = [c for c in candidates if name in c.get("domain_names", [])]
        return (exact[0] if exact else candidates[0])["id"]

    def entry_values(self, obj: RemoteObject) -> dict:
        f = obj.fields
        options = {
            "force_ssl": bool(f.get("ssl_forced")),
            "hsts": bool(f.get("hsts_enabled")),
            "http2": bool(f.get("http2_support")),
            "block_exploits": bool(f.get("block_exploits")),
            "websockets": bool(f.get("allow_websocket_upgrade")),
            "advanced_config": f.get("advanced_config") or "",
        }
        cert_id = f.get("certificate_id") or 0
        # Nur wenn die automatische Zuordnung nach Namen ein anderes
        # Zertifikat wählen würde, muss es am Eintrag festgehalten werden.
        if cert_id and self._auto_certificate_id(obj.name) != cert_id:
            cert = next((c for c in self._certificates_cached() if c["id"] == cert_id), None)
            if cert:
                options["certificate_domain"] = certificate_key(cert.get("domain_names", []))
        return {
            "target_address": f.get("forward_host"),
            "target_port": f.get("forward_port"),
            "scheme": f.get("forward_scheme"),
            "options": options,
        }

    def diff(self, entry: dict, current: RemoteObject) -> dict[str, tuple[Any, Any]]:
        override = _entry_options(entry).get("certificate_domain")
        soll = self._desired_fields(entry, self._auto_certificate_id(entry["name"], override))
        return {k: (v, current.fields.get(k)) for k, v in soll.items() if current.fields.get(k) != v}

    def needs_update(self, entry: dict, current: RemoteObject) -> bool:
        override = _entry_options(entry).get("certificate_domain")
        cert_id, _ = self.find_certificate_id(entry["name"], override)
        return current.fields != self._desired_fields(entry, cert_id or 0)

    # --- Schreiben -------------------------------------------------------

    def _payload(self, entry: dict, cert_id: int) -> dict:
        fields = self._desired_fields(entry, cert_id)
        return {
            "domain_names": [entry["name"]],
            "forward_scheme": fields["forward_scheme"],
            "forward_host": fields["forward_host"],
            "forward_port": fields["forward_port"],
            "certificate_id": fields["certificate_id"],
            "ssl_forced": fields["ssl_forced"],
            "hsts_enabled": fields["hsts_enabled"],
            "http2_support": fields["http2_support"],
            "block_exploits": fields["block_exploits"],
            "allow_websocket_upgrade": fields["allow_websocket_upgrade"],
            "access_list_id": 0,
            "advanced_config": fields["advanced_config"],
            "locations": [],
            "trust_forwarded_proto": False,
            "enabled": fields["enabled"],
        }

    def create(self, entry: dict) -> str:
        override = _entry_options(entry).get("certificate_domain")
        cert_id, _ = self.find_certificate_id(entry["name"], override)
        if cert_id is None:
            raise NoCertificateError(f"kein passendes Zertifikat für {entry['name']} auf {self.label}")
        resp = self._request("POST", "/api/nginx/proxy-hosts", json=self._payload(entry, cert_id))
        resp.raise_for_status()
        return str(resp.json()["id"])

    def update(self, entry: dict, remote_id: str) -> str:
        override = _entry_options(entry).get("certificate_domain")
        cert_id, _ = self.find_certificate_id(entry["name"], override)
        if cert_id is None:
            raise NoCertificateError(f"kein passendes Zertifikat für {entry['name']} auf {self.label}")
        resp = self._request(
            "PUT", f"/api/nginx/proxy-hosts/{remote_id}", json=self._payload(entry, cert_id)
        )
        resp.raise_for_status()
        return remote_id

    def delete(self, remote_id: str) -> None:
        resp = self._request("DELETE", f"/api/nginx/proxy-hosts/{remote_id}")
        resp.raise_for_status()
