"""Benachrichtigungen: Wege, Anlässe je Weg, E-Mail-Einstellungen und Statusmeldungen
(Logik: app/mail.py, app/reports.py, app/pushover.py, app/homeassistant.py)."""
import json
from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse

from app import audit
from app import homeassistant
from app import mail
from app import models
from app import pushover
from app import reports
from app import scheduler
from app import settings
from app import widgets
from app.web import redirect, render, require_user

router = APIRouter()
KIND_SETTINGS = {"email": "email_kinds", "pushover": "pushover_kinds", "homeassistant": "ha_notify_kinds"}


def _back(msg: str = "", error: str = "", fragment: str = "", **params) -> RedirectResponse:
    query = {k: v for k, v in {"msg": msg, "error": error, **params}.items() if v}
    return redirect("/notifications" + (f"?{urlencode(query)}" if query else "") + (f"#{fragment}" if fragment else ""))


def _areas() -> list[dict]:
    try:
        data, _ = homeassistant.overview_provider() if homeassistant.overview_provider else ({"groups": []}, True)
    except Exception:  # noqa: BLE001 - die Seite muss auch ohne Übersicht aufgehen
        data = {"groups": []}
    return widgets.areas_of(data)


def _log() -> list[dict]:
    rows = []
    for category in ("notify", "pushover", "homeassistant"):
        rows += [r for r in models.list_audit(category=category, limit=30)
                 if any(w in r["event"] for w in ("gesendet", "fehlgeschlagen", "testnachricht", "uebertragen"))]
    rows.sort(key=lambda r: r["ts"], reverse=True)
    for r in rows:
        r["detail"] = json.loads(r["detail"]) if isinstance(r.get("detail"), str) else (r.get("detail") or {})
    return rows[:12]


@router.get("/notifications")
def notifications_page(request: Request) -> HTMLResponse:
    require_user(request)
    raw = request.query_params.get("edit")
    editing = models.get_report(int(raw)) if raw and raw.isdigit() else None
    new = request.query_params.get("neu") == "1"
    all_reports = models.list_reports()
    for r in all_reports:
        r["schedule_text"] = reports.schedule_text(r)
        r["next_run"] = scheduler.report_next_run(r["id"])
        r["section_labels"] = [reports.SECTIONS[s][0] for s in r["sections"] if s in reports.SECTIONS]
        r["channel_labels"] = [reports.CHANNELS[c] for c in r["channels"] if c in reports.CHANNELS]
    draft = editing or {"name": "Morgenbericht", "enabled": 1, "schedule_kind": "daily", "hour": 7, "minute": 0,
                        "weekdays": [0], "every_hours": 6, "day_of_month": 1, "channels": ["email"],
                        "sections": list(reports.DEFAULT_SECTIONS), "areas": [], "only_issues": 0}
    preview = None
    if editing or new:
        try:
            preview = reports.build({**draft, "id": draft.get("id") or 0})["text"]
        except Exception as exc:  # noqa: BLE001
            preview = f"Vorschau nicht möglich: {exc}"
    values = settings.all_effective()
    return render(request, "notifications.html", channels=reports.channel_states(), kinds=homeassistant.KINDS,
                  reports=all_reports, editing=editing, new=new, draft=draft, preview=preview,
                  sections=reports.SECTIONS, schedule_kinds=reports.KINDS, weekdays=reports.WEEKDAYS,
                  channel_labels=reports.CHANNELS, areas=_areas(), values=values, security=mail.SECURITY,
                  has_password=bool(values["smtp_password"]), log=_log(), ha_events=values["ha_fire_events"] == "1",
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/notifications/kinds")
async def notifications_kinds(request: Request) -> RedirectResponse:
    """Welcher Anlass über welchen Weg gemeldet wird (Felder `kind_<weg>`)."""
    user = require_user(request)
    form = await request.form()
    changed = []
    for channel, key in KIND_SETTINGS.items():
        value = ",".join(k for k in homeassistant.KINDS if k in form.getlist(f"kind_{channel}"))
        if settings.get(key) != value:
            settings.set(key, value)
            changed.append(key)
    if changed:
        audit.log("notify", "anlaesse_geaendert", actor=user["username"], schluessel=changed)
    return _back(msg="Anlässe gespeichert.", fragment="anlaesse")


@router.post("/notifications/email")
async def notifications_email(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    before = settings.all_effective()
    port = str(form.get("smtp_port") or "").strip()
    security = str(form.get("smtp_security") or "starttls")
    to_text = str(form.get("email_to") or "").strip()
    sender = str(form.get("email_from") or "").strip()
    if to_text and not mail.recipients(to_text):
        return _back(error="Die Empfänger sind nicht lesbar — mehrere durch Komma trennen.", fragment="email")
    if sender and "@" not in sender:
        return _back(error="Der Absender braucht eine E-Mail-Adresse.", fragment="email")
    values = {
        "email_enabled": "1" if form.get("email_enabled") == "on" else "0",
        "smtp_host": str(form.get("smtp_host") or "").strip(),
        "smtp_port": port if port.isdigit() and 0 < int(port) < 65536 else before["smtp_port"],
        "smtp_security": security if security in mail.SECURITY else "starttls",
        "smtp_username": str(form.get("smtp_username") or "").strip(),
        "email_from": sender, "email_to": ", ".join(mail.recipients(to_text)),
    }
    for key, value in values.items():
        settings.set(key, value)
    password = str(form.get("smtp_password") or "")
    if password:
        settings.set("smtp_password", settings.encrypt_secret(password))
    elif form.get("smtp_password_clear") == "on":
        settings.set("smtp_password", "")
    changed = sorted(k for k, v in values.items() if before[k] != v) + (["smtp_password"] if password else [])
    if values["email_enabled"] == "1" and before["email_enabled"] != "1":
        mail.forget()   # neu eingeschaltet: nur den Stand merken, nichts Altes melden
    scheduler.reschedule_email()
    if changed:
        audit.log("notify", "email_einstellungen_geaendert", actor=user["username"], schluessel=changed)
    if values["email_enabled"] == "1" and not mail.configured():
        return _back(error="Gespeichert — zum Senden fehlen noch Server, Absender oder Empfänger.", fragment="email")
    return _back(msg="E-Mail-Einstellungen gespeichert.", fragment="email")


@router.post("/notifications/email/check")
async def notifications_email_check(request: Request) -> RedirectResponse:
    require_user(request)
    try:
        return _back(msg=await run_in_threadpool(mail.check) + ".", fragment="email")
    except mail.MailError as exc:
        return _back(error=str(exc), fragment="email")


@router.post("/notifications/email/test")
async def notifications_email_test(request: Request) -> RedirectResponse:
    user = require_user(request)
    try:
        await run_in_threadpool(mail.send_test, user["username"])
    except mail.MailError as exc:
        return _back(error=str(exc), fragment="email")
    return _back(msg="Testnachricht an " + ", ".join(mail.recipients()) + " gesendet.", fragment="email")


@router.post("/notifications/reports")
async def notifications_report_save(request: Request) -> RedirectResponse:
    """Statusmeldung anlegen (`id` leer) oder ändern."""
    user = require_user(request)
    form = await request.form()
    fields, error = reports.clean(form)
    raw_id = str(form.get("id") or "")
    if error:
        return _back(error=error, fragment="statusmeldung", **({"edit": raw_id} if raw_id else {"neu": "1"}))
    if raw_id.isdigit() and models.get_report(int(raw_id)):
        models.update_report(int(raw_id), **fields)
        audit.log("notify", "statusmeldung_geaendert", actor=user["username"], statusmeldung=fields["name"])
        message = f"Statusmeldung „{fields['name']}“ gespeichert."
    else:
        models.create_report(**fields)
        audit.log("notify", "statusmeldung_angelegt", actor=user["username"], statusmeldung=fields["name"],
                  wege=fields["channels"], inhalte=fields["sections"])
        message = f"Statusmeldung „{fields['name']}“ angelegt."
    scheduler.sync_report_jobs()
    return _back(msg=message, fragment="statusmeldungen")


@router.post("/notifications/reports/preview")
async def notifications_report_preview(request: Request) -> JSONResponse:
    """Vorschau des Texts aus dem (ungespeicherten) Formular."""
    require_user(request)
    form = await request.form()
    fields, error = reports.clean(form)
    if error and not fields:
        # unvollständig (z.B. noch kein Weg gewählt): trotzdem die Inhalte zeigen
        fields = {"name": str(form.get("name") or "Statusmeldung"), "sections": [s for s in reports.SECTIONS if s in form.getlist("section")],
                  "areas": [str(a) for a in form.getlist("area")]}
    built = await run_in_threadpool(reports.build, {**fields, "id": 0})
    return JSONResponse({"text": built["text"], "issues": built["issues"], "length": len(built["text"]),
                         "note": error}, headers={"Cache-Control": "no-store"})


@router.post("/notifications/reports/{report_id}/send")
async def notifications_report_send(request: Request, report_id: int) -> RedirectResponse:
    user = require_user(request)
    try:
        result = await run_in_threadpool(reports.run, report_id, user["username"], True)
    except reports.ReportError as exc:
        return _back(error=str(exc), fragment="statusmeldungen")
    if result["errors"] and not result["sent"]:
        return _back(error="Nicht gesendet: " + "; ".join(result["errors"]), fragment="statusmeldungen")
    labels = ", ".join(reports.CHANNELS[c] for c in result["sent"])
    return _back(msg=f"Gesendet über {labels}.", error="; ".join(result["errors"]), fragment="statusmeldungen")


@router.post("/notifications/reports/{report_id}/delete")
def notifications_report_delete(request: Request, report_id: int) -> RedirectResponse:
    user = require_user(request)
    report = models.get_report(report_id)
    if report:
        models.delete_report(report_id)
        audit.log("notify", "statusmeldung_geloescht", actor=user["username"], statusmeldung=report["name"])
        scheduler.sync_report_jobs()
    return _back(msg="Statusmeldung gelöscht.", fragment="statusmeldungen")
