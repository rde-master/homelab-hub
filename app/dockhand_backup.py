"""Backups von Dockhand (https://dockhand.pro/manual, Abschnitt „Backups“) aus dem Hub steuern.

Dockhand sichert Volumes und Compose-Dateien von Containern und Stacks mit restic in
„Ziele“ (restic-Repositories: lokal, SFTP, S3, REST …). Eine **Konfiguration** legt fest, was
wohin gesichert wird und wie viele Snapshots bleiben. Die API (Beta, braucht in Dockhand
`FEAT_BACKUPS_ENABLED=true`) erlaubt alles, was die Oberfläche kann — nur eine **Lauf-Historie
liefert sie nicht**.

Deshalb liegt der **Zeitplan im Hub** (`dockhand_backup_schedules`, Cron je Konfiguration), und
Dockhand bekommt keinen eigenen: der Hub löst jede Sicherung selbst aus, liest den Fortschritt
live mit und legt ihn als Lauf mit vollständigem Log ab (app/backup_runs.py). Ebenso
Wiederherstellung, Datenprüfung, Wartung (check, prune, unlock …) und das Löschen von Snapshots.

Die API-Referenz nennt für die meisten Antworten keine Feldnamen. Gelesen wird deshalb
tolerant (`pick`): mehrere übliche Namen je Feld, und was der Hub nicht deutet, steht im Log
bzw. in der Rohansicht.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from app import audit, backup_runs, models
from app.dockhand import DockhandAuthError, DockhandClient, DockhandError, build_dockhand_client

TASKS = {"check": "Integrität prüfen (check)", "prune": "Platz freigeben (prune)", "unlock": "Sperren lösen (unlock)",
         "stats": "Statistik (stats)", "repair-index": "Index reparieren", "repair-snapshots": "Snapshots reparieren"}
RETENTION_KEYS = [("keepLast", "letzte"), ("keepDaily", "täglich"), ("keepWeekly", "wöchentlich"),
                  ("keepMonthly", "monatlich"), ("keepYearly", "jährlich")]
POST_RESTORE = {"start": "Container starten", "recreate": "Container neu anlegen", "": "nichts tun"}
DISABLED_HINT = ("Dockhand antwortet auf /api/backup nicht. Backups sind in Dockhand eine Beta-Funktion: "
                 "Dockhand mit der Umgebungsvariable FEAT_BACKUPS_ENABLED=true starten (ab Version 1.0.38).")


class DockhandBackupError(Exception):
    pass


def pick(obj: Any, *names: str, default: Any = None) -> Any:
    """Erstes vorhandene Feld (auch verschachtelt mit Punkt, z.B. „summary.total_bytes_processed“)."""
    if not isinstance(obj, dict):
        return default
    for name in names:
        value: Any = obj
        for part in name.split("."):
            value = value.get(part) if isinstance(value, dict) else None
            if value is None:
                break
        if value is not None and value != "":
            return value
    return default


def _int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _time(value: Any) -> Optional[str]:
    """Zeitpunkt als ISO-Text (UTC), egal ob ISO oder Unix-Sekunden/-Millisekunden."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or str(value).isdigit():
        number = float(value)
        if number > 1e12:
            number /= 1000
        return datetime.fromtimestamp(number, timezone.utc).isoformat()
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).isoformat()
    except ValueError:
        return str(value)


# --- Ansichten der Dockhand-Objekte -------------------------------------------------------

def config_view(c: dict) -> dict:
    retention = pick(c, "retention", default={}) or {}
    if isinstance(retention, str):
        try:
            retention = json.loads(retention)
        except ValueError:
            retention = {}
    volumes = pick(c, "selectedVolumes", "volumes", default=[]) or []
    if isinstance(volumes, str):
        try:
            volumes = json.loads(volumes)
        except ValueError:
            volumes = [v.strip() for v in volumes.split(",") if v.strip()]
    return {
        "id": _int(pick(c, "id", "configId")),
        "target": pick(c, "targetName", "target", "name", default="?"),
        "type": pick(c, "type", "targetType", default="container"),
        "environment_id": _int(pick(c, "environmentId", "envId", "environment.id")),
        "destination_id": _int(pick(c, "destinationId", "destination.id")),
        "enabled": bool(pick(c, "enabled", default=True)),
        "all_volumes": bool(pick(c, "allVolumes", default=not volumes)),
        "volumes": list(volumes) if isinstance(volumes, list) else [],
        "stop_before": bool(pick(c, "stopBeforeBackup", default=False)),
        "schedule": pick(c, "schedule", "cron", default="") or "",
        "retention": {k: _int(retention.get(k)) for k, _ in RETENTION_KEYS if isinstance(retention, dict)},
        "tags": pick(c, "tags", default=[]) or [],
        "last_at": _time(pick(c, "lastRunAt", "lastBackupAt", "lastRun.time", "lastRun.startedAt", "lastBackup")),
        "last_status": pick(c, "lastStatus", "lastRun.status", "status"),
        "raw": c,
    }


def destination_view(d: dict) -> dict:
    return {
        "id": _int(pick(d, "id", "destinationId")),
        "name": pick(d, "name", default="?"),
        "repository": pick(d, "repository", "repo", default=""),
        "host_path": pick(d, "hostPath", default=""),
        "flags": pick(d, "flags", default=""),
        "policies": pick(d, "policies", default=""),
        "raw": d,
    }


def snapshot_view(s: dict) -> dict:
    tags = pick(s, "tags", default=[]) or []
    sid = str(pick(s, "id", "snapshotId", "short_id", "shortId", default=""))
    return {
        "id": sid,
        "short": str(pick(s, "short_id", "shortId", default=sid[:8])),
        "time": _time(pick(s, "time", "createdAt", "timestamp", "date")),
        "size": _int(pick(s, "size", "totalSize", "summary.total_bytes_processed", "summary.data_added")),
        "tags": tags if isinstance(tags, list) else [str(tags)],
        "paths": pick(s, "paths", default=[]) or [],
        "host": pick(s, "hostname", "host", default=""),
        "config_id": _int(pick(s, "configId")),
        "raw": s,
    }


def progress_text(data: Any) -> str:
    """Eine Fortschrittsmeldung von Dockhand als Logzeile."""
    if isinstance(data, str):
        return data.strip()
    if not isinstance(data, dict):
        return json.dumps(data, ensure_ascii=False)
    message = pick(data, "message", "msg", "text", "line", "log", "step", "phase", "stage")
    percent = pick(data, "percent", "progress", "percentDone")
    parts = []
    level = str(pick(data, "level", "type", default="") or "").lower()
    if level in ("error", "warn", "warning"):
        parts.append("FEHLER  " if level == "error" else "WARNUNG ")
    if message is not None:
        parts.append(str(message))
    if isinstance(percent, (int, float)):
        value = percent * 100 if 0 < percent <= 1 and isinstance(percent, float) else percent
        parts.append(f"({value:.0f} %)")
    if message is None:
        rest = {k: v for k, v in data.items() if k not in ("percent", "progress", "percentDone")}
        parts.append(json.dumps(rest, ensure_ascii=False)[:2000])
    return " ".join(parts).strip()


def result_status(result: Any) -> tuple[str, Optional[str]]:
    """Ergebnis eines Laufs → (Status des Hubs, Fehlertext)."""
    if not isinstance(result, dict):
        return ("success", None) if result not in (None, False) else ("failed", "kein Ergebnis")
    status = str(pick(result, "status", "result", "state", default="") or "").lower()
    error = pick(result, "error", "message", "reason")
    if not status and "success" in result:
        status = "success" if result["success"] else "error"
    mapped = {"success": "success", "succeeded": "success", "ok": "success", "completed": "success",
              "warning": "partial", "warn": "partial", "partial": "partial", "skipped": "skipped",
              "cancelled": "cancelled", "canceled": "cancelled", "stopped": "cancelled"}.get(status, "failed" if status else "success")
    return mapped, (str(error) if error and mapped != "success" else None)


# --- Zugriff ----------------------------------------------------------------------------

def connections() -> list[dict]:
    return models.list_dockhand_connections(enabled_only=True)


def client_for(connection_id: int) -> tuple[dict, DockhandClient]:
    connection = models.get_dockhand_connection(connection_id)
    if not connection:
        raise DockhandBackupError("Die Dockhand-Verbindung gibt es nicht mehr.")
    return connection, build_dockhand_client(connection)


def explain(exc: Exception) -> str:
    text = str(exc)
    if isinstance(exc, DockhandError) and not isinstance(exc, DockhandAuthError) and "-> 404" in text and "/api/backup" in text:
        return DISABLED_HINT
    return text


def state(connection_id: int) -> dict:
    """Alles für die Seite einer Verbindung: Konfigurationen samt Zeitplan des Hubs, Ziele, Umgebungen."""
    connection, client = client_for(connection_id)
    out: dict = {"connection": connection, "configs": [], "destinations": [], "environments": [], "error": None}
    try:
        try:
            out["environments"] = client.list_environments()
        except DockhandError:
            out["environments"] = []
        out["destinations"] = [destination_view(d) for d in client.backup_destinations()]
        configs = [config_view(c) for c in client.backup_configs()]
    except DockhandError as exc:
        out["error"] = explain(exc)
        return out
    finally:
        client.close()
    envs = {_int(e.get("id")): e.get("name") for e in out["environments"]}
    dests = {d["id"]: d for d in out["destinations"]}
    schedules = {s["config_id"]: s for s in models.list_dockhand_backup_schedules(connection_id)}
    for c in configs:
        c["environment"] = envs.get(c["environment_id"])
        c["destination"] = dests.get(c["destination_id"])
        c["hub"] = schedules.get(c["id"])
        last_id = (c["hub"] or {}).get("last_run_id")
        c["last_run"] = models.get_backup_run(last_id) if last_id else None
        c["running"] = backup_runs.active("dockhand_backup", c["hub"]["id"]) if c["hub"] else None
    out["configs"] = sorted(configs, key=lambda c: (str(c["environment"] or ""), str(c["target"]).lower()))
    out["orphans"] = [s for cid, s in schedules.items() if cid not in {c["id"] for c in configs}]
    return out


def targets(connection_id: int) -> list[dict]:
    """Container und Stacks je Umgebung, für die Auswahl beim Anlegen einer Konfiguration."""
    _, client = client_for(connection_id)
    found = []
    try:
        for env in client.list_environments():
            env_id = _int(env.get("id"))
            stacks: set[str] = set()
            try:
                for stack in client.list_stacks(env_id):
                    name = pick(stack, "name", "stackName", "project")
                    if name:
                        stacks.add(str(name))
            except DockhandError:
                pass
            containers = []
            try:
                for ct in client.list_containers(env_id):
                    name = str(pick(ct, "name", "Names", default="")).lstrip("/")
                    if isinstance(ct.get("Names"), list) and ct["Names"]:
                        name = str(ct["Names"][0]).lstrip("/")
                    if name:
                        containers.append(name)
                    labels = pick(ct, "labels", "Labels", default={}) or {}
                    project = labels.get("com.docker.compose.project") if isinstance(labels, dict) else None
                    if project:
                        stacks.add(project)
            except DockhandError:
                pass
            found.append({"id": env_id, "name": env.get("name"), "containers": sorted(set(containers)),
                          "stacks": sorted(stacks)})
    finally:
        client.close()
    return found


def ensure_manual_in_dockhand(client: DockhandClient, config: dict) -> bool:
    """Hat die Konfiguration in Dockhand einen eigenen Cron, wird er geleert — sonst sicherte sie doppelt."""
    if config_view(config)["schedule"]:
        client.update_backup_config(int(config_view(config)["id"]), schedule="")
        return True
    return False


def save_schedule(connection_id: int, config_id: int, cron: str, enabled: bool, label: str,
                  actor: Optional[str] = None) -> int:
    """Zeitplan des Hubs für eine Konfiguration speichern und Dockhands eigenen leeren."""
    schedule_id = models.upsert_dockhand_backup_schedule(connection_id, config_id, cron=cron.strip(),
                                                         enabled=1 if enabled else 0, label=label)
    if cron.strip():
        _, client = client_for(connection_id)
        try:
            ensure_manual_in_dockhand(client, client.backup_config(config_id))
        finally:
            client.close()
    audit.log("backup", "dockhand_zeitplan_gespeichert", actor=actor, konfiguration=label, cron=cron or "—",
              aktiv=enabled)
    return schedule_id


def adopt_schedule(connection_id: int, config_id: int, actor: Optional[str] = None) -> str:
    """Den Cron, den Dockhand bisher selbst hatte, in den Hub übernehmen (Dockhand dann ohne)."""
    _, client = client_for(connection_id)
    try:
        view = config_view(client.backup_config(config_id))
    finally:
        client.close()
    if not view["schedule"]:
        raise DockhandBackupError("Diese Konfiguration hat in Dockhand keinen Zeitplan.")
    save_schedule(connection_id, config_id, view["schedule"], True, f"{view['target']}", actor)
    return view["schedule"]


# --- Läufe ------------------------------------------------------------------------------

def _execute(run_id: int, connection_id: int, call: Callable[[DockhandClient, Callable[[Any], None],
                                                              Callable[[], bool]], Any],
             stop: Optional[Callable[[DockhandClient], Any]] = None, intro: str = "") -> None:
    """Gemeinsamer Rahmen: Client öffnen, Fortschritt ins Log, Ergebnis bewerten, Endzustand setzen."""
    run = models.get_backup_run(run_id)
    if not run or run["status"] in backup_runs.FINISHED:
        return
    backup_runs.start(run_id)
    log = backup_runs.RunLog(run_id)
    status, error, summary = "failed", None, {}
    client: Optional[DockhandClient] = None
    stopped = threading.Event()
    try:
        connection, client = client_for(connection_id)
        log.line(f"Dockhand „{connection['label']}“ ({connection['url']})")
        if intro:
            log.line(intro)

        def _cancel() -> None:
            stopped.set()
            log.line("[Abbruch angefordert]")
            if stop:
                second = build_dockhand_client(connection)
                try:
                    log.line(f"Dockhand gestoppt: {json.dumps(stop(second), ensure_ascii=False)[:300]}")
                except DockhandError as exc:
                    log.line(f"WARNUNG Stoppen fehlgeschlagen: {exc}")
                finally:
                    second.close()

        backup_runs.register_cancel(run_id, _cancel)
        lines = {"n": 0}

        def _progress(data: Any) -> None:
            lines["n"] += 1
            text = progress_text(data)
            if text:
                log.line(text)

        result = call(client, _progress, stopped.is_set)
        status, error = result_status(result)
        if stopped.is_set() and status != "success":
            status = "cancelled"
        summary = {"result": result if isinstance(result, (dict, list)) else str(result), "progress_lines": lines["n"]}
        log.line("")
        log.line("Ergebnis von Dockhand: " + json.dumps(result, ensure_ascii=False, default=str)[:4000])
    except (DockhandError, DockhandBackupError) as exc:
        error = explain(exc)
        log.line(f"FEHLER  {error}")
    except Exception as exc:  # noqa: BLE001 - der Lauf muss immer einen Endzustand bekommen
        error = f"Unerwarteter Fehler: {type(exc).__name__}: {exc}"
        log.line(f"FEHLER  {error}")
    finally:
        if client:
            client.close()
    log.line(f"Status: {backup_runs.STATUS_LABELS.get(status, status)}" + (f" — {error}" if error else ""))
    log.close()
    backup_runs.finish(run_id, status, summary=summary, error=error)


def _launch(kind: str, label: str, trigger: str, actor: Optional[str], connection_id: int, target: str,
            ref: Optional[str], job_id: Optional[int], worker: Callable[[int], None], background: bool) -> int:
    run_id = backup_runs.create(kind, label, trigger, actor, connection_id=connection_id, target=target, ref=ref,
                                job_id=job_id)
    if background:
        backup_runs.submit(worker, run_id)
    else:
        worker(run_id)
    return run_id


def start_backup(connection_id: int, config_id: int, trigger: str = "manual", actor: Optional[str] = None,
                 background: bool = True) -> Optional[int]:
    """Sicherung einer Konfiguration jetzt auslösen. `None`, wenn sie noch läuft."""
    schedule = models.find_dockhand_backup_schedule(connection_id, config_id)
    if schedule is None:   # jede Konfiguration bekommt einen (leeren) Eintrag, damit die Historie sie findet
        schedule_id = models.upsert_dockhand_backup_schedule(connection_id, config_id, cron="", enabled=1,
                                                             label=f"Konfiguration {config_id}")
        schedule = models.get_dockhand_backup_schedule(schedule_id)
    if backup_runs.active("dockhand_backup", schedule["id"]):
        return None
    connection = models.get_dockhand_connection(connection_id) or {}
    label = schedule.get("label") or f"Konfiguration {config_id}"

    def worker(run_id: int) -> None:
        def call(client: DockhandClient, progress: Callable[[Any], None], stopped: Callable[[], bool]) -> Any:
            try:
                view = config_view(client.backup_config(config_id))
                progress(f"Sichere {view['type']} „{view['target']}“"
                         + (" (Container wird vorher gestoppt)" if view["stop_before"] else ""))
                if view["target"] and view["target"] != "?" and view["target"] != label:
                    models.update_dockhand_backup_schedule(schedule["id"], label=view["target"])
                    models.update_backup_run(run_id, label=view["target"])
            except DockhandError:
                pass
            return client.long_call("POST", f"/api/backup/configs/{config_id}/run", on_progress=progress,
                                    should_stop=stopped)

        _execute(run_id, connection_id, call, stop=lambda c: c.stop_backup_config(config_id))

    run_id = _launch("dockhand_backup", label, trigger, actor, connection_id, connection.get("label", ""),
                     str(config_id), schedule["id"], worker, background)
    models.update_dockhand_backup_schedule(schedule["id"], last_run_id=run_id)
    return run_id


def run_scheduled(schedule_id: int) -> None:
    """Vom Scheduler (Cron des Hubs). Läuft synchron im Scheduler-Thread."""
    schedule = models.get_dockhand_backup_schedule(schedule_id)
    if not schedule or not schedule["enabled"] or not schedule["cron"]:
        return
    connection = models.get_dockhand_connection(schedule["connection_id"])
    if not connection or not connection["enabled"]:
        return
    if backup_runs.active("dockhand_backup", schedule_id):
        audit.log("backup", "dockhand_backup_uebersprungen", konfiguration=schedule["label"], grund="vorheriger Lauf aktiv")
        return
    start_backup(schedule["connection_id"], schedule["config_id"], "schedule", background=False)


def start_restore(connection_id: int, body: dict, label: str, actor: Optional[str] = None,
                  background: bool = True) -> int:
    connection = models.get_dockhand_connection(connection_id) or {}
    intro = "Wiederherstellung: " + json.dumps({k: v for k, v in body.items()}, ensure_ascii=False)

    def worker(run_id: int) -> None:
        _execute(run_id, connection_id,
                 lambda c, progress, stopped: c.long_call("POST", "/api/backup/restore", json=body,
                                                          on_progress=progress, should_stop=stopped),
                 stop=lambda c: c.stop_restore(body.get("snapshotId"), body.get("environmentId")), intro=intro)

    run_id = _launch("dockhand_restore", label, "manual", actor, connection_id, connection.get("label", ""),
                     str(body.get("snapshotId")), None, worker, background)
    audit.log("backup", "dockhand_wiederherstellung_gestartet", actor=actor, lauf=run_id, snapshot=body.get("snapshotId"),
              modus=body.get("mode"), ziel=body.get("targetName"))
    return run_id


def start_verify(connection_id: int, destination_id: int, subset: str, label: str, actor: Optional[str] = None,
                 background: bool = True) -> int:
    connection = models.get_dockhand_connection(connection_id) or {}

    def worker(run_id: int) -> None:
        _execute(run_id, connection_id,
                 lambda c, progress, stopped: c.long_call("POST", f"/api/backup/destinations/{destination_id}/verify",
                                                          json={"dataSubset": subset}, on_progress=progress,
                                                          should_stop=stopped),
                 intro=f"Daten prüfen: {subset} der Daten im Repository lesen und vergleichen")

    return _launch("dockhand_verify", label, "manual", actor, connection_id, connection.get("label", ""),
                   str(destination_id), None, worker, background)


def start_task(connection_id: int, destination_id: int, task: str, label: str, actor: Optional[str] = None,
               background: bool = True) -> int:
    if task not in TASKS:
        raise DockhandBackupError("Unbekannte Wartungsaufgabe.")
    connection = models.get_dockhand_connection(connection_id) or {}

    def worker(run_id: int) -> None:
        _execute(run_id, connection_id,
                 lambda c, progress, stopped: c.long_call("POST", f"/api/backup/destinations/{destination_id}/task",
                                                          json={"task": task}, on_progress=progress,
                                                          should_stop=stopped),
                 intro=f"Wartung: {TASKS[task]}")

    return _launch("dockhand_task", f"{label}: {task}", "manual", actor, connection_id, connection.get("label", ""),
                   str(destination_id), None, worker, background)


def start_delete(connection_id: int, destination_id: int, snapshot_ids: list[str], label: str,
                 actor: Optional[str] = None, background: bool = True) -> int:
    connection = models.get_dockhand_connection(connection_id) or {}

    def call(client: DockhandClient, progress: Callable[[Any], None], _stopped: Callable[[], bool]) -> Any:
        progress(f"Lösche {len(snapshot_ids)} Snapshot(s): {', '.join(snapshot_ids)}")
        if len(snapshot_ids) == 1:
            return client.delete_snapshot(snapshot_ids[0], destination_id)
        result = client.delete_snapshots(destination_id, snapshot_ids)
        for sid in result.get("deleted") or []:
            progress(f"gelöscht: {sid}")
        for sid in result.get("skipped") or []:
            progress(f"WARNUNG übersprungen: {sid}")
        if result.get("skipped") and result.get("success", True):
            result = {**result, "status": "warning"}
        return result

    def worker(run_id: int) -> None:
        _execute(run_id, connection_id, call)

    return _launch("dockhand_delete", label, "manual", actor, connection_id, connection.get("label", ""),
                   str(destination_id), None, worker, background)
