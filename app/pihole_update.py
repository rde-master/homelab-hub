"""Pi-hole-Updates: Stand je Pi-hole, Weg zum Aktualisieren und der Rollout.

Ein Rollout aktualisiert die Pi-holes **nacheinander** — erst die Replikas, der
Master zuletzt — und prüft nach jedem, ob es wieder antwortet. Schlägt eines fehl,
bricht der Rollout ab: So beantwortet immer mindestens ein Pi-hole DNS, und ein
kaputtes Update erreicht nicht alle Instanzen.

Zwei Wege je Pi-hole (`method_for`):

- **Ansible** — Installation direkt auf der Maschine oder im LXC: eingebautes
  Playbook `pihole_update.yml` (`pihole -up`) auf der zugeordneten Maschine, auf
  Wunsch vorher ein Proxmox-Snapshot;
- **Dockhand** — Pi-hole im Docker-Container: Dockhand zieht das neue Image und
  legt den Container neu an.

Der Rollout ist ein Pi-hole-Auftrag der Art `update` (Tabelle pihole_jobs);
`summary` trägt die Schritte als JSON, `output` das Protokoll. Den zuletzt
gelesenen Versionsstand hält `pihole_versions` — Handlungsbedarf und
Benachrichtigungen lesen nur dort, ohne die Pi-holes zu fragen.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from app import ansible, audit, models, notify, pihole_sync, settings, update_status
from app.targets import AdapterError

PLAYBOOK = ansible.BUILTIN_PREFIX + "pihole_update.yml"
HEALTH_TIMEOUT = 180.0        # so lange darf ein Pi-hole nach dem Update brauchen, bis die API antwortet
CONTAINER_TIMEOUT = 1800.0    # Dockhand: Image ziehen und Container neu anlegen
SETTLE_SECONDS = 15.0         # Pause zwischen zwei Pi-holes, damit DNS sich setzt
POLL_SECONDS = 3.0

STEP_LABELS = {"pending": "wartet", "running": "läuft", "success": "aktualisiert", "current": "schon aktuell",
               "skipped": "übersprungen", "failed": "fehlgeschlagen", "aborted": "nicht ausgeführt"}
STEP_VARIANT = {"pending": "neutral", "running": "info", "success": "success", "current": "success",
                "skipped": "neutral", "failed": "error", "aborted": "neutral"}
METHOD_LABELS = {"ansible": "Ansible", "docker": "Dockhand", "none": "kein Weg"}
ROLE_ORDER = {"replica": 0, "excluded": 1, "master": 2}
ROLE_LABELS = {"master": "Master", "replica": "Replika", "excluded": "nicht synchronisiert"}
# Eigener Arbeiter: ein Rollout kann lange laufen und soll Sync und Gravity nicht blockieren.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pihole-update")
CRON_PRESETS = [("30 4 * * 0", "sonntags 4:30"), ("30 4 * * *", "täglich 4:30"), ("30 4 1 * *", "monatlich am 1., 4:30"),
                ("30 4 * * 1-5", "werktags 4:30")]


# --- Versionsstand ---------------------------------------------------------------------

def version_text(info: Optional[dict]) -> str:
    """„Core v6.0.4 → v6.0.5 · FTL v6.1 → v6.2“ — nur, was veraltet ist (sonst alles)."""
    if not info:
        return ""
    components = info.get("components") or []
    behind = [c for c in components if c.get("outdated")]
    stale = bool(behind or info.get("docker_outdated"))
    parts = [f"{c['label']} {c['local']}" + (f" → {c['remote']}" if c.get("outdated") else "")
             for c in (behind if stale else components)]
    if info.get("docker") and (info.get("docker_outdated") or not stale):
        parts.append(f"Docker {info['docker']}" + (f" → {info['docker_remote']}" if info.get("docker_outdated") else ""))
    return " · ".join(parts)


def read_version(target: dict) -> dict:
    """Live über die API — {"data": _version_info, "error"}; nie eine Ausnahme."""
    api = pihole_sync.build_api(target)
    try:
        return {"data": pihole_sync._version_info(api.version()), "error": None}
    except AdapterError as exc:
        return {"data": None, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - eine kaputte Antwort darf die Übersicht nicht verhindern
        return {"data": None, "error": f"Unerwartete Antwort: {type(exc).__name__}: {exc}"}
    finally:
        api.close()


def remember(target_id: int, data: Optional[dict], error: Optional[str] = None) -> None:
    """Gelesenen Stand merken (auch aus der Live-Übersicht unter /pihole)."""
    models.save_pihole_version(target_id, data, error)


def refresh(targets: Optional[list[dict]] = None) -> int:
    """Stand aller aktiven Pi-holes lesen und merken. Zurück: wie viele ein Update haben."""
    outdated = 0
    targets = targets if targets is not None else pihole_sync.pihole_targets()
    if not targets:
        return 0
    for target in targets:
        if not target["enabled"]:
            continue
        found = read_version(target)
        remember(target["id"], found["data"], found["error"])
        outdated += 1 if (found["data"] or {}).get("outdated") else 0
    notify.changed()
    return outdated


def run_scheduled_check() -> None:
    try:
        refresh()
    except Exception as exc:  # noqa: BLE001 - der Scheduler soll weiterlaufen
        audit.log("pihole", "versionspruefung_fehler", fehler=str(exc))


# --- Weg zum Aktualisieren -------------------------------------------------------------

def credential() -> Optional[dict]:
    """SSH-Zugangsdaten für `pihole -up`: eigene Auswahl, sonst die Standard-Zugangsdaten."""
    for key in ("pihole_update_credential_id", "setup_credential_id"):
        raw = str(settings.get(key) or "")
        if raw.isdigit():
            found = models.get_ansible_credential(int(raw))
            if found:
                return found
    return None


def _pihole_container(entry: dict) -> Optional[tuple[int, dict, dict]]:
    """(Verbindung, Umgebung, Container) des Pi-hole-Containers auf der Maschine."""
    try:
        found = update_status.host_environment(entry)
    except Exception:  # noqa: BLE001 - Dockhand-Stand nicht geladen
        found = None
    if not found:
        return None
    connection_id, env, _ = found
    for container in env.get("containers") or []:
        image = str(container.get("image") or "").lower()
        if "pihole/pihole" in image or "pi-hole" in image:
            return connection_id, env, container
    for container in env.get("containers") or []:
        if "pihole" in str(container.get("name") or "").lower():
            return connection_id, env, container
    return None


def method_for(target: dict, info: Optional[dict] = None) -> dict:
    """Wie sich dieses Pi-hole aktualisieren lässt:
    {"kind": ansible|docker|none, "label", "reason", "entry", "container"}."""
    entry = pihole_sync.host_entry_for(target)
    is_docker = bool((info or {}).get("docker"))
    if is_docker:
        found = _pihole_container(entry) if entry else None
        if found:
            connection_id, env, container = found
            return {"kind": "docker", "label": f"Dockhand · {env.get('name')} · {container.get('name')}", "reason": "",
                    "entry": entry, "container": {"connection_id": connection_id, "environment_id": env["id"],
                                                  "id": container.get("id"), "name": container.get("name"),
                                                  "image": container.get("image")}}
        reason = ("Pi-hole läuft in Docker, der Container ist in Dockhand nicht zu finden — "
                  "die Maschine mit ihrer Dockhand-Umgebung verknüpfen" if entry else
                  "Pi-hole läuft in Docker — keine Maschine zugeordnet (Pi-hole-Einstellungen)")
        return {"kind": "none", "label": "", "reason": reason, "entry": entry, "container": None}
    if not entry:
        return {"kind": "none", "label": "", "reason": "Keine Maschine zugeordnet (Pi-hole-Einstellungen)",
                "entry": None, "container": None}
    if not credential():
        return {"kind": "none", "label": "", "reason": "Keine SSH-Zugangsdaten ausgewählt (Pi-hole-Einstellungen)",
                "entry": entry, "container": None}
    return {"kind": "ansible", "label": f"Ansible · {entry['name']}", "reason": "", "entry": entry, "container": None}


def role_of(target: dict) -> str:
    master, replicas = pihole_sync.roles()
    if master and target["id"] == master["id"]:
        return "master"
    return "replica" if any(r["id"] == target["id"] for r in replicas) else "excluded"


# --- Übersicht ---------------------------------------------------------------------------

def rows() -> list[dict]:
    """Alle aktiven Pi-holes in Rollout-Reihenfolge (Replikas, übrige, Master zuletzt),
    mit gemerktem Stand, Weg und letztem Update — liest nur gespeicherten Stand."""
    last = _last_steps()
    running = active_job()
    out = []
    for target in pihole_sync.pihole_targets():
        if not target["enabled"]:
            continue
        cached = models.get_pihole_version(target["id"]) or {}
        info = cached.get("data")
        role = role_of(target)
        out.append({"target": target, "role": role, "role_label": ROLE_LABELS[role], "info": info,
                    "error": cached.get("error"), "checked_at": cached.get("checked_at"),
                    "outdated": bool((info or {}).get("outdated")), "text": version_text(info),
                    "method": method_for(target, info), "last": last.get(target["id"]),
                    "job": running})
    out.sort(key=lambda r: (ROLE_ORDER[r["role"]], r["target"]["label"].lower()))
    return out


def _last_steps() -> dict[int, dict]:
    """Letzter abgeschlossener Schritt je Pi-hole aus den Rollouts (neueste zuerst)."""
    found: dict[int, dict] = {}
    for job in models.list_pihole_update_jobs(limit=30):
        for step in steps_of(job):
            if step["target_id"] not in found and step["status"] in ("success", "current", "failed"):
                found[step["target_id"]] = {**step, "job_id": job["id"], "at": job["finished_at"] or job["created_at"]}
    return found


def problems() -> list[dict]:
    """Pi-holes mit verfügbarem Update — für Handlungsbedarf und Benachrichtigungen (Art „updates“)."""
    out = []
    for row in rows():
        if row["outdated"]:
            out.append({"id": f"pihole|{row['target']['id']}|updates", "kind": "updates", "state": "warn",
                        "name": row["target"]["label"], "what": "Pi-hole", "reason": "Update verfügbar: " + row["text"],
                        "path": "/pihole/updates", "target_id": row["target"]["id"], "method": row["method"]["kind"],
                        "method_reason": row["method"]["reason"], "role": row["role_label"],
                        "entry_id": (row["method"]["entry"] or {}).get("id")})
    return out


def entry_rows(entry: dict) -> list[dict]:
    """Pi-holes, die auf dieser Maschine laufen (für den Updates-Reiter der Maschine)."""
    return [r for r in rows() if (r["method"]["entry"] or {}).get("id") == entry["id"]]


# --- Rollout -----------------------------------------------------------------------------

def active_job() -> Optional[dict]:
    return models.active_pihole_job("update")


def steps_of(job: Optional[dict]) -> list[dict]:
    if not job or not job.get("summary"):
        return []
    try:
        return (json.loads(job["summary"]) or {}).get("steps") or []
    except (ValueError, AttributeError):
        return []


def options_of(job: Optional[dict]) -> dict:
    try:
        return (json.loads(job["summary"]) or {}).get("options") or {} if job and job.get("summary") else {}
    except (ValueError, AttributeError):
        return {}


def plan(target_ids: Optional[list[int]] = None) -> list[dict]:
    """Schritte in Rollout-Reihenfolge — `target_ids` None = alle aktiven Pi-holes."""
    steps = []
    for row in rows():
        target = row["target"]
        if target_ids is not None and target["id"] not in target_ids:
            continue
        steps.append({"target_id": target["id"], "label": target["label"], "role": row["role"],
                      "method": row["method"]["kind"], "method_label": row["method"]["label"] or row["method"]["reason"],
                      "status": "pending", "before": row["text"], "after": "", "message": "", "run_id": None,
                      "started": None, "finished": None})
    return steps


def start_rollout(trigger: str, actor: Optional[str] = None, target_ids: Optional[list[int]] = None,
                  only_outdated: bool = True, snapshot: Optional[bool] = None,
                  gravity: Optional[bool] = None) -> Optional[int]:
    """Rollout anlegen und im Hintergrund ausführen. `None`, wenn schon einer läuft
    oder es nichts zu tun gibt."""
    if active_job():
        return None
    steps = plan(target_ids)
    if not steps:
        return None
    options = {"only_outdated": only_outdated,
               "snapshot": settings.get_bool("pihole_update_snapshot") if snapshot is None else snapshot,
               "gravity": settings.get_bool("pihole_update_gravity") if gravity is None else gravity}
    job_id = models.create_pihole_job(kind="update", target_id=target_ids[0] if target_ids and len(target_ids) == 1 else None,
                                      trigger=trigger, actor=actor, status="queued", created_at=models.now(),
                                      summary=json.dumps({"steps": steps, "options": options}))
    audit.log("pihole", "update_gestartet", actor=actor, pi_holes=[s["label"] for s in steps], ausloeser=trigger,
              **{k: v for k, v in options.items() if v})
    _executor.submit(run_rollout, job_id)
    return job_id


def run_scheduled() -> None:
    """Automatisches Update nach Zeitplan: nur, wenn ein Pi-hole ein Update hat."""
    try:
        if not refresh():
            return
        if start_rollout(trigger="schedule", only_outdated=True) is None:
            audit.log("pihole", "update_uebersprungen", grund="ein Rollout läuft bereits")
    except Exception as exc:  # noqa: BLE001
        audit.log("pihole", "update_fehler", fehler=str(exc))


def _wait_healthy(target: dict, log: Callable[[str], None]) -> dict:
    """Bis die API wieder antwortet (FTL läuft wieder — es beantwortet DNS und API)."""
    deadline = time.monotonic() + HEALTH_TIMEOUT
    last_error = ""
    while True:
        found = read_version(target)
        if found["data"] is not None:
            return found
        last_error = found["error"] or ""
        if time.monotonic() >= deadline:
            return found
        log(f"  … wartet auf {target['label']} ({last_error[:120]})\n")
        time.sleep(POLL_SECONDS)


def _update_ansible(step: dict, target: dict, method: dict, options: dict, actor: Optional[str],
                    log: Callable[[str], None]) -> Optional[str]:
    """`pihole -up` per Ansible. Zurück: Fehlertext oder None."""
    entry, cred = method["entry"], credential()
    if not cred:
        return "Keine SSH-Zugangsdaten ausgewählt"
    if options.get("snapshot"):
        from app import proxmox_actions
        if not proxmox_actions.available():
            log("  Snapshot: keine Proxmox-Quelle eingerichtet — ohne Snapshot weiter\n")
        else:
            try:
                snap = proxmox_actions.snapshot(entry, proxmox_actions.snapshot_name("vor-pihole-update"),
                                                "Vor dem Pi-hole-Update durch Homelab Hub")
            except proxmox_actions.ActionError as exc:
                return f"Snapshot gescheitert — Update nicht gestartet: {exc}"
            if not snap["done"]:
                return f"Snapshot noch nicht fertig — Update nicht gestartet: {snap['text']}"
            log(f"  {snap['text']}\n")
            step["snapshot"] = snap["name"]
    run_id = ansible.create_run(repo=None, playbook=PLAYBOOK, credential=cred, hosts=[ansible.entry_host(entry)],
                                check_mode=False, trigger="pihole-update", actor=actor,
                                extra_vars={"pihole_gravity": bool(options.get("gravity"))})
    step["run_id"] = run_id
    log(f"  Ansible-Lauf #{run_id}: pihole -up auf {entry['name']}\n")
    ansible.execute_run(run_id)
    run = models.get_ansible_run(run_id) or {}
    if run.get("status") != "success":
        tail = [line for line in (run.get("output") or "").splitlines() if line.strip()][-6:]
        return "Ansible-Lauf fehlgeschlagen" + (": " + " | ".join(tail)[-400:] if tail else "")
    return None


def _update_docker(step: dict, method: dict, actor: Optional[str], log: Callable[[str], None]) -> Optional[str]:
    """Neues Image über Dockhand. Zurück: Fehlertext oder None."""
    c = method["container"]
    if not update_status.start_container_update(c["connection_id"], c["environment_id"], [c["id"]], [c["name"]],
                                                actor=actor):
        return "Für diese Docker-Umgebung läuft bereits eine Aktualisierung"
    log(f"  Dockhand: Image für {c['name']} ziehen und Container neu anlegen …\n")
    deadline = time.monotonic() + CONTAINER_TIMEOUT
    while True:
        job = update_status.container_job(c["connection_id"], c["environment_id"]) or {}
        if job.get("state") != "running":
            break
        if time.monotonic() >= deadline:
            return "Dockhand hat den Container nicht rechtzeitig neu angelegt"
        time.sleep(POLL_SECONDS)
    if job.get("state") != "done":
        return "Dockhand: " + (job.get("error") or "Aktualisierung fehlgeschlagen")
    return None


def run_rollout(job_id: int) -> None:
    job = models.get_pihole_job(job_id)
    if not job:
        return
    data = json.loads(job["summary"] or "{}")
    steps, options = data.get("steps") or [], data.get("options") or {}
    log = pihole_sync._Log(job_id)

    def save() -> None:
        models.update_pihole_job(job_id, summary=json.dumps({"steps": steps, "options": options}))

    models.update_pihole_job(job_id, status="running")
    order = " → ".join(f"{s['label']} ({ROLE_LABELS.get(s['role'], s['role'])})" for s in steps)
    log(f"Pi-hole-Update, nacheinander: {order}\n")
    if options.get("only_outdated"):
        log("Nur Pi-holes mit verfügbarem Update.\n")
    failed = False
    try:
        for index, step in enumerate(steps):
            if failed:
                step.update(status="aborted", message="nicht ausgeführt — ein vorheriges Pi-hole ist gescheitert")
                continue
            target = models.get_target(step["target_id"])
            log(f"\n[{index + 1}/{len(steps)}] {step['label']}\n")
            if not target or not target["enabled"]:
                step.update(status="skipped", message="Ziel gelöscht oder deaktiviert")
                log("  übersprungen: Ziel gelöscht oder deaktiviert\n")
                save()
                continue
            step.update(status="running", started=models.now())
            save()
            log.flush()
            before = read_version(target)
            info = before["data"]
            if info is None:
                step.update(status="failed", message=f"Pi-hole nicht erreichbar: {before['error']}", finished=models.now())
                log(f"  {step['message']}\n")
                failed = True
                save()
                continue
            step["before"] = version_text(info)
            if options.get("only_outdated") and not info.get("outdated"):
                step.update(status="current", message="schon aktuell", after=step["before"], finished=models.now())
                remember(target["id"], info)
                log(f"  schon aktuell ({step['before']})\n")
                save()
                continue
            method = method_for(target, info)
            step.update(method=method["kind"], method_label=method["label"] or method["reason"])
            if method["kind"] == "none":
                step.update(status="skipped", message=method["reason"], finished=models.now())
                log(f"  übersprungen: {method['reason']}\n")
                save()
                continue
            log(f"  vorher: {step['before']}\n")
            save()
            log.flush()
            error = (_update_ansible(step, target, method, options, job["actor"], log) if method["kind"] == "ansible"
                     else _update_docker(step, method, job["actor"], log))
            if error is None:
                after = _wait_healthy(target, log)
                if after["data"] is None:
                    error = f"Pi-hole antwortet nach dem Update nicht mehr: {after['error']}"
                else:
                    remember(target["id"], after["data"])
                    step["after"] = version_text(after["data"])
                    still = after["data"].get("outdated")
                    step["message"] = (f"{step['before']} → {step['after']}" if step["after"] != step["before"]
                                       else "Version unverändert") + (" — noch nicht auf dem neuesten Stand" if still else "")
                    log(f"  nachher: {step['after']}\n  antwortet wieder\n")
            if error:
                step.update(status="failed", message=error, finished=models.now())
                log(f"  FEHLER: {error}\n  Rollout abgebrochen — die übrigen Pi-holes bleiben, wie sie sind.\n")
                failed = True
                save()
                continue
            step.update(status="success", finished=models.now())
            save()
            if any(s["status"] == "pending" for s in steps[index + 1:]):
                log(f"  {int(SETTLE_SECONDS)} s Pause, bevor das nächste Pi-hole drankommt\n")
                log.flush()
                time.sleep(SETTLE_SECONDS)
    except Exception as exc:  # noqa: BLE001 - der Auftrag braucht in jedem Fall einen Endzustand
        failed = True
        log(f"\nUnerwarteter Fehler: {type(exc).__name__}: {exc}\n")
        for step in steps:
            if step["status"] in ("pending", "running"):
                step["status"] = "aborted"
    finally:
        done = sum(1 for s in steps if s["status"] == "success")
        log(f"\n{done} von {len(steps)} Pi-hole{'s' if len(steps) != 1 else ''} aktualisiert"
            + (" — abgebrochen" if failed else "") + "\n")
        log.flush()
        models.update_pihole_job(job_id, status="failed" if failed else "success", finished_at=models.now(),
                                 summary=json.dumps({"steps": steps, "options": options}))
        audit.log("pihole", "update_beendet", actor=job["actor"], status="failed" if failed else "success",
                  ergebnis={s["label"]: STEP_LABELS.get(s["status"], s["status"]) for s in steps})
        notify.changed()
