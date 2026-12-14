"""Übernahme vorhandener Einträge der Ziele und der Fremdbestand (Logik: app/adopt.py, app/unmanaged.py)."""
from app import adopt
from app import audit
from app import models
from app import unmanaged
from app.targets import AdapterError
from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse

from app.web import redirect, render, require_user

router = APIRouter()


# --- Übernahme -----------------------------------------------------------

@router.get("/adopt")
def adopt_form(request: Request) -> HTMLResponse:
    require_user(request)
    npm_targets = models.list_targets(kind="npm")
    pihole_targets = models.list_targets(kind="pihole")
    msg = request.query_params.get("msg")
    return render(request, "adopt.html", npm_targets=npm_targets, pihole_targets=pihole_targets,
                  candidates=None, differences=None, in_sync=0, error=None,
                  info=f"{msg.split(':', 1)[1]} Einträge aus dem Ziel übernommen." if msg and msg.startswith("abgeglichen:") else None)


@router.post("/adopt/scan")
async def adopt_scan(request: Request) -> HTMLResponse:
    require_user(request)
    form = await request.form()
    npm_target_id = int(form.get("npm_target_id"))
    pihole_target_id = form.get("pihole_target_id")
    pihole_target_id = int(pihole_target_id) if pihole_target_id else None

    npm_targets = models.list_targets(kind="npm")
    pihole_targets = models.list_targets(kind="pihole")
    try:
        candidates = adopt.list_candidates(npm_target_id, pihole_target_id)
        differences, in_sync = adopt.compare_existing(
            [t for t in (npm_target_id, pihole_target_id) if t])
    except AdapterError as exc:
        return render(request, "adopt.html", npm_targets=npm_targets, pihole_targets=pihole_targets,
                      candidates=None, differences=None, in_sync=0, error=str(exc), info=None)
    return render(request, "adopt.html", npm_targets=npm_targets, pihole_targets=pihole_targets,
                  candidates=candidates, differences=differences, in_sync=in_sync,
                  error=None, info=None)


@router.post("/adopt/confirm")
async def adopt_confirm(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    names = form.getlist("adopt_name")
    selected = []
    for idx, name in enumerate(names):
        name = name.strip().lower()
        if not name:
            continue
        selected.append({
            "type": form.getlist("adopt_type")[idx],
            "name": name,
            "target_address": form.getlist("adopt_address")[idx],
            "target_port": int(form.getlist("adopt_port")[idx]) if form.getlist("adopt_port")[idx] else None,
            "scheme": form.getlist("adopt_scheme")[idx] or None,
            "options": form.getlist("adopt_options")[idx] or None,
            "note": "Übernommen",
        })
    created = adopt.adopt(selected)
    audit.log("entries", "uebernahme_abgeschlossen", actor=user["username"], anzahl=len(created))
    return redirect(f"/list?msg=uebernommen:{len(created)}")


@router.post("/adopt/sync")
async def adopt_sync(request: Request) -> RedirectResponse:
    """Übernimmt bei bestehenden Einträgen die Werte aus dem Ziel (Gegenrichtung
    zum normalen Lauf). Nur für ausdrücklich angehakte Zeilen."""
    user = require_user(request)
    form = await request.form()
    done = 0
    for pair in form.getlist("sync"):
        try:
            entry_id, target_id = (int(x) for x in str(pair).split(":", 1))
        except ValueError:
            continue
        try:
            if adopt.sync_from_target(entry_id, target_id, actor=user["username"]):
                done += 1
        except AdapterError:
            continue
    return redirect(f"/adopt?msg=abgeglichen:{done}")


# --- Fremdbestand (auf NPM/Pi-hole, aber nicht im Hub) ------------------------

@router.get("/unmanaged")
def unmanaged_list(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "unmanaged.html", groups=unmanaged.scan(),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/unmanaged/delete")
async def unmanaged_delete(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    if form.get("confirm") != "on":
        return redirect("/unmanaged?error=Bitte das Löschen ausdrücklich bestätigen.")
    selected = []
    for pair in form.getlist("obj"):
        target_id, _, remote_id = str(pair).partition("|")
        if target_id.isdigit() and remote_id:
            selected.append((int(target_id), remote_id))
    if not selected:
        return redirect("/unmanaged?error=Nichts ausgewählt.")
    result = unmanaged.delete(selected, actor=user["username"])
    msg = f"{len(result['deleted'])} gelöscht"
    if result["skipped"]:
        msg += f", {len(result['skipped'])} übersprungen (nicht mehr vorhanden oder inzwischen im Hub)"
    if result["errors"]:
        return redirect(f"/unmanaged?msg={msg}&error={'; '.join(result['errors'])}")
    return redirect(f"/unmanaged?msg={msg}")
