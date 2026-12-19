"""Pi-hole: Sync vom Master auf die Replikas, Blocklisten, Allow-/Denylist (Logik: app/pihole_sync.py, app/pihole_lists.py)."""
from app import ansible
from app import audit
from app import domain_info
from app import models
from app import pihole_lists
from app import pihole_sync
from app import pihole_update
from app import scheduler
from app import settings
from app.targets import AdapterError
from datetime import datetime
from datetime import timezone
from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from typing import Optional
from urllib.parse import urlencode
import json
import re

from app.web import format_datetime, redirect, render, require_user

router = APIRouter()


# --- Pi-hole: Sync (Master → Replikas), Stand, Gravity, Update ----------------

def _pihole_settings_ctx() -> dict:
    update_mapping = pihole_sync.update_hosts()
    return {
        "targets": pihole_sync.pihole_targets(),
        "master_id": pihole_sync.master_id(),
        "items": pihole_sync.selected_items(),
        "excluded": pihole_sync.excluded_ids(),
        "gravity_items": pihole_sync.GRAVITY_ITEMS,
        "config_items": pihole_sync.CONFIG_ITEMS,
        "values": settings.all_effective(),
        "credentials": models.list_ansible_credentials(),
        "host_entries": sorted(models.list_entries(type_="host"), key=lambda e: e["name"]),
        "update_hosts": update_mapping,
        "auto_hosts": {t["id"]: pihole_sync.auto_host_entry(t) for t in pihole_sync.pihole_targets()},
    }


@router.get("/pihole")
def pihole_page(request: Request) -> HTMLResponse:
    require_user(request)
    jobs = models.list_pihole_jobs(limit=15)
    labels = {t["id"]: t["label"] for t in models.list_targets(kind="pihole")}
    return render(request, "pihole.html", tab="overview", jobs=jobs, target_labels=labels,
                  running=any(j["status"] in ("queued", "running") for j in jobs),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"),
                  **_pihole_settings_ctx())


@router.get("/pihole/status")
def pihole_status(request: Request) -> HTMLResponse:
    """Live-Stand aller Pi-holes (HTML-Fragment, wird von /pihole nachgeladen)."""
    require_user(request)
    data = pihole_sync.overview()
    for row in data["rows"]:
        target = row["target"]
        if not row.get("skipped"):
            pihole_update.remember(target["id"], row.get("version"), row.get("error"))
        row["update_method"] = pihole_update.method_for(target, row.get("version"))
        row["host_entry"] = pihole_sync.host_entry_for(target)
        row["gravity_job"] = models.active_pihole_job("gravity", target["id"])
        row["change_texts"] = [pihole_sync.describe(c) for c in row.get("changes", [])]
        if row.get("gravity_last"):
            row["gravity_last_text"] = format_datetime(
                datetime.fromtimestamp(row["gravity_last"], tz=timezone.utc).isoformat())
    return render(request, "_pihole_status.html", **data,
                  credential_id=settings.get("pihole_update_credential_id"),
                  update_job=pihole_update.active_job(),
                  dockhand_enabled=bool(models.list_dockhand_connections(enabled_only=True)),
                  max_age=settings.get_int("pihole_gravity_max_age_days"))


@router.post("/pihole/settings")
async def pihole_settings_submit(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    before = settings.all_effective()
    targets = {t["id"]: t for t in pihole_sync.pihole_targets()}
    master = str(form.get("master") or "")
    if master and (not master.isdigit() or int(master) not in targets):
        return redirect("/pihole?error=Unbekanntes Master-Ziel.")
    settings.set("pihole_master_target_id", master)
    settings.set("pihole_sync_items", ",".join(k for k in pihole_sync.ALL_ITEMS if form.get(f"item_{k}") == "on"))
    settings.set("pihole_sync_excluded", ",".join(
        str(tid) for tid in targets if str(tid) != master and form.get(f"include_{tid}") != "on"))
    settings.set("pihole_sync_enabled", "1" if form.get("pihole_sync_enabled") == "on" else "0")
    settings.set("pihole_sync_gravity", "1" if form.get("pihole_sync_gravity") == "on" else "0")
    for key, low in (("pihole_sync_interval_minutes", 5), ("pihole_gravity_max_age_days", 1)):
        raw = str(form.get(key) or "").strip()
        if raw.isdigit():
            settings.set(key, str(max(low, int(raw))))
    mapping = {str(tid): int(str(form.get(f"host_{tid}"))) for tid in targets
               if str(form.get(f"host_{tid}") or "").isdigit()}
    settings.set("pihole_update_hosts", json.dumps(mapping))
    after = settings.all_effective()
    for key in after:
        if key.startswith("pihole_") and before.get(key) != after.get(key):
            audit.log("pihole", "einstellung_geaendert", actor=user["username"], schluessel=key,
                      alt=before.get(key), neu=after.get(key))
    scheduler.reschedule_pihole()
    return redirect("/pihole?msg=Einstellungen gespeichert")


@router.post("/pihole/sync")
async def pihole_sync_start(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    dry_run = form.get("dry_run") == "1"
    master, replicas = pihole_sync.roles()
    if not master or not replicas:
        return redirect("/pihole?error=Erst einen Master und mindestens eine Replika festlegen.")
    job_id = pihole_sync.start_sync(trigger=f"manuell:{user['username']}", actor=user["username"], dry_run=dry_run)
    if job_id is None:
        return redirect("/pihole?error=Es läuft bereits ein Sync.")
    return redirect(f"/pihole/jobs/{job_id}")


@router.post("/pihole/gravity")
async def pihole_gravity_start(request: Request) -> RedirectResponse:
    """Gravity (Blocklisten neu laden) auf einem Pi-hole (`target_id`) oder allen aktiven."""
    user = require_user(request)
    form = await request.form()
    raw = str(form.get("target_id") or "")
    targets = [t for t in pihole_sync.pihole_targets() if t["enabled"] and (raw == "all" or str(t["id"]) == raw)]
    if not targets:
        return redirect("/pihole?error=Kein aktives Pi-hole-Ziel ausgewählt.")
    started = [j for j in (pihole_sync.start_gravity(t, trigger=f"manuell:{user['username']}", actor=user["username"])
                           for t in targets) if j]
    if len(targets) == 1 and started:
        return redirect(f"/pihole/jobs/{started[0]}")
    if not started:
        return redirect("/pihole?error=Gravity läuft dort bereits.")
    return redirect(f"/pihole?msg=Gravity gestartet auf {len(started)} Pi-hole(s)")


@router.post("/pihole/update")
async def pihole_update_start(request: Request) -> RedirectResponse:
    """Pi-holes aktualisieren — nacheinander, Replikas zuerst, Master zuletzt (app/pihole_update.py).
    `target_id`: ein Pi-hole, mehrfach für mehrere, `outdated` (alle mit Update) oder `all`.
    `snapshot`/`gravity` (on) überschreiben die Vorgaben, wenn das Formular sie mitschickt."""
    user = require_user(request)
    form = await request.form()
    raw = [str(v) for v in form.getlist("target_id")]
    back = "/pihole/updates" if form.get("next") != "pihole" else "/pihole"
    known = {t["id"] for t in pihole_sync.pihole_targets() if t["enabled"]}
    if raw in (["all"], ["outdated"]):
        ids, only_outdated = None, raw == ["outdated"]
    else:
        ids = [int(v) for v in raw if v.isdigit() and int(v) in known]
        only_outdated = form.get("only_outdated") == "on"
        if not ids:
            return redirect(f"{back}?error=Kein aktives Pi-hole ausgewählt.")
        chosen = [r for r in pihole_update.rows() if r["target"]["id"] in ids]
        if chosen and all(r["method"]["kind"] == "none" for r in chosen):
            reasons = "; ".join(f"{r['target']['label']}: {r['method']['reason']}" for r in chosen)
            return redirect(f"{back}?error=Kein Weg zum Aktualisieren — {reasons}")
    if only_outdated and ids is None and not any(r["outdated"] for r in pihole_update.rows()):
        return redirect(f"{back}?msg=Alle Pi-holes sind auf dem neuesten Stand (zuletzt geprüft) — nichts zu tun.")
    options = {k: form.get(k) == "on" if form.get(f"{k}_sent") else None for k in ("snapshot", "gravity")}
    job_id = pihole_update.start_rollout(trigger=f"manuell:{user['username']}", actor=user["username"], target_ids=ids,
                                         only_outdated=only_outdated, **options)
    if job_id is None:
        running = pihole_update.active_job()
        if running:
            return redirect(f"/pihole/jobs/{running['id']}?error=Es läuft bereits ein Pi-hole-Update.")
        return redirect(f"{back}?error=Nichts zu aktualisieren.")
    return redirect(f"/pihole/jobs/{job_id}")


@router.get("/pihole/updates")
def pihole_updates_page(request: Request) -> HTMLResponse:
    """Updates aller Pi-holes: Stand, Weg, Rollout-Reihenfolge, Zeitplan und Verlauf."""
    require_user(request)
    rows = pihole_update.rows()
    jobs = models.list_pihole_update_jobs(limit=12)
    history = [{"job": j, "steps": pihole_update.steps_of(j)} for j in jobs]
    return render(request, "pihole_updates.html", tab="updates", rows=rows, history=history,
                  running=pihole_update.active_job(), values=settings.all_effective(),
                  credentials=models.list_ansible_credentials(), credential=pihole_update.credential(),
                  presets=pihole_update.CRON_PRESETS, next_run=scheduler.pihole_update_next_run(),
                  step_labels=pihole_update.STEP_LABELS, step_variant=pihole_update.STEP_VARIANT,
                  role_labels=pihole_update.ROLE_LABELS,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/pihole/updates/check")
def pihole_updates_check(request: Request) -> RedirectResponse:
    """Stand aller Pi-holes jetzt lesen."""
    user = require_user(request)
    outdated = pihole_update.refresh()
    audit.log("pihole", "versionen_geprueft", actor=user["username"], mit_update=outdated)
    return redirect("/pihole/updates?msg=" + (f"{outdated} Pi-hole{'s' if outdated != 1 else ''} mit Update"
                                              if outdated else "Alle Pi-holes sind auf dem neuesten Stand"))


@router.post("/pihole/updates/settings")
async def pihole_updates_settings(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    cron = str(form.get("pihole_auto_update_cron") or "").strip() or settings.DEFAULTS["pihole_auto_update_cron"]
    error = ansible.validate_cron(cron)
    if error:
        return redirect(f"/pihole/updates?error={error}")
    before = settings.all_effective()
    settings.set("pihole_auto_update_cron", cron)
    for key in ("pihole_auto_update", "pihole_update_snapshot", "pihole_update_gravity"):
        settings.set(key, "1" if form.get(key) == "on" else "0")
    hours = str(form.get("pihole_version_check_hours") or "").strip()
    if hours.isdigit():
        settings.set("pihole_version_check_hours", str(min(168, int(hours))))
    credential = str(form.get("pihole_update_credential_id") or "")
    settings.set("pihole_update_credential_id", credential if credential.isdigit() else "")
    after = settings.all_effective()
    for key in after:
        if key.startswith(("pihole_auto", "pihole_update", "pihole_version")) and before.get(key) != after.get(key):
            audit.log("pihole", "einstellung_geaendert", actor=user["username"], schluessel=key,
                      alt=before.get(key), neu=after.get(key))
    scheduler.reschedule_pihole_updates()
    return redirect("/pihole/updates?msg=Einstellungen gespeichert")


# --- Pi-hole: Blocklisten und Allow-/Denylist -----------------------------------

def _pihole_target_param(raw) -> Optional[int]:
    raw = str(raw or "")
    return int(raw) if raw.isdigit() else None


def _pihole_write_target(form) -> Optional[dict]:
    target = models.get_target(_pihole_target_param(form.get("target_id")) or 0)
    return target if target and target["kind"] == "pihole" and target["enabled"] else None


def _pihole_after_write(target: dict, user: dict, what: str) -> str:
    """Nach einer Änderung am Master: Sync auf die Replikas anstoßen."""
    master, replicas = pihole_sync.roles()
    if not master or master["id"] != target["id"] or not replicas:
        return what
    job_id = pihole_sync.start_sync(trigger=f"manuell:{user['username']}", actor=user["username"])
    if job_id is None:
        return f"{what} — ein Sync läuft gerade, die Replikas folgen beim nächsten Lauf"
    return f"{what} — wird auf {len(replicas)} Replika{'s' if len(replicas) != 1 else ''} übertragen"


def _pihole_back(path: str, target: Optional[dict], msg: Optional[str] = None, error: Optional[str] = None,
                 **extra) -> RedirectResponse:
    params = {k: v for k, v in (("target", target["id"] if target else None), ("msg", msg), ("error", error)) if v}
    params.update({k: v for k, v in extra.items() if v})
    return redirect(path + ("?" + urlencode(params) if params else ""))


def _pihole_groups(form) -> list[int]:
    return sorted({int(g) for g in form.getlist("groups") if str(g).isdigit()}) or [0]


@router.get("/pihole/lists")
def pihole_lists_page(request: Request) -> HTMLResponse:
    require_user(request)
    data = pihole_lists.lists_view(_pihole_target_param(request.query_params.get("target")))
    read_error = data.pop("error", None)
    return render(request, "pihole_lists.html", tab="lists", master_id=pihole_sync.master_id(), **data,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error") or read_error)


@router.post("/pihole/lists/add")
async def pihole_lists_add(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    target = _pihole_write_target(form)
    if not target:
        return _pihole_back("/pihole/lists", None, error="Kein aktives Pi-hole gewählt.")
    list_type = "allow" if form.get("type") == "allow" else "block"
    addresses = [a.strip() for a in str(form.get("address") or "").splitlines() if a.strip()]
    bad = [a for a in addresses if not re.match(r"^(https?|file)://\S+$", a)]
    if not addresses or bad:
        return _pihole_back("/pihole/lists", target, error="Bitte gültige Adressen angeben (http://, https:// oder file://, eine je Zeile)."
                            + (f" Ungültig: {', '.join(bad)}" if bad else ""))
    comment = str(form.get("comment") or "").strip()
    api = pihole_sync.build_api(target)
    added, errors = [], []
    try:
        for address in addresses:
            info = domain_info.list_info(address, list_type)
            try:
                api.add_adlist({"address": address, "type": list_type, "groups": _pihole_groups(form), "enabled": True,
                                "comment": comment or (f"{info['name']} — {info['text']}" if info["category"] != "unknown" else "")})
                added.append(address)
            except AdapterError as exc:
                errors.append(str(exc))
    finally:
        api.close()
    audit.log("pihole", "liste_hinzugefuegt", actor=user["username"], ziel=target["label"], listen=added, fehler=errors)
    if not added:
        return _pihole_back("/pihole/lists", target, error="; ".join(errors))
    if form.get("gravity") == "on":
        pihole_sync.start_gravity(target, trigger=f"manuell:{user['username']}", actor=user["username"])
    msg = _pihole_after_write(target, user, f"{len(added)} Liste{'n' if len(added) != 1 else ''} hinzugefügt"
                              + (" — Gravity lädt sie gerade herunter" if form.get("gravity") == "on" else ""))
    return _pihole_back("/pihole/lists", target, msg=msg, error="; ".join(errors) or None)


def _find_adlist(api, address: str, list_type: str) -> Optional[dict]:
    return next((a for a in api.adlists() if a["address"] == address and a["type"] == list_type), None)


@router.post("/pihole/lists/toggle")
async def pihole_lists_toggle(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    target = _pihole_write_target(form)
    if not target:
        return _pihole_back("/pihole/lists", None, error="Kein aktives Pi-hole gewählt.")
    address, list_type = str(form.get("address") or ""), str(form.get("type") or "block")
    enable = form.get("enabled") == "1"
    api = pihole_sync.build_api(target)
    try:
        current = _find_adlist(api, address, list_type)
        if not current:
            return _pihole_back("/pihole/lists", target, error="Liste nicht mehr vorhanden.")
        api.put_adlist({"address": address, "type": list_type, "comment": current.get("comment") or "",
                        "groups": current.get("groups") or [0], "enabled": enable})
    except AdapterError as exc:
        return _pihole_back("/pihole/lists", target, error=str(exc))
    finally:
        api.close()
    audit.log("pihole", "liste_aktiviert" if enable else "liste_deaktiviert", actor=user["username"],
              ziel=target["label"], liste=address)
    return _pihole_back("/pihole/lists", target, msg=_pihole_after_write(
        target, user, f"Liste {'aktiviert' if enable else 'deaktiviert'} — wirkt nach dem nächsten Gravity-Lauf"))


@router.post("/pihole/lists/delete")
async def pihole_lists_delete(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    target = _pihole_write_target(form)
    if not target:
        return _pihole_back("/pihole/lists", None, error="Kein aktives Pi-hole gewählt.")
    address, list_type = str(form.get("address") or ""), str(form.get("type") or "block")
    api = pihole_sync.build_api(target)
    try:
        api.delete_adlist({"address": address, "type": list_type})
    except AdapterError as exc:
        return _pihole_back("/pihole/lists", target, error=str(exc))
    finally:
        api.close()
    audit.log("pihole", "liste_entfernt", actor=user["username"], ziel=target["label"], liste=address)
    return _pihole_back("/pihole/lists", target, msg=_pihole_after_write(target, user, "Liste entfernt"))


@router.get("/pihole/domains")
def pihole_domains_page(request: Request) -> HTMLResponse:
    require_user(request)
    list_type = "deny" if request.query_params.get("type") == "deny" else "allow"
    data = pihole_lists.domains_view(_pihole_target_param(request.query_params.get("target")), list_type)
    read_error = data.pop("error", None)
    return render(request, "pihole_domains.html", tab="domains", master_id=pihole_sync.master_id(), **data,
                  category_choices=domain_info.CATEGORIES,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error") or read_error)


@router.get("/pihole/domains/explain")
def pihole_domains_explain(request: Request, domain: str = "", type: str = "allow", mode: str = "exact") -> JSONResponse:
    """Vorschau der Erklärung beim Eintippen im Formular."""
    require_user(request)
    value = domain.strip().lower().removeprefix("*.")
    kind = "regex" if mode == "regex" else "exact"
    if mode == "wildcard" and value:
        value, kind = domain_info.wildcard_regex(value), "regex"
    info = domain_info.explain(value or "", kind, "deny" if type == "deny" else "allow") if value else None
    return JSONResponse(info or {})


@router.post("/pihole/domains/add")
async def pihole_domains_add(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    target = _pihole_write_target(form)
    list_type = "deny" if form.get("type") == "deny" else "allow"
    if not target:
        return _pihole_back("/pihole/domains", None, error="Kein aktives Pi-hole gewählt.", type=list_type)
    mode = str(form.get("mode") or "exact")
    entries, errors = [], []
    for raw in str(form.get("domain") or "").split():
        value = raw.strip().lower()
        if mode == "regex":
            try:
                re.compile(raw.strip())
            except re.error as exc:
                errors.append(f"{raw}: kein gültiger regulärer Ausdruck ({exc})")
                continue
            entries.append((raw.strip(), "regex"))
        else:
            value = value.removeprefix("*.").removeprefix("http://").removeprefix("https://").split("/")[0]
            if not domain_info.HOSTNAME.match(value):
                errors.append(f"{raw}: keine gültige Domain")
                continue
            entries.append((domain_info.wildcard_regex(value), "regex") if mode == "wildcard" else (value, "exact"))
    if not entries:
        return _pihole_back("/pihole/domains", target, error="; ".join(errors) or "Bitte eine Domain angeben.", type=list_type)
    comment = str(form.get("comment") or "").strip()
    api = pihole_sync.build_api(target)
    added = []
    try:
        for value, kind in entries:
            text = comment or (domain_info.comment_for(domain_info.explain(value, kind, list_type))
                               if form.get("auto_comment") == "on" else "")
            try:
                api.add_domain({"domain": value, "type": list_type, "kind": kind, "comment": text,
                                "groups": _pihole_groups(form), "enabled": True})
                added.append(value)
            except AdapterError as exc:
                errors.append(str(exc))
    finally:
        api.close()
    audit.log("pihole", "domain_hinzugefuegt", actor=user["username"], ziel=target["label"], liste=list_type,
              domains=added, fehler=errors)
    if not added:
        return _pihole_back("/pihole/domains", target, error="; ".join(errors), type=list_type)
    label = "Allowlist" if list_type == "allow" else "Denylist"
    msg = _pihole_after_write(target, user, f"{len(added)} Eintrag{'' if len(added) == 1 else 'e'} auf der {label}")
    return _pihole_back("/pihole/domains", target, msg=msg, error="; ".join(errors) or None, type=list_type)


def _domain_from_form(form) -> dict:
    return {"domain": str(form.get("domain") or ""), "type": "deny" if form.get("type") == "deny" else "allow",
            "kind": "regex" if form.get("kind") == "regex" else "exact"}


def _find_domain(api, item: dict) -> Optional[dict]:
    return next((d for d in api.domains() if d["domain"] == item["domain"] and d["type"] == item["type"]
                 and d["kind"] == item["kind"]), None)


@router.post("/pihole/domains/{action}")
async def pihole_domains_change(request: Request, action: str) -> RedirectResponse:
    """Einzelne Einträge: `toggle` (an/aus), `delete`, `comment` (Erklärung als Kommentar übernehmen)."""
    user = require_user(request)
    form = await request.form()
    target = _pihole_write_target(form)
    item = _domain_from_form(form)
    if action not in ("toggle", "delete", "comment"):
        return _pihole_back("/pihole/domains", target, error="Unbekannte Aktion.", type=item["type"])
    if not target:
        return _pihole_back("/pihole/domains", None, error="Kein aktives Pi-hole gewählt.", type=item["type"])
    api = pihole_sync.build_api(target)
    try:
        if action == "delete":
            api.delete_domain(item)
            msg = "Eintrag entfernt"
        else:
            current = _find_domain(api, item)
            if not current:
                return _pihole_back("/pihole/domains", target, error="Eintrag nicht mehr vorhanden.", type=item["type"])
            update = {**item, "comment": current.get("comment") or "", "groups": current.get("groups") or [0],
                      "enabled": bool(current.get("enabled"))}
            if action == "toggle":
                update["enabled"] = form.get("enabled") == "1"
                msg = "Eintrag " + ("aktiviert" if update["enabled"] else "deaktiviert")
            else:
                update["comment"] = domain_info.comment_for(domain_info.explain(item["domain"], item["kind"], item["type"]))
                msg = "Erklärung als Kommentar gespeichert"
            api.put_domain(update)
    except AdapterError as exc:
        return _pihole_back("/pihole/domains", target, error=str(exc), type=item["type"])
    finally:
        api.close()
    audit.log("pihole", f"domain_{action}", actor=user["username"], ziel=target["label"], liste=item["type"],
              domain=item["domain"])
    return _pihole_back("/pihole/domains", target, msg=_pihole_after_write(target, user, msg), type=item["type"])


@router.get("/pihole/jobs/{job_id}")
def pihole_job_page(request: Request, job_id: int) -> HTMLResponse:
    require_user(request)
    job = models.get_pihole_job(job_id)
    if not job:
        return redirect("/pihole?error=Auftrag nicht gefunden.")
    target = models.get_target(job["target_id"]) if job["target_id"] else None
    summary = json.loads(job["summary"]) if job["summary"] else {}
    if job["kind"] == "update":
        return render(request, "pihole_update_job.html", job=job, steps=pihole_update.steps_of(job),
                      options=pihole_update.options_of(job), running=job["status"] in ("queued", "running"),
                      step_labels=pihole_update.STEP_LABELS, step_variant=pihole_update.STEP_VARIANT,
                      role_labels=pihole_update.ROLE_LABELS, error=request.query_params.get("error"))
    return render(request, "pihole_job.html", job=job, target=target, summary=summary,
                  running=job["status"] in ("queued", "running"))
