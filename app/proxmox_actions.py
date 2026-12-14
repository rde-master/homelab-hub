"""Proxmox-Gäste steuern: starten, herunterfahren, neu starten, stoppen, Snapshot anlegen.

Die einzige Stelle, an der der Hub in Proxmox schreibt — immer nur auf Klick und nach
Rückfrage, nie von selbst. Der Proxmox-Host selbst lässt sich von hier nicht steuern.

- **Welcher Gast** zu einer Maschine gehört, bestimmt dieselbe Suche wie im Reiter
  „Hardware & Netz“ (`hardware._find_guest`): die VM-ID aus der Übernahme, sonst der
  Name, sonst die Adresse.
- **Rechte:** Starten und Stoppen brauchen `VM.PowerMgmt`, Snapshots `VM.Snapshot` auf
  dem Gast. Was dem Token fehlt, zeigt der Reiter samt den Befehlen, die es vergeben
  (`grant_commands`). Die Leserechte der Backup-Überwachung reichen dafür nicht.
- **Ablauf:** Proxmox erledigt jede Aktion als Aufgabe. Der Hub wartet kurz auf ihr Ende
  (`WAIT_SECONDS`); dauert sie länger — ein Gast fährt gemächlich herunter —, meldet er
  „läuft noch“, und der Reiter zeigt beim nächsten Laden den Stand.
- **Nicht dabei:** Snapshots zurückspielen oder löschen. Beides zerstört etwas und
  bleibt der Oberfläche von Proxmox überlassen.
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Optional

from app import hardware, models, progress
from app.sources import SourceError, build_source_adapter

WAIT_SECONDS = 20
SNAPSHOT_WAIT_SECONDS = 90
ACTIONS = {  # Aktion → (Knopf, Meldung wenn fertig, nötiges Recht, in welchem Zustand sinnvoll)
    "start": ("Starten", "gestartet", "VM.PowerMgmt", "stopped"),
    "shutdown": ("Herunterfahren", "heruntergefahren", "VM.PowerMgmt", "running"),
    "reboot": ("Neu starten", "neu gestartet", "VM.PowerMgmt", "running"),
    "stop": ("Hart stoppen", "gestoppt", "VM.PowerMgmt", "running"),
}
_SNAPNAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,39}")
STATUS_LABELS = {"running": "läuft", "stopped": "aus", "paused": "pausiert"}


class ActionError(Exception):
    """Die Aktion ließ sich nicht ausführen (kein Gast, keine Rechte, Proxmox lehnt ab)."""


def available() -> bool:
    return bool(models.list_sources(kind="proxmox", enabled_only=True))


def snapshot_name(prefix: str = "hub") -> str:
    """Name für einen Snapshot: Proxmox erlaubt Buchstaben, Ziffern, „_“ und „-“, beginnend mit einem Buchstaben."""
    return f"{prefix}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"


def clean_snapshot_name(value: Any) -> Optional[str]:
    text = re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "").strip()).strip("-")[:40]
    return text if _SNAPNAME.fullmatch(text) else None


def grant_commands(source: Optional[dict]) -> list[dict]:
    """Befehle für den Proxmox-Host, die dem Token das Steuern der Gäste erlauben.

    Eine eigene Berechtigung auf /vms ersetzt dort, was von „/“ geerbt wird. Deshalb enthält
    die Rolle auch VM.Audit und VM.Backup und wird zusammen mit PVEAuditor vergeben — sonst
    sähe die Backup-Überwachung danach keine Sicherungen mehr."""
    token = str((source or {}).get("username") or "").strip()
    if "!" not in token:
        token = "user@realm!tokenname"
    user, name = token.split("!", 1)
    return [
        {"label": "1. Rolle anlegen", "note": "einmal je Proxmox — gibt es sie schon, meldet Proxmox das nur",
         "command": 'pveum role add HubGuestControl --privs "VM.Audit VM.Backup VM.PowerMgmt VM.Snapshot"'},
        {"label": "2. Rechte vergeben", "note": "an Token und Benutzer, auf alle Gäste (/vms); die Leserechte bleiben dabei erhalten",
         "command": f"pveum acl modify /vms --tokens '{token}' --users '{user}' --roles PVEAuditor,HubGuestControl"},
        {"label": "3. Prüfen", "note": "in der Ausgabe müssen VM.PowerMgmt und VM.Snapshot stehen",
         "command": f"pveum user token permissions '{user}' '{name}' --path /vms"},
    ]


class _Guest:
    """Der Gast einer Maschine samt offener Verbindung zu seiner Proxmox-Quelle."""

    def __init__(self, source: dict, adapter: Any, guest: dict):
        self.source, self.adapter = source, adapter
        self.node, self.vmid, self.type = str(guest["node"]), int(guest["vmid"]), str(guest["type"])
        self.name = str(guest.get("name") or self.vmid)

    @property
    def label(self) -> str:
        return f"{'LXC' if self.type == 'lxc' else 'VM'} {self.vmid} „{self.name}“ auf {self.node}"

    def close(self) -> None:
        self.adapter.close()


def _locate(entry: dict) -> tuple[Optional[_Guest], list[str]]:
    """(Gast, Fehlermeldungen) — der Aufrufer schließt den Gast."""
    errors: list[str] = []
    if entry.get("type") != "host":
        return None, errors
    opts = hardware._opts(entry)
    address = str(entry.get("target_address") or "")
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        adapter = build_source_adapter(source)
        try:
            if address and address in adapter.node_ips().values():
                adapter.close()
                return None, errors          # der Proxmox-Host selbst: nicht von hier zu steuern
            guest = hardware._find_guest(adapter, entry, opts, source["id"])
        except SourceError as exc:
            errors.append(str(exc))
            adapter.close()
            continue
        if guest:
            return _Guest(source, adapter, guest), errors
        adapter.close()
    return None, errors


def view(entry: dict) -> dict:
    """Für den Reiter „Proxmox“: Gast, Zustand, Snapshots, was das Token darf. Nur lesend."""
    result: dict = {"guest": None, "errors": [], "snapshots": [], "actions": [], "can_snapshot": True, "missing": [],
                    "commands": [], "suggest": snapshot_name()}
    guest, result["errors"] = _locate(entry)
    if not guest:
        return result
    try:
        status = guest.adapter.guest_status(guest.node, guest.vmid, guest.type)
        state = str(status.get("status") or "unbekannt")
        result["guest"] = {"label": guest.label, "node": guest.node, "vmid": guest.vmid, "type": guest.type, "name": guest.name,
                           "source": guest.source["label"], "status": state, "status_label": STATUS_LABELS.get(state, state),
                           "uptime": status.get("uptime") or None, "lock": status.get("lock") or None}
        privileges = guest.adapter.guest_privileges(guest.vmid)
        allowed = (lambda p: True) if privileges is None else (lambda p: bool(privileges.get(p)))
        result["missing"] = [p for p in ("VM.PowerMgmt", "VM.Snapshot") if not allowed(p)]
        result["can_snapshot"] = allowed("VM.Snapshot")
        if result["missing"]:
            result["commands"] = grant_commands(guest.source)
        result["actions"] = [{"id": key, "label": label, "allowed": allowed(right), "fits": state == when}
                             for key, (label, _, right, when) in ACTIONS.items()]
        try:
            result["snapshots"] = [{"name": s.get("name"), "description": str(s.get("description") or "").strip(),
                                    "time": s.get("snaptime"), "ram": bool(s.get("vmstate"))}
                                   for s in guest.adapter.guest_snapshots(guest.node, guest.vmid, guest.type)]
        except SourceError as exc:
            result["errors"].append(str(exc))
    except SourceError as exc:
        result["errors"].append(str(exc))
    finally:
        guest.close()
    return result


def link(entry: dict) -> dict:
    """Farbpunkt am Reiter „Proxmox“ (fragt Proxmox, läuft mit den anderen Punkten im Hintergrund)."""
    data = view(entry)
    if data["guest"]:
        g = data["guest"]
        return {"state": "ok" if g["status"] == "running" else "warn", "title": f"{g['label']} — {g['status_label']}"}
    if data["errors"]:
        return {"state": "error", "title": "Proxmox nicht abrufbar"}
    return {"state": "none", "title": "kein Gast in Proxmox"}


def _wait(guest: _Guest, upid: Optional[str], seconds: int) -> Optional[bool]:
    """Wartet auf das Ende der Aufgabe. True = gelungen, None = läuft noch; ein Fehler kommt als Ausnahme."""
    if not upid:
        return True
    deadline = time.monotonic() + seconds
    while True:
        task = guest.adapter.task_status(guest.node, upid)
        if task.get("status") == "stopped":
            if str(task.get("exitstatus") or "OK") != "OK":
                raise ActionError(f"Proxmox meldet für {guest.label}: {task.get('exitstatus')}")
            return True
        if time.monotonic() >= deadline:
            return None
        time.sleep(1.0)


def run(entry: dict, action: str) -> dict:
    """Aktion ausführen. Zurück: {"label", "done": True | None (läuft noch), "text"}."""
    if action not in ACTIONS:
        raise ActionError("Unbekannte Aktion.")
    guest, errors = _locate(entry)
    if not guest:
        raise ActionError("; ".join(errors) or "Zu dieser Maschine gibt es in Proxmox keinen Gast.")
    try:
        progress.phase(f"Proxmox „{guest.source['label']}“: {guest.label} — {ACTIONS[action][0].lower()}")
        upid = guest.adapter.guest_action(guest.node, guest.vmid, guest.type, action)
        done = _wait(guest, upid, WAIT_SECONDS)
        text = f"{guest.label} {ACTIONS[action][1]}." if done else f"{guest.label}: „{ACTIONS[action][0]}“ läuft noch — Stand gleich neu laden."
        return {"label": guest.label, "done": done, "text": text, "vmid": guest.vmid, "node": guest.node}
    except SourceError as exc:
        raise ActionError(str(exc)) from exc
    finally:
        guest.close()


def snapshot(entry: dict, name: Any = None, description: str = "", wait_seconds: Optional[int] = None) -> dict:
    """Snapshot anlegen (ohne Arbeitsspeicher). Zurück: {"label", "name", "done", "text"}."""
    snap = clean_snapshot_name(name) if name else snapshot_name()
    if not snap:
        raise ActionError("Der Name des Snapshots muss mit einem Buchstaben beginnen und darf nur Buchstaben, Ziffern, „-“ und „_“ enthalten.")
    guest, errors = _locate(entry)
    if not guest:
        raise ActionError("; ".join(errors) or "Zu dieser Maschine gibt es in Proxmox keinen Gast.")
    try:
        progress.phase(f"Proxmox „{guest.source['label']}“: Snapshot „{snap}“ von {guest.label} anlegen")
        upid = guest.adapter.create_snapshot(guest.node, guest.vmid, guest.type, snap, description[:200])
        done = _wait(guest, upid, SNAPSHOT_WAIT_SECONDS if wait_seconds is None else wait_seconds)
        text = f"Snapshot „{snap}“ von {guest.label} angelegt." if done else f"Snapshot „{snap}“ von {guest.label} wird noch angelegt."
        return {"label": guest.label, "name": snap, "done": done, "text": text, "vmid": guest.vmid, "node": guest.node}
    except SourceError as exc:
        raise ActionError(str(exc)) from exc
    finally:
        guest.close()
