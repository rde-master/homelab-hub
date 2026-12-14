"""Backup-Überwachung: Sind die Sicherungen der Proxmox-Gäste gelaufen?

Gelesen wird über die API der Proxmox-VE-Quellen. Jobs, Speicher und Tasks
sieht schon die Rolle PVEAuditor — die *Sicherungen selbst* listet Proxmox
aber nur, wenn das Token `Datastore.AllocateSpace` auf dem Speicher und
`VM.Backup` auf dem Gast hat (sonst filtert es sie still heraus, die Liste
ist leer). Dafür gibt es `permission_hint()`:

- `/cluster/backup` — die Backup-Jobs (Zeitplan, Ziel-Speicher, Auswahl:
  alle / VM-IDs / Pool, Ausnahmen, Node, Modus, Aufbewahrung),
- `/storage` + `/nodes/{node}/storage/{s}/status|content` — die Backup-
  Speicher (Proxmox Backup Server, NFS, Verzeichnis) mit Belegung und den
  vorhandenen Sicherungen je Gast (Zeit, Größe, Verifizierung, Schutz),
- `/nodes/{node}/tasks?typefilter=vzdump` — die letzten Backup-Tasks;
  aus dem Log fehlgeschlagener Tasks die Gäste, deren Sicherung scheiterte,
- `/cluster/backup-info/not-backed-up` — Gäste, die kein Job erfasst.

Der Stand wird je Quelle in `backup_snapshots` zwischengespeichert
(Hintergrundjob, Intervall in den Einstellungen, plus „jetzt
aktualisieren“). Bewertet wird erst beim Anzeigen, damit „zu alt“ immer zur
aktuellen Uhrzeit passt:

- **ok** — letzte Sicherung jünger als das Intervall des Jobs + Karenz,
- **warn** — Sicherung vorhanden, aber Verifizierung fehlgeschlagen,
  Task mit Warnungen, oder kein Job mehr (nur alte Sicherungen),
- **error** — von einem Job erfasst, aber zu alt, nie gesichert oder die
  letzte Sicherung ist fehlgeschlagen,
- **none** — weder Job noch Sicherung (bzw. Vorlage).
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Optional

from app import audit, hardware, models, notify, progress, settings
from app.sources import SourceError, build_source_adapter

MAX_BACKUPS_PER_GUEST = 60
MAX_TASKS_PER_NODE = 40
MAX_LOGS_PER_NODE = 4
TASK_LOG_DAYS = 8
_refresh_lock = threading.Lock()

STATE_ORDER = {"error": 3, "warn": 2, "ok": 1, "none": 0}


def grant_commands(source: Optional[dict]) -> list[dict]:
    """Befehle für den Proxmox-Host, die dem Token der Quelle alle Leserechte der Backup-
    Überwachung geben — einzeln, zum Kopieren in der Oberfläche. Bewusst vollständig statt
    minimal, damit sie in jeder Ausgangslage wirken:

    - PVEAuditor *und* HubBackupRead: eine eigene Berechtigung auf „/“ ersetzt, was Benutzer oder
      Token dort bisher über eine Gruppe geerbt haben — nur HubBackupRead zu vergeben nähme also
      Sys.Audit weg (dann 403 auf /cluster/backup).
    - Token *und* Benutzer: bei „Privilege Separation“ gilt die Schnittmenge beider, ohne sie
      zählt nur der Benutzer."""
    token = str((source or {}).get("username") or "").strip()
    if "!" not in token:
        token = "user@realm!tokenname"
    user, name = token.split("!", 1)
    return [
        {"label": "1. Rolle anlegen", "note": "einmal je Proxmox — gibt es sie schon, meldet Proxmox das nur",
         "command": 'pveum role add HubBackupRead --privs "Datastore.Audit Datastore.AllocateSpace VM.Audit VM.Backup"'},
        {"label": "2. Rechte vergeben", "note": "an Token und Benutzer, auf „/“",
         "command": f"pveum acl modify / --tokens '{token}' --users '{user}' --roles PVEAuditor,HubBackupRead"},
        {"label": "3. Prüfen", "note": "in der Ausgabe müssen Sys.Audit, Datastore.AllocateSpace und VM.Backup stehen",
         "command": f"pveum user token permissions '{user}' '{name}' --path /"},
    ]


HINTS = {
    "hidden": ("Keine Sicherung sichtbar — dem API-Token fehlen Rechte",
               "Proxmox liefert keine einzige Sicherung, obwohl Backup-Tasks erfolgreich liefen bzw. der Backup-"
               "Speicher belegt ist. Sicherungen zeigt Proxmox nur Tokens mit Datastore.AllocateSpace auf dem "
               "Speicher und VM.Backup auf dem Gast — die Rolle PVEAuditor reicht dafür nicht, die Liste kommt "
               "dann still leer zurück."),
    "forbidden": ("Abfragen abgelehnt (403) — dem API-Token fehlen Leserechte",
                  "Backup-Jobs und „nicht gesichert“ brauchen Sys.Audit auf „/“; das steckt in der Rolle PVEAuditor."),
}


def permission_hint(source: dict, kinds: list[str]) -> dict:
    """Ein Hinweis je Quelle fürs Dashboard: was fehlt (ggf. beides), und die Befehle, die es beheben."""
    title = HINTS[kinds[0]][0] if len(kinds) == 1 else "Dem API-Token fehlen Rechte"
    return {"kinds": kinds, "source": source, "title": f"{source['label']}: {title}",
            "texts": [HINTS[k][1] for k in kinds], "commands": grant_commands(source)}


STATE_LABELS = {"ok": "in Ordnung", "warn": "Warnung", "error": "Fehler", "none": "nicht gesichert"}


def _now() -> float:
    return time.time()


def _list(value: Any) -> list[str]:
    return [v for v in re.split(r"[,;\s]+", str(value or "")) if v]


# --- Zeitplan → erwarteter Abstand ----------------------------------------------
# Proxmox nutzt Kalender-Ereignisse (systemd-ähnlich): „daily“, „sat 02:00“,
# „mon..fri 21:00“, „*/6:00“, „02,14:30“, „*-*-01 03:00“. Für die Bewertung
# reicht der größte Abstand zwischen zwei Läufen.

_ALIASES = {"minutely": 1 / 60, "hourly": 1, "daily": 24, "weekly": 168, "monthly": 744, "quarterly": 2208,
            "semiannually": 4392, "yearly": 8784, "annually": 8784}
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _weekdays(spec: str) -> Optional[set[int]]:
    days: set[int] = set()
    for part in spec.split(","):
        if ".." in part:
            a, b = part.split("..", 1)
            if a[:3] not in _DAYS or b[:3] not in _DAYS:
                return None
            i, j = _DAYS.index(a[:3]), _DAYS.index(b[:3])
            days.update(range(i, j + 1) if i <= j else [*range(i, 7), *range(0, j + 1)])
        elif part[:3] in _DAYS:
            days.add(_DAYS.index(part[:3]))
        else:
            return None
    return days


def interval_hours(schedule: Optional[str]) -> Optional[float]:
    """Größter Abstand zweier Läufe eines Proxmox-Zeitplans in Stunden
    (None, wenn unverständlich)."""
    text = (schedule or "").strip().lower()
    if not text:
        return None
    if text in _ALIASES:
        return _ALIASES[text]
    tokens = text.split()
    days = _weekdays(tokens[0]) if tokens and tokens[0][:1].isalpha() else None
    if days is not None:
        tokens = tokens[1:]
    elif tokens and tokens[0][:1].isalpha():
        return None
    date_spec = next((t for t in tokens if "-" in t), None)
    time_spec = next((t for t in tokens if ":" in t or t.startswith("*/") or t.replace(",", "").isdigit()), None)
    if date_spec:
        parts = date_spec.split("-")
        if len(parts) == 3 and parts[2] not in ("*", ""):
            return 744 if parts[1] in ("*", "") else 8784
    per_day = 24.0
    if time_spec:
        hour = time_spec.split(":")[0]
        if hour == "*":
            per_day = 1.0
        elif "/" in hour:
            try:
                per_day = float(hour.split("/")[1])
            except ValueError:
                per_day = 24.0
        elif "," in hour:
            hours = sorted({int(h) for h in hour.split(",") if h.isdigit()})
            if len(hours) > 1:
                gaps = [b - a for a, b in zip(hours, hours[1:])] + [24 - hours[-1] + hours[0]]
                per_day = float(max(gaps))
    if days is not None and len(days) < 7:
        ordered = sorted(days)
        gaps = [((ordered[(i + 1) % len(ordered)] - d) % 7) or 7 for i, d in enumerate(ordered)]
        return max(gaps) * 24.0
    return per_day


# --- Auslesen ---------------------------------------------------------------------

def _job_view(job: dict) -> dict:
    selection = "all" if str(job.get("all", "0")) == "1" else "pool" if job.get("pool") else "vmids"
    retention = job.get("prune-backups")
    if isinstance(retention, dict):
        retention = ",".join(f"{k}={v}" for k, v in retention.items())
    if not retention:
        keep = {k: job[k] for k in ("keep-last", "keep-hourly", "keep-daily", "keep-weekly", "keep-monthly",
                                    "keep-yearly", "maxfiles") if job.get(k) not in (None, "")}
        retention = ",".join(f"{k}={v}" for k, v in keep.items()) or None
    return {
        "id": job.get("id"), "schedule": job.get("schedule") or (
            f"{job.get('dow') or ''} {job.get('starttime') or ''}".strip() or None),
        "storage": job.get("storage"), "enabled": str(job.get("enabled", "1")) != "0",
        "mode": job.get("mode") or "snapshot", "selection": selection,
        "vmids": [int(v) for v in _list(job.get("vmid")) if v.isdigit()],
        "exclude": [int(v) for v in _list(job.get("exclude")) if v.isdigit()],
        "pool": job.get("pool"), "node": job.get("node"), "comment": job.get("comment"),
        "next_run": job.get("next-run"), "retention": retention, "compress": job.get("compress"),
        "mailto": job.get("mailto"), "notification": job.get("notification-mode") or job.get("mailnotification"),
    }


def _covered(job: dict, guest: dict, pools: dict[str, set[int]]) -> bool:
    vmid = int(guest["vmid"])
    if job["node"] and guest.get("node") != job["node"]:
        return False
    if job["selection"] == "all":
        return vmid not in job["exclude"]
    if job["selection"] == "pool":
        return vmid in pools.get(job["pool"] or "", set()) and vmid not in job["exclude"]
    return vmid in job["vmids"]


_FAILED_RE = re.compile(r"Backup of VM (\d+) failed\s*-?\s*(.*)", re.I)
_FINISHED_RE = re.compile(r"Finished Backup of VM (\d+)", re.I)


def _task_failures(adapter, node: str, task: dict) -> dict[int, str]:
    """VM-ID → Fehlermeldung aus dem Log eines Backup-Tasks."""
    failures: dict[int, str] = {}
    try:
        lines = adapter.api(f"/nodes/{node}/tasks/{task['upid']}/log?limit=5000") or []
    except SourceError:
        return failures
    for line in lines:
        text = str(line.get("t") or "")
        match = _FAILED_RE.search(text)
        if match:
            failures[int(match.group(1))] = match.group(2).strip() or "fehlgeschlagen"
    return failures


def collect(source: dict) -> dict:
    """Alles Backup-Relevante einer Proxmox-Quelle (Rohstand, unbewertet)."""
    adapter = build_source_adapter(source)
    errors: list[str] = []
    data: dict[str, Any] = {"source": {"id": source["id"], "label": source["label"]}, "errors": errors,
                            "nodes": [], "jobs": [], "storages": [], "guests": [], "tasks": [], "not_backed_up": []}
    try:
        def get(path: str, default: Any = None, required: bool = False) -> Any:
            try:
                return adapter.api(path) or default
            except SourceError as exc:
                if required:
                    raise
                errors.append(str(exc))
                return default

        progress.phase(f"Proxmox „{source['label']}“: Nodes und Backup-Jobs lesen")
        ips = adapter.node_ips()
        nodes = [{"name": n.get("node"), "status": n.get("status"), "ip": ips.get(n.get("node"))}
                 for n in get("/nodes", [], required=True)]
        data["nodes"] = sorted(nodes, key=lambda n: n["name"] or "")
        online = [n["name"] for n in data["nodes"] if n["status"] == "online"]

        raw_jobs = get("/cluster/backup", [])
        data["jobs"] = [_job_view(j) for j in raw_jobs]
        pools: dict[str, set[int]] = {}
        for pool in {j["pool"] for j in data["jobs"] if j["pool"]}:
            info = get(f"/pools/{pool}", {}) or {}
            if isinstance(info, list):  # neuere Versionen: /pools?poolid=
                info = info[0] if info else {}
            pools[pool] = {int(m["vmid"]) for m in info.get("members") or [] if m.get("vmid") is not None}

        progress.phase(f"Proxmox „{source['label']}“: Gäste lesen")
        guests = {}
        for g in adapter.cluster_guests():
            guests[int(g["vmid"])] = {
                "vmid": int(g["vmid"]), "name": g.get("name"), "node": g.get("node"), "type": g.get("type"),
                "status": g.get("status"), "template": bool(g.get("template")), "jobs": [], "backups": [],
                "failures": []}
        for job in data["jobs"]:
            job["guests"] = [vmid for vmid, g in guests.items() if _covered(job, g, pools)]
            for vmid in job["guests"]:
                guests[vmid]["jobs"].append(job["id"])

        progress.phase(f"Proxmox „{source['label']}“: Backup-Speicher und ihre Sicherungen lesen")
        # Backup-Speicher: geteilte (PBS, NFS …) einmal, lokale je Node.
        backups: dict[int, list[dict]] = {}
        for st in get("/storage", []):
            if "backup" not in _list(st.get("content")) or str(st.get("disable", "0")) == "1":
                continue
            allowed = _list(st.get("nodes")) or online
            shared = st.get("type") == "pbs" or str(st.get("shared", "0")) == "1"
            for node in ([n for n in online if n in allowed][:1] if shared else [n for n in online if n in allowed]):
                entry = {"name": st["storage"], "type": st.get("type"), "server": st.get("server"),
                         "datastore": st.get("datastore"), "namespace": st.get("namespace"), "shared": shared,
                         "node": None if shared else node, "total": None, "used": None, "avail": None,
                         "active": None, "count": 0, "size": 0, "error": None, "oldest": None, "newest": None}
                try:
                    status = adapter.api(f"/nodes/{node}/storage/{st['storage']}/status") or {}
                    entry.update(total=status.get("total"), used=status.get("used"), avail=status.get("avail"),
                                 active=bool(status.get("active")))
                    content = adapter.api(f"/nodes/{node}/storage/{st['storage']}/content?content=backup") or []
                except SourceError as exc:
                    entry["error"] = str(exc)
                    content = []
                for item in content:
                    vmid = item.get("vmid")
                    if vmid is None or not item.get("ctime"):
                        continue
                    verification = (item.get("verification") or {}).get("state")
                    backups.setdefault(int(vmid), []).append({
                        "ctime": int(item["ctime"]), "size": item.get("size"), "storage": st["storage"],
                        "verification": verification, "protected": bool(item.get("protected")),
                        "notes": item.get("notes"), "format": item.get("format"), "volid": item.get("volid")})
                    entry["count"] += 1
                    entry["size"] += int(item.get("size") or 0)
                    entry["oldest"] = min(filter(None, [entry["oldest"], int(item["ctime"])]))
                    entry["newest"] = max(filter(None, [entry["newest"], int(item["ctime"])]))
                data["storages"].append(entry)
        for vmid, items in backups.items():
            items.sort(key=lambda b: -b["ctime"])
            if vmid not in guests:  # Gast gelöscht, Sicherungen noch da
                guests[vmid] = {"vmid": vmid, "name": None, "node": None, "type": None, "status": "gelöscht",
                                "template": False, "jobs": [], "backups": [], "failures": [], "orphan": True}
            guests[vmid]["backups"] = items[:MAX_BACKUPS_PER_GUEST]
            guests[vmid]["backup_count"] = len(items)

        progress.phase(f"Proxmox „{source['label']}“: letzte Backup-Tasks lesen")
        # Letzte Backup-Tasks und, wo nicht OK, welche Gäste scheiterten.
        cutoff = _now() - TASK_LOG_DAYS * 86400
        for node in online:
            tasks = get(f"/nodes/{node}/tasks?typefilter=vzdump&limit={MAX_TASKS_PER_NODE}", []) or []
            logs = 0
            for t in tasks:
                status = t.get("status") or ("läuft" if not t.get("endtime") else None)
                task = {"node": node, "upid": t.get("upid"), "start": t.get("starttime"), "end": t.get("endtime"),
                        "status": status, "vmid": int(t["id"]) if str(t.get("id") or "").isdigit() else None,
                        "user": t.get("user"), "failed": []}
                bad = status not in (None, "OK", "läuft")
                if bad and (t.get("starttime") or 0) >= cutoff:
                    failed = {task["vmid"]: status} if task["vmid"] else {}
                    if logs < MAX_LOGS_PER_NODE:
                        failed.update(_task_failures(adapter, node, task))
                        logs += 1
                    task["failed"] = sorted(failed)
                    for vmid, message in failed.items():
                        if vmid in guests:
                            guests[vmid]["failures"].append({"time": t.get("starttime"), "message": message,
                                                             "upid": t.get("upid"), "node": node})
                data["tasks"].append(task)
        data["tasks"].sort(key=lambda t: -(t["start"] or 0))

        data["not_backed_up"] = sorted(int(g["vmid"]) for g in get("/cluster/backup-info/not-backed-up", []) or []
                                       if g.get("vmid") is not None)
        data["guests"] = sorted(guests.values(), key=lambda g: g["vmid"])
    finally:
        adapter.close()
    return data


def refresh(source_id: Optional[int] = None) -> list[str]:
    """Stand aller (oder einer) Proxmox-Quelle(n) neu auslesen. Gibt Fehler zurück."""
    problems = []
    if _refresh_lock.locked():
        progress.phase("Wartet, bis der gerade laufende Abruf fertig ist")
    with _refresh_lock:
        sources = [s for s in models.list_sources(kind="proxmox", enabled_only=True)
                   if source_id is None or s["id"] == source_id]
        progress.plan(len(sources))
        if not sources:
            progress.note("Keine aktive Proxmox-Quelle — nichts abzurufen", state="error")
        for source in sources:
            try:
                data = collect(source)
                progress.phase(f"Proxmox „{source['label']}“: Stand speichern",
                               f"{len(data['guests'])} Gäste, {len(data['jobs'])} Jobs, {len(data['storages'])} Speicher")
                models.set_backup_snapshot(source["id"], "success", data=data)
                for problem in data.get("errors") or []:
                    progress.note(str(problem), state="error")
                progress.tick()
            except Exception as exc:  # eine kaputte Quelle darf die anderen nicht aufhalten
                message = f"{source['label']}: {exc}"
                problems.append(message)
                progress.fail(str(exc))
                progress.note("Der letzte bekannte Stand bleibt stehen")
                progress.tick()
                previous = models.get_backup_snapshot(source["id"])
                models.set_backup_snapshot(source["id"], "failed", data=(previous or {}).get("data"), error=message,
                                           keep_time=True)
    progress.phase("Handlungsbedarf und Home Assistant benachrichtigen")
    notify.changed()
    return problems


def run_scheduled() -> None:
    problems = refresh()
    if problems:
        audit.log("system", "backup_abruf_fehlgeschlagen", fehler=problems)


# --- Bewerten ---------------------------------------------------------------------

def evaluate_guest(guest: dict, jobs: dict[str, dict], now: Optional[float] = None) -> dict:
    """Zustand eines Gasts zum Zeitpunkt `now`."""
    now = now or _now()
    grace = settings.get_int("backup_grace_hours")
    active_jobs = [jobs[j] for j in guest.get("jobs", []) if j in jobs and jobs[j]["enabled"]]
    intervals = [h for h in (interval_hours(j["schedule"]) for j in active_jobs) if h]
    expected = min(intervals) if intervals else (24.0 if active_jobs else None)
    last = guest["backups"][0] if guest.get("backups") else None
    age = (now - last["ctime"]) / 3600 if last else None
    failure = max(guest.get("failures") or [], key=lambda f: f["time"] or 0, default=None)
    failed_after = failure and (not last or (failure["time"] or 0) > last["ctime"])
    result = {"state": "none", "reason": "", "last": last, "age_hours": age, "expected_hours": expected,
              "limit_hours": (expected + grace) if expected else None, "expected_text": _hours_text(expected),
              "jobs": active_jobs, "failure": failure,
              "disabled_jobs": [jobs[j] for j in guest.get("jobs", []) if j in jobs and not jobs[j]["enabled"]]}

    def done(state: str, reason: str) -> dict:
        result.update(state=state, reason=reason)
        return result

    if guest.get("template"):
        return done("none", "Vorlage — wird nicht bewertet")
    if guest.get("orphan"):
        return done("none", "Gast existiert nicht mehr, Sicherungen noch vorhanden")
    if not active_jobs:
        if last:
            return done("warn", "kein aktiver Backup-Job — nur ältere Sicherungen vorhanden"
                        + (" (Job deaktiviert)" if result["disabled_jobs"] else ""))
        return done("none", "von keinem aktiven Backup-Job erfasst"
                    + (" (Job deaktiviert)" if result["disabled_jobs"] else ""))
    if failed_after:
        return done("error", f"letzte Sicherung fehlgeschlagen: {failure['message']}")
    if not last:
        return done("error", "von einem Job erfasst, aber noch keine Sicherung vorhanden")
    if age > result["limit_hours"]:
        return done("error", f"letzte Sicherung zu alt (erwartet {_hours_text(expected)})")
    if last.get("verification") == "failed":
        return done("warn", "letzte Sicherung: Verifizierung fehlgeschlagen")
    return done("ok", "aktuell gesichert")


def _hours_text(hours: Optional[float]) -> str:
    """Abstand als Wort: „täglich“, „alle 7 Tage“, „alle 6 Std“."""
    if not hours:
        return "unbekannt"
    if hours < 1:
        return f"alle {round(hours * 60)} Min"
    if hours == 1:
        return "stündlich"
    if hours == 24:
        return "täglich"
    if hours == 168:
        return "wöchentlich"
    if hours % 24 == 0:
        return f"alle {int(hours // 24)} Tage"
    return f"alle {hours:g} Std"


def _days_strip(backups: list[dict], now: float, days: int = 14) -> list[dict]:
    """Je Tag der letzten `days` Tage: Anzahl Sicherungen (für die Leiste)."""
    today = datetime.fromtimestamp(now).astimezone().date()
    counts: dict = {}
    for b in backups:
        day = datetime.fromtimestamp(b["ctime"]).astimezone().date()
        counts[day] = counts.get(day, 0) + 1
    strip = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        strip.append({"date": day.strftime("%d.%m."), "weekday": _DAYS[day.weekday()], "count": counts.get(day, 0)})
    return strip


def _entry_index() -> tuple[dict, dict]:
    """Zuordnung Gast → Hub-Eintrag: VM-ID aus Übernahme/Hardware-Stand, sonst Name."""
    by_ref: dict[tuple[int, int], dict] = {}
    by_name: dict[str, dict] = {}
    for e in models.list_entries(type_="host"):
        opts = _opts(e)
        if opts.get("source_id") and str(opts.get("source_ref") or "").isdigit():
            by_ref[(int(opts["source_id"]), int(opts["source_ref"]))] = e
        cache = models.get_hardware_cache(e["id"])
        guest = ((cache or {}).get("data") or {}).get("guest") or {}
        if guest.get("vmid") is not None and guest.get("source"):
            by_ref.setdefault((guest["source"], int(guest["vmid"])), e)
        for name in hardware._short_names(e):
            by_name.setdefault(name, e)
    return by_ref, by_name


def _opts(entry: dict) -> dict:
    raw = entry.get("options")
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def _entry_for(guest: dict, source: dict, index: tuple[dict, dict]) -> Optional[dict]:
    by_ref, by_name = index
    vmid = guest["vmid"]
    found = by_ref.get((source["id"], vmid)) or by_ref.get((source["label"], vmid))
    if not found and guest.get("name"):
        found = by_name.get(str(guest["name"]).lower())
    return {"id": found["id"], "name": found["name"]} if found else None


def overview(now: Optional[float] = None) -> dict:
    """Alles für das Backup-Dashboard, bewertet zum Zeitpunkt `now`."""
    now = now or _now()
    index = _entry_index()
    sources, guests, jobs_out, storages, tasks, errors, hints = [], [], [], [], [], [], []
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        snap = models.get_backup_snapshot(source["id"])
        data = (snap or {}).get("data") or {}
        sources.append({"source": source, "snapshot": snap, "collected_at": (snap or {}).get("collected_at"),
                        "status": (snap or {}).get("status"), "error": (snap or {}).get("error")})
        if snap and snap.get("error"):
            errors.append(snap["error"])
        own = data.get("errors") or []
        # die Meldungen des Adapters nennen die Quelle schon („Proxmox <Name>: …“)
        errors += [e if source["label"] in e else f"{source['label']}: {e}" for e in own]
        jobs = {j["id"]: j for j in data.get("jobs") or []}
        node_ips = {n["name"]: n.get("ip") for n in data.get("nodes") or []}
        for g in data.get("guests") or []:
            ev = evaluate_guest(g, jobs, now)
            guests.append({**g, **ev, "source": source, "entry": _entry_for(g, source, index),
                           "days": _days_strip(g.get("backups") or [], now),
                           "total_size": sum(int(b.get("size") or 0) for b in g.get("backups") or [])})
        for job in jobs.values():
            members = [x for x in guests if x["source"]["id"] == source["id"] and x["vmid"] in job.get("guests", [])]
            states = [m["state"] for m in members if not m.get("template")]
            last = max((m["last"]["ctime"] for m in members if m.get("last")), default=None)
            worst = max(states, key=lambda s: STATE_ORDER[s], default="none")
            jobs_out.append({**job, "source": source, "members": members, "last": last,
                             "state": "none" if not job["enabled"] else worst,
                             "interval": interval_hours(job["schedule"]),
                             "interval_text": _hours_text(interval_hours(job["schedule"])),
                             "counts": {s: states.count(s) for s in STATE_ORDER}})
        # Keine einzige Sicherung sichtbar, obwohl Backup-Tasks OK liefen oder ein PBS belegt ist → Rechte
        src_storages = data.get("storages") or []
        hidden = (not any(st.get("count") for st in src_storages) and not any(st.get("error") for st in src_storages)
                  and (any(t.get("status") == "OK" for t in data.get("tasks") or [])
                       or any(st.get("type") == "pbs" and (st.get("used") or 0) > 0 for st in src_storages)))
        for st in src_storages:
            storages.append({**st, "source": source, "hidden": hidden})
        kinds = (["forbidden"] if any("-> 403" in e for e in own) else []) + (["hidden"] if hidden else [])
        if kinds:
            hints.append(permission_hint(source, kinds))
        for t in data.get("tasks") or []:
            tasks.append({**t, "source": source, "node_ip": node_ips.get(t["node"])})
    tasks.sort(key=lambda t: -(t["start"] or 0))
    rated = [g for g in guests if not g.get("template") and not g.get("orphan")]
    counts = {s: sum(1 for g in rated if g["state"] == s) for s in STATE_ORDER}
    overall = max((s for s in counts if counts[s]), key=lambda s: STATE_ORDER[s], default="none")
    if overall == "none" and counts["ok"]:
        overall = "ok"
    covered = [g for g in rated if g["jobs"]]
    ages = [g["age_hours"] for g in covered if g["age_hours"] is not None]
    recent = [t for t in tasks if (t["start"] or 0) >= now - 86400]
    return {
        "sources": sources, "guests": sorted(guests, key=lambda g: (-STATE_ORDER[g["state"]], g["vmid"])),
        "jobs": jobs_out, "storages": storages, "tasks": tasks[:60], "errors": errors, "hints": hints,
        "grants": [{"source": x["source"], "commands": grant_commands(x["source"])} for x in sources],
        "counts": counts, "overall": overall, "now": now,
        "kpi": {
            "guests": len(rated), "covered": len(covered), "uncovered": len(rated) - len(covered),
            "oldest_hours": max(ages) if ages else None,
            "backups": sum(st["count"] for st in storages), "size": sum(st["size"] for st in storages),
            "tasks_24h": len(recent), "tasks_24h_failed": sum(1 for t in recent if t["status"] not in ("OK", "läuft", None)),
            "jobs": len(jobs_out), "jobs_disabled": sum(1 for j in jobs_out if not j["enabled"]),
            "last_backup": max((g["last"]["ctime"] for g in guests if g.get("last")), default=None),
        },
        "collected_at": min((s["collected_at"] for s in sources if s["collected_at"]), default=None),
        "has_data": any(s["snapshot"] for s in sources),
        "orphans": [g for g in guests if g.get("orphan")],
    }


def for_entry(entry: dict, data: Optional[dict] = None) -> Optional[dict]:
    """Backup-Stand eines Maschinen-Eintrags: als Gast (`guest`) oder als
    Proxmox-Host (`node` mit seinen Gästen und Jobs). None = nicht gefunden."""
    data = data or overview()
    for g in data["guests"]:
        if g["entry"] and g["entry"]["id"] == entry["id"]:
            jobs = [j for j in data["jobs"] if j["source"]["id"] == g["source"]["id"] and g["vmid"] in j["guests"]]
            return {"kind": "guest", "guest": g, "jobs": jobs, "state": g["state"], "data": data,
                    "tasks": [t for t in data["tasks"] if t["source"]["id"] == g["source"]["id"] and
                              (t["vmid"] == g["vmid"] or g["vmid"] in t["failed"] or
                               (t["vmid"] is None and t["node"] == g["node"]))][:10]}
    address = str(entry.get("target_address") or "")
    names = hardware._short_names(entry)
    for s in data["sources"]:
        snap = (s["snapshot"] or {}).get("data") or {}
        for node in snap.get("nodes") or []:
            if (address and node.get("ip") == address) or str(node["name"]).lower() in names:
                guests = [g for g in data["guests"] if g["source"]["id"] == s["source"]["id"] and g["node"] == node["name"]]
                rated = [g for g in guests if not g.get("template")]
                state = max((g["state"] for g in rated), key=lambda x: STATE_ORDER[x], default="none")
                jobs = [j for j in data["jobs"] if j["source"]["id"] == s["source"]["id"]
                        and (not j["node"] or j["node"] == node["name"])]
                return {"kind": "node", "node": node, "guests": guests, "jobs": jobs, "state": state, "data": data,
                        "storages": [st for st in data["storages"] if st["source"]["id"] == s["source"]["id"]
                                     and (st["shared"] or st["node"] == node["name"])],
                        "tasks": [t for t in data["tasks"] if t["source"]["id"] == s["source"]["id"]
                                  and t["node"] == node["name"]][:15],
                        "counts": {k: sum(1 for g in rated if g["state"] == k) for k in STATE_ORDER}}
    return None


def entry_link(entry: dict) -> Optional[dict]:
    """Farbpunkt am Reiter „Backup“ (ohne externe Abfrage, aus dem Zwischenspeicher)."""
    if not models.list_sources(kind="proxmox", enabled_only=True):
        return None
    info = for_entry(entry)
    if not info:
        if not overview_has_data():
            return {"state": "none", "title": "noch kein Backup-Stand abgerufen"}
        return {"state": "none", "title": "kein Proxmox-Gast oder -Host zugeordnet"}
    if info["kind"] == "node":
        c = info["counts"]
        title = f"{c['ok']} Gäste gesichert" + (f", {c['warn']} Warnung(en)" if c["warn"] else "") + (
            f", {c['error']} Fehler" if c["error"] else "") + (f", {c['none']} ohne Backup" if c["none"] else "")
        return {"state": info["state"] if info["state"] != "none" else ("ok" if c["ok"] else "none"), "title": title}
    g = info["guest"]
    return {"state": g["state"], "title": g["reason"]}


def overview_has_data() -> bool:
    return any(models.get_backup_snapshot(s["id"]) for s in models.list_sources(kind="proxmox", enabled_only=True))
