"""Pushover: Benachrichtigungen direkt aufs Handy, ohne Home Assistant.

Gemeldet wird dasselbe wie über Home Assistant (`homeassistant.KINDS`): nicht
erreichbar, Entwarnung, Backup, Updates, fehlgeschlagene Abgleich- und
Ansible-Läufe. Die Erkennung ist dieselbe (`homeassistant.changes`), das
Gedächtnis aber ein eigenes (`pushover_memory`) — beide Wege arbeiten unabhängig,
jeder mit seiner Auswahl. Der erste Lauf merkt sich nur den Stand, damit nicht
alles Bestehende auf einmal gemeldet wird.

Gesendet wird über die Nachrichten-Schnittstelle von Pushover
(`POST https://api.pushover.net/1/messages.json`) mit dem Token einer eigenen
Anwendung und dem Benutzer- oder Gruppenschlüssel; beides liegt verschlüsselt in
den Einstellungen. An Pushover gehen Titel und Text der Meldung (Namen von
Maschinen und Diensten) und, wenn die Adresse des Hubs hinterlegt ist, der Link
zur passenden Seite.
"""
from __future__ import annotations

import json
import threading
from typing import Any, Optional

import httpx

from app import audit, homeassistant, models, progress, settings

API = "https://api.pushover.net"
MAX_TITLE, MAX_MESSAGE = 250, 1024
# Ausfälle und fehlgeschlagene Läufe: auf Wunsch mit hoher Priorität (durchbricht die Ruhezeiten)
URGENT_KINDS = {"offline", "sync", "ansible"}
_lock = threading.Lock()


class PushoverError(Exception):
    """Pushover war nicht erreichbar oder hat die Nachricht abgelehnt."""


# --- Einstellungen -----------------------------------------------------------------------

def _secret(key: str) -> str:
    cipher = settings.get(key)
    if not cipher:
        return ""
    try:
        return settings.decrypt_secret(cipher)
    except ValueError:
        return ""


def configured() -> bool:
    return bool(settings.get("pushover_token") and settings.get("pushover_user"))


def enabled() -> bool:
    return settings.get_bool("pushover_enabled") and configured()


def kinds() -> set[str]:
    return {k for k in (part.strip() for part in settings.get("pushover_kinds").split(",")) if k in homeassistant.KINDS}


def memory() -> dict:
    try:
        data = json.loads(settings.get("pushover_memory") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _remember(data: dict) -> None:
    settings.set("pushover_memory", json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def forget() -> None:
    """Gedächtnis leeren: der nächste Lauf merkt sich den Stand neu und meldet nichts Altes."""
    _remember({})


# --- Senden ------------------------------------------------------------------------------

def _client() -> httpx.Client:
    return httpx.Client(base_url=API, timeout=10.0, event_hooks=progress.http_hooks("Pushover"))


def _post(client: httpx.Client, path: str, fields: dict) -> dict:
    try:
        resp = client.post(path, data=fields)
    except httpx.HTTPError as exc:
        raise PushoverError(f"Pushover nicht erreichbar ({type(exc).__name__})") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code == 429:
        raise PushoverError("Pushover: das Monatslimit der Anwendung ist erreicht.")
    if resp.status_code >= 400 or data.get("status") != 1:
        problems = "; ".join(str(e) for e in data.get("errors") or []) or f"Antwort {resp.status_code}"
        raise PushoverError(f"Pushover lehnt ab: {problems}")
    return data


def _credentials() -> dict:
    token, user = _secret("pushover_token"), _secret("pushover_user")
    if not token or not user:
        raise PushoverError("Pushover ist nicht eingerichtet (Anwendungs-Token und Benutzerschlüssel fehlen)")
    fields = {"token": token, "user": user}
    device = settings.get("pushover_device").strip()
    if device:
        fields["device"] = device
    return fields


def send(client: httpx.Client, title: str, message: str, path: Optional[str] = None, urgent: bool = False) -> None:
    """Eine Nachricht. `path`: Seite im Hub, zu der die Nachricht führt (nur mit hinterlegter Adresse)."""
    fields = {**_credentials(), "title": title[:MAX_TITLE], "message": message[:MAX_MESSAGE] or title[:MAX_MESSAGE],
              "priority": "1" if urgent and settings.get_bool("pushover_urgent") else "0"}
    link = homeassistant.hub_link(path or "/")
    if link:
        fields.update(url=link, url_title="Im Homelab Hub öffnen")
    _post(client, "/1/messages.json", fields)


def check() -> str:
    """Zugangsdaten bei Pushover prüfen, ohne etwas zu senden. Gibt einen Satz für die Oberfläche zurück."""
    client = _client()
    try:
        data = _post(client, "/1/users/validate.json", _credentials())
    finally:
        client.close()
    devices = [str(d) for d in data.get("devices") or []]
    return "Zugangsdaten gültig" + (f" — Geräte: {', '.join(devices)}" if devices else "")


def send_test(actor: Optional[str] = None) -> None:
    client = _client()
    try:
        send(client, "Homelab Hub: Testnachricht", "Wenn du das liest, kommen Benachrichtigungen aus dem Homelab Hub an.", "/")
    finally:
        client.close()
    audit.log("pushover", "testnachricht", actor=actor)


# --- Änderungen melden --------------------------------------------------------------------

def run(trigger: str = "manual", actor: Optional[str] = None) -> dict:
    """Stand mit dem Gedächtnis vergleichen und Neues melden. Gibt den Stand des Laufs zurück
    (auch in `pushover_memory["last"]`)."""
    from app import update_status   # hier, damit Tests den Zwischenspeicher frei setzen können

    with _lock:
        mem = memory()
        result: dict[str, Any] = {"time": models.now(), "ok": False, "trigger": trigger, "events": 0, "sent": 0, "error": None}
        errors: list[str] = []
        try:
            _credentials()
            if homeassistant.overview_provider is None:
                raise PushoverError("Übersicht ist noch nicht bereit")
            progress.phase("Stand des Hubs zusammenstellen", "Erreichbarkeit, Backup, Updates, Läufe")
            data, reach_ok = homeassistant.overview_provider()
            progress.phase("Änderungen seit dem letzten Mal erkennen und melden")
            events = homeassistant.changes(mem, data, reach_ok, update_status.last_refresh() is not None)
            result["events"] = len(events)
            wanted = [e for e in events if homeassistant.wanted(e, kinds())]
            progress.note(f"{len(wanted)} Meldung(en) zu senden" if wanted else "Nichts Neues zu melden")
            if wanted:
                client = _client()
                try:
                    for message in homeassistant.messages(wanted):
                        try:
                            send(client, message["title"], message["message"], message.get("path"),
                                 urgent=message["type"] == "problem" and message["kind"] in URGENT_KINDS)
                            result["sent"] += 1
                        except PushoverError as exc:
                            errors.append(str(exc))
                            break   # dieselbe Ursache träfe jede weitere Nachricht
                finally:
                    client.close()
            result["ok"] = not errors
        except PushoverError as exc:
            errors.insert(0, str(exc))
            progress.fail(str(exc))
        result["error"] = "; ".join(dict.fromkeys(errors)) or None
        previous_error = (mem.get("last") or {}).get("error")
        mem["last"] = result
        _remember(mem)
        if result["error"] and (result["error"] != previous_error or trigger != "schedule"):
            audit.log("pushover", "senden_fehlgeschlagen", actor=actor, fehler=result["error"])
        elif result["sent"]:
            audit.log("pushover", "gesendet", actor=actor, ereignisse=result["events"], benachrichtigungen=result["sent"])
        return result


def run_scheduled() -> None:
    """Hintergrundlauf: darf nie eine Ausnahme nach außen tragen."""
    if not enabled():
        return
    try:
        run(trigger="schedule")
    except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
        audit.log("system", "pushover_fehler", fehler=str(exc))
