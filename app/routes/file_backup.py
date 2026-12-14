"""Datei-Backup der Maschinen (Jobs, Netzwerk-Shares) und die Historie aller Sicherungsläufe
(Logik: app/file_backup.py, app/backup_runs.py)."""
from __future__ import annotations

from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from app import ansible, audit, backup_runs, file_backup, models, scheduler, settings
from app.web import redirect, render, require_user

router = APIRouter()


def _back(path: str = "/backup/files", msg: str = "", error: str = "", fragment: str = "") -> RedirectResponse:
    params = {k: v for k, v in (("msg", msg), ("error", error)) if v}
    return redirect(path + (f"?{urlencode(params)}" if params else "") + (f"#{fragment}" if fragment else ""))


def _safe_next(form, default: str) -> str:
    target = str(form.get("next") or "")
    return target if target.startswith(("/backup/", "/entries/")) and "//" not in target and "\\" not in target else default


# --- Übersicht ----------------------------------------------------------------------------

@router.get("/backup/files")
def files_page(request: Request) -> HTMLResponse:
    require_user(request)
    data = file_backup.overview(scheduler.file_backup_next_run)
    runs = models.list_backup_runs(limit=15, kinds=backup_runs.FILE_KINDS)
    return render(request, "backup_files.html", **data, runs=runs, labels=backup_runs.STATUS_LABELS,
                  variants=backup_runs.STATUS_VARIANT, has_hosts=bool(models.list_entries("host")),
                  has_credentials=bool(models.list_ansible_credentials()),
                  summary_text=file_backup.summary_text, duration=backup_runs.duration_text,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


# --- Shares -------------------------------------------------------------------------------

def _share_form(request: Request, share: Optional[dict], error: Optional[str] = None) -> HTMLResponse:
    return render(request, "backup_share_form.html", share=share, error=error,
                  snippet=file_backup.compose_snippet(share) if share and share.get("kind") == "nfs" else None)


@router.get("/backup/files/shares/new")
def share_new(request: Request) -> HTMLResponse:
    require_user(request)
    return _share_form(request, {"kind": request.query_params.get("kind") or "smb", "local_path": "/mnt/backup"})


@router.get("/backup/files/shares/{share_id}/edit")
def share_edit(request: Request, share_id: int) -> HTMLResponse:
    require_user(request)
    share = models.get_backup_share(share_id)
    if not share:
        return _back(error="Share nicht gefunden.")
    return _share_form(request, share, request.query_params.get("error"))


@router.post("/backup/files/shares")
async def share_save(request: Request) -> Response:
    user = require_user(request)
    form = await request.form()
    raw_id = str(form.get("id") or "")
    existing = models.get_backup_share(int(raw_id)) if raw_id.isdigit() else None
    kind = "nfs" if form.get("kind") == "nfs" else "smb"
    port_raw = str(form.get("port") or "").strip()
    fields = {
        "label": " ".join(str(form.get("label") or "").split())[:80],
        "kind": kind,
        "host": str(form.get("host") or "").strip(),
        "share": str(form.get("share") or "").strip().strip("\\"),
        "username": str(form.get("username") or "").strip(),
        "domain": str(form.get("domain") or "").strip(),
        "port": int(port_raw) if port_raw.isdigit() else None,
        "local_path": str(form.get("local_path") or "").strip().rstrip("/"),
        "base_dir": file_backup.clean_dir(str(form.get("base_dir") or "")),
    }
    error = None
    if not fields["label"]:
        error = "Bitte einen Namen eingeben."
    elif kind == "smb" and (not fields["host"] or not fields["share"]):
        error = "Für SMB bitte Server und Freigabename angeben."
    elif kind == "nfs" and not fields["local_path"].startswith("/"):
        error = "Für NFS bitte den Pfad im Container angeben, unter dem das Share eingehängt ist (z.B. /mnt/backup)."
    if error:
        return _share_form(request, {**(existing or {}), **fields}, error)
    password = str(form.get("password") or "")
    if password:
        fields["secret"] = settings.encrypt_secret(password)
    elif form.get("clear_password") == "on":
        fields["secret"] = None
    if existing:
        models.update_backup_share(existing["id"], **fields)
        share_id = existing["id"]
        audit.log("backup", "share_geaendert", actor=user["username"], name=fields["label"])
    else:
        fields.setdefault("secret", None)
        share_id = models.create_backup_share(**fields)
        audit.log("backup", "share_angelegt", actor=user["username"], name=fields["label"], art=kind)
    if kind == "nfs":   # gleich die Compose-Ergänzung zeigen
        return _back(f"/backup/files/shares/{share_id}/edit", msg="Gespeichert. Jetzt das Share per Docker einhängen (unten).")
    return _back(msg=f"Share „{fields['label']}“ gespeichert.", fragment="shares")


@router.post("/backup/files/shares/{share_id}/delete")
async def share_delete(request: Request, share_id: int) -> RedirectResponse:
    user = require_user(request)
    share = models.get_backup_share(share_id)
    if not share:
        return _back(error="Share nicht gefunden.")
    used = [j["name"] for j in models.list_file_backup_jobs() if j["share_id"] == share_id]
    if used:
        return _back(error=f"Das Share wird noch von {', '.join(used)} benutzt.", fragment="shares")
    models.delete_backup_share(share_id)
    audit.log("backup", "share_geloescht", actor=user["username"], name=share["label"])
    return _back(msg=f"Share „{share['label']}“ gelöscht. Die Dateien darauf bleiben.", fragment="shares")


@router.post("/backup/files/shares/{share_id}/test")
async def share_test(request: Request, share_id: int) -> RedirectResponse:
    require_user(request)
    share = models.get_backup_share(share_id)
    if not share:
        return _back(error="Share nicht gefunden.")
    ok, text = await run_in_threadpool(file_backup.test_share, share)
    return _back(msg=f"{share['label']}: {text}" if ok else "", error="" if ok else f"{share['label']}: {text}",
                 fragment="shares")


# --- Jobs ---------------------------------------------------------------------------------

def _job_form(request: Request, job: dict, error: Optional[str] = None) -> HTMLResponse:
    return render(request, "backup_file_job_form.html", job=job, error=error,
                  hosts=[e for e in models.list_entries("host")],
                  credentials=models.list_ansible_credentials(), shares=models.list_backup_shares(),
                  presets=file_backup.CRON_PRESETS, rclone=file_backup.available(),
                  next=_safe_next({"next": request.query_params.get("next") or ""}, ""))


@router.get("/backup/files/jobs/new")
def job_new(request: Request) -> HTMLResponse:
    require_user(request)
    raw = request.query_params.get("entry") or ""
    entry = models.get_entry(int(raw)) if raw.isdigit() else None
    facts = models.get_host_facts(entry["id"]) if entry else None
    shares = models.list_backup_shares()
    job = {"name": f"Dateien {entry['name'].split('.')[0]}" if entry else "", "entry_id": entry["id"] if entry else None,
           "credential_id": (facts or {}).get("credential_id"), "share_id": shares[0]["id"] if len(shares) == 1 else None,
           "ssh_port": 22, "paths": ["/etc"], "excludes": list(file_backup.DEFAULT_EXCLUDES),
           "target_dir": file_backup.default_target_dir(entry) if entry else "", "cron": "0 2 * * *", "keep_days": 30,
           "use_sudo": 0, "skip_links": 0, "bwlimit": "", "enabled": 1}
    return _job_form(request, job)


@router.get("/backup/files/jobs/{job_id}/edit")
def job_edit(request: Request, job_id: int) -> HTMLResponse:
    require_user(request)
    job = models.get_file_backup_job(job_id)
    if not job:
        return _back(error="Job nicht gefunden.")
    return _job_form(request, job, request.query_params.get("error"))


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in str(text or "").replace("\r", "").split("\n") if ln.strip()]


@router.post("/backup/files/jobs")
async def job_save(request: Request) -> Response:
    user = require_user(request)
    form = await request.form()
    raw_id = str(form.get("id") or "")
    existing = models.get_file_backup_job(int(raw_id)) if raw_id.isdigit() else None

    def num(key: str, default: int) -> Optional[int]:
        raw = str(form.get(key) or "").strip()
        return int(raw) if raw.isdigit() else (default if raw == "" else None)

    paths, errors = [], []
    for line in _lines(form.get("paths")):
        path, problem = file_backup.clean_source_path(line)
        if problem:
            errors.append(problem)
        elif path and path not in paths:
            paths.append(path)
    entry_raw, cred_raw, share_raw = (str(form.get(k) or "") for k in ("entry_id", "credential_id", "share_id"))
    entry = models.get_entry(int(entry_raw)) if entry_raw.isdigit() else None
    job = {
        "name": " ".join(str(form.get("name") or "").split())[:80],
        "enabled": 1 if form.get("enabled") == "on" else 0,
        "entry_id": entry["id"] if entry and entry["type"] == "host" else None,
        "credential_id": int(cred_raw) if cred_raw.isdigit() and models.get_ansible_credential(int(cred_raw)) else None,
        "share_id": int(share_raw) if share_raw.isdigit() and models.get_backup_share(int(share_raw)) else None,
        "ssh_port": num("ssh_port", 22),
        "paths": paths,
        "excludes": _lines(form.get("excludes")),
        "target_dir": file_backup.clean_dir(str(form.get("target_dir") or "")),
        "cron": " ".join(str(form.get("cron") or "").split()),
        "keep_days": num("keep_days", 30),
        "use_sudo": 1 if form.get("use_sudo") == "on" else 0,
        "skip_links": 1 if form.get("skip_links") == "on" else 0,
        "bwlimit": str(form.get("bwlimit") or "").strip()[:40],
    }
    if not job["name"]:
        errors.insert(0, "Bitte einen Namen eingeben.")
    if not job["entry_id"]:
        errors.append("Bitte eine Maschine wählen.")
    if not job["credential_id"]:
        errors.append("Bitte Zugangsdaten wählen (angelegt unter Ansible → Zugangsdaten).")
    if not job["share_id"]:
        errors.append("Bitte ein Ziel-Share wählen.")
    if not paths and not errors:
        errors.append("Bitte mindestens einen Pfad angeben.")
    if job["ssh_port"] is None or not 1 <= job["ssh_port"] <= 65535:
        errors.append("Der SSH-Port muss zwischen 1 und 65535 liegen.")
    if job["keep_days"] is None or job["keep_days"] > 3650:
        errors.append("„Versionen behalten“ muss zwischen 0 und 3650 Tagen liegen.")
    if job["cron"]:
        problem = ansible.validate_cron(job["cron"])
        if problem:
            errors.append(problem)
    if job["bwlimit"] and not all(ch.isalnum() or ch in ".:-, " for ch in job["bwlimit"]):
        errors.append("Bandbreite: z.B. „10M“ oder „08:00,1M 23:00,off“.")
    if entry and not job["target_dir"]:
        job["target_dir"] = file_backup.default_target_dir(entry)
    if errors:
        return _job_form(request, {**(existing or {}), **job, "id": existing["id"] if existing else None},
                         " ".join(errors))
    if existing:
        models.update_file_backup_job(existing["id"], **job)
        job_id = existing["id"]
        audit.log("backup", "datei_backup_geaendert", actor=user["username"], name=job["name"])
    else:
        job_id = models.create_file_backup_job(**job)
        audit.log("backup", "datei_backup_angelegt", actor=user["username"], name=job["name"],
                  maschine=entry["name"] if entry else None, pfade=", ".join(paths))
    scheduler.sync_backup_jobs()
    if form.get("next"):
        return redirect(_safe_next(form, "/backup/files"))
    return _back(msg=f"Job „{job['name']}“ gespeichert.")


@router.post("/backup/files/jobs/{job_id}/delete")
async def job_delete(request: Request, job_id: int) -> RedirectResponse:
    user = require_user(request)
    job = models.get_file_backup_job(job_id)
    if not job:
        return _back(error="Job nicht gefunden.")
    if backup_runs.active("file", job_id):
        return _back(error="Der Job läuft gerade — erst abbrechen oder warten.")
    models.delete_file_backup_job(job_id)
    scheduler.sync_backup_jobs()
    audit.log("backup", "datei_backup_geloescht", actor=user["username"], name=job["name"])
    return _back(msg=f"Job „{job['name']}“ gelöscht. Die gesicherten Dateien auf dem Share bleiben.")


@router.post("/backup/files/jobs/{job_id}/run")
async def job_run(request: Request, job_id: int) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    job = models.get_file_backup_job(job_id)
    if not job:
        return _back(error="Job nicht gefunden.")
    dry_run = form.get("dry_run") == "1"
    run_id = file_backup.start_run(job_id, "manual", user["username"], dry_run=dry_run)
    if run_id is None:
        running = backup_runs.active("file", job_id)
        return redirect(f"/backup/runs/{running['id']}?error=Der Job läuft bereits.") if running else _back(error="Start nicht möglich.")
    audit.log("backup", "datei_backup_gestartet", actor=user["username"], name=job["name"], probelauf=dry_run or None)
    return redirect(f"/backup/runs/{run_id}")


@router.post("/backup/files/jobs/{job_id}/test")
async def job_test(request: Request, job_id: int) -> RedirectResponse:
    require_user(request)
    job = models.get_file_backup_job(job_id)
    if not job:
        return _back(error="Job nicht gefunden.")
    ok, text = await run_in_threadpool(file_backup.test_source, job)
    return _back(msg=f"{job['name']}: {text}" if ok else "", error="" if ok else f"{job['name']}: {text}")


# --- Historie und Läufe (beide Arten) --------------------------------------------------------

HISTORY_FILTERS = {"": None, "file": backup_runs.FILE_KINDS, "dockhand": backup_runs.DOCKHAND_KINDS}


@router.get("/backup/history")
def history_page(request: Request) -> HTMLResponse:
    require_user(request)
    kind = request.query_params.get("art") or ""
    status = request.query_params.get("status") or ""
    before = request.query_params.get("vor") or ""
    kinds = HISTORY_FILTERS.get(kind) if kind in HISTORY_FILTERS else [kind] if kind in backup_runs.KIND_LABELS else None
    runs = models.list_backup_runs(limit=101, kinds=kinds, status=status if status in backup_runs.STATUS_LABELS else None,
                                   before_id=int(before) if before.isdigit() else None)
    more = len(runs) > 100
    runs = runs[:100]
    return render(request, "backup_history.html", runs=runs, more=more, kind=kind, status=status,
                  kind_labels=backup_runs.KIND_LABELS, labels=backup_runs.STATUS_LABELS, variants=backup_runs.STATUS_VARIANT,
                  summary_text=file_backup.summary_text, duration=backup_runs.duration_text)


@router.get("/backup/runs/{run_id}")
def run_page(request: Request, run_id: int) -> HTMLResponse:
    require_user(request)
    run = models.get_backup_run(run_id)
    if not run:
        return redirect("/backup/history?error=Lauf nicht gefunden.")
    text, size, cut = backup_runs.tail(run_id)
    job = None
    back = "/backup/history"
    if run["kind"] == "file" and run["job_id"]:
        job = models.get_file_backup_job(run["job_id"])
        back = "/backup/files"
    elif run["kind"].startswith("dockhand_") and run["connection_id"]:
        back = f"/backup/dockhand/{run['connection_id']}"
    return render(request, "backup_run.html", run=run, log=text, log_size=size, cut=cut, job=job, back=back,
                  finished=run["status"] in backup_runs.FINISHED, kind_label=backup_runs.KIND_LABELS.get(run["kind"], run["kind"]),
                  labels=backup_runs.STATUS_LABELS, variants=backup_runs.STATUS_VARIANT,
                  summary_text=file_backup.summary_text, duration=backup_runs.duration_text,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/backup/runs/{run_id}/output")
def run_output(request: Request, run_id: int, offset: int = 0) -> JSONResponse:
    require_user(request)
    run = models.get_backup_run(run_id)
    if not run:
        return JSONResponse({"error": "not found"}, status_code=404)
    text, end = backup_runs.read_log(run_id, offset, 1_000_000)
    return JSONResponse({"text": text, "length": end,
                         "status": run["status"], "finished": run["status"] in backup_runs.FINISHED},
                        headers={"Cache-Control": "no-store"})


@router.get("/backup/runs/{run_id}/log")
def run_log_download(request: Request, run_id: int) -> Response:
    require_user(request)
    run = models.get_backup_run(run_id)
    path = backup_runs.log_path(run_id)
    if not run or not path.exists():
        return redirect("/backup/history?error=Log nicht gefunden.")
    return FileResponse(path, media_type="text/plain; charset=utf-8", filename=f"backup-lauf-{run_id}.log")


@router.post("/backup/runs/{run_id}/cancel")
async def run_cancel(request: Request, run_id: int) -> RedirectResponse:
    user = require_user(request)
    if await run_in_threadpool(backup_runs.cancel, run_id):
        audit.log("backup", "lauf_abgebrochen", actor=user["username"], lauf=run_id)
        return redirect(f"/backup/runs/{run_id}?msg=Abbruch angefordert.")
    return redirect(f"/backup/runs/{run_id}?error=Der Lauf ist schon beendet.")
