"""Einstellungen, Zugang, Selbsttest und die Sicherung des Hubs."""
from app import audit
from app import auth
from app import hub_backup
from app import scheduler
from app import selftest
from app import settings
from app import update_status
from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from fastapi.responses import Response
from urllib.parse import urlencode
import sqlite3

from app.web import redirect, render, require_user

router = APIRouter()


# --- Einstellungen -----------------------------------------------------------

@router.get("/settings")
def settings_form(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "settings.html", values=settings.all_effective(),
                  hub_copies=hub_backup.copies(), hub_backup_dir=hub_backup.directory(),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/selftest")
def selftest_page(request: Request) -> HTMLResponse:
    require_user(request)
    result = selftest.last()
    return render(request, "selftest.html", result=result,
                  ran=update_status.age_label(result["at"]) if result["at"] else None)


@router.post("/selftest")
def selftest_run(request: Request) -> RedirectResponse:
    user = require_user(request)
    result = selftest.run()
    audit.log("system", "selbsttest", actor=user["username"], **result["counts"])
    return redirect("/selftest")


@router.get("/settings/hub-backup/download")
def hub_backup_download(request: Request) -> Response:
    """Abzug der Datenbank, frisch oder eine der automatischen Kopien (`?name=`)."""
    user = require_user(request)
    name = request.query_params.get("name")
    data = hub_backup.read_copy(name) if name else hub_backup.snapshot()
    if data is None:
        return redirect("/settings?" + urlencode({"error": "Diese Kopie gibt es nicht (mehr)."}) + "#hub-sicherung")
    audit.log("system", "hub_sicherung_heruntergeladen", actor=user["username"], datei=name or "frischer Abzug")
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": f'attachment; filename="{name or hub_backup.filename()}"', "Cache-Control": "no-store"})


@router.post("/settings/hub-backup")
async def hub_backup_submit(request: Request) -> RedirectResponse:
    """Einstellungen speichern und/oder sofort eine Kopie in den Ordner legen."""
    user = require_user(request)
    form = await request.form()
    before = settings.all_effective()
    try:
        settings.set("hub_backup_hours", str(max(0, int(str(form.get("hub_backup_hours") or "0").strip()))))
        settings.set("hub_backup_keep", str(max(1, int(str(form.get("hub_backup_keep") or "1").strip()))))
    except ValueError:
        return redirect("/settings?" + urlencode({"error": "Bitte ganze Zahlen eintragen."}) + "#hub-sicherung")
    settings.set("hub_backup_dir", str(form.get("hub_backup_dir") or "").strip())
    after = settings.all_effective()
    for key in ("hub_backup_hours", "hub_backup_keep", "hub_backup_dir"):
        if before.get(key) != after.get(key):
            audit.log("settings", "einstellung_geaendert", actor=user["username"], schluessel=key,
                      alt=before.get(key), neu=after.get(key))
    scheduler.reschedule_hub_backup()
    message = "Einstellungen gespeichert."
    if form.get("action") == "now":
        try:
            result = hub_backup.write_copy(actor=user["username"])
        except (OSError, sqlite3.Error) as exc:
            return redirect("/settings?" + urlencode(
                {"error": f"Sicherung nach {hub_backup.directory()} fehlgeschlagen: {exc}"}) + "#hub-sicherung")
        message = f"Gesichert: {result['name']} in {result['folder']}."
    return redirect("/settings?" + urlencode({"msg": message}) + "#hub-sicherung")


@router.post("/settings")
async def settings_submit(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    before = settings.all_effective()
    plain_keys = ["managed_zone", "host_prefix", "default_scheme", "default_port"]
    int_keys = ["sync_interval_minutes", "run_retention_days", "audit_retention_days"]
    float_keys = ["abort_threshold"]
    bool_keys = ["schedule_enabled", "dry_run"]

    for k in plain_keys:
        if k in form:
            settings.set(k, str(form.get(k, "")).strip())
    for k in int_keys:
        if k in form:
            settings.set(k, str(int(form.get(k))))
    if "update_refresh_minutes" in form:
        try:
            minutes = max(0, int(form.get("update_refresh_minutes")))
        except (TypeError, ValueError):
            minutes = settings.get_int("update_refresh_minutes")
        settings.set("update_refresh_minutes", str(minutes if minutes == 0 else max(5, minutes)))
    if "github_refresh_hours" in form:
        try:
            hours = min(168, max(0, int(form.get("github_refresh_hours"))))
        except (TypeError, ValueError):
            hours = settings.get_int("github_refresh_hours")
        settings.set("github_refresh_hours", str(hours))
    token = str(form.get("github_token") or "").strip()
    if token:
        settings.set("github_token", settings.encrypt_secret(token))
    elif form.get("github_token_clear") == "on":
        settings.set("github_token", "")
    for k in float_keys:
        if k in form:
            settings.set(k, str(float(form.get(k))))
    for k in bool_keys:
        settings.set(k, "1" if form.get(k) == "on" else "0")

    after = settings.all_effective()
    for k in set(plain_keys + int_keys + float_keys + bool_keys + ["update_refresh_minutes", "github_refresh_hours"]):
        if before.get(k) != after.get(k):
            audit.log("settings", "einstellung_geaendert", actor=user["username"],
                      schluessel=k, alt=before.get(k), neu=after.get(k))
    if before.get("github_token") != after.get("github_token"):
        audit.log("settings", "einstellung_geaendert", actor=user["username"], schluessel="github_token",
                  neu="gesetzt" if after.get("github_token") else "entfernt")

    scheduler.reschedule()
    if before.get("update_refresh_minutes") != after.get("update_refresh_minutes"):
        scheduler.reschedule_updates()
    if before.get("github_refresh_hours") != after.get("github_refresh_hours"):
        scheduler.reschedule_github()
    return redirect("/settings?msg=gespeichert")


@router.post("/settings/access")
async def settings_access_submit(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    current_password = str(form.get("current_password", ""))
    new_username = str(form.get("new_username", "")).strip()
    new_password = str(form.get("new_password", ""))

    try:
        if new_username and new_username != user["username"]:
            auth.change_username(user, current_password, new_username)
        if new_password:
            auth.change_password(user, current_password, new_password)
    except ValueError as exc:
        return redirect(f"/settings?error={exc}")

    resp = redirect("/settings?msg=zugang_geaendert")
    if new_password:
        resp.delete_cookie(auth.SESSION_COOKIE)
    return resp
