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

from app import backup, devices, github, models, settings, snapshots, update_status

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


def _item(group: str, state: str, title: str, reason: str, href: str, what: str = "", *,
          facts: Optional[list] = None, action: Optional[dict] = None, edit: Optional[str] = None,
          href_label: str = "Öffnen") -> dict:
    """Ein offener Punkt. Für die Kachelansicht zusätzlich:

    - `facts`: [(Bezeichnung, Wert), …] — was man zum Entscheiden braucht,
    - `action`: der eine Klick, der das Problem löst (siehe `_post`), oder None,
    - `edit`: Bearbeiten-Ansicht des Betroffenen (Eintrag, Job …), oder None,
    - `href`/`href_label`: die Stelle mit allen Einzelheiten.
    """
    return {"group": group, "state": state, "title": title, "what": what, "reason": reason, "href": href,
            "href_label": href_label, "facts": [(k, v) for k, v in (facts or []) if v not in (None, "", [])],
            "action": action, "edit": edit}


def _post(label: str, url: str, icon: str, confirm: str = "", back: bool = True, **fields) -> dict:
    """Aktion als Formular-POST. `back`: danach zurück zum Handlungsbedarf (`next=attention`)
    statt auf die Seite, die die Route sonst zeigt (z.B. das Protokoll eines Laufs)."""
    if back:
        fields["next"] = "attention"
    return {"label": label, "url": url, "icon": icon, "confirm": confirm,
            "fields": {k: str(v) for k, v in fields.items()}}


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _offline_text(view: dict) -> str:
    """„nicht erreichbar“ samt dem, was den ausgefallenen Eintrag braucht (app/dependencies.py)."""
    affects = view.get("affects") or []
    return "nicht erreichbar" + (" — betrifft auch: " + ", ".join(affects[:10]) + (f" + {len(affects) - 10}" if len(affects) > 10 else "")
                                 if affects else "")


def collect(data: dict) -> list[dict]:
    """Alle offenen Punkte, schlimmstes zuerst je Gruppe."""
    items: list[dict] = []
    credential = str(settings.get("setup_credential_id") or "")
    for g in data["groups"]:
        for m in g["machines"]:
            link = m["hub"] or f"/#m={m['key']}"
            if m["id"] and m["enabled"]:
                edit = f"/entries/{m['id']}"
                base = [("Art", m["kind_label"]), ("Adresse", m.get("address"))]
                if m["reach"] == "error" and not m.get("affected_by"):   # Folgen stehen bei ihrer Ursache
                    affects = m.get("affects") or []
                    items.append(_item(
                        "offline", "error", m["name"], _offline_text(m), link, m["kind_label"], edit=edit,
                        facts=base + [("Betrifft auch", _plural(len(affects), "Eintrag", "Einträge") if affects else "")],
                        action=_post("Aufwecken", m["wake"], "power") if m.get("wake") else None))
                bk = m.get("backup")
                if bk and bk["state"] in ("error", "warn"):
                    items.append(_item("backup", bk["state"], m["name"], bk["reason"] or "Backup prüfen", f"{link}#backup",
                                       m["kind_label"], edit=edit, facts=base, href_label="Backup ansehen"))
                pkg, docker = m.get("pkg_updates"), m.get("container_updates")
                if pkg and (pkg["count"] or pkg["reboot"]):
                    facts = base + [("Pakete", pkg["count"] or ""), ("Sicherheitsrelevant", pkg["security"] or ""),
                                    ("Neustart nötig", "ja" if pkg["reboot"] else ""), ("Quelle", pkg.get("system")),
                                    ("Geprüft", pkg.get("checked"))]
                    if pkg["count"]:
                        text = f"{pkg['count']} Paket-Update{'s' if pkg['count'] != 1 else ''}"
                        if pkg["security"]:
                            text += f", davon {pkg['security']} sicherheitsrelevant"
                        text += " · Neustart nötig" if pkg["reboot"] else ""
                        action = _post("Updates einspielen", f"/entries/{m['id']}/updates/packages", "download",
                                       f"Paket-Updates auf {m['name']} jetzt einspielen?", back=False,
                                       credential_id=credential) if credential.isdigit() else None
                    else:
                        text, action = "Neustart nötig", None
                    items.append(_item("updates", "warn", m["name"], text, f"{link}#updates", m["kind_label"], edit=edit,
                                       facts=facts, action=action, href_label="Updates ansehen"))
                if docker and docker["count"]:
                    names = ", ".join(c["name"] for c in docker["containers"])
                    items.append(_item(
                        "updates", "warn", m["name"], f"{docker['count']} Container-Update{'s' if docker['count'] != 1 else ''}: {names}",
                        f"{link}#updates", m["kind_label"], edit=edit, href_label="Updates ansehen",
                        facts=base + [("Docker-Umgebung", docker.get("environment")), ("Container", names)],
                        action=_post("Container aktualisieren", f"/entries/{m['id']}/updates/containers", "refresh-cw",
                                     f"Container auf {m['name']} mit dem neuesten Image neu anlegen ({names})?")))
            for s in m["services"]:
                if not s["enabled"]:
                    continue
                edit = f"/entries/{s['id']}"
                target = f"{s['address']}:{s['port']}" if s.get("address") and s.get("port") else s.get("address")
                base = [("Art", "Dienst"), ("Ziel", target), ("Maschine", m.get("name") if m.get("id") else "")]
                if s["reach"] == "error" and not s.get("affected_by"):
                    items.append(_item("offline", "error", s["name"], _offline_text(s), edit, "Dienst", edit=edit, facts=base,
                                       href_label="Dienst ansehen"))
                release = s.get("github") or {}
                if s.get("image_update", s["has_update"] and not release.get("has_update")):
                    image = (s.get("container") or {}).get("image")
                    items.append(_item(
                        "updates", "warn", s["name"], "neues Image verfügbar" + (f": {image}" if image else ""),
                        f"/entries/{s['id']}#dockhand", "Dienst", edit=edit, facts=base + [("Image", image)],
                        href_label="Container ansehen",
                        action=_post("Container aktualisieren", f"/entries/{s['id']}/updates/containers", "refresh-cw",
                                     f"Container von {s['name']} mit dem neuesten Image neu anlegen?")))
                if release.get("has_update"):
                    items.append(_item(
                        "updates", "warn", s["name"], f"neue Version {release['latest']} auf GitHub (installiert {release['installed']})",
                        f"/entries/{s['id']}#github", "Dienst", edit=edit, href_label="GitHub ansehen",
                        facts=base + [("Installiert", release.get("installed")), ("Neueste", release.get("latest")),
                                      ("Repository", release.get("repo"))],
                        action=_post("Als installiert vermerken", f"/entries/{s['id']}/github/installed", "check",
                                     f"Version {release['latest']} von {s['name']} ist installiert?")))

    # --- Pi-hole-Updates (app/pihole_update.py, gemerkter Stand) ---
    try:
        from app import pihole_update
        for p in pihole_update.problems():
            can = p["method"] != "none"
            item = _item(
                "updates", "warn", p["name"], p["reason"], "/pihole/updates", "Pi-hole",
                edit=f"/targets/{p['target_id']}", href_label="Pi-hole-Updates",
                facts=[("Rolle", p["role"]), ("Weg", {"ansible": "Ansible (pihole -up)", "docker": "Dockhand (neues Image)"}
                                              .get(p["method"], p["method_reason"]))],
                action=_post("Pi-hole aktualisieren", "/pihole/update", "package-check",
                             f"{p['name']} jetzt aktualisieren? DNS ist dabei kurz nicht verfügbar.", back=False,
                             target_id=p["target_id"]) if can else None)
            item["pihole"] = True
            items.append(item)
    except Exception:  # noqa: BLE001 - ein kaputter Pi-hole-Stand darf die Liste nicht verhindern
        pass

    # --- Snapshots (app/snapshots.py) ---
    try:
        for p in snapshots.problems():
            entry_id = p.get("entry_id")
            items.append(_item(
                "snapshots", p["state"], p["name"], p["reason"], p["path"], "Snapshot",
                edit=f"/entries/{entry_id}" if entry_id else None, href_label="Snapshots ansehen",
                facts=[("Gast", f"VM {p['vmid']}" if p.get("vmid") else ""), ("Letzter Snapshot", p.get("last")),
                       ("Rhythmus", p.get("rhythm"))],
                action=_post("Snapshot anlegen", f"/entries/{entry_id}/proxmox/snapshot", "camera",
                             f"Jetzt einen Snapshot von {p['name']} anlegen?") if entry_id else None))
    except Exception:  # noqa: BLE001 - ein kaputter Snapshot-Stand darf die Liste nicht verhindern
        pass

    # --- Sicherungsläufe (Datei-Backup, Dockhand), app/backup_runs.py ---
    try:
        from app import backup_runs
        for run in backup_runs.recent_failures():
            word = "fehlgeschlagen" if run["status"] == "failed" else "mit Fehlern beendet"
            action = edit = None
            if run["kind"] == "file" and run.get("job_id"):
                action = _post("Erneut starten", f"/backup/files/jobs/{run['job_id']}/run", "play", back=False)
                edit = f"/backup/files/jobs/{run['job_id']}/edit"
            elif run["kind"] == "dockhand_backup" and run.get("connection_id") and str(run.get("ref") or "").isdigit():
                action = _post("Erneut starten", f"/backup/dockhand/{run['connection_id']}/configs/{run['ref']}/run",
                               "play", back=False)
                edit = f"/backup/dockhand/{run['connection_id']}/configs/{run['ref']}/edit"
            items.append(_item(
                "backup", "error" if run["status"] == "failed" else "warn", run["label"],
                f"letzter Lauf {word}" + (f": {run['error'][:160]}" if run.get("error") else ""),
                f"/backup/runs/{run['id']}", backup_runs.KIND_LABELS.get(run["kind"], "Sicherung"),
                facts=[("Ziel", run.get("target")), ("Beendet", (run.get("finished_at") or "")[:16].replace("T", " ")),
                       ("Ausgelöst", {"schedule": "Zeitplan", "manual": "von Hand"}.get(run.get("trigger"), run.get("trigger")))],
                action=action, edit=edit, href_label="Log ansehen"))
    except Exception:  # noqa: BLE001 - ein kaputter Lauf-Stand darf die Liste nicht verhindern
        pass

    # --- Neue Geräte im Netz ---
    fresh = models.list_net_devices("new")
    for d in fresh[:MAX_DEVICES]:
        facts = [d["ip"], d["mac"], devices.KIND_LABELS.get(d["kind"], "")]
        items.append(_item(
            "devices", "warn", d["name"] or d["mac"], " · ".join(f for f in facts if f), "/devices", "Neu im Netz",
            href_label="Geräte ansehen",
            facts=[("IP", d["ip"]), ("MAC", d["mac"]), ("Art", devices.KIND_LABELS.get(d["kind"], "")),
                   ("Zuerst gesehen", (d.get("first_seen") or "")[:16].replace("T", " "))],
            action=_post("Kenne ich", "/devices/ack", "check", id=d["id"])))
    if len(fresh) > MAX_DEVICES:
        items.append(_item("devices", "warn", f"und {len(fresh) - MAX_DEVICES} weitere neue Geräte", "alle auf der Seite „Geräte im Netz“",
                           "/devices", "Neu im Netz"))

    # --- Abläufe ---
    runs = models.list_runs(limit=1)
    if runs and runs[0]["status"] in ("aborted", "partial", "failed"):
        word = {"aborted": "abgebrochen", "partial": "mit Fehlern beendet", "failed": "fehlgeschlagen"}[runs[0]["status"]]
        items.append(_item("runs", "error" if runs[0]["status"] != "partial" else "warn", "Letzter Abgleich",
                           word, f"/runs/{runs[0]['id']}", "DNS & Proxy", href_label="Lauf ansehen",
                           facts=[("Gestartet", (runs[0].get("started_at") or "")[:16].replace("T", " "))],
                           action=_post("Erneut abgleichen", "/sync", "refresh-cw",
                                        "Alle Einträge jetzt in die Ziele schreiben?", back=False)))
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    try:  # gescheiterter Pi-hole-Rollout: meldet sich selbst, sein Ansible-Lauf unten nicht noch einmal
        from app import pihole_update
        last = (models.list_pihole_update_jobs(limit=1) or [None])[0]
        if last and last["status"] == "failed" and (last["finished_at"] or last["created_at"] or "") >= since:
            failed = [s for s in pihole_update.steps_of(last) if s["status"] == "failed"]
            reason = f"{failed[0]['label']}: {failed[0]['message']}" if failed else "Rollout abgebrochen"
            items.append(_item("runs", "error", "Pi-hole-Update", reason, f"/pihole/jobs/{last['id']}", "Pi-hole",
                               href_label="Protokoll ansehen",
                               facts=[("Beendet", (last.get("finished_at") or "")[:16].replace("T", " ")),
                                      ("Nicht ausgeführt", ", ".join(s["label"] for s in pihole_update.steps_of(last)
                                                                     if s["status"] == "aborted") or "—")],
                               action=_post("Übrige aktualisieren", "/pihole/update", "package-check",
                                            "Alle Pi-holes mit Update erneut nacheinander aktualisieren?", back=False,
                                            target_id="outdated")))
    except Exception:  # noqa: BLE001
        pass
    try:  # gescheiterte Container-Anlage (app/provision.py): meldet sich selbst, ihre Ansible-Läufe unten nicht
        from app import provision
        for job in models.list_provision_jobs(limit=10):
            if job["status"] != "failed" or (job["finished_at"] or job["created_at"] or "") < since:
                continue
            failed = [s for s in provision.steps_of(job) if s["status"] == "failed"]
            reason = f"{failed[0]['label']}: {failed[0]['message']}" if failed else "Anlage abgebrochen"
            items.append(_item("runs", "error", job["label"], reason, f"/lxc/jobs/{job['id']}", "Container-Assistent",
                               href_label="Protokoll ansehen",
                               facts=[("Knoten", job["node"]), ("VM-ID", job["vmid"]),
                                      ("Beendet", (job.get("finished_at") or "")[:16].replace("T", " "))]))
    except Exception:  # noqa: BLE001
        pass
    for run in models.list_ansible_runs(limit=30):
        if run["trigger"] in ("pihole-update", "container-assistent"):
            continue
        if run["status"] == "failed" and (run["finished_at"] or run["created_at"] or "") >= since:
            items.append(_item("runs", "error", run["playbook"], "Ansible-Lauf fehlgeschlagen", f"/ansible/runs/{run['id']}", "Ansible",
                               href_label="Protokoll ansehen",
                               facts=[("Beendet", (run.get("finished_at") or run.get("created_at") or "")[:16].replace("T", " "))],
                               action=_post("Erneut ausführen", f"/ansible/runs/{run['id']}/rerun", "rotate-ccw",
                                            f"{run['playbook']} erneut ausführen?", back=False)))

    # --- Vormerkungen für Neues (app/ipam.py): eingelöst, aber noch da, oder überfällig ---
    try:
        from urllib.parse import urlencode
        from app import ipam
        for p in ipam.planned_state():
            if p["state"] not in ("fulfilled", "overdue"):
                continue
            span = p["address"] + (f" – {p['address_end']}" if p["address_end"] else "")
            facts = [("Adresse", span), ("Kategorie", (p["category"] or {}).get("name") or "—")]
            if p["state"] == "fulfilled":
                facts.append(("Benutzt von", ", ".join(e["name"] for e in p["entries"][:3])))
                items.append(_item("setup", "warn", p["label"], "Vorgemerkte Adresse ist jetzt vergeben — die Vormerkung kann weg",
                                   "/ipam#vorgemerkt", "IP-Vormerkung", facts=facts, href_label="IP-Adressen",
                                   action=_post("Vormerkung aufheben", f"/ipam/reservations/{p['id']}/delete", "bookmark-check",
                                                f"Vormerkung „{p['label']}“ ({span}) aufheben?")))
            else:
                facts.append(("Geplant bis", p["due"]))
                query = urlencode({"type": p["entry_type"], "address": p["address"],
                                   "name": p["label"].lower().replace(" ", "-"), "note": p["note"] or p["label"]})
                items.append(_item("setup", "warn", p["label"], f"Vormerkung überfällig — geplant bis {p['due']}, noch kein Eintrag",
                                   f"/entries/new?{query}" if not p["address_end"] else "/ipam#vorgemerkt", "IP-Vormerkung",
                                   facts=facts, href_label="Eintrag anlegen" if not p["address_end"] else "IP-Adressen",
                                   action=_post("Vormerkung aufheben", f"/ipam/reservations/{p['id']}/delete", "x",
                                                f"Vormerkung „{p['label']}“ ({span}) aufheben? Die Adresse ist dann wieder frei.")))
    except Exception:  # noqa: BLE001 - ein kaputter IP-Stand darf die Liste nicht verhindern
        pass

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
                           "/updates/assign", "Zuordnung", href_label="Zuordnen"))
    if status["loaded"]:
        for e in entries:
            opts = update_status._entry_options(e)
            if e["type"] == "service" and opts.get("dockhand_container_id") and \
                    update_status._envs(opts.get("dockhand_connection_id")) is not None and \
                    update_status.service_container(e) is None:
                items.append(_item("setup", "warn", e["name"], "verknüpfter Docker-Container nicht mehr auffindbar — neu verknüpfen",
                                   f"/entries/{e['id']}#dockhand", "Dienst", edit=f"/entries/{e['id']}", href_label="Neu verknüpfen"))
    for e in entries:
        release = github.state(e)
        if release and release["status"] == "missing":
            items.append(_item("setup", "warn", e["name"], f"GitHub-Repository {release['repo']} nicht gefunden — neu hinterlegen",
                               f"/entries/{e['id']}#github", "Dienst", edit=f"/entries/{e['id']}", href_label="Neu hinterlegen",
                               facts=[("Repository", release["repo"])]))
    if models.list_sources(kind="proxmox", enabled_only=True):
        try:
            for hint in backup.overview().get("hints") or []:
                items.append(_item("setup", "warn", hint["title"], "Befehle zum Beheben stehen auf der Backup-Seite", "/backup#rechte", "Backup",
                                   href_label="Befehle ansehen"))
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
    value = {"count": 0, "errors": 0, "backup": None, "devices": 0, "snapshots": None, "pihole_updates": 0}
    try:
        if provider:
            data = provider()
            items = collect(data)
            value = {"count": len(items), "errors": sum(1 for i in items if i["state"] == "error"),
                     "backup": (data["stats"].get("backup") or {}).get("overall"), "devices": devices.new_count(),
                     "snapshots": snapshots.summary()["overall"],
                     "pihole_updates": sum(1 for i in items if i.get("pihole"))}
    except Exception:  # noqa: BLE001 - die Seitenleiste darf keine Seite zu Fall bringen
        pass
    _cache.update(at=now, value=value)
    return value
