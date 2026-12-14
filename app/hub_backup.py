"""Sicherung des Hubs selbst: die Datenbank als eine Datei.

In der Datenbank steckt alles — Einträge, Verbindungen (Zugangsdaten
verschlüsselt), Einstellungen, Verlauf, die Dashy-Sicherungen. Ohne sie
ist der Hub leer. **Dazu gehört der `SECRET_KEY`** aus der Umgebung: ohne
denselben Schlüssel lassen sich die Zugangsdaten einer zurückgespielten
Datenbank nicht mehr entschlüsseln. Er steht bewusst nicht in der
Sicherung, sonst wäre die Verschlüsselung wertlos.

- **Herunterladen:** ein in sich stimmiger Abzug (SQLite-Backup-API, auch
  während geschrieben wird).
- **Automatisch:** regelmäßig eine Kopie in einen Ordner — Vorgabe
  `backups/` neben der Datenbank, einstellbar auf z.B. eine eingehängte
  NAS-Freigabe. Die letzten N bleiben.
- **Zurückspielen** geschieht von Hand, bei gestopptem Hub: die Datei an
  die Stelle der Datenbank legen und mit demselben `SECRET_KEY` starten.
  Im laufenden Betrieb die eigene Datenbank auszutauschen wäre der eine
  Weg, sich alles zu zerschießen.
"""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from datetime import datetime, timezone
from typing import Optional

from app import audit, models, settings, version

PREFIX = "homelab-hub-"
_NAME = re.compile(r"^homelab-hub-\d{8}-\d{6}\.db$")


def directory() -> str:
    configured = settings.get("hub_backup_dir").strip()
    return configured or os.path.join(os.path.dirname(os.path.abspath(models.db_path())), "backups")


def filename(now: Optional[datetime] = None) -> str:
    return f"{PREFIX}{(now or datetime.now(timezone.utc)).strftime('%Y%m%d-%H%M%S')}.db"


def _dump(target: str) -> None:
    source = sqlite3.connect(models.db_path(), timeout=30)
    try:
        destination = sqlite3.connect(target)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()


def snapshot() -> bytes:
    """Stimmiger Abzug der Datenbank als Bytes (für den Download)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "hub.db")
        _dump(path)
        with open(path, "rb") as handle:
            return handle.read()


def copies() -> list[dict]:
    """Vorhandene automatische Kopien, neueste zuerst."""
    folder = directory()
    try:
        names = sorted((n for n in os.listdir(folder) if _NAME.match(n)), reverse=True)
    except OSError:
        return []
    out = []
    for name in names:
        try:
            stat = os.stat(os.path.join(folder, name))
        except OSError:
            continue
        out.append({"name": name, "bytes": stat.st_size,
                    "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()})
    return out


def write_copy(actor: Optional[str] = None, trigger: str = "manual") -> dict:
    """Legt eine Kopie im Sicherungsordner ab und räumt alte weg. Wirft OSError/sqlite3.Error,
    wenn der Ordner nicht beschreibbar ist — der Aufrufer zeigt das an."""
    folder = directory()
    os.makedirs(folder, exist_ok=True)
    name = filename()
    partial = os.path.join(folder, name + ".teil")
    try:
        _dump(partial)
        os.replace(partial, os.path.join(folder, name))   # nie eine halbe Datei unter dem endgültigen Namen
    finally:
        if os.path.exists(partial):
            os.remove(partial)
    removed = prune()
    size = os.path.getsize(os.path.join(folder, name))
    audit.log("system", "hub_gesichert", actor=actor, datei=name, ordner=folder, bytes=size, anlass=trigger,
              entfernt=removed or None, version=version.VERSION)
    return {"name": name, "bytes": size, "folder": folder, "removed": removed}


def prune() -> int:
    keep = max(1, settings.get_int("hub_backup_keep"))
    folder, removed = directory(), 0
    for old in copies()[keep:]:
        try:
            os.remove(os.path.join(folder, old["name"]))
            removed += 1
        except OSError:
            pass
    return removed


def read_copy(name: str) -> Optional[bytes]:
    """Eine der automatischen Kopien — nur Namen, die der Hub selbst vergibt (kein Pfad von außen)."""
    if not _NAME.match(name or ""):
        return None
    try:
        with open(os.path.join(directory(), name), "rb") as handle:
            return handle.read()
    except OSError:
        return None


def run_scheduled() -> None:
    try:
        write_copy(trigger="schedule")
    except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
        audit.log("system", "hub_sicherung_fehlgeschlagen", ordner=directory(), fehler=str(exc))
