"""Gemeinsames Gerüst der Weboberfläche: Vorlagen, Filter, Anmeldung, Antworten.

Hier liegt, was jede Seite braucht (`render`, `redirect`, `require_user`, `u`, `asset`,
die Jinja-Umgebung). `app/main.py` und die Bereiche unter `app/routes/` holen es von hier —
so kennen sich die Bereiche untereinander nicht und es gibt keine Import-Kreise.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import quote, urlencode, urlparse

from fastapi import FastAPI, Request
from apscheduler.triggers.cron import CronTrigger
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from app import adopt, ansible, audit, backup, existence, homeassistant, ipam, overview, setup_actions, unmanaged, network, auth, models, reconcile, scheduler, settings, version
from app import dashboards as dashboards_module
from app.dashboards import DashboardError, build_dashboard
from app.sources import SourceError, build_source_adapter
from app.targets import AdapterError, build_adapter
from app.targets.npm import certificate_key as npm_certificate_key
from app.termix import TermixError, build_termix_client
from app.dockhand import DockhandError, build_dockhand_client, first_published_port
from app import uptimekuma
from app.uptimekuma import UptimeKumaError, build_uptimekuma_client
from app import attention, dashy, dashy_backup, hub_backup, selftest
from app.dashy import DashyError, build_dashy_client
from app import update_status
from app import pihole_sync
from app import hardware
from app import domain_info, pihole_lists

# Nur für den Betrieb hinter einem pfadbasierten Reverse Proxy (z.B. eine
# lokale Vorschau über /proxy/<port>/...). Im normalen Betrieb läuft
# Homelab Hub an der Wurzel der eigenen Domain (siehe Plan Abschnitt 12),
# dort bleibt URL_PREFIX leer und u() ist ein no-op.
#
# Wichtig: Nur in die Seite eingebettete Pfade (Links, Formular-Ziele,
# das CSS) brauchen das Präfix — die schreibt der Proxy nicht um, weil er
# den Antwortkörper nicht anfasst. Der `Location`-Header echter Redirects
# (RedirectResponse) bleibt dagegen unpräfixiert, weil genau diesen
# Header ein pfadbasierter Reverse Proxy typischerweise selbst umschreibt
# (nginx `proxy_redirect` o.ä.) — würde Homelab Hub hier zusätzlich
# präfixieren, entstünde eine doppelte Verschachtelung.
URL_PREFIX = os.environ.get("URL_PREFIX", "").rstrip("/")


def u(path: str) -> str:
    return f"{URL_PREFIX}{path}"


def redirect(path: str, status_code: int = 303) -> RedirectResponse:
    return RedirectResponse(path, status_code=status_code)


BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["fromjson"] = json.loads
templates.env.globals["u"] = u


def format_datetime(value: Optional[str]) -> str:
    """ISO-Zeitstempel aus der DB (UTC) lesbar in Ortszeit des Servers,
    z.B. „24.09.2026, 15:06:36“. Unlesbares bleibt unverändert stehen."""
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d.%m.%Y, %H:%M:%S")
    except (TypeError, ValueError):
        return str(value)


templates.env.filters["dt"] = format_datetime


def format_unix(value) -> str:
    """Unix-Zeitstempel (Pi-hole) lesbar in Ortszeit."""
    try:
        return datetime.fromtimestamp(int(value)).strftime("%d.%m.%Y, %H:%M") if value else ""
    except (TypeError, ValueError, OSError):
        return ""


def format_ago(days) -> str:
    """Alter in Tagen als „heute“, „gestern“, „vor 3 Tagen“, „vor 2 Wochen“."""
    if days is None:
        return "unbekannt"
    if days < 1:
        hours = int(days * 24)
        return "gerade eben" if hours < 1 else f"vor {hours} Stunde{'n' if hours != 1 else ''}"
    if days < 2:
        return "gestern"
    if days < 14:
        return f"vor {int(days)} Tagen"
    if days < 60:
        return f"vor {int(days // 7)} Wochen"
    return f"vor {int(days // 30)} Monaten"


def format_bytes(value) -> str:
    """Bytes lesbar (1024er-Stufen): 17179869184 → „16 GiB“."""
    try:
        size = float(value)
    except (TypeError, ValueError):
        return str(value or "")
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(size) < 1024 or unit == "PiB":
            text = f"{size:.0f}" if unit == "B" or size >= 100 else f"{size:.1f}".rstrip("0").rstrip(".")
            return f"{text.replace('.', ',')} {unit}"
        size /= 1024
    return ""


def format_duration(seconds) -> str:
    """Laufzeit: 1036800 → „12 T 0 Std“, 5400 → „1 Std 30 Min“."""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return ""
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days} T {hours} Std"
    return f"{hours} Std {rest // 60} Min" if hours else f"{rest // 60} Min"


templates.env.filters["unix"] = format_unix
templates.env.filters["bytes"] = format_bytes
templates.env.filters["duration"] = format_duration
templates.env.filters["ago"] = format_ago


def asset(path: str) -> str:
    """URL einer statischen Datei mit Versions-Parameter aus Änderungszeit
    und Größe, z.B. `/static/topology.js?v=1a2b3c`. Ohne ihn verwenden
    Browser eine alte Datei heuristisch weiter (StaticFiles sendet kein
    Cache-Control) — nach einem Update liefe dann z.B. neues HTML mit
    altem Skript. Ändert sich die Datei, ändert sich die URL.
    """
    try:
        stat = (BASE_DIR / "static" / path).stat()
        version = format(hash((stat.st_mtime_ns, stat.st_size)) & 0xFFFFFFFF, "x")
    except OSError:
        return u(f"/static/{path}")
    return u(f"/static/{path}?v={version}")


templates.env.globals["asset"] = asset
templates.env.globals["secret_key_mismatch"] = settings.secret_key_mismatch
templates.env.globals["app_version"] = version.VERSION
templates.env.globals["app_build"] = version.BUILD
# Icon- und UI-Makros global, damit nicht jedes Template sie selbst
# importieren muss (Importe in base.html erreichen die Kind-Blöcke nicht).
templates.env.globals["icon"] = templates.env.get_template("_icons.html").module.icon
templates.env.globals["ui"] = templates.env.get_template("_ui.html").module


class NotAuthenticated(Exception):
    pass


def current_user(request: Request) -> Optional[dict]:
    token = request.cookies.get(auth.SESSION_COOKIE)
    if not token:
        return None
    return auth.verify_session_cookie(token)


def require_user(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise NotAuthenticated()
    return user


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("user", current_user(request))
    return templates.TemplateResponse(request, name, ctx)
