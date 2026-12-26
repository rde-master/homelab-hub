"""FastAPI-Anwendung: Routen, Auth-Absicherung, Rendering."""

from __future__ import annotations

import ipaddress
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from urllib.parse import quote, urlencode, urlparse

from fastapi import FastAPI, Request
from apscheduler.triggers.cron import CronTrigger
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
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
from app import attention, dashy, dashy_backup, hub_backup, kpis, pihole_update, progress, selftest, whatsnew, widgets
from app.dashy import DashyError, build_dashy_client
from app import dependencies, devices, discover, github, markdown_lite, proxmox_actions, update_status, wol
from app import backup_runs, notify, pihole_sync
from app import hardware
from app import domain_info, pihole_lists

from app.web import (  # noqa: F401 - das gemeinsame Gerüst, hier weiter unter den alten Namen erreichbar
    BASE_DIR,
    NotAuthenticated,
    URL_PREFIX,
    asset,
    client_ip,
    current_user,
    format_ago,
    format_bytes,
    format_datetime,
    format_duration,
    format_unix,
    redirect,
    render,
    require_user,
    templates,
    u,
)

from app.routes import auth as auth_routes, homeassistant as homeassistant_routes, backup as backup_routes, ipam as ipam_routes, runs as runs_routes, pihole as pihole_routes, settings as settings_routes, adopt as adopt_routes, ansible as ansible_routes, widgets as widget_routes, whatsnew as whatsnew_routes, pushover as pushover_routes, devices as device_routes, snapshots as snapshot_routes, lxc as lxc_routes, mcp as mcp_routes, notifications as notification_routes, file_backup as file_backup_routes, dockhand_backup as dockhand_backup_routes
from app.routes.ansible import _host_ansible_runs  # noqa: F401


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    models.check_db_dir()
    models.init_db()
    auth.ensure_admin_created()
    models.fail_orphaned_ansible_runs()
    models.fail_orphaned_pihole_jobs()
    models.fail_orphaned_provision_jobs()
    models.fail_orphaned_host_facts()
    backup_runs.fail_orphaned()
    if settings.secret_key_mismatch():
        audit.log("system", "secret_key_passt_nicht", detail_text="Gespeicherte Zugangsdaten lassen sich mit dem "
                  "jetzigen SECRET_KEY nicht entschlüsseln — bisherigen SECRET_KEY wieder setzen.")
    scheduler.start()
    yield
    scheduler.shutdown()


# Das Web-App-Manifest kennt Pythons mimetypes nicht von sich aus.
mimetypes.add_type("application/manifest+json", ".webmanifest")

app = FastAPI(title="Homelab Hub", version=version.VERSION, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
# Fortschritt der Aktualisieren-Knöpfe: Anfragen mit X-Progress-Id tragen ihre Schritte ein
app.add_middleware(progress.ProgressMiddleware)


@app.exception_handler(NotAuthenticated)
def _redirect_to_login(request: Request, exc: NotAuthenticated) -> RedirectResponse:
    return redirect("/login")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    """Für Browser und Werkzeuge, die das Icon ohne Blick in die Seite an der
    festen Stelle suchen (z.B. Lesezeichen-Importe, Dashboards)."""
    return FileResponse(BASE_DIR / "static" / "icons" / "favicon.ico", media_type="image/x-icon")


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/progress/{progress_id}")
def progress_state(request: Request, progress_id: str) -> JSONResponse:
    """Schritte eines laufenden Aktualisieren-Vorgangs — fragt app/static/progress.js ab."""
    require_user(request)
    if not progress.valid_id(progress_id):
        return JSONResponse({"known": False}, status_code=400)
    return JSONResponse(progress.snapshot(progress_id), headers={"Cache-Control": "no-store"})


# --- Anmelden und Abmelden: app/routes/auth.py ---
app.include_router(auth_routes.router)


# --- Übersicht ---------------------------------------------------------------

def _target_applies(kind: str, entry: dict) -> bool:
    if kind == "npm":
        return entry["type"] == "service"
    return entry["type"] == "host" or (entry["type"] == "service" and bool(entry["explicit_dns"]))


def _entry_status(entry: dict, targets: list[dict]) -> list[dict]:
    """Status je Ziel, auf DB-Basis (Mapping vorhanden/fehlt/ausgeschlossen).
    Eine echte Abweichungsprüfung würde für jeden Seitenaufruf alle Ziele
    live abfragen — das bleibt dem Abgleichlauf und /runs vorbehalten.
    """
    out = []
    for t in targets:
        if not _target_applies(t["kind"], entry):
            continue
        excluded = models.is_excluded(entry["id"], t["id"])
        mapping = models.get_mapping(entry["id"], t["id"])
        if excluded:
            state = "ausgeschlossen"
        elif mapping:
            state = "vorhanden"
        else:
            state = "fehlt"
        out.append({"target": t, "state": state})
    return out


def _overview_data() -> tuple[dict, list[dict], list[str]]:
    """Bestand, wie ihn die Übersicht zeigt (app/overview.py), samt Uptime-Kuma-Status."""
    kuma_connections = models.list_uptimekuma_connections(enabled_only=True)
    kuma_map, kuma_errors = uptimekuma.statuses(kuma_connections) if kuma_connections else ({}, [])
    data = overview.build(
        kuma_for=(lambda e: _kuma_status_for(e, kuma_map)) if kuma_connections else (lambda e: None),
        entry_url=_entry_url)
    return data, kuma_connections, kuma_errors


def _ha_overview() -> tuple[dict, bool]:
    """Für Home Assistant: dieselben Daten, plus ob die Erreichbarkeit gerade verlässlich ist."""
    data, _, kuma_errors = _overview_data()
    return data, not kuma_errors


homeassistant.overview_provider = _ha_overview
widgets.overview_provider = _ha_overview
attention.provider = lambda: _overview_data()[0]


def _nav_badges() -> dict[str, dict]:
    """Zähler und Punkte an den Menüpunkten der Seitenleiste."""
    info = attention.summary()
    badges: dict[str, dict] = {}
    if info["count"]:
        badges["/attention"] = {"text": str(info["count"]), "tone": "error" if info["errors"] else "warning",
                                "title": f"{info['count']} offene Punkte" + (f", davon {info['errors']} Fehler" if info["errors"] else "")}
    if info["backup"] in ("error", "warn"):
        badges["/backup"] = {"text": "", "tone": "error" if info["backup"] == "error" else "warning",
                             "title": "Backup: " + ("Fehler" if info["backup"] == "error" else "Warnung")}
    if info.get("snapshots") in ("error", "warn"):
        badges["/snapshots"] = {"text": "", "tone": "error" if info["snapshots"] == "error" else "warning",
                                "title": "Snapshots: " + ("Fehler" if info["snapshots"] == "error" else "ausgeblieben")}
    if info.get("pihole_updates"):
        n = info["pihole_updates"]
        badges["/pihole"] = badges["/pihole/updates"] = {
            "text": str(n), "tone": "warning", "title": f"{n} Pi-hole{'s' if n != 1 else ''} mit verfügbarem Update"}
    if info.get("devices"):
        badges["/devices"] = {"text": str(info["devices"]), "tone": "warning",
                              "title": f"{info['devices']} neue{'s' if info['devices'] == 1 else ''} Gerät{'e' if info['devices'] != 1 else ''} im Netz"}
    return badges


templates.env.globals["nav_badges"] = _nav_badges
templates.env.globals["whatsnew_popup"] = whatsnew.popup


@app.get("/search/index.json")
def search_index(request: Request) -> JSONResponse:
    """Verzeichnis für die Suche (Strg+K): Maschinen, Dienste, Verbindungen, Container.
    Die Menüpunkte kennt die Seite selbst. Gefiltert wird im Browser."""
    require_user(request)
    items: list[dict] = []
    for e in models.list_entries():
        host = e["type"] == "host"
        target = e.get("target_address") or ""
        if not host and e.get("target_port"):
            target += f":{e['target_port']}"
        items.append({"t": e["name"], "s": target, "h": f"/entries/{e['id']}",
                      "k": ("Maschine" if host else "Dienst") + (" · extern" if e.get("external") else ""),
                      "x": e.get("note") or ""})
    connections = (
        [("Ziel", f"/targets/{t['id']}", t) for t in models.list_targets()]
        + [("Quelle", f"/sources/{s['id']}", s) for s in models.list_sources()]
        + [("Update-Dashboard", f"/dashboards/{d['id']}/browse", d) for d in models.list_dashboards()]
        + [("Dockhand", f"/dockhand/{c['id']}/browse", c) for c in models.list_dockhand_connections()]
        + [("Uptime Kuma", f"/uptimekuma/{c['id']}/browse", c) for c in models.list_uptimekuma_connections()]
        + [("Termix", f"/termix/{c['id']}/browse", c) for c in models.list_termix_connections()]
        + [("Dashy", f"/dashy/{c['id']}/browse", c) for c in models.list_dashy_connections()])
    for kind, href, row in connections:
        items.append({"t": row["label"], "s": row.get("url") or "", "h": href, "k": kind, "x": ""})
    for connection_id, env in update_status._all_envs():
        for c in env["containers"] or []:
            items.append({"t": c["name"], "s": f"{env['name']} · {c['image']}", "h": f"/dockhand/{connection_id}/browse",
                          "k": "Container", "x": ""})
    return JSONResponse(items, headers={"Cache-Control": "no-store"})


@app.get("/attention")
def attention_page(request: Request) -> HTMLResponse:
    """Handlungsbedarf: alles Offene an einer Stelle (app/attention.py).

    Ansicht: Kacheln (Vorgabe) oder Liste — `?ansicht=liste|kacheln` wählt um, ein
    Cookie merkt sich die Wahl."""
    require_user(request)
    data, _, kuma_errors = _overview_data()
    items = attention.collect(data)
    attention.reset()   # die Seitenleiste zählt gleich mit dem frischen Stand
    groups = [{"id": gid, "label": label, "icon": ic, "items": [i for i in items if i["group"] == gid]}
              for gid, label, ic in attention.GROUPS]
    wanted = request.query_params.get("ansicht")
    view = wanted if wanted in ("kacheln", "liste") else request.cookies.get("attention_view")
    view = view if view in ("kacheln", "liste") else "kacheln"
    resp = render(request, "attention.html", groups=groups, total=len(items), kuma_errors=kuma_errors,
                  errors=sum(1 for i in items if i["state"] == "error"), view=view,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))
    if wanted in ("kacheln", "liste"):
        resp.set_cookie("attention_view", wanted, max_age=365 * 86400, samesite="lax", httponly=True, path=u("/") or "/")
    return resp


def _load_updates_if_missing(status: dict) -> None:
    """Noch kein Update-Stand (gleich nach dem Start, Hintergrundabruf aus)? Dann
    im Hintergrund laden — die Seite selbst wartet nicht darauf."""
    if status["configured"] and not status["loaded"]:
        scheduler.refresh_updates_now()


def _entry_updates(entry: dict) -> dict:
    """Update-Stand eines Eintrags für Liste und Reiter: Pakete (Update Dashboard)
    und Container (Dockhand). `known` ist falsch, wenn nichts zugeordnet ist."""
    if entry["type"] == "host":
        pkg = update_status.host_update_info(entry)
        docker = update_status.host_container_updates(entry)
        return {"known": bool(pkg or docker), "packages": pkg, "containers": docker,
                "count": (pkg["count"] if pkg else 0) + (docker["count"] if docker else 0)}
    container = update_status.service_container(entry)
    release = github.state(entry)
    return {"known": container is not None or bool(release and (release["latest"] or release["status"] == "missing")),
            "container": container, "github": release,
            "count": (1 if container and container["has_update"] else 0) + (1 if release and release["has_update"] else 0)}


@app.get("/")
def home(request: Request) -> HTMLResponse:
    """Übersicht: das Heimnetz als 3D-Karte (Bereich → Maschine → Dienst).
    Die Tabelle aller Einträge liegt unter /list."""
    require_user(request)
    data, kuma_connections, kuma_errors = _overview_data()
    _load_updates_if_missing(data["update_status"])
    # Was Proxmox, UniFi und Dockhand kennen, der Hub aber nicht: durchsichtige Kästchen in der Karte.
    # Nur für diese Seite — Kennzahlen, Handlungsbedarf, Home Assistant und Widgets zählen den Bestand.
    found = discover.view(data["groups"])
    if not found["loaded"]:
        scheduler.refresh_discovery_now()
    data = {**data, "discovered": found}
    last_runs = models.list_runs(limit=1)
    return render(request, "home.html", data=data, stats=data["stats"], kuma_enabled=bool(kuma_connections),
                  kuma_errors=kuma_errors, last_run=last_runs[0] if last_runs else None,
                  updates=data["update_status"], found=found,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.post("/discover/refresh")
def discover_refresh(request: Request) -> RedirectResponse:
    """Proxmox und UniFi neu lesen (Kästchen „nicht erfasst“ in der Übersicht); die Container
    kommen mit dem Update-Stand, der deshalb gleich mit aufgefrischt wird."""
    user = require_user(request)
    errors = discover.refresh()
    if models.list_dockhand_connections(enabled_only=True):
        errors += update_status.refresh()["errors"]
    audit.log("system", "bestandssuche", actor=user["username"], fehler=errors or None)
    back = "/devices" if request.query_params.get("next") == "/devices" else "/"
    if errors:
        return redirect(f"{back}?" + urlencode({"error": "Nicht alles lesbar: " + "; ".join(errors)}))
    return redirect(f"{back}?" + urlencode({"msg": "Proxmox, UniFi und Dockhand neu eingelesen"}))


@app.get("/discover/status")
def discover_status(request: Request) -> JSONResponse:
    """Für die Übersicht, solange die erste Suche noch läuft: ist sie fertig?"""
    require_user(request)
    return JSONResponse({"loaded": discover.loaded()}, headers={"Cache-Control": "no-store"})


@app.get("/list")
def index(request: Request) -> HTMLResponse:
    """Liste aller verwalteten Dienste und Maschinen (früher die Übersicht)."""
    require_user(request)
    # Externe Einträge haben eine eigene Rubrik (/external) — hier nur Verwaltetes.
    entries = [e for e in models.list_entries() if not e.get("external")]
    targets = models.list_targets()
    type_filter = request.query_params.get("type")
    if type_filter not in ("service", "host"):
        type_filter = None
    kuma_connections = models.list_uptimekuma_connections(enabled_only=True)
    kuma_map, kuma_errors = uptimekuma.statuses(kuma_connections)
    rows = []
    for e in entries:
        rows.append({
            "entry": e, "statuses": _entry_status(e, targets),
            "has_exclusions": bool(models.list_exclusions_for_entry(e["id"])),
            "updates": _entry_updates(e),
            "kuma": _kuma_status_for(e, kuma_map) if kuma_connections else None,
        })
    # Kennzahlen immer über den gesamten Bestand, unabhängig vom Typfilter.
    stats = {
        "services": sum(1 for r in rows if r["entry"]["type"] == "service"),
        "hosts": sum(1 for r in rows if r["entry"]["type"] == "host"),
        "updates": sum(1 for r in rows if r["updates"]["count"]),
        "missing": sum(1 for r in rows if any(s["state"] == "fehlt" for s in r["statuses"])),
        "kuma_linked": sum(1 for r in rows if r["kuma"]),
        "kuma_offline": sum(1 for r in rows if r["kuma"] and r["kuma"]["status"] == 0),
    }
    if type_filter:
        rows = [r for r in rows if r["entry"]["type"] == type_filter]
    last_runs = models.list_runs(limit=1)
    updates = update_status.status(entries)
    _load_updates_if_missing(updates)
    return render(request, "list.html", rows=rows, targets=targets, type_filter=type_filter,
                  stats=stats, last_run=last_runs[0] if last_runs else None,
                  kuma_enabled=bool(kuma_connections), kuma_errors=kuma_errors,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"),
                  updates=updates, update_last_refresh_display=updates["age"])


@app.get("/external")
def external_list(request: Request) -> HTMLResponse:
    """Rubrik „Extern“: Dienste und Maschinen außerhalb der eigenen Zone bzw.
    des eigenen Netzes — nicht in NPM/Pi-hole, aber in allen Integrationen."""
    require_user(request)
    entries = [e for e in models.list_entries() if e.get("external")]
    kuma_connections = models.list_uptimekuma_connections(enabled_only=True)
    kuma_map, kuma_errors = uptimekuma.statuses(kuma_connections) if kuma_connections else ({}, [])
    rows = []
    for e in entries:
        rows.append({
            "entry": e, "url": _entry_url(e),
            "update_info": update_status.host_update_count(e) if e["type"] == "host" else None,
            "kuma": _kuma_status_for(e, kuma_map) if kuma_connections else None,
        })
    return render(request, "external.html", rows=rows, kuma_enabled=bool(kuma_connections),
                  kuma_errors=kuma_errors,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


def _entry_url(entry: dict) -> Optional[str]:
    """Aufrufbare Adresse eines Dienstes (Schema, Name, ggf. Port) — für
    „Öffnen“, Uptime Kuma und Dashy. Maschinen haben keine."""
    if entry["type"] != "service":
        return None
    scheme = entry.get("scheme") or "http"
    port = entry.get("target_port")
    default_port = 443 if scheme == "https" else 80
    # Intern läuft der Aufruf über den Proxy (Standardport); extern zählt der eingetragene Port.
    if entry.get("external") and port and port != default_port:
        return f"{scheme}://{entry['name']}:{port}"
    return f"{scheme}://{entry['name']}"


@app.post("/update-status/refresh")
def update_status_refresh(request: Request) -> RedirectResponse:
    user = require_user(request)
    result = update_status.refresh()
    audit.log("system", "update_status_aktualisiert", actor=user["username"], fehler=result["errors"],
              nachgezogen=[h["name"] for h in result["healed"]] or None)
    next_path = request.query_params.get("next") or "/"
    if not next_path.startswith("/") or next_path.startswith("//"):
        next_path = "/"
    sep = "&" if "?" in next_path else "?"
    if result["errors"]:
        if next_path.split("?")[0] in ("/", "/list"):
            return redirect(next_path)   # die Seite zeigt die Fehler selbst an (update_status.errors)
        return redirect(f"{next_path}{sep}" + urlencode({"error": "; ".join(result["errors"])}))
    message = "Update-Stand aktualisiert"
    if result["healed"]:
        message += " — Container-Verknüpfung nachgezogen: " + ", ".join(h["name"] for h in result["healed"])
    return redirect(f"{next_path}{sep}" + urlencode({"msg": message}))


# --- Updates anstoßen: Container über Dockhand, Pakete über Ansible ------------------

@app.post("/entries/{entry_id}/updates/containers")
async def entry_update_containers(request: Request, entry_id: int) -> RedirectResponse:
    """Container einer Docker-Maschine (oder den verknüpften Container eines Dienstes) mit dem
    neuesten Image neu anlegen lassen. Läuft im Hintergrund; aktualisiert wird nur, wofür
    Dockhand ein Update meldet."""
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect("/list")
    form = await request.form()
    wanted = {str(v) for v in form.getlist("container")}
    if entry["type"] == "host":
        docker = update_status.host_container_updates(entry)
        tab = "updates"
        pending = docker["containers"] if docker else []
        target = (docker["connection_id"], docker["environment_id"]) if docker else None
    else:
        container = update_status.service_container(entry)
        tab = "dockhand"
        pending = [container] if container and container["has_update"] else []
        target = (container["connection_id"], container["environment_id"]) if container else None
    chosen = [c for c in pending if c.get("id") and (not wanted or c["id"] in wanted)]
    if not target or not chosen:
        return _entry_back(entry_id, tab, error="Dafür meldet Dockhand kein Image-Update (Stand ggf. erst aktualisieren).", form=form)
    names = [c["name"] for c in chosen]
    if not update_status.start_container_update(target[0], target[1], [c["id"] for c in chosen], names, actor=user["username"]):
        return _entry_back(entry_id, tab, error="Für diese Docker-Umgebung läuft bereits eine Aktualisierung.", form=form)
    audit.log("dockhand", "container_aktualisierung_gestartet", actor=user["username"], name=entry["name"], container=names)
    return _entry_back(entry_id, tab, msg="Aktualisierung gestartet: " + ", ".join(names)
                       + ". Dockhand zieht die Images und legt die Container neu an — das kann einige Minuten dauern.",
                       form=form)


@app.post("/entries/{entry_id}/updates/packages")
async def entry_update_packages(request: Request, entry_id: int) -> RedirectResponse:
    """Paket-Updates einer Maschine per eingebautem Ansible-Playbook einspielen."""
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry or entry["type"] != "host":
        return redirect("/list")
    form = await request.form()
    raw = str(form.get("credential_id") or "")
    credential = models.get_ansible_credential(int(raw)) if raw.isdigit() else None
    if not credential:
        return _entry_back(entry_id, "updates", error="Bitte SSH-Zugangsdaten auswählen (Ansible → Zugangsdaten).")
    if form.get("snapshot") == "on":
        # erst sichern, dann ändern: ohne fertigen Snapshot startet das Update nicht
        try:
            snap = proxmox_actions.snapshot(entry, proxmox_actions.snapshot_name("vor-update"),
                                            "Vor dem Paket-Update durch Homelab Hub")
        except proxmox_actions.ActionError as exc:
            return _entry_back(entry_id, "updates", error=f"Update nicht gestartet — der Snapshot ist gescheitert: {exc}")
        audit.log("sources", "snapshot_angelegt", actor=user["username"], maschine=entry["name"], gast=snap["label"],
                  snapshot=snap["name"], anlass="vor Paket-Update")
        if not snap["done"]:
            return _entry_back(entry_id, "updates", error=f"Update nicht gestartet — {snap['text']} Danach erneut versuchen (ohne Haken).")
    run_id = ansible.create_run(repo=None, playbook=ansible.BUILTIN_PREFIX + "system_update.yml", credential=credential,
                                hosts=[ansible.entry_host(entry)], check_mode=False, trigger="manual",
                                actor=user["username"])
    audit.log("ansible", "paket_update_gestartet", actor=user["username"], maschine=entry["name"], lauf=run_id)
    ansible.submit(run_id)
    return redirect(f"/ansible/runs/{run_id}")


# --- Zuordnung: Systeme und Docker-Umgebungen ohne Maschine im Hub ------------------

@app.get("/updates/assign")
def updates_assign(request: Request) -> HTMLResponse:
    require_user(request)
    entries = models.list_entries()
    status = update_status.status(entries)
    _load_updates_if_missing(status)
    hosts = sorted((e for e in entries if e["type"] == "host"), key=lambda e: e["name"])
    manual = []
    for h in hosts:
        if update_status.system_link(h):
            info = update_status.host_update_info(h)
            manual.append({"entry": h, "system": info["system"] if info else None})
    return render(request, "updates_assign.html", free=update_status.unassigned(entries), hosts=hosts, manual=manual,
                  updates=status, host_prefix=settings.get("host_prefix") or "", zone=settings.get("managed_zone") or "",
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


def _assign_back(msg: Optional[str] = None, error: Optional[str] = None) -> RedirectResponse:
    return redirect("/updates/assign?" + urlencode({k: v for k, v in (("msg", msg), ("error", error)) if v}))


@app.post("/updates/assign/system")
async def updates_assign_system(request: Request) -> RedirectResponse:
    """Maschine von Hand mit einem System im Update Dashboard verknüpfen (leeres System: lösen)."""
    user = require_user(request)
    form = await request.form()
    entry = models.get_entry(int(form.get("entry_id"))) if str(form.get("entry_id") or "").isdigit() else None
    if not entry or entry["type"] != "host":
        return _assign_back(error="Bitte eine Maschine auswählen.")
    opts = _entry_options_dict(entry)
    dashboard_id, system_id = str(form.get("dashboard_id") or ""), str(form.get("system_id") or "")
    if dashboard_id.isdigit() and system_id:
        opts.update(update_dashboard_id=int(dashboard_id), update_system_id=int(system_id) if system_id.isdigit() else system_id)
        message = f"{entry['name']} mit dem System verknüpft."
    else:
        opts.pop("update_dashboard_id", None)
        opts.pop("update_system_id", None)
        message = f"Verknüpfung von {entry['name']} gelöst."
    models.update_entry(entry["id"], options=opts)
    audit.log("dashboards", "system_zugeordnet" if dashboard_id else "zuordnung_geloest", actor=user["username"],
              name=entry["name"], system=system_id or None)
    return _assign_back(msg=message)


@app.post("/updates/assign/environment")
async def updates_assign_environment(request: Request) -> RedirectResponse:
    """Maschine mit einer Dockhand-Umgebung verknüpfen — dasselbe wie „Läuft Docker“ an der Maschine."""
    user = require_user(request)
    form = await request.form()
    entry = models.get_entry(int(form.get("entry_id"))) if str(form.get("entry_id") or "").isdigit() else None
    connection_id, environment_id = str(form.get("connection_id") or ""), str(form.get("environment_id") or "")
    if not entry or entry["type"] != "host" or not connection_id.isdigit() or not environment_id.isdigit():
        return _assign_back(error="Bitte eine Maschine auswählen.")
    opts = _entry_options_dict(entry)
    opts.update(docker_connection_id=int(connection_id), docker_environment_id=int(environment_id))
    models.update_entry(entry["id"], options=opts)
    audit.log("dockhand", "umgebung_zugeordnet", actor=user["username"], name=entry["name"], umgebung=environment_id)
    return _assign_back(msg=f"{entry['name']} mit der Docker-Umgebung verknüpft.")


@app.post("/sync")
def sync_now(request: Request) -> RedirectResponse:
    user = require_user(request)
    result = reconcile.run(trigger=f"manuell:{user['username']}")
    run_id = result.get("run_id")
    if run_id:
        return redirect(f"/runs/{run_id}")
    return redirect(f"/list?msg={result.get('status')}")


_ACTION_WORDS = {"create": "angelegt", "update": "geändert", "delete": "entfernt"}


def sync_entry_now(entry_id: int, actor: str) -> tuple[Optional[str], Optional[str]]:
    """„Speichern & abgleichen“: nur diesen Eintrag sofort in die Ziele schreiben (Pi-hole-DNS,
    NPM-Proxy-Host) — auch im Probelauf-Modus, der Klick ist die ausdrückliche Anweisung.
    Zurück: (Meldung, Fehler) für die Maske."""
    result = reconcile.run(trigger=f"eintrag:{actor}", dry_run=False, only_entry_id=entry_id)
    if result.get("status") == "skipped":
        return None, "Gespeichert — aber gerade läuft ein anderer Abgleich; die Ziele folgen mit dem nächsten Lauf."
    targets = {t["id"]: t["label"] for t in models.list_targets()}
    done, problems = [], []
    for a in models.list_actions(result["run_id"]):
        label = targets.get(a["target_id"], "Ziel")
        if a["status"] == "ok" and a["action"] in _ACTION_WORDS:
            done.append(f"{label}: {_ACTION_WORDS[a['action']]}")
        elif a["status"] in ("error", "warning"):
            problems.append(f"{label}: {a['detail']}")
    msg = "Gespeichert und abgeglichen — " + ("; ".join(done) if done else "die Ziele waren schon aktuell") + "."
    if problems:
        return (msg if done else None), ("Abgleich mit Problemen — " + "; ".join(problems)
                                         + f" (Lauf #{result['run_id']})")
    return msg, None


# --- Einträge ----------------------------------------------------------------

def _kuma_link_from(source) -> dict:
    """Uptime-Kuma-Verknüpfung (Verbindung + Monitor-ID) aus Formular,
    Query-Parametern oder gespeicherten Optionen — für die versteckten
    Felder im Eintragsformular, damit Speichern sie nicht verliert."""
    def _int(key):
        try:
            return int(str(source.get(key) or ""))
        except ValueError:
            return None
    connection_id, monitor_id = _int("kuma_connection_id"), _int("kuma_monitor_id")
    if connection_id and monitor_id:
        return {"kuma_connection_id": connection_id, "kuma_monitor_id": monitor_id}
    return {}


def _with_kuma_link(options: Optional[dict], form) -> Optional[dict]:
    link = _kuma_link_from(form)
    if not link:
        return options
    return {**(options or {}), **link}


def _source_link_from(source) -> dict:
    """Verknüpfung eines Host-Eintrags mit seiner Quelle (Quelle + stabile
    Kennung wie VM-ID oder MAC) aus Formular, Query oder gespeicherten
    Optionen. So bleibt ein Eintrag auch nach einer Umbenennung als
    „bereits übernommen“ erkennbar."""
    try:
        source_id = int(str(source.get("source_id") or ""))
    except ValueError:
        return {}
    ref = str(source.get("source_ref") or "").strip()
    return {"source_id": source_id, "source_ref": ref} if source_id and ref else {}


def _with_source_link(options: Optional[dict], form, entry_type: str) -> Optional[dict]:
    link = _source_link_from(form) if entry_type == "host" else {}
    return {**(options or {}), **link} if link else options


def _service_fields(form, external: bool) -> dict:
    """Port/Schema eines Dienstes. Extern ist der Port optional (leer =
    Standard des Schemas), intern Pflicht für den Proxy Host."""
    scheme = str(form.get("scheme") or settings.get("default_scheme"))
    port_raw = str(form.get("target_port") or "").strip()
    if external:
        port = int(port_raw) if port_raw.isdigit() else None
    else:
        port = int(port_raw or settings.get_int("default_port"))
    return {"scheme": scheme, "target_port": port}


def _parse_options(form) -> dict:
    return {
        "websockets": form.get("websockets") == "on",
        "block_exploits": form.get("block_exploits") == "on",
        "http2": form.get("http2") == "on",
        "hsts": form.get("hsts") == "on",
        "force_ssl": form.get("force_ssl") == "on",
        "advanced_config": str(form.get("advanced_config", "") or ""),
        "certificate_domain": str(form.get("certificate_domain", "")).strip() or None,
        **update_status.link_options(form.get("dockhand_connection_id"), form.get("dockhand_container_id"),
                                     form.get("dockhand_container_name"), form.get("dockhand_environment_id")),
    }


def _parse_host_options(form) -> Optional[dict]:
    options: dict = {}

    if form.get("docker_enabled") == "on":
        key = str(form.get("docker_environment", "")).strip()
        if key and ":" in key:
            connection_id, environment_id = key.split(":", 1)
            try:
                options["docker_connection_id"] = int(connection_id)
                options["docker_environment_id"] = int(environment_id)
            except ValueError:
                pass

    proxmox_key = str(form.get("proxmox_node", "")).strip()
    if proxmox_key and ":" in proxmox_key:
        source_id, node = proxmox_key.split(":", 1)
        try:
            options["proxmox_source_id"] = int(source_id)
            options["proxmox_node"] = node
        except ValueError:
            pass

    wol_mac = devices.clean_mac(form.get("wol_mac"))
    if wol_mac:
        options["wol_mac"] = wol_mac   # MAC-Adresse für Wake-on-LAN, von Hand eingetragen

    return options or None


def _wol_error(form, entry_type: str) -> Optional[str]:
    text = str(form.get("wol_mac") or "").strip()
    if entry_type == "host" and text and not devices.clean_mac(text):
        return "Die MAC-Adresse ist nicht lesbar — erwartet wird die Form aa:bb:cc:dd:ee:ff."
    return None


def _validate_name(name: str, entry_id: Optional[int] = None, external: bool = False) -> Optional[str]:
    if not name:
        return "Name darf nicht leer sein."
    if external:
        # Externe Einträge dürfen beliebige Domains tragen — nur Syntax prüfen.
        if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*", name):
            return "Name muss ein gültiger Hostname sein (Buchstaben, Ziffern, Bindestriche, Punkte)."
    zone = settings.get("managed_zone")
    if not external and zone and not (name == zone or name.endswith("." + zone)):
        return f"Name muss innerhalb der verwalteten Zone '{zone}' liegen."
    existing = models.get_entry_by_name(name)
    if existing and existing["id"] != entry_id:
        return "Dieser Name ist bereits vergeben."
    return None


def _normalize_short_name(short_name: str) -> str:
    """Leerzeichen (Proxmox-Gäste, vor allem UniFi-Clients heißen oft
    „Wohnzimmer TV“ o.ä.) werden durch Bindestriche ersetzt, weil sie in
    einem Domainnamen ungültig sind. Idempotent — mehrfaches Anwenden
    ändert nichts mehr.
    """
    return re.sub(r"\s+", "-", short_name.strip().lower())


_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def _suggest_short_name(label: str) -> str:
    """Namensvorschlag aus einer frei vergebenen Anzeige-Bezeichnung (z.B.
    „Proxmox Kathi (Update über Weboberfläche)“ im Update-Dashboard):
    Klammerzusätze entfallen, Umlaute werden umschrieben, alles außer
    a-z, 0-9, Punkt und Bindestrich fällt weg. Nur ein Vorschlag — im
    Formular vor dem Speichern änderbar.
    """
    name = re.sub(r"\([^)]*\)", " ", label).lower().translate(_UMLAUTS)
    name = _normalize_short_name(name)
    name = re.sub(r"[^a-z0-9.-]", "", name)
    return re.sub(r"-{2,}", "-", name).strip("-.")


def _is_ip_address(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _compose_full_name(entry_type: str, short_name: str) -> str:
    """Baut aus dem kurzen, vom Benutzer eingegebenen (oder aus Proxmox/
    UniFi übernommenen) Namen den vollqualifizierten Namen: bei `host`
    das Präfix aus den Einstellungen davor, die verwaltete Zone dahinter
    — beides nur, wenn gesetzt.
    """
    short = _normalize_short_name(short_name)
    zone = settings.get("managed_zone").strip(".")
    prefix = (settings.get("host_prefix") or "") if entry_type == "host" else ""
    base = f"{prefix}{short}"
    return f"{base}.{zone}" if zone else base


def _decompose_name(entry_type: str, full_name: str) -> tuple[str, bool]:
    """Kehrt `_compose_full_name` bestmöglich um, für die Anzeige beim
    Bearbeiten: liefert den kurzen Namen plus ob Präfix/Zone laut den
    *aktuellen* Einstellungen tatsächlich passen. Passen sie nicht mehr
    (z.B. weil die Zone seither geändert wurde), wird stattdessen der
    volle Name unverändert angezeigt und bearbeitet — kein Rateversuch.
    """
    zone = settings.get("managed_zone").strip(".")
    prefix = (settings.get("host_prefix") or "") if entry_type == "host" else ""
    name = full_name
    if zone:
        suffix = "." + zone
        if name.endswith(suffix):
            name = name[: -len(suffix)]
        else:
            return full_name, False
    if prefix:
        if name.startswith(prefix):
            name = name[len(prefix):]
        else:
            return full_name, False
    return name, True


def _relevant_targets_for_type(entry_type: str, all_targets: list[dict]) -> list[dict]:
    if entry_type == "service":
        return [t for t in all_targets if t["kind"] in ("npm", "pihole")]
    return [t for t in all_targets if t["kind"] == "pihole"]


def _npm_certificate_choices() -> list[dict]:
    """Zertifikate über alle aktiven NPM-Ziele hinweg, dedupliziert über
    ihre Domainnamen (die pro Instanz unterschiedliche interne ID ist
    dafür ungeeignet). Nicht erreichbare Ziele werden übersprungen, nicht
    als Fehler behandelt — die Auswahl ist ein Komfortfeature, kein
    Pflichtschritt.
    """
    choices: dict[str, dict] = {}
    for target in models.list_targets(kind="npm", enabled_only=True):
        adapter = build_adapter(target)
        try:
            for cert in adapter.list_certificates():
                domain_names = cert.get("domain_names", [])
                if not domain_names:
                    continue
                key = npm_certificate_key(domain_names)
                entry = choices.setdefault(key, {"key": key, "label": ", ".join(domain_names), "targets": set()})
                entry["targets"].add(target["label"])
        except AdapterError:
            continue
        finally:
            adapter.close()
    result = sorted(choices.values(), key=lambda c: c["label"])
    for c in result:
        c["targets"] = sorted(c["targets"])
    return result


def _dockhand_environment_choices() -> list[dict]:
    """Environments über alle aktiven Dockhand-Verbindungen hinweg, für die
    Auswahl „Läuft Docker“ am Host-Eintrag. Nicht erreichbare Verbindungen
    werden übersprungen, nicht als Fehler behandelt.
    """
    choices: list[dict] = []
    for connection in models.list_dockhand_connections(enabled_only=True):
        client = build_dockhand_client(connection)
        try:
            for env in client.list_environments():
                choices.append({
                    "key": f"{connection['id']}:{env['id']}",
                    "label": f"{connection['label']} · {env['name']}",
                })
        except DockhandError:
            continue
        finally:
            client.close()
    return choices


def _proxmox_node_choices() -> list[dict]:
    """Nodes über alle aktiven Proxmox-Quellen hinweg, für die Auswahl
    „Läuft auf Proxmox“ am Host-Eintrag. Nicht erreichbare Quellen werden
    übersprungen, nicht als Fehler behandelt.
    """
    choices: list[dict] = []
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        adapter = build_source_adapter(source)
        try:
            for node in adapter.list_nodes():
                choices.append({
                    "key": f"{source['id']}:{node}",
                    "label": f"{source['label']} · {node}",
                })
        except SourceError:
            continue
        finally:
            adapter.close()
    return choices


@app.get("/entries/new")
def entry_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    entry_type = request.query_params.get("type", "service")
    external = request.query_params.get("external") == "1"
    all_targets = models.list_targets()
    relevant = [] if external else _relevant_targets_for_type(entry_type, all_targets)
    prefill_name = request.query_params.get("name", "")
    prefill_address = request.query_params.get("address", "")
    prefill_port = request.query_params.get("port", "")
    prefill_note = request.query_params.get("note", "")
    prefill_dockhand_connection_id = request.query_params.get("dockhand_connection_id", "")
    prefill_dockhand_container_id = request.query_params.get("dockhand_container_id", "")
    prefill_dockhand_container_name = request.query_params.get("dockhand_container_name", "")
    prefill_dockhand_environment_id = request.query_params.get("dockhand_environment_id", "")
    prefill_proxmox_key = request.query_params.get("proxmox_key", "")
    prefill_github = github.parse_repo(request.query_params.get("github")) or ""
    raw_host = request.query_params.get("from_host", "")
    from_host = models.get_entry(int(raw_host)) if raw_host.isdigit() else None
    from_host = from_host if from_host and from_host["type"] == "host" else None
    if from_host and not prefill_address:
        prefill_address = from_host["target_address"] or from_host["name"]
    certificate_choices = _npm_certificate_choices() if entry_type == "service" and not external else []
    dockhand_environment_choices = _dockhand_environment_choices() if entry_type == "host" else []
    proxmox_node_choices = _proxmox_node_choices() if entry_type == "host" else []
    return render(
        request, "entry_form.html", entry=None, entry_type=entry_type, external=external,
        relevant_targets=relevant, excluded_ids=set(),
        default_scheme=request.query_params.get("scheme") or ("https" if external else settings.get("default_scheme")),
        default_port=settings.get("default_port"),
        host_prefix=settings.get("host_prefix") if entry_type == "host" and not external else "",
        zone="" if external else settings.get("managed_zone"),
        name_mode="full" if external else "short", error=None,
        prefill_name=prefill_name, prefill_address=prefill_address, prefill_note=prefill_note,
        prefill_port=prefill_port,
        prefill_dockhand_connection_id=prefill_dockhand_connection_id,
        prefill_dockhand_container_id=prefill_dockhand_container_id,
        prefill_dockhand_container_name=prefill_dockhand_container_name,
        prefill_dockhand_environment_id=prefill_dockhand_environment_id,
        prefill_github=prefill_github,
        certificate_choices=certificate_choices,
        dockhand_environment_choices=dockhand_environment_choices,
        docker_key=request.query_params.get("docker_key", "") if entry_type == "host" else "",
        proxmox_node_choices=proxmox_node_choices, proxmox_key=prefill_proxmox_key,
        kuma_link=_kuma_link_from(request.query_params),
        source_link=_source_link_from(request.query_params),
        from_host=from_host,
        host_docker=_tab_dienste(from_host) if from_host and entry_type == "service" else None,
        selected_container=prefill_dockhand_container_id,
        planned_choices=[] if external else _planned_choices(entry_type),
    )


def _planned_choices(entry_type: str) -> list[dict]:
    """Offene Einzel-Vormerkungen für das Eintragsformular — passende Art zuerst."""
    try:
        plans = [p for p in ipam.planned_state() if p["state"] in ("open", "overdue") and not p["address_end"]]
    except Exception:  # noqa: BLE001 - das Formular darf daran nicht scheitern
        return []
    return sorted(plans, key=lambda p: (p["entry_type"] != entry_type, p["address"]))[:12]


@app.post("/entries/new")
async def entry_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    entry_type = str(form.get("type", "service"))
    external = form.get("external") == "1"
    short_name = str(form.get("name", "")).strip().lower()
    name = short_name if external else _compose_full_name(entry_type, short_name)
    all_targets = models.list_targets()
    relevant = [] if external else _relevant_targets_for_type(entry_type, all_targets)

    error = _validate_name(name, external=external)
    if not error and entry_type == "host" and not str(form.get("target_address", "")).strip() and not external:
        error = "Bitte eine IP-Adresse angeben."
    error = error or _wol_error(form, entry_type)
    github_text = str(form.get("github_repo") or "").strip() if entry_type == "service" else ""
    github_repo = github.parse_repo(github_text)
    if not error and github_text and not github_repo:
        error = "Das GitHub-Repository ist nicht lesbar — erwartet wird die Adresse der Projektseite (https://github.com/besitzer/name) oder kurz besitzer/name."
    if error:
        return render(request, "entry_form.html", entry=None, entry_type=entry_type, external=external,
                      relevant_targets=relevant, excluded_ids=set(),
                      default_scheme=settings.get("default_scheme"),
                      default_port=settings.get("default_port"),
                      host_prefix=settings.get("host_prefix") if entry_type == "host" and not external else "",
                      zone="" if external else settings.get("managed_zone"),
                      name_mode="full" if external else "short", error=error,
                      prefill_name=short_name, prefill_address=str(form.get("target_address", "")), prefill_note="",
                      prefill_port=str(form.get("target_port", "")),
                      prefill_dockhand_connection_id=str(form.get("dockhand_connection_id", "")),
                      prefill_dockhand_container_id=str(form.get("dockhand_container_id", "")),
                      prefill_dockhand_container_name=str(form.get("dockhand_container_name", "")),
                      prefill_dockhand_environment_id=str(form.get("dockhand_environment_id", "")),
                      prefill_github=github_text,
                      certificate_choices=_npm_certificate_choices() if entry_type == "service" else [],
                      dockhand_environment_choices=_dockhand_environment_choices() if entry_type == "host" else [],
                      docker_key=str(form.get("docker_environment", "")),
                      proxmox_node_choices=_proxmox_node_choices() if entry_type == "host" else [],
                      proxmox_key=str(form.get("proxmox_node", "")),
                      kuma_link=_kuma_link_from(form),
                      source_link=_source_link_from(form),
                      planned_choices=[] if external else _planned_choices(entry_type))

    fields = dict(
        type=entry_type,
        name=name,
        enabled=1 if form.get("enabled") == "on" else 0,
        explicit_dns=0 if external else (1 if form.get("explicit_dns") == "on" else 0),
        target_address=str(form.get("target_address", "")).strip() or (name if external and entry_type == "host" else ""),
        note=str(form.get("note", "")).strip() or None,
        external=1 if external else 0,
    )
    if entry_type == "service":
        fields.update(_service_fields(form, external))
        fields["options"] = {} if external else _parse_options(form)
    else:
        fields["target_port"] = None
        fields["scheme"] = None
        fields["options"] = _parse_host_options(form)
    fields["options"] = _with_kuma_link(fields["options"], form)
    fields["options"] = _with_source_link(fields["options"], form, entry_type)
    if github_repo:
        fields["options"] = {**(fields["options"] or {}), **github.link_options(github_repo)}

    entry_id = models.create_entry(**fields)
    update_status.sync_links()
    if entry_type == "host" and devices.settle():   # ein neues Gerät wurde als Maschine aufgenommen
        attention.reset()
    if github_repo:
        scheduler.refresh_github_soon()   # die neueste Version gleich lesen — sie gilt dann als installiert

    excluded_ids = {t["id"] for t in relevant if form.get(f"target_{t['id']}") is None}
    models.set_exclusions(entry_id, excluded_ids)

    audit.log("entries", "eintrag_angelegt", actor=user["username"], name=name, type=entry_type)
    for plan in ipam.redeem(fields["target_address"]):   # die vorgemerkte Adresse ist jetzt vergeben
        audit.log("ipam", "vormerkung_eingeloest", actor=user["username"], label=plan["label"],
                  address=plan["address"], eintrag=name)
    if not external and existence.check_entry(models.get_entry(entry_id))["findings"]:
        # Gibt es den Namen schon auf einem Ziel, sofort zur Entscheidung —
        # sonst legt der nächste Lauf ein Duplikat an oder scheitert daran.
        # Auch mit „Speichern & abgleichen“: erst entscheiden, dann schreiben.
        return redirect(f"/entries/{entry_id}/check?new=1")
    if form.get("sync") == "1" and not external:
        msg, error = sync_entry_now(entry_id, user["username"])
        return _entry_back(entry_id, "", msg=msg, error=error)
    return redirect(f"/entries/{entry_id}?msg=angelegt")


def _entry_options_dict(entry: Optional[dict]) -> dict:
    if not entry or not entry.get("options"):
        return {}
    raw = entry["options"]
    if isinstance(raw, dict):
        return raw
    return json.loads(raw)


@app.get("/entries/{entry_id}")
def entry_edit_form(request: Request, entry_id: int) -> HTMLResponse:
    require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect("/")
    external = bool(entry.get("external"))
    all_targets = models.list_targets()
    relevant = [] if external else _relevant_targets_for_type(entry["type"], all_targets)
    excluded_ids = {e["target_id"] for e in models.list_exclusions_for_entry(entry_id)}
    certificate_choices = _npm_certificate_choices() if entry["type"] == "service" and not external else []
    dockhand_environment_choices = _dockhand_environment_choices() if entry["type"] == "host" else []
    proxmox_node_choices = _proxmox_node_choices() if entry["type"] == "host" else []
    opts = _entry_options_dict(entry)
    docker_key = ""
    if entry["type"] == "host" and opts.get("docker_connection_id"):
        docker_key = f"{opts['docker_connection_id']}:{opts.get('docker_environment_id')}"
    proxmox_key = ""
    if entry["type"] == "host" and opts.get("proxmox_source_id"):
        proxmox_key = f"{opts['proxmox_source_id']}:{opts.get('proxmox_node')}"
    display_name, uses_pattern = ((entry["name"], False) if external
                                  else _decompose_name(entry["type"], entry["name"]))
    return render(
        request, "entry_form.html", entry=entry, entry_type=entry["type"], external=external,
        ansible_runs=_host_ansible_runs(entry),
        relevant_targets=relevant, excluded_ids=excluded_ids,
        default_scheme=settings.get("default_scheme"), default_port=settings.get("default_port"),
        host_prefix=settings.get("host_prefix") if entry["type"] == "host" else "",
        zone=settings.get("managed_zone") if uses_pattern else "",
        name_mode="short" if uses_pattern else "full",
        prefill_name=display_name, prefill_address="", prefill_note="", prefill_port="",
        prefill_dockhand_connection_id=str(opts.get("dockhand_connection_id") or ""),
        prefill_dockhand_container_id=opts.get("dockhand_container_id") or "",
        prefill_dockhand_container_name=opts.get("dockhand_container_name") or "",
        prefill_dockhand_environment_id="" if opts.get("dockhand_environment_id") is None else str(opts["dockhand_environment_id"]),
        certificate_choices=certificate_choices,
        dockhand_environment_choices=dockhand_environment_choices, docker_key=docker_key,
        proxmox_node_choices=proxmox_node_choices, proxmox_key=proxmox_key,
        kuma_link=_kuma_link_from(opts),
        source_link=_source_link_from(opts),
        history=_entry_history(entry),
        entry_actions=models.list_actions_for_entry(entry_id, limit=15),
        open_url=_entry_url(entry), wake=wol.mac_for(entry),
        msg=request.query_params.get("msg"), error=request.query_params.get("error"),
    )


@app.post("/entries/{entry_id}")
async def entry_edit_submit(request: Request, entry_id: int) -> HTMLResponse:
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect("/")
    form = await request.form()
    external = bool(entry.get("external"))
    raw_name = str(form.get("name", "")).strip().lower()
    name_mode = "full" if external else str(form.get("name_mode", "full"))
    name = _compose_full_name(entry["type"], raw_name) if name_mode == "short" else raw_name
    all_targets = models.list_targets()
    relevant = [] if external else _relevant_targets_for_type(entry["type"], all_targets)

    error = _validate_name(name, entry_id=entry_id, external=external) or _wol_error(form, entry["type"])
    if error:
        excluded_ids = {e["target_id"] for e in models.list_exclusions_for_entry(entry_id)}
        return render(request, "entry_form.html", entry=entry, entry_type=entry["type"], external=external,
                      ansible_runs=_host_ansible_runs(entry),
                      relevant_targets=relevant, excluded_ids=excluded_ids,
                      default_scheme=settings.get("default_scheme"),
                      default_port=settings.get("default_port"),
                      host_prefix=settings.get("host_prefix") if entry["type"] == "host" else "",
                      zone=settings.get("managed_zone") if name_mode == "short" else "",
                      name_mode=name_mode, error=error,
                      prefill_name=raw_name, prefill_address="", prefill_note="", prefill_port="",
                      prefill_dockhand_connection_id=str(form.get("dockhand_connection_id", "")),
                      prefill_dockhand_container_id=str(form.get("dockhand_container_id", "")),
                      prefill_dockhand_container_name=str(form.get("dockhand_container_name", "")),
                      prefill_dockhand_environment_id=str(form.get("dockhand_environment_id", "")),
                      certificate_choices=_npm_certificate_choices() if entry["type"] == "service" else [],
                      dockhand_environment_choices=_dockhand_environment_choices() if entry["type"] == "host" else [],
                      docker_key=str(form.get("docker_environment", "")),
                      proxmox_node_choices=_proxmox_node_choices() if entry["type"] == "host" else [],
                      proxmox_key=str(form.get("proxmox_node", "")),
                      kuma_link=_kuma_link_from(form),
                      source_link=_source_link_from(form))

    old = dict(entry)
    fields = dict(
        name=name,
        enabled=1 if form.get("enabled") == "on" else 0,
        explicit_dns=0 if external else (1 if form.get("explicit_dns") == "on" else 0),
        target_address=str(form.get("target_address", "")).strip() or (name if external and entry["type"] == "host" else ""),
        note=str(form.get("note", "")).strip() or None,
    )
    if entry["type"] == "service":
        fields.update(_service_fields(form, external))
        fields["options"] = {} if external else _parse_options(form)
        fields["options"] = update_status.keep_link(_entry_options_dict(entry), fields["options"])
        fields["options"] = github.carry(_entry_options_dict(entry), fields["options"])
    else:
        fields["options"] = _parse_host_options(form)
        old_opts = _entry_options_dict(entry)
        if old_opts.get("update_dashboard_id"):   # Hand-Zuordnung zum Update Dashboard (Seite „Zuordnung“) bleibt
            fields["options"] = {**(fields["options"] or {}), "update_dashboard_id": old_opts["update_dashboard_id"],
                                 "update_system_id": old_opts.get("update_system_id")}
    fields["options"] = _with_kuma_link(fields["options"], form)
    fields["options"] = _with_source_link(fields["options"], form, entry["type"])

    models.update_entry(entry_id, **fields)
    update_status.sync_links()
    excluded_ids = {t["id"] for t in relevant if form.get(f"target_{t['id']}") is None}
    models.set_exclusions(entry_id, excluded_ids)

    audit.log("entries", "eintrag_geaendert", actor=user["username"], name=name,
              alt={"enabled": old["enabled"], "target_address": old["target_address"]},
              neu={"enabled": fields["enabled"], "target_address": fields["target_address"]})
    if form.get("sync") == "1" and not external:
        msg, error = sync_entry_now(entry_id, user["username"])
        return _entry_back(entry_id, _entry_tab_from(form), msg=msg, error=error)
    return _entry_back(entry_id, _entry_tab_from(form), msg="gespeichert")


@app.get("/entries/{entry_id}/check")
def entry_check(request: Request, entry_id: int) -> HTMLResponse:
    """Prüft (nur lesend), ob der Eintrag schon auf NPM/Pi-hole existiert."""
    require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect("/")
    result = existence.check_entry(entry)
    return render(request, "entry_check.html", entry=entry, result=result,
                  is_new=request.query_params.get("new") == "1",
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.post("/entries/{entry_id}/check/link")
async def entry_check_link(request: Request, entry_id: int) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    try:
        target_id = int(form.get("target_id"))
    except (TypeError, ValueError):
        return redirect(f"/entries/{entry_id}/check?error=Ungültige Angabe")
    remote_id = str(form.get("remote_id", ""))
    pull = form.get("mode") == "pull"
    tab = _entry_tab_from(form)

    def back(msg=None, error=None):
        if tab:
            return _entry_back(entry_id, tab, msg=msg, error=error)
        return redirect(f"/entries/{entry_id}/check?" + urlencode({"msg": msg} if msg else {"error": error}))

    try:
        ok = existence.link(entry_id, target_id, remote_id, pull=pull, actor=user["username"])
    except AdapterError as exc:
        return back(error=str(exc))
    if not ok:
        return back(error="Verknüpfen nicht möglich (Objekt nicht mehr vorhanden oder von einem anderen Eintrag verwaltet)")
    return back(msg="Werte aus dem Ziel übernommen und verknüpft" if pull else "Verknüpft — der nächste Lauf gleicht das Ziel an die Werte des Eintrags an")


@app.post("/entries/{entry_id}/delete")
def entry_delete(request: Request, entry_id: int) -> RedirectResponse:
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if entry:
        reconcile.remove_entry_everywhere(entry_id)
        models.delete_entry(entry_id)
        audit.log("entries", "eintrag_geloescht", actor=user["username"], name=entry["name"])
    return redirect("/list?msg=geloescht")


# --- Eintrag: Reiter der Bearbeiten-Maske --------------------------------------
# Die Maske bündelt den Eintrag selbst (Formular-Reiter, ein gemeinsames
# Speichern) und seine Verknüpfungen in allen Integrationen. Die Reiter der
# Integrationen fragen externe Systeme ab und werden deshalb erst beim
# Öffnen nachgeladen (`/entries/{id}/tab/{name}`); ihre Aktionen führen über
# das Feld `entry_tab` zurück auf denselben Reiter.

ENTRY_TAB_RE = re.compile(r"[a-z]{1,20}")


def entry_tabs(entry_type: str, external: bool, entry: Optional[dict]) -> list[dict]:
    """Reiter der Bearbeiten-Maske je nach Art des Eintrags. `kind`:
    `form` = Teil des Formulars, `lazy` = wird beim Öffnen geladen,
    `static` = steht direkt in der Seite. `link` = Verknüpfungsstand für den
    Farbpunkt (siehe `entry_links_quick`)."""
    service, has_entry = entry_type == "service", entry is not None
    tabs = [{"id": "allgemein", "label": "Allgemein", "icon": "pencil", "kind": "form"}]
    if service and not external:
        tabs.append({"id": "proxy", "label": "Proxy (NPM)", "icon": "globe", "kind": "form"})
    if not external:
        tabs.append({"id": "dns", "label": "DNS (Pi-hole)", "icon": "network", "kind": "form"})
    if not service:
        tabs.append({"id": "docker", "label": "Docker & Proxmox", "icon": "container", "kind": "form"})
    if not has_entry:
        return tabs
    links = entry_links_quick(entry)
    if not external:
        tabs.append({"id": "sync", "label": "Sync", "icon": "refresh-cw", "kind": "lazy"})
    tabs.append({"id": "kuma", "label": "Uptime Kuma", "icon": "heart-pulse", "kind": "lazy"})
    tabs.append({"id": "dashy", "label": "Dashy", "icon": "layout-grid", "kind": "lazy"})
    if not service:
        tabs.append({"id": "dienste", "label": "Dienste", "icon": "globe", "kind": "lazy"})
    tabs.append({"id": "hardware", "label": "Hardware & Netz", "icon": "server", "kind": "lazy"})
    if service and not external:
        tabs.append({"id": "dockhand", "label": "Dockhand", "icon": "container", "kind": "lazy"})
    if service:
        tabs.append({"id": "github", "label": "GitHub", "icon": "git-branch", "kind": "lazy"})
    if not service:
        tabs.append({"id": "termix", "label": "Termix", "icon": "square-terminal", "kind": "lazy"})
        tabs.append({"id": "updates", "label": "Updates", "icon": "package-check", "kind": "lazy"})
        tabs.append({"id": "backup", "label": "Backup", "icon": "archive", "kind": "lazy"})
        if not external:
            tabs.append({"id": "proxmox", "label": "Proxmox", "icon": "server", "kind": "lazy"})
        tabs.append({"id": "ansible", "label": "Ansible", "icon": "play", "kind": "static"})
    tabs.append({"id": "abhaengig", "label": "Abhängigkeiten", "icon": "waypoints", "kind": "lazy"})
    tabs.append({"id": "verlauf", "label": "Verlauf", "icon": "history", "kind": "static"})
    for tab in tabs:
        tab["link"] = links.get(tab["id"])
    return tabs


templates.env.globals["entry_tabs"] = entry_tabs


def _entry_tab_from(form) -> str:
    tab = str(form.get("entry_tab") or "")
    return tab if ENTRY_TAB_RE.fullmatch(tab) else ""


def _entry_back(entry_id: int, tab: str, msg: Optional[str] = None, error: Optional[str] = None,
                form=None) -> RedirectResponse:
    """Zurück zur Bearbeiten-Maske, auf den Reiter `tab` — oder, mit `next=attention`
    im Formular (Kachel im Handlungsbedarf), zurück zum Handlungsbedarf."""
    query = urlencode({k: v for k, v in (("msg", msg), ("error", error)) if v})
    if form is not None and form.get("next") == "attention":
        attention.reset()
        return redirect("/attention" + (f"?{query}" if query else ""))
    return redirect(f"/entries/{entry_id}" + (f"?{query}" if query else "") + (f"#{tab}" if tab else ""))


def _entry_history(entry: dict) -> list[dict]:
    """Audit-Ereignisse zum Eintrag (über seinen Namen), lesbar aufbereitet."""
    rows = []
    for row in models.list_audit_mentioning(entry["name"], limit=40):
        try:
            detail = json.loads(row["detail"] or "{}")
        except ValueError:
            detail = {}
        rows.append({**row, "detail": detail})
    return rows


def _target_sync_rows(entry: dict) -> list[dict]:
    """Stand je zuständigem Ziel aus der eigenen Datenbank (ohne Abfrage der
    Ziele): ausgeschlossen, verknüpftes Objekt, letzte Aktion."""
    actions = models.list_actions_for_entry(entry["id"], limit=200)
    excluded = {e["target_id"] for e in models.list_exclusions_for_entry(entry["id"])}
    rows = []
    for target in _relevant_targets_for_type(entry["type"], models.list_targets()):
        applies = target["kind"] == "npm" or entry["type"] == "host" or bool(entry.get("explicit_dns"))
        rows.append({
            "target": target,
            "excluded": target["id"] in excluded,
            "applies": applies,
            "mapping": models.get_mapping(entry["id"], target["id"]),
            "last_action": next((a for a in actions if a["target_id"] == target["id"]), None),
        })
    return rows


def _kuma_monitors(connection: dict) -> tuple[dict[int, dict], Optional[str], bool]:
    """Monitore einer Verbindung: per Anmeldung, sonst aus /metrics (nur
    aktive). Liefert (Monitore, Fehler, Anlegen möglich)."""
    client = build_uptimekuma_client(connection)
    try:
        with client.session() as session:
            return session.monitors, None, True
    except UptimeKumaError as exc:
        login_error = str(exc)
    finally:
        client.close()
    status_map, errors = uptimekuma.statuses([connection])
    metrics = {mid: info for (cid, mid), info in status_map.items() if cid == connection["id"]}
    if metrics or not errors:
        return uptimekuma.monitors_from_metrics(metrics), None, False
    return {}, login_error, False


def _tab_sync(entry: dict) -> dict:
    return {"sync_rows": _target_sync_rows(entry), "result": existence.check_entry(entry)}


def _tab_kuma(entry: dict) -> dict:
    opts = _entry_options_dict(entry)
    linked_cid = opts.get("kuma_connection_id")
    connections = []
    links = _kuma_links()
    for connection in models.list_uptimekuma_connections(enabled_only=True):
        row = {"connection": connection, "linked": linked_cid and int(linked_cid) == connection["id"]}
        if row["linked"]:
            row["status"] = _entry_kuma_status(entry)
        elif not linked_cid:
            monitors, error, can_create = _kuma_monitors(connection)
            free = [m for mid, m in sorted(monitors.items(), key=lambda kv: (kv[1].get("name") or "").lower())
                    if m.get("type") != "group" and (connection["id"], int(mid)) not in links]
            row.update(error=error, monitors=free,
                       can_create=can_create and bool(connection["username"] and connection["secret"]),
                       suggestion=next((m for m in free if uptimekuma.match_entry(m, [entry])), None))
        connections.append(row)
    return {"connections": connections, "linked_elsewhere": linked_cid and not any(c["linked"] for c in connections),
            "kuma_link": _kuma_link_from(opts)}


def _tab_dashy(entry: dict) -> dict:
    connections = []
    for connection in models.list_dashy_connections(enabled_only=True):
        client = build_dashy_client(connection)
        row: dict = {"connection": connection, "places": [], "targets": [], "error": None}
        try:
            board = client.read_dashboard()
            for page in board["pages"]:
                for s_index, section in enumerate(page["sections"]):
                    for i_index, item in enumerate(section.get("items") or []):
                        url = str(item.get("url") or "")
                        match = dashy.match_item(url, [entry])
                        if match:
                            row["places"].append({"page": page, "section": section, "section_index": s_index,
                                                  "item_index": i_index, "item": item, "url": url})
            row["targets"] = _dashy_targets(board)
        except DashyError as exc:
            row["error"] = str(exc)
        finally:
            client.close()
        connections.append(row)
    return {"connections": connections, "entry_url": _entry_url(entry) or f"https://{entry['name']}"}


def _tab_dockhand(entry: dict, _heal: bool = True) -> dict:
    link = update_status.service_link(entry)
    owners = _dockhand_owners(skip=entry["id"])
    connections, current = [], None
    for connection in models.list_dockhand_connections(enabled_only=True):
        client = build_dockhand_client(connection)
        row: dict = {"connection": connection, "environments": [], "error": None}
        try:
            for env in client.list_environments():
                # eine nicht erreichbare Umgebung (ausgeschalteter Docker-Host) darf die anderen nicht mitreißen
                try:
                    containers = [{**c, "name": update_status.container_name(c),
                                   "owner": owners(connection["id"], env["id"], c)} for c in client.list_containers(env["id"])]
                except DockhandError as exc:
                    row["error"] = row["error"] or str(exc)
                    continue
                row["environments"].append({"env": env, "containers": containers})
        except DockhandError as exc:
            row["error"] = str(exc)
        finally:
            client.close()
        if link and link["connection"] == connection["id"]:
            found = update_status.pick(link, [(e["env"]["id"], e["containers"]) for e in row["environments"]])
            if found:
                env = next(e["env"] for e in row["environments"] if e["env"]["id"] == found[0])
                current = {"connection": connection, "environment": env, "container": found[1]}
        connections.append(row)
    if link and current:
        # ID nachführen bzw. bei einer alten Verknüpfung jetzt Namen und Umgebung merken
        update_status.remember(entry, current["environment"]["id"], current["container"])
    elif link and not link["name"] and _heal and not any(c["error"] for c in connections):
        # alte Verknüpfung ohne Namen, deren ID es nicht mehr gibt: der Abgleich versucht, den Container wiederzufinden
        update_status.refresh()
        fresh = models.get_entry(entry["id"])
        if fresh and _entry_options_dict(fresh).get("dockhand_container_id") != link["id"]:
            return _tab_dockhand(fresh, _heal=False)
    return {"connections": connections, "current": current, "linked": link,
            "has_update": update_status.service_has_update(entry)}


def _tab_termix(entry: dict) -> dict:
    connections = []
    for connection in models.list_termix_connections(enabled_only=True):
        client = build_termix_client(connection)
        row: dict = {"connection": connection, "host": None, "status": "missing", "error": None}
        try:
            hosts = client.list_hosts()
            by_domain = next((h for h in hosts if h.get("ip") == entry["name"]), None)
            by_ip = next((h for h in hosts if h.get("ip") == entry["target_address"]), None)
            if by_domain:
                row.update(host=by_domain, status="domain")
            elif by_ip:
                row.update(host=by_ip, status="ip")
        except TermixError as exc:
            row["error"] = str(exc)
        finally:
            client.close()
        connections.append(row)
    return {"connections": connections}


def _tab_updates(entry: dict) -> dict:
    connections = []
    for dashboard in models.list_dashboards(enabled_only=True):
        conn = build_dashboard(dashboard)
        row: dict = {"connection": dashboard, "system": None, "status": "missing", "error": None}
        try:
            systems = conn.list_systems()
            by_domain = next((s for s in systems if str(s.get("hostname")).lower() == entry["name"].lower()), None)
            by_ip = next((s for s in systems if str(s.get("hostname")).lower() == str(entry["target_address"]).lower()), None)
            if by_domain:
                row.update(system=by_domain, status="domain")
            elif by_ip:
                row.update(system=by_ip, status="ip")
        except DashboardError as exc:
            row["error"] = str(exc)
        finally:
            conn.close()
        connections.append(row)
    docker = update_status.host_container_updates(entry)
    pkg = update_status.host_update_info(entry)
    credential = settings.get("setup_credential_id")
    cached = (models.get_hardware_cache(entry["id"]) or {}).get("data") or {}
    return {"connections": connections, "docker": docker, "update_age": update_status.age_label(), "pkg": pkg,
            "snapshot_possible": proxmox_actions.available() and cached.get("kind") in ("lxc", "qemu"),
            "docker_job": update_status.container_job(docker["connection_id"], docker["environment_id"]) if docker else None,
            "credentials": models.list_ansible_credentials(),
            "default_credential": int(credential) if credential.isdigit() else None,
            "pihole_rows": _safe_pihole_rows(entry), "pihole_job": pihole_update.active_job()}


def _safe_pihole_rows(entry: dict) -> list[dict]:
    """Pi-holes auf dieser Maschine (gemerkter Stand) — ein Fehler darf den Reiter nicht verhindern."""
    try:
        return pihole_update.entry_rows(entry)
    except Exception:  # noqa: BLE001
        return []


def _tab_hardware(entry: dict) -> dict:
    return {"hw": hardware.view(entry)}


def _tab_abhaengig(entry: dict) -> dict:
    """Reiter „Abhängigkeiten“: was der Eintrag braucht und wer ihn braucht (nur Datenbank)."""
    return {"dep": dependencies.view(entry), "is_service": entry["type"] == "service",
            "host": hardware.host_entry_for_service(entry) if entry["type"] == "service" else None}


def _tab_proxmox(entry: dict) -> dict:
    """Reiter „Proxmox“: der Gast zur Maschine, sein Zustand, Snapshots und die Knöpfe zum Steuern."""
    return {"px": proxmox_actions.view(entry), "px_available": proxmox_actions.available()}


def _tab_github(entry: dict) -> dict:
    """Reiter „GitHub“: Repository des Dienstes und neueste Version (aus dem gelesenen Stand,
    ohne Abfrage). Ohne Verknüpfung ein Vorschlag aus dem Image des verknüpften Containers."""
    state = github.state(entry)
    container = None if state else update_status.service_container(entry)
    until = github.limited_until()
    return {"gh": state, "suggest": github.from_image(container["image"]) if container else None,
            "gh_enabled": github.enabled(), "gh_hours": settings.get_int("github_refresh_hours"),
            "gh_limited": datetime.fromtimestamp(until).strftime("%H:%M") if until else None,
            "gh_published": _date_only(state["published"]) if state else None,
            "gh_notes": markdown_lite.render(state["notes"], state["repo"]) if state and state["notes"] else None}


def _date_only(iso: Optional[str]) -> Optional[str]:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone().strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return None


def services_on_host(host: dict) -> list[dict]:
    """Dienste, deren Ziel diese Maschine ist (Adresse oder Name der Maschine)."""
    keys = {str(host.get("target_address") or "").lower(), host["name"].lower()} - {""}
    return [e for e in models.list_entries(type_="service") if str(e.get("target_address") or "").lower() in keys]


def new_service_url(host: dict, **params) -> str:
    """„Neuer Dienst“ mit der Adresse der Maschine vorbelegt."""
    query = {"type": "service", "address": host.get("target_address") or host["name"], "from_host": host["id"]}
    query.update({k: v for k, v in params.items() if v not in (None, "")})
    return "/entries/new?" + urlencode(query)


templates.env.globals["new_service_url"] = new_service_url
templates.env.globals["backup_grant_commands"] = backup.grant_commands
templates.env.globals["services_on_host"] = services_on_host


def _tab_dienste(entry: dict) -> dict:
    """Reiter „Dienste“ einer Maschine: vorhandene Dienste und — bei Docker
    über Dockhand — Container mit veröffentlichtem Port, die noch kein Dienst sind."""
    services = services_on_host(entry)
    opts = _entry_options_dict(entry)
    containers, docker_error, connection = [], None, None
    if opts.get("docker_connection_id") and opts.get("docker_environment_id"):
        connection = models.get_dockhand_connection(int(opts["docker_connection_id"]))
    if connection and connection["enabled"]:
        owners = _dockhand_owners()
        used_ports = {e["target_port"] for e in services}
        client = build_dockhand_client(connection)
        try:
            for container in client.list_containers(int(opts["docker_environment_id"])):
                try:
                    port = first_published_port(client.inspect_container(container["id"], int(opts["docker_environment_id"])))
                except DockhandError:
                    port = None
                name = update_status.container_name(container)
                containers.append({
                    "container": container, "name": name, "port": port,
                    "adopted": bool(owners(connection["id"], opts["docker_environment_id"], container)),
                    "port_taken": port in used_ports,
                    "url": new_service_url(entry, name=_suggest_short_name(name), port=port,
                                           dockhand_connection_id=connection["id"],
                                           dockhand_container_id=container["id"],
                                           dockhand_environment_id=opts["docker_environment_id"],
                                           dockhand_container_name=name,
                                           note=f"Dockhand {connection['label']}: {container.get('image') or name}"),
                })
        except DockhandError as exc:
            docker_error = str(exc)
        finally:
            client.close()
    containers.sort(key=lambda c: (c["adopted"], c["port"] is None, c["name"]))
    return {"services": services, "containers": containers, "docker_error": docker_error,
            "dockhand": connection, "new_url": new_service_url(entry)}


def _tab_backup(entry: dict) -> dict:
    data = backup.overview()
    file_jobs = []
    for job in models.list_file_backup_jobs(entry["id"]):
        share = models.get_backup_share(job["share_id"]) if job.get("share_id") else None
        last = models.get_backup_run(job["last_run_id"]) if job.get("last_run_id") else None
        file_jobs.append({**job, "share": share, "last": last, "running": backup_runs.active("file", job["id"])})
    return {"bk": backup.for_entry(entry, data), "overview": data, "file_jobs": file_jobs,
            "run_labels": backup_runs.STATUS_LABELS, "run_variants": backup_runs.STATUS_VARIANT,
            "has_sources": bool(models.list_sources(kind="proxmox", enabled_only=True))}


ENTRY_TAB_LOADERS = {
    "sync": _tab_sync, "kuma": _tab_kuma, "dashy": _tab_dashy, "dockhand": _tab_dockhand,
    "termix": _tab_termix, "updates": _tab_updates, "hardware": _tab_hardware,
    "backup": _tab_backup, "dienste": _tab_dienste, "github": _tab_github, "proxmox": _tab_proxmox,
    "abhaengig": _tab_abhaengig,
}


@app.get("/entries/{entry_id}/tab/{tab}")
def entry_tab(request: Request, entry_id: int, tab: str) -> HTMLResponse:
    """Inhalt eines nachgeladenen Reiters der Bearbeiten-Maske (HTML-Fragment)."""
    require_user(request)
    entry = models.get_entry(entry_id)
    allowed = {t["id"] for t in entry_tabs(entry["type"], bool(entry.get("external")), entry)} if entry else set()
    if not entry or tab not in ENTRY_TAB_LOADERS or tab not in allowed:
        return HTMLResponse('<p class="hint">Dieser Reiter ist für den Eintrag nicht verfügbar.</p>', status_code=404)
    ctx = ENTRY_TAB_LOADERS[tab](entry)
    return render(request, f"_entry_tab_{tab}.html", entry=entry, tab=tab, **ctx)


# --- Eintrag: Verknüpfungs-Anzeige an den Reitern -------------------------------
# Farbpunkt je Reiter: ok = verknüpft und in Ordnung, warn = verknüpft, aber
# mit Handlungsbedarf, error = Fehler / Verknüpfung zeigt ins Leere, none =
# nicht verknüpft, loading = wird noch abgefragt. Kein Punkt: Integration
# nicht eingerichtet. Was nur die eigene Datenbank braucht, steht sofort in
# der Seite; was externe Systeme fragt, liefert `/entries/{id}/links`.

def _link(state: str, title: str) -> dict:
    return {"state": state, "title": title}


def _targets_link(entry: dict, kinds: set[str]) -> Optional[dict]:
    rows = [r for r in _target_sync_rows(entry) if r["target"]["kind"] in kinds and r["target"]["enabled"]]
    if not rows:
        return None
    active = [r for r in rows if r["applies"] and not r["excluded"]]
    if not active:
        return _link("none", "auf keinem Ziel aktiv")
    if not entry["enabled"]:
        return _link("none", "Eintrag deaktiviert")

    def failed(r: dict) -> bool:
        action = r["last_action"]
        if not action or action["status"] != "error":
            return False
        synced = (r["mapping"] or {}).get("last_synced_at")
        return not synced or action["created_at"] > synced

    broken = [r["target"]["label"] for r in active if failed(r)]
    if broken:
        return _link("error", "letzter Abgleich fehlgeschlagen: " + ", ".join(broken))
    missing = [r["target"]["label"] for r in active if not r["mapping"]]
    if missing:
        return _link("warn", "noch nicht übertragen: " + ", ".join(missing))
    return _link("ok", f"auf {len(active)} Ziel{'en' if len(active) != 1 else ''} verknüpft")


def entry_links_quick(entry: dict) -> dict[str, Optional[dict]]:
    """Verknüpfungsstand aus der eigenen Datenbank — ohne externe Abfragen.
    Reiter externer Integrationen stehen auf `loading`, wenn es dafür eine
    aktive Verbindung gibt, sonst fehlen sie (kein Punkt)."""
    external = bool(entry.get("external"))
    service = entry["type"] == "service"
    opts = _entry_options_dict(entry)
    links: dict[str, Optional[dict]] = {}
    if not external:
        if service:
            links["proxy"] = _targets_link(entry, {"npm"})
            links["dns"] = (_targets_link(entry, {"pihole"}) if entry.get("explicit_dns")
                            else _link("none", "kein eigener DNS-Eintrag — der Wildcard-Eintrag deckt den Dienst ab"))
        else:
            links["dns"] = _targets_link(entry, {"pihole"})
        links["sync"] = _targets_link(entry, {"npm", "pihole"})
        if links["sync"] and links["sync"]["state"] in ("ok", "warn"):
            links["sync"] = {**links["sync"], "pending": True}  # vorhandene Objekte auf den Zielen prüft /links
    if not service:
        parts = []
        if opts.get("docker_connection_id"):
            parts.append("Docker")
        if opts.get("proxmox_source_id"):
            parts.append("Proxmox")
        links["docker"] = _link("ok", " und ".join(parts) + " zugeordnet") if parts else _link("none", "nicht zugeordnet")
    loading = _link("loading", "wird abgefragt …")
    if models.list_uptimekuma_connections(enabled_only=True) or opts.get("kuma_monitor_id"):
        links["kuma"] = loading
    if models.list_dashy_connections(enabled_only=True):
        links["dashy"] = loading
    if service and not external and (models.list_dockhand_connections(enabled_only=True) or opts.get("dockhand_container_id")):
        links["dockhand"] = loading
    if service:
        links["github"] = github.link(entry)   # aus dem gelesenen Stand, ohne Abfrage
    links["abhaengig"] = dependencies.link(entry)
    if not service:
        if models.list_termix_connections(enabled_only=True):
            links["termix"] = loading
        if models.list_dashboards(enabled_only=True):
            links["updates"] = loading
        links["backup"] = backup.entry_link(entry)  # aus dem Zwischenspeicher, ohne Abfrage
        if not external and proxmox_actions.available():
            links["proxmox"] = loading
        count = len(services_on_host(entry))
        links["dienste"] = _link("ok" if count else "none",
                                 f"{count} Dienst{'e' if count != 1 else ''} auf dieser Maschine" if count
                                 else "noch kein Dienst auf dieser Maschine")
    return {k: v for k, v in links.items() if v is not None}


def _link_from_kuma(entry: dict) -> dict:
    data = _tab_kuma(entry)
    if data["linked_elsewhere"]:
        return _link("error", "verknüpfte Uptime-Kuma-Verbindung deaktiviert oder gelöscht")
    linked = next((c for c in data["connections"] if c["linked"]), None)
    if not linked:
        if any(c.get("suggestion") for c in data["connections"]):
            return _link("none", "nicht verknüpft — passender Monitor vorhanden")
        return _link("none", "nicht verknüpft")
    status = linked.get("status")
    if not status:
        return _link("warn", "verknüpft, Status unbekannt")
    if status["variant"] == "error":
        return _link("error", f"Monitor meldet: {status['label']}")
    if status["variant"] == "success" and not status.get("cert_warning"):
        return _link("ok", f"Monitor {status.get('monitor_name') or ''}: {status['label']}".replace("  ", " "))
    return _link("warn", f"Monitor: {status['label']}" + (" · Zertifikat läuft bald ab" if status.get("cert_warning") else ""))


def _link_from_dashy(entry: dict) -> dict:
    data = _tab_dashy(entry)
    places = sum(len(c["places"]) for c in data["connections"])
    errors = [c["connection"]["label"] for c in data["connections"] if c["error"]]
    if places:
        return _link("warn" if errors else "ok", f"auf {places} Dashboard-Platz/Plätzen" +
                     (f" · nicht abrufbar: {', '.join(errors)}" if errors else ""))
    if errors:
        return _link("error", "nicht abrufbar: " + ", ".join(errors))
    return _link("none", "auf keinem Dashboard")


def _link_from_dockhand(entry: dict) -> dict:
    data = _tab_dockhand(entry)
    if not data["linked"]:
        return _link("none", "kein Container verknüpft")
    if not data["current"]:
        if any(c["error"] for c in data["connections"]):
            return _link("error", "Dockhand nicht abrufbar")
        return _link("error", "verknüpfter Container nicht gefunden")
    if data["has_update"]:
        return _link("warn", "verknüpft · Image-Update verfügbar")
    return _link("ok", f"Container {data['current']['container'].get('name')}")


def _link_from_hosts(rows: list[dict], what: str, key: str) -> dict:
    ok = [r for r in rows if r["status"] == "domain"]
    by_ip = [r for r in rows if r["status"] == "ip"]
    errors = [r["connection"]["label"] for r in rows if r["error"]]
    if by_ip:
        return _link("warn", f"{what} nur mit IP hinterlegt — auf Domainnamen umstellen")
    if ok:
        pending = sum((r.get(key) or {}).get("updateCount") or 0 for r in ok) if key else 0
        if pending:
            return _link("warn", f"{what} hinterlegt · {pending} Update{'s' if pending != 1 else ''} ausstehend")
        return _link("warn" if errors else "ok", f"{what} mit Domainnamen hinterlegt")
    if errors:
        return _link("error", "nicht abrufbar: " + ", ".join(errors))
    return _link("none", f"nicht in {what} angelegt")


def _link_from_sync(entry: dict, quick: dict) -> dict:
    result = existence.check_entry(entry)
    if result["errors"]:
        return _link("error", "Ziel nicht prüfbar: " + "; ".join(result["errors"]))
    foreign = [f for f in result["findings"] if f["owner_name"]]
    unlinked = [f for f in result["findings"] if not f["linked"] and not f["owner_name"]]
    if foreign:
        return _link("error", "Name auf " + ", ".join(f["target_label"] for f in foreign) + " von anderem Eintrag verwaltet")
    if unlinked:
        return _link("warn", "vorhandenes Objekt nicht verknüpft: " + ", ".join(f["target_label"] for f in unlinked))
    return {k: v for k, v in quick.items() if k != "pending"}


def entry_links(entry: dict) -> dict[str, dict]:
    """Vollständiger Verknüpfungsstand inkl. externer Abfragen (parallel)."""
    quick = entry_links_quick(entry)
    jobs = {
        "kuma": lambda: _link_from_kuma(entry),
        "dashy": lambda: _link_from_dashy(entry),
        "dockhand": lambda: _link_from_dockhand(entry),
        "termix": lambda: _link_from_hosts(_tab_termix(entry)["connections"], "Termix", ""),
        "updates": lambda: _link_from_hosts(_tab_updates(entry)["connections"], "Update-Dashboard", "system"),
        "sync": lambda: _link_from_sync(entry, quick["sync"]),
        "proxmox": lambda: proxmox_actions.link(entry),
    }
    wanted = {k: fn for k, fn in jobs.items()
              if k in quick and (quick[k]["state"] == "loading" or quick[k].get("pending"))}
    result = {k: {kk: vv for kk, vv in v.items() if kk != "pending"} for k, v in quick.items()}
    if wanted:
        with ThreadPoolExecutor(max_workers=len(wanted)) as pool:
            futures = {k: pool.submit(fn) for k, fn in wanted.items()}
            for key, future in futures.items():
                try:
                    result[key] = future.result(timeout=30)
                except Exception as exc:  # eine Integration darf die anderen nicht blockieren
                    result[key] = _link("error", f"Abfrage fehlgeschlagen: {exc}")
    return result


@app.get("/entries/{entry_id}/links")
def entry_links_route(request: Request, entry_id: int) -> JSONResponse:
    require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return JSONResponse({}, status_code=404)
    return JSONResponse(entry_links(entry))


@app.post("/entries/{entry_id}/hardware/refresh")
async def entry_hardware_refresh(request: Request, entry_id: int) -> RedirectResponse:
    """„Jetzt auslesen“: Proxmox, Dockhand, UniFi und auf Wunsch SSH — im
    Hintergrund; der Reiter zeigt danach den gespeicherten Stand."""
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect("/")
    form = await request.form()
    raw = str(form.get("credential_id") or "")
    credential = models.get_ansible_credential(int(raw)) if raw.isdigit() else None
    current = models.get_hardware_cache(entry_id)
    if current and current["status"] == "running":
        return _entry_back(entry_id, "hardware", msg="Wird bereits ausgelesen …")
    models.set_hardware_cache(entry_id, "running")
    audit.log("entries", "hardware_auslesen_gestartet", actor=user["username"], name=entry["name"], ssh=bool(credential))
    # der Fortschritt (falls der Browser einen mitführt) läuft im Hintergrundauftrag weiter
    ansible._executor.submit(hardware.refresh, entry_id, credential["id"] if credential else None, progress.detach())
    return _entry_back(entry_id, "hardware", msg="Hardware wird ausgelesen" + (" (inkl. SSH)" if credential else ""))


@app.post("/entries/{entry_id}/kuma/link")
async def entry_kuma_link(request: Request, entry_id: int) -> RedirectResponse:
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect("/")
    form = await request.form()
    try:
        connection_id, monitor_id = int(str(form.get("connection_id"))), int(str(form.get("monitor_id")))
    except ValueError:
        return _entry_back(entry_id, "kuma", error="Bitte einen Monitor auswählen.")
    if not _kuma_connection_or_none(connection_id):
        return _entry_back(entry_id, "kuma", error="Verbindung nicht gefunden.")
    if (connection_id, monitor_id) in _kuma_links():
        return _entry_back(entry_id, "kuma", error="Dieser Monitor ist bereits mit einem anderen Eintrag verknüpft.")
    _set_kuma_link(entry, connection_id, monitor_id)
    uptimekuma.clear_cache(connection_id)
    audit.log("uptimekuma", "monitore_verknuepft", actor=user["username"], name=entry["name"], monitor=monitor_id)
    return _entry_back(entry_id, "kuma", msg="Monitor verknüpft")


@app.post("/entries/{entry_id}/dockhand/link")
async def entry_dockhand_link(request: Request, entry_id: int) -> RedirectResponse:
    """Verknüpft einen Dienst mit einem Dockhand-Container (`container` =
    "<verbindung>:<container-id>") oder löst die Verknüpfung (leer)."""
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry or entry["type"] != "service" or entry.get("external"):
        return redirect("/")
    form = await request.form()
    value = str(form.get("container") or "")
    opts = _entry_options_dict(entry)
    if value:
        # "<verbindung>:<umgebung>:<container-id>:<name>"; die kurze Form ohne Umgebung und Namen bleibt gültig
        parts = value.split(":", 3)
        connection_id, env_id, container_id, name = parts if len(parts) == 4 else (parts[0], None, ":".join(parts[1:]), None)
        link = update_status.link_options(connection_id, container_id, name, env_id) if connection_id.isdigit() else {}
        if not link.get("dockhand_container_id") or not models.get_dockhand_connection(int(connection_id)):
            return _entry_back(entry_id, "dockhand", error="Bitte einen Container auswählen.")
        opts.update(link)
        message = "Container verknüpft"
    else:
        opts.update(update_status.link_options(None, None))
        message = "Verknüpfung gelöst"
    models.update_entry(entry_id, options=opts)
    update_status.sync_links()   # alte Kurzform: Namen und Umgebung aus dem geladenen Stand nachtragen
    audit.log("dockhand", "container_verknuepft" if value else "verknuepfung_geloest",
              actor=user["username"], name=entry["name"], container=value or None)
    return _entry_back(entry_id, "dockhand", msg=message)


# --- Abhängigkeiten (app/dependencies.py) -------------------------------------------

@app.post("/entries/{entry_id}/dependencies")
async def entry_dependencies(request: Request, entry_id: int) -> RedirectResponse:
    """Trägt ein, was der Eintrag braucht (`needs`: ID), oder nimmt es wieder heraus (`remove`: ID)."""
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect("/")
    form = await request.form()
    raw_add, raw_remove = str(form.get("needs") or ""), str(form.get("remove") or "")
    if raw_remove.isdigit():
        other = models.get_entry(int(raw_remove))
        dependencies.remove(entry_id, int(raw_remove))
        audit.log("entries", "abhaengigkeit_entfernt", actor=user["username"], name=entry["name"],
                  braucht=other["name"] if other else raw_remove)
        attention.reset()
        return _entry_back(entry_id, "abhaengig", msg="Abhängigkeit entfernt")
    if not raw_add.isdigit():
        return _entry_back(entry_id, "abhaengig", error="Bitte auswählen, was der Eintrag braucht.")
    error = dependencies.add(entry_id, int(raw_add))
    if error:
        return _entry_back(entry_id, "abhaengig", error=error)
    other = models.get_entry(int(raw_add))
    audit.log("entries", "abhaengigkeit_eingetragen", actor=user["username"], name=entry["name"], braucht=other["name"])
    attention.reset()
    return _entry_back(entry_id, "abhaengig", msg=f"Eingetragen: braucht {other['name']}")


# --- Proxmox-Gast steuern (app/proxmox_actions.py) ----------------------------------

@app.post("/entries/{entry_id}/proxmox/action")
async def entry_proxmox_action(request: Request, entry_id: int) -> RedirectResponse:
    """Gast der Maschine starten, herunterfahren, neu starten oder stoppen (`action`)."""
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry or entry["type"] != "host" or entry.get("external"):
        return redirect("/")
    form = await request.form()
    action = str(form.get("action") or "")
    try:
        result = proxmox_actions.run(entry, action)
    except proxmox_actions.ActionError as exc:
        audit.log("sources", "gast_aktion_fehlgeschlagen", actor=user["username"], maschine=entry["name"], aktion=action,
                  fehler=str(exc))
        return _entry_back(entry_id, "proxmox", error=str(exc))
    audit.log("sources", "gast_" + action, actor=user["username"], maschine=entry["name"], gast=result["label"],
              fertig=bool(result["done"]))
    notify.changed()
    return _entry_back(entry_id, "proxmox", msg=result["text"])


@app.post("/entries/{entry_id}/proxmox/snapshot")
async def entry_proxmox_snapshot(request: Request, entry_id: int) -> RedirectResponse:
    """Snapshot des Gasts anlegen (`name`, leer = Name aus Datum und Uhrzeit; `description`)."""
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry or entry["type"] != "host" or entry.get("external"):
        return redirect("/")
    form = await request.form()
    try:
        result = proxmox_actions.snapshot(entry, str(form.get("name") or "").strip() or None,
                                          str(form.get("description") or "").strip())
    except proxmox_actions.ActionError as exc:
        return _entry_back(entry_id, "proxmox", error=str(exc), form=form)
    audit.log("sources", "snapshot_angelegt", actor=user["username"], maschine=entry["name"], gast=result["label"],
              snapshot=result["name"])
    return _entry_back(entry_id, "proxmox", msg=result["text"], form=form)


# --- Maschine aufwecken (Wake-on-LAN, app/wol.py) ----------------------------------

@app.post("/entries/{entry_id}/wake")
async def entry_wake(request: Request, entry_id: int) -> RedirectResponse:
    """Sendet das Aufweck-Paket an die MAC-Adresse der Maschine. `next=home` führt zurück zur Übersicht."""
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry or entry["type"] != "host":
        return redirect("/")
    form = await request.form()

    def back(msg: Optional[str] = None, error: Optional[str] = None) -> RedirectResponse:
        if form.get("next") == "home":
            return redirect("/?" + urlencode({k: v for k, v in (("msg", msg), ("error", error)) if v}) + f"#m=m{entry_id}")
        return _entry_back(entry_id, "", msg=msg, error=error, form=form)

    try:
        result = wol.wake(entry)
    except ValueError as exc:
        return back(error=str(exc))
    audit.log("entries", "aufgeweckt", actor=user["username"], name=entry["name"], mac=result["mac"],
              gesendet_an=result["sent"], fehler=result["errors"] or None)
    if not result["sent"]:
        return back(error="Aufweck-Paket nicht gesendet: " + "; ".join(result["errors"]))
    text = f"Aufweck-Paket an {result['mac']} gesendet ({', '.join(result['sent'])})."
    if result["same_net"] is False:
        return back(error=text + " Der Hub steht aber nicht im Netz der Maschine — das Paket kommt dort vermutlich nicht an "
                                 "(im Docker-Container nur mit network_mode: host).")
    return back(msg=text + " Ob die Maschine aufwacht, zeigt gleich die Erreichbarkeit.")


# --- Eintrag: GitHub-Repository und neue Versionen ---------------------------------

def _github_entry(entry_id: int) -> Optional[dict]:
    entry = models.get_entry(entry_id)
    return entry if entry and entry["type"] == "service" else None


@app.post("/entries/{entry_id}/github/link")
async def entry_github_link(request: Request, entry_id: int) -> RedirectResponse:
    """Hinterlegt das GitHub-Repository eines Dienstes (`repo`: Adresse oder „besitzer/name“,
    `version`: installierte Version, sonst gilt die neueste) oder löst die Verknüpfung (leer)."""
    user = require_user(request)
    entry = _github_entry(entry_id)
    if not entry:
        return redirect("/")
    form = await request.form()
    text = str(form.get("repo") or "").strip()
    opts = _entry_options_dict(entry)
    if not text:
        models.update_entry(entry_id, options={k: v for k, v in opts.items() if k not in github.KEYS})
        audit.log("github", "verknuepfung_geloest", actor=user["username"], name=entry["name"],
                  repository=opts.get("github_repo"))
        attention.reset()
        return _entry_back(entry_id, "github", msg="GitHub-Verknüpfung gelöst")
    repo = github.parse_repo(text)
    if not repo:
        return _entry_back(entry_id, "github", error="Das ist kein GitHub-Repository — erwartet wird die Adresse der "
                           "Projektseite (https://github.com/besitzer/name) oder kurz besitzer/name.")
    version = github.clean_version(form.get("version"))
    same = (opts.get("github_repo") or "").lower() == repo.lower()
    try:
        found = github.check(repo)
    except github.GitHubError as exc:
        # verknüpft wird trotzdem: der Hintergrundlauf holt die Version nach
        found, message = None, f"{repo} hinterlegt, aber gerade nicht prüfbar: {exc}"
    else:
        if found.get("status") == "missing":
            return _entry_back(entry_id, "github", error=f"{repo}: {found['error']}")
        github.remember(repo, found)
        latest = found.get("tag")
        if not latest:
            message = f"{repo} hinterlegt — dort ist noch keine Version veröffentlicht."
        elif version and github.is_newer(latest, version):
            message = f"{repo} hinterlegt — neue Version {latest} verfügbar (installiert {version})."
        else:
            message = f"{repo} hinterlegt — {version or latest} gilt als installiert."
    if not version:
        version = (found or {}).get("tag") or (opts.get("github_version") if same else None)
    models.update_entry(entry_id, options={**opts, **github.link_options(repo, version)})
    audit.log("github", "repository_hinterlegt", actor=user["username"], name=entry["name"], repository=repo,
              installiert=version)
    attention.reset()
    return _entry_back(entry_id, "github", msg=message) if found is not None else _entry_back(entry_id, "github", error=message)


@app.post("/entries/{entry_id}/github/check")
def entry_github_check(request: Request, entry_id: int) -> RedirectResponse:
    """Fragt GitHub jetzt nach der neuesten Version dieses Dienstes."""
    require_user(request)
    entry = _github_entry(entry_id)
    repo = github.entry_repo(entry) if entry else None
    if not repo:
        return redirect("/")
    result = github.refresh(only=repo, force=True)
    if result["errors"]:
        return _entry_back(entry_id, "github", error="; ".join(result["errors"]))
    state = github.state(models.get_entry(entry_id)) or {}
    if state.get("status") == "missing":
        return _entry_back(entry_id, "github", error=f"{repo}: {state['error']}")
    if state.get("has_update"):
        return _entry_back(entry_id, "github", msg=f"Neue Version {state['latest']} verfügbar (installiert {state['installed']}).")
    return _entry_back(entry_id, "github", msg=f"Geprüft — aktuell ({state['latest']})." if state.get("latest")
                       else "Geprüft — im Repository ist noch keine Version veröffentlicht.")


@app.post("/entries/{entry_id}/github/installed")
async def entry_github_installed(request: Request, entry_id: int) -> RedirectResponse:
    """Hält fest, welche Version installiert ist (`version`; leer = die neueste bekannte)."""
    user = require_user(request)
    entry = _github_entry(entry_id)
    if not entry or not github.entry_repo(entry):
        return redirect("/")
    form = await request.form()
    version = github.set_installed(entry, form.get("version"))
    if not version:
        return _entry_back(entry_id, "github", error="Noch keine Version bekannt — erst prüfen oder eine Version eintragen.", form=form)
    audit.log("github", "version_bestaetigt", actor=user["username"], name=entry["name"],
              repository=github.entry_repo(entry), installiert=version)
    return _entry_back(entry_id, "github", msg=f"{version} als installiert vermerkt", form=form)


# --- Ziele ---------------------------------------------------------------

def _target_stats(target: dict, entries: list[dict]) -> tuple[int, int]:
    relevant = [e for e in entries if e["enabled"] and _target_applies(target["kind"], e)]
    excluded = sum(1 for e in relevant if models.is_excluded(e["id"], target["id"]))
    return len(relevant) - excluded, excluded


@app.get("/targets")
def targets_list(request: Request) -> HTMLResponse:
    require_user(request)
    entries = models.list_entries()
    targets = models.list_targets()
    rows = []
    for t in targets:
        effective, excluded = _target_stats(t, entries)
        rows.append({"target": t, "effective": effective, "excluded": excluded})
    return render(request, "targets.html", rows=rows, pihole_master_id=pihole_sync.master_id(),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.get("/targets/new")
def target_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "target_form.html", target=None, error=None)


@app.post("/targets/new")
async def target_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    kind = str(form.get("kind", "npm"))
    label = str(form.get("label", "")).strip()
    url = str(form.get("url", "")).strip().rstrip("/")
    username = str(form.get("username", "")).strip() or None
    secret_plain = str(form.get("secret", ""))

    if not label or not url or not secret_plain:
        return render(request, "target_form.html", target=None,
                      error="Bezeichnung, Adresse und Zugangsdaten sind Pflicht.")

    target_id = models.create_target(
        kind=kind, label=label, url=url, username=username if kind == "npm" else None,
        secret=settings.encrypt_secret(secret_plain), enabled=1,
    )
    audit.log("targets", "ziel_angelegt", actor=user["username"], label=label, kind=kind)
    return redirect(f"/targets/{target_id}?msg=neu_angelegt")


@app.get("/targets/{target_id}")
def target_edit_form(request: Request, target_id: int) -> HTMLResponse:
    require_user(request)
    target = models.get_target(target_id)
    if not target:
        return redirect("/targets")
    return render(request, "target_form.html", target=target, error=None,
                  msg=request.query_params.get("msg"))


@app.post("/targets/{target_id}")
async def target_edit_submit(request: Request, target_id: int) -> HTMLResponse:
    user = require_user(request)
    target = models.get_target(target_id)
    if not target:
        return redirect("/targets")
    form = await request.form()
    fields = dict(
        label=str(form.get("label", "")).strip(),
        url=str(form.get("url", "")).strip().rstrip("/"),
        enabled=1 if form.get("enabled") == "on" else 0,
    )
    if target["kind"] == "npm":
        fields["username"] = str(form.get("username", "")).strip() or None
    secret_plain = str(form.get("secret", ""))
    if secret_plain:
        fields["secret"] = settings.encrypt_secret(secret_plain)

    models.update_target(target_id, **fields)
    audit.log("targets", "ziel_geaendert", actor=user["username"], label=fields["label"])
    return redirect(f"/targets/{target_id}?msg=gespeichert")


@app.post("/targets/{target_id}/delete")
def target_delete(request: Request, target_id: int) -> RedirectResponse:
    user = require_user(request)
    target = models.get_target(target_id)
    if target:
        models.delete_target(target_id)
        audit.log("targets", "ziel_geloescht", actor=user["username"], label=target["label"])
    return redirect("/targets?msg=geloescht")


@app.post("/targets/{target_id}/test")
def target_test(request: Request, target_id: int) -> RedirectResponse:
    require_user(request)
    target = models.get_target(target_id)
    if not target:
        return redirect("/targets")
    adapter = build_adapter(target)
    try:
        ok, message = adapter.test_connection()
    finally:
        adapter.close()
    audit.log("targets", "erreichbarkeitspruefung", label=target["label"], ok=ok)
    key = "msg" if ok else "error"
    return redirect(f"/targets/{target_id}?{key}={message}")


@app.post("/targets/{target_id}/dry-run")
def target_dry_run(request: Request, target_id: int) -> RedirectResponse:
    user = require_user(request)
    result = reconcile.run(trigger=f"probelauf-ziel:{user['username']}", dry_run=True, only_target_id=target_id)
    run_id = result.get("run_id")
    if run_id:
        return redirect(f"/runs/{run_id}")
    return redirect(f"/targets/{target_id}?msg={result.get('status')}")


# --- Quellen (Phase 2: Proxmox/UniFi, nur Anzeige + 1-Klick-Übernahme) ------
#
# Eigene Unterseite je Art (nicht eine gemeinsame Liste mit Filter), damit
# Proxmox und UniFi über ein eigenes Untermenü erreichbar sind. Die
# literalen Pfade (/sources/proxmox, /sources/unifi, .../new) müssen vor
# der dynamischen Route /sources/{source_id} registriert sein, sonst
# würde z.B. "proxmox" als source_id interpretiert (Routen werden von
# FastAPI der Reihe nach geprüft, nicht nach Spezifität sortiert).

_SOURCE_KINDS = {"proxmox": "Proxmox", "unifi": "UniFi"}


@app.get("/sources")
def sources_root(request: Request) -> RedirectResponse:
    require_user(request)
    return redirect("/sources/proxmox")


@app.get("/sources/proxmox")
@app.get("/sources/unifi")
def sources_list(request: Request) -> HTMLResponse:
    require_user(request)
    kind = request.url.path.rsplit("/", 1)[-1]
    sources = models.list_sources(kind=kind)
    return render(request, "sources.html", sources=sources, kind=kind, kind_label=_SOURCE_KINDS[kind],
                  kpis=kpis.proxmox(sources) if kind == "proxmox" else kpis.unifi(sources),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.get("/sources/proxmox/new")
@app.get("/sources/unifi/new")
def source_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    kind = request.url.path.split("/")[2]
    return render(request, "source_form.html", source=None, kind=kind, kind_label=_SOURCE_KINDS[kind], error=None)


@app.post("/sources/proxmox/new")
@app.post("/sources/unifi/new")
async def source_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    kind = request.url.path.split("/")[2]
    form = await request.form()
    label = str(form.get("label", "")).strip()
    url = str(form.get("url", "")).strip().rstrip("/")
    username = str(form.get("username", "")).strip() or None
    secret_plain = str(form.get("secret", ""))
    verify_tls = 1 if form.get("verify_tls") == "on" else 0

    if not label or not url or not secret_plain:
        return render(request, "source_form.html", source=None, kind=kind, kind_label=_SOURCE_KINDS[kind],
                      error="Bezeichnung, Adresse und Zugangsdaten sind Pflicht.")

    source_id = models.create_source(
        kind=kind, label=label, url=url, username=username,
        secret=settings.encrypt_secret(secret_plain), verify_tls=verify_tls, enabled=1,
    )
    audit.log("sources", "quelle_angelegt", actor=user["username"], label=label, kind=kind)
    rights = _proxmox_rights_after_save(source_id)
    return redirect(f"/sources/{source_id}?msg=neu_angelegt" + (("&" + urlencode({"error": rights}) + "#rechte") if rights else ""))


@app.get("/sources/{source_id}")
def source_edit_form(request: Request, source_id: int) -> HTMLResponse:
    require_user(request)
    source = models.get_source(source_id)
    if not source:
        return redirect("/sources")
    return render(request, "source_form.html", source=source, kind=source["kind"],
                  kind_label=_SOURCE_KINDS[source["kind"]], error=request.query_params.get("error"),
                  msg=request.query_params.get("msg"))


@app.post("/sources/{source_id}")
async def source_edit_submit(request: Request, source_id: int) -> HTMLResponse:
    user = require_user(request)
    source = models.get_source(source_id)
    if not source:
        return redirect("/sources")
    form = await request.form()
    fields = dict(
        label=str(form.get("label", "")).strip(),
        url=str(form.get("url", "")).strip().rstrip("/"),
        username=str(form.get("username", "")).strip() or None,
        verify_tls=1 if form.get("verify_tls") == "on" else 0,
        enabled=1 if form.get("enabled") == "on" else 0,
    )
    secret_plain = str(form.get("secret", ""))
    if secret_plain:
        fields["secret"] = settings.encrypt_secret(secret_plain)

    models.update_source(source_id, **fields)
    audit.log("sources", "quelle_geaendert", actor=user["username"], label=fields["label"])
    rights = _proxmox_rights_after_save(source_id)
    return redirect(f"/sources/{source_id}?msg=gespeichert" + (("&" + urlencode({"error": rights}) + "#rechte") if rights else ""))


@app.post("/sources/{source_id}/delete")
def source_delete(request: Request, source_id: int) -> RedirectResponse:
    user = require_user(request)
    source = models.get_source(source_id)
    if source:
        models.delete_source(source_id)
        audit.log("sources", "quelle_geloescht", actor=user["username"], label=source["label"])
        return redirect(f"/sources/{source['kind']}?msg=geloescht")
    return redirect("/sources")


@app.post("/sources/{source_id}/test")
def source_test(request: Request, source_id: int) -> RedirectResponse:
    require_user(request)
    source = models.get_source(source_id)
    if not source:
        return redirect("/sources")
    adapter = build_source_adapter(source)
    try:
        ok, message = adapter.test_connection()
        missing = adapter.missing_privileges() if ok and source["kind"] == "proxmox" else None
    finally:
        adapter.close()
    audit.log("sources", "erreichbarkeitspruefung", label=source["label"], ok=ok, fehlende_rechte=missing or None)
    if ok and missing:
        return redirect(f"/sources/{source_id}?" + urlencode({"error": _proxmox_rights_text(missing)}) + "#rechte")
    if ok and missing == []:
        message = "ok — erreichbar, und das Token hat alle Rechte für die Backup-Überwachung"
    return redirect(f"/sources/{source_id}?" + urlencode({"msg" if ok else "error": message}))


def _proxmox_rights_text(missing: list[str]) -> str:
    return ("Erreichbar, aber dem API-Token fehlen Rechte auf „/“: " + ", ".join(missing)
            + ". Ohne sie bleiben Backup-Jobs bzw. Sicherungen leer — die Befehle dazu stehen unten "
              "unter „Befehle für die Rechte“.")


def _proxmox_rights_after_save(source_id: int) -> Optional[str]:
    """Nach dem Speichern einer Proxmox-Quelle gleich sagen, wenn dem Token Rechte fehlen.
    Scheitert die Abfrage (nicht erreichbar, falsches Token), sagt das der Verbindungstest."""
    source = models.get_source(source_id)
    if not source or source["kind"] != "proxmox" or not source["enabled"]:
        return None
    adapter = build_source_adapter(source)
    try:
        missing = adapter.missing_privileges()
    except Exception:  # noqa: BLE001 - Speichern darf daran nie scheitern
        return None
    finally:
        adapter.close()
    return _proxmox_rights_text(missing) if missing else None


def _source_linked_entries(source_id: int) -> dict[str, dict]:
    """Einträge, die fest mit einem Objekt dieser Quelle verknüpft sind,
    nach Kennung (VM-ID, MAC)."""
    found: dict[str, dict] = {}
    for entry in models.list_entries(type_="host"):
        link = _source_link_from(_entry_options_dict(entry))
        if link.get("source_id") == source_id:
            found[link["source_ref"]] = entry
    return found


def _link_entry_to_source(entry: dict, source_id: int, ref: str) -> None:
    """Älterer Eintrag, der nur über den Namen gefunden wurde: Kennung
    nachtragen, damit eine spätere Umbenennung nichts mehr durcheinander
    bringt."""
    opts = {**_entry_options_dict(entry), "source_id": source_id, "source_ref": ref}
    models.update_entry(entry["id"], options=opts)
    audit.log("sources", "eintrag_mit_quelle_verknuepft", name=entry["name"], quelle=source_id, kennung=ref)


@app.get("/sources/{source_id}/browse")
def source_browse(request: Request, source_id: int) -> HTMLResponse:
    require_user(request)
    source = models.get_source(source_id)
    if not source:
        return redirect("/sources")
    adapter = build_source_adapter(source)
    error = None
    diagnostic = None
    groups: dict[str, list[dict]] = {}
    linked = _source_linked_entries(source_id)
    try:
        for c in adapter.list_candidates():
            composed_name = _compose_full_name("host", c.name)
            # Erst über die stabile Kennung (überlebt Umbenennungen), nur
            # ersatzweise über den Namen — und dann nur bei Einträgen, die
            # noch gar keiner Quelle zugeordnet sind.
            existing = linked.get(c.ref) if c.ref else None
            if existing is None:
                by_name = models.get_entry_by_name(composed_name)
                if by_name and not _source_link_from(_entry_options_dict(by_name)):
                    existing = by_name
                    if c.ref:
                        _link_entry_to_source(by_name, source_id, c.ref)
            groups.setdefault(c.group, []).append({
                "c": c,
                "short_name": _normalize_short_name(c.name),
                "composed_name": composed_name,
                "existing_id": existing["id"] if existing else None,
            })
        if not groups and source["kind"] == "proxmox":
            # Proxmox liefert bei fehlenden Token-Rechten auf /lxc bzw.
            # /qemu stillschweigend eine leere Liste statt eines Fehlers.
            # Sind Nodes sichtbar, ist das fast immer die Ursache.
            nodes = adapter.list_nodes()
            if nodes:
                diagnostic = (
                    f"{len(nodes)} Node(s) gefunden ({', '.join(nodes)}), aber keine LXC/VMs "
                    "sichtbar. Das deutet auf fehlende Rechte des API-Tokens hin — Rolle "
                    "PVEAuditor (oder höher) auf „/“ zuweisen, oder beim Anlegen des Tokens "
                    "„Privilege Separation“ deaktivieren."
                )
    except SourceError as exc:
        error = str(exc)
    finally:
        adapter.close()
    return render(request, "source_browse.html", source=source, groups=groups, error=error,
                  diagnostic=diagnostic, msg=request.query_params.get("msg"))


# --- Update-Dashboard (manuelle Anlage/Umstellung, kein Abgleich) ----------

@app.get("/dashboards")
def dashboards_list(request: Request) -> HTMLResponse:
    require_user(request)
    dashboards = models.list_dashboards()
    return render(request, "dashboards.html", dashboards=dashboards, kpis=kpis.dashboards(dashboards),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.get("/dashboards/new")
def dashboard_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "dashboard_form.html", dashboard=None, error=None)


@app.post("/dashboards/new")
async def dashboard_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    label = str(form.get("label", "")).strip()
    url = str(form.get("url", "")).strip().rstrip("/")
    username = str(form.get("username", "")).strip()
    secret_plain = str(form.get("secret", ""))
    token_plain = str(form.get("api_token", "")).strip()
    verify_tls = 1 if form.get("verify_tls") == "on" else 0

    if not label or not url:
        return render(request, "dashboard_form.html", dashboard=None, error="Bezeichnung und Adresse sind Pflicht.")
    if bool(username) != bool(secret_plain):
        return render(request, "dashboard_form.html", dashboard=None,
                      error="Benutzername und Passwort nur zusammen angeben (oder beide leer lassen).")
    if not token_plain and not username:
        return render(request, "dashboard_form.html", dashboard=None,
                      error="Bitte einen API-Token und/oder Benutzername und Passwort angeben.")

    dashboard_id = models.create_dashboard(
        kind="linux_update_dashboard", label=label, url=url, username=username,
        secret=settings.encrypt_secret(secret_plain) if secret_plain else "",
        api_token=settings.encrypt_secret(token_plain) if token_plain else None,
        verify_tls=verify_tls, enabled=1,
    )
    audit.log("dashboards", "dashboard_angelegt", actor=user["username"], label=label)
    return redirect(f"/dashboards/{dashboard_id}?msg=neu_angelegt")


@app.get("/dashboards/{dashboard_id}")
def dashboard_edit_form(request: Request, dashboard_id: int) -> HTMLResponse:
    require_user(request)
    dashboard = models.get_dashboard(dashboard_id)
    if not dashboard:
        return redirect("/dashboards")
    return render(request, "dashboard_form.html", dashboard=dashboard, error=None,
                  msg=request.query_params.get("msg"))


@app.post("/dashboards/{dashboard_id}")
async def dashboard_edit_submit(request: Request, dashboard_id: int) -> HTMLResponse:
    user = require_user(request)
    dashboard = models.get_dashboard(dashboard_id)
    if not dashboard:
        return redirect("/dashboards")
    form = await request.form()
    fields = dict(
        label=str(form.get("label", "")).strip(),
        url=str(form.get("url", "")).strip().rstrip("/"),
        username=str(form.get("username", "")).strip(),
        verify_tls=1 if form.get("verify_tls") == "on" else 0,
        enabled=1 if form.get("enabled") == "on" else 0,
    )
    secret_plain = str(form.get("secret", ""))
    if secret_plain:
        fields["secret"] = settings.encrypt_secret(secret_plain)
    if not fields["username"]:
        fields["secret"] = ""
    token_plain = str(form.get("api_token", "")).strip()
    if token_plain:
        fields["api_token"] = settings.encrypt_secret(token_plain)
    elif form.get("remove_api_token") == "on":
        fields["api_token"] = None
    has_token = bool(fields.get("api_token", dashboard.get("api_token")))
    has_login = bool(fields["username"] and fields.get("secret", dashboard.get("secret")))
    if not has_token and not has_login:
        return render(request, "dashboard_form.html", dashboard=dashboard,
                      error="Bitte einen API-Token und/oder Benutzername und Passwort angeben.")

    models.update_dashboard(dashboard_id, **fields)
    dashboards_module.forget_session(dashboard_id)
    audit.log("dashboards", "dashboard_geaendert", actor=user["username"], label=fields["label"])
    return redirect(f"/dashboards/{dashboard_id}?msg=gespeichert")


@app.post("/dashboards/{dashboard_id}/delete")
def dashboard_delete(request: Request, dashboard_id: int) -> RedirectResponse:
    user = require_user(request)
    dashboard = models.get_dashboard(dashboard_id)
    if dashboard:
        models.delete_dashboard(dashboard_id)
        audit.log("dashboards", "dashboard_geloescht", actor=user["username"], label=dashboard["label"])
    return redirect("/dashboards?msg=geloescht")


@app.post("/dashboards/{dashboard_id}/test")
def dashboard_test(request: Request, dashboard_id: int) -> RedirectResponse:
    require_user(request)
    dashboard = models.get_dashboard(dashboard_id)
    if not dashboard:
        return redirect("/dashboards")
    conn = build_dashboard(dashboard)
    try:
        ok, message = conn.test_connection()
    finally:
        conn.close()
    audit.log("dashboards", "erreichbarkeitspruefung", label=dashboard["label"], ok=ok)
    key = "msg" if ok else "error"
    return redirect(f"/dashboards/{dashboard_id}?{key}={message}")


@app.get("/dashboards/{dashboard_id}/browse")
def dashboard_browse(request: Request, dashboard_id: int) -> HTMLResponse:
    require_user(request)
    dashboard = models.get_dashboard(dashboard_id)
    if not dashboard:
        return redirect("/dashboards")
    conn = build_dashboard(dashboard)
    error = None
    rows: list[dict] = []
    unknown: list[dict] = []
    try:
        systems = conn.list_systems()
        by_hostname = {str(s["hostname"]).lower(): s for s in systems}
        matched_ids: set = set()
        for entry in models.list_entries(type_="host"):
            by_domain = by_hostname.get(entry["name"].lower())
            by_ip = by_hostname.get(str(entry["target_address"]).lower())
            # Auch deaktivierte Einträge zählen als „bekannt“ — sonst tauchte
            # ihr System unten fälschlich als nur im Dashboard vorhanden auf.
            for match in (by_domain, by_ip):
                if match:
                    matched_ids.add(match["id"])
            if not entry["enabled"]:
                continue
            if by_domain:
                rows.append({"entry": entry, "status": "domain", "system": by_domain})
            elif by_ip:
                rows.append({"entry": entry, "status": "ip", "system": by_ip})
            else:
                rows.append({"entry": entry, "status": "missing", "system": None})
        # Systeme, die es nur im Dashboard gibt — zur Übernahme als Maschine
        # angeboten, angelegt wird wie bei Proxmox/UniFi erst beim Speichern.
        for system in systems:
            if system["id"] in matched_ids:
                continue
            hostname = str(system.get("hostname") or "")
            unknown.append({
                "system": system,
                "short_name": _suggest_short_name(system.get("name") or hostname),
                "address": hostname if _is_ip_address(hostname) else "",
            })
    except DashboardError as exc:
        error = str(exc)
    finally:
        conn.close()
    return render(request, "dashboard_browse.html", dashboard=dashboard, rows=rows, unknown=unknown,
                  error=error, msg=request.query_params.get("msg"))


@app.get("/dashboards/{dashboard_id}/create")
def dashboard_create_form(request: Request, dashboard_id: int) -> HTMLResponse:
    require_user(request)
    dashboard = models.get_dashboard(dashboard_id)
    if not dashboard:
        return redirect("/dashboards")
    entry_id = int(request.query_params.get("entry_id", 0))
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect(f"/dashboards/{dashboard_id}/browse")
    conn = build_dashboard(dashboard)
    error = None
    credentials: list[dict] = []
    try:
        credentials = conn.list_credentials()
    except DashboardError as exc:
        error = str(exc)
    finally:
        conn.close()
    return render(request, "dashboard_create.html", dashboard=dashboard, entry=entry,
                  credentials=credentials, error=error,
                  entry_tab=_entry_tab_from(request.query_params))


@app.post("/dashboards/{dashboard_id}/create")
async def dashboard_create_submit(request: Request, dashboard_id: int) -> HTMLResponse:
    user = require_user(request)
    dashboard = models.get_dashboard(dashboard_id)
    if not dashboard:
        return redirect("/dashboards")
    form = await request.form()
    entry_id = int(form.get("entry_id", 0))
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect(f"/dashboards/{dashboard_id}/browse")
    credential_id = form.get("credential_id")
    port = int(form.get("port") or 22)
    if not credential_id:
        conn = build_dashboard(dashboard)
        try:
            credentials = conn.list_credentials()
        except DashboardError:
            credentials = []
        finally:
            conn.close()
        return render(request, "dashboard_create.html", dashboard=dashboard, entry=entry,
                      credentials=credentials, error="Bitte eine Zugangsdaten-Referenz auswählen.",
                      entry_tab=_entry_tab_from(form))

    conn = build_dashboard(dashboard)
    try:
        conn.create_system(name=entry["name"], hostname=entry["name"],
                           credential_id=int(credential_id), port=port)
    except DashboardError as exc:
        if _entry_tab_from(form):
            return _entry_back(entry_id, _entry_tab_from(form), error=str(exc))
        return redirect(f"/dashboards/{dashboard_id}/browse?error={exc}")
    finally:
        conn.close()
    audit.log("dashboards", "system_angelegt", actor=user["username"], label=dashboard["label"], name=entry["name"])
    if _entry_tab_from(form):
        return _entry_back(entry_id, _entry_tab_from(form), msg=f"In {dashboard['label']} angelegt")
    return redirect(f"/dashboards/{dashboard_id}/browse?msg=angelegt:{entry['name']}")


@app.post("/dashboards/{dashboard_id}/fix-hostname")
async def dashboard_fix_hostname(request: Request, dashboard_id: int) -> RedirectResponse:
    user = require_user(request)
    dashboard = models.get_dashboard(dashboard_id)
    if not dashboard:
        return redirect("/dashboards")
    form = await request.form()
    entry_id = int(form.get("entry_id", 0))
    system_id = int(form.get("system_id", 0))
    entry = models.get_entry(entry_id)
    if not entry or not system_id:
        return redirect(f"/dashboards/{dashboard_id}/browse")

    conn = build_dashboard(dashboard)
    try:
        conn.rename_system_hostname(system_id, entry["name"])
    except DashboardError as exc:
        if _entry_tab_from(form):
            return _entry_back(entry_id, _entry_tab_from(form), error=str(exc))
        return redirect(f"/dashboards/{dashboard_id}/browse?error={exc}")
    finally:
        conn.close()
    audit.log("dashboards", "hostname_umgestellt", actor=user["username"], label=dashboard["label"], name=entry["name"])
    if _entry_tab_from(form):
        return _entry_back(entry_id, _entry_tab_from(form), msg="Auf Domainnamen umgestellt")
    return redirect(f"/dashboards/{dashboard_id}/browse?msg=umgestellt:{entry['name']}")


# --- Termix (manuelle Anlage/Umstellung, kein Abgleich) --------------------

@app.get("/termix")
def termix_list(request: Request) -> HTMLResponse:
    require_user(request)
    connections = models.list_termix_connections()
    return render(request, "termix.html", connections=connections, kpis=kpis.termix(connections, build_termix_client),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.get("/termix/new")
def termix_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "termix_form.html", connection=None, error=None)


@app.post("/termix/new")
async def termix_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    label = str(form.get("label", "")).strip()
    url = str(form.get("url", "")).strip().rstrip("/")
    secret_plain = str(form.get("secret", ""))
    verify_tls = 1 if form.get("verify_tls") == "on" else 0

    if not label or not url or not secret_plain:
        return render(request, "termix_form.html", connection=None,
                      error="Bezeichnung, Adresse und API-Key sind Pflicht.")

    connection_id = models.create_termix_connection(
        label=label, url=url, secret=settings.encrypt_secret(secret_plain),
        verify_tls=verify_tls, enabled=1,
    )
    audit.log("termix", "verbindung_angelegt", actor=user["username"], label=label)
    return redirect(f"/termix/{connection_id}?msg=neu_angelegt")


@app.get("/termix/{connection_id}")
def termix_edit_form(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_termix_connection(connection_id)
    if not connection:
        return redirect("/termix")
    return render(request, "termix_form.html", connection=connection, error=None,
                  msg=request.query_params.get("msg"))


@app.post("/termix/{connection_id}")
async def termix_edit_submit(request: Request, connection_id: int) -> HTMLResponse:
    user = require_user(request)
    connection = models.get_termix_connection(connection_id)
    if not connection:
        return redirect("/termix")
    form = await request.form()
    fields = dict(
        label=str(form.get("label", "")).strip(),
        url=str(form.get("url", "")).strip().rstrip("/"),
        verify_tls=1 if form.get("verify_tls") == "on" else 0,
        enabled=1 if form.get("enabled") == "on" else 0,
    )
    secret_plain = str(form.get("secret", ""))
    if secret_plain:
        fields["secret"] = settings.encrypt_secret(secret_plain)

    models.update_termix_connection(connection_id, **fields)
    kpis.forget_termix(connection_id)
    audit.log("termix", "verbindung_geaendert", actor=user["username"], label=fields["label"])
    return redirect(f"/termix/{connection_id}?msg=gespeichert")


@app.post("/termix/{connection_id}/delete")
def termix_delete(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = models.get_termix_connection(connection_id)
    if connection:
        models.delete_termix_connection(connection_id)
        kpis.forget_termix(connection_id)
        audit.log("termix", "verbindung_geloescht", actor=user["username"], label=connection["label"])
    return redirect("/termix?msg=geloescht")


@app.post("/termix/{connection_id}/test")
def termix_test(request: Request, connection_id: int) -> RedirectResponse:
    require_user(request)
    connection = models.get_termix_connection(connection_id)
    if not connection:
        return redirect("/termix")
    client = build_termix_client(connection)
    try:
        ok, message = client.test_connection()
    finally:
        client.close()
    audit.log("termix", "erreichbarkeitspruefung", label=connection["label"], ok=ok)
    key = "msg" if ok else "error"
    return redirect(f"/termix/{connection_id}?{key}={message}")


@app.get("/termix/{connection_id}/browse")
def termix_browse(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_termix_connection(connection_id)
    if not connection:
        return redirect("/termix")
    client = build_termix_client(connection)
    error = None
    rows: list[dict] = []
    try:
        hosts_by_ip = {h.get("ip"): h for h in client.list_hosts()}
        for entry in models.list_entries(type_="host"):
            if not entry["enabled"]:
                continue
            by_domain = hosts_by_ip.get(entry["name"])
            by_ip = hosts_by_ip.get(entry["target_address"])
            if by_domain:
                rows.append({"entry": entry, "status": "domain", "host": by_domain})
            elif by_ip:
                rows.append({"entry": entry, "status": "ip", "host": by_ip})
            else:
                rows.append({"entry": entry, "status": "missing", "host": None})
    except TermixError as exc:
        error = str(exc)
    finally:
        client.close()
    return render(request, "termix_browse.html", connection=connection, rows=rows, error=error,
                  msg=request.query_params.get("msg"))


@app.get("/termix/{connection_id}/create")
def termix_create_form(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_termix_connection(connection_id)
    if not connection:
        return redirect("/termix")
    entry_id = int(request.query_params.get("entry_id", 0))
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect(f"/termix/{connection_id}/browse")
    client = build_termix_client(connection)
    error = None
    credentials: list[dict] = []
    try:
        credentials = client.list_credentials()
    except TermixError as exc:
        error = str(exc)
    finally:
        client.close()
    return render(request, "termix_create.html", connection=connection, entry=entry,
                  credentials=credentials, error=error,
                  entry_tab=_entry_tab_from(request.query_params))


@app.post("/termix/{connection_id}/create")
async def termix_create_submit(request: Request, connection_id: int) -> HTMLResponse:
    user = require_user(request)
    connection = models.get_termix_connection(connection_id)
    if not connection:
        return redirect("/termix")
    form = await request.form()
    entry_id = int(form.get("entry_id", 0))
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect(f"/termix/{connection_id}/browse")
    credential_id = form.get("credential_id")
    port = int(form.get("port") or 22)
    if not credential_id:
        client = build_termix_client(connection)
        try:
            credentials = client.list_credentials()
        except TermixError:
            credentials = []
        finally:
            client.close()
        return render(request, "termix_create.html", connection=connection, entry=entry,
                      credentials=credentials, error="Bitte eine Zugangsdaten-Referenz auswählen.",
                      entry_tab=_entry_tab_from(form))

    client = build_termix_client(connection)
    try:
        client.create_host(name=entry["name"], ip=entry["name"], port=port, credential_id=int(credential_id))
        kpis.forget_termix(connection_id)
    except TermixError as exc:
        if _entry_tab_from(form):
            return _entry_back(entry_id, _entry_tab_from(form), error=str(exc))
        return redirect(f"/termix/{connection_id}/browse?error={exc}")
    finally:
        client.close()
    audit.log("termix", "host_angelegt", actor=user["username"], label=connection["label"], name=entry["name"])
    if _entry_tab_from(form):
        return _entry_back(entry_id, _entry_tab_from(form), msg=f"In {connection['label']} angelegt")
    return redirect(f"/termix/{connection_id}/browse?msg=angelegt:{entry['name']}")


@app.post("/termix/{connection_id}/fix-ip")
async def termix_fix_ip(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = models.get_termix_connection(connection_id)
    if not connection:
        return redirect("/termix")
    form = await request.form()
    entry_id = int(form.get("entry_id", 0))
    host_id = int(form.get("host_id", 0))
    entry = models.get_entry(entry_id)
    if not entry or not host_id:
        return redirect(f"/termix/{connection_id}/browse")

    client = build_termix_client(connection)
    try:
        client.rename_host_ip(host_id, entry["name"])
        kpis.forget_termix(connection_id)
    except TermixError as exc:
        if _entry_tab_from(form):
            return _entry_back(entry_id, _entry_tab_from(form), error=str(exc))
        return redirect(f"/termix/{connection_id}/browse?error={exc}")
    finally:
        client.close()
    audit.log("termix", "ip_umgestellt", actor=user["username"], label=connection["label"], name=entry["name"])
    if _entry_tab_from(form):
        return _entry_back(entry_id, _entry_tab_from(form), msg="Auf Domainnamen umgestellt")
    return redirect(f"/termix/{connection_id}/browse?msg=umgestellt:{entry['name']}")


# --- Dockhand (Container-Übernahme als Dienst, kein Abgleich) --------------

@app.get("/dockhand")
def dockhand_list(request: Request) -> HTMLResponse:
    require_user(request)
    connections = models.list_dockhand_connections()
    return render(request, "dockhand.html", connections=connections, kpis=kpis.dockhand(connections),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.get("/dockhand/new")
def dockhand_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "dockhand_form.html", connection=None, error=None)


@app.post("/dockhand/new")
async def dockhand_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    label = str(form.get("label", "")).strip()
    url = str(form.get("url", "")).strip().rstrip("/")
    secret_plain = str(form.get("secret", ""))
    verify_tls = 1 if form.get("verify_tls") == "on" else 0

    if not label or not url or not secret_plain:
        return render(request, "dockhand_form.html", connection=None,
                      error="Bezeichnung, Adresse und API-Token sind Pflicht.")

    connection_id = models.create_dockhand_connection(
        label=label, url=url, secret=settings.encrypt_secret(secret_plain),
        verify_tls=verify_tls, enabled=1,
    )
    audit.log("dockhand", "verbindung_angelegt", actor=user["username"], label=label)
    return redirect(f"/dockhand/{connection_id}?msg=neu_angelegt")


@app.get("/dockhand/{connection_id}")
def dockhand_edit_form(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_dockhand_connection(connection_id)
    if not connection:
        return redirect("/dockhand")
    return render(request, "dockhand_form.html", connection=connection, error=None,
                  msg=request.query_params.get("msg"))


@app.post("/dockhand/{connection_id}")
async def dockhand_edit_submit(request: Request, connection_id: int) -> HTMLResponse:
    user = require_user(request)
    connection = models.get_dockhand_connection(connection_id)
    if not connection:
        return redirect("/dockhand")
    form = await request.form()
    fields = dict(
        label=str(form.get("label", "")).strip(),
        url=str(form.get("url", "")).strip().rstrip("/"),
        verify_tls=1 if form.get("verify_tls") == "on" else 0,
        enabled=1 if form.get("enabled") == "on" else 0,
    )
    secret_plain = str(form.get("secret", ""))
    if secret_plain:
        fields["secret"] = settings.encrypt_secret(secret_plain)

    models.update_dockhand_connection(connection_id, **fields)
    audit.log("dockhand", "verbindung_geaendert", actor=user["username"], label=fields["label"])
    return redirect(f"/dockhand/{connection_id}?msg=gespeichert")


@app.post("/dockhand/{connection_id}/delete")
def dockhand_delete(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = models.get_dockhand_connection(connection_id)
    if connection:
        models.delete_dockhand_connection(connection_id)
        audit.log("dockhand", "verbindung_geloescht", actor=user["username"], label=connection["label"])
    return redirect("/dockhand?msg=geloescht")


@app.post("/dockhand/{connection_id}/test")
def dockhand_test(request: Request, connection_id: int) -> RedirectResponse:
    require_user(request)
    connection = models.get_dockhand_connection(connection_id)
    if not connection:
        return redirect("/dockhand")
    client = build_dockhand_client(connection)
    try:
        ok, message = client.test_connection()
    finally:
        client.close()
    audit.log("dockhand", "erreichbarkeitspruefung", label=connection["label"], ok=ok)
    key = "msg" if ok else "error"
    return redirect(f"/dockhand/{connection_id}?{key}={message}")


def _dockhand_owners(skip: Optional[int] = None):
    return update_status.container_owners(skip=skip)


@app.get("/dockhand/{connection_id}/browse")
def dockhand_browse(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_dockhand_connection(connection_id)
    if not connection:
        return redirect("/dockhand")
    client = build_dockhand_client(connection)
    error = None
    groups: dict[str, list[dict]] = {}
    try:
        owners = _dockhand_owners()
        progress.phase(f"Dockhand „{connection['label']}“: Umgebungen lesen")
        environments = client.list_environments()
        progress.plan(len(environments))
        for env in environments:
            progress.phase(f"Umgebung „{env.get('name')}“: Container und ihre veröffentlichten Ports lesen")
            env_address = env.get("host") or env.get("publicIp") or ""
            rows = []
            for container in client.list_containers(env["id"]):
                port = None
                try:
                    port = first_published_port(client.inspect_container(container["id"], env["id"]))
                except DockhandError:
                    port = None
                rows.append({
                    "container": container,
                    "address": env_address,
                    "port": port,
                    "environment_id": env["id"], "name": update_status.container_name(container),
                    "already_adopted": bool(owners(connection_id, env["id"], container)),
                })
            groups[env["name"]] = rows
            progress.tick()
    except DockhandError as exc:
        error = str(exc)
    finally:
        client.close()
    return render(request, "dockhand_browse.html", connection=connection, groups=groups, error=error,
                  msg=request.query_params.get("msg"))


# --- Topologie ---------------------------------------------------------------

@app.get("/topology")
def topology_page(request: Request) -> HTMLResponse:
    require_user(request)
    network_enabled = bool(models.list_sources(kind="unifi", enabled_only=True))
    view = "network" if network_enabled and request.query_params.get("view") == "network" else "services"
    return render(request, "topology.html",
                  kuma_enabled=bool(models.list_uptimekuma_connections(enabled_only=True)),
                  network_enabled=network_enabled, view=view,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.get("/topology/data")
def topology_data(request: Request, view: str = "services") -> dict:
    require_user(request)
    update_status.ensure_loaded()
    entries = models.list_entries()
    unifi_sources = models.list_sources(kind="unifi", enabled_only=True)
    net, warnings = None, []
    if unifi_sources:
        snaps, warnings = network.snapshots(unifi_sources)
        net = network.Network(snaps) if snaps else None

    hosts_by_ip: dict[str, dict] = {}
    for e in entries:
        if e["type"] == "host":
            hosts_by_ip.setdefault(e["target_address"], e)

    nodes: list[dict] = []
    edges: list[dict] = []
    virtual_hosts: dict[str, str] = {}
    kuma_connections = models.list_uptimekuma_connections(enabled_only=True)
    kuma_map, _ = uptimekuma.statuses(kuma_connections) if kuma_connections else ({}, [])

    def kuma_fields(entry: dict, title: str) -> tuple[Optional[int], str, Optional[dict]]:
        kuma = _kuma_status_for(entry, kuma_map) if kuma_connections else None
        if not kuma:
            return None, title, None
        line = f"Uptime Kuma: {kuma['label']}" + (f" · {kuma['detail']}" if kuma.get("detail") else "")
        card = {"label": kuma["label"], "variant": kuma["variant"], "detail": kuma.get("detail") or "",
                "url": kuma.get("monitor_url"), "certWarning": bool(kuma.get("cert_warning")),
                "certDays": kuma.get("cert_days")}
        return kuma["status"], f"{title}\n{line}", card
    proxmox_nodes: dict[str, str] = {}
    proxmox_source_labels: dict[int, str] = {}

    for e in entries:
        if e["type"] != "host":
            continue
        update_count = update_status.host_update_count(e)
        docker_updates = update_status.host_container_updates(e)
        container_count = docker_updates["count"] if docker_updates else None
        title = f"Maschine · {e['target_address']}" + (f"\n{e['note']}" if e["note"] else "")
        if update_count:
            title += f"\n⚠ {update_count} Paket-Update(s) verfügbar"
        if container_count:
            title += f"\n⚠ {container_count} Container-Update(s) verfügbar"
        kuma_status, title, kuma_card = kuma_fields(e, title)
        nodes.append({
            "id": f"entry-{e['id']}",
            "label": e["name"],
            "group": "host" if e["enabled"] else "disabled",
            "kind": "host",
            "title": title,
            "entry_id": e["id"],
            "hasUpdate": bool(update_count or container_count),
            "kumaStatus": kuma_status,
            "external": bool(e.get("external")),
            "address": e["target_address"], "note": e["note"] or "", "enabled": bool(e["enabled"]),
            "updateCount": update_count, "kuma": kuma_card,
            "containerUpdates": container_count,
            "containerNames": [c["name"] for c in docker_updates["containers"]] if docker_updates else [],
            "docker": bool(docker_updates or _entry_options_dict(e).get("docker_connection_id")),
            "uplink": net.uplink_info(e["target_address"], e["name"]) if net else None,
        })

        opts = _entry_options_dict(e)
        proxmox_source_id = opts.get("proxmox_source_id")
        proxmox_node = opts.get("proxmox_node")
        if proxmox_source_id and proxmox_node:
            if proxmox_source_id not in proxmox_source_labels:
                source = models.get_source(proxmox_source_id)
                proxmox_source_labels[proxmox_source_id] = source["label"] if source else f"Quelle {proxmox_source_id}"
            source_label = proxmox_source_labels[proxmox_source_id]
            node_key = f"{proxmox_source_id}:{proxmox_node}"
            if node_key not in proxmox_nodes:
                pid = f"proxmox-{len(proxmox_nodes)}"
                proxmox_nodes[node_key] = pid
                node_dict = {
                    "id": pid, "label": proxmox_node, "group": "proxmox", "kind": "proxmox",
                    "title": f"Proxmox-Node · {source_label}", "source": source_label,
                }
                nodes.append(node_dict)
            edges.append({"from": f"entry-{e['id']}", "to": proxmox_nodes[node_key]})

    for e in entries:
        if e["type"] != "service":
            continue
        release = github.state(e)
        has_update = bool(update_status.service_has_update(e)) or bool(release and release["has_update"])
        detail = f"Dienst · {e['scheme']}://{e['target_address']}:{e['target_port']}"
        if has_update:
            detail += "\n⚠ Update verfügbar" + (f": {release['latest']} auf GitHub" if release and release["has_update"] else "")
        detail += f"\n{e['note']}" if e["note"] else ""
        kuma_status, detail, kuma_card = kuma_fields(e, detail)
        nodes.append({
            "id": f"entry-{e['id']}",
            "label": e["name"],
            "group": "service" if e["enabled"] else "disabled",
            "kind": "service",
            "title": detail,
            "entry_id": e["id"],
            "hasUpdate": has_update,
            "kumaStatus": kuma_status,
            "external": bool(e.get("external")),
            "address": e["target_address"], "port": e["target_port"], "scheme": e["scheme"],
            "note": e["note"] or "", "enabled": bool(e["enabled"]),
            "openUrl": _entry_url(e), "kuma": kuma_card,
            "updateKnown": update_status.service_has_update(e) is not None or bool(release and release["latest"]),
        })

        if not e["target_address"]:
            continue  # externer Dienst ohne bekannte Maschine — steht für sich
        host_entry = hosts_by_ip.get(e["target_address"])
        if host_entry:
            target_id = f"entry-{host_entry['id']}"
        else:
            ip = e["target_address"]
            if ip not in virtual_hosts:
                vid = f"virtual-{len(virtual_hosts)}"
                virtual_hosts[ip] = vid
                nodes.append({
                    "id": vid, "label": ip, "group": "unmanaged", "kind": "unmanaged",
                    "title": f"{ip}\nkein eigener Host-Eintrag",
                })
            target_id = virtual_hosts[ip]

        edges.append({"from": f"entry-{e['id']}", "to": target_id})

    # Ein Proxmox-Node steckt dort, wo die Mehrheit seiner Maschinen steckt.
    if net:
        by_node: dict[str, list[dict]] = {}
        node_by_id = {n["id"]: n for n in nodes}
        for edge in edges:
            child, parent = node_by_id.get(edge["from"]), node_by_id.get(edge["to"])
            if child and parent and parent["kind"] == "proxmox" and child.get("uplink"):
                by_node.setdefault(parent["id"], []).append(child["uplink"])
        for node_id, ups in by_node.items():
            wired = [u for u in ups if u["wired"]]
            if wired:
                best = max(set((u["device_mac"], u["port"], u["device"]) for u in wired),
                           key=lambda k: sum(1 for u in wired if (u["device_mac"], u["port"]) == k[:2]))
                node_by_id[node_id]["uplink"] = {"device": best[2], "device_mac": best[0], "port": best[1],
                                                 "wired": True, "via": None}

    extra = {"warnings": warnings} if warnings else {}
    if view == "network" and net:
        hosts = [n for n in nodes if n["kind"] == "host"]
        placed = [n for n in hosts if n.get("uplink")]
        labels: dict[str, dict[int, list[str]]] = {}
        host_edges = []
        for n in placed:
            up = n["uplink"]
            if up["port"]:
                labels.setdefault(up["device_mac"], {}).setdefault(up["port"], []).append(n["label"])
            host_edges.append({"from": n["id"], "to": f"net-{up['device_mac']}", "parentPort": up["port"],
                               "via": up["via"], "wireless": not up["wired"],
                               "speed": net.port_speed(up["device_mac"], up["port"])})
        device_nodes, device_edges = net.device_nodes(labels)
        unmatched = [n["label"] for n in hosts if not n.get("uplink")]
        return {"nodes": device_nodes + placed, "edges": device_edges + host_edges,
                "unmatched": unmatched, **extra}

    return {"nodes": nodes, "edges": edges, **extra}


# --- Maschine einrichten: Docker und Hawser per Ansible (app/setup_actions.py) ---

def _setup_entry(entry_id: int) -> Optional[dict]:
    entry = models.get_entry(entry_id)
    return entry if entry and entry["type"] == "host" else None


def _setup_context(entry: dict, action: str) -> dict:
    opts = _entry_options_dict(entry)
    connections = models.list_dockhand_connections(enabled_only=True)
    linked = None
    if opts.get("docker_connection_id"):
        connection = models.get_dockhand_connection(int(opts["docker_connection_id"]))
        linked = {"connection": connection, "environment_id": opts.get("docker_environment_id")} if connection else None
    default = setup_actions.default_credential()
    lxc, lxc_error = setup_actions.find_lxc(entry) if action == "rootssh" else (None, None)
    return dict(entry=entry, action=action, info=setup_actions.ACTIONS[action], playbook=setup_actions.describe(action),
                lxc=lxc, lxc_error=lxc_error,
                key_credentials=[c for c in models.list_ansible_credentials() if c["kind"] == "ssh_key"],
                credentials=models.list_ansible_credentials(), selected_credential=default["id"] if default else None,
                connections=connections, linked=linked, default_name=entry["name"].split(".")[0],
                hawser_port=setup_actions.HAWSER_PORT, edge_urls={c["id"]: setup_actions.edge_url(c) for c in connections})


@app.get("/entries/{entry_id}/setup/{action}")
def entry_setup_form(request: Request, entry_id: int, action: str) -> HTMLResponse:
    require_user(request)
    entry = _setup_entry(entry_id)
    if not entry or action not in setup_actions.ACTIONS:
        return redirect("/?error=Nur für Maschinen verfügbar.")
    return render(request, "entry_setup.html", **_setup_context(entry, action),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.post("/entries/{entry_id}/setup/{action}")
async def entry_setup_submit(request: Request, entry_id: int, action: str) -> HTMLResponse:
    user = require_user(request)
    entry = _setup_entry(entry_id)
    if not entry or action not in setup_actions.ACTIONS:
        return redirect("/?error=Nur für Maschinen verfügbar.")
    form = await request.form()
    raw = str(form.get("credential_id") or "")
    credential = models.get_ansible_credential(int(raw)) if raw.isdigit() else None
    install = action != "hawser" or form.get("install") == "on"

    def again(error: str) -> HTMLResponse:
        return render(request, "entry_setup.html", **_setup_context(entry, action), error=error)

    if install and not credential:
        return again("Bitte SSH-Zugangsdaten wählen.")
    if action != "hawser":
        extra, hosts = None, None
        if action == "sudo":
            extra = {"hub_sudo_nopasswd": form.get("nopasswd") == "on"}
        elif action == "sshkey":
            raw_key = str(form.get("key_credential_id") or "")
            key = models.get_ansible_credential(int(raw_key)) if raw_key.isdigit() else None
            if not key or key["kind"] != "ssh_key" or not key.get("public_key"):
                return again("Bitte Zugangsdaten der Art „SSH-Schlüssel“ wählen, deren Schlüssel hinterlegt werden soll.")
            target_user = str(form.get("key_user") or "").strip() or key["username"]
            extra = {"hub_public_key": key["public_key"], "hub_key_user": target_user}
        elif action == "rootssh":
            lxc, lxc_error = setup_actions.find_lxc(entry)
            if not lxc:
                return again(lxc_error or "Kein LXC-Container gefunden.")
            if lxc["type"] != "lxc":
                return again("Die Maschine ist eine VM, kein LXC-Container — das geht nur bei LXC.")
            extra = {"hub_vmid": lxc["vmid"], "hub_root_ssh": "disable" if form.get("mode") == "disable" else "enable"}
            hosts = [setup_actions.node_host(lxc)]
        try:
            run_id = setup_actions.start(action, entry, credential, user["username"], extra_vars=extra, hosts=hosts,
                                         check_mode=form.get("check_mode") == "on")
        except (setup_actions.SetupError, ansible.AnsibleError) as exc:
            return again(str(exc))
        audit.log("ansible", "einrichtung_gestartet", actor=user["username"], aktion=setup_actions.ACTIONS[action]["label"],
                  maschine=entry["name"], lauf=run_id, **({"modus": extra["hub_root_ssh"]} if action == "rootssh" else {}))
        return redirect(f"/ansible/runs/{run_id}")

    raw = str(form.get("connection_id") or "")
    connection = models.get_dockhand_connection(int(raw)) if raw.isdigit() else None
    mode = "edge" if form.get("mode") == "edge" else "standard"
    name = str(form.get("name") or "").strip()
    port_raw = str(form.get("port") or "").strip()
    port = int(port_raw) if port_raw.isdigit() and 0 < int(port_raw) < 65536 else setup_actions.HAWSER_PORT
    host = str(form.get("host") or entry.get("target_address") or entry["name"]).strip()
    if not connection:
        return again("Bitte eine Dockhand-Verbindung wählen.")
    if not name:
        return again("Bitte einen Namen für das Environment angeben.")
    given_token = str(form.get("token") or "").strip() or None
    if not install and not given_token:
        return again("Ohne Installation bitte das Token des schon laufenden Hawser angeben.")
    try:
        environment, token = setup_actions.create_hawser_environment(
            connection, name=name, mode=mode, host=host, port=port, token=given_token)
    except setup_actions.SetupError as exc:
        return again(str(exc))
    opts = _entry_options_dict(entry)
    opts.update(docker_connection_id=connection["id"], docker_environment_id=int(environment["id"]))
    models.update_entry(entry["id"], options=opts)
    audit.log("dockhand", "hawser_environment_angelegt", actor=user["username"], maschine=entry["name"],
              verbindung=connection["label"], environment=name, modus=mode)
    if not install:
        return redirect(f"/entries/{entry['id']}/setup/hawser?" + urlencode(
            {"msg": f"Environment „{name}“ in Dockhand angelegt und mit der Maschine verknüpft."}))
    extra = {"hawser_token": token, "hawser_mode": mode, "hawser_port": port, "hawser_agent_name": name}
    if mode == "edge":
        extra["hawser_server_url"] = setup_actions.edge_url(connection)
    try:
        run_id = setup_actions.start("hawser", models.get_entry(entry["id"]), credential, user["username"], extra_vars=extra)
    except (setup_actions.SetupError, ansible.AnsibleError) as exc:
        return again(f"Environment angelegt, aber das Playbook ließ sich nicht starten: {exc}")
    audit.log("ansible", "hawser_installation_gestartet", actor=user["username"], maschine=entry["name"], lauf=run_id)
    return redirect(f"/ansible/runs/{run_id}")


@app.post("/entries/{entry_id}/setup/hawser/test")
def entry_setup_test(request: Request, entry_id: int) -> RedirectResponse:
    require_user(request)
    entry = _setup_entry(entry_id)
    opts = _entry_options_dict(entry) if entry else {}
    connection = models.get_dockhand_connection(int(opts["docker_connection_id"])) if opts.get("docker_connection_id") else None
    if not entry or not connection or not opts.get("docker_environment_id"):
        return redirect(f"/entries/{entry_id}/setup/hawser?error=Die Maschine ist mit keinem Dockhand-Environment verknüpft.")
    ok, message = setup_actions.test_environment(connection, int(opts["docker_environment_id"]))
    return redirect(f"/entries/{entry_id}/setup/hawser?" + urlencode({"msg" if ok else "error": message}))


@app.post("/ansible/setup-playbooks")
async def ansible_setup_playbooks(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    allowed = {c["value"] for c in setup_actions.playbook_choices()}
    for action, info in setup_actions.ACTIONS.items():
        value = str(form.get(action) or "")
        if value in allowed and value != settings.get(info["setting"]):
            audit.log("ansible", "einrichtungs_playbook_geaendert", actor=user["username"], aktion=info["label"],
                      alt=settings.get(info["setting"]), neu=value)
            settings.set(info["setting"], value)
    raw = str(form.get("credential_id") or "")
    settings.set("setup_credential_id", raw if raw.isdigit() else "")
    return redirect("/ansible/playbooks?msg=Einrichtungs-Playbooks gespeichert.")


@app.post("/ansible/setup-playbooks/copy")
async def ansible_setup_playbook_copy(request: Request) -> RedirectResponse:
    """Eingebautes Einrichtungs-Playbook als Vorlage in eine Quelle kopieren
    (Commit nach GitLab) und künftig dieses verwenden."""
    user = require_user(request)
    form = await request.form()
    action = str(form.get("action") or "")
    raw = str(form.get("repo") or "")
    repo = models.get_ansible_repo(int(raw)) if raw.isdigit() else None
    if action not in setup_actions.ACTIONS or not repo:
        return redirect("/ansible/playbooks?error=Quelle oder Aktion fehlt.")
    builtin = setup_actions.ACTIONS[action]["builtin"]
    path = f"playbooks/{builtin}"
    try:
        content = ansible.resolve_builtin(ansible.BUILTIN_PREFIX + builtin).read_text(encoding="utf-8")
        commit = ansible.save_playbook(repo, path, content, author=user["username"], create=True,
                                       message=f"Vorlage aus Homelab Hub: {builtin}")
    except ansible.AnsibleError as exc:
        return redirect("/ansible/playbooks?" + urlencode({"error": str(exc)}))
    settings.set(setup_actions.ACTIONS[action]["setting"], f"{repo['id']}:{path}")
    audit.log("ansible", "playbook_angelegt", actor=user["username"], quelle=repo["label"], playbook=path, commit=commit)
    return redirect("/ansible/playbooks/edit?" + urlencode(
        {"repo": repo["id"], "path": path, "msg": f"Vorlage nach GitLab kopiert (Commit {commit}) und als "
                                                  f"„{setup_actions.ACTIONS[action]['label']}“ festgelegt."}))


# --- Home Assistant: app/routes/homeassistant.py ---
app.include_router(homeassistant_routes.router)


# --- Backup-Überwachung: app/routes/backup.py ---
app.include_router(backup_routes.router)


# --- IP-Adressen: app/routes/ipam.py ---
app.include_router(ipam_routes.router)


# --- Läufe des Abgleichs und das Protokoll: app/routes/runs.py ---
app.include_router(runs_routes.router)


# --- Pi-hole: app/routes/pihole.py ---
app.include_router(pihole_routes.router)


# --- Einstellungen, Zugang, Selbsttest und die Sicherung des Hubs: app/routes/settings.py ---
app.include_router(settings_routes.router)


# --- Übernahme vorhandener Einträge der Ziele und der Fremdbestand (Logik: app/routes/adopt.py ---
app.include_router(adopt_routes.router)


# --- Ansible: app/routes/ansible.py ---
app.include_router(ansible_routes.router)


# --- iOS-Widgets über Scriptable: app/routes/widgets.py ---
app.include_router(widget_routes.router)
app.include_router(whatsnew_routes.router)
app.include_router(pushover_routes.router)
app.include_router(device_routes.router)
app.include_router(snapshot_routes.router)
app.include_router(lxc_routes.router)
app.include_router(mcp_routes.router)
app.include_router(notification_routes.router)
# --- Datei-Backup, Dockhand-Backup, Historie der Sicherungsläufe: app/routes/file_backup.py, dockhand_backup.py ---
app.include_router(file_backup_routes.router)
app.include_router(dockhand_backup_routes.router)


# --- Uptime Kuma (Monitore anlegen, Status anzeigen) -------------------------
#
# Wie die anderen Integrationen: eigene Tabelle, kein Teil von reconcile.py.
# Gelesen wird der Status über /metrics (Zwischenspeicher 60 s, siehe
# app/uptimekuma.py), geschrieben — Monitore anlegen — nur per Klick über
# Socket.IO. Die Verknüpfung Eintrag ↔ Monitor steht in entries.options
# (kuma_connection_id, kuma_monitor_id).

def _kuma_connection_or_none(connection_id: int) -> Optional[dict]:
    return models.get_uptimekuma_connection(connection_id)


def _kuma_form_fields(form) -> dict:
    return dict(
        label=str(form.get("label", "")).strip(),
        url=str(form.get("url", "")).strip().rstrip("/"),
        username=str(form.get("username", "")).strip(),
        verify_tls=1 if form.get("verify_tls") == "on" else 0,
    )


@app.get("/uptimekuma")
def uptimekuma_list(request: Request) -> HTMLResponse:
    require_user(request)
    connections = models.list_uptimekuma_connections()
    return render(request, "uptimekuma.html", connections=connections, kpis=kpis.uptimekuma_cards(connections),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.get("/uptimekuma/new")
def uptimekuma_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "uptimekuma_form.html", connection=None, error=None)


@app.post("/uptimekuma/new")
async def uptimekuma_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    fields = _kuma_form_fields(form)
    password = str(form.get("secret", ""))
    api_key = str(form.get("api_key", "")).strip()
    if not fields["label"] or not fields["url"]:
        return render(request, "uptimekuma_form.html", connection=None,
                      error="Bezeichnung und Adresse sind Pflicht.")
    if not api_key and not (fields["username"] and password):
        return render(request, "uptimekuma_form.html", connection=None,
                      error="Bitte einen API-Key oder Benutzername und Passwort angeben (oder beides).")
    connection_id = models.create_uptimekuma_connection(
        **fields, secret=settings.encrypt_secret(password) if password else "",
        api_key=settings.encrypt_secret(api_key) if api_key else None, enabled=1,
    )
    audit.log("uptimekuma", "verbindung_angelegt", actor=user["username"], label=fields["label"])
    return redirect(f"/uptimekuma/{connection_id}?msg=neu_angelegt")


@app.get("/uptimekuma/{connection_id}")
def uptimekuma_edit_form(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = _kuma_connection_or_none(connection_id)
    if not connection:
        return redirect("/uptimekuma")
    return render(request, "uptimekuma_form.html", connection=connection,
                  error=request.query_params.get("error"), msg=request.query_params.get("msg"))


@app.post("/uptimekuma/{connection_id}")
async def uptimekuma_edit_submit(request: Request, connection_id: int) -> HTMLResponse:
    user = require_user(request)
    if not _kuma_connection_or_none(connection_id):
        return redirect("/uptimekuma")
    form = await request.form()
    fields = _kuma_form_fields(form)
    fields["enabled"] = 1 if form.get("enabled") == "on" else 0
    password = str(form.get("secret", ""))
    if form.get("clear_secret") == "on":
        fields["secret"] = ""
    elif password:
        fields["secret"] = settings.encrypt_secret(password)
    api_key = str(form.get("api_key", "")).strip()
    if form.get("clear_api_key") == "on":
        fields["api_key"] = None
    elif api_key:
        fields["api_key"] = settings.encrypt_secret(api_key)
    models.update_uptimekuma_connection(connection_id, **fields)
    uptimekuma.clear_cache(connection_id)
    audit.log("uptimekuma", "verbindung_geaendert", actor=user["username"], label=fields["label"])
    return redirect(f"/uptimekuma/{connection_id}?msg=gespeichert")


@app.post("/uptimekuma/{connection_id}/delete")
def uptimekuma_delete(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = _kuma_connection_or_none(connection_id)
    if connection:
        models.delete_uptimekuma_connection(connection_id)
        uptimekuma.clear_cache(connection_id)
        audit.log("uptimekuma", "verbindung_geloescht", actor=user["username"], label=connection["label"])
    return redirect("/uptimekuma?msg=geloescht")


@app.post("/uptimekuma/{connection_id}/test")
def uptimekuma_test(request: Request, connection_id: int) -> RedirectResponse:
    """Prüft beide Wege getrennt — /metrics (Status) und Socket.IO
    (Monitorliste, Anlegen) —, weil sie unterschiedlich authentifizieren."""
    require_user(request)
    connection = _kuma_connection_or_none(connection_id)
    if not connection:
        return redirect("/uptimekuma")
    client = build_uptimekuma_client(connection)
    results, ok = [], True
    try:
        metrics = client.fetch_metrics()
        results.append(f"Status (/metrics): ok, {len(metrics)} aktive Monitore")
    except UptimeKumaError as exc:
        ok = False
        results.append(f"Status (/metrics): {exc}")
    if not connection["username"] or not connection["secret"]:
        client.close()
        results.append("Anmeldung: keine Zugangsdaten hinterlegt — Status und Vergleich gehen, "
                       "Monitore anlegen nicht")
    else:
        try:
            with client.session() as session:
                results.append(f"Anmeldung (Socket.IO): ok, {len(session.monitors)} Monitore")
        except UptimeKumaError as exc:
            ok = False
            results.append(f"Anmeldung (Socket.IO): {exc}")
        finally:
            client.close()
    uptimekuma.clear_cache(connection_id)
    audit.log("uptimekuma", "erreichbarkeitspruefung", label=connection["label"], ok=ok)
    key = "msg" if ok else "error"
    return redirect(f"/uptimekuma/{connection_id}?{key}=" + " — ".join(results))


def _kuma_links() -> dict[tuple[int, int], dict]:
    """(connection_id, monitor_id) → verknüpfter Eintrag."""
    links = {}
    for entry in models.list_entries():
        opts = _entry_options_dict(entry)
        if opts.get("kuma_connection_id") and opts.get("kuma_monitor_id"):
            links[(int(opts["kuma_connection_id"]), int(opts["kuma_monitor_id"]))] = entry
    return links


def _kuma_status_for(entry: dict, status_map: dict) -> Optional[dict]:
    """Anzeigefertiger Uptime-Kuma-Status eines Eintrags, `None` ohne
    Verknüpfung."""
    opts = _entry_options_dict(entry)
    connection_id, monitor_id = opts.get("kuma_connection_id"), opts.get("kuma_monitor_id")
    if not connection_id or not monitor_id:
        return None
    connection = models.get_uptimekuma_connection(int(connection_id))
    if not connection or not connection["enabled"]:
        return None
    if uptimekuma.connection_error(connection["id"]):
        return {"label": "nicht abrufbar", "variant": "neutral", "status": None,
                "detail": uptimekuma.connection_error(connection["id"]), "cert_warning": False,
                "monitor_url": None, "monitor_name": None}
    info = status_map.get((int(connection_id), int(monitor_id)))
    described = uptimekuma.describe_status(info)
    described["monitor_url"] = (f"{connection['url'].rstrip('/')}/dashboard/{monitor_id}"
                                if connection else None)
    described["monitor_name"] = info.get("name") if info else None
    return described


def _entry_kuma_status(entry: dict) -> Optional[dict]:
    opts = _entry_options_dict(entry)
    connection_id = opts.get("kuma_connection_id")
    if not connection_id:
        return None
    connection = models.get_uptimekuma_connection(int(connection_id))
    if not connection or not connection["enabled"]:
        return None
    status_map, _ = uptimekuma.statuses([connection])
    return _kuma_status_for(entry, status_map)


def _set_kuma_link(entry: dict, connection_id: Optional[int], monitor_id: Optional[int]) -> None:
    opts = _entry_options_dict(entry)
    opts.pop("kuma_connection_id", None)
    opts.pop("kuma_monitor_id", None)
    if connection_id and monitor_id:
        opts["kuma_connection_id"] = int(connection_id)
        opts["kuma_monitor_id"] = int(monitor_id)
    models.update_entry(entry["id"], options=opts or None)


@app.get("/uptimekuma/{connection_id}/browse")
def uptimekuma_browse(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = _kuma_connection_or_none(connection_id)
    if not connection:
        return redirect("/uptimekuma")
    client = build_uptimekuma_client(connection)
    error = login_error = None
    monitors: dict[int, dict] = {}
    groups: list[dict] = []
    try:
        with client.session() as session:
            monitors = session.monitors
            groups = session.groups()
    except UptimeKumaError as exc:
        login_error = str(exc)
    finally:
        client.close()
    status_map, status_errors = uptimekuma.statuses([connection])
    if login_error:
        # Ohne Anmeldung (z.B. nur API-Key) trägt /metrics die aktiven Monitore
        # samt URL/Host — genug zum Vergleichen, Verknüpfen und Übernehmen.
        metrics = {mid: info for (cid, mid), info in status_map.items() if cid == connection_id}
        if metrics or not status_errors:
            monitors = uptimekuma.monitors_from_metrics(metrics)
        else:
            error = login_error

    entries = [e for e in models.list_entries() if e["enabled"]]
    links = _kuma_links()
    linked_monitor_ids = {mid for (cid, mid) in links if cid == connection_id}
    entry_rows, suggested_monitor_ids = [], set()
    for entry in entries:
        opts = _entry_options_dict(entry)
        linked_cid, linked_mid = opts.get("kuma_connection_id"), opts.get("kuma_monitor_id")
        if linked_cid and linked_mid:
            state = "linked" if int(linked_cid) == connection_id else "other"
            monitor = monitors.get(int(linked_mid)) if state == "linked" else None
            entry_rows.append({"entry": entry, "state": state, "monitor": monitor, "monitor_id": linked_mid,
                               "missing": state == "linked" and not error and monitor is None,
                               "status": _kuma_status_for(entry, status_map) if state == "linked" else None})
            continue
        candidates = [m for mid, m in monitors.items()
                      if mid not in linked_monitor_ids and m.get("type") != "group"]
        match = next((m for m in candidates if uptimekuma.match_entry(m, [entry])), None)
        if match:
            suggested_monitor_ids.add(int(match["id"]))
        match_status = (uptimekuma.describe_status(status_map.get((connection_id, int(match["id"]))))
                        if match and match.get("active") else None)
        entry_rows.append({"entry": entry, "state": "suggested" if match else "none",
                           "monitor": match, "status": match_status,
                           "default": uptimekuma.default_monitor_for(entry)})

    unknown = []
    for monitor_id, monitor in sorted(monitors.items(), key=lambda kv: (kv[1].get("name") or "").lower()):
        if monitor.get("type") == "group" or monitor_id in linked_monitor_ids or monitor_id in suggested_monitor_ids:
            continue
        target = uptimekuma.monitor_target(monitor)
        is_http = monitor.get("type") in uptimekuma.HTTP_TYPES
        external_link = None
        if target:
            parsed = urlparse(monitor.get("url") or "") if is_http else None
            ext_name = target if not _is_ip_address(target) else _suggest_short_name(monitor.get("name") or target)
            external_link = (
                f"/entries/new?type={'service' if is_http else 'host'}&external=1&name={quote(ext_name)}"
                + (f"&scheme={quote(parsed.scheme or 'https')}&port={parsed.port or ''}" if parsed else "")
                + (f"&address={quote(target)}" if _is_ip_address(target) else "")
                + f"&note={quote('Uptime Kuma ' + connection['label'] + ': ' + str(monitor.get('name')))}"
                + f"&kuma_connection_id={connection_id}&kuma_monitor_id={monitor_id}")
        unknown.append({
            "monitor": monitor, "target": target, "external_link": external_link,
            "entry_type": "service" if is_http else "host",
            "short_name": _suggest_short_name(target.split(".")[0] if target and not _is_ip_address(target)
                                              else monitor.get("name") or ""),
            "address": target if _is_ip_address(target) else "",
            "status": uptimekuma.describe_status(status_map.get((connection_id, monitor_id)))
                      if monitor.get("active") else None,
        })
    type_order = {"service": 0, "host": 1}
    entry_rows.sort(key=lambda r: (["suggested", "none", "linked", "other"].index(r["state"]),
                                   type_order.get(r["entry"]["type"], 2), r["entry"]["name"]))
    return render(request, "uptimekuma_browse.html", connection=connection, entry_rows=entry_rows,
                  unknown=unknown, groups=groups, kuma_url=connection["url"].rstrip("/"),
                  can_create=login_error is None, login_error=login_error if not error else None,
                  error=error or request.query_params.get("error"), status_errors=status_errors,
                  msg=request.query_params.get("msg"))


@app.post("/uptimekuma/{connection_id}/link")
async def uptimekuma_link(request: Request, connection_id: int) -> RedirectResponse:
    """Verknüpft Einträge mit vorgeschlagenen Monitoren (einzeln oder alle
    Vorschläge auf einmal: Felder `link` = "<entry_id>:<monitor_id>")."""
    user = require_user(request)
    if not _kuma_connection_or_none(connection_id):
        return redirect("/uptimekuma")
    form = await request.form()
    count = 0
    for value in form.getlist("link"):
        try:
            entry_id, monitor_id = (int(x) for x in str(value).split(":", 1))
        except ValueError:
            continue
        entry = models.get_entry(entry_id)
        if entry:
            _set_kuma_link(entry, connection_id, monitor_id)
            count += 1
    audit.log("uptimekuma", "monitore_verknuepft", actor=user["username"], anzahl=count)
    uptimekuma.clear_cache(connection_id)
    return redirect(f"/uptimekuma/{connection_id}/browse?msg=verknuepft:{count}")


@app.post("/entries/{entry_id}/kuma/unlink")
async def entry_kuma_unlink(request: Request, entry_id: int) -> RedirectResponse:
    user = require_user(request)
    entry = models.get_entry(entry_id)
    if not entry:
        return redirect("/")
    form = await request.form()
    _set_kuma_link(entry, None, None)
    audit.log("uptimekuma", "verknuepfung_geloest", actor=user["username"], eintrag=entry["name"])
    if _entry_tab_from(form):
        return _entry_back(entry_id, _entry_tab_from(form), msg="Verknüpfung gelöst")
    next_path = request.query_params.get("next") or f"/entries/{entry_id}"
    return redirect(f"{next_path}?msg=verknuepfung_geloest")


def _kuma_payload_for(entry: dict, form, groups_allowed: set, default_notifications: list[int]) -> dict:
    kind = str(form.get("kind", "")) or uptimekuma.default_monitor_for(entry)["type"]
    default = uptimekuma.default_monitor_for(entry)
    parent = str(form.get("parent", "")).strip()
    parent_id = int(parent) if parent.isdigit() and int(parent) in groups_allowed else None
    try:
        interval = int(str(form.get("interval", "") or 60))
    except ValueError:
        interval = 60
    port_raw = str(form.get("port", "")).strip()
    return uptimekuma.build_monitor_payload(
        kind, name=str(form.get("name", "")).strip() or default["name"],
        url=str(form.get("url", "")).strip() or default["url"] or f"http://{entry['name']}",
        hostname=str(form.get("hostname", "")).strip() or entry["name"],
        port=int(port_raw) if port_raw.isdigit() else entry.get("target_port"),
        interval=interval, parent=parent_id, notification_ids=default_notifications,
        description=f"Angelegt von Homelab Hub (Eintrag {entry['name']})",
    )


@app.get("/uptimekuma/{connection_id}/create")
def uptimekuma_create_form(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = _kuma_connection_or_none(connection_id)
    entry = models.get_entry(int(request.query_params.get("entry_id", 0) or 0))
    if not connection or not entry:
        return redirect(f"/uptimekuma/{connection_id}/browse" if connection else "/uptimekuma")
    client = build_uptimekuma_client(connection)
    groups, notifications, error = [], [], None
    try:
        with client.session() as session:
            groups = session.groups()
            notifications = session.notifications
    except UptimeKumaError as exc:
        error = str(exc)
    finally:
        client.close()
    return render(request, "uptimekuma_create.html", connection=connection, entry=entry,
                  default=uptimekuma.default_monitor_for(entry), groups=groups,
                  default_notifications=[n for n in notifications if n.get("isDefault") in (True, 1, "1")],
                  error=error, entry_tab=_entry_tab_from(request.query_params))


@app.post("/uptimekuma/{connection_id}/create")
async def uptimekuma_create_submit(request: Request, connection_id: int) -> RedirectResponse:
    """Legt einen oder mehrere Monitore an: einzeln aus dem Formular
    (`entry_id` + Felder) oder als Sammelaktion von der Vergleichsseite
    (`entry_ids`, mit den Vorgaben je Eintragsart)."""
    user = require_user(request)
    connection = _kuma_connection_or_none(connection_id)
    if not connection:
        return redirect("/uptimekuma")
    form = await request.form()
    single = str(form.get("entry_id", "")).strip()
    entry_ids = [int(single)] if single.isdigit() else [int(v) for v in form.getlist("entry_ids") if str(v).isdigit()]
    entries = [e for e in (models.get_entry(i) for i in entry_ids) if e]
    if not entries:
        return redirect(f"/uptimekuma/{connection_id}/browse?error=Keine Einträge ausgewählt.")

    client = build_uptimekuma_client(connection)
    created, failures = [], []
    try:
        with client.session() as session:
            groups_allowed = {int(g["id"]) for g in session.groups()}
            notifications = session.default_notification_ids()
            for entry in entries:
                # Die Sammelaktion nutzt nur die gemeinsamen Felder (Gruppe, Intervall).
                entry_form = form if single else {"parent": form.get("parent", ""), "interval": form.get("interval", "")}
                try:
                    payload = _kuma_payload_for(entry, entry_form, groups_allowed, notifications)
                    monitor_id = session.add_monitor(payload)
                except (UptimeKumaError, ValueError) as exc:
                    failures.append(f"{entry['name']}: {exc}")
                    continue
                _set_kuma_link(entry, connection_id, monitor_id)
                created.append(entry["name"])
    except UptimeKumaError as exc:
        failures.append(str(exc))
    finally:
        client.close()
    uptimekuma.clear_cache(connection_id)
    audit.log("uptimekuma", "monitore_angelegt", actor=user["username"], label=connection["label"],
              angelegt=created, fehler=failures)
    if single and _entry_tab_from(form):
        return _entry_back(entries[0]["id"], _entry_tab_from(form),
                           msg=f"Monitor angelegt" if created else None, error="; ".join(failures) or None)
    target = f"/entries/{entries[0]['id']}" if single and created else f"/uptimekuma/{connection_id}/browse"
    if failures:
        return redirect(f"{target}?error=" + "; ".join(failures) + (f" (angelegt: {len(created)})" if created else ""))
    return redirect(f"{target}?msg=monitore_angelegt:{len(created)}")


@app.post("/uptimekuma-status/refresh")
def uptimekuma_refresh(request: Request) -> RedirectResponse:
    require_user(request)
    uptimekuma.clear_cache()
    return redirect(request.query_params.get("next") or "/")


# --- Dashy (Einträge aufs Dashboard, Konfiguration einlesen) -----------------
#
# Wie die anderen Integrationen: eigene Tabelle, kein automatischer Abgleich.
# Homelab Hub erkennt seine Einträge auf dem Dashboard an der URL (Dashy
# verwirft item-IDs beim Speichern, siehe app/dashy.py) und schreibt nur auf
# ausdrücklichen Klick — je Aktion genau einmal, weil Dashy bei jedem
# Schreiben die ganze Datei neu serialisiert und eine Sicherung anlegt.

def _dashy_form_fields(form) -> dict:
    return dict(
        label=str(form.get("label", "")).strip(),
        url=str(form.get("url", "")).strip().rstrip("/"),
        username=str(form.get("username", "")).strip(),
        verify_tls=1 if form.get("verify_tls") == "on" else 0,
    )


@app.get("/dashy")
def dashy_list(request: Request) -> HTMLResponse:
    require_user(request)
    connections = models.list_dashy_connections()
    return render(request, "dashy.html", connections=connections, backups=models.dashy_backup_summary(),
                  kpis=kpis.dashy(connections, format_datetime),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.get("/dashy/new")
def dashy_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "dashy_form.html", connection=None, error=None)


@app.post("/dashy/new")
async def dashy_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    fields = _dashy_form_fields(form)
    if not fields["label"] or not fields["url"]:
        return render(request, "dashy_form.html", connection=None, error="Bezeichnung und Adresse sind Pflicht.")
    token = str(form.get("secret", "")).strip()
    password = str(form.get("password", ""))
    connection_id = models.create_dashy_connection(
        **fields, secret=settings.encrypt_secret(token) if token else "",
        password=settings.encrypt_secret(password) if password else "", enabled=1,
    )
    audit.log("dashy", "verbindung_angelegt", actor=user["username"], label=fields["label"])
    return redirect(f"/dashy/{connection_id}?msg=neu_angelegt")


@app.get("/dashy/{connection_id}")
def dashy_edit_form(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    return render(request, "dashy_form.html", connection=connection,
                  error=request.query_params.get("error"), msg=request.query_params.get("msg"))


@app.post("/dashy/{connection_id}")
async def dashy_edit_submit(request: Request, connection_id: int) -> HTMLResponse:
    user = require_user(request)
    if not models.get_dashy_connection(connection_id):
        return redirect("/dashy")
    form = await request.form()
    fields = _dashy_form_fields(form)
    fields["enabled"] = 1 if form.get("enabled") == "on" else 0
    for key, clear in (("secret", "clear_secret"), ("password", "clear_password")):
        value = str(form.get(key, "")).strip() if key == "secret" else str(form.get(key, ""))
        if form.get(clear) == "on":
            fields[key] = ""
        elif value:
            fields[key] = settings.encrypt_secret(value)
    models.update_dashy_connection(connection_id, **fields)
    audit.log("dashy", "verbindung_geaendert", actor=user["username"], label=fields["label"])
    return redirect(f"/dashy/{connection_id}?msg=gespeichert")


@app.post("/dashy/{connection_id}/delete")
def dashy_delete(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if connection:
        models.delete_dashy_connection(connection_id)
        audit.log("dashy", "verbindung_geloescht", actor=user["username"], label=connection["label"])
    return redirect("/dashy?msg=geloescht")


@app.post("/dashy/{connection_id}/test")
def dashy_test(request: Request, connection_id: int) -> RedirectResponse:
    require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    client = build_dashy_client(connection)
    try:
        board = client.read_dashboard()
        sections = sum(len(p["sections"]) for p in board["pages"])
        items = sum(len(sec.get("items") or []) for p in board["pages"] for sec in p["sections"])
        ok, message = True, (f"ok — {len(board['pages'])} Seite(n), {sections} Sektion(en), "
                             f"{items} Einträge")
    except DashyError as exc:
        ok, message = False, str(exc)
    finally:
        client.close()
    audit.log("dashy", "erreichbarkeitspruefung", label=connection["label"], ok=ok)
    return redirect(f"/dashy/{connection_id}?{'msg' if ok else 'error'}={message}")


# --- Dashy: Sicherungen der Konfiguration (app/dashy_backup.py) ------------------

def _dashy_backups_back(connection_id: int, msg: Optional[str] = None, error: Optional[str] = None) -> RedirectResponse:
    query = urlencode({k: v for k, v in (("msg", msg), ("error", error)) if v})
    return redirect(f"/dashy/{connection_id}/backups" + (f"?{query}" if query else ""))


def _dashy_backup_for(connection_id: int, backup_id: int) -> tuple[Optional[dict], Optional[dict]]:
    """Verbindung und Sicherung — die Sicherung muss zu dieser Verbindung gehören oder verwaist sein
    (dann lässt sie sich in jede Verbindung zurückspielen)."""
    connection = models.get_dashy_connection(connection_id)
    backup = models.get_dashy_backup(backup_id)
    if backup and backup["connection_id"] not in (None, connection_id):
        backup = None
    return connection, backup


@app.get("/dashy/{connection_id}/backups")
def dashy_backups(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    return render(request, "dashy_backups.html", connection=connection,
                  backups=models.list_dashy_backups(connection_id), orphans=models.list_dashy_backups(None),
                  triggers=dashy_backup.TRIGGERS, values=settings.all_effective(),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@app.post("/dashy/{connection_id}/backups")
async def dashy_backup_create(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    form = await request.form()
    try:
        result = dashy_backup.create(connection, "manual", str(form.get("note") or ""), actor=user["username"])
    except DashyError as exc:
        return _dashy_backups_back(connection_id, error=str(exc))
    info = result["stats"]
    return _dashy_backups_back(connection_id, msg=f"Sicherung angelegt: {info['files']} Datei(en), "
                                                    f"{info['sections']} Sektion(en), {info['items']} Einträge.")


@app.post("/dashy/{connection_id}/backups/settings")
async def dashy_backup_settings(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    before = settings.all_effective()
    for key, low in (("dashy_backup_hours", 0), ("dashy_backup_keep", 1)):
        try:
            settings.set(key, str(max(low, int(str(form.get(key) or "").strip()))))
        except ValueError:
            return _dashy_backups_back(connection_id, error="Bitte ganze Zahlen eintragen.")
    after = settings.all_effective()
    for key in ("dashy_backup_hours", "dashy_backup_keep"):
        if before.get(key) != after.get(key):
            audit.log("settings", "einstellung_geaendert", actor=user["username"], schluessel=key,
                      alt=before.get(key), neu=after.get(key))
    scheduler.reschedule_dashy_backup()
    return _dashy_backups_back(connection_id, msg="Einstellungen gespeichert.")


@app.post("/dashy/{connection_id}/backups/upload")
async def dashy_backup_upload(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    form = await request.form()
    upload = form.get("file")
    if not upload or not hasattr(upload, "read") or not upload.filename:
        return _dashy_backups_back(connection_id, error="Bitte eine Datei auswählen.")
    data = await upload.read(dashy_backup.MAX_UPLOAD_BYTES + 1)
    try:
        files, meta = dashy_backup.from_upload(data, upload.filename)
    except dashy_backup.BackupError as exc:
        return _dashy_backups_back(connection_id, error=str(exc))
    origin = f"hochgeladen: {upload.filename}"
    if meta.get("created_at"):
        origin += f" — Stand vom {str(meta['created_at'])[:16].replace('T', ' ')}"
        if meta.get("connection"):
            origin += f" aus „{meta['connection']}“"
    backup_id = dashy_backup.store(connection, files, "upload", origin)
    audit.log("dashy", "sicherung_hochgeladen", actor=user["username"], label=connection["label"],
              datei=upload.filename, dateien=len(files))
    return redirect(f"/dashy/{connection_id}/backups/{backup_id}/restore?" + urlencode(
        {"msg": "Sicherung eingelesen. Noch ist nichts in Dashy geändert — hier steht, was das Zurückspielen täte."}))


@app.get("/dashy/{connection_id}/backups/{backup_id}/download")
def dashy_backup_download(request: Request, connection_id: int, backup_id: int) -> Response:
    require_user(request)
    connection, backup = _dashy_backup_for(connection_id, backup_id)
    if not connection or not backup:
        return redirect("/dashy")
    try:
        data = dashy_backup.to_zip(backup)
    except ValueError as exc:
        return _dashy_backups_back(connection_id, error=str(exc))
    return Response(data, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{dashy_backup.download_name(backup)}"',
        "Cache-Control": "no-store"})


@app.get("/dashy/{connection_id}/backups/{backup_id}/restore")
def dashy_backup_restore_form(request: Request, connection_id: int, backup_id: int) -> HTMLResponse:
    """Vorschau: was das Zurückspielen täte (Vergleich mit dem aktuellen Stand in Dashy)."""
    require_user(request)
    connection, backup = _dashy_backup_for(connection_id, backup_id)
    if not connection or not backup:
        return redirect(f"/dashy/{connection_id}/backups" if connection else "/dashy")
    rows, error = [], request.query_params.get("error")
    try:
        files = dashy_backup.files_of(backup)
        client = build_dashy_client(connection)
        try:
            rows = dashy_backup.compare(files, dashy_backup.snapshot(client))
        finally:
            client.close()
    except (DashyError, ValueError) as exc:
        error = str(exc)
    return render(request, "dashy_restore.html", connection=connection, backup=backup, rows=rows,
                  triggers=dashy_backup.TRIGGERS, main_file=dashy.MAIN_FILE,
                  todo=[r for r in rows if r["state"] in ("changed", "new")],
                  msg=request.query_params.get("msg"), error=error)


@app.post("/dashy/{connection_id}/backups/{backup_id}/restore")
def dashy_backup_restore(request: Request, connection_id: int, backup_id: int) -> RedirectResponse:
    user = require_user(request)
    connection, backup = _dashy_backup_for(connection_id, backup_id)
    if not connection or not backup:
        return redirect(f"/dashy/{connection_id}/backups" if connection else "/dashy")
    try:
        result = dashy_backup.restore(connection, backup, actor=user["username"])
    except (DashyError, dashy_backup.BackupError, ValueError) as exc:
        return _dashy_backups_back(connection_id, error=str(exc))
    if not result["written"]:
        return _dashy_backups_back(connection_id, msg="Dashy entspricht bereits dieser Sicherung — nichts geschrieben.")
    return _dashy_backups_back(connection_id, msg="Zurückgespielt: " + ", ".join(result["written"])
                               + ". Der Stand davor liegt als eigene Sicherung vor. In Dashy die Seite neu laden.")


@app.post("/dashy/{connection_id}/backups/{backup_id}/delete")
def dashy_backup_delete(request: Request, connection_id: int, backup_id: int) -> RedirectResponse:
    user = require_user(request)
    connection, backup = _dashy_backup_for(connection_id, backup_id)
    if connection and backup:
        models.delete_dashy_backup(backup_id)
        audit.log("dashy", "sicherung_geloescht", actor=user["username"], label=backup["connection_label"],
                  vom=backup["created_at"])
    return _dashy_backups_back(connection_id, msg="Sicherung gelöscht." if backup else None)


def _dashy_targets(board: dict, current: Optional[tuple[str, int]] = None) -> list[dict]:
    """Auswahl „wohin“: bestehende Sektionen, neue Sektion je Seite, neue Seite.
    `value` ist JSON, damit Sektionsnamen beliebige Zeichen enthalten dürfen.
    `current` = (Datei, Sektion) wird vorausgewählt."""
    groups = []
    for page in board["pages"]:
        if not page["editable"]:
            continue
        options = [{"label": (sec.get("name") or f"Sektion {i + 1}") + f" ({len(sec.get('items') or [])})",
                    "value": json.dumps({"mode": "section", "file": page["file"], "index": i,
                                         "name": sec.get("name")}),
                    "selected": current == (page["file"], i)}
                   for i, sec in enumerate(page["sections"])]
        options.append({"label": "＋ neue Sektion …",
                        "value": json.dumps({"mode": "new_section", "file": page["file"]})})
        groups.append({"page": page["name"], "options": options})
    return groups


def _parse_dashy_target(form) -> tuple[Optional[dict], Optional[str]]:
    try:
        target = json.loads(str(form.get("target", "")))
    except ValueError:
        return None, "Bitte ein Ziel auf dem Dashboard auswählen."
    if not isinstance(target, dict):
        return None, "Bitte ein Ziel auf dem Dashboard auswählen."
    new_section = str(form.get("new_section", "")).strip()
    if target.get("mode") in ("new_section", "new_page"):
        if not new_section:
            return None, "Bitte einen Namen für die neue Sektion angeben."
        target["section"] = new_section
    if target.get("mode") == "new_page":
        page = str(form.get("new_page", "")).strip()
        if not page:
            return None, "Bitte einen Namen für die neue Seite angeben."
        target["page"] = page
    return target, None


def _entry_ip_description(entry: dict) -> str:
    """IP-Adresse (bei Diensten mit Port) als Beschreibung für Dashy, z.B.
    „10.1.2.5:3000“. Leer, wenn der Eintrag keine eigene Adresse hat."""
    address = str(entry.get("target_address") or "").strip()
    if not address or address.lower() == entry["name"].lower():
        return ""
    port = entry.get("target_port") if entry["type"] == "service" else None
    return f"{address}:{port}" if port else address


def _dashy_item_for(entry: dict, form, single: bool) -> dict:
    url = (str(form.get("item_url", "")).strip() if single else "") or _entry_url(entry) or f"https://{entry['name']}"
    icon_mode = str(form.get("icon_mode", "favicon"))
    icon = str(form.get("icon", "")).strip() if single and icon_mode == "custom" else dashy.icon_for(icon_mode, entry["name"])
    return dashy.build_item(
        title=(str(form.get("title", "")).strip() if single else "") or dashy.default_title(entry["name"]),
        url=url, icon=icon or "favicon",
        # Ohne eigenes Beschreibungsfeld (Sammelaktion, Schnell-Hinzufügen) die IP-Adresse.
        description=(str(form.get("description", "")).strip() if single and "description" in form
                     else _entry_ip_description(entry)),
        status_check=form.get("status_check") == "on",
        # Interne HTTPS-Dienste laufen oft mit eigenem Zertifikat — Dashys Status-Check soll daran nicht scheitern.
        allow_insecure=url.startswith("https://") and not entry.get("external"),
    )


# --- Dashy: Einträge und Sektionen bearbeiten ------------------------------------

DASHY_OPEN_MODES = [("newtab", "neuer Tab"), ("sametab", "gleicher Tab"), ("modal", "Popup im Dashboard"),
                    ("workspace", "Arbeitsbereich")]


def _dashy_back(connection_id: int, form_or_query, msg: Optional[str] = None, error: Optional[str] = None) -> RedirectResponse:
    """Zurück zur Herkunft: Reiter „Dashy“ am Eintrag oder die Dashboard-Seite."""
    tab, entry_id = _entry_tab_from(form_or_query), str(form_or_query.get("entry_id") or "")
    if tab and entry_id.isdigit():
        return _entry_back(int(entry_id), tab, msg=msg, error=error)
    query = urlencode({k: v for k, v in (("msg", msg), ("error", error)) if v})
    return redirect(f"/dashy/{connection_id}/browse" + (f"?{query}" if query else "") + "#dashboard")


def _int_param(source, key: str) -> Optional[int]:
    raw = str(source.get(key) or "")
    return int(raw) if raw.lstrip("-").isdigit() else None


@app.get("/dashy/{connection_id}/item")
def dashy_item_form(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    q = request.query_params
    filename, s_index, i_index = str(q.get("file") or ""), _int_param(q, "section"), _int_param(q, "item")
    client = build_dashy_client(connection)
    try:
        board = client.read_dashboard()
    except DashyError as exc:
        return _dashy_back(connection_id, q, error=str(exc))
    finally:
        client.close()
    page = next((p for p in board["pages"] if p["file"] == filename and p["editable"]), None)
    try:
        section = page["sections"][s_index]
        item = section["items"][i_index]
    except (TypeError, IndexError, KeyError):
        return _dashy_back(connection_id, q, error="Eintrag nicht gefunden — Dashboard neu einlesen.")
    entry = dashy.match_item(str(item.get("url") or ""), models.list_entries())
    back = (f"/entries/{q.get('entry_id')}#{_entry_tab_from(q)}" if _entry_tab_from(q) and str(q.get("entry_id") or "").isdigit()
            else f"/dashy/{connection_id}/browse#dashboard")
    icon_choices = ["favicon", "favicon-local", "generative"]
    if entry:
        icon_choices.insert(0, dashy.icon_for("hl", entry["name"]))
    return render(request, "dashy_item.html", connection=connection, page=page, section=section, item=item,
                  file=filename, section_index=s_index, item_index=i_index, entry=entry,
                  ip_description=_entry_ip_description(entry) if entry else "",
                  targets=_dashy_targets(board, current=(filename, s_index)), open_modes=DASHY_OPEN_MODES,
                  icon_choices=icon_choices, back=back, entry_tab=_entry_tab_from(q), entry_id=q.get("entry_id") or "",
                  error=q.get("error"))


@app.post("/dashy/{connection_id}/item")
async def dashy_item_submit(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    form = await request.form()
    filename, s_index, i_index = str(form.get("file") or ""), _int_param(form, "section_index"), _int_param(form, "item_index")
    original_url = str(form.get("original_url") or "")
    title, url = str(form.get("title") or "").strip(), str(form.get("url") or "").strip()
    if s_index is None or i_index is None or not title or not url:
        return _dashy_back(connection_id, form, error="Titel und URL dürfen nicht leer sein.")
    target, problem = _parse_dashy_target(form)
    if problem:
        return _dashy_back(connection_id, form, error=problem)
    status_check = form.get("status_check") == "on"
    open_in = str(form.get("open_in") or "newtab")
    fields = {
        "title": title, "url": url,
        "icon": str(form.get("icon") or "").strip() or "favicon",
        "description": str(form.get("description") or "").strip() or None,
        "target": open_in if open_in in {m for m, _ in DASHY_OPEN_MODES} else "newtab",
        "statusCheck": True if status_check else None,
    }
    if not status_check:
        fields["statusCheckAllowInsecure"] = None
    elif form.get("status_insecure") == "on":
        fields["statusCheckAllowInsecure"] = True
    else:
        fields["statusCheckAllowInsecure"] = None
    client = build_dashy_client(connection)
    try:
        where = client.update_item(filename, s_index, i_index, original_url, fields, target)
    except (DashyError, ValueError) as exc:
        return _dashy_back(connection_id, form, error=str(exc))
    finally:
        client.close()
    audit.log("dashy", "eintrag_geaendert", actor=user["username"], label=connection["label"], titel=title, url=url, ziel=where)
    return _dashy_back(connection_id, form, msg=f"„{title}“ gespeichert — {where}")


@app.post("/dashy/{connection_id}/section")
async def dashy_section_submit(request: Request, connection_id: int) -> RedirectResponse:
    """Sektion bearbeiten/verschieben/löschen (`action` = edit/up/down/delete)
    oder neu anlegen (`action` = add)."""
    user = require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    form = await request.form()
    action, filename = str(form.get("action") or ""), str(form.get("file") or "")
    name = str(form.get("name") or "").strip()
    client = build_dashy_client(connection)
    try:
        if action == "add":
            if not name:
                return _dashy_back(connection_id, form, error="Bitte einen Namen für die neue Sektion angeben.")
            section = {"name": name, "items": []}
            if str(form.get("icon") or "").strip():
                section["icon"] = str(form.get("icon")).strip()
            client.add_section(filename, section)
            message = f"Sektion „{name}“ angelegt"
        else:
            index = _int_param(form, "index")
            if index is None:
                return _dashy_back(connection_id, form, error="Sektion nicht angegeben.")
            expected = str(form.get("expected_name") or "")
            fields = {"name": name, "icon": str(form.get("icon") or "").strip(),
                      "collapsed": form.get("collapsed") == "on"} if action == "edit" else None
            if action == "edit" and not name:
                return _dashy_back(connection_id, form, error="Der Name darf nicht leer sein.")
            client.change_section(filename, index, expected, action, fields)
            message = {"edit": f"Sektion „{name}“ gespeichert", "up": "Sektion nach oben verschoben",
                       "down": "Sektion nach unten verschoben", "delete": f"Sektion „{expected}“ gelöscht"}.get(action, "ok")
    except (DashyError, ValueError) as exc:
        return _dashy_back(connection_id, form, error=str(exc))
    finally:
        client.close()
    audit.log("dashy", "sektion_" + action, actor=user["username"], label=connection["label"], datei=filename,
              sektion=name or form.get("expected_name"))
    return _dashy_back(connection_id, form, msg=message)


@app.post("/dashy/{connection_id}/describe")
async def dashy_describe_submit(request: Request, connection_id: int) -> RedirectResponse:
    """Für alle zugeordneten Einträge ohne Beschreibung die IP-Adresse als
    Beschreibung eintragen — ein Schreibzugriff je Datei."""
    user = require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    entries = models.list_entries()
    client = build_dashy_client(connection)
    changed = 0
    try:
        board = client.read_dashboard()
        for page in board["pages"]:
            if not page["editable"]:
                continue
            todo = {}
            for s_index, section in enumerate(page["sections"]):
                for i_index, item in enumerate(section.get("items") or []):
                    entry = dashy.match_item(str(item.get("url") or ""), entries)
                    text = _entry_ip_description(entry) if entry else ""
                    if text and not item.get("description"):
                        todo[(s_index, i_index, str(item.get("url") or ""))] = text
            if todo:
                changed += client.set_descriptions(page["file"], todo)
    except DashyError as exc:
        return _dashy_back(connection_id, {}, error=str(exc))
    finally:
        client.close()
    audit.log("dashy", "beschreibungen_ergaenzt", actor=user["username"], label=connection["label"], anzahl=changed)
    return _dashy_back(connection_id, {}, msg=f"IP-Adresse bei {changed} Eintrag/Einträgen als Beschreibung eingetragen")


@app.get("/dashy/{connection_id}/browse")
def dashy_browse(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    client = build_dashy_client(connection)
    board, error = None, None
    try:
        board = client.read_dashboard()
    except DashyError as exc:
        error = str(exc)
    finally:
        client.close()

    entries = [e for e in models.list_entries() if e["enabled"]]
    present: dict[int, list[str]] = {}
    pages = []
    zone = settings.get("managed_zone").strip(".")
    for page in (board or {}).get("pages", []):
        sections = []
        for s_index, section in enumerate(page["sections"]):
            items = []
            for i_index, item in enumerate(section.get("items") or []):
                url = str(item.get("url") or "")
                entry = dashy.match_item(url, entries)
                host, port = dashy.item_target(url)
                row = {"item": item, "entry": entry, "index": i_index, "host": host, "port": port,
                       "ip": _entry_ip_description(entry) if entry else ""}
                if entry:
                    present.setdefault(entry["id"], []).append(f"{page['name']} › {section.get('name')}")
                elif host:
                    parsed = urlparse(url)
                    short, in_zone = _decompose_name("service", host) if zone else (host, False)
                    is_ip = _is_ip_address(host)
                    # Fremde Domains (github.com …) nur als extern — ein Proxy Host dafür ergibt keinen Sinn.
                    row["adopt_internal"] = None if not (in_zone or is_ip) else (
                        "/entries/new?type=service"
                        + "&name=" + quote(short if in_zone else _suggest_short_name(str(item.get("title") or host)))
                        + "&address=" + quote(host if is_ip else "")
                        + "&port=" + str(port or "") + "&scheme=" + quote(parsed.scheme or "http")
                        + "&note=" + quote(f"Dashy: {item.get('title') or host}"))
                    row["adopt_external"] = (
                        "/entries/new?type=service&external=1&name=" + quote(host)
                        + "&port=" + str(parsed.port or "") + "&scheme=" + quote(parsed.scheme or "https")
                        + "&note=" + quote(f"Dashy: {item.get('title') or host}"))
                items.append(row)
            sections.append({"name": section.get("name"), "index": s_index, "items": items,
                             "icon": section.get("icon") or "",
                             "collapsed": bool((section.get("displayData") or {}).get("collapsed"))})
        pages.append({**page, "sections": sections})

    missing = [e for e in entries if e["id"] not in present]
    missing.sort(key=lambda e: (e["type"] != "service", bool(e.get("external")), e["name"]))
    describable = sum(1 for p in pages if p["editable"] for sec in p["sections"] for r in sec["items"]
                      if r["ip"] and not r["item"].get("description"))
    return render(request, "dashy_browse.html", connection=connection, pages=pages, missing=missing,
                  describable=describable,
                  entry_urls={e["id"]: _entry_url(e) for e in missing},
                  targets=_dashy_targets(board) if board else [], dashy_url=connection["url"].rstrip("/"),
                  error=error or request.query_params.get("error"), msg=request.query_params.get("msg"))


@app.get("/dashy/{connection_id}/add")
def dashy_add_form(request: Request, connection_id: int) -> HTMLResponse:
    require_user(request)
    connection = models.get_dashy_connection(connection_id)
    entry = models.get_entry(int(request.query_params.get("entry_id", 0) or 0))
    if not connection or not entry:
        return redirect(f"/dashy/{connection_id}/browse" if connection else "/dashy")
    client = build_dashy_client(connection)
    board, error = None, None
    try:
        board = client.read_dashboard()
    except DashyError as exc:
        error = str(exc)
    finally:
        client.close()
    return render(request, "dashy_add.html", connection=connection, entry=entry,
                  default_url=_entry_url(entry) or f"https://{entry['name']}",
                  default_title=dashy.default_title(entry["name"]),
                  default_description=_entry_ip_description(entry),
                  hl_icon=dashy.icon_for("hl", entry["name"]),
                  targets=_dashy_targets(board) if board else [], error=error,
                  entry_tab=_entry_tab_from(request.query_params))


@app.post("/dashy/{connection_id}/add")
async def dashy_add_submit(request: Request, connection_id: int) -> RedirectResponse:
    """Einzeln (`entry_id` + Felder) oder als Sammelaktion (`entry_ids`) —
    in beiden Fällen genau ein Schreibzugriff auf Dashy."""
    user = require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    form = await request.form()
    single = str(form.get("entry_id", "")).strip()
    ids = [int(single)] if single.isdigit() else [int(v) for v in form.getlist("entry_ids") if str(v).isdigit()]
    entries = [e for e in (models.get_entry(i) for i in ids) if e]
    back = f"/dashy/{connection_id}/add?entry_id={single}" if single else f"/dashy/{connection_id}/browse"
    tab = _entry_tab_from(form) if single and entries else ""
    if not entries:
        return redirect(f"{back}{'&' if '?' in back else '?'}error=Keine Einträge ausgewählt.")
    target, problem = _parse_dashy_target(form)
    if problem:
        if tab:
            return _entry_back(entries[0]["id"], tab, error=problem)
        return redirect(f"{back}{'&' if '?' in back else '?'}error={problem}")
    items = [_dashy_item_for(e, form, bool(single)) for e in entries]
    client = build_dashy_client(connection)
    try:
        where = client.add_items(target, items)
    except (DashyError, ValueError) as exc:
        if tab:
            return _entry_back(entries[0]["id"], tab, error=str(exc))
        return redirect(f"{back}{'&' if '?' in back else '?'}error={exc}")
    finally:
        client.close()
    audit.log("dashy", "eintraege_hinzugefuegt", actor=user["username"], label=connection["label"],
              ziel=where, eintraege=[e["name"] for e in entries])
    if tab:
        return _entry_back(entries[0]["id"], tab, msg=f"In Dashy hinzugefügt: {where}")
    return redirect(f"/dashy/{connection_id}/browse?msg=hinzugefuegt:{len(items)}:{where}")


@app.post("/dashy/{connection_id}/remove")
async def dashy_remove(request: Request, connection_id: int) -> RedirectResponse:
    user = require_user(request)
    connection = models.get_dashy_connection(connection_id)
    if not connection:
        return redirect("/dashy")
    form = await request.form()
    tab, entry_id = _entry_tab_from(form), str(form.get("entry_id") or "")
    to_entry = tab and entry_id.isdigit()
    client = build_dashy_client(connection)
    try:
        client.remove_item(str(form.get("file", "")), int(str(form.get("section_index", -1))),
                           int(str(form.get("item_index", -1))), str(form.get("url", "")))
    except (DashyError, ValueError) as exc:
        if to_entry:
            return _entry_back(int(entry_id), tab, error=str(exc))
        return redirect(f"/dashy/{connection_id}/browse?error={exc}")
    finally:
        client.close()
    audit.log("dashy", "eintrag_entfernt", actor=user["username"], label=connection["label"],
              datei=form.get("file"), url=form.get("url"))
    if to_entry:
        return _entry_back(int(entry_id), tab, msg="Aus Dashy entfernt")
    return redirect(f"/dashy/{connection_id}/browse?msg=entfernt")
