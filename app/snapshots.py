"""Snapshots der Proxmox-Gäste: Gibt es regelmäßig welche? Und Zeitpläne, nach denen der Hub
selbst welche anlegt.

**Stand lesen** (`refresh`, im Hintergrund alle `snapshot_refresh_minutes`): je Proxmox-Quelle
alle Gäste und ihre Snapshots, zwischengespeichert in `snapshot_cache`. Bewertet wird erst beim
Anzeigen, damit „zu alt“ zur aktuellen Uhrzeit passt (`evaluate`):

- **Von einem Zeitplan des Hubs erfasst:** Der neueste Snapshot darf höchstens so alt sein wie der
  Rhythmus plus Karenz, sonst **Fehler** — ebenso, wenn der letzte geplante Snapshot des Gasts
  fehlgeschlagen ist.
- **Sonst, mit erkennbarem Rhythmus** (mindestens drei Snapshots, etwa von cv4pve-autosnap oder
  einem eigenen Skript): Der Hub schätzt den üblichen Abstand. Bleibt der nächste Snapshot deutlich
  länger aus (doppelter Abstand plus Karenz), ist das eine **Warnung**.
- **Ohne Rhythmus:** keine Bewertung („keine regelmäßigen Snapshots“).

Jeder Snapshot zählt, egal wer ihn angelegt hat.

**Zeitpläne** (`snapshot_schedules`, geprüft alle fünf Minuten): Alle N Stunden bekommt jeder
erfasste Gast einen Snapshot `hubauto<Zeitplan>-JJJJMMTT-HHMM`. Mit „Behalten“ räumt der Zeitplan
danach seine eigenen ältesten Snapshots ab — nur die mit seinem Namen, nie fremde. Das API-Token
braucht dafür `VM.Snapshot` auf den Gästen (siehe app/proxmox_actions.py, `grant_commands`).

Probleme (Fehler und Warnungen) meldet `problems()` an Handlungsbedarf, Home Assistant und
Pushover (Art „snapshot“).
"""
from __future__ import annotations

import re
import statistics
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from app import audit, backup, models, notify, progress, settings
from app.sources import SourceError, build_source_adapter

MAX_PER_GUEST = 200
TASK_WAIT_SECONDS = 120
RHYTHM_MIN = 4                 # so viele gleichmäßige Snapshots braucht es, um einen Rhythmus zu erkennen
RHYTHM_MAX_HOURS = 24 * 14     # seltener als alle zwei Wochen ist kein „regelmäßig“ mehr
STATE_ORDER = {"error": 3, "warn": 2, "ok": 1, "none": 0}
STATE_LABELS = {"ok": "regelmäßig", "warn": "ausgeblieben", "error": "Fehler", "none": "ohne Rhythmus"}
INTERVALS = [1, 2, 3, 4, 6, 8, 12, 24, 48, 72, 168]

_refresh_lock = threading.Lock()
_run_lock = threading.Lock()


def _now() -> float:
    return time.time()


def available() -> bool:
    return bool(models.list_sources(kind="proxmox", enabled_only=True))


# --- Namen der eigenen Snapshots --------------------------------------------------------------

def snapshot_name(schedule_id: int, now: Optional[float] = None) -> str:
    return f"hubauto{int(schedule_id)}-" + datetime.fromtimestamp(now or _now()).strftime("%Y%m%d-%H%M")


def is_own(name: Any, schedule_id: int) -> bool:
    return bool(re.fullmatch(rf"hubauto{int(schedule_id)}-\d{{8}}-\d{{4}}", str(name or "")))


def interval_text(hours: Optional[float]) -> str:
    """„alle 15 Minuten“, „stündlich“, „alle 6 Stunden“, „täglich“ … — geschätzte Abstände gerundet."""
    if not hours:
        return "—"
    if hours < 1:
        return f"alle {max(1, round(hours * 60))} Minuten"
    if hours < 23.5:
        whole = round(hours)
        return "stündlich" if whole == 1 else f"alle {whole} Stunden"
    days = round(hours / 24)
    return "täglich" if days == 1 else ("wöchentlich" if days == 7 else f"alle {days} Tage")


# --- Stand lesen ----------------------------------------------------------------------------

def collect(source: dict) -> dict:
    """Gäste einer Proxmox-Quelle mit ihren Snapshots (neueste zuerst)."""
    adapter = build_source_adapter(source)
    data: dict[str, Any] = {"source": {"id": source["id"], "label": source["label"]}, "guests": [], "errors": []}
    try:
        progress.phase(f"Proxmox „{source['label']}“: Gäste und Snapshots lesen")
        guests = [g for g in adapter.cluster_guests() if not g.get("template")]
        progress.plan(len(guests))
        for g in sorted(guests, key=lambda g: int(g["vmid"])):
            row = {"vmid": int(g["vmid"]), "name": g.get("name"), "node": g.get("node"), "type": g.get("type"),
                   "status": g.get("status"), "snapshots": [], "error": None}
            try:
                row["snapshots"] = [{"name": s.get("name"), "time": int(s.get("snaptime") or 0),
                                     "description": str(s.get("description") or "").strip()[:200], "ram": bool(s.get("vmstate"))}
                                    for s in adapter.guest_snapshots(row["node"], row["vmid"], row["type"])][:MAX_PER_GUEST]
            except SourceError as exc:
                row["error"] = str(exc)
                data["errors"].append(f"{row['name'] or row['vmid']}: {exc}")
            data["guests"].append(row)
            progress.tick()
    finally:
        adapter.close()
    return data


def refresh(source_id: Optional[int] = None) -> list[str]:
    """Snapshots aller (oder einer) Proxmox-Quelle(n) neu lesen. Zurück: Fehlermeldungen."""
    problems = []
    with _refresh_lock:
        for source in models.list_sources(kind="proxmox", enabled_only=True):
            if source_id is not None and source["id"] != source_id:
                continue
            try:
                models.set_snapshot_cache(source["id"], "success", data=collect(source))
            except Exception as exc:  # noqa: BLE001 - eine kaputte Quelle darf die anderen nicht aufhalten
                message = f"{source['label']}: {exc}"
                problems.append(message)
                progress.fail(str(exc))
                previous = models.get_snapshot_cache(source["id"])
                models.set_snapshot_cache(source["id"], "failed", data=(previous or {}).get("data"), error=message,
                                          keep_time=True)
    notify.changed()
    return problems


def run_refresh_scheduled() -> None:
    try:
        problems = refresh()
    except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
        problems = [str(exc)]
    if problems:
        audit.log("system", "snapshot_abruf_fehlgeschlagen", fehler=problems)


# --- Bewerten -------------------------------------------------------------------------------

def rhythm(times: list[int]) -> Optional[float]:
    """Üblicher Abstand der neuesten Snapshots in Stunden — `None` ohne erkennbaren Rhythmus.

    Gezählt wird die Reihe der neuesten Snapshots, solange ihre Abstände gleichmäßig sind (zwischen
    halb und doppelt so weit wie der Median der ersten drei): ein alter Einzel-Snapshot dahinter
    („vor dem Update“) bricht den Rhythmus nicht, ein paar Snapshots an einem Tag ergeben keinen."""
    ordered = sorted({t for t in times if t}, reverse=True)[:24]
    gaps = [(a - b) / 3600 for a, b in zip(ordered, ordered[1:])]
    if len(gaps) < RHYTHM_MIN - 1:
        return None
    first = statistics.median(gaps[:RHYTHM_MIN - 1])
    run = []
    for gap in gaps:
        if not first / 2 <= gap <= first * 2:
            break
        run.append(gap)
    if len(run) < RHYTHM_MIN - 1:
        return None
    median = statistics.median(run)
    return median if 0 < median <= RHYTHM_MAX_HOURS else None


def covers(schedule: dict, source_id: int, guest: dict) -> bool:
    """Erfasst der Zeitplan diesen Gast?"""
    if not schedule["enabled"] or (schedule["source_id"] is not None and schedule["source_id"] != source_id):
        return False
    if schedule["running_only"] and guest.get("status") != "running":
        return False
    if guest["vmid"] in schedule["exclude"]:
        return False
    return schedule["selection"] == "all" or guest["vmid"] in schedule["vmids"]


def _iso_ts(value: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def evaluate(guest: dict, source_id: int, schedules: list[dict], now: Optional[float] = None) -> dict:
    """Zustand eines Gasts zum Zeitpunkt `now`."""
    now = now or _now()
    grace = float(settings.get_int("snapshot_grace_hours"))
    times = [s["time"] for s in guest.get("snapshots") or [] if s.get("time")]
    last = max(times) if times else None
    age = (now - last) / 3600 if last else None
    own = [s for s in schedules if covers(s, source_id, guest)]
    detected = rhythm(times)
    result = {"state": "none", "reason": "", "last": last, "age_hours": age, "rhythm": detected,
              "rhythm_text": interval_text(detected) if detected else None, "schedules": [s["id"] for s in own],
              "expected_text": interval_text(min(s["interval_hours"] for s in own)) if own else None,
              "expected": None, "count": len(times)}
    if guest.get("error"):
        return {**result, "state": "warn", "reason": "Snapshots nicht lesbar — fehlen dem Token Rechte (VM.Audit)?"}
    if own:
        expected = float(min(s["interval_hours"] for s in own))
        result["expected"] = expected
        failure = None
        for s in own:
            failed = ((s.get("last_result") or {}).get("failed") or {}).get(str(guest["vmid"]))
            at = _iso_ts(s.get("last_run_at"))
            if failed and at and (not last or at > last):
                failure = failed
        if failure:
            return {**result, "state": "error", "reason": f"letzter geplanter Snapshot fehlgeschlagen: {failure}"}
        if last and age <= expected + grace:
            return {**result, "state": "ok", "reason": f"Zeitplan {interval_text(expected)}"}
        started = min(_iso_ts(s.get("last_run_at")) or _iso_ts(s["created_at"]) or now for s in own)
        if not any(s.get("last_run_at") for s in own) and (now - started) / 3600 <= expected + grace:
            return {**result, "state": "none", "reason": "wartet auf den ersten Lauf des Zeitplans"}
        return {**result, "state": "error",
                "reason": ("noch kein Snapshot" if not last else f"letzter Snapshot zu alt (Zeitplan {interval_text(expected)})")}
    if detected:
        if guest.get("status") != "running":
            return {**result, "state": "none", "reason": "Gast gestoppt"}
        limit = detected * 2 + grace
        if age is not None and age > limit:
            return {**result, "state": "warn", "reason": f"regelmäßige Snapshots ausgeblieben (sonst {interval_text(detected)})"}
        return {**result, "state": "ok", "reason": f"regelmäßig, {interval_text(detected)}"}
    return {**result, "reason": "keine regelmäßigen Snapshots"}


def _days(times: list[int], now: float, days: int = 14) -> list[dict]:
    today = datetime.fromtimestamp(now).date()
    out = []
    for back in range(days - 1, -1, -1):
        day = today.fromordinal(today.toordinal() - back)
        count = sum(1 for t in times if datetime.fromtimestamp(t).date() == day)
        out.append({"date": day.strftime("%d.%m."), "weekday": ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"][day.weekday()],
                    "count": count})
    return out


def overview(now: Optional[float] = None) -> dict:
    """Alles für die Seite „Snapshots“."""
    now = now or _now()
    schedules = models.list_snapshot_schedules()
    index = backup._entry_index()
    sources, guests, errors = [], [], []
    collected = []
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        cache = models.get_snapshot_cache(source["id"])
        sources.append({"id": source["id"], "label": source["label"], "username": source.get("username")})
        if not cache:
            continue
        if cache.get("error"):
            errors.append(cache["error"])
        collected.append(cache["collected_at"])
        data = cache.get("data") or {}
        errors.extend(f"{source['label']}: {e}" for e in data.get("errors") or [])
        for g in data.get("guests") or []:
            times = [s["time"] for s in g["snapshots"] if s.get("time")]
            ev = evaluate(g, source["id"], schedules, now)
            guests.append({**g, **ev, "source": {"id": source["id"], "label": source["label"]},
                           "entry": backup._entry_for(g, source, index), "days": _days(times, now),
                           "newest": g["snapshots"][0] if g["snapshots"] else None,
                           "own": sum(1 for s in g["snapshots"] if any(is_own(s["name"], sc["id"]) for sc in schedules))})
    guests.sort(key=lambda g: (-STATE_ORDER[g["state"]], g["vmid"]))
    counts = {k: sum(1 for g in guests if g["state"] == k) for k in STATE_ORDER}
    by_id = {g["vmid"]: g for g in guests}
    views = []
    for s in schedules:
        members = [g for g in guests if s["id"] in g["schedules"]]
        last_at = _iso_ts(s.get("last_run_at"))
        result = s.get("last_result") or {}
        views.append({**s, "interval_text": interval_text(s["interval_hours"]), "members": members,
                      "source_label": next((x["label"] for x in sources if x["id"] == s["source_id"]), None),
                      "next_run": (last_at + s["interval_hours"] * 3600) if last_at else None,
                      "failed": result.get("failed") or {}, "ok_count": len(result.get("ok") or []),
                      "pruned": result.get("pruned") or 0,
                      "state": "error" if any(m["state"] == "error" for m in members) or result.get("failed")
                      else ("ok" if s["enabled"] else "none"),
                      "names": {int(v): (by_id[int(v)]["name"] if int(v) in by_id else str(v)) for v in s["vmids"] + s["exclude"]}})
    overall = "none" if not guests else max((g["state"] for g in guests), key=lambda st: STATE_ORDER[st])
    newest = max((g["last"] for g in guests if g["last"]), default=None)
    return {"sources": sources, "guests": guests, "counts": counts, "overall": overall, "errors": errors,
            "schedules": views, "has_data": bool(collected), "collected_at": min(collected) if collected else None,
            "now": now, "kpi": {"guests": len(guests), "snapshots": sum(g["count"] for g in guests),
                                "regular": counts["ok"], "newest": newest,
                                "covered": sum(1 for g in guests if g["schedules"]),
                                "schedules": sum(1 for s in schedules if s["enabled"])}}


def problems(now: Optional[float] = None) -> list[dict]:
    """Gäste mit Fehler oder Warnung — für Handlungsbedarf und Benachrichtigungen."""
    if not available():
        return []
    out = []
    for g in overview(now)["guests"]:
        if g["state"] not in ("error", "warn"):
            continue
        name = g["name"] or f"VM {g['vmid']}"
        last = datetime.fromtimestamp(g["last"]).strftime("%d.%m.%Y %H:%M") if g.get("last") else "noch keiner"
        out.append({"id": f"snapshot|{g['source']['id']}|{g['vmid']}", "kind": "snapshot", "state": g["state"],
                    "name": name, "what": "Snapshot", "reason": g["reason"],
                    "path": f"/entries/{g['entry']['id']}#proxmox" if g.get("entry") else "/snapshots",
                    # für die Kachel im Handlungsbedarf
                    "entry_id": g["entry"]["id"] if g.get("entry") else None, "vmid": g["vmid"], "last": last,
                    "rhythm": g.get("expected_text") or g.get("rhythm_text")})
    return out


def summary() -> dict:
    """Für die Seitenleiste: Gesamtzustand ohne Proxmox zu fragen."""
    if not available():
        return {"overall": "none", "errors": 0}
    data = overview()
    return {"overall": data["overall"], "errors": data["counts"]["error"]}


# --- Zeitpläne ausführen ---------------------------------------------------------------------

def _wait(adapter: Any, node: str, upid: Optional[str], seconds: int) -> Optional[str]:
    """Wartet auf das Ende einer Aufgabe. Zurück: Fehlertext, `None` wenn gelungen oder noch nicht fertig."""
    if not upid:
        return None
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        task = adapter.task_status(node, upid)
        if task.get("status") == "stopped":
            status = str(task.get("exitstatus") or "OK")
            return None if status == "OK" else status
        time.sleep(1.0)
    return None


def due(schedule: dict, now: Optional[float] = None) -> bool:
    if not schedule["enabled"]:
        return False
    last = _iso_ts(schedule.get("last_run_at"))
    return last is None or (now or _now()) - last >= schedule["interval_hours"] * 3600 - 120


def run_schedule(schedule: dict, actor: Optional[str] = None, now: Optional[float] = None) -> dict:
    """Snapshots für alle erfassten Gäste anlegen und die eigenen ältesten abräumen.
    Zurück (und in `last_result`): {"ok": [VM-IDs], "failed": {VM-ID: Fehler}, "pruned": Anzahl}."""
    now = now or _now()
    name = snapshot_name(schedule["id"], now)
    result: dict[str, Any] = {"ok": [], "failed": {}, "pruned": 0, "errors": []}
    touched = set()
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        if schedule["source_id"] is not None and source["id"] != schedule["source_id"]:
            continue
        adapter = build_source_adapter(source)
        try:
            guests = [g for g in adapter.cluster_guests() if not g.get("template")]
            for g in guests:
                guest = {"vmid": int(g["vmid"]), "status": g.get("status")}
                if not covers(schedule, source["id"], guest):
                    continue
                vmid, node, gtype = guest["vmid"], g["node"], g["type"]
                label = f"{g.get('name') or vmid}"
                progress.phase(f"Proxmox „{source['label']}“: Snapshot „{name}“ von {label}")
                touched.add(source["id"])
                try:
                    upid = adapter.create_snapshot(node, vmid, gtype, name, f"Homelab Hub: Zeitplan „{schedule['name']}“")
                    problem = _wait(adapter, node, upid, TASK_WAIT_SECONDS)
                    if problem:
                        raise SourceError(problem)
                    result["ok"].append(vmid)
                except SourceError as exc:
                    result["failed"][str(vmid)] = str(exc)[:300]
                    progress.fail(str(exc))
                    continue
                if schedule["keep"] > 0:
                    try:
                        own = sorted((s for s in adapter.guest_snapshots(node, vmid, gtype) if is_own(s.get("name"), schedule["id"])),
                                     key=lambda s: s.get("snaptime") or 0, reverse=True)
                        for old in own[schedule["keep"]:]:
                            _wait(adapter, node, adapter.delete_snapshot(node, vmid, gtype, old["name"]), 60)
                            result["pruned"] += 1
                    except SourceError as exc:
                        result["errors"].append(f"{label}: alte Snapshots nicht abgeräumt ({exc})")
        except SourceError as exc:
            result["errors"].append(f"{source['label']}: {exc}")
        finally:
            adapter.close()
    stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
    models.update_snapshot_schedule(schedule["id"], last_run_at=stamp,
                                    last_result={k: result[k] for k in ("ok", "failed", "pruned", "errors")})
    audit.log("backup", "snapshot_zeitplan", actor=actor, zeitplan=schedule["name"], angelegt=len(result["ok"]),
              fehlgeschlagen=result["failed"] or None, abgeraeumt=result["pruned"] or None, fehler=result["errors"] or None)
    for source_id in touched:
        refresh(source_id)
    if not touched:
        notify.changed()
    return result


def run_due(now: Optional[float] = None) -> int:
    """Alle fälligen Zeitpläne ausführen (Hintergrundlauf alle fünf Minuten). Zurück: Anzahl."""
    if not _run_lock.acquire(blocking=False):
        return 0
    try:
        count = 0
        for schedule in models.list_snapshot_schedules():
            if due(schedule, now):
                try:
                    run_schedule(schedule)
                except Exception as exc:  # noqa: BLE001 - ein kaputter Zeitplan darf die anderen nicht aufhalten
                    audit.log("system", "snapshot_zeitplan_fehler", zeitplan=schedule["name"], fehler=str(exc))
                count += 1
        return count
    finally:
        _run_lock.release()


def run_due_scheduled() -> None:
    try:
        run_due()
    except Exception as exc:  # noqa: BLE001
        audit.log("system", "snapshot_zeitplan_fehler", fehler=str(exc))
