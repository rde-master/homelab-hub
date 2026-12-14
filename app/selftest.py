"""Selbsttest: alle eingerichteten Verbindungen einmal **lesend** gegen die echten
Systeme prüfen — erreichbar, Anmeldung in Ordnung, und liefert die Schnittstelle
noch die Felder, auf die sich der Hub verlässt?

Der letzte Punkt ist der eigentliche Grund für diese Seite: Die automatischen
Tests laufen gegen nachgebaute Antworten. Ändert ein Projekt seine Schnittstelle
(oder verhält sich die echte anders als gedacht), fällt das nur hier auf.

Nichts hier schreibt. Jede Prüfung fängt ihre Fehler selbst; eine kaputte
Verbindung hält die anderen nicht auf.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Optional

from app import homeassistant, hub_backup, models, progress, update_status
from app.dashboards import build_dashboard
from app.dashy import MAIN_FILE, build_dashy_client
from app.dockhand import build_dockhand_client
from app.sources import build_source_adapter
from app.targets import build_adapter
from app.termix import build_termix_client
from app.uptimekuma import build_uptimekuma_client

_last: dict = {"at": None, "sections": []}


def last() -> dict:
    return _last


def _check(name: str, fn: Callable[[], Any]) -> dict:
    """Führt eine Prüfung aus. `fn` liefert einen Text (in Ordnung) oder (Zustand, Text)."""
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 - genau dafür ist der Selbsttest da
        return {"name": name, "state": "error", "detail": str(exc) or exc.__class__.__name__}
    if isinstance(result, tuple):
        return {"name": name, "state": result[0], "detail": result[1]}
    return {"name": name, "state": "ok", "detail": str(result)}


def _fields(rows: Any, needed: tuple[str, ...], what: str) -> tuple[str, str]:
    """Prüft an der ersten Zeile, ob die erwarteten Felder da sind."""
    if not isinstance(rows, list):
        return "error", f"{what}: Antwort ist keine Liste — die Schnittstelle hat sich geändert"
    if not rows:
        return "ok", f"{what}: keine Einträge (Felder nicht prüfbar)"
    first = rows[0] if isinstance(rows[0], dict) else {}
    missing = [f for f in needed if f not in first]
    if missing:
        return "error", (f"{what}: Feld{'er' if len(missing) != 1 else ''} {', '.join(missing)} fehl"
                         f"{'en' if len(missing) != 1 else 't'} in der Antwort — die Schnittstelle hat sich geändert")
    return "ok", f"{what}: {len(rows)} Einträge, Felder wie erwartet"


def _connection(label: str, url: str, checks: list[dict]) -> dict:
    order = {"error": 2, "warn": 1, "ok": 0}
    worst = max((c["state"] for c in checks), key=lambda s: order[s], default="ok")
    return {"label": label, "url": url, "checks": checks, "state": worst}


def _ok(result: tuple[bool, str]) -> tuple[str, str]:
    return ("ok" if result[0] else "error"), result[1]


def run() -> dict:
    sections: list[dict] = []

    def section(title: str, rows: list[dict], hint: str = "") -> None:
        if rows:
            sections.append({"title": title, "rows": rows, "hint": hint})

    rows = []
    for t in models.list_targets(enabled_only=True):
        progress.phase(f"{t['label']} prüfen", t["url"])
        adapter = build_adapter(t)
        try:
            rows.append(_connection(t["label"], t["url"], [_check("Erreichbar und angemeldet", lambda: _ok(adapter.test_connection()))]))
        finally:
            adapter.close()
    section("Ziele (NPM, Pi-hole)", rows)

    rows = []
    for s in models.list_sources(enabled_only=True):
        progress.phase(f"{s['label']} prüfen", s["url"])
        adapter = build_source_adapter(s)
        try:
            checks = [_check("Erreichbar und angemeldet", lambda: _ok(adapter.test_connection()))]
            if s["kind"] == "proxmox":
                def rights() -> tuple[str, str]:
                    missing = adapter.missing_privileges()
                    if missing is None:
                        return "warn", "Proxmox verrät die Rechte des Tokens nicht"
                    return ("warn", "dem Token fehlen: " + ", ".join(missing)) if missing else ("ok", "alle Rechte für die Backup-Überwachung")
                checks.append(_check("Rechte des API-Tokens", rights))
                checks.append(_check("Nodes sichtbar", lambda: (lambda n: ("ok", ", ".join(n)) if n else ("warn", "keine Nodes sichtbar"))(adapter.list_nodes())))
            rows.append(_connection(s["label"], s["url"], checks))
        finally:
            adapter.close()
    section("Quellen (Proxmox, UniFi)", rows)

    rows = []
    for d in models.list_dashboards(enabled_only=True):
        progress.phase(f"{d['label']} prüfen", d["url"])
        conn = build_dashboard(d)
        try:
            checks = [_check("Systeme lesen", lambda: _fields(conn.list_systems(), ("id", "hostname", "updateCount"), "Systeme"))]
            if not conn.has_token:
                checks.append({"name": "API-Token", "state": "warn",
                               "detail": "keins hinterlegt — gelesen wird per Anmeldung (Limit: 5 pro Minute)"})
            rows.append(_connection(d["label"], d["url"], checks))
        finally:
            conn.close()
    section("Update Dashboard", rows)

    rows = []
    for dh in models.list_dockhand_connections(enabled_only=True):
        progress.phase(f"{dh['label']} prüfen", dh["url"])
        client = build_dockhand_client(dh)
        try:
            found: dict = {}

            def environments() -> tuple[str, str]:
                found["envs"] = client.list_environments()
                return _fields(found["envs"], ("id", "name"), "Umgebungen")
            checks = [_check("Umgebungen lesen", environments)]
            if found.get("envs"):
                env_id = found["envs"][0].get("id")
                checks.append(_check("Container lesen", lambda: _fields(client.list_containers(env_id), ("id", "name", "image"), "Container")))

                def pending() -> tuple[str, str]:
                    # die erste Umgebung mit ausstehenden Updates nehmen — nur an echten Zeilen lassen sich die Felder prüfen
                    rows_found: list = []
                    for env in found["envs"][:25]:
                        rows_found = client.pending_updates(env.get("id"))
                        if rows_found:
                            break
                    return _fields(rows_found, ("containerId", "containerName", "hasImageUpdate"), "Ausstehende Updates")
                checks.append(_check("Image-Updates lesen", pending))
            rows.append(_connection(dh["label"], dh["url"], checks))
        finally:
            client.close()
    section("Dockhand", rows)

    rows = []
    for k in models.list_uptimekuma_connections(enabled_only=True):
        progress.phase(f"{k['label']} prüfen", k["url"])
        client = build_uptimekuma_client(k)
        try:
            rows.append(_connection(k["label"], k["url"], [
                _check("Status lesen (/metrics)", lambda: f"{len(client.fetch_metrics())} Monitore")]))
        finally:
            close = getattr(client, "close", None)
            if close:
                close()
    section("Uptime Kuma", rows)

    rows = []
    for c in models.list_termix_connections(enabled_only=True):
        progress.phase(f"{c['label']} prüfen", c["url"])
        client = build_termix_client(c)
        try:
            rows.append(_connection(c["label"], c["url"], [_check("Erreichbar und angemeldet", lambda: _ok(client.test_connection()))]))
        finally:
            client.close()
    section("Termix", rows)

    rows = []
    for c in models.list_dashy_connections(enabled_only=True):
        progress.phase(f"{c['label']} prüfen", c["url"])
        client = build_dashy_client(c)
        try:
            def files() -> tuple[str, str]:
                names = client.list_files()
                return ("ok", f"{len(names)} Datei(en)") if MAIN_FILE in names else ("error", f"{MAIN_FILE} fehlt in der Dateiliste")

            def main_config() -> tuple[str, str]:
                config = client.get_config(MAIN_FILE)
                if not isinstance(config, dict):
                    return "error", "conf.yml kommt nicht als Zuordnung zurück — die Schnittstelle hat sich geändert"
                return "ok", f"{len(config.get('sections') or [])} Sektionen auf der Startseite"
            rows.append(_connection(c["label"], c["url"], [_check("Dateien auflisten", files), _check("conf.yml lesen", main_config)]))
        finally:
            client.close()
    section("Dashy", rows)

    if homeassistant.configured():
        def ha() -> str:
            client = homeassistant.build_client()
            try:
                info = client.info()
            finally:
                client.close()
            return f"Home Assistant {info.get('version', '?')} — „{info.get('location_name', '')}“"
        section("Home Assistant", [_connection("Home Assistant", homeassistant.settings.get("ha_url"), [_check("Erreichbar und angemeldet", ha)])])

    # --- der Hub selbst ---
    def database() -> str:
        size = os.path.getsize(models.db_path())
        return f"{models.db_path()} · {size / 1024:.0f} KiB · {len(models.list_entries())} Einträge"

    def backup_folder() -> tuple[str, str]:
        folder = hub_backup.directory()
        if not os.path.isdir(folder):
            parent = os.path.dirname(folder.rstrip("/")) or "/"
            return ("ok", f"{folder} wird beim ersten Sichern angelegt") if os.access(parent, os.W_OK) else (
                "error", f"{folder} lässt sich nicht anlegen (kein Schreibrecht auf {parent})")
        copies = hub_backup.copies()
        if not os.access(folder, os.W_OK):
            return "error", f"{folder} ist nicht beschreibbar"
        return ("ok", f"{folder} · {len(copies)} Kopie(n)") if copies else ("warn", f"{folder} · noch keine Kopie")

    def updates() -> tuple[str, str]:
        status = update_status.status()
        if not status["configured"]:
            return "ok", "keine Update-Quelle eingerichtet"
        if not status["loaded"]:
            return "warn", "noch nie geladen"
        return ("warn", "; ".join(status["errors"])) if status["errors"] else (
            "ok", f"Stand {status['age']} · {status['systems']} Systeme, {status['environments']} Docker-Umgebungen")
    section("Homelab Hub", [_connection("Hub", "", [_check("Datenbank", database), _check("Sicherungsordner", backup_folder),
                                                    _check("Update-Stand", updates)])])

    counts = {state: sum(1 for s in sections for r in s["rows"] for c in r["checks"] if c["state"] == state)
              for state in ("ok", "warn", "error")}
    _last.update(at=time.time(), sections=sections, counts=counts)
    return _last
