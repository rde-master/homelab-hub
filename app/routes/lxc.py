"""Container-Assistent: neuen LXC-Container auf Proxmox anlegen, Profile (Logik: app/provision.py)."""
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse

from app import audit
from app import models
from app import provision
from app import settings
from app.web import redirect, render, require_user

router = APIRouter()


def _back(path: str, msg: str = "", error: str = "") -> RedirectResponse:
    params = {k: v for k, v in (("msg", msg), ("error", error)) if v}
    return redirect(path + (f"?{urlencode(params)}" if params else ""))


def _full_name(short: str) -> str:
    from app.main import _compose_full_name   # dieselbe Namensbildung wie im Eintragsformular
    return _compose_full_name("host", short)


def _context(request: Request, values: dict) -> dict:
    credentials = models.list_ansible_credentials()
    default_credential = settings.get("setup_credential_id")
    return dict(
        targets=provision.targets(), profiles=models.list_lxc_profiles(), choices=provision.ip_choices(),
        root_credentials=[c for c in credentials if c["username"] == "root"], credentials=credentials,
        default_credential=int(default_credential) if str(default_credential).isdigit() else None,
        dockhand_connections=models.list_dockhand_connections(enabled_only=True),
        kuma_connections=models.list_uptimekuma_connections(enabled_only=True),
        jobs=models.list_provision_jobs(limit=8), values=values, zone=settings.get("managed_zone"),
        host_prefix=settings.get("host_prefix"), step_labels=provision.STATUS_LABELS,
        step_variant=provision.STATUS_VARIANT, limits=provision.LIMITS,
    )


@router.get("/lxc/new")
async def lxc_new_page(request: Request) -> HTMLResponse:
    require_user(request)
    q = request.query_params
    values = {"ip": q.get("ip", ""), "hostname": q.get("name", ""), "planned_id": q.get("planned", ""), "_fresh": True}
    ctx = await run_in_threadpool(_context, request, values)
    return render(request, "lxc_new.html", **ctx, msg=q.get("msg"), error=q.get("error"))


@router.get("/lxc/new/options")
async def lxc_node_options(request: Request) -> JSONResponse:
    """Storages, Templates, Bridges und nächste VM-ID eines Knotens (für den Assistenten)."""
    require_user(request)
    raw = str(request.query_params.get("source_id") or "")
    node = str(request.query_params.get("node") or "")
    if not raw.isdigit() or not node:
        return JSONResponse({"error": "Quelle und Knoten fehlen."}, status_code=400)
    try:
        data = await run_in_threadpool(provision.node_options, int(raw), node)
    except provision.ProvisionError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse(data)


@router.post("/lxc/new")
async def lxc_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    hostname = str(form.get("hostname") or "").strip().lower()
    params, error = await run_in_threadpool(provision.validate, form, _full_name(hostname))
    if error:
        values = {k: str(v) for k, v in form.items()}
        ctx = await run_in_threadpool(_context, request, values)
        return render(request, "lxc_new.html", **ctx, error=error)
    job_id = provision.start(params, user["username"])
    return redirect(f"/lxc/jobs/{job_id}")


@router.get("/lxc/jobs/{job_id}")
def lxc_job_page(request: Request, job_id: int) -> HTMLResponse:
    require_user(request)
    job = models.get_provision_job(job_id)
    if not job:
        return _back("/lxc/new", error="Auftrag nicht gefunden.")
    return render(request, "lxc_job.html", job=job, params=provision.params_of(job), steps=provision.steps_of(job),
                  running=job["status"] in ("queued", "running"), entry=models.get_entry(job["entry_id"]) if job["entry_id"] else None,
                  step_labels=provision.STATUS_LABELS, step_variant=provision.STATUS_VARIANT,
                  step_icons=provision.STEP_ICONS)


# --- Profile --------------------------------------------------------------------------

@router.get("/lxc/profiles")
def lxc_profiles_page(request: Request) -> HTMLResponse:
    require_user(request)
    edit = request.query_params.get("edit", "")
    return render(request, "lxc_profiles.html", profiles=models.list_lxc_profiles(), limits=provision.LIMITS,
                  editing=models.get_lxc_profile(int(edit)) if edit.isdigit() else None,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/lxc/profiles")
async def lxc_profile_save(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    fields, error = provision.validate_profile(form)
    raw = str(form.get("profile_id") or "")
    if error:
        return redirect("/lxc/profiles?" + urlencode({"error": error, **({"edit": raw} if raw.isdigit() else {})}))
    if raw.isdigit() and models.get_lxc_profile(int(raw)):
        models.update_lxc_profile(int(raw), **fields)
        audit.log("sources", "profil_geaendert", actor=user["username"], name=fields["name"])
        return _back("/lxc/profiles", msg=f"Profil „{fields['name']}“ gespeichert.")
    models.create_lxc_profile(**fields)
    audit.log("sources", "profil_angelegt", actor=user["username"], name=fields["name"])
    return _back("/lxc/profiles", msg=f"Profil „{fields['name']}“ angelegt.")


@router.post("/lxc/profiles/{profile_id}/delete")
def lxc_profile_delete(request: Request, profile_id: int) -> RedirectResponse:
    user = require_user(request)
    profile: Optional[dict] = models.get_lxc_profile(profile_id)
    if profile:
        models.delete_lxc_profile(profile_id)
        audit.log("sources", "profil_geloescht", actor=user["username"], name=profile["name"])
    return _back("/lxc/profiles", msg="Profil gelöscht.")
