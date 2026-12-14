"""Sicherungen der Dashy-Konfiguration: speichern, vergleichen, zurückspielen.

Gesichert werden **alle YAML-Dateien**, die Dashys REST-API kennt
(`GET /api/config`): `conf.yml` und jede Unterseite — also Seiten,
Sektionen, Einträge, `appConfig`, `pageInfo`. Nicht dabei ist, was die API
nicht ausliefert: hochgeladene Icons, eigene CSS-Dateien und sonstige
Dateien in Dashys Datenverzeichnis.

- **Ablage:** in der Datenbank des Hubs, der Inhalt verschlüsselt wie alle
  Zugangsdaten (die Konfiguration kann Passwort-Hashes und API-Schlüssel
  von Widgets enthalten). Zum Mitnehmen gibt es jede Sicherung als ZIP mit
  den YAML-Dateien, so wie sie in Dashys Datenverzeichnis gehören.
- **Automatisch:** der Zeitplan sichert nur, wenn sich etwas geändert hat
  (Vergleich über eine Prüfsumme), und behält die letzten N automatischen
  Sicherungen. Von Hand angelegte bleiben, bis man sie löscht.
- **Zurückspielen:** schreibt nur die Dateien, die abweichen, die
  Unterseiten zuerst und `conf.yml` zuletzt (sie verweist auf die Seiten).
  Vorher wird der aktuelle Stand als eigene Sicherung festgehalten.
  Dateien, die es nur in Dashy gibt, bleiben liegen — die API kann keine
  Dateien löschen; steht eine Seite nach dem Zurückspielen nicht mehr in
  `pages:`, ist sie in Dashy nicht mehr sichtbar.
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from typing import Any, Optional

import yaml

from app import audit, models, settings
from app.dashy import MAIN_FILE, _SAFE_FILE, DashyClient, DashyError, build_dashy_client

MANIFEST = "homelab-hub-backup.json"
FORMAT = 1
MAX_UPLOAD_BYTES = 4 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024     # je Datei im ZIP (Dashy selbst erlaubt 256 KB)
MAX_FILES = 200
TRIGGERS = {"manual": "von Hand", "schedule": "automatisch", "restore": "vor dem Zurückspielen", "upload": "hochgeladen"}


class BackupError(Exception):
    """Sicherung unbrauchbar (Upload, Inhalt) — mit Meldung für die Oberfläche."""


# --- Inhalt ----------------------------------------------------------------------

def snapshot(client: DashyClient) -> dict[str, dict]:
    """Alle Konfigurationsdateien, `conf.yml` zuerst."""
    names = [n for n in client.list_files() if _SAFE_FILE.match(n)]
    ordered = ([MAIN_FILE] if MAIN_FILE in names else []) + sorted(n for n in names if n != MAIN_FILE)
    if not ordered:
        raise DashyError(f"{client.label}: Dashy meldet keine Konfigurationsdateien")
    return {name: client.get_config(name) for name in ordered}


def digest(files: dict[str, dict]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _counts(config: Any) -> tuple[int, int]:
    sections = (config.get("sections") or []) if isinstance(config, dict) else []
    sections = [s for s in sections if isinstance(s, dict)]
    return len(sections), sum(len(s.get("items") or []) for s in sections)


def stats(files: dict[str, dict]) -> dict:
    counted = [_counts(c) for c in files.values()]
    return {"files": len(files), "sections": sum(c[0] for c in counted),
            "items": sum(c[1] for c in counted),
            "bytes": len(json.dumps(files, ensure_ascii=False).encode("utf-8"))}


def _pack(files: dict[str, dict]) -> str:
    return settings.encrypt_secret(json.dumps(files, ensure_ascii=False))


def files_of(backup: dict) -> dict[str, dict]:
    return json.loads(settings.decrypt_for(backup["files"], BackupError, "Dashy-Sicherung") or "{}")


def validate(files: Any) -> dict[str, dict]:
    """Prüft, dass eine (hochgeladene) Sicherung nach Dashy-Konfiguration aussieht."""
    if not isinstance(files, dict) or not files:
        raise BackupError("Die Sicherung enthält keine Konfigurationsdateien.")
    if len(files) > MAX_FILES:
        raise BackupError(f"Zu viele Dateien ({len(files)}) — das ist keine Dashy-Sicherung.")
    for name, config in files.items():
        if not isinstance(name, str) or not _SAFE_FILE.match(name):
            raise BackupError(f"Ungültiger Dateiname in der Sicherung: {name!r}")
        if not isinstance(config, dict):
            raise BackupError(f"{name}: kein gültiger Inhalt (erwartet wird eine YAML-Zuordnung mit pageInfo/sections …).")
    return files


# --- Sichern ---------------------------------------------------------------------

def store(connection: Optional[dict], files: dict[str, dict], trigger: str, note: str = "", label: Optional[str] = None) -> int:
    return models.create_dashy_backup(
        connection["id"] if connection else None, label or (connection["label"] if connection else "?"),
        trigger, note.strip()[:200], digest(files), stats(files), _pack(files))


def create(connection: dict, trigger: str = "manual", note: str = "", actor: Optional[str] = None) -> dict:
    """Liest Dashy aus und legt eine Sicherung an. Der Zeitplan überspringt
    unveränderte Stände. Ergebnis: {"id", "unchanged", "stats"}."""
    client = build_dashy_client(connection)
    try:
        files = snapshot(client)
    finally:
        client.close()
    if trigger == "schedule":
        previous = models.list_dashy_backups(connection["id"])
        if previous and previous[0]["digest"] == digest(files):
            return {"id": previous[0]["id"], "unchanged": True, "stats": previous[0]["stats"]}
    backup_id = store(connection, files, trigger, note)
    if trigger == "schedule":
        prune(connection["id"])
    info = stats(files)
    audit.log("dashy", "sicherung_erstellt", actor=actor, label=connection["label"], anlass=TRIGGERS.get(trigger, trigger),
              dateien=info["files"], eintraege=info["items"])
    return {"id": backup_id, "unchanged": False, "stats": info}


def prune(connection_id: int) -> int:
    """Von den automatischen Sicherungen nur die letzten N behalten."""
    keep = max(1, settings.get_int("dashy_backup_keep"))
    automatic = [b for b in models.list_dashy_backups(connection_id) if b["trigger"] == "schedule"]
    for old in automatic[keep:]:
        models.delete_dashy_backup(old["id"])
    return max(0, len(automatic) - keep)


def run_scheduled() -> None:
    """Zeitplan: alle aktiven Verbindungen sichern. Fehler landen im Protokoll, nie beim Scheduler."""
    for connection in models.list_dashy_connections(enabled_only=True):
        try:
            create(connection, trigger="schedule")
        except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
            audit.log("dashy", "sicherung_fehlgeschlagen", label=connection["label"], fehler=str(exc))


# --- Vergleichen und Zurückspielen ----------------------------------------------------

def compare(files: dict[str, dict], current: dict[str, dict]) -> list[dict]:
    """Je Datei, was das Zurückspielen täte: `same` (nichts), `changed`
    (überschreiben), `new` (anlegen), `extra` (nur in Dashy, bleibt liegen)."""
    rows = []
    for name in list(files) + [n for n in current if n not in files]:
        backup_config, now_config = files.get(name), current.get(name)
        if backup_config is None:
            state = "extra"
        elif now_config is None:
            state = "new"
        else:
            state = "same" if backup_config == now_config else "changed"
        rows.append({"file": name, "state": state,
                     "changes": changes(backup_config, now_config) if state in ("changed", "new") else None,
                     "backup": _counts(backup_config) if backup_config is not None else None,
                     "now": _counts(now_config) if now_config is not None else None})
    return rows


def _items(config: Any) -> dict[tuple[str, str], dict]:
    """Einträge einer Datei, erkennbar an (Sektion, URL bzw. Titel)."""
    found: dict[tuple[str, str], dict] = {}
    for section in (config.get("sections") or []) if isinstance(config, dict) else []:
        if not isinstance(section, dict):
            continue
        for item in section.get("items") or []:
            if isinstance(item, dict):
                found.setdefault((str(section.get("name") or ""), str(item.get("url") or item.get("title") or "")), item)
    return found


def changes(backup_config: Any, now_config: Any) -> dict:
    """Was das Zurückspielen einer Datei im Einzelnen bewirkt: Einträge, die
    zurückkommen (`back`), die verschwinden (`gone`), die anders werden
    (`changed`), und welche Einstellungsblöcke sich unterscheiden (`settings`)."""
    old, new = _items(backup_config), _items(now_config)

    def label(key: tuple[str, str], item: dict) -> dict:
        return {"section": key[0], "title": str(item.get("title") or key[1]), "url": str(item.get("url") or "")}

    backup_dict = backup_config if isinstance(backup_config, dict) else {}
    now_dict = now_config if isinstance(now_config, dict) else {}
    old_sections = [s.get("name") for s in backup_dict.get("sections") or [] if isinstance(s, dict)]
    new_sections = [s.get("name") for s in now_dict.get("sections") or [] if isinstance(s, dict)]
    return {
        "back": [label(k, v) for k, v in old.items() if k not in new],
        "gone": [label(k, v) for k, v in new.items() if k not in old],
        "changed": [label(k, v) for k, v in old.items() if k in new and new[k] != v],
        "settings": [key for key in ("pageInfo", "appConfig", "pages") if backup_dict.get(key) != now_dict.get(key)],
        "order": old_sections != new_sections and sorted(map(str, old_sections)) == sorted(map(str, new_sections)),
    }


def restore(connection: dict, backup: dict, actor: Optional[str] = None) -> dict:
    """Spielt eine Sicherung nach Dashy zurück. Ergebnis: {"written", "unchanged",
    "safety_id"}. Bricht ein Schreibzugriff ab, nennt der Fehler, was schon
    geschrieben wurde — der Stand davor liegt als Sicherung `safety_id` vor."""
    files = validate(files_of(backup))
    client = build_dashy_client(connection)
    try:
        current = snapshot(client)
        safety_id = store(connection, current, "restore",
                          f"Stand vor dem Zurückspielen der Sicherung vom {backup['created_at'][:16].replace('T', ' ')}")
        todo = [r["file"] for r in compare(files, current) if r["state"] in ("changed", "new")]
        todo.sort(key=lambda name: name == MAIN_FILE)   # Unterseiten zuerst, conf.yml zuletzt
        written: list[str] = []
        for name in todo:
            try:
                client.put_config(name, files[name])
            except DashyError as exc:
                done = ", ".join(written) or "nichts"
                audit.log("dashy", "zurueckspielen_fehlgeschlagen", actor=actor, label=connection["label"],
                          datei=name, geschrieben=written, fehler=str(exc))
                raise DashyError(f"{exc} — abgebrochen bei {name}; bereits geschrieben: {done}. "
                                 "Der Stand davor liegt als Sicherung „vor dem Zurückspielen“ vor.") from exc
            written.append(name)
    finally:
        client.close()
    audit.log("dashy", "sicherung_zurueckgespielt", actor=actor, label=connection["label"], sicherung=backup["id"],
              vom=backup["created_at"], geschrieben=written)
    return {"written": written, "unchanged": [n for n in files if n not in written], "safety_id": safety_id}


# --- Herunterladen und Hochladen -------------------------------------------------------

def to_zip(backup: dict) -> bytes:
    """ZIP mit den YAML-Dateien (für Dashys Datenverzeichnis) und einer
    Beschreibung, aus der sich die Sicherung verlustfrei wieder einlesen lässt."""
    files = files_of(backup)
    manifest = {"format": FORMAT, "app": "homelab-hub", "created_at": backup["created_at"],
                "connection": backup["connection_label"], "note": backup["note"], "trigger": backup["trigger"],
                "stats": backup["stats"], "files": files}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, config in files.items():
            archive.writestr(name, yaml.safe_dump(config, allow_unicode=True, sort_keys=False, default_flow_style=False))
        archive.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
    return buffer.getvalue()


def download_name(backup: dict) -> str:
    label = "".join(c if c.isalnum() else "-" for c in backup["connection_label"].lower()).strip("-") or "dashy"
    return f"dashy-{label}-{backup['created_at'][:16].replace(':', '').replace('T', '-')}.zip"


def _from_manifest(raw: bytes) -> tuple[dict[str, dict], dict]:
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BackupError(f"Die Beschreibung der Sicherung ist kein gültiges JSON ({exc}).") from exc
    if not isinstance(manifest, dict) or "files" not in manifest:
        raise BackupError("Das ist keine Homelab-Hub-Sicherung (Feld „files“ fehlt).")
    return validate(manifest["files"]), manifest


def _yaml(name: str, raw: bytes) -> dict:
    try:
        config = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise BackupError(f"{name}: kein gültiges YAML ({str(exc)[:200]})") from exc
    if not isinstance(config, dict):
        raise BackupError(f"{name}: kein gültiger Inhalt (erwartet wird eine YAML-Zuordnung).")
    return config


def from_upload(data: bytes, filename: str) -> tuple[dict[str, dict], dict]:
    """Liest eine hochgeladene Sicherung: das ZIP aus „Herunterladen“, ein
    ZIP mit YAML-Dateien (z.B. Dashys Datenverzeichnis), die JSON-Beschreibung
    allein oder eine einzelne YAML-Datei. Liefert (Dateien, Angaben)."""
    if not data:
        raise BackupError("Die Datei ist leer.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise BackupError("Die Datei ist zu groß (mehr als 4 MB).")
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                members = [m for m in archive.infolist() if not m.is_dir()]
                if len(members) > MAX_FILES or any(m.file_size > MAX_FILE_BYTES for m in members):
                    raise BackupError("Das ZIP ist zu umfangreich für eine Dashy-Sicherung.")
                by_name = {m.filename: m for m in members}
                if MANIFEST in by_name:
                    return _from_manifest(archive.read(by_name[MANIFEST]))
                # sonst: YAML-Dateien der obersten Ebene (Unterordner wie config-backups/ zählen nicht)
                files = {m.filename: _yaml(m.filename, archive.read(m)) for m in members
                         if "/" not in m.filename and _SAFE_FILE.match(m.filename)}
        except zipfile.BadZipFile as exc:
            raise BackupError(f"Das ZIP lässt sich nicht lesen ({exc}).") from exc
        if not files:
            raise BackupError("Im ZIP liegen keine YAML-Dateien auf oberster Ebene.")
        return validate(files), {}
    if name.lower().endswith(".json"):
        return _from_manifest(data)
    if _SAFE_FILE.match(name):
        return validate({name: _yaml(name, data)}), {}
    raise BackupError("Unbekanntes Format — erwartet wird das ZIP aus „Herunterladen“, eine JSON-Beschreibung oder eine YAML-Datei.")
