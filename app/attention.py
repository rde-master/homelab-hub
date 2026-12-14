"""Handlungsbedarf: alles, was Aufmerksamkeit braucht, an einer Stelle.

Zusammengetragen aus dem, was der Hub ohnehin weiß — nichts hier fragt ein
fremdes System ab:

- **Nicht erreichbar** (Uptime Kuma), **Backup** (Proxmox), **Updates**
  (Update Dashboard, Dockhand, neue Versionen auf GitHub) je Maschine und Dienst,
  aus der Übersicht;
- **Neue Geräte**: was UniFi neu im Netz sieht (app/devices.py);
- **Abläufe**: letzter Abgleich abgebrochen oder mit Fehlern, fehlgeschlagene
  Ansible-Läufe der letzten 24 Stunden;
- **Einrichtung**: Update-Quelle nicht abrufbar, Updates ohne Maschine,
  Container-Verknüpfung nicht auffindbar, GitHub-Repository nicht gefunden,
  fehlende Rechte am Proxmox-Token.

Die Seitenleiste zeigt die Anzahl an jedem Seitenaufruf; `summary()` hält
sie deshalb 60 Sekunden vor und darf nie eine Ausnahme werfen.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from app import backup, devices, github, models, snapshots, update_status

GROUPS = [("offline", "Nicht erreichbar", "heart-pulse"), ("backup", "Backup", "archive"),
          ("updates", "Updates", "package-check"), ("snapshots", "Snapshots", "camera"), ("devices", "Neue Geräte", "scan-search"), ("runs", "Abläufe", "activity"),
          ("setup", "Einrichtung", "settings")]
TTL_SECONDS = 60
MAX_DEVICES = 8   # so viele neue Geräte einzeln, der Rest als eine Zeile

# Liefert die Daten der Übersicht (app/overview.py); von main.py gesetzt.
provider: Optional[Callable[[], dict]] = None
_cache: dict = {"at": 0.0, "value": None}


def reset() -> None:
    _cache.update(at=0.0, value=None)


def _item(group: str, state: str, title: str, reason: str, href: str, what: str = "") -> dict:
    return {"group": group, "state": state, "title": title, "what": what, "reason": reason, "href": href}


def _offline_text(view: dict) -> str:
    """„nicht erreichbar“ samt dem, was den ausgefallenen Eintrag braucht (app/dependencies.py)."""
    affects = view.get("affects") or []
    return "nicht erreichbar" + (" — betrifft auch: " + ", ".join(affects[:10]) + (f" + {len(affects) - 10}" if len(affects) > 10 else "")
                                 if affects else "")


def collect(data: dict) -> list[dict]:
    """Alle offenen Punkte, schlimmstes zuerst je Gruppe."""
    items: list[dict] = []
    for g in data["groups"]:
        for m in g["machines"]:
            link = m["hub"] or f"/#m={m['key']}"
            if m["id"] and m["enabled"]:
                if m["reach"] == "error" and not m.get("affected_by"):   # Folgen stehen bei ihrer Ursache
                    items.append(_item("offline", "error", m["name"], _offline_text(m), link, m["kind_label"]))
                bk = m.get("backup")
                if bk and bk["state"] in ("error", "warn"):
                    items.append(_item("backup", bk["state"], m["name"], bk["reason"] or "Backup prüfen", f"{link}#backup", m["kind_label"]))
                pkg, docker = m.get("pkg_updates"), m.get("container_updates")
                if pkg and pkg["count"]:
                    text = f"{pkg['count']} Paket-Update{'s' if pkg['count'] != 1 else ''}"
                    if pkg["security"]:
                        text += f", davon {pkg['security']} sicherheitsrelevant"
                    items.append(_item("updates", "warn", m["name"], text + (" · Neustart nötig" if pkg["reboot"] else ""),
                                       f"{link}#updates", m["kind_label"]))
                elif pkg and pkg["reboot"]:
                    items.append(_item("updates", "warn", m["name"], "Neustart nötig", f"{link}#updates", m["kind_label"]))
                if docker and docker["count"]:
                    names = ", ".join(c["name"] for c in docker["containers"])
                    items.append(_item("updates", "warn", m["name"],
                                       f"{docker['count']} Container-Update{'s' if docker['count'] != 1 else ''}: {names}",
                                       f"{link}#updates", m["kind_label"]))
            for s in m["services"]:
                if not s["enabled"]:
                    continue
                if s["reach"] == "error" and not s.get("affected_by"):
                    items.append(_item("offline", "error", s["name"], _offline_text(s), f"/entries/{s['id']}", "Dienst"))
                release = s.get("github") or {}
                if s.get("image_update", s["has_update"] and not release.get("has_update")):
                    image = (s.get("container") or {}).get("image")
                    items.append(_item("updates", "warn", s["name"], "neues Image verfügbar" + (f": {image}" if image else ""),
                                       f"/entries/{s['id']}#dockhand", "Dienst"))
                if release.get("has_update"):
                    items.append(_item("updates", "warn", s["name"],
                                       f"neue Version {release['latest']} auf GitHub (installiert {release['installed']})",
                                       f"/entries/{s['id']}#github", "Dienst"))

    # --- Snapshots (app/snapshots.py) ---
    try:
        for p in snapshots.problems():
            items.append(_item("snapshots", p["state"], p["name"], p["reason"], p["path"], "Snapshot"))
    except Exception:  # noqa: BLE001 - ein kaputter Snapshot-Stand darf die Liste nicht verhindern
        pass

    # --- Sicherungsläufe (Datei-Backup, Dockhand), app/backup_runs.py ---
    try:
        from app import backup_runs
        for run in backup_runs.recent_failures():
            word = "fehlgeschlagen" if run["status"] == "failed" else "mit Fehlern beendet"
            items.append(_item("backup", "error" if run["status"] == "failed" else "warn", run["label"],
                               f"letzter Lauf {word}" + (f": {run['error'][:160]}" if run.get("error") else ""),
                               f"/backup/runs/{run['id']}", backup_runs.KIND_LABELS.get(run["kind"], "Sicherung")))
    except Exception:  # noqa: BLE001 - ein kaputter Lauf-Stand darf die Liste nicht verhindern
        pass

    # --- Neue Geräte im Netz ---
    fresh = models.list_net_devices("new")
    for d in fresh[:MAX_DEVICES]:
        facts = [d["ip"], d["mac"], devices.KIND_LABELS.get(d["kind"], "")]
        items.append(_item("devices", "warn", d["name"] or d["mac"], " · ".join(f for f in facts if f), "/devices", "Neu im Netz"))
    if len(fresh) > MAX_DEVICES:
        items.append(_item("devices", "warn", f"und {len(fresh) - MAX_DEVICES} weitere neue Geräte", "alle auf der Seite „Geräte im Netz“",
                           "/devices", "Neu im Netz"))

    # --- Abläufe ---
    runs = models.list_runs(limit=1)
    if runs and runs[0]["status"] in ("aborted", "partial", "failed"):
        word = {"aborted": "abgebrochen", "partial": "mit Fehlern beendet", "failed": "fehlgeschlagen"}[runs[0]["status"]]
        items.append(_item("runs", "error" if runs[0]["status"] != "partial" else "warn", "Letzter Abgleich",
                           word, f"/runs/{runs[0]['id']}", "DNS & Proxy"))
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    for run in models.list_ansible_runs(limit=30):
        if run["status"] == "failed" and (run["finished_at"] or run["created_at"] or "") >= since:
            items.append(_item("runs", "error", run["playbook"], "Ansible-Lauf fehlgeschlagen", f"/ansible/runs/{run['id']}", "Ansible"))

    # --- Einrichtung ---
    entries = models.list_entries()
    status = update_status.status(entries)
    for error in status["errors"]:
        items.append(_item("setup", "warn", "Update-Stand nicht abrufbar", error, "/list", "Updates"))
    free = len(status["unassigned_systems"]) + len(status["unassigned_environments"])
    if free:
        names = [x["name"] for x in status["unassigned_systems"] + status["unassigned_environments"]]
        items.append(_item("setup", "warn", f"{free} Quelle{'n' if free != 1 else ''} mit Updates ohne Maschine",
                           ", ".join(map(str, names[:6])) + (f" + {len(names) - 6}" if len(names) > 6 else ""),
                           "/updates/assign", "Zuordnung"))
    if status["loaded"]:
        for e in entries:
            opts = update_status._entry_options(e)
            if e["type"] == "service" and opts.get("dockhand_container_id") and \
                    update_status._envs(opts.get("dockhand_connection_id")) is not None and \
                    update_status.service_container(e) is None:
                items.append(_item("setup", "warn", e["name"], "verknüpfter Docker-Container nicht mehr auffindbar — neu verknüpfen",
                                   f"/entries/{e['id']}#dockhand", "Dienst"))
    for e in entries:
        release = github.state(e)
        if release and release["status"] == "missing":
            items.append(_item("setup", "warn", e["name"], f"GitHub-Repository {release['repo']} nicht gefunden — neu hinterlegen",
                               f"/entries/{e['id']}#github", "Dienst"))
    if models.list_sources(kind="proxmox", enabled_only=True):
        try:
            for hint in backup.overview().get("hints") or []:
                items.append(_item("setup", "warn", hint["title"], "Befehle zum Beheben stehen auf der Backup-Seite", "/backup#rechte", "Backup"))
        except Exception:  # noqa: BLE001 - ein kaputter Backup-Stand darf die Liste nicht verhindern
            pass
    order = {g[0]: i for i, g in enumerate(GROUPS)}
    items.sort(key=lambda i: (order[i["group"]], i["state"] != "error", i["title"].lower()))
    return items


def summary() -> dict:
    """Für die Seitenleiste: {"count", "errors", "backup"} — vorgehalten, nie eine Ausnahme."""
    now = time.time()
    if _cache["value"] is not None and now - _cache["at"] < TTL_SECONDS:
        return _cache["value"]
    value = {"count": 0, "errors": 0, "backup": None, "devices": 0, "snapshots": None}
    try:
        if provider:
            data = provider()
            items = collect(data)
            value = {"count": len(items), "errors": sum(1 for i in items if i["state"] == "error"),
                     "backup": (data["stats"].get("backup") or {}).get("overall"), "devices": devices.new_count(),
                     "snapshots": snapshots.summary()["overall"]}
    except Exception:  # noqa: BLE001 - die Seitenleiste darf keine Seite zu Fall bringen
        pass
    _cache.update(at=now, value=value)
    return value
