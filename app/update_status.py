"""Update-Stand für Übersicht, Liste, Topologie und Home Assistant.

Zwei Quellen:

- **Update Dashboard** (app/dashboards.py): ausstehende Paket-Updates je
  Maschine. Zugeordnet wird über den Hostnamen des Systems im Dashboard —
  er muss dem Namen oder der Adresse der Maschine entsprechen.
- **Dockhand** (app/dockhand.py): Image-Updates der Docker-Container.
  Sie erscheinen an zwei Stellen: an der Maschine, auf der die Container
  laufen (alle Container ihrer Dockhand-Umgebung), und am Dienst, der mit
  einem Container verknüpft ist.

Der Stand liegt im Speicher und wird im Hintergrund aufgefrischt
(app/scheduler.py: kurz nach dem Start, danach regelmäßig) sowie über den
Knopf „Updates aktualisieren“. Die Seiten selbst lösen keine Abfragen aus —
ein nicht erreichbares System würde sonst jede Seite ausbremsen.

Fällt eine Abfrage aus, bleibt der letzte bekannte Stand dieser Quelle
stehen; der Fehler steht in `errors()` und wird auf den Seiten gezeigt.

**Ein Dienst ist mit einem Container über Umgebung und Namen verknüpft**,
nicht über die Container-ID: Docker vergibt bei jedem Neuanlegen (also bei
jedem Image-Update) eine neue ID, der Name bleibt — Dockhand selbst findet
den neuen Container so wieder. Die ID wird nur mitgeführt: für alte
Verknüpfungen, die noch keinen Namen kennen, und um einem umbenannten
Container zu folgen (`_lookup`, `sync_links`).

Dazu gehört, dass der Update-Stand nur für Container gilt, die es noch
gibt: Nach einem Update über die Schnittstelle lässt Dockhand den Eintrag
„Update verfügbar“ mit der alten Container-ID stehen, bis es das nächste
Mal selbst prüft. Solche Einträge werden beim Auffrischen verworfen.
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Optional

from app import notify, progress

# "dashboard:<id>:systems" → Liste der Systeme (wie von der API geliefert)
# "dockhand:<id>:envs"     → {Umgebungs-ID: {"id", "name", "host", "public_ip",
#                             "containers": [...] | None, "pending": [...], "error"}}
_cache: dict[str, Any] = {}
_labels: dict[str, str] = {}
_last_refresh: Optional[float] = None
_errors: list[str] = []
_lock = threading.Lock()


def reset() -> None:
    """Alles vergessen (Tests)."""
    global _last_refresh
    _cache.clear()
    _labels.clear()
    _errors.clear()
    _jobs.clear()
    _last_refresh = None


def _entry_options(entry: dict) -> dict:
    raw = entry.get("options")
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def _low(value: Any) -> str:
    return str(value or "").strip().lower()


def _entry_keys(entry: dict) -> set[str]:
    return {_low(entry.get("name")), _low(entry.get("target_address"))} - {""}


def last_refresh() -> Optional[float]:
    return _last_refresh


def errors() -> list[str]:
    return list(_errors)


def age_label(ts: Optional[float] = None) -> Optional[str]:
    ts = _last_refresh if ts is None else ts
    if ts is None:
        return None
    minutes = int((time.time() - ts) / 60)
    if minutes < 1:
        return "vor unter 1 Minute"
    if minutes < 120:
        return f"vor {minutes} Minute{'n' if minutes != 1 else ''}"
    hours = minutes // 60
    if hours < 48:
        return f"vor {hours} Stunden"
    return f"vor {hours // 24} Tagen"


# --- Abruf ---------------------------------------------------------------------------

def _with_label(label: str, exc: Exception) -> str:
    text = str(exc)
    return text if text.startswith(label) else f"{label}: {text}"


def _image(value: Any) -> str:
    """Image-Name ohne angehängten Digest (`name:tag@sha256:…`)."""
    return str(value or "").split("@", 1)[0]


def container_name(raw: dict) -> str:
    """Name eines Containers, wie Dockhand ihn liefert (ohne den führenden Schrägstrich von Docker)."""
    name = raw.get("name") or raw.get("names") or ""
    if isinstance(name, list):
        name = name[0] if name else ""
    return str(name).lstrip("/")


def same_id(a: Any, b: Any) -> bool:
    """Dieselbe Container-ID — auch wenn eine Seite sie gekürzt führt."""
    a, b = str(a or ""), str(b or "")
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 12 and (a.startswith(b) or b.startswith(a)))


LINK_KEYS = ("dockhand_connection_id", "dockhand_container_id", "dockhand_container_name", "dockhand_environment_id")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")


def options_link(opts: dict) -> Optional[dict]:
    """Die Container-Verknüpfung aus den Optionen eines Dienstes:
    {"connection", "environment", "name", "id"} — `None` ohne Verknüpfung.
    `environment` und `name` fehlen (None) nur bei alten Verknüpfungen."""
    name, env_id = opts.get("dockhand_container_name"), opts.get("dockhand_environment_id")
    container_id = opts.get("dockhand_container_id")
    try:
        connection_id = int(opts.get("dockhand_connection_id"))
        env_id = int(env_id) if name and env_id is not None else None
    except (TypeError, ValueError):
        return None
    if not container_id and env_id is None:
        return None
    return {"connection": connection_id, "environment": env_id, "name": str(name) if env_id is not None else None,
            "id": str(container_id) if container_id else None}


def service_link(entry: dict) -> Optional[dict]:
    return options_link(_entry_options(entry))


def link_options(connection_id: Any, container_id: Any, name: Any = None, environment_id: Any = None) -> dict:
    """Die vier Felder einer Verknüpfung für die Optionen eines Dienstes. Name und
    Umgebung nur zusammen und nur, wenn sie plausibel sind (sie kommen aus Formularen)."""
    name = str(name or "").strip().lstrip("/")
    try:
        env_id = int(environment_id) if str(environment_id or "").strip() != "" else None
    except (TypeError, ValueError):
        env_id = None
    if not _NAME.fullmatch(name) or env_id is None:
        name, env_id = None, None
    try:
        connection_id = int(connection_id) if str(connection_id or "").strip() else None
    except (TypeError, ValueError):
        connection_id = None
    container_id = str(container_id or "").strip() or None
    if connection_id is None or not (container_id or name):
        return {"dockhand_connection_id": None, "dockhand_container_id": None,
                "dockhand_container_name": None, "dockhand_environment_id": None}
    return {"dockhand_connection_id": connection_id, "dockhand_container_id": container_id,
            "dockhand_container_name": name, "dockhand_environment_id": env_id}


def keep_link(old_opts: dict, new_opts: dict) -> dict:
    """Beim Sichern eines Dienstes: Zeigt das Formular auf denselben Container wie
    bisher, bleibt die gespeicherte Verknüpfung stehen — das Formular kann älter sein
    als die letzte nachgeführte ID oder (alte Seite) den Namen nicht mitschicken."""
    old, new = options_link(old_opts), options_link(new_opts)
    if not old or not new or old["connection"] != new["connection"]:
        return new_opts
    if new["name"]:
        same = (new["name"], new["environment"]) == (old["name"], old["environment"])
    else:
        same = same_id(new["id"], old["id"])
    if not same:
        return new_opts
    return {**new_opts, **{k: old_opts.get(k) for k in LINK_KEYS}}


def pick(link: dict, listing: list[tuple[Any, list[dict]]]) -> Optional[tuple[Any, dict]]:
    """Sucht den verknüpften Container in `listing` — [(Umgebungs-ID, [Container, …]), …],
    Container wie von Dockhand geliefert oder aus dem geladenen Stand. Erst der gemerkte
    Name in der gemerkten Umgebung, ersatzweise die ID. Ergebnis: (Umgebungs-ID, Container)."""
    if link.get("name") and link.get("environment") is not None:
        for env_id, containers in listing:
            if str(env_id) == str(link["environment"]):
                for c in containers:
                    if container_name(c) == link["name"]:
                        return env_id, c
    for env_id, containers in listing:
        for c in containers:
            if same_id(c.get("id"), link.get("id")):
                return env_id, c
    return None


def _still_there(pending: list[dict], containers: list[dict]) -> list[dict]:
    """Update-Meldungen nur für Container, die es noch gibt. Dockhand führt sie je
    Container-ID und räumt sie nach einem Update über die Schnittstelle nicht ab — die
    Meldung des alten Containers gälte sonst dem gleichnamigen neuen."""
    return [p for p in pending
            if any(same_id(p["id"], c["id"]) for c in containers)
            or (not p["id"] and any(p["name"] and p["name"] == c["name"] for c in containers))]


def _container(raw: dict) -> dict:
    ports = set()
    for p in raw.get("ports") or []:
        if isinstance(p, dict) and p.get("PublicPort"):
            try:
                ports.add(int(p["PublicPort"]))
            except (TypeError, ValueError):
                pass
    return {"id": raw.get("id"), "name": container_name(raw), "image": _image(raw.get("image")),
            "state": raw.get("state"), "ports": sorted(ports)}


def refresh() -> dict:
    """Fragt alle aktiven Update-Dashboard- und Dockhand-Verbindungen neu ab.
    Ein nicht erreichbares System bricht nichts ab: sein letzter Stand
    bleibt stehen, der Fehler wird gemeldet.
    """
    from app import models
    from app.dashboards import DashboardError, build_dashboard
    from app.dockhand import DockhandError, build_dockhand_client

    global _last_refresh
    if _lock.locked():
        progress.phase("Wartet, bis der gerade laufende Abruf fertig ist")
    with _lock:
        new_cache: dict[str, Any] = {}
        labels: dict[str, str] = {}
        found_errors: list[str] = []
        dashboards = models.list_dashboards(enabled_only=True)
        dockhands = models.list_dockhand_connections(enabled_only=True)
        progress.plan(len(dashboards) + len(dockhands))
        if not dashboards and not dockhands:
            progress.note("Kein Update Dashboard und kein Dockhand aktiv — nichts abzurufen", state="error")

        for d in dashboards:
            key = f"dashboard:{d['id']}:systems"
            labels[key] = d["label"]
            progress.phase(f"Update Dashboard „{d['label']}“: Systeme und Paket-Updates lesen")
            conn = build_dashboard(d)
            try:
                new_cache[key] = conn.list_systems()
                progress.note(f"{len(new_cache[key])} Systeme gelesen")
            except DashboardError as exc:
                found_errors.append(_with_label(d["label"], exc))
                progress.fail(str(exc))
                if key in _cache:
                    new_cache[key] = _cache[key]
                    progress.note("Der letzte bekannte Stand bleibt stehen")
            finally:
                conn.close()
                progress.tick()

        for dh in dockhands:
            key = f"dockhand:{dh['id']}:envs"
            labels[key] = dh["label"]
            old = _cache.get(key) or {}
            progress.phase(f"Dockhand „{dh['label']}“: Umgebungen lesen")
            client = build_dockhand_client(dh)
            try:
                try:
                    environments = client.list_environments()
                except DockhandError as exc:
                    found_errors.append(_with_label(dh["label"], exc))
                    progress.fail(str(exc))
                    if old:
                        new_cache[key] = old
                        progress.note("Der letzte bekannte Stand bleibt stehen")
                    continue
                progress.plan(len(environments))
                envs: dict[int, dict] = {}
                failed: list[str] = []
                for env in environments:
                    previous = old.get(env["id"]) or {}
                    row = {"id": env["id"], "name": str(env.get("name") or env["id"]), "host": env.get("host"),
                           "public_ip": env.get("publicIp"), "containers": previous.get("containers"),
                           "pending": previous.get("pending") or [], "error": None}
                    progress.phase(f"Dockhand „{dh['label']}“ · Umgebung „{row['name']}“: Updates und Container lesen")
                    # Eine einzelne Umgebung (z.B. ausgeschalteter Docker-Host) darf die anderen nicht mitreißen.
                    try:
                        row["pending"] = [
                            {"id": u.get("containerId"), "name": str(u.get("containerName") or "").lstrip("/"),
                             "image": _image(u.get("currentImage")), "newer": u.get("newerVersion")}
                            for u in client.pending_updates(env["id"]) if u.get("hasImageUpdate")]
                    except DockhandError as exc:
                        row["error"] = str(exc)
                        failed.append(row["name"])
                    try:
                        row["containers"] = [_container(c) for c in client.list_containers(env["id"])]
                    except DockhandError as exc:
                        # Ohne Container-Liste bleibt der Update-Stand nutzbar (Zuordnung über ID/Name der Updates).
                        row["error"] = row["error"] or str(exc)
                    else:
                        row["pending"] = _still_there(row["pending"], row["containers"])
                    if row["error"]:
                        progress.fail(row["error"])
                    progress.tick()
                    envs[env["id"]] = row
                if failed:
                    found_errors.append(f"{dh['label']}: Update-Stand nicht abrufbar für " + ", ".join(sorted(failed)))
                new_cache[key] = envs
            finally:
                client.close()
                progress.tick()

        progress.phase("Stand übernehmen")
        _cache.clear()
        _cache.update(new_cache)
        _labels.clear()
        _labels.update(labels)
        _errors[:] = found_errors
        _last_refresh = time.time()
    progress.phase("Verknüpfungen der Dienste mit ihren Containern prüfen")
    healed = sync_links()
    for h in healed:
        progress.note(f"Verknüpfung nachgezogen: {h['name']}")
    progress.phase("Handlungsbedarf und Home Assistant benachrichtigen")
    notify.changed()
    return {"errors": found_errors, "healed": healed}


def run_scheduled() -> None:
    """Hintergrundlauf: darf nie eine Ausnahme nach außen tragen."""
    from app import audit
    try:
        refresh()
    except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
        audit.log("system", "update_status_fehler", fehler=str(exc))


def ensure_loaded() -> None:
    """Füllt den Stand einmalig, wenn er noch leer ist (nach dem Start der Anwendung)."""
    if _last_refresh is None:
        refresh()


# --- Maschinen: Paket-Updates aus dem Update Dashboard ------------------------------------

def _systems() -> list[tuple[int, dict]]:
    out = []
    for key, systems in _cache.items():
        if key.startswith("dashboard:") and key.endswith(":systems"):
            out.extend((int(key.split(":")[1]), s) for s in systems or [])
    return out


def system_link(entry: dict) -> Optional[tuple[int, Any]]:
    """Von Hand gesetzte Zuordnung einer Maschine zu einem System im Update Dashboard
    (Seite „Zuordnung“): (Dashboard, System-ID). Sie geht dem Abgleich über den Hostnamen vor."""
    opts = _entry_options(entry)
    if opts.get("update_dashboard_id") and opts.get("update_system_id") is not None:
        return int(opts["update_dashboard_id"]), opts["update_system_id"]
    return None


def host_update_info(entry: dict) -> Optional[dict]:
    """Stand der Maschine im Update Dashboard — `None`, wenn kein System
    zugeordnet werden kann oder noch keine Daten vorliegen. Passen mehrere
    Systeme (Name und Adresse), zählt das mit den meisten Updates.
    """
    keys = _entry_keys(entry)
    linked = system_link(entry)
    best = None
    for dashboard_id, s in _systems():
        if linked:
            if (dashboard_id, s.get("id")) != linked:
                continue
        elif _low(s.get("hostname")) not in keys:
            continue
        check = s.get("lastCheck") or {}
        info = {
            "count": int(s.get("updateCount") or 0), "security": int(s.get("securityCount") or 0),
            "reboot": bool(s.get("needsReboot")),
            "reachable": None if s.get("isReachable") is None else bool(s.get("isReachable")),
            "checked": s.get("cacheTimestamp") or check.get("completedAt"),
            "check_error": check.get("error") if check.get("status") not in (None, "success") else None,
            "system": s.get("name") or s.get("hostname"), "system_id": s.get("id"), "dashboard_id": dashboard_id,
            "linked": bool(linked),
        }
        if best is None or info["count"] > best["count"]:
            best = info
    return best


def host_update_count(entry: dict) -> Optional[int]:
    """Anzahl ausstehender Paket-Updates einer Maschine, `None` ohne Zuordnung."""
    info = host_update_info(entry)
    return info["count"] if info else None


# --- Docker: Container-Updates aus Dockhand ----------------------------------------------

def _envs(connection_id: Any) -> Optional[dict]:
    return _cache.get(f"dockhand:{connection_id}:envs")


def _all_envs() -> list[tuple[int, dict]]:
    out = []
    for key, envs in _cache.items():
        if key.startswith("dockhand:") and key.endswith(":envs"):
            out.extend((int(key.split(":")[1]), env) for env in (envs or {}).values())
    return out


def host_environment(entry: dict) -> Optional[tuple[int, dict, bool]]:
    """Dockhand-Umgebung einer Maschine: (Verbindung, Umgebung, ausdrücklich verknüpft).
    Ohne ausdrückliche Verknüpfung („Läuft Docker“) zählt die Adresse der
    Umgebung in Dockhand — aber nur, wenn sie eindeutig ist.
    """
    opts = _entry_options(entry)
    connection_id, env_id = opts.get("docker_connection_id"), opts.get("docker_environment_id")
    if connection_id and env_id is not None:
        env = (_envs(connection_id) or {}).get(int(env_id))
        return (int(connection_id), env, True) if env else None
    keys = _entry_keys(entry)
    matches = [(cid, env) for cid, env in _all_envs() if {_low(env.get("host")), _low(env.get("public_ip"))} & keys]
    if len(matches) == 1:
        return matches[0][0], matches[0][1], False
    return None


def host_container_updates(entry: dict) -> Optional[dict]:
    """Image-Updates der Container auf einer Docker-Maschine — `None`, wenn
    die Maschine keiner Dockhand-Umgebung zugeordnet ist."""
    found = host_environment(entry)
    if not found:
        return None
    connection_id, env, linked = found
    pending = sorted(env["pending"], key=lambda p: p["name"].lower())
    return {"count": len(pending), "containers": [{"name": p["name"], "image": p["image"], "id": p["id"]} for p in pending],
            "total": len(env["containers"]) if env["containers"] is not None else None,
            "environment": env["name"], "environment_id": env["id"], "connection_id": connection_id, "linked": linked}


def _has_update(env: dict, container: dict) -> bool:
    return any(same_id(p["id"], container["id"]) or (p["name"] and p["name"] == container["name"]) for p in env["pending"])


def _unlisted(p: dict) -> dict:
    """Container, von dem nur die Update-Meldung bekannt ist (Liste der Umgebung nicht abrufbar)."""
    return {"id": p["id"], "name": p["name"], "image": p["image"], "state": None, "ports": [], "listed": False}


def _lookup(envs: dict, container_id: Any, name: Any = None, env_id: Any = None) -> Optional[tuple[dict, dict]]:
    """(Umgebung, Container) zu einer Verknüpfung. Der Container ist, wer in der
    gemerkten Umgebung den gemerkten Namen trägt; die ID zählt nur ersatzweise —
    für alte Verknüpfungen ohne Namen und für umbenannte Container. Update-Meldungen
    werden nur befragt, wenn die Container-Liste einer Umgebung nicht abrufbar war."""
    link = {"name": name if env_id is not None else None, "environment": env_id, "id": container_id}
    found = pick(link, [(env["id"], env["containers"] or []) for env in envs.values()])
    if found:
        return next(env for env in envs.values() if env["id"] == found[0]), found[1]
    unlisted = [env for env in envs.values() if env["containers"] is None]
    if link["name"]:
        for env in unlisted:
            if str(env["id"]) == str(env_id):
                for p in env["pending"]:
                    if p["name"] == name:
                        return env, _unlisted(p)
    for env in unlisted:
        for p in env["pending"]:
            if same_id(p["id"], container_id):
                return env, _unlisted(p)
    return None


def service_container(entry: dict) -> Optional[dict]:
    """Der mit einem Dienst verknüpfte Container samt Update-Stand, sonst `None`
    (keine Verknüpfung, noch keine Daten oder Container nicht mehr auffindbar)."""
    link = service_link(entry)
    if not link:
        return None
    envs = _envs(link["connection"])
    if envs is None:
        return None
    found = _lookup(envs, link["id"], link["name"], link["environment"])
    if not found:
        return None
    env, c = found
    return {"id": c["id"], "name": c["name"], "image": c["image"], "state": c["state"], "environment": env["name"],
            "environment_id": env["id"], "connection_id": link["connection"], "has_update": _has_update(env, c)}


def service_has_update(entry: dict) -> Optional[bool]:
    """`True`/`False`, wenn der verknüpfte Container bekannt ist, sonst `None`."""
    container = service_container(entry)
    return container["has_update"] if container else None


# --- Container aktualisieren (über Dockhand) -------------------------------------------------

# Stand je Umgebung: {(Verbindung, Umgebung): {"state": running|done|failed, "started", "finished",
#                     "names": [...], "results": [...], "error", "actor"}}
_jobs: dict[tuple[int, int], dict] = {}


def container_job(connection_id: Any, environment_id: Any) -> Optional[dict]:
    try:
        return _jobs.get((int(connection_id), int(environment_id)))
    except (TypeError, ValueError):
        return None


def start_container_update(connection_id: int, environment_id: int, container_ids: list[str],
                           names: list[str], actor: Optional[str] = None) -> bool:
    """Stößt das Aktualisieren an und kehrt sofort zurück (das Ziehen der Images kann Minuten
    dauern). `False`, wenn für die Umgebung schon eine Aktualisierung läuft."""
    key = (int(connection_id), int(environment_id))
    current = _jobs.get(key)
    if current and current["state"] == "running":
        return False
    _jobs[key] = {"state": "running", "started": time.time(), "finished": None, "names": names, "results": [],
                  "error": None, "actor": actor}
    # der Fortschritt (falls der Browser einen mitführt) läuft im Hintergrund weiter
    threading.Thread(target=_run_container_update, args=(key, container_ids, names, actor, progress.detach()),
                     daemon=True).start()
    return True


def _run_container_update(key: tuple[int, int], container_ids: list[str], names: list[str], actor: Optional[str],
                          tracker: Optional[progress.Tracker] = None) -> None:
    with progress.adopt(tracker):
        _container_update(key, container_ids, names, actor)


def _current_ids(client: Any, environment_id: int, container_ids: list[str], names: list[str]) -> list[str]:
    """Die IDs, unter denen Dockhand die Container *jetzt* führt: Der geladene Stand kann
    älter sein als ein Update, das inzwischen woanders lief — dann gäbe es die ID nicht mehr."""
    from app.dockhand import DockhandError
    try:
        by_name = {container_name(c): c.get("id") for c in client.list_containers(environment_id)}
    except DockhandError:
        return container_ids
    return [by_name.get(name) or cid for cid, name in zip(container_ids, names)]


def _container_update(key: tuple[int, int], container_ids: list[str], names: list[str], actor: Optional[str]) -> None:
    from app import audit, models
    from app.dockhand import build_dockhand_client

    job = _jobs[key]
    state, error = "failed", None
    try:
        connection = models.get_dockhand_connection(key[0])
        if not connection:
            raise RuntimeError("Dockhand-Verbindung gibt es nicht mehr")
        progress.phase(f"Dockhand „{connection['label']}“: {len(container_ids)} Container neu anlegen",
                       ", ".join(names) + " — Images ziehen kann Minuten dauern")
        client = build_dockhand_client(connection)
        try:
            answer = client.update_containers(key[1], _current_ids(client, key[1], container_ids, names))
        finally:
            client.close()
        job["results"] = [{"name": r.get("containerName") or r.get("containerId"), "ok": bool(r.get("success")),
                           "error": r.get("error") or ""} for r in answer.get("results") or []]
        failed = [r for r in job["results"] if not r["ok"]]
        state = "failed" if failed or not answer.get("success", True) else "done"
        for r in job["results"]:
            progress.note(f"{r['name']}: " + ("neu angelegt" if r["ok"] else (r["error"] or "fehlgeschlagen")),
                          state="done" if r["ok"] else "error")
        if failed:
            error = "; ".join(f"{r['name']}: {r['error'] or 'fehlgeschlagen'}" for r in failed)
    except Exception as exc:  # noqa: BLE001 - der Stand muss in jedem Fall enden
        error = str(exc)
        progress.fail(error)
    audit.log("dockhand", "container_aktualisiert" if state == "done" else "container_aktualisierung_fehlgeschlagen",
              actor=actor, container=names, fehler=error)
    try:
        refresh()   # neue Container-IDs: Verknüpfungen nachziehen, Update-Stand auffrischen
    except Exception:  # noqa: BLE001
        pass
    try:
        from app import github
        updated = [r["name"] for r in job["results"] if r["ok"]]
        for name in github.after_container_update(key[0], key[1], updated) if updated else []:
            progress.note(f"{name}: neue Version als installiert vermerkt (GitHub)")
    except Exception:  # noqa: BLE001 - ein Zusatz, der das Ergebnis des Updates nicht kippen darf
        pass
    # Erst jetzt gilt der Auftrag als beendet: wer „Aktualisiert“ sieht, sieht auch schon den
    # neuen Stand (und die nachgezogenen Verknüpfungen), nicht noch den von vor dem Update.
    job["error"], job["finished"] = error, time.time()
    job["state"] = state


# --- Verknüpfungen nachziehen ------------------------------------------------------------

def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _guess(entry: dict, connection_id: int, envs: dict, hosts: list[dict]) -> Optional[tuple[dict, dict]]:
    """Für alte Verknüpfungen ohne gemerkten Namen: den Container vorsichtig
    wiederfinden — nur bei eindeutigem Treffer. Erst über den Namen (erster
    Teil des Dienstnamens = Container-Name), dann über den veröffentlichten
    Port auf der Maschine des Dienstes, wenn der Name dazu passt."""
    label = _norm(str(entry.get("name") or "").split(".")[0])
    if not label:
        return None
    address = _low(entry.get("target_address"))
    local_ids = {env["id"] for env in envs.values() if address and address in (_low(env.get("host")), _low(env.get("public_ip")))}
    for h in hosts:
        if address and address in _entry_keys(h):
            found = host_environment(h)
            if found and found[0] == connection_id:
                local_ids.add(found[1]["id"])
    local = [env for env in envs.values() if env["id"] in local_ids]

    def unique(matches: list[tuple[dict, dict]]) -> Optional[tuple[dict, dict]]:
        return matches[0] if len(matches) == 1 else None

    for scope in ([local] if local else []) + [list(envs.values())]:
        hit = unique([(env, c) for env in scope for c in env["containers"] or [] if _norm(c["name"]) == label])
        if hit:
            return hit
    port = entry.get("target_port")
    if local and port:
        def related(name: str) -> bool:
            n = _norm(name)
            return bool(n) and (n.startswith(label) or label.startswith(n))
        return unique([(env, c) for env in local for c in env["containers"] or []
                       if port in c["ports"] and related(c["name"])])
    return None


def container_owners(skip: Optional[int] = None):
    """Welcher Dienst ist mit einem Container verknüpft? Liefert eine Funktion
    (Verbindung, Umgebung, Container) → Name des Dienstes oder None. Gezählt wird wie
    überall: Name in der Umgebung, bei alten Verknüpfungen die ID."""
    from app import models

    by_name, by_id = {}, []
    for entry in models.list_entries(type_="service"):
        link = service_link(entry)
        if not link or entry["id"] == skip:
            continue
        if link["name"]:
            by_name[(link["connection"], link["environment"], link["name"])] = entry["name"]
        else:
            by_id.append((link["connection"], link["id"], entry["name"]))

    def owner(connection_id: int, environment_id: Any, container: dict) -> Optional[str]:
        try:
            found = by_name.get((connection_id, int(environment_id), container_name(container)))
        except (TypeError, ValueError):
            found = None
        return found or next((name for cid, container_id, name in by_id
                              if cid == connection_id and same_id(container_id, container.get("id"))), None)
    return owner


def remember(entry: dict, environment_id: Any, container: dict) -> None:
    """Hält am Dienst fest, was eine frische Abfrage bei Dockhand über seinen Container
    ergeben hat (Reiter „Dockhand“): die aktuelle ID, bei einer alten Verknüpfung auch
    Namen und Umgebung. Schreibt nur bei Änderungen."""
    from app import models

    opts = _entry_options(entry)
    link, name = options_link(opts), container_name(container)
    if not link or not container.get("id") or (link["name"] and name == link["name"] + "-old"):
        return
    new = link_options(link["connection"], container["id"], name, environment_id)
    if new["dockhand_container_name"] is None or all(opts.get(k) == v for k, v in new.items()):
        return
    models.update_entry(entry["id"], options={**opts, **new})


def sync_links() -> list[dict]:
    """Gleicht die Container-Verknüpfungen der Dienste mit dem geladenen Stand ab:
    führt die Container-ID nach (sie wechselt bei jedem Neuanlegen), folgt einem
    umbenannten Container und merkt sich bei alten Verknüpfungen Namen und Umgebung.
    Ohne Netzwerkzugriff; schreibt nur bei Änderungen. Zurück kommen die Dienste,
    deren Container eine neue ID bekommen hat.
    """
    from app import audit, models

    entries = models.list_entries()
    hosts = [e for e in entries if e["type"] == "host"]
    services = []
    for e in entries:
        link = service_link(e) if e["type"] == "service" else None
        if link:
            services.append((e, _entry_options(e), link))
    resolved = {}
    for entry, _, link in services:
        envs = _envs(link["connection"])
        found = _lookup(envs, link["id"], link["name"], link["environment"]) if envs else None
        if found:
            resolved[entry["id"]] = found
    taken = {(link["connection"], link["id"]) for _, _, link in services}
    taken |= {(link["connection"], resolved[e["id"]][1]["id"]) for e, _, link in services if e["id"] in resolved}
    healed = []
    for entry, opts, link in services:
        envs = _envs(link["connection"])
        if not envs:
            continue
        found = resolved.get(entry["id"])
        if not found and not link["name"]:
            found = _guess(entry, link["connection"], envs, hosts)
            if found and (link["connection"], found[1]["id"]) in taken:
                found = None   # gehört schon einem anderen Dienst
        if not found or not found[1]["id"] or found[1].get("listed") is False:
            continue
        env, c = found
        if link["name"] and c["name"] == link["name"] + "-old":
            continue   # Dockhand legt gerade neu an: der alte Container heißt kurz „<name>-old“, der neue kommt gleich
        new = link_options(link["connection"], c["id"], c["name"], env["id"])
        if all(opts.get(k) == v for k, v in new.items()):
            continue
        models.update_entry(entry["id"], options={**opts, **new})
        if not same_id(c["id"], link["id"]):
            taken.add((link["connection"], c["id"]))
            healed.append({"name": entry["name"], "container": c["name"], "environment": env["name"]})
            audit.log("dockhand", "verknuepfung_nachgezogen", name=entry["name"], container=c["name"],
                      umgebung=env["name"], alte_id=str(link["id"] or "")[:12], neue_id=str(c["id"])[:12])
    return healed


# --- Stand für die Oberfläche ---------------------------------------------------------------

def status(entries: Optional[list[dict]] = None) -> dict:
    """Was geladen ist — für die Zeile „Update-Stand“ auf Übersicht und Liste.
    Mit `entries` zusätzlich, was sich keiner Maschine zuordnen ließ."""
    from app import models

    systems, envs = _systems(), _all_envs()
    result = {
        "configured": bool(models.list_dashboards(enabled_only=True) or models.list_dockhand_connections(enabled_only=True)),
        "loaded": _last_refresh is not None, "age": age_label(), "errors": errors(),
        "systems": len(systems), "environments": len(envs),
        "unassigned_systems": [], "unassigned_environments": [],
    }
    if entries is not None:
        free = unassigned(entries)
        result["unassigned_systems"] = [{"name": s["name"], "count": s["count"]} for s in free["systems"] if s["count"]]
        result["unassigned_environments"] = [{"name": e["name"], "count": e["count"]} for e in free["environments"] if e["count"]]
    return result


def unassigned(entries: list[dict]) -> dict:
    """Systeme (Update Dashboard) und Docker-Umgebungen (Dockhand), die zu keiner
    Maschine im Hub gehören — für die Seite „Zuordnung“. Je Zeile die Kennungen
    und ein Vorschlag, welche Maschine gemeint sein könnte (`suggest`: Eintrags-ID)."""
    hosts = [e for e in entries if e["type"] == "host"]
    keys = set().union(*[_entry_keys(h) for h in hosts]) if hosts else set()
    linked_systems = {system_link(h) for h in hosts} - {None}
    used_envs = set()
    for h in hosts:
        found = host_environment(h)
        if found:
            used_envs.add((found[0], found[1]["id"]))

    def suggest(*names: Any) -> Optional[int]:
        wanted = {_norm(str(n)) for n in names if n} - {""}
        hits = [h["id"] for h in hosts
                if wanted & {_norm(part) for part in str(h["name"]).split(".")[:2] if part and part not in ("host", "srv")}]
        return hits[0] if len(hits) == 1 else None

    systems = sorted(
        ({"dashboard_id": did, "dashboard": _labels.get(f"dashboard:{did}:systems", ""), "id": s.get("id"),
          "name": s.get("name") or s.get("hostname"), "hostname": s.get("hostname") or "",
          "count": int(s.get("updateCount") or 0), "security": int(s.get("securityCount") or 0),
          "suggest": suggest(s.get("name"), s.get("hostnameRemote"))}
         for did, s in _systems() if _low(s.get("hostname")) not in keys and (did, s.get("id")) not in linked_systems),
        key=lambda x: (-x["count"], str(x["name"]).lower()))
    environments = sorted(
        ({"connection_id": cid, "connection": _labels.get(f"dockhand:{cid}:envs", ""), "id": env["id"], "name": env["name"],
          "host": env.get("host") or env.get("public_ip") or "", "count": len(env["pending"]),
          "containers": [p["name"] for p in env["pending"]],
          "total": len(env["containers"]) if env["containers"] is not None else None, "suggest": suggest(env["name"])}
         for cid, env in _all_envs() if (cid, env["id"]) not in used_envs),
        key=lambda x: (-x["count"], x["name"].lower()))
    return {"systems": systems, "environments": environments}
