"""Home Assistant: den Stand des Hubs als Sensoren übertragen und über Home
Assistant benachrichtigen.

Angebunden wird über die REST-API von Home Assistant mit einem
**Langzeit-Zugriffstoken** (Profil → Sicherheit → Langlebige Zugriffstoken) —
kein MQTT-Broker, keine Zusatz-Integration in Home Assistant nötig:

- `POST /api/states/<entity_id>` legt Sensoren an bzw. aktualisiert sie,
- `POST /api/services/notify/<dienst>` und
  `persistent_notification/create` senden Benachrichtigungen,
- `POST /api/events/homelab_hub_event` feuert ein Ereignis je Änderung, auf
  das eigene Automationen reagieren können.

**Was übertragen wird** (`entities()`): Gesamtstatus, Kennzahlen, Handlungs-
bedarf, Erreichbarkeit, Updates, Backup (Status, letzte Sicherung, Speicher),
letzter Abgleich, je Bereich ein Sensor — und, wenn eingeschaltet, je
Maschine und je Dienst einer. Alles kommt aus dem, was der Hub ohnehin
weiß (`app/overview.py`, Zwischenspeicher); die Übertragung fragt weder
Proxmox noch Dockhand ab.

**Eigenheit der REST-API:** So angelegte Entitäten haben keine eindeutige ID
(in Home Assistant nicht umbenennbar) und sind nach einem Neustart von Home
Assistant weg, bis der Hub wieder überträgt. Deshalb prüft jede Übertragung,
ob der Status-Sensor noch da ist, und schickt sonst alles neu; im Normalfall
gehen nur geänderte Sensoren über die Leitung. Sensoren zu gelöschten
Maschinen/Diensten räumt der Hub wieder ab.

**Benachrichtigungen** (`detect()`): verglichen wird mit dem Stand der
letzten Übertragung (`ha_memory`) — neu aufgetretene Probleme (nicht
erreichbar, Backup, Updates), Entwarnungen, fehlgeschlagene Abgleich- und
Ansible-Läufe. Die erste Übertragung merkt sich nur den Stand, damit nicht
alles Bestehende auf einmal gemeldet wird. Fällt die Quelle einer Angabe aus
(Uptime Kuma nicht abrufbar, Update-Stand noch nicht geladen), bleibt der
letzte bekannte Stand stehen — sonst gäbe es falsche Entwarnungen.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx

from app import audit, backup, devices, models, mqtt, settings
from app import progress

EVENT_TYPE = "homelab_hub_event"
PERSISTENT = "persistent_notification"
STATE_WORD = {"ok": "ok", "warn": "warnung", "error": "fehler", "none": "unbekannt", "off": "aus"}
STATE_ICON = {"ok": "mdi:check-circle", "warn": "mdi:alert", "error": "mdi:alert-circle", "none": "mdi:help-circle-outline",
              "off": "mdi:power-off"}
KINDS = {  # Art der Benachrichtigung → Bezeichnung in der Oberfläche
    "offline": "Maschine oder Dienst nicht erreichbar",
    "recovered": "Entwarnung (wieder erreichbar, Backup wieder in Ordnung)",
    "backup": "Backup fehlt, ist zu alt oder fehlgeschlagen",
    "updates": "Updates verfügbar",
    "sync": "Abgleich fehlgeschlagen oder abgebrochen",
    "ansible": "Ansible-Lauf fehlgeschlagen",
    "device": "Neues Gerät im Netz (UniFi)",
    "snapshot": "Snapshot ausgeblieben oder fehlgeschlagen (Proxmox)",
    "backup_run": "Sicherungslauf fehlgeschlagen (Datei-Backup, Dockhand)",
}
MAX_LIST = 40          # Länge von Listen in Attributen
BATCH_ABOVE = 3        # mehr gleichartige Ereignisse auf einmal → eine Sammelmeldung
_lock = threading.Lock()

# Liefert (Daten von overview.build, True wenn die Erreichbarkeit gerade verlässlich ist).
# Wird von app/main.py gesetzt — dort liegen Uptime-Kuma-Zuordnung und Dienst-Adressen.
overview_provider: Optional[Callable[[], tuple[dict, bool]]] = None


class HomeAssistantError(Exception):
    """Home Assistant war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class HomeAssistantClient:
    def __init__(self, url: str, token: str, verify_tls: bool = True, client: Optional[httpx.Client] = None):
        self.url = url.rstrip("/")
        self._client = client or httpx.Client(base_url=self.url, verify=verify_tls, timeout=10.0,
                                              event_hooks=progress.http_hooks("Home Assistant"))
        self._headers = {"Authorization": f"Bearer {token}"}

    def _request(self, method: str, path: str, payload: Any = None, missing_ok: bool = False) -> Any:
        try:
            resp = self._client.request(method, path, json=payload, headers=self._headers)
        except httpx.HTTPError as exc:
            raise HomeAssistantError(f"Home Assistant nicht erreichbar ({type(exc).__name__}: {exc})") from exc
        if resp.status_code == 401:
            raise HomeAssistantError("Home Assistant lehnt das Token ab (401) — Langzeit-Zugriffstoken prüfen")
        if resp.status_code == 404 and missing_ok:
            return None
        if resp.status_code >= 400:
            raise HomeAssistantError(f"Home Assistant: {method} {path} -> {resp.status_code} {resp.text[:160]}".strip())
        try:
            return resp.json()
        except ValueError:
            return None

    def info(self) -> dict:
        """Version und Name der Installation — zugleich der Verbindungstest."""
        data = self._request("GET", "/api/config") or {}
        return {"version": data.get("version"), "name": data.get("location_name")}

    def get_state(self, entity_id: str) -> Optional[dict]:
        return self._request("GET", f"/api/states/{entity_id}", missing_ok=True)

    def set_state(self, entity_id: str, state: Any, attributes: dict) -> None:
        self._request("POST", f"/api/states/{entity_id}", {"state": str(state), "attributes": attributes})

    def remove_state(self, entity_id: str) -> None:
        self._request("DELETE", f"/api/states/{entity_id}", missing_ok=True)

    def notify_services(self) -> list[str]:
        """Namen der Benachrichtigungsdienste (ohne „notify.“), z.B. mobile_app_pixel."""
        for domain in self._request("GET", "/api/services") or []:
            if domain.get("domain") == "notify":
                return sorted(domain.get("services") or {})
        return []

    def notify(self, service: str, title: str, message: str, data: Optional[dict] = None, tag: str = "") -> None:
        if service == PERSISTENT:
            self._request("POST", "/api/services/persistent_notification/create",
                          {"title": title, "message": message, "notification_id": tag or "homelab-hub"})
            return
        payload: dict[str, Any] = {"title": title, "message": message}
        if data:
            payload["data"] = data
        self._request("POST", f"/api/services/notify/{service}", payload)

    def fire_event(self, data: dict) -> None:
        self._request("POST", f"/api/events/{EVENT_TYPE}", data)

    def close(self) -> None:
        self._client.close()


# --- Einstellungen -------------------------------------------------------------------

def configured() -> bool:
    return bool(settings.get("ha_url").strip() and settings.get("ha_token"))


def enabled() -> bool:
    return settings.get_bool("ha_enabled") and (configured() or mqtt.active())


def build_client() -> HomeAssistantClient:
    if not configured():
        raise HomeAssistantError("Home Assistant ist nicht eingerichtet (Adresse und Token fehlen)")
    return HomeAssistantClient(settings.get("ha_url").strip(), settings.decrypt_for(settings.get("ha_token"), HomeAssistantError, "Home Assistant"),
                               settings.get_bool("ha_verify_tls"))


def prefix() -> str:
    return slug(settings.get("ha_prefix")) or "homelab_hub"


def notify_targets() -> list[str]:
    return [s for s in (part.strip() for part in settings.get("ha_notify_services").split(",")) if s]


def notify_kinds() -> set[str]:
    return {k for k in (part.strip() for part in settings.get("ha_notify_kinds").split(",")) if k in KINDS}


def memory() -> dict:
    try:
        data = json.loads(settings.get("ha_memory") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _remember(data: dict) -> None:
    settings.set("ha_memory", json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def hub_link(path: str = "") -> Optional[str]:
    base = settings.get("ha_hub_url").strip().rstrip("/")
    return f"{base}{path}" if base else None


# --- Sensoren ------------------------------------------------------------------------

def slug(text: Any) -> str:
    """Home-Assistant-tauglicher Bezeichner: Kleinbuchstaben, Ziffern, Unterstriche."""
    text = str(text or "").lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _iso(ts: Any) -> Optional[str]:
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).replace(microsecond=0).isoformat()
    except (TypeError, ValueError):
        return None


def problems(data: dict) -> list[dict]:
    """Alle offenen Probleme, einzeln je Ursache: {"id", "kind", "state", "name", "what", "reason", "path"}.
    `kind` ist offline, backup oder updates. `quiet` trägt, was nur ausgefallen ist, weil etwas fehlt, das es
    braucht (app/dependencies.py): Es wird gemerkt, aber nicht eigens gemeldet — die Ursache nennt es mit."""
    found: list[dict] = []

    def add(key: str, sid: Any, kind: str, state: str, name: str, what: str, reason: str, path: Optional[str],
            quiet: bool = False) -> None:
        found.append({"id": f"{key}|{sid if sid is not None else ''}|{kind}", "kind": kind, "state": state, "name": name,
                      "what": what, "reason": reason, "path": path, **({"quiet": True} if quiet else {})})

    def offline(view: dict) -> str:
        affects = view.get("affects") or []
        return "nicht erreichbar" + (" — betrifft auch: " + ", ".join(affects[:8]) + (f" und {len(affects) - 8} weitere" if len(affects) > 8 else "")
                                     if affects else "")

    for group in data.get("groups") or []:
        for m in group["machines"]:
            if m["id"] and m["enabled"]:
                if m["reach"] == "error":   # Folgen eines Ausfalls meldet die Ursache mit — sie selbst bleiben still
                    add(m["key"], None, "offline", "error", m["name"], m["kind_label"], offline(m), m["hub"],
                        quiet=bool(m.get("affected_by")))
                bk = m.get("backup")
                if bk and bk["state"] in ("error", "warn"):
                    add(m["key"], None, "backup", bk["state"], m["name"], m["kind_label"],
                        "Backup: " + (bk["reason"] or bk["state"]), f"{m['hub']}#backup")
                if m["has_update"]:
                    packages = (m.get("pkg_updates") or {}).get("count") or 0
                    containers = (m.get("container_updates") or {}).get("count") or 0
                    what = [f"{n} {word}{'s' if n != 1 else ''}" for n, word in
                            ((packages, "Paket-Update"), (containers, "Container-Update")) if n]
                    add(m["key"], None, "updates", "warn", m["name"], m["kind_label"],
                        (" und ".join(what) if what else "Updates") + " verfügbar", m["hub"])
            for s in m["services"]:
                if not s["enabled"]:
                    continue
                path = f"/entries/{s['id']}"
                if s["reach"] == "error":
                    add(m["key"], s["id"], "offline", "error", s["name"], "Dienst", offline(s), path,
                        quiet=bool(s.get("affected_by")))
                if s["has_update"]:
                    add(m["key"], s["id"], "updates", "warn", s["name"], "Dienst", "Update verfügbar", path)
    try:
        from app import snapshots
        found += snapshots.problems()
    except Exception:  # noqa: BLE001 - ein kaputter Snapshot-Stand darf die übrigen Meldungen nicht verhindern
        pass
    try:
        from app import pihole_update
        found += [{k: p[k] for k in ("id", "kind", "state", "name", "what", "reason", "path")}
                  for p in pihole_update.problems()]
    except Exception:  # noqa: BLE001 - ein kaputter Pi-hole-Stand darf die übrigen Meldungen nicht verhindern
        pass
    found.sort(key=lambda p: (p["state"] != "error", p["name"], p["kind"]))
    return found


def entities(data: dict, backup_data: Optional[dict] = None, last_run: Optional[dict] = None,
             with_machines: bool = True, with_services: bool = False, name_prefix: Optional[str] = None) -> list[dict]:
    """Alle Sensoren als [{"entity_id", "state", "attributes"}] — reine Aufbereitung, ohne Zugriff
    auf Home Assistant (auch für die Vorschau in der Oberfläche)."""
    p = name_prefix or prefix()
    out: list[dict] = []
    used: set[str] = set()

    def add(domain: str, key: str, state: Any, label: str, icon: str, /, **attrs: Any) -> None:
        entity_id = f"{domain}.{p}_{key}"
        n = 2
        while entity_id in used:   # zwei Maschinen mit gleichem Kurznamen
            entity_id = f"{domain}.{p}_{key}_{n}"
            n += 1
        used.add(entity_id)
        attributes = {"friendly_name": label, "icon": icon}
        attributes.update({k: v for k, v in attrs.items() if v is not None})
        out.append({"entity_id": entity_id, "state": state if state is not None else "unknown", "attributes": attributes})

    def count(key: str, value: int, label: str, icon: str, /, **attrs: Any) -> None:
        add("sensor", key, value, label, icon, state_class="measurement", **attrs)

    stats = data["stats"]
    open_problems = problems(data)
    errors = [x for x in open_problems if x["state"] == "error"]
    overall = "error" if errors else ("warn" if open_problems else "ok")
    lines = [f"{x['name']}: {x['reason']}" for x in open_problems]
    add("sensor", "status", STATE_WORD[overall], "Homelab Hub Status", STATE_ICON[overall],
        maschinen=stats["machines"], dienste=stats["services"], bereiche=stats["groups"], probleme=len(open_problems),
        fehler=len(errors), liste=lines[:MAX_LIST], hub=hub_link())
    add("binary_sensor", "problem", "on" if errors else "off", "Homelab Hub Problem", "mdi:alert-circle",
        device_class="problem", fehler=len(errors), liste=[f"{x['name']}: {x['reason']}" for x in errors][:MAX_LIST])
    count("maschinen", stats["machines"], "Homelab Hub Maschinen", "mdi:server")
    count("dienste", stats["services"], "Homelab Hub Dienste", "mdi:web")
    count("handlungsbedarf", len(open_problems), "Homelab Hub Handlungsbedarf", "mdi:clipboard-alert",
          eintraege=[{"name": x["name"], "art": x["what"], "zustand": STATE_WORD[x["state"]], "grund": x["reason"]}
                     for x in open_problems][:MAX_LIST])
    offline = [x for x in open_problems if x["kind"] == "offline"]
    count("offline", len(offline), "Homelab Hub Offline", "mdi:lan-disconnect", erreichbar=stats["online"],
          ueberwacht=stats["monitored"], namen=[x["name"] for x in offline][:MAX_LIST])
    updates = [x for x in open_problems if x["kind"] == "updates"]
    count("updates", len(updates), "Homelab Hub Updates", "mdi:package-up",
          liste=[f"{x['name']}: {x['reason']}" for x in updates][:MAX_LIST])

    if last_run:
        add("sensor", "abgleich", last_run.get("status") or "unknown", "Homelab Hub letzter Abgleich", "mdi:sync",
            gestartet=last_run.get("started_at"), beendet=last_run.get("finished_at"), ausloeser=last_run.get("trigger"),
            trockenlauf=bool(last_run.get("dry_run")), hub=hub_link(f"/runs/{last_run['id']}"))

    if backup_data and backup_data.get("has_data"):
        counts, kpi = backup_data["counts"], backup_data["kpi"]
        state = backup_data["overall"]
        bad = [g for g in backup_data["guests"] if g["state"] in ("error", "warn") and not g.get("template")]
        add("sensor", "backup", {"ok": "ok", "warn": "warnung", "error": "fehler"}.get(state, "keine"),
            "Homelab Hub Backup", "mdi:backup-restore", gesichert=counts["ok"], warnungen=counts["warn"],
            fehler=counts["error"], ohne_job=counts["none"], sicherungen=kpi["backups"],
            groesse_gb=round((kpi["size"] or 0) / 1e9, 1), aelteste_stunden=round(kpi["oldest_hours"], 1)
            if kpi["oldest_hours"] is not None else None, tasks_24h=kpi["tasks_24h"],
            tasks_24h_fehlgeschlagen=kpi["tasks_24h_failed"],
            liste=[f"{g.get('name') or g['vmid']}: {g['reason']}" for g in bad][:MAX_LIST], hub=hub_link("/backup"))
        count("backup_fehler", counts["error"], "Homelab Hub Backup Fehler", "mdi:backup-restore",
              liste=[f"{g.get('name') or g['vmid']}: {g['reason']}" for g in bad if g["state"] == "error"][:MAX_LIST])
        if kpi.get("last_backup"):
            add("sensor", "backup_letzte_sicherung", _iso(kpi["last_backup"]), "Homelab Hub letzte Sicherung",
                "mdi:clock-check-outline", device_class="timestamp")
        for st in backup_data["storages"]:
            if not st.get("total"):
                continue
            add("sensor", "backup_speicher_" + slug(st["name"] + ("_" + st["node"] if st.get("node") else "")),
                round(100 * (st.get("used") or 0) / st["total"], 1), f"Backup-Speicher {st['name']}", "mdi:harddisk",
                unit_of_measurement="%", state_class="measurement", belegt_gb=round((st.get("used") or 0) / 1e9, 1),
                gesamt_gb=round(st["total"] / 1e9, 1), frei_gb=round((st.get("avail") or 0) / 1e9, 1),
                sicherungen=st.get("count"), typ=st.get("type"), server=st.get("server"),
                quelle=st["source"]["label"] if st.get("source") else None)

    for group in data["groups"]:
        c = group["counts"]
        worst = "error" if c["error"] else ("warn" if c["warn"] else ("ok" if c["ok"] else "none"))
        add("sensor", "bereich_" + slug(group["label"]), STATE_WORD[worst], f"Bereich {group['label']}", STATE_ICON[worst],
            art=group["sub"], maschinen=len(group["machines"]), dienste=group["services"], fehler=c["error"],
            warnungen=c["warn"], in_ordnung=c["ok"], hub=hub_link(f"/#g={group['id']}"))
        for m in group["machines"]:
            if with_machines and m["id"]:
                add("sensor", "maschine_" + slug(m["short"]), STATE_WORD[m["state"]], m["short"], STATE_ICON[m["state"]],
                    name=m["name"], adresse=m["address"], art=m["kind_label"], bereich=group["label"],
                    erreichbar={"ok": True, "error": False}.get(m["reach"]), updates=m.get("updates") or 0,
                    paket_updates=(m.get("pkg_updates") or {}).get("count"),
                    sicherheits_updates=(m.get("pkg_updates") or {}).get("security"),
                    neustart_noetig=(m.get("pkg_updates") or {}).get("reboot"),
                    container_updates=[c["name"] for c in (m.get("container_updates") or {}).get("containers") or []][:MAX_LIST]
                    if m.get("container_updates") else None,
                    backup=STATE_WORD[m["backup"]["state"]] if m.get("backup") else None,
                    hinweis=", ".join(m["reasons"]) or None, dienste=[s["short"] for s in m["services"]][:MAX_LIST],
                    dienste_anzahl=len(m["services"]), hub=hub_link(m["hub"]))
            if with_services:
                for s in m["services"]:
                    add("sensor", "dienst_" + slug(s["short"]), STATE_WORD[s["state"]], s["short"], STATE_ICON[s["state"]],
                        name=s["name"], adresse=s["open"], port=s["port"], maschine=m["short"],
                        erreichbar={"ok": True, "error": False}.get(s["reach"]), update=bool(s["has_update"]),
                        hinweis=", ".join(s["reasons"]) or None, hub=hub_link(f"/entries/{s['id']}"))
    return out


def collect() -> tuple[dict, list[dict], bool]:
    """(Übersichtsdaten, Sensoren, Erreichbarkeit verlässlich?) aus dem aktuellen Bestand."""
    if overview_provider is None:
        raise HomeAssistantError("Übersichtsdaten sind noch nicht verfügbar")
    data, reach_ok = overview_provider()
    backup_data = None
    if models.list_sources(kind="proxmox", enabled_only=True):
        try:
            backup_data = backup.overview()
        except Exception:  # ein kaputter Backup-Stand darf die Übertragung nicht aufhalten
            backup_data = None
    runs = models.list_runs(limit=1)
    sensors = entities(data, backup_data, runs[0] if runs else None, settings.get_bool("ha_push_machines"),
                       settings.get_bool("ha_push_services"))
    return data, sensors, reach_ok


# --- Änderungen erkennen ----------------------------------------------------------------

def _run_events(mem: dict) -> tuple[list[dict], dict]:
    """Fehlgeschlagene Abgleich- und Ansible-Läufe seit der letzten Übertragung."""
    events: list[dict] = []
    marks = {"sync_run": int(mem.get("sync_run") or 0), "ansible_run": int(mem.get("ansible_run") or 0),
             "backup_run": int(mem.get("backup_run") or 0)}
    first = "sync_run" not in mem
    first_backup = "backup_run" not in mem   # nach einem Update nicht die ganze Historie nachmelden

    for run in sorted(models.list_runs(limit=30), key=lambda r: r["id"]):
        if run["id"] <= marks["sync_run"]:
            continue
        if run["status"] == "running":
            break   # erst melden, wenn er fertig ist — dahinter nicht weiterzählen
        marks["sync_run"] = run["id"]
        if not first and run["status"] in ("error", "aborted", "partial"):
            events.append({"type": "problem", "kind": "sync", "id": f"sync|{run['id']}", "state": "error",
                           "name": "Abgleich", "what": "Abgleich", "path": f"/runs/{run['id']}",
                           "reason": f"Status „{run['status']}“" + (" (Trockenlauf)" if run.get("dry_run") else ""),
                           "title": "Homelab Hub: Abgleich " + {"error": "fehlgeschlagen", "aborted": "abgebrochen",
                                                                "partial": "nur teilweise gelungen"}[run["status"]]})
    for run in sorted(models.list_ansible_runs(limit=30), key=lambda r: r["id"]):
        if run["id"] <= marks["ansible_run"]:
            continue
        if run["status"] not in ("success", "failed"):
            break
        marks["ansible_run"] = run["id"]
        if not first and run["status"] == "failed":
            try:
                hosts = ", ".join(h["name"].split(".")[0] for h in json.loads(run["hosts"] or "[]"))
            except (ValueError, TypeError, KeyError):
                hosts = ""
            events.append({"type": "problem", "kind": "ansible", "id": f"ansible|{run['id']}", "state": "error",
                           "name": run["playbook"], "what": "Ansible-Lauf", "path": f"/ansible/runs/{run['id']}",
                           "reason": "fehlgeschlagen" + (f" auf {hosts}" if hosts else ""),
                           "title": f"Homelab Hub: Ansible-Lauf fehlgeschlagen ({run['playbook'].split(':')[-1]})"})
    from app import backup_runs   # spät: backup_runs → notify → (Scheduler) → homeassistant
    for run in sorted(models.list_backup_runs(limit=40), key=lambda r: r["id"]):
        if run["id"] <= marks["backup_run"]:
            continue
        if run["status"] not in backup_runs.FINISHED:
            break
        marks["backup_run"] = run["id"]
        if not first_backup and run["status"] in ("failed", "partial") and not run["dry_run"]:
            what = backup_runs.KIND_LABELS.get(run["kind"], "Sicherungslauf")
            word = "fehlgeschlagen" if run["status"] == "failed" else "mit Fehlern beendet"
            events.append({"type": "problem", "kind": "backup_run", "id": f"backup_run|{run['id']}",
                           "state": "error" if run["status"] == "failed" else "warn", "name": run["label"], "what": what,
                           "path": f"/backup/runs/{run['id']}",
                           "reason": word + (f" — {run['error'][:200]}" if run.get("error") else ""),
                           "title": f"Homelab Hub: {what} {word} ({run['label']})"})
    return events, marks


def detect(mem: dict, data: dict, reach_ok: bool = True, updates_ok: bool = True) -> tuple[list[dict], dict]:
    """Vergleicht den Stand mit dem Gedächtnis. Gibt (Ereignisse, neues Gedächtnis der Probleme) zurück.
    Ereignis: {"type": problem|recovered, "kind", "id", "name", "what", "reason", "state", "path", "title"}."""
    known: dict[str, dict] = mem.get("problems") or {}
    current = {x["id"]: x for x in problems(data)}
    # Quelle gerade nicht verlässlich → den letzten bekannten Stand dieser Art behalten
    for pid, old in known.items():
        if pid not in current and ((old["kind"] == "offline" and not reach_ok) or (old["kind"] == "updates" and not updates_ok)):
            current[pid] = old
    for pid, x in current.items():
        if x.get("quiet") and pid in known and not known[pid].get("quiet"):
            x.pop("quiet")   # schon einzeln gemeldet, bevor die Ursache ausfiel: dann kommt auch die Entwarnung
    events: list[dict] = []
    if mem.get("primed"):
        for pid, x in current.items():
            if x.get("quiet"):
                continue
            if pid not in known or known[pid].get("quiet"):   # neu — oder die Ursache ist weg und es ist immer noch aus
                title = {"offline": f"{x['name'].split('.')[0]} ist nicht erreichbar",
                         "backup": f"Backup-Problem: {x['name'].split('.')[0]}",
                         "snapshot": f"Snapshot-Problem: {x['name'].split('.')[0]}",
                         "updates": f"Updates: {x['name'].split('.')[0]}"}[x["kind"]]
                events.append({**x, "type": "problem", "title": "Homelab Hub: " + title})
        for pid, x in known.items():
            if pid not in current and x["kind"] in ("offline", "backup", "snapshot") and not x.get("quiet"):
                short = x["name"].split(".")[0]
                title, reason = {"offline": (f"{short} ist wieder erreichbar", "wieder erreichbar"),
                                 "backup": (f"Backup wieder in Ordnung: {short}", "Backup wieder in Ordnung"),
                                 "snapshot": (f"Snapshots wieder in Ordnung: {short}", "Snapshots wieder in Ordnung")}[x["kind"]]
                events.append({**x, "type": "recovered", "state": "ok", "title": "Homelab Hub: " + title, "reason": reason})
    return events, current


def changes(mem: dict, data: dict, reach_ok: bool = True, updates_ok: bool = True) -> list[dict]:
    """Alles, was seit dem letzten Mal neu ist — Probleme und Entwarnungen aus der Übersicht,
    fehlgeschlagene Läufe. Führt das Gedächtnis `mem` fort (Probleme, Marken, „primed“); wer es
    aufbewahrt, bekommt jedes Ereignis genau einmal. Home Assistant und Pushover haben je eines."""
    events, mem["problems"] = detect(mem, data, reach_ok, updates_ok)
    run_events, marks = _run_events(mem)
    mem.update(marks)
    mem["primed"] = True
    return events + run_events + devices.events(mem)


def wanted(event: dict, kinds: set[str]) -> bool:
    if event["type"] == "recovered":
        return "recovered" in kinds and event["kind"] in kinds
    return event["kind"] in kinds


_wanted = wanted


def message_tag(event: dict) -> str:
    return "homelab-hub-" + slug(event["id"])


def messages(events: list[dict]) -> list[dict]:
    """Aus Ereignissen Benachrichtigungen: einzeln, oder — bei vielen gleichartigen auf einmal — gesammelt."""
    out: list[dict] = []
    batches: dict[tuple[str, str], list[dict]] = {}
    for event in events:
        batches.setdefault((event["type"], event["kind"]), []).append(event)
    for (etype, kind), group in batches.items():
        if len(group) <= BATCH_ABOVE:
            for e in group:
                text = f"{e['what']} {e['name']}: {e['reason']}"
                out.append({"title": e["title"], "message": text, "tag": message_tag(e), "path": e.get("path"),
                            "type": etype, "kind": kind})
            continue
        names = ", ".join(e["name"].split(".")[0] for e in group[:12]) + (f" und {len(group) - 12} weitere" if len(group) > 12 else "")
        heading = {("problem", "offline"): f"{len(group)} nicht erreichbar",
                   ("recovered", "offline"): f"{len(group)} wieder erreichbar",
                   ("problem", "backup"): f"{len(group)} Backup-Probleme",
                   ("recovered", "backup"): f"{len(group)} Backups wieder in Ordnung",
                   ("problem", "updates"): f"Updates für {len(group)} Maschinen/Dienste",
                   ("problem", "device"): f"{len(group)} neue Geräte im Netz",
                   ("problem", "snapshot"): f"{len(group)} Snapshot-Probleme",
                   ("recovered", "snapshot"): f"{len(group)} Snapshots wieder in Ordnung",
                   ("problem", "backup_run"): f"{len(group)} Sicherungsläufe fehlgeschlagen"}.get(
                       (etype, kind), f"{len(group)} Meldungen ({kind})")
        out.append({"title": "Homelab Hub: " + heading, "message": names, "tag": f"homelab-hub-{etype}-{kind}",
                    "path": {"backup": "/backup", "device": "/devices", "snapshot": "/snapshots",
                             "backup_run": "/backup/history"}.get(kind, "/"),
                    "type": etype, "kind": kind})
    return out


def _deliver(client: HomeAssistantClient, message: dict, errors: list[str]) -> int:
    sent = 0
    link = hub_link(message.get("path") or "/")
    extra: dict[str, Any] = {"tag": message["tag"], "group": "homelab-hub"}
    if link:
        extra.update(url=link, clickAction=link)
    for service in notify_targets():
        try:
            client.notify(service, message["title"], message["message"] + (f"\n{link}" if link and service == PERSISTENT else ""),
                          extra, tag=message["tag"])
            sent += 1
        except HomeAssistantError as exc:
            errors.append(f"{service}: {exc}")
    return sent


# --- Übertragen -------------------------------------------------------------------------

def _digest(entity: dict) -> str:
    return hashlib.sha1(json.dumps([entity["state"], entity["attributes"]], sort_keys=True, ensure_ascii=False,
                                   default=str).encode()).hexdigest()[:12]


def push(trigger: str = "manual", actor: Optional[str] = None) -> dict:
    """Sensoren übertragen, Änderungen melden. Gibt den Stand zurück (auch in `ha_memory["last"]`)."""
    from app import update_status   # hier, damit Tests den Zwischenspeicher frei setzen können

    with _lock:
        mem = memory()
        result: dict[str, Any] = {"time": models.now(), "ok": False, "trigger": trigger, "entities": 0, "changed": 0,
                                  "removed": 0, "events": 0, "sent": 0, "error": None}
        errors: list[str] = []
        client: Optional[HomeAssistantClient] = None
        use_mqtt = mqtt.active()
        result["transport"] = "mqtt" if use_mqtt else "rest"
        try:
            # Mit MQTT ist REST nur noch für Benachrichtigungen und Ereignisse da — und darf fehlen.
            client = build_client() if (configured() or not use_mqtt) else None
            progress.phase("Stand des Hubs zusammenstellen", "Erreichbarkeit, Backup, Updates, Läufe")
            data, sensors, reach_ok = collect()
            p = prefix()
            status_id = f"sensor.{p}_status"
            pushed: dict[str, str] = mem.get("pushed") or {}
            stamp = _now_iso()
            if use_mqtt:
                sensors = [{**e, "attributes": {**e["attributes"], "stand": stamp}} if e["entity_id"] == status_id else e
                           for e in sensors]
                progress.phase(f"MQTT: {len(sensors)} Sensoren an den Broker senden",
                               f"{settings.get('mqtt_host').strip()}:{settings.get('mqtt_port') or 1883}")
                with progress.step("MQTT-Broker: verbinden — wartet auf Antwort"):
                    publisher = mqtt.build_publisher()
                try:
                    done = mqtt.sync(publisher, sensors, pushed, p, expire_seconds=max(180, 3 * 60 * settings.get_int("ha_push_minutes")),
                                     hub_url=settings.get("ha_hub_url").strip(), everything=trigger != "schedule")
                finally:
                    publisher.close()
                result["changed"], result["removed"], current = done["changed"], done["removed"], done["current"]
            else:
                progress.phase(f"Home Assistant: {len(sensors)} Sensoren abgleichen", "gesendet wird nur, was sich geändert hat")
                # Home Assistant neu gestartet (oder Präfix geändert)? Dann ist alles weg → alles neu senden.
                everything = not pushed or client.get_state(status_id) is None
                current = {}
                for entity in sensors:
                    digest = _digest(entity)
                    current[entity["entity_id"]] = digest
                    is_status = entity["entity_id"] == status_id
                    if is_status:
                        entity = {**entity, "attributes": {**entity["attributes"], "stand": stamp}}   # Lebenszeichen
                    if everything or is_status or pushed.get(entity["entity_id"]) != digest:
                        client.set_state(entity["entity_id"], entity["state"], entity["attributes"])
                        result["changed"] += 1
                for entity_id in pushed:
                    if entity_id not in current:   # Maschine/Dienst gelöscht, Schalter aus, Präfix geändert
                        client.remove_state(entity_id)
                        result["removed"] += 1
            result["entities"] = len(sensors)
            mem["pushed"] = current

            progress.phase("Änderungen seit dem letzten Mal erkennen und melden")
            events = changes(mem, data, reach_ok, update_status.last_refresh() is not None)
            result["events"] = len(events)
            progress.note(f"{len(events)} Ereignis(se) seit der letzten Übertragung" if events else "Nichts Neues zu melden")
            if events and client and settings.get_bool("ha_fire_events"):
                for event in events:
                    try:
                        client.fire_event({"type": event["type"], "kind": event["kind"], "name": event["name"],
                                           "what": event["what"], "state": event["state"], "reason": event["reason"],
                                           "title": event["title"], "url": hub_link(event.get("path") or "/")})
                    except HomeAssistantError as exc:
                        errors.append(f"Ereignis: {exc}")
                        break
            wanted = [e for e in events if _wanted(e, notify_kinds())]
            if wanted and client and notify_targets():
                for message in messages(wanted):
                    result["sent"] += _deliver(client, message, errors)
            result["ok"] = True
        except (HomeAssistantError, mqtt.MqttError, ValueError) as exc:
            errors.insert(0, str(exc))
            progress.fail(str(exc))
        finally:
            if client:
                client.close()
        result["error"] = "; ".join(dict.fromkeys(errors)) or None
        previous_error = (mem.get("last") or {}).get("error")
        mem["last"] = result
        _remember(mem)
        if result["error"] and (result["error"] != previous_error or trigger != "schedule"):
            audit.log("homeassistant", "uebertragung_fehlgeschlagen" if not result["ok"] else "uebertragung_mit_fehlern",
                      actor=actor, fehler=result["error"])
        elif trigger != "schedule" or result["sent"] or (previous_error and not result["error"]):
            audit.log("homeassistant", "uebertragen", actor=actor, sensoren=result["entities"], geaendert=result["changed"],
                      ereignisse=result["events"], benachrichtigungen=result["sent"])
        return result


def run_scheduled() -> None:
    if enabled():
        push(trigger="schedule")


def send_test(actor: Optional[str] = None) -> tuple[int, list[str]]:
    """Testnachricht an alle gewählten Dienste (und als Ereignis). Gibt (gesendet, Fehler) zurück."""
    errors: list[str] = []
    client = build_client()
    try:
        message = {"title": "Homelab Hub: Testnachricht", "tag": "homelab-hub-test", "path": "/",
                   "message": "Wenn du das liest, kommen Benachrichtigungen aus dem Homelab Hub an."}
        sent = _deliver(client, message, errors)
        if settings.get_bool("ha_fire_events"):
            try:
                client.fire_event({"type": "test", "kind": "test", "name": "Homelab Hub", "what": "Test", "state": "ok",
                                   "reason": "Testnachricht", "title": message["title"], "url": hub_link("/")})
            except HomeAssistantError as exc:
                errors.append(f"Ereignis: {exc}")
    finally:
        client.close()
    audit.log("homeassistant", "testnachricht", actor=actor, gesendet=sent, fehler=errors or None)
    return sent, errors


def examples() -> dict[str, str]:
    """Schnipsel zum Kopieren für die Oberfläche: eine Dashboard-Karte und eine Automation auf das Ereignis."""
    p = prefix()
    card = f"""type: markdown
title: Homelab
content: >-
  **Status:** {{{{ states('sensor.{p}_status') }}}} ·
  {{{{ states('sensor.{p}_maschinen') }}}} Maschinen ·
  {{{{ states('sensor.{p}_dienste') }}}} Dienste ·
  Backup {{{{ states('sensor.{p}_backup') }}}}


  {{% for zeile in state_attr('sensor.{p}_status', 'liste') or [] %}}

  - {{{{ zeile }}}}

  {{% else %}}

  Alles in Ordnung.

  {{% endfor %}}"""
    automation = f"""alias: Homelab – etwas ist offline
trigger:
  - platform: event
    event_type: {EVENT_TYPE}
    event_data:
      type: problem
      kind: offline
action:
  - service: light.turn_on
    target:
      entity_id: light.flur
    data:
      color_name: red
  - service: notify.notify
    data:
      title: "{{{{ trigger.event.data.title }}}}"
      message: "{{{{ trigger.event.data.name }}}}: {{{{ trigger.event.data.reason }}}}"
"""
    return {"card": card, "automation": automation.strip()}


def switch_transport(old: str) -> None:
    """Beim Wechsel zwischen REST und MQTT die Sensoren des alten Wegs abräumen (so gut es geht),
    damit sie in Home Assistant nicht doppelt stehen. Danach beginnt die Übertragung von vorn."""
    pushed = memory().get("pushed") or {}
    try:
        if old == "mqtt" and mqtt.configured():
            publisher = mqtt.build_publisher()
            try:
                mqtt.remove_all(publisher, pushed)
            finally:
                publisher.close()
        elif old == "rest" and configured():
            client = build_client()
            try:
                for entity_id in pushed:
                    if "." in entity_id and "/" not in entity_id:
                        client.remove_state(entity_id)
            finally:
                client.close()
    except (HomeAssistantError, mqtt.MqttError, ValueError):
        pass   # nicht erreichbar: die alten Sensoren verschwinden mit dem nächsten Neustart bzw. laufen ab
    mem = memory()
    mem["pushed"] = {}
    _remember(mem)


def forget() -> None:
    """Gedächtnis leeren (z.B. nach neuer Adresse): nächste Übertragung sendet alles neu und meldet nichts Altes."""
    _remember({})
