"""Läufe des Abgleichs und das Protokoll."""
from app import audit
from app import models
from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
import json

from app.web import redirect, render, require_user

router = APIRouter()


# --- Läufe ---------------------------------------------------------------

@router.get("/runs")
def runs_list(request: Request) -> HTMLResponse:
    require_user(request)
    runs = models.list_runs()
    for r in runs:
        r["summary"] = json.loads(r["summary"]) if r["summary"] else {}
    active = any(r["status"] == "running" for r in runs)
    return render(request, "runs.html", runs=runs, active=active)


@router.get("/runs/{run_id}")
def run_detail(request: Request, run_id: int) -> HTMLResponse:
    require_user(request)
    run = models.get_run(run_id)
    if not run:
        return redirect("/runs")
    run = dict(run)
    run["summary"] = json.loads(run["summary"]) if run["summary"] else {}
    actions = models.list_actions(run_id)
    targets_by_id = {t["id"]: t for t in models.list_targets()}
    entries_by_id = {e["id"]: e for e in models.list_entries()}
    for a in actions:
        a["target_label"] = targets_by_id.get(a["target_id"], {}).get("label") if a["target_id"] else None
        a["entry_name"] = entries_by_id.get(a["entry_id"], {}).get("name") if a["entry_id"] else None
    active = run["status"] == "running"
    return render(request, "run_detail.html", run=run, actions=actions, active=active)


# --- Protokoll -------------------------------------------------------------

@router.get("/audit")
def audit_list(request: Request) -> HTMLResponse:
    require_user(request)
    category = request.query_params.get("category") or None
    since = request.query_params.get("since") or None
    until = request.query_params.get("until") or None
    entries = models.list_audit(category=category, since=since, until=until)
    for e in entries:
        e["detail"] = json.loads(e["detail"]) if e["detail"] else {}
    return render(request, "audit.html", entries=entries, category=category, since=since, until=until,
                  categories=sorted(audit.CATEGORIES))
