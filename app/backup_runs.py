"""Historie der Sicherungsläufe: Datei-Backups (app/file_backup.py) und alles, was der Hub in
Dockhand auslöst (app/dockhand_backup.py).

Jeder Lauf ist eine Zeile in `backup_runs` (Art, Auslöser, Status, Zählung) und ein
**vollständiges Log** als Textdatei neben der Datenbank (`backup-logs/<id>.log`). Die Datei
statt einer Spalte, weil der erste Lauf eines Datei-Backups leicht hunderttausend Zeilen hat —
das soll weder die Datenbank noch deren Sicherung (app/hub_backup.py) aufblähen.

Läufe arbeiten in einem eigenen Thread-Pool (`submit`). `register_cancel` hinterlegt je Lauf,
wie er sich abbrechen lässt (rclone-Prozess beenden, Dockhand „stop“ rufen).
"""
from __future__ import annotations

import codecs
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from app import audit, models, notify, settings

FINISHED = {"success", "partial", "failed", "cancelled", "skipped"}
STATUS_LABELS = {"queued": "wartet", "running": "läuft", "success": "erfolgreich", "partial": "mit Fehlern",
                 "failed": "fehlgeschlagen", "cancelled": "abgebrochen", "skipped": "übersprungen"}
STATUS_VARIANT = {"queued": "neutral", "running": "info", "success": "success", "partial": "warning",
                  "failed": "error", "cancelled": "neutral", "skipped": "neutral"}
STATUS_ORDER = {"success": 0, "skipped": 0, "partial": 1, "cancelled": 2, "failed": 3}
KIND_LABELS = {
    "file": "Datei-Backup",
    "dockhand_backup": "Dockhand-Sicherung",
    "dockhand_restore": "Dockhand-Wiederherstellung",
    "dockhand_verify": "Dockhand-Datenprüfung",
    "dockhand_task": "Dockhand-Wartung",
    "dockhand_delete": "Dockhand-Snapshots löschen",
}
FILE_KINDS = ["file"]
DOCKHAND_KINDS = [k for k in KIND_LABELS if k.startswith("dockhand_")]
MAX_LOG_BYTES = 200_000_000      # Notbremse je Lauf; ein normales Log bleibt weit darunter
TAIL_BYTES = 400_000             # so viel zeigt die Seite direkt, der Rest per Download

_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="backup")
_cancel: dict[int, Callable[[], None]] = {}
_cancelled: set[int] = set()
_lock = threading.Lock()


def log_dir() -> Path:
    base = os.path.dirname(os.path.abspath(models.db_path()))
    path = Path(base) / "backup-logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_path(run_id: int) -> Path:
    return log_dir() / f"{int(run_id)}.log"


def worst(statuses: list[str]) -> str:
    """Schlechtester Status mehrerer Teilschritte."""
    return max(statuses, key=lambda s: STATUS_ORDER.get(s, 3)) if statuses else "success"


class RunLog:
    """Schreibt das Log eines Laufs: Zeitstempel vor jeder Zeile, Geheimnisse geschwärzt,
    sofort auf die Platte (die Seite liest während des Laufs mit)."""

    def __init__(self, run_id: int, secrets: Optional[list[str]] = None):
        self.run_id = run_id
        self.secrets = [s for s in (secrets or []) if s and len(s) >= 4]
        self.size = 0
        self.truncated = False
        self._handle = open(log_path(run_id), "a", encoding="utf-8", errors="replace")

    def add_secret(self, secret: str) -> None:
        if secret and len(secret) >= 4:
            self.secrets.append(secret)

    def line(self, text: str, stamp: Optional[str] = None) -> None:
        for secret in self.secrets:
            text = text.replace(secret, "***")
        stamp = stamp or datetime.now().strftime("%H:%M:%S")
        out = "".join(f"{stamp}  {part}\n" for part in (text.rstrip("\n").split("\n") or [""]))
        if self.size + len(out) > MAX_LOG_BYTES:
            if not self.truncated:
                self.truncated = True
                self._handle.write(f"{stamp}  [Log gekürzt — Grenze von {MAX_LOG_BYTES // 1_000_000} MB erreicht]\n")
                self._handle.flush()
            return
        self.size += len(out)
        self._handle.write(out)
        self._handle.flush()

    def close(self) -> None:
        try:
            self._handle.close()
        except OSError:
            pass


def read_log(run_id: int, offset: int = 0, limit: Optional[int] = None) -> tuple[str, int]:
    """Text ab `offset` (Bytes) und die Byte-Position dahinter (für das nächste Mitlesen).
    Ein an der Lesegrenze angeschnittenes UTF-8-Zeichen bleibt für das nächste Mal liegen.
    Fehlt die Datei, ist das Log leer."""
    path = log_path(run_id)
    try:
        size = path.stat().st_size
    except OSError:
        return "", 0
    offset = max(0, min(offset, size))
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read(limit if limit is not None else -1)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    text = decoder.decode(data, final=False)
    pending = len(decoder.getstate()[0])
    return text, offset + len(data) - pending


def tail(run_id: int) -> tuple[str, int, bool]:
    """Ende des Logs für die Seite: (Text, Gesamtlänge, gekürzt?). Beginnt an einer Zeilengrenze."""
    try:
        size = log_path(run_id).stat().st_size
    except OSError:
        return "", 0, False
    start = max(0, size - TAIL_BYTES)
    text, size = read_log(run_id, start)
    if start:
        text = text.split("\n", 1)[1] if "\n" in text else text
    return text, size, bool(start)


def create(kind: str, label: str, trigger: str, actor: Optional[str] = None, **fields) -> int:
    run_id = models.create_backup_run(kind=kind, label=label, trigger=trigger, actor=actor, status="queued", **fields)
    log_path(run_id).touch()
    return run_id


def start(run_id: int) -> None:
    models.update_backup_run(run_id, status="running", started_at=models.now())


def finish(run_id: int, status: str, summary: Optional[dict] = None, error: Optional[str] = None) -> None:
    if is_cancelled(run_id) and status not in ("success",):
        status = "cancelled"
    fields: dict = {"status": status, "finished_at": models.now(), "error": (error or None) and error[:2000]}
    if summary is not None:
        fields["summary"] = summary
    models.update_backup_run(run_id, **fields)
    with _lock:
        _cancel.pop(run_id, None)
        _cancelled.discard(run_id)
    run = models.get_backup_run(run_id) or {}
    audit.log("backup", "lauf_beendet", lauf=run_id, art=KIND_LABELS.get(run.get("kind"), run.get("kind")),
              name=run.get("label"), status=status, ausloeser=run.get("trigger"), actor=run.get("actor"))
    notify.changed()


def submit(fn: Callable, *args) -> None:
    _executor.submit(fn, *args)


def register_cancel(run_id: int, callback: Callable[[], None]) -> None:
    with _lock:
        _cancel[run_id] = callback


def is_cancelled(run_id: int) -> bool:
    with _lock:
        return run_id in _cancelled


def cancel(run_id: int) -> bool:
    """Laufenden Lauf abbrechen. Ein wartender wird nur markiert und startet dann nicht."""
    run = models.get_backup_run(run_id)
    if not run or run["status"] in FINISHED:
        return False
    with _lock:
        _cancelled.add(run_id)
        callback = _cancel.get(run_id)
    if callback:
        try:
            callback()
        except Exception:  # noqa: BLE001 - Abbrechen darf nie die Seite stören
            pass
    elif run["status"] == "queued":
        finish(run_id, "cancelled", error="vor dem Start abgebrochen")
    return True


def active(kind: str, job_id: int) -> Optional[dict]:
    for run in models.list_backup_runs(limit=5, kinds=[kind], job_id=job_id):
        if run["status"] not in FINISHED:
            return run
    return None


def fail_orphaned() -> int:
    ids = models.fail_orphaned_backup_runs()
    for run_id in ids:
        try:
            with open(log_path(run_id), "a", encoding="utf-8") as handle:
                handle.write(f"{datetime.now().strftime('%H:%M:%S')}  [Homelab Hub wurde neu gestartet — Lauf abgebrochen]\n")
        except OSError:
            pass
    return len(ids)


def cleanup() -> int:
    """Alte Läufe samt Log entfernen (Aufbewahrung wie die Abgleich-Läufe); der letzte je Job bleibt."""
    days = settings.get_int("run_retention_days")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).isoformat()
    ids = models.old_backup_runs(cutoff)
    models.delete_backup_runs(ids)
    for run_id in ids:
        try:
            log_path(run_id).unlink()
        except OSError:
            pass
    return len(ids)


def duration(run: dict) -> Optional[float]:
    try:
        begin = datetime.fromisoformat(run.get("started_at") or run["created_at"])
        end = datetime.fromisoformat(run["finished_at"]) if run.get("finished_at") else datetime.now(timezone.utc)
    except (TypeError, ValueError, KeyError):
        return None
    return max(0.0, (end - begin).total_seconds())


def duration_text(run: dict) -> str:
    seconds = duration(run)
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {sec} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def recent_failures(hours: int = 24) -> list[dict]:
    """Letzter Lauf je Job fehlgeschlagen (für Handlungsbedarf), nur jüngere als `hours`."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    seen: set[tuple] = set()
    found = []
    for run in models.list_backup_runs(limit=200):
        key = (run["kind"], run["job_id"]) if run["job_id"] else ("run", run["id"])
        if key in seen or run["status"] not in FINISHED:
            continue
        seen.add(key)
        if run["status"] in ("failed", "partial") and (run["finished_at"] or run["created_at"]) >= since:
            found.append(run)
    return found


def wait_until(predicate: Callable[[], bool], seconds: float, step: float = 0.05) -> bool:
    """Für Tests: warten, bis ein Hintergrundlauf fertig ist."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return predicate()
