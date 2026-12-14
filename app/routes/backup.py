"""Backup-Überwachung: Übersicht, Auffrischen, Einstellungen (Logik: app/backup.py)."""
from app import audit
from app import backup
from app import models
from app import scheduler
from app import settings
from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from urllib.parse import urlencode

from app.web import redirect, render, require_user

router = APIRouter()


# --- Backup-Überwachung (Proxmox-Backup-Jobs und -Speicher, app/backup.py) ---

@router.get("/backup")
def backup_page(request: Request) -> HTMLResponse:
    require_user(request)
    data = backup.overview()
    return render(request, "backup.html", **data, state_labels=backup.STATE_LABELS,
                  values=settings.all_effective(),
                  has_sources=bool(models.list_sources(kind="proxmox", enabled_only=True)),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


def _backup_back(form, **params) -> RedirectResponse:
    back = str(form.get("next") or "/backup")
    if not back.startswith(("/backup", "/entries/")):
        back = "/backup"
    path, _, fragment = back.partition("#")
    query = urlencode({k: v for k, v in params.items() if v})
    return redirect(path + (("&" if "?" in path else "?") + query if query else "") + (f"#{fragment}" if fragment else ""))


@router.post("/backup/refresh")
async def backup_refresh(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    problems = await run_in_threadpool(backup.refresh)   # nicht in der Ereignisschleife: der Fortschritt wird nebenher abgefragt
    audit.log("backup", "abgerufen", actor=user["username"], fehler=problems or None)
    if problems:
        return _backup_back(form, error="Nicht alles abrufbar: " + "; ".join(problems))
    return _backup_back(form, msg="Backup-Stand aktualisiert.")


@router.post("/backup/settings")
async def backup_settings(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    for key, low in (("backup_refresh_minutes", 0), ("backup_grace_hours", 0)):
        raw = str(form.get(key) or "").strip()
        if raw.isdigit():
            value = int(raw)
            if key == "backup_refresh_minutes" and 0 < value < 5:
                value = 5
            before = settings.get(key)
            settings.set(key, str(max(low, value)))
            if before != settings.get(key):
                audit.log("backup", "einstellung_geaendert", actor=user["username"], schluessel=key,
                          alt=before, neu=settings.get(key))
    scheduler.reschedule_backup()
    return redirect("/backup?msg=Einstellungen gespeichert.")
