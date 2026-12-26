"""MCP-Dienst: der Hub als MCP-Server (Model Context Protocol) für Claude & Co.

Endpunkt `POST /mcp` (Streamable HTTP, zustandslos: jede Anfrage ist eine
JSON-RPC-Nachricht, die Antwort kommt als JSON — kein SSE-Strom, keine
Sitzung). Anmeldung mit `Authorization: Bearer hhmcp_…`; Tokens legt man
unter Integrationen → MCP-Dienst an.

Freigabe in drei Stufen, alle müssen zustimmen:

1. **Dienst an** (`mcp_enabled`) — aus, antwortet /mcp nur mit 503.
2. **Konfiguration** (`mcp_config`): je Bereich (Einträge, Proxmox, …) ein
   Schalter für Lesen und einer für Ändern; darunter jedes Werkzeug einzeln.
   Ab Werk ist Lesen an, Ändern aus.
3. **Token**: je Bereich `none`, `read` oder `write`.

Werkzeuge mit `dangerous` (Container anlegen, Gast stoppen, Eintrag löschen,
Ansible-Läufe …) antworten zuerst mit einer Vorschau; ausgeführt wird erst
mit `confirm: true`. Jeder Aufruf landet in `mcp_calls`, jede ausgeführte
Änderung zusätzlich im Protokoll (Kategorie `mcp`); als Auslöser steht
„mcp:<Token>“ in allen Protokollen.

Grenzen (bewusst keine Werkzeuge dafür): keine Einstellungen ändern, keine
Verbindungen (Quellen, Ziele, Integrationen) anlegen oder ändern, keine
Benutzer und Tokens verwalten, nie Geheimnisse ausgeben — `clean` entfernt
Passwörter, Tokens und Schlüssel aus jeder Antwort.

Die Werkzeuge selbst stehen in app/mcp_tools.py.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Union

from app import audit, models, settings, version

log = logging.getLogger(__name__)

TOKEN_PREFIX = "hhmcp_"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")   # neueste zuerst
SERVER_NAME = "homelab-hub"
MAX_TEXT = 60_000            # Antworttext je Werkzeug höchstens so lang
FAIL_WINDOW, FAIL_LIMIT = 600, 10   # so viele falsche Tokens je IP in 10 Minuten, dann Sperre

# Bereiche: (id, Bezeichnung, Symbol, Beschreibung)
AREAS: list[tuple[str, str, str, str]] = [
    ("overview", "Überblick", "layout-dashboard", "Zustand des Heimnetzes, Handlungsbedarf, Protokoll, Selbsttest"),
    ("entries", "Einträge", "list", "Maschinen und Dienste lesen, anlegen, ändern, löschen"),
    ("sync", "DNS & Proxy", "refresh-cw", "Ziele, Abgleichläufe und neuer Abgleich"),
    ("ipam", "IP-Adressen", "network", "Kategorien, Belegung, freie Adressen, Vormerkungen und Reservierungen"),
    ("proxmox", "Proxmox", "server", "Gäste, Starten/Stoppen, Snapshots und Snapshot-Zeitpläne"),
    ("lxc", "Container-Assistent", "box", "Neue LXC-Container anlegen und ihre Aufträge verfolgen"),
    ("ansible", "Ansible", "play", "Playbooks, Läufe, Zeitpläne starten"),
    ("updates", "Updates", "package-check", "Paket- und Container-Updates lesen und einspielen"),
    ("pihole", "Pi-hole", "shield-check", "Sync, Gravity, Updates, Allow-/Denylist"),
    ("backup", "Backup", "archive", "Backup-Stand, Läufe, Datei- und Dockhand-Backups starten"),
    ("network", "Netz & Geräte", "wifi", "Geräte im Netz, als bekannt markieren, Wake-on-LAN"),
    ("monitoring", "Uptime Kuma", "heart-pulse", "Monitor-Status und neue Monitore"),
]
AREA_IDS = [a[0] for a in AREAS]
SCOPES = ("none", "read", "write")

INSTRUCTIONS = (
    "Homelab Hub verwaltet ein Heimnetz: Maschinen und Dienste (Einträge) mit DNS (Pi-hole) und Reverse Proxy "
    "(Nginx Proxy Manager), Proxmox-Gäste, IP-Adressen, Ansible, Updates, Backups, Pi-hole und Uptime Kuma. "
    "Für einen ersten Überblick hub_status und attention_list aufrufen. Einträge lassen sich per ID oder Name "
    "(auch kurz, ohne Zone) angeben. Werkzeuge mit Parameter `confirm` ändern spürbar etwas: ohne confirm "
    "liefern sie nur eine Vorschau — die dem Benutzer zeigen und erst nach seiner Zustimmung mit confirm=true "
    "erneut aufrufen. Antworten sind deutsch; Zeiten in UTC (ISO 8601)."
)


class ToolError(Exception):
    """Fehler, den das Werkzeug dem Client als Ergebnis (isError) meldet."""


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Tool:
    name: str
    area: str
    kind: str                     # read | write
    title: str
    description: str
    fn: Callable[["Ctx", dict], Any]
    params: dict = field(default_factory=dict)       # JSON-Schema der Eigenschaften
    required: list = field(default_factory=list)
    dangerous: Union[bool, Callable[[dict], bool]] = False
    idempotent: bool = False

    @property
    def may_preview(self) -> bool:
        return bool(self.dangerous)

    def is_dangerous(self, args: dict) -> bool:
        return self.dangerous(args) if callable(self.dangerous) else bool(self.dangerous)

    def input_schema(self) -> dict:
        props = dict(self.params)
        if self.may_preview:
            props["confirm"] = {"type": "boolean", "description": "true = wirklich ausführen. Ohne: nur Vorschau, "
                                                                  "was geschehen würde."}
        return {"type": "object", "properties": props, "required": list(self.required), "additionalProperties": False}

    def describe(self) -> dict:
        annotations = {"title": self.title, "readOnlyHint": self.kind == "read",
                       "destructiveHint": bool(self.dangerous), "idempotentHint": self.kind == "read" or self.idempotent,
                       "openWorldHint": False}
        return {"name": self.name, "title": self.title, "description": self.description,
                "inputSchema": self.input_schema(), "annotations": annotations}


REGISTRY: dict[str, Tool] = {}


def tool(name: str, area: str, kind: str, title: str, description: str, params: Optional[dict] = None,
         required: Optional[list] = None, dangerous: Union[bool, Callable[[dict], bool]] = False,
         idempotent: bool = False) -> Callable:
    """Dekorator: Werkzeug anmelden. Die Funktion bekommt (ctx, args)."""
    assert area in AREA_IDS and kind in ("read", "write") and name not in REGISTRY, name

    def wrap(fn: Callable) -> Callable:
        REGISTRY[name] = Tool(name=name, area=area, kind=kind, title=title, description=description, fn=fn,
                              params=params or {}, required=required or [], dangerous=dangerous, idempotent=idempotent)
        return fn
    return wrap


def tools() -> list[Tool]:
    _load_tools()
    return list(REGISTRY.values())


def _load_tools() -> None:
    from app import mcp_tools  # noqa: F401 - meldet die Werkzeuge an


# --- Konfiguration -------------------------------------------------------------------------

def enabled() -> bool:
    return settings.get_bool("mcp_enabled")


def config() -> dict:
    """{"areas": {bereich: {"read": bool, "write": bool}}, "tools": {name: False, …}} — Lücken mit den Vorgaben
    (Lesen an, Ändern aus, jedes Werkzeug an)."""
    try:
        raw = json.loads(settings.get("mcp_config") or "{}")
    except ValueError:
        raw = {}
    areas = raw.get("areas") if isinstance(raw.get("areas"), dict) else {}
    out = {"areas": {}, "tools": {}}
    for area in AREA_IDS:
        a = areas.get(area) if isinstance(areas.get(area), dict) else {}
        out["areas"][area] = {"read": bool(a.get("read", True)), "write": bool(a.get("write", False))}
    tools_raw = raw.get("tools") if isinstance(raw.get("tools"), dict) else {}
    out["tools"] = {k: bool(v) for k, v in tools_raw.items() if isinstance(k, str)}
    return out


def save_config(cfg: dict) -> None:
    clean_cfg = {"areas": {a: {"read": bool(cfg["areas"].get(a, {}).get("read")),
                               "write": bool(cfg["areas"].get(a, {}).get("write"))} for a in AREA_IDS},
                 "tools": {k: False for k, v in (cfg.get("tools") or {}).items() if v is False and k in REGISTRY}}
    settings.set("mcp_config", json.dumps(clean_cfg, sort_keys=True))


def tool_active(t: Tool, cfg: Optional[dict] = None) -> bool:
    """In der Konfiguration freigegeben (Bereich für Lesen/Ändern und das Werkzeug selbst)?"""
    cfg = cfg or config()
    return bool(cfg["areas"][t.area][t.kind]) and cfg["tools"].get(t.name, True)


def scopes_of(token: dict) -> dict:
    try:
        raw = json.loads(token.get("scopes") or "{}")
    except ValueError:
        raw = {}
    return {a: (raw.get(a) if raw.get(a) in SCOPES else "none") for a in AREA_IDS}


def token_allows(token: dict, t: Tool) -> bool:
    scope = scopes_of(token)[t.area]
    return scope == "write" or (scope == "read" and t.kind == "read")


def available_tools(token: dict) -> list[Tool]:
    cfg = config()
    return [t for t in tools() if tool_active(t, cfg) and token_allows(token, t)]


def why_blocked(token: dict, t: Tool) -> Optional[str]:
    cfg = config()
    area = dict((a[0], a[1]) for a in AREAS)[t.area]
    if not cfg["areas"][t.area][t.kind]:
        return f"Im Hub ist für „{area}“ {'Ändern' if t.kind == 'write' else 'Lesen'} per MCP ausgeschaltet."
    if not cfg["tools"].get(t.name, True):
        return f"Das Werkzeug {t.name} ist im Hub ausgeschaltet."
    if not token_allows(token, t):
        return f"Das Token „{token['label']}“ darf in „{area}“ nicht {'ändern' if t.kind == 'write' else 'lesen'}."
    return None


# --- Tokens -----------------------------------------------------------------------------------

def hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def clean_scopes(raw: dict) -> dict:
    return {a: (raw.get(a) if raw.get(a) in SCOPES else "none") for a in AREA_IDS}


def create_token(label: str, scopes: dict, expires_days: Optional[int], actor: Optional[str]) -> tuple[int, str]:
    """Neues Token; der Klartext kommt nur hier einmal zurück, gespeichert wird der Hash."""
    plain = TOKEN_PREFIX + secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(days=expires_days)).isoformat() if expires_days else None
    token_id = models.create_mcp_token(label=label.strip()[:60], token_hash=hash_token(plain),
                                       hint=plain[:10] + "…" + plain[-4:], scopes=json.dumps(clean_scopes(scopes)),
                                       expires_at=expires, created_by=actor)
    return token_id, plain


def token_state(token: dict, now: Optional[str] = None) -> str:
    """active | revoked | expired"""
    if token.get("revoked_at"):
        return "revoked"
    if token.get("expires_at") and token["expires_at"] <= (now or datetime.now(timezone.utc).isoformat()):
        return "expired"
    return "active"


_fail_lock = threading.Lock()
_failures: dict[str, list[float]] = {}


def locked(ip: str) -> bool:
    with _fail_lock:
        recent = [t for t in _failures.get(ip, []) if t > time.monotonic() - FAIL_WINDOW]
        _failures[ip] = recent
        return len(recent) >= FAIL_LIMIT


def note_failure(ip: str) -> None:
    with _fail_lock:
        _failures.setdefault(ip, []).append(time.monotonic())


def reset_failures() -> None:
    with _fail_lock:
        _failures.clear()


def authenticate(header: Optional[str]) -> Optional[dict]:
    """Token aus `Authorization: Bearer …` — nur aktive."""
    if not header or not header.lower().startswith("bearer "):
        return None
    plain = header[7:].strip()
    if not plain.startswith(TOKEN_PREFIX):
        return None
    token = models.get_mcp_token_by_hash(hash_token(plain))
    if not token or token_state(token) != "active":
        return None
    return token


# --- Antworten säubern ----------------------------------------------------------------------

_SECRET_EXACT = {"secret", "password", "token", "api_key", "api_token", "token_hash", "private_key", "become_secret",
                 "hawser_token", "ha_token", "github_token", "smtp_password", "mqtt_password", "pushover_token",
                 "pushover_user", "key"}
_SECRET_SUFFIX = ("_secret", "_password", "_token", "_api_key", "_private_key")


def is_secret_key(key: str) -> bool:
    k = key.lower()
    return k in _SECRET_EXACT or k.endswith(_SECRET_SUFFIX)


def clean(value: Any) -> Any:
    """Rekursiv: Geheimnisse raus, Mengen und Tupel zu Listen, Rest unverändert."""
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items() if not is_secret_key(str(k))}
    if isinstance(value, (list, tuple, set)):
        return [clean(v) for v in value]
    return value


# --- Aufruf eines Werkzeugs ------------------------------------------------------------------

@dataclass
class Ctx:
    token: dict
    confirmed: bool
    ip: str = ""

    @property
    def actor(self) -> str:
        return f"mcp:{self.token['label']}"

    def preview(self, summary: str, **details: Any) -> dict:
        """Antwort eines gefährlichen Werkzeugs ohne confirm."""
        return {"preview": True, "would": summary, **details,
                "hint": "Noch nichts geschehen. Dem Benutzer zeigen und nach Zustimmung mit confirm=true erneut aufrufen."}


_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


def check_args(t: Tool, args: Any) -> dict:
    """Argumente gegen das Schema prüfen (Typen, Pflicht, Aufzählungen) — Fehler als ToolError."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("Argumente müssen ein Objekt sein.")
    schema = t.input_schema()["properties"]
    unknown = [k for k in args if k not in schema]
    if unknown:
        raise ToolError(f"Unbekannte Parameter: {', '.join(unknown)}. Erlaubt: {', '.join(schema) or 'keine'}.")
    for name in t.required:
        if args.get(name) in (None, ""):
            raise ToolError(f"Parameter „{name}“ fehlt.")
    out = {}
    for key, value in args.items():
        spec = schema[key]
        if value is None:
            continue
        types = spec.get("type")
        allowed = types if isinstance(types, list) else [types] if types else []
        if allowed and not any(isinstance(value, _TYPES[x]) and not (x in ("integer", "number") and isinstance(value, bool))
                               for x in allowed):
            # Zahlen als Text sind häufig — großzügig umwandeln
            if "integer" in allowed and isinstance(value, str) and value.strip().lstrip("-").isdigit():
                value = int(value.strip())
            elif "boolean" in allowed and isinstance(value, str) and value.lower() in ("true", "false"):
                value = value.lower() == "true"
            else:
                raise ToolError(f"Parameter „{key}“: erwartet {' oder '.join(allowed)}.")
        if "enum" in spec and value not in spec["enum"]:
            raise ToolError(f"Parameter „{key}“: erlaubt sind {', '.join(map(str, spec['enum']))}.")
        out[key] = value
    return out


def _summary(out: Any) -> str:
    if isinstance(out, dict):
        for key in ("message", "would", "status"):
            if isinstance(out.get(key), str):
                return out[key][:300]
    return ""


def call_tool(token: dict, name: str, raw_args: Any, ip: str = "") -> dict:
    """tools/call — Ergebnis im MCP-Format; Fehler des Werkzeugs als isError, nie als Ausnahme."""
    _load_tools()
    t = REGISTRY.get(name)
    if not t:
        raise RpcError(-32602, f"Unbekanntes Werkzeug: {name}")
    started = time.monotonic()
    status, out, text = "ok", None, ""
    blocked = why_blocked(token, t)
    try:
        if blocked:
            raise ToolError(blocked)
        args = check_args(t, raw_args)
        confirmed = bool(args.pop("confirm", False))
        ctx = Ctx(token=token, confirmed=confirmed or not t.is_dangerous(args), ip=ip)
        out = clean(t.fn(ctx, args))
        if isinstance(out, dict) and out.get("preview"):
            status = "preview"
    except ToolError as exc:
        status, text = ("blocked" if blocked else "error"), str(exc)
    except Exception as exc:  # noqa: BLE001 - ein Werkzeug darf den Dienst nie umwerfen
        log.exception("MCP-Werkzeug %s", name)
        status, text = "error", f"Interner Fehler: {type(exc).__name__}: {exc}"
    duration = int((time.monotonic() - started) * 1000)
    if status in ("ok", "preview"):
        text = json.dumps(out, ensure_ascii=False, indent=1, default=str)
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT] + "\n… (gekürzt — enger filtern oder `limit` setzen)"
    message = text if status in ("error", "blocked") else _summary(out)
    models.add_mcp_call(token_id=token["id"], token_label=token["label"], tool=name, kind=t.kind, status=status,
                        message=message[:500] or None, duration_ms=duration, ip=ip or None)
    if t.kind == "write" and status in ("ok", "error"):
        audit.log("mcp", "werkzeug_ausgefuehrt" if status == "ok" else "werkzeug_fehlgeschlagen",
                  actor=f"mcp:{token['label']}", werkzeug=name, argumente=clean(raw_args or {}),
                  ergebnis=message[:300] or None)
    return {"content": [{"type": "text", "text": text}], "isError": status in ("error", "blocked")}


# --- JSON-RPC ------------------------------------------------------------------------------------

def negotiate(requested: Any) -> str:
    return requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]


def handle(message: Any, token: dict, ip: str = "") -> Optional[dict]:
    """Eine JSON-RPC-Nachricht → Antwort (oder None bei Benachrichtigungen/Antworten des Clients)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Ungültige JSON-RPC-Nachricht.")
    msg_id = message.get("id")
    method = message.get("method")
    if method is None:          # Antwort des Clients auf eine Anfrage des Servers — gibt es hier nicht
        return None
    if "id" not in message:     # Benachrichtigung (notifications/initialized, cancelled …)
        return None
    params = message.get("params") or {}
    try:
        if method == "initialize":
            result = {"protocolVersion": negotiate(params.get("protocolVersion")),
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": SERVER_NAME, "title": "Homelab Hub", "version": version.VERSION},
                      "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [t.describe() for t in available_tools(token)]}
        elif method == "tools/call":
            if not isinstance(params.get("name"), str):
                raise RpcError(-32602, "tools/call braucht „name“.")
            result = call_tool(token, params["name"], params.get("arguments"), ip)
        elif method in ("resources/list", "resources/templates/list"):
            result = {"resources" if method == "resources/list" else "resourceTemplates": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        else:
            raise RpcError(-32601, f"Methode nicht unterstützt: {method}")
    except RpcError as exc:
        return _error(msg_id, exc.code, str(exc))
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}
