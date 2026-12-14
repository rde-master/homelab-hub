"""Ansible: Playbook-Quellen, Playbooks, Zugangsdaten, Läufe, Zeitpläne (Logik: app/ansible.py)."""
from app import ansible
from app import audit
from app import models
from app import scheduler
from app import settings
from app import setup_actions
from apscheduler.triggers.cron import CronTrigger
from datetime import datetime
from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from typing import Optional
from urllib.parse import urlencode
import json
import shutil

from app.web import redirect, render, require_user

router = APIRouter()


# --- Ansible (Playbooks aus GitLab, Inventar = Maschinen, Zugangsdaten-Speicher) ---
#
# Wie die anderen Integrationen: eigene Tabellen, kein Teil von reconcile.py.
# Ein Lauf entsteht nur durch ausdrücklichen Klick oder einen angelegten
# Zeitplan (siehe app/ansible.py, app/scheduler.py).

ANSIBLE_CRON_PRESETS = [
    ("Stündlich", "0 * * * *"),
    ("Täglich 03:00", "0 3 * * *"),
    ("Montag bis Freitag 06:00", "0 6 * * 1-5"),
    ("Sonntag 03:00", "0 3 * * 0"),
    ("Monatlich am 1. um 03:00", "0 3 1 * *"),
]


def _ansible_hosts() -> list[dict]:
    return [e for e in models.list_entries(type_="host") if e["enabled"]]


def _next_fire(cron: str) -> Optional[str]:
    try:
        nxt = CronTrigger.from_crontab(cron).get_next_fire_time(None, datetime.now().astimezone())
    except ValueError:
        return None
    return nxt.strftime("%d.%m.%Y, %H:%M") if nxt else None


def _ansible_form_context(repo_id: Optional[int]) -> dict:
    """Gemeinsame Auswahllisten für „Starten“ und „Zeitplan“."""
    repos = models.list_ansible_repos(enabled_only=True)
    repo = next((r for r in repos if r["id"] == repo_id), repos[0] if repos else None)
    playbooks, repo_error = [], None
    if repo:
        root = ansible.repo_dir(repo["id"])
        try:
            if not (root / ".git").exists():
                ansible.sync_repo(repo)
            playbooks = ansible.list_playbooks(root)
        except (ansible.AnsibleError, ValueError) as exc:
            repo_error = str(exc)
    return dict(repos=repos, repo=repo, playbooks=playbooks, repo_error=repo_error,
                credentials=models.list_ansible_credentials(), hosts=_ansible_hosts(),
                cron_presets=ANSIBLE_CRON_PRESETS)


def _ansible_selection(form) -> tuple[Optional[dict], str, Optional[dict], list[dict], Optional[str]]:
    """Liest Repository, Playbook, Zugangsdaten und Maschinen aus einem Formular."""
    def _int(name: str) -> Optional[int]:
        try:
            return int(str(form.get(name, "")))
        except ValueError:
            return None
    repo = models.get_ansible_repo(_int("repo_id") or 0)
    credential = models.get_ansible_credential(_int("credential_id") or 0)
    playbook = str(form.get("playbook", "")).strip()
    entries = []
    for raw in form.getlist("entry_id"):
        entry = models.get_entry(int(raw)) if str(raw).isdigit() else None
        if entry and entry["type"] == "host" and entry["enabled"]:
            entries.append(entry)
    error = None
    if not repo:
        error = "Bitte eine Playbook-Quelle wählen."
    elif not playbook:
        error = "Bitte ein Playbook wählen."
    elif not credential:
        error = "Bitte Zugangsdaten wählen."
    elif not entries:
        error = "Bitte mindestens eine Maschine wählen."
    return repo, playbook, credential, entries, error


@router.get("/ansible")
def ansible_overview(request: Request) -> HTMLResponse:
    require_user(request)
    runs = models.list_ansible_runs(limit=50)
    return render(request, "ansible.html", runs=runs, tab="runs",
                  active=any(r["status"] not in ansible.FINISHED for r in runs),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/ansible/run")
def ansible_run_form(request: Request) -> HTMLResponse:
    require_user(request)
    repo_id = request.query_params.get("repo")
    ctx = _ansible_form_context(int(repo_id) if repo_id and repo_id.isdigit() else None)
    preselected = {int(i) for i in request.query_params.getlist("host") if i.isdigit()}
    return render(request, "ansible_run_form.html", tab="runs", preselected=preselected,
                  selected_playbook=request.query_params.get("playbook", ""),
                  check_mode=False, selected_credential=None, error=request.query_params.get("error"), **ctx)


@router.post("/ansible/run")
async def ansible_run_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    repo, playbook, credential, entries, error = _ansible_selection(form)
    check_mode = form.get("check_mode") == "on"
    if not error:
        try:
            ansible.resolve_playbook(ansible.repo_dir(repo["id"]), playbook)
        except ansible.AnsibleError as exc:
            error = str(exc)
    if error:
        ctx = _ansible_form_context(repo["id"] if repo else None)
        return render(request, "ansible_run_form.html", tab="runs", error=error, check_mode=check_mode,
                      preselected={e["id"] for e in entries}, selected_playbook=playbook,
                      selected_credential=credential["id"] if credential else None, **ctx)
    run_id = ansible.create_run(repo=repo, playbook=playbook, credential=credential,
                                hosts=[ansible.entry_host(e) for e in entries], check_mode=check_mode,
                                trigger="manual", actor=user["username"])
    audit.log("ansible", "lauf_gestartet", actor=user["username"], lauf=run_id, playbook=playbook,
              maschinen=[e["name"] for e in entries], check_mode=check_mode)
    ansible.submit(run_id)
    return redirect(f"/ansible/runs/{run_id}")


def _host_ansible_runs(entry: dict, limit: int = 10) -> list[dict]:
    """Letzte Ansible-Läufe, an denen diese Maschine beteiligt war."""
    if entry["type"] != "host":
        return []
    found = []
    for run in models.list_ansible_runs(limit=300):
        if any(h.get("name") == entry["name"] for h in json.loads(run["hosts"])):
            found.append(run)
            if len(found) >= limit:
                break
    return found


@router.post("/ansible/runs/{run_id}/rerun")
def ansible_run_rerun(request: Request, run_id: int) -> RedirectResponse:
    user = require_user(request)
    run = models.get_ansible_run(run_id)
    if not run:
        return redirect("/ansible?error=Lauf nicht gefunden.")
    repo = models.get_ansible_repo(run["repo_id"]) if run["repo_id"] else None
    credential = models.get_ansible_credential(run["credential_id"]) if run["credential_id"] else None
    if (not repo and not ansible.is_builtin(run["playbook"])) or not credential:
        return redirect(f"/ansible/runs/{run_id}?error=Quelle oder Zugangsdaten wurden inzwischen gelöscht — "
                        "bitte über „Playbook starten“ neu auswählen.")
    hosts = []
    for old in json.loads(run["hosts"]):
        entry = models.get_entry_by_name(old["name"])
        if entry and entry["type"] == "host" and entry["enabled"]:
            hosts.append(ansible.entry_host(entry))
    if not hosts:
        return redirect(f"/ansible/runs/{run_id}?error=Keine der Maschinen existiert noch oder ist aktiv.")
    new_id = ansible.create_run(repo=repo, playbook=run["playbook"], credential=credential, hosts=hosts,
                                check_mode=bool(run["check_mode"]), trigger="manual", actor=user["username"],
                                extra_vars=ansible.run_extra_vars(run) or None)
    audit.log("ansible", "lauf_wiederholt", actor=user["username"], lauf=new_id, vorlage=run_id,
              playbook=run["playbook"], maschinen=[h["name"] for h in hosts])
    ansible.submit(new_id)
    return redirect(f"/ansible/runs/{new_id}")


@router.get("/ansible/runs/{run_id}")
def ansible_run_detail(request: Request, run_id: int) -> HTMLResponse:
    require_user(request)
    run = models.get_ansible_run(run_id)
    if not run:
        return redirect("/ansible?error=Lauf nicht gefunden.")
    return render(request, "ansible_run.html", run=run, tab="runs", hosts=json.loads(run["hosts"]),
                  finished=run["status"] in ansible.FINISHED,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/ansible/runs/{run_id}/output")
def ansible_run_output(request: Request, run_id: int, offset: int = 0) -> JSONResponse:
    require_user(request)
    run = models.get_ansible_run(run_id)
    if not run:
        return JSONResponse({"error": "not found"}, status_code=404)
    output = run["output"]
    return JSONResponse({"text": output[max(offset, 0):], "length": len(output), "status": run["status"],
                         "exit_code": run["exit_code"], "finished": run["status"] in ansible.FINISHED})


# Playbook-Quellen (GitLab)

@router.get("/ansible/repos")
def ansible_repos(request: Request) -> HTMLResponse:
    require_user(request)
    repos = models.list_ansible_repos()
    commits = {r["id"]: ansible.current_commit(r["id"]) for r in repos}
    return render(request, "ansible_repos.html", repos=repos, commits=commits, tab="repos",
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/ansible/repos/new")
def ansible_repo_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "ansible_repo_form.html", repo=None, tab="repos", error=None)


def _ansible_repo_fields(form) -> dict:
    return dict(
        label=str(form.get("label", "")).strip(),
        url=str(form.get("url", "")).strip().rstrip("/"),
        project=str(form.get("project", "")).strip().strip("/"),
        branch=str(form.get("branch", "")).strip() or "main",
        verify_tls=1 if form.get("verify_tls") == "on" else 0,
    )


@router.post("/ansible/repos/new")
async def ansible_repo_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    fields = _ansible_repo_fields(form)
    if not fields["label"] or not fields["url"] or not fields["project"]:
        return render(request, "ansible_repo_form.html", repo=None, tab="repos",
                      error="Bezeichnung, GitLab-Adresse und Projektpfad sind Pflicht.")
    if not fields["url"].startswith(("http://", "https://")):
        return render(request, "ansible_repo_form.html", repo=None, tab="repos",
                      error="Die GitLab-Adresse muss mit http:// oder https:// beginnen.")
    if fields["url"].endswith(".git"):
        return render(request, "ansible_repo_form.html", repo=None, tab="repos",
                      error="Die GitLab-Adresse ist nur der Server (z. B. https://gitlab.example.com) — der Projektpfad gehört ins Feld darunter.")
    if ansible.project_path_error(fields["project"]):
        return render(request, "ansible_repo_form.html", repo=None, tab="repos",
                      error=ansible.project_path_error(fields["project"]))
    token = str(form.get("secret", ""))
    repo_id = models.create_ansible_repo(**fields, enabled=1, secret=settings.encrypt_secret(token) if token else None)
    audit.log("ansible", "quelle_angelegt", actor=user["username"], label=fields["label"])
    return redirect(f"/ansible/repos/{repo_id}?msg=neu_angelegt")


@router.get("/ansible/repos/{repo_id}")
def ansible_repo_edit_form(request: Request, repo_id: int) -> HTMLResponse:
    require_user(request)
    repo = models.get_ansible_repo(repo_id)
    if not repo:
        return redirect("/ansible/repos")
    return render(request, "ansible_repo_form.html", repo=repo, tab="repos", error=request.query_params.get("error"),
                  msg=request.query_params.get("msg"), commit=ansible.current_commit(repo_id),
                  playbooks=ansible.list_playbooks(ansible.repo_dir(repo_id)))


@router.post("/ansible/repos/{repo_id}")
async def ansible_repo_edit_submit(request: Request, repo_id: int) -> HTMLResponse:
    user = require_user(request)
    repo = models.get_ansible_repo(repo_id)
    if not repo:
        return redirect("/ansible/repos")
    form = await request.form()
    fields = _ansible_repo_fields(form)
    fields["enabled"] = 1 if form.get("enabled") == "on" else 0
    if form.get("secret_clear") == "on":
        fields["secret"] = None
    elif form.get("secret"):
        fields["secret"] = settings.encrypt_secret(str(form.get("secret")))
    if not fields["label"] or not fields["url"] or not fields["project"]:
        return redirect(f"/ansible/repos/{repo_id}?error=Bezeichnung, GitLab-Adresse und Projektpfad sind Pflicht.")
    if fields["url"].endswith(".git"):
        return redirect(f"/ansible/repos/{repo_id}?error=Die GitLab-Adresse ist nur der Server (z. B. https://gitlab.example.com) — der Projektpfad gehört ins Feld darunter.")
    if ansible.project_path_error(fields["project"]):
        return redirect(f"/ansible/repos/{repo_id}?error={ansible.project_path_error(fields['project'])}")
    models.update_ansible_repo(repo_id, **fields)
    audit.log("ansible", "quelle_geaendert", actor=user["username"], label=fields["label"])
    return redirect(f"/ansible/repos/{repo_id}?msg=gespeichert")


@router.post("/ansible/repos/{repo_id}/sync")
def ansible_repo_sync(request: Request, repo_id: int) -> RedirectResponse:
    user = require_user(request)
    repo = models.get_ansible_repo(repo_id)
    if not repo:
        return redirect("/ansible/repos")
    try:
        commit = ansible.sync_repo(repo)
    except (ansible.AnsibleError, ValueError) as exc:
        audit.log("ansible", "abruf_fehlgeschlagen", actor=user["username"], label=repo["label"])
        return redirect(f"/ansible/repos/{repo_id}?error={exc}")
    count = len(ansible.list_playbooks(ansible.repo_dir(repo_id)))
    audit.log("ansible", "abruf", actor=user["username"], label=repo["label"], commit=commit)
    return redirect(f"/ansible/repos/{repo_id}?msg=Abgerufen (Commit {commit}), {count} Playbook(s) gefunden.")


@router.post("/ansible/repos/{repo_id}/delete")
def ansible_repo_delete(request: Request, repo_id: int) -> RedirectResponse:
    user = require_user(request)
    repo = models.get_ansible_repo(repo_id)
    if repo:
        if any(s["repo_id"] == repo_id for s in models.list_ansible_schedules()):
            return redirect(f"/ansible/repos/{repo_id}?error=Die Quelle wird noch von einem Zeitplan verwendet.")
        models.delete_ansible_repo(repo_id)
        shutil.rmtree(ansible.repo_dir(repo_id), ignore_errors=True)
        audit.log("ansible", "quelle_geloescht", actor=user["username"], label=repo["label"])
    return redirect("/ansible/repos?msg=geloescht")


# Playbooks: Übersicht, anlegen, bearbeiten — gespeichert als Commit in GitLab.

def _playbook_repo(request: Request, raw=None) -> Optional[dict]:
    raw = str(raw if raw is not None else request.query_params.get("repo", ""))
    repo = models.get_ansible_repo(int(raw)) if raw.isdigit() else None
    return repo if repo and repo["enabled"] else None


@router.get("/ansible/playbooks")
def ansible_playbooks(request: Request) -> HTMLResponse:
    require_user(request)
    last_runs: dict[tuple, dict] = {}
    for run in models.list_ansible_runs(limit=500):  # neueste zuerst
        last_runs.setdefault((run["repo_id"], run["playbook"]), run)
    groups = []
    for repo in models.list_ansible_repos(enabled_only=True):
        root = ansible.repo_dir(repo["id"])
        error = None
        try:
            if not (root / ".git").exists():
                ansible.sync_repo(repo)
        except (ansible.AnsibleError, ValueError) as exc:
            error = str(exc)
        items = [{**ansible.playbook_summary(root, p), "last_run": last_runs.get((repo["id"], p))}
                 for p in ansible.list_playbooks(root)]
        groups.append({"repo": repo, "commit": ansible.current_commit(repo["id"]), "playbooks": items,
                       "error": error, "writable": bool(repo.get("secret"))})
    builtin = [{**ansible.playbook_summary(ansible.builtin_dir(), p),
                "last_run": last_runs.get((None, ansible.BUILTIN_PREFIX + p))}
               for p in ansible.list_playbooks(ansible.builtin_dir())]
    setup = {a: {**info, "current": settings.get(info["setting"]), **setup_actions.describe(a)}
             for a, info in setup_actions.ACTIONS.items()}
    return render(request, "ansible_playbooks.html", tab="playbooks", groups=groups, builtin=builtin,
                  builtin_label=ansible.BUILTIN_LABEL, setup=setup, setup_choices=setup_actions.playbook_choices(),
                  credentials=models.list_ansible_credentials(), setup_credential=settings.get("setup_credential_id"),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/ansible/playbooks/sync")
async def ansible_playbooks_sync(request: Request) -> RedirectResponse:
    user = require_user(request)
    repo = _playbook_repo(request, (await request.form()).get("repo"))
    if not repo:
        return redirect("/ansible/playbooks?error=Quelle nicht gefunden.")
    try:
        commit = await run_in_threadpool(ansible.sync_repo, repo)   # nicht in der Ereignisschleife blockieren
    except (ansible.AnsibleError, ValueError) as exc:
        return redirect("/ansible/playbooks?" + urlencode({"error": f"{repo['label']}: {exc}"}))
    audit.log("ansible", "abruf", actor=user["username"], label=repo["label"], commit=commit)
    return redirect("/ansible/playbooks?" + urlencode({"msg": f"{repo['label']}: abgerufen (Commit {commit})."}))


def _playbook_editor(request: Request, repo: Optional[dict], *, path: str, content: str, create: bool,
                     base_hash: Optional[str] = None, error: Optional[str] = None, msg: Optional[str] = None,
                     check: Optional[tuple] = None, message: str = "", readonly: bool = False) -> HTMLResponse:
    return render(request, "ansible_playbook_form.html", tab="playbooks", repo=repo, path=path, content=content,
                  create=create, base_hash=base_hash, error=error, msg=msg, check=check, message=message,
                  readonly=readonly, repos=models.list_ansible_repos(enabled_only=True),
                  commit=ansible.current_commit(repo["id"]) if repo else None)


@router.get("/ansible/playbooks/new")
def ansible_playbook_new(request: Request) -> HTMLResponse:
    require_user(request)
    repos = models.list_ansible_repos(enabled_only=True)
    repo = _playbook_repo(request) or (repos[0] if repos else None)
    if not repo:
        return redirect("/ansible/repos?error=Zuerst eine Playbook-Quelle anlegen.")
    return _playbook_editor(request, repo, path=request.query_params.get("path", "playbooks/"),
                            content=ansible.PLAYBOOK_TEMPLATE, create=True)


@router.get("/ansible/playbooks/edit")
def ansible_playbook_edit(request: Request) -> HTMLResponse:
    require_user(request)
    path = request.query_params.get("path", "")
    if request.query_params.get("builtin") == "1":
        try:
            content = ansible.resolve_builtin(ansible.BUILTIN_PREFIX + path).read_text(encoding="utf-8")
        except ansible.AnsibleError as exc:
            return redirect("/ansible/playbooks?" + urlencode({"error": str(exc)}))
        return _playbook_editor(request, None, path=path, content=content, create=False, readonly=True)
    repo = _playbook_repo(request)
    if not repo:
        return redirect("/ansible/playbooks?error=Quelle nicht gefunden.")
    sync_error = None
    try:
        ansible.sync_repo(repo)  # mit dem aktuellen Stand aus GitLab anfangen
    except (ansible.AnsibleError, ValueError) as exc:
        sync_error = f"Aktueller Stand nicht abrufbar, gezeigt wird der zuletzt geholte: {exc}"
    try:
        content = ansible.read_playbook(repo, path)
    except ansible.AnsibleError as exc:
        return redirect("/ansible/playbooks?" + urlencode({"error": str(exc)}))
    return _playbook_editor(request, repo, path=path, content=content, create=False,
                            base_hash=ansible.content_hash(content), error=sync_error,
                            msg=request.query_params.get("msg"))


@router.post("/ansible/playbooks/save")
async def ansible_playbook_save(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    repo = _playbook_repo(request, form.get("repo"))
    create = form.get("create") == "1"
    path = str(form.get("path", "")).strip().strip("/") if create else str(form.get("path", ""))
    content = str(form.get("content", ""))
    message = str(form.get("message", ""))
    base_hash = str(form.get("base_hash", "")) or None
    if not repo:
        return redirect("/ansible/playbooks?error=Quelle nicht gefunden.")

    def again(**kw) -> HTMLResponse:
        return _playbook_editor(request, repo, path=path, content=content, create=create, base_hash=base_hash,
                                message=message, **kw)

    if form.get("action") == "check":
        return again(check=ansible.syntax_check(repo, path, content))
    try:
        commit = ansible.save_playbook(repo, path, content, author=user["username"], message=message,
                                       base_hash=base_hash, create=create)
    except (ansible.AnsibleError, ValueError) as exc:
        return again(error=str(exc))
    audit.log("ansible", "playbook_angelegt" if create else "playbook_geaendert", actor=user["username"],
              quelle=repo["label"], playbook=path, commit=commit)
    return redirect("/ansible/playbooks/edit?" + urlencode(
        {"repo": repo["id"], "path": path, "msg": f"In GitLab gespeichert (Commit {commit})."}))


@router.post("/ansible/playbooks/delete")
async def ansible_playbook_delete(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    repo = _playbook_repo(request, form.get("repo"))
    path = str(form.get("path", ""))
    if not repo:
        return redirect("/ansible/playbooks?error=Quelle nicht gefunden.")
    if any(s["repo_id"] == repo["id"] and s["playbook"] == path for s in models.list_ansible_schedules()):
        return redirect("/ansible/playbooks?" + urlencode(
            {"error": f"{path} wird noch von einem Zeitplan verwendet und wurde nicht gelöscht."}))
    try:
        commit = ansible.delete_playbook(repo, path, author=user["username"])
    except (ansible.AnsibleError, ValueError) as exc:
        return redirect("/ansible/playbooks?" + urlencode({"error": str(exc)}))
    audit.log("ansible", "playbook_geloescht", actor=user["username"], quelle=repo["label"], playbook=path,
              commit=commit)
    return redirect("/ansible/playbooks?" + urlencode({"msg": f"{path} gelöscht (Commit {commit})."}))


# Zugangsdaten-Speicher

@router.get("/ansible/credentials")
def ansible_credentials(request: Request) -> HTMLResponse:
    require_user(request)
    return render(request, "ansible_credentials.html", credentials=models.list_ansible_credentials(), tab="credentials",
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/ansible/credentials/new")
def ansible_credential_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    return _credential_form(request, None)


def _credential_form(request: Request, credential: Optional[dict], **kw) -> HTMLResponse:
    return render(request, "ansible_credential_form.html", credential=credential, tab="credentials",
                  kinds=ansible.CREDENTIAL_KINDS, become_methods=ansible.BECOME_METHODS,
                  error=kw.get("error", request.query_params.get("error")), msg=request.query_params.get("msg"),
                  values=kw.get("values") or {})


def _credential_fields(form, existing: Optional[dict]) -> tuple[dict, Optional[str]]:
    """Formular → Spalten. Neue Geheimnisse nur, wenn angegeben (bzw. Schlüssel erzeugen)."""
    kind = str(form.get("kind") or (existing or {}).get("kind") or "password")
    if kind not in ansible.CREDENTIAL_KINDS:
        return {}, "Unbekannte Art."
    method = str(form.get("become_method") or "sudo")
    fields = dict(label=str(form.get("label", "")).strip(), username=str(form.get("username", "")).strip(),
                  kind=kind, become_method=method if method in ansible.BECOME_METHODS else "sudo")
    if not fields["label"] or not fields["username"]:
        return {}, "Bezeichnung und Benutzer sind Pflicht."
    if kind == "password":
        if form.get("secret"):
            fields.update(secret=settings.encrypt_secret(str(form.get("secret"))), public_key=None)
        elif not existing or existing["kind"] != "password":
            return {}, "Bitte ein Passwort angeben."
    else:
        comment = f"homelab-hub-{fields['label'].lower().replace(' ', '-')}"
        if form.get("key_mode") == "generate":
            private, public = ansible.generate_keypair(comment)
        elif str(form.get("private_key") or "").strip():
            private = str(form.get("private_key")).strip()
            try:
                public = ansible.public_key_for(private, comment)
            except ansible.AnsibleError as exc:
                return {}, str(exc)
        elif existing and existing["kind"] == "ssh_key":
            private = public = None
        else:
            return {}, "Bitte einen privaten Schlüssel einfügen oder „Schlüssel erzeugen“ wählen."
        if private:
            fields.update(secret=settings.encrypt_secret(private), public_key=public)
    if form.get("become_clear") == "on":
        fields["become_secret"] = None
    elif form.get("become_secret"):
        fields["become_secret"] = settings.encrypt_secret(str(form.get("become_secret")))
    if fields["become_method"] == "su" and not fields.get("become_secret") and not (existing or {}).get("become_secret"):
        return {}, "Für „su“ bitte das root-Passwort als Become-Passwort angeben."
    return fields, None


@router.post("/ansible/credentials/new")
async def ansible_credential_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    fields, error = _credential_fields(form, None)
    if error:
        return _credential_form(request, None, error=error, values=dict(form))
    credential_id = models.create_ansible_credential(**fields)
    audit.log("ansible", "zugangsdaten_angelegt", actor=user["username"], label=fields["label"], art=fields["kind"])
    return redirect(f"/ansible/credentials/{credential_id}?msg=neu_angelegt")


@router.get("/ansible/credentials/{credential_id}")
def ansible_credential_edit_form(request: Request, credential_id: int) -> HTMLResponse:
    require_user(request)
    credential = models.get_ansible_credential(credential_id)
    if not credential:
        return redirect("/ansible/credentials")
    return _credential_form(request, credential)


@router.post("/ansible/credentials/{credential_id}")
async def ansible_credential_edit_submit(request: Request, credential_id: int) -> HTMLResponse:
    user = require_user(request)
    credential = models.get_ansible_credential(credential_id)
    if not credential:
        return redirect("/ansible/credentials")
    form = await request.form()
    fields, error = _credential_fields(form, credential)
    if error:
        return redirect(f"/ansible/credentials/{credential_id}?" + urlencode({"error": error}))
    models.update_ansible_credential(credential_id, **fields)
    audit.log("ansible", "zugangsdaten_geaendert", actor=user["username"], label=fields["label"], art=fields["kind"],
              neuer_schluessel=bool(fields.get("public_key")))
    return redirect(f"/ansible/credentials/{credential_id}?msg=gespeichert")


@router.post("/ansible/credentials/{credential_id}/delete")
def ansible_credential_delete(request: Request, credential_id: int) -> RedirectResponse:
    user = require_user(request)
    credential = models.get_ansible_credential(credential_id)
    if credential:
        if any(s["credential_id"] == credential_id for s in models.list_ansible_schedules()):
            return redirect(f"/ansible/credentials/{credential_id}?error=Die Zugangsdaten werden noch von einem Zeitplan verwendet.")
        models.delete_ansible_credential(credential_id)
        audit.log("ansible", "zugangsdaten_geloescht", actor=user["username"], label=credential["label"])
    return redirect("/ansible/credentials?msg=geloescht")


# Zeitpläne

@router.get("/ansible/schedules")
def ansible_schedules(request: Request) -> HTMLResponse:
    require_user(request)
    schedules = models.list_ansible_schedules()
    rows = []
    for s in schedules:
        last = models.get_ansible_run(s["last_run_id"]) if s["last_run_id"] else None
        names = [e["name"] for e in (models.get_entry(i) for i in json.loads(s["entry_ids"])) if e]
        rows.append({"s": s, "last": last, "hosts": names, "next": _next_fire(s["cron"]) if s["enabled"] else None,
                     "repo": models.get_ansible_repo(s["repo_id"])})
    return render(request, "ansible_schedules.html", rows=rows, tab="schedules",
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


def _schedule_form_state(schedule: Optional[dict], form=None) -> dict:
    if form is not None:
        return dict(label=str(form.get("label", "")), cron=str(form.get("cron", "")),
                    selected_playbook=str(form.get("playbook", "")), check_mode=form.get("check_mode") == "on",
                    enabled=form.get("enabled", "on") == "on" if schedule else True,
                    preselected={int(i) for i in form.getlist("entry_id") if i.isdigit()},
                    selected_credential=int(form["credential_id"]) if str(form.get("credential_id", "")).isdigit() else None)
    if schedule:
        return dict(label=schedule["label"], cron=schedule["cron"], selected_playbook=schedule["playbook"],
                    check_mode=bool(schedule["check_mode"]), enabled=bool(schedule["enabled"]),
                    preselected=set(json.loads(schedule["entry_ids"])), selected_credential=schedule["credential_id"])
    return dict(label="", cron="0 3 * * *", selected_playbook="", check_mode=False, enabled=True,
                preselected=set(), selected_credential=None)


@router.get("/ansible/schedules/new")
def ansible_schedule_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    repo_id = request.query_params.get("repo")
    ctx = _ansible_form_context(int(repo_id) if repo_id and repo_id.isdigit() else None)
    return render(request, "ansible_schedule_form.html", schedule=None, tab="schedules", error=None,
                  **_schedule_form_state(None), **ctx)


async def _ansible_schedule_save(request: Request, schedule: Optional[dict]) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    repo, playbook, credential, entries, error = _ansible_selection(form)
    label = str(form.get("label", "")).strip()
    cron = " ".join(str(form.get("cron", "")).split())
    if not error and not label:
        error = "Bitte eine Bezeichnung angeben."
    if not error:
        error = ansible.validate_cron(cron)
    if error:
        ctx = _ansible_form_context(repo["id"] if repo else None)
        return render(request, "ansible_schedule_form.html", schedule=schedule, tab="schedules", error=error,
                      **{**_schedule_form_state(schedule, form), **ctx})
    fields = dict(label=label, repo_id=repo["id"], playbook=playbook, credential_id=credential["id"],
                  entry_ids=json.dumps([e["id"] for e in entries]), cron=cron,
                  check_mode=1 if form.get("check_mode") == "on" else 0,
                  enabled=1 if (schedule is None or form.get("enabled") == "on") else 0)
    if schedule:
        models.update_ansible_schedule(schedule["id"], **fields)
        schedule_id, event = schedule["id"], "zeitplan_geaendert"
    else:
        schedule_id, event = models.create_ansible_schedule(**fields), "zeitplan_angelegt"
    scheduler.sync_ansible_jobs()
    audit.log("ansible", event, actor=user["username"], label=label, cron=cron, playbook=playbook,
              maschinen=[e["name"] for e in entries])
    return redirect(f"/ansible/schedules?msg=gespeichert")


@router.post("/ansible/schedules/new")
async def ansible_schedule_new_submit(request: Request) -> HTMLResponse:
    return await _ansible_schedule_save(request, None)


@router.get("/ansible/schedules/{schedule_id}")
def ansible_schedule_edit_form(request: Request, schedule_id: int) -> HTMLResponse:
    require_user(request)
    schedule = models.get_ansible_schedule(schedule_id)
    if not schedule:
        return redirect("/ansible/schedules")
    repo_id = request.query_params.get("repo")
    ctx = _ansible_form_context(int(repo_id) if repo_id and repo_id.isdigit() else schedule["repo_id"])
    return render(request, "ansible_schedule_form.html", schedule=schedule, tab="schedules", error=None,
                  **_schedule_form_state(schedule), **ctx)


@router.post("/ansible/schedules/{schedule_id}")
async def ansible_schedule_edit_submit(request: Request, schedule_id: int) -> HTMLResponse:
    schedule = models.get_ansible_schedule(schedule_id)
    if not schedule:
        require_user(request)
        return redirect("/ansible/schedules")
    return await _ansible_schedule_save(request, schedule)


@router.post("/ansible/schedules/{schedule_id}/run")
def ansible_schedule_run_now(request: Request, schedule_id: int) -> RedirectResponse:
    user = require_user(request)
    schedule = models.get_ansible_schedule(schedule_id)
    if not schedule:
        return redirect("/ansible/schedules")
    scheduler.run_ansible_schedule_now(schedule_id)
    audit.log("ansible", "zeitplan_manuell", actor=user["username"], label=schedule["label"])
    return redirect("/ansible?msg=Zeitplan gestartet.")


@router.post("/ansible/schedules/{schedule_id}/delete")
def ansible_schedule_delete(request: Request, schedule_id: int) -> RedirectResponse:
    user = require_user(request)
    schedule = models.get_ansible_schedule(schedule_id)
    if schedule:
        models.delete_ansible_schedule(schedule_id)
        scheduler.sync_ansible_jobs()
        audit.log("ansible", "zeitplan_geloescht", actor=user["username"], label=schedule["label"])
    return redirect("/ansible/schedules?msg=geloescht")
