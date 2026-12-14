"""Integration mit Uptime Kuma (https://github.com/louislam/uptime-kuma),
Stand des Quelltexts: Version 2.5.5.

Uptime Kuma hat **keine REST-API zum Verwalten von Monitoren** — die eigene
Weboberfläche spricht per Socket.IO mit dem Server. Homelab Hub nutzt deshalb
zwei Wege, je nach Zweck:

**Lesen des Status: `GET /metrics`** (Prometheus-Textformat, eine einfache
HTTP-Anfrage). Je Monitor mit `monitor_id`-Label: `monitor_status`
(1 = online, 0 = offline, 2 = ausstehend, 3 = Wartung),
`monitor_response_time` (ms), `monitor_cert_days_remaining`,
`monitor_uptime_ratio{window="1d"|"30d"|"365d"}`. Pausierte Monitore
entfernt Uptime Kuma aus den Metriken (`prometheus.remove()` beim Stoppen).
Schutz per Basic Auth — **sobald in Uptime Kuma API-Keys aktiviert sind,
nur noch mit API-Key** (beliebiger Benutzername, Key als Passwort), sonst
mit Benutzername/Passwort (server/auth.js `apiAuth`). Limit: 60 Abrufe je
Minute, deshalb der Zwischenspeicher unten.

**Monitorliste und Anlegen: Socket.IO** (socket.io 4.8 auf dem Server).
Nach `login` schickt der Server *vor* der Bestätigung die komplette
`monitorList` (inkl. pausierter Monitore) und `notificationList`.
Anlegen über `add` mit denselben Vorgaben wie die Weboberfläche
(src/pages/EditMonitor.vue, `monitorDefaults`). Konten mit aktiver
Zwei-Faktor-Anmeldung lassen sich so nicht automatisiert nutzen.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from app import progress

STATUS_LABELS = {1: "online", 0: "offline", 2: "ausstehend", 3: "Wartung"}
STATUS_VARIANTS = {1: "success", 0: "error", 2: "warning", 3: "info"}
HTTP_TYPES = {"http", "keyword", "json-query", "real-browser"}
CACHE_TTL = 60  # Sekunden — /metrics ist auf 60 Abrufe je Minute begrenzt
CERT_WARN_DAYS = 14


class UptimeKumaError(Exception):
    """Uptime Kuma war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class UptimeKumaAuthError(UptimeKumaError):
    """Zugangsdaten abgelehnt, API-Key nötig oder Zwei-Faktor-Anmeldung aktiv."""


# --- /metrics auswerten -------------------------------------------------------

_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)")
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def _unescape(value: str) -> str:
    return value.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")


def parse_metrics(text: str) -> dict[int, dict]:
    """Prometheus-Text → {monitor_id: {...}}. Nur Monitore, für die Uptime
    Kuma gerade Metriken führt (also aktive)."""
    monitors: dict[int, dict] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m or not m.group(1).startswith("monitor_"):
            continue
        name, raw_labels, raw_value = m.groups()
        # Uptime Kuma schreibt fehlende Werte als Text „null“ ins Label.
        labels = {k: ("" if v == "null" else _unescape(v)) for k, v in _LABEL.findall(raw_labels or "")}
        try:
            monitor_id = int(labels.get("monitor_id", ""))
            value = float(raw_value)
        except ValueError:
            continue
        info = monitors.setdefault(monitor_id, {
            "id": monitor_id, "name": labels.get("monitor_name", ""),
            "type": labels.get("monitor_type", ""), "url": labels.get("monitor_url", ""),
            "hostname": labels.get("monitor_hostname", ""), "port": labels.get("monitor_port", ""),
            "status": None, "response_ms": None, "cert_days": None, "cert_valid": None,
            "uptime_1d": None, "uptime_30d": None,
        })
        if name == "monitor_status":
            info["status"] = int(value)
        elif name == "monitor_response_time":
            info["response_ms"] = None if value < 0 else int(value)
        elif name == "monitor_cert_days_remaining":
            info["cert_days"] = int(value)
        elif name == "monitor_cert_is_valid":
            info["cert_valid"] = bool(value)
        elif name == "monitor_uptime_ratio":
            window = labels.get("window")
            if window == "1d":
                info["uptime_1d"] = value
            elif window == "30d":
                info["uptime_30d"] = value
    return monitors


def monitors_from_metrics(metrics: dict[int, dict]) -> dict[int, dict]:
    """Monitorliste aus den /metrics-Labels — Ersatz, wenn keine Anmeldung
    per Socket.IO möglich ist (nur API-Key). Enthält nur aktive Monitore."""
    return {
        mid: {"id": mid, "name": info.get("name") or f"Monitor {mid}", "type": info.get("type") or "",
              "url": info.get("url") or "", "hostname": info.get("hostname") or "",
              "port": info.get("port") or None, "active": True}
        for mid, info in metrics.items()
    }


def describe_status(info: Optional[dict]) -> dict:
    """Anzeigefertige Zusammenfassung für Übersicht und Topologie."""
    if info is None:
        return {"label": "pausiert / keine Daten", "variant": "neutral", "status": None, "detail": ""}
    status = info.get("status")
    parts = []
    if info.get("response_ms") is not None:
        parts.append(f"{info['response_ms']} ms")
    if info.get("uptime_1d") is not None:
        parts.append(f"{info['uptime_1d'] * 100:.1f} % (24 h)")
    if info.get("cert_days") is not None:
        parts.append(f"Zertifikat {info['cert_days']} Tage")
    return {
        "label": STATUS_LABELS.get(status, "unbekannt"),
        "variant": STATUS_VARIANTS.get(status, "neutral"),
        "status": status,
        "detail": " · ".join(parts),
        "cert_days": info.get("cert_days"),
        "cert_warning": info.get("cert_days") is not None and info["cert_days"] < CERT_WARN_DAYS,
    }


# --- Monitore zuordnen und anlegen --------------------------------------------

def monitor_target(monitor: dict) -> str:
    """Host, den ein Monitor prüft: bei HTTP-Arten aus der URL, sonst das
    Feld `hostname` — klein geschrieben, ohne Port."""
    if monitor.get("type") in HTTP_TYPES and monitor.get("url"):
        return (urlparse(monitor["url"]).hostname or "").lower()
    return str(monitor.get("hostname") or "").lower()


def monitor_port(monitor: dict) -> Optional[int]:
    if monitor.get("type") in HTTP_TYPES and monitor.get("url"):
        parsed = urlparse(monitor["url"])
        return parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        return int(monitor.get("port"))
    except (TypeError, ValueError):
        return None


def match_entry(monitor: dict, entries: list[dict]) -> Optional[dict]:
    """Passender Homelab-Hub-Eintrag zu einem Monitor: Dienst per Domainname
    in der URL (oder Ziel-IP + Port), Maschine per Domainname oder IP."""
    target = monitor_target(monitor)
    if not target or monitor.get("type") == "group":
        return None
    is_http = monitor.get("type") in HTTP_TYPES
    for entry in entries:
        if entry["name"].lower() == target and (entry["type"] == "service") == is_http:
            return entry
    port = monitor_port(monitor)
    for entry in entries:
        if str(entry["target_address"]).lower() != target:
            continue
        if entry["type"] == "service" and is_http and entry.get("target_port") == port:
            return entry
        if entry["type"] == "host" and not is_http:
            return entry
    return None


def default_monitor_for(entry: dict) -> dict:
    """Vorschlag: Dienst → HTTP auf den Domainnamen, Maschine → Ping auf den
    Domainnamen (übersteht einen IP-Wechsel, wie bei Termix)."""
    if entry["type"] == "service":
        scheme = entry.get("scheme") or "http"
        port = entry.get("target_port")
        url = f"{scheme}://{entry['name']}"
        if entry.get("external") and port and port != (443 if scheme == "https" else 80):
            url += f":{port}"
        return {"type": "http", "name": entry["name"], "url": url, "hostname": "", "port": None}
    return {"type": "ping", "name": entry["name"], "url": "", "hostname": entry["name"], "port": None}


def build_monitor_payload(kind: str, name: str, url: str = "", hostname: str = "",
                          port: Optional[int] = None, interval: int = 60,
                          parent: Optional[int] = None, notification_ids: Optional[list[int]] = None,
                          description: str = "") -> dict:
    """Monitor-Objekt für `add`, mit den Vorgaben der Weboberfläche. Nur die
    Arten, die Homelab Hub anbietet: http, ping, port (TCP)."""
    if kind not in ("http", "ping", "port"):
        raise ValueError(f"nicht unterstützte Monitor-Art: {kind}")
    interval = max(20, int(interval))
    payload: dict[str, Any] = {
        "type": kind, "name": name, "description": description, "parent": parent,
        "interval": interval, "retryInterval": interval, "resendInterval": 0, "maxretries": 0,
        "notificationIDList": {str(i): True for i in (notification_ids or [])},
        "ignoreTls": False, "upsideDown": False, "expiryNotification": False,
        "maxredirects": 10, "accepted_statuscodes": ["200-299"],
        "method": "GET", "httpBodyEncoding": "json",
        "dns_resolve_type": "A", "dns_resolve_server": "",
        "kafkaProducerBrokers": [], "kafkaProducerSaslOptions": {"mechanism": "None"},
        "rabbitmqNodes": [], "conditions": [], "active": True,
        # Timeout wie die Oberfläche: HTTP 80 % des Intervalls (max. 48 s), Ping 10 s.
        "timeout": 10 if kind == "ping" else min(48, int(interval * 0.8)),
    }
    if kind == "http":
        payload["url"] = url
    elif kind == "ping":
        payload.update(hostname=hostname, ping_count=3, ping_numeric=True, packetSize=56,
                       ping_per_request_timeout=2)
    else:
        payload.update(hostname=hostname, port=int(port) if port else None)
    return payload


# --- Client -------------------------------------------------------------------

class UptimeKumaClient:
    kind = "uptimekuma"

    def __init__(self, row: dict, client: Optional[httpx.Client] = None):
        self.connection_id = row["id"]
        self.label = row["label"]
        self.url = row["url"].rstrip("/")
        self.username = row["username"]
        self.verify_tls = bool(row["verify_tls"])
        self._secret_encrypted = row["secret"]
        self._api_key_encrypted = row.get("api_key")
        self._client = client or httpx.Client(base_url=self.url, verify=self.verify_tls, timeout=5.0,
                                              event_hooks=progress.http_hooks(self.label))

    def _decrypt(self, value: Optional[str]) -> str:
        from app import settings
        return settings.decrypt_for(value, UptimeKumaError, self.label)

    def close(self) -> None:
        self._client.close()

    def monitor_url(self, monitor_id: int) -> str:
        return f"{self.url}/dashboard/{monitor_id}"

    def fetch_metrics(self) -> dict[int, dict]:
        api_key = self._decrypt(self._api_key_encrypted)
        auth = ("domainhub", api_key) if api_key else (self.username, self._decrypt(self._secret_encrypted))
        try:
            resp = self._client.get("/metrics", auth=auth)
        except httpx.HTTPError as exc:
            raise UptimeKumaError(f"{self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code == 401:
            hint = ("API-Key abgelehnt" if api_key else
                    "abgelehnt — sind in Uptime Kuma API-Keys aktiv? Dann liest /metrics nur noch mit API-Key")
            raise UptimeKumaAuthError(f"{self.label}: /metrics {hint}")
        if resp.status_code >= 400:
            raise UptimeKumaError(f"{self.label}: /metrics -> {resp.status_code}")
        return parse_metrics(resp.text)

    def session(self) -> "KumaSession":
        return KumaSession(self.url, self.username, self._decrypt(self._secret_encrypted),
                           self.verify_tls, self.label)


class KumaSession:
    """Angemeldete Socket.IO-Verbindung, nur für die Dauer eines `with`-Blocks."""

    def __init__(self, url: str, username: str, password: str, verify_tls: bool, label: str,
                 timeout: float = 15.0):
        self.url, self.username, self.password = url, username, password
        self.verify_tls, self.label, self.timeout = verify_tls, label, timeout
        self.monitors: dict[int, dict] = {}
        self.notifications: list[dict] = []
        self._monitor_list_seen = threading.Event()
        self._sio = None

    def __enter__(self) -> "KumaSession":
        import socketio

        if not self.username or not self.password:
            raise UptimeKumaAuthError(f"{self.label}: keine Zugangsdaten hinterlegt — Anlegen von Monitoren "
                                      "braucht Benutzername und Passwort (ein API-Key reicht dafür nicht)")

        sio = socketio.Client(reconnection=False, ssl_verify=self.verify_tls)
        self._sio = sio

        def on_monitor_list(data):
            self.monitors = {int(k): v for k, v in (data or {}).items()}
            self._monitor_list_seen.set()

        def on_notification_list(data):
            self.notifications = list(data or [])

        sio.on("monitorList", on_monitor_list)
        sio.on("notificationList", on_notification_list)
        try:
            with progress.step(f"{self.label}: Socket.IO-Verbindung aufbauen — wartet auf Antwort"):
                sio.connect(self.url, wait_timeout=self.timeout)
            with progress.step(f"{self.label}: anmelden — wartet auf Antwort"):
                resp = sio.call("login", {"username": self.username, "password": self.password, "token": ""},
                                timeout=self.timeout)
        except Exception as exc:  # socketio wirft je nach Fehler unterschiedliche Typen
            self.close()
            raise UptimeKumaError(f"{self.label}: Socket.IO-Verbindung fehlgeschlagen ({exc})") from exc
        resp = resp or {}
        if resp.get("tokenRequired"):
            self.close()
            raise UptimeKumaAuthError(f"{self.label}: Zwei-Faktor-Anmeldung aktiv — für Homelab Hub "
                                      "bitte ein eigenes Konto ohne 2FA verwenden")
        if not resp.get("ok"):
            self.close()
            reason = resp.get("msg", "unbekannt")
            hint = (" — Benutzername/Passwort stimmen nicht; ein API-Key gilt hier nicht"
                    if reason == "authIncorrectCreds" else "")
            raise UptimeKumaAuthError(f"{self.label}: Anmeldung abgelehnt ({reason}){hint}")
        # Die Liste kommt laut Server vor der Login-Bestätigung — kurz warten schadet nicht.
        self._monitor_list_seen.wait(5)
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._sio is not None:
            try:
                self._sio.disconnect()
            except Exception:
                pass
            self._sio = None

    def default_notification_ids(self) -> list[int]:
        return [int(n["id"]) for n in self.notifications if n.get("isDefault") in (True, 1, "1")]

    def groups(self) -> list[dict]:
        return sorted((m for m in self.monitors.values() if m.get("type") == "group"),
                      key=lambda m: (m.get("name") or "").lower())

    def add_monitor(self, payload: dict) -> int:
        try:
            resp = self._sio.call("add", payload, timeout=self.timeout) or {}
        except Exception as exc:
            raise UptimeKumaError(f"{self.label}: Anlegen fehlgeschlagen ({exc})") from exc
        if not resp.get("ok"):
            raise UptimeKumaError(f"{self.label}: Anlegen abgelehnt ({resp.get('msg', 'unbekannt')})")
        return int(resp["monitorID"])


def build_uptimekuma_client(row: dict) -> UptimeKumaClient:
    return UptimeKumaClient(row)


# --- Zwischenspeicher für den Status ------------------------------------------
#
# Übersicht und Topologie fragen den Status bei jedem Aufruf ab — aber
# höchstens einmal je Minute und Verbindung wirklich bei Uptime Kuma (auch
# ein Fehler wird so lange gemerkt, damit eine nicht erreichbare Instanz
# nicht jeden Seitenaufruf um den Timeout verzögert).

_cache: dict[int, tuple[float, Optional[dict], Optional[str]]] = {}
_cache_lock = threading.Lock()


def statuses(connections: list[dict], builder=None) -> tuple[dict, list[str]]:
    """{(connection_id, monitor_id): metrics-info} über alle Verbindungen,
    plus Fehlermeldungen."""
    builder = builder or build_uptimekuma_client  # erst hier auflösen, nicht beim Import
    result: dict[tuple[int, int], dict] = {}
    errors: list[str] = []
    now = time.time()
    for connection in connections:
        with _cache_lock:
            cached = _cache.get(connection["id"])
        if not cached or now - cached[0] > CACHE_TTL:
            client = builder(connection)
            try:
                cached = (now, client.fetch_metrics(), None)
            except UptimeKumaError as exc:
                cached = (now, None, str(exc))
            finally:
                client.close()
            with _cache_lock:
                _cache[connection["id"]] = cached
        _, metrics, error = cached
        if error:
            errors.append(error)
            continue
        for monitor_id, info in (metrics or {}).items():
            result[(connection["id"], monitor_id)] = info
    return result, errors


def connection_error(connection_id: int) -> Optional[str]:
    """Letzter Abruffehler einer Verbindung aus dem Zwischenspeicher."""
    with _cache_lock:
        cached = _cache.get(connection_id)
    return cached[2] if cached else None


def clear_cache(connection_id: Optional[int] = None) -> None:
    with _cache_lock:
        if connection_id is None:
            _cache.clear()
        else:
            _cache.pop(connection_id, None)
