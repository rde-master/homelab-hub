"""Dockhand-Backups aus dem Hub steuern: Konfigurationen mit Zeitplan des Hubs, Ziele samt
Wartung, Snapshots (durchsuchen, vergleichen, löschen) und Wiederherstellung
(Logik: app/dockhand_backup.py, Historie: app/backup_runs.py)."""
from __future__ import annotations

import json
from typing import Any, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, Response

from app import ansible, audit, backup_runs, dockhand_backup, models, scheduler
from app.dockhand import DockhandError
from app.dockhand_backup import DockhandBackupError, config_view, destination_view, snapshot_view
from app.web import redirect, render, require_user

router = APIRouter()
CRON_PRESETS = [("", "nur von Hand"), ("0 3 * * *", "täglich 03:00"), ("30 2 * * *", "täglich 02:30"),
                ("0 */6 * * *", "alle 6 Stunden"), ("0 3 * * 0", "sonntags 03:00"), ("0 4 1 * *", "monatlich am 1.")]


def _page(conn_id: int) -> str:
    return f"/backup/dockhand/{conn_id}"


def _back(path: str, msg: str = "", error: str = "", fragment: str = "") -> Response:
    params = {k: v for k, v in (("msg", msg), ("error", error)) if v}
    return redirect(path + (("&" if "?" in path else "?") + urlencode(params) if params else "") + (f"#{fragment}" if fragment else ""))


def _connection(conn_id: int) -> Optional[dict]:
    conn = models.get_dockhand_connection(conn_id)
    return conn if conn and conn["enabled"] else None


def _int(value: Any) -> Optional[int]:
    text = str(value or "").strip()
    return int(text) if text.lstrip("-").isdigit() else None


async def _call(conn_id: int, fn, *args, **kwargs) -> tuple[Any, Optional[str]]:
    """Dockhand-Aufruf im Thread-Pool; Fehler als Text."""
    def run() -> Any:
        _, client = dockhand_backup.client_for(conn_id)
        try:
            return fn(client, *args, **kwargs)
        finally:
            client.close()
    try:
        return await run_in_threadpool(run), None
    except (DockhandError, DockhandBackupError) as exc:
        return None, dockhand_backup.explain(exc)


# --- Übersicht ------------------------------------------------------------------------------

@router.get("/backup/dockhand")
def dockhand_index(request: Request) -> Response:
    require_user(request)
    conns = dockhand_backup.connections()
    if len(conns) == 1:
        return redirect(_page(conns[0]["id"]) + (f"?{request.url.query}" if request.url.query else ""))
    return render(request, "dockhand_backup.html", connections=conns, data=None, connection=None,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/backup/dockhand/{conn_id}")
async def dockhand_page(request: Request, conn_id: int) -> Response:
    require_user(request)
    if not _connection(conn_id):
        return redirect("/backup/dockhand?error=Dockhand-Verbindung nicht gefunden oder deaktiviert.")
    data = await run_in_threadpool(dockhand_backup.state, conn_id)
    for c in data["configs"]:
        c["next_run"] = scheduler.dockhand_backup_next_run(c["hub"]["id"]) if c.get("hub") else None
    runs = models.list_backup_runs(limit=15, kinds=backup_runs.DOCKHAND_KINDS, connection_id=conn_id)
    return render(request, "dockhand_backup.html", connections=dockhand_backup.connections(), data=data,
                  connection=data["connection"], runs=runs, tasks=dockhand_backup.TASKS,
                  retention_keys=dockhand_backup.RETENTION_KEYS, labels=backup_runs.STATUS_LABELS,
                  variants=backup_runs.STATUS_VARIANT, kind_labels=backup_runs.KIND_LABELS,
                  duration=backup_runs.duration_text,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


# --- Konfigurationen ---------------------------------------------------------------------------

async def _config_form(request: Request, conn_id: int, config: dict, error: Optional[str] = None) -> Response:
    data = await run_in_threadpool(dockhand_backup.state, conn_id)
    try:
        targets = await run_in_threadpool(dockhand_backup.targets, conn_id)
    except (DockhandError, DockhandBackupError):
        targets = []
    return render(request, "dockhand_backup_config_form.html", connection=data["connection"], config=config,
                  destinations=data["destinations"], environments=data["environments"], targets=targets,
                  retention_keys=dockhand_backup.RETENTION_KEYS, presets=CRON_PRESETS,
                  error=error or data["error"])


@router.get("/backup/dockhand/{conn_id}/configs/new")
async def config_new(request: Request, conn_id: int) -> Response:
    require_user(request)
    if not _connection(conn_id):
        return redirect("/backup/dockhand")
    config = {"id": None, "type": "stack", "target": "", "environment_id": None, "destination_id": None,
              "all_volumes": True, "volumes": [], "stop_before": False, "enabled": True,
              "retention": {"keepLast": 7, "keepDaily": 7, "keepWeekly": 4, "keepMonthly": 6, "keepYearly": None},
              "hub": {"cron": "0 3 * * *", "enabled": 1}, "tags": []}
    return await _config_form(request, conn_id, config)


@router.get("/backup/dockhand/{conn_id}/configs/{config_id}/edit")
async def config_edit(request: Request, conn_id: int, config_id: int) -> Response:
    require_user(request)
    raw, error = await _call(conn_id, lambda c: c.backup_config(config_id))
    if error:
        return _back(_page(conn_id), error=error)
    config = config_view(raw)
    config["hub"] = models.find_dockhand_backup_schedule(conn_id, config_id) or {"cron": "", "enabled": 1}
    return await _config_form(request, conn_id, config, request.query_params.get("error"))


def _retention(form) -> dict:
    out = {}
    for key, _ in dockhand_backup.RETENTION_KEYS:
        value = _int(form.get(key))
        if value is not None and value > 0:
            out[key] = value
    return out


@router.post("/backup/dockhand/{conn_id}/configs")
async def config_save(request: Request, conn_id: int) -> Response:
    user = require_user(request)
    form = await request.form()
    config_id = _int(form.get("id"))
    cron = " ".join(str(form.get("cron") or "").split())
    volumes = [v.strip() for v in str(form.get("volumes") or "").replace("\n", ",").split(",") if v.strip()]
    all_volumes = form.get("all_volumes") == "on" or not volumes
    body: dict = {
        "destinationId": _int(form.get("destination_id")),
        "enabled": form.get("enabled") == "on",
        "allVolumes": all_volumes,
        "selectedVolumes": [] if all_volumes else volumes,
        "stopBeforeBackup": form.get("stop_before") == "on",
        "schedule": "",          # Zeitplan liegt im Hub
        "retention": _retention(form),
        "tags": [t.strip() for t in str(form.get("tags") or "").split(",") if t.strip()],
    }
    target = str(form.get("target") or "").strip()
    kind = "stack" if form.get("type") == "stack" else "container"
    env_id = _int(form.get("environment_id"))
    preview = {"id": config_id, "type": kind, "target": target, "environment_id": env_id,
               "destination_id": body["destinationId"], "all_volumes": all_volumes, "volumes": volumes,
               "stop_before": body["stopBeforeBackup"], "enabled": body["enabled"], "retention": body["retention"],
               "tags": body["tags"], "hub": {"cron": cron, "enabled": 1 if form.get("hub_enabled") == "on" else 0}}
    problem = None
    if not body["destinationId"]:
        problem = "Bitte ein Ziel wählen (vorher unter „Ziele“ anlegen)."
    elif not config_id and (not target or env_id is None):
        problem = "Bitte Umgebung und Container bzw. Stack wählen."
    elif cron:
        problem = ansible.validate_cron(cron)
    if problem:
        return await _config_form(request, conn_id, preview, problem)

    if config_id:
        result, error = await _call(conn_id, lambda c: c.update_backup_config(config_id, **body))
    else:
        result, error = await _call(conn_id, lambda c: c.create_backup_config(
            targetName=target, type=kind, environmentId=env_id, **body))
    if error:
        return await _config_form(request, conn_id, preview, f"Dockhand: {error}")
    if not config_id:
        config_id = config_view(result or {})["id"]
    if config_id is None:
        return _back(_page(conn_id), error="Dockhand hat die Konfiguration angelegt, aber keine ID zurückgegeben — "
                                           "Zeitplan bitte über „bearbeiten“ setzen.")
    label = target or str(form.get("label") or f"Konfiguration {config_id}")
    try:
        await run_in_threadpool(dockhand_backup.save_schedule, conn_id, config_id, cron,
                                form.get("hub_enabled") == "on", label, user["username"])
    except (DockhandError, DockhandBackupError) as exc:
        return _back(_page(conn_id), error=f"Gespeichert, aber der Zeitplan: {dockhand_backup.explain(exc)}")
    scheduler.sync_backup_jobs()
    audit.log("backup", "dockhand_konfiguration_gespeichert", actor=user["username"], ziel=label,
              neu=not _int(form.get("id")))
    return _back(_page(conn_id), msg=f"Sicherung „{label}“ gespeichert.")


@router.post("/backup/dockhand/{conn_id}/configs/{config_id}/delete")
async def config_delete(request: Request, conn_id: int, config_id: int) -> Response:
    user = require_user(request)
    form = await request.form()
    delete_snapshots = form.get("delete_snapshots") == "on"
    result, error = await _call(conn_id, lambda c: c.delete_backup_config(config_id, delete_snapshots))
    if error:
        return _back(_page(conn_id), error=error)
    schedule = models.find_dockhand_backup_schedule(conn_id, config_id)
    if schedule:
        models.delete_dockhand_backup_schedule(schedule["id"])
        scheduler.sync_backup_jobs()
    audit.log("backup", "dockhand_konfiguration_geloescht", actor=user["username"], konfiguration=config_id,
              snapshots_geloescht=delete_snapshots, ergebnis=json.dumps(result)[:300] if result else None)
    return _back(_page(conn_id), msg="Konfiguration gelöscht" + (" samt Snapshots." if delete_snapshots else "; die Snapshots bleiben im Ziel."))


@router.post("/backup/dockhand/{conn_id}/configs/{config_id}/run")
async def config_run(request: Request, conn_id: int, config_id: int) -> Response:
    user = require_user(request)
    form = await request.form()
    label = str(form.get("label") or "").strip()
    if label and not models.find_dockhand_backup_schedule(conn_id, config_id):
        models.upsert_dockhand_backup_schedule(conn_id, config_id, cron="", enabled=1, label=label)
    run_id = dockhand_backup.start_backup(conn_id, config_id, "manual", user["username"])
    if run_id is None:
        return _back(_page(conn_id), error="Diese Sicherung läuft bereits.")
    audit.log("backup", "dockhand_backup_gestartet", actor=user["username"], konfiguration=label or config_id)
    return redirect(f"/backup/runs/{run_id}")


@router.post("/backup/dockhand/{conn_id}/configs/{config_id}/adopt")
async def config_adopt(request: Request, conn_id: int, config_id: int) -> Response:
    user = require_user(request)
    try:
        cron = await run_in_threadpool(dockhand_backup.adopt_schedule, conn_id, config_id, user["username"])
    except (DockhandError, DockhandBackupError) as exc:
        return _back(_page(conn_id), error=dockhand_backup.explain(exc))
    scheduler.sync_backup_jobs()
    return _back(_page(conn_id), msg=f"Zeitplan „{cron}“ übernommen — der Hub löst die Sicherung jetzt aus, Dockhand nicht mehr.")


# --- Ziele ----------------------------------------------------------------------------------

def _env_lines(text: str) -> dict:
    out = {}
    for line in str(text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip():
            out[key.strip()] = value.strip()
    return out


async def _destination_form(request: Request, conn_id: int, dest: dict, error: Optional[str] = None) -> Response:
    return render(request, "dockhand_backup_destination_form.html", connection=_connection(conn_id), dest=dest,
                  error=error)


@router.get("/backup/dockhand/{conn_id}/destinations/new")
async def destination_new(request: Request, conn_id: int) -> Response:
    require_user(request)
    if not _connection(conn_id):
        return redirect("/backup/dockhand")
    return await _destination_form(request, conn_id, {"id": None, "name": "", "repository": "", "raw": {}})


@router.get("/backup/dockhand/{conn_id}/destinations/{dest_id}/edit")
async def destination_edit(request: Request, conn_id: int, dest_id: int) -> Response:
    require_user(request)
    raw, error = await _call(conn_id, lambda c: c.backup_destination(dest_id))
    if error:
        return _back(_page(conn_id), error=error)
    return await _destination_form(request, conn_id, destination_view(raw))


@router.post("/backup/dockhand/{conn_id}/destinations")
async def destination_save(request: Request, conn_id: int) -> Response:
    user = require_user(request)
    form = await request.form()
    dest_id = _int(form.get("id"))
    body: dict = {"name": str(form.get("name") or "").strip(), "repository": str(form.get("repository") or "").strip()}
    for key, field in (("flags", "flags"), ("backupFlags", "backup_flags"), ("restoreFlags", "restore_flags"),
                       ("hostPath", "host_path")):
        value = str(form.get(field) or "").strip()
        if value or dest_id:
            body[key] = value
    for key, field in (("password", "password"), ("sshPrivateKey", "ssh_key"), ("sshKnownHosts", "known_hosts"),
                       ("cacert", "cacert")):
        value = str(form.get(field) or "").strip()
        if value:   # leer = unverändert lassen
            body[key] = value
    env = _env_lines(str(form.get("env_vars") or ""))
    if env:
        body["envVars"] = env
    preview = {"id": dest_id, "name": body["name"], "repository": body["repository"], "raw": body}
    if not body["name"] or not body["repository"]:
        return await _destination_form(request, conn_id, preview, "Bitte Name und Repository angeben.")
    if not dest_id and not body.get("password"):
        return await _destination_form(request, conn_id, preview,
                                       "Bitte ein Repository-Passwort angeben — ohne es lässt sich nichts wiederherstellen.")
    if dest_id:
        _, error = await _call(conn_id, lambda c: c.update_backup_destination(dest_id, **body))
    else:
        _, error = await _call(conn_id, lambda c: c.create_backup_destination(**body))
    if error:
        return await _destination_form(request, conn_id, preview, f"Dockhand: {error}")
    audit.log("backup", "dockhand_ziel_gespeichert", actor=user["username"], name=body["name"],
              repository=body["repository"], neu=not dest_id)
    return _back(_page(conn_id), msg=f"Ziel „{body['name']}“ gespeichert.", fragment="ziele")


@router.post("/backup/dockhand/{conn_id}/destinations/{dest_id}/delete")
async def destination_delete(request: Request, conn_id: int, dest_id: int) -> Response:
    user = require_user(request)
    _, error = await _call(conn_id, lambda c: c.delete_backup_destination(dest_id))
    if error:
        return _back(_page(conn_id), error=error, fragment="ziele")
    audit.log("backup", "dockhand_ziel_geloescht", actor=user["username"], ziel=dest_id)
    return _back(_page(conn_id), msg="Ziel aus Dockhand entfernt (das Repository selbst bleibt bestehen).", fragment="ziele")


@router.post("/backup/dockhand/{conn_id}/destinations/{dest_id}/test")
async def destination_test(request: Request, conn_id: int, dest_id: int) -> Response:
    require_user(request)
    result, error = await _call(conn_id, lambda c: c.test_backup_destination(dest_id))
    if error:
        return _back(_page(conn_id), error=error, fragment="ziele")
    status = str((result or {}).get("status") or ("success" if (result or {}).get("success") else "failed"))
    if status == "success":
        return _back(_page(conn_id), msg="Ziel erreichbar, Repository in Ordnung.", fragment="ziele")
    if status == "needs_init":
        return _back(_page(conn_id), error="Ziel erreichbar, aber das Repository ist noch nicht angelegt — „anlegen (init)“ klicken.", fragment="ziele")
    return _back(_page(conn_id), error=f"Ziel nicht in Ordnung: {(result or {}).get('error') or status}", fragment="ziele")


@router.post("/backup/dockhand/{conn_id}/destinations/{dest_id}/init")
async def destination_init(request: Request, conn_id: int, dest_id: int) -> Response:
    user = require_user(request)
    result, error = await _call(conn_id, lambda c: c.init_backup_destination(dest_id))
    if error or not (result or {}).get("success", True):
        return _back(_page(conn_id), error=error or str((result or {}).get("error")), fragment="ziele")
    audit.log("backup", "dockhand_ziel_initialisiert", actor=user["username"], ziel=dest_id)
    return _back(_page(conn_id), msg=str((result or {}).get("message") or "Repository angelegt."), fragment="ziele")


@router.post("/backup/dockhand/{conn_id}/destinations/{dest_id}/task")
async def destination_task(request: Request, conn_id: int, dest_id: int) -> Response:
    user = require_user(request)
    form = await request.form()
    task = str(form.get("task") or "")
    label = str(form.get("label") or f"Ziel {dest_id}")
    if task == "verify":
        subset = str(form.get("subset") or "5%").strip() or "5%"
        run_id = dockhand_backup.start_verify(conn_id, dest_id, subset, f"{label}: Daten prüfen ({subset})", user["username"])
    elif task in dockhand_backup.TASKS:
        run_id = dockhand_backup.start_task(conn_id, dest_id, task, label, user["username"])
    else:
        return _back(_page(conn_id), error="Unbekannte Aufgabe.", fragment="ziele")
    audit.log("backup", "dockhand_wartung_gestartet", actor=user["username"], ziel=label, aufgabe=task)
    return redirect(f"/backup/runs/{run_id}")


# --- Snapshots ---------------------------------------------------------------------------------

@router.get("/backup/dockhand/{conn_id}/snapshots")
async def snapshots_page(request: Request, conn_id: int) -> Response:
    require_user(request)
    connection = _connection(conn_id)
    if not connection:
        return redirect("/backup/dockhand")
    config_id = _int(request.query_params.get("config"))
    dest_id = _int(request.query_params.get("destination"))
    config = None
    if config_id is not None:
        raw, error = await _call(conn_id, lambda c: c.backup_config(config_id))
        if error:
            return _back(_page(conn_id), error=error)
        config = config_view(raw)
        dest_id = dest_id or config["destination_id"]
    if dest_id is None:
        return _back(_page(conn_id), error="Bitte eine Konfiguration oder ein Ziel wählen.")
    raw, error = await _call(conn_id, lambda c: c.backup_snapshots(config_id=config_id,
                                                                   destination_id=None if config_id else dest_id))
    snapshots = sorted((snapshot_view(s) for s in raw or [] if isinstance(s, dict)),
                       key=lambda s: s["time"] or "", reverse=True)
    dest_raw, _ = await _call(conn_id, lambda c: c.backup_destination(dest_id))
    return render(request, "dockhand_backup_snapshots.html", connection=connection, config=config,
                  destination=destination_view(dest_raw or {"id": dest_id}), snapshots=snapshots, error=error,
                  msg=request.query_params.get("msg"), page_error=request.query_params.get("error"))


@router.post("/backup/dockhand/{conn_id}/snapshots/delete")
async def snapshots_delete(request: Request, conn_id: int) -> Response:
    user = require_user(request)
    form = await request.form()
    dest_id = _int(form.get("destination_id"))
    ids = [str(v) for v in form.getlist("snapshot") if str(v).strip()]
    back = str(form.get("next") or _page(conn_id))
    if not back.startswith("/backup/dockhand/"):
        back = _page(conn_id)
    if dest_id is None or not ids:
        return _back(back, error="Keine Snapshots ausgewählt.")
    run_id = dockhand_backup.start_delete(conn_id, dest_id, ids, f"{len(ids)} Snapshot(s) löschen", user["username"])
    audit.log("backup", "dockhand_snapshots_loeschen", actor=user["username"], ziel=dest_id, snapshots=", ".join(ids))
    return redirect(f"/backup/runs/{run_id}")


def _entries(raw: Any) -> list[dict]:
    """Verzeichnisinhalt aus /browse (Form nicht dokumentiert): Liste oder {entries|files|nodes|items: [...]}."""
    items = raw
    if isinstance(raw, dict):
        for key in ("entries", "files", "nodes", "items", "children", "result"):
            if isinstance(raw.get(key), list):
                items = raw[key]
                break
    out = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            out.append({"name": str(item), "path": str(item), "dir": False, "size": None, "mtime": None})
            continue
        path = str(dockhand_backup.pick(item, "path", "name", default=""))
        kind = str(dockhand_backup.pick(item, "type", "kind", default="")).lower()
        out.append({"name": str(dockhand_backup.pick(item, "name", default=path.rsplit("/", 1)[-1])), "path": path,
                    "dir": kind in ("dir", "directory", "folder") or bool(item.get("isDir") or item.get("is_dir")),
                    "size": dockhand_backup.pick(item, "size"), "mtime": dockhand_backup.pick(item, "mtime", "modTime", "time")})
    return sorted(out, key=lambda e: (not e["dir"], e["name"].lower()))


@router.get("/backup/dockhand/{conn_id}/snapshots/{snapshot_id}/browse")
async def snapshot_browse(request: Request, conn_id: int, snapshot_id: str) -> Response:
    require_user(request)
    connection = _connection(conn_id)
    dest_id = _int(request.query_params.get("destination"))
    if not connection or dest_id is None:
        return redirect("/backup/dockhand")
    path = request.query_params.get("path") or "/"
    raw, error = await _call(conn_id, lambda c: c.browse_snapshot(snapshot_id, dest_id, path))
    parent = path.rstrip("/").rsplit("/", 1)[0] or "/"
    return render(request, "dockhand_backup_browse.html", connection=connection, snapshot_id=snapshot_id,
                  destination_id=dest_id, path=path, parent=parent if path not in ("", "/") else None,
                  entries=_entries(raw), raw=raw, error=error, config=request.query_params.get("config") or "")


@router.get("/backup/dockhand/{conn_id}/snapshots/diff")
async def snapshot_diff(request: Request, conn_id: int) -> Response:
    require_user(request)
    connection = _connection(conn_id)
    dest_id = _int(request.query_params.get("destination"))
    picked = request.query_params.getlist("snapshot")
    if not connection or dest_id is None or len(picked) != 2:
        return _back(_page(conn_id), error="Zum Vergleichen genau zwei Snapshots ankreuzen.")
    raw, error = await _call(conn_id, lambda c: c.snapshot_diff(dest_id, picked[1], picked[0]))
    return render(request, "dockhand_backup_browse.html", connection=connection, snapshot_id=f"{picked[1]} → {picked[0]}",
                  destination_id=dest_id, path=None, parent=None, entries=[], raw=raw, error=error, diff=True,
                  config=request.query_params.get("config") or "")


# --- Wiederherstellen ------------------------------------------------------------------------

def _restore_body(form) -> tuple[dict, Optional[str]]:
    mode = "in-place" if form.get("mode") == "in-place" else "new-location"
    body: dict = {"destinationId": _int(form.get("destination_id")), "snapshotId": str(form.get("snapshot_id") or ""),
                  "mode": mode, "targetType": "stack" if form.get("target_type") == "stack" else "container"}
    if str(form.get("target_name") or "").strip():
        body["targetName"] = str(form.get("target_name")).strip()
    env_id = _int(form.get("environment_id"))
    if env_id is not None:
        body["environmentId"] = env_id
    volumes = [v.strip() for v in str(form.get("volumes") or "").replace("\n", ",").split(",") if v.strip()]
    if volumes:
        body["volumes"] = volumes
    destinations = []
    for line in str(form.get("volume_destinations") or "").splitlines():
        volume, sep, rest = line.partition("=")
        if not sep or not volume.strip() or not rest.strip():
            continue
        kind, sep2, target = rest.strip().partition(":")
        if not sep2 or kind.strip() not in ("volume", "path"):
            kind, target = ("path", rest.strip()) if rest.strip().startswith("/") else ("volume", rest.strip())
        destinations.append({"volume": volume.strip(), "kind": kind.strip(), "target": target.strip()})
    if destinations:
        body["volumeDestinations"] = destinations
    if str(form.get("target_path") or "").strip():
        body["targetPath"] = str(form.get("target_path")).strip()
    post = str(form.get("post_restore") or "")
    if post in dockhand_backup.POST_RESTORE and post:
        body["postRestore"] = post
    body["restoreSecrets"] = form.get("restore_secrets") == "on"
    if form.get("skip_stack_files") == "on":
        body["skipStackFiles"] = True
    if mode == "in-place":
        body["confirmOverwrite"] = form.get("confirm_overwrite") == "on"
    if body["destinationId"] is None or not body["snapshotId"]:
        return body, "Snapshot oder Ziel fehlt."
    if mode == "in-place" and not body["confirmOverwrite"]:
        return body, "Überschreiben bitte ausdrücklich bestätigen — die laufenden Daten werden ersetzt."
    return body, None


@router.get("/backup/dockhand/{conn_id}/restore")
async def restore_form(request: Request, conn_id: int) -> Response:
    require_user(request)
    connection = _connection(conn_id)
    if not connection:
        return redirect("/backup/dockhand")
    config = None
    config_id = _int(request.query_params.get("config"))
    if config_id is not None:
        raw, _ = await _call(conn_id, lambda c: c.backup_config(config_id))
        config = config_view(raw) if raw else None
    envs, _ = await _call(conn_id, lambda c: c.list_environments())
    values = {"destination_id": request.query_params.get("destination") or "",
              "snapshot_id": request.query_params.get("snapshot") or "",
              "target_type": (config or {}).get("type") or "container", "target_name": (config or {}).get("target") or "",
              "environment_id": (config or {}).get("environment_id"), "mode": "new-location", "post_restore": "",
              "restore_secrets": True}
    return render(request, "dockhand_backup_restore.html", connection=connection, config=config,
                  environments=envs or [], values=values, preview=None, error=None,
                  post_restore=dockhand_backup.POST_RESTORE)


@router.post("/backup/dockhand/{conn_id}/restore")
async def restore_submit(request: Request, conn_id: int) -> Response:
    user = require_user(request)
    connection = _connection(conn_id)
    if not connection:
        return redirect("/backup/dockhand")
    form = await request.form()
    body, problem = _restore_body(form)
    values = {k: form.get(k) for k in ("destination_id", "snapshot_id", "target_type", "target_name", "mode",
                                       "post_restore", "volumes", "volume_destinations", "target_path")}
    values.update(environment_id=_int(form.get("environment_id")), restore_secrets=form.get("restore_secrets") == "on",
                  skip_stack_files=form.get("skip_stack_files") == "on")
    action = str(form.get("action") or "preview")
    preview = None
    error = problem if action == "restore" else None
    if action == "preview" or problem:
        preview_body = {k: v for k, v in body.items() if k != "confirmOverwrite"}
        preview, preview_error = await _call(conn_id, lambda c: c.restore_preview(**preview_body))
        error = error or preview_error
    if action == "restore" and not problem:
        label = f"Wiederherstellen {body.get('targetName') or ''} ({body['snapshotId'][:8]})".replace("  ", " ")
        run_id = dockhand_backup.start_restore(conn_id, body, label, user["username"])
        return redirect(f"/backup/runs/{run_id}")
    envs, _ = await _call(conn_id, lambda c: c.list_environments())
    return render(request, "dockhand_backup_restore.html", connection=connection, config=None, environments=envs or [],
                  values=values, preview=preview, error=error, body=body, post_restore=dockhand_backup.POST_RESTORE)
