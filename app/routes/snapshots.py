"""Snapshots: Übersicht, Zeitpläne, Auffrischen, Einstellungen (Logik: app/snapshots.py)."""
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse

from app import audit
from app import models
from app import proxmox_actions
from app import scheduler
from app import settings
from app import snapshots
from app.web import redirect, render, require_user

router = APIRouter()


def _back(msg: str = "", error: str = "", fragment: str = "") -> RedirectResponse:
    params = {k: v for k, v in (("msg", msg), ("error", error)) if v}
    return redirect("/snapshots" + (f"?{urlencode(params)}" if params else "") + (f"#{fragment}" if fragment else ""))


@router.get("/snapshots")
def snapshots_page(request: Request) -> HTMLResponse:
    require_user(request)
    data = snapshots.overview()
    sources = models.list_sources(kind="proxmox", enabled_only=True)
    edit_id = request.query_params.get("edit")
    editing = models.get_snapshot_schedule(int(edit_id)) if edit_id and edit_id.isdigit() else None
    return render(request, "snapshots.html", **data, has_sources=bool(sources), values=settings.all_effective(),
                  state_labels=snapshots.STATE_LABELS, intervals=snapshots.INTERVALS, editing=editing,
                  new=request.query_params.get("neu") == "1",
                  grants=[{"source": s, "commands": proxmox_actions.grant_commands(s)} for s in sources],
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/snapshots/refresh")
async def snapshots_refresh(request: Request) -> RedirectResponse:
    user = require_user(request)
    problems = await run_in_threadpool(snapshots.refresh)
    audit.log("backup", "snapshots_abgerufen", actor=user["username"], fehler=problems or None)
    if problems:
        return _back(error="Nicht alles abrufbar: " + "; ".join(problems))
    return _back(msg="Snapshot-Stand aktualisiert.")


def _int_list(values) -> list[int]:
    return sorted({int(v) for v in values if str(v).strip().isdigit()})


def _schedule_fields(form) -> tuple[Optional[dict], Optional[str]]:
    name = " ".join(str(form.get("name") or "").split())[:80]
    if not name:
        return None, "Bitte einen Namen eingeben."
    raw_interval = str(form.get("interval_hours") or "").strip()
    if not raw_interval.isdigit() or not 1 <= int(raw_interval) <= 24 * 31:
        return None, "Der Rhythmus muss zwischen 1 Stunde und 31 Tagen liegen."
    raw_keep = str(form.get("keep") or "0").strip()
    if not raw_keep.isdigit() or int(raw_keep) > 500:
        return None, "„Behalten“ muss eine Zahl zwischen 0 und 500 sein."
    raw_source = str(form.get("source_id") or "").strip()
    source_id = int(raw_source) if raw_source.isdigit() and models.get_source(int(raw_source)) else None
    selection = "vmids" if form.get("selection") == "vmids" else "all"
    vmids = _int_list(form.getlist("vmid"))
    if selection == "vmids" and not vmids:
        return None, "Bitte mindestens einen Gast auswählen — oder „alle Gäste“."
    return {"name": name, "enabled": 1 if form.get("enabled") == "on" else 0, "source_id": source_id,
            "selection": selection, "vmids": vmids if selection == "vmids" else [],
            "exclude": _int_list(form.getlist("exclude")) if selection == "all" else [],
            "running_only": 1 if form.get("running_only") == "on" else 0,
            "interval_hours": int(raw_interval), "keep": int(raw_keep)}, None


@router.post("/snapshots/schedules")
async def snapshot_schedule_save(request: Request) -> RedirectResponse:
    """Zeitplan anlegen (`id` leer) oder ändern."""
    user = require_user(request)
    form = await request.form()
    fields, error = _schedule_fields(form)
    raw_id = str(form.get("id") or "")
    if error:
        return redirect("/snapshots?" + urlencode({"error": error, **({"edit": raw_id} if raw_id else {"neu": "1"})}) + "#zeitplan")
    if raw_id.isdigit() and models.get_snapshot_schedule(int(raw_id)):
        models.update_snapshot_schedule(int(raw_id), **fields)
        audit.log("backup", "snapshot_zeitplan_geaendert", actor=user["username"], zeitplan=fields["name"])
        return _back(msg=f"Zeitplan „{fields['name']}“ gespeichert.", fragment="zeitplaene")
    models.create_snapshot_schedule(**fields)
    audit.log("backup", "snapshot_zeitplan_angelegt", actor=user["username"], zeitplan=fields["name"],
              rhythmus_stunden=fields["interval_hours"], behalten=fields["keep"])
    return _back(msg=f"Zeitplan „{fields['name']}“ angelegt — der erste Snapshot folgt in den nächsten Minuten.",
                 fragment="zeitplaene")


@router.post("/snapshots/schedules/{schedule_id}/run")
def snapshot_schedule_run(request: Request, schedule_id: int) -> RedirectResponse:
    user = require_user(request)
    schedule = models.get_snapshot_schedule(schedule_id)
    if not schedule:
        return _back(error="Diesen Zeitplan gibt es nicht (mehr).")
    scheduler.run_snapshot_schedule_now(schedule_id, actor=user["username"])
    return _back(msg=f"Zeitplan „{schedule['name']}“ läuft im Hintergrund — der Stand aktualisiert sich danach.",
                 fragment="zeitplaene")


@router.post("/snapshots/schedules/{schedule_id}/delete")
def snapshot_schedule_delete(request: Request, schedule_id: int) -> RedirectResponse:
    user = require_user(request)
    schedule = models.get_snapshot_schedule(schedule_id)
    if schedule:
        models.delete_snapshot_schedule(schedule_id)
        audit.log("backup", "snapshot_zeitplan_geloescht", actor=user["username"], zeitplan=schedule["name"])
    return _back(msg="Zeitplan gelöscht. Die angelegten Snapshots bleiben in Proxmox stehen.", fragment="zeitplaene")


@router.post("/snapshots/settings")
async def snapshots_settings(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    before = settings.all_effective()
    for key in ("snapshot_refresh_minutes", "snapshot_grace_hours"):
        raw = str(form.get(key) or "").strip()
        if raw.isdigit():
            value = int(raw)
            if key == "snapshot_refresh_minutes" and 0 < value < 5:
                value = 5
            settings.set(key, str(value))
    after = settings.all_effective()
    for key in ("snapshot_refresh_minutes", "snapshot_grace_hours"):
        if before[key] != after[key]:
            audit.log("settings", "einstellung_geaendert", actor=user["username"], schluessel=key, alt=before[key], neu=after[key])
    scheduler.reschedule_snapshots()
    return _back(msg="Einstellungen gespeichert.")
