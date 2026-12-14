"""Pi-hole-Sync nach dem Vorbild von nebula-sync (selektiver Modus): genau
ein Pi-hole-Ziel ist Master, alle anderen aktiven Pi-hole-Ziele sind
Replikas und werden auf den Stand des Masters gebracht — Gruppen,
Blocklisten (Adlists), Domains (Allow/Deny, exakt und Regex), Clients und
auf Wunsch einzelne Bereiche der Konfiguration.

Bewusst nicht übertragen:
- `dns.hosts` (lokale DNS-Einträge) — die schreibt der normale Abgleich je
  Ziel, mit eigenen Ausschlüssen; ein Sync würde sie überschreiben.
- Teleporter (Vollsicherung) — enthielte auch Passwörter, Webserver und
  `dns.hosts`.

Gruppen werden über ihren Namen zugeordnet, nicht über ihre ID: Die IDs
vergibt jede Instanz selbst. Die Standardgruppe (ID 0) entspricht sich
immer. Die Replikas spiegeln den Master — was dort fehlt, wird auf der
Replika gelöscht. Der Probelauf zeigt vorher, was passieren würde.

Außerdem: Stand je Pi-hole (Versionen gegen die neueste Version, Alter der
Gravity-Datenbank, fehlerhafte Listen) und Aufträge im Hintergrund
(Sync, Gravity), deren Protokoll in `pihole_jobs` landet.
"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional
from urllib.parse import quote, urlparse

import httpx

from app import audit, models, settings
from app.targets.base import AdapterError
from app.targets.pihole import PiholeAdapter

# (Schlüssel, Bezeichnung, Hinweis) — Reihenfolge = Reihenfolge der Anwendung.
GRAVITY_ITEMS = [
    ("groups", "Gruppen", "Grundlage für die Zuordnung von Listen, Domains und Clients"),
    ("adlists", "Blocklisten", "Adlists und Allowlists inkl. Gruppen-Zuordnung"),
    ("domains", "Domains", "Allow/Deny, exakt und Regex"),
    ("clients", "Clients", "Client-Zuordnung zu Gruppen"),
]
CONFIG_ITEMS = [
    ("config_dns", "DNS-Einstellungen", "Upstreams, Optionen, CNAMEs — ohne die lokalen DNS-Einträge"),
    ("config_dhcp", "DHCP", "Vorsicht: zwei aktive DHCP-Server im selben Netz stören sich"),
    ("config_ntp", "NTP", ""),
    ("config_resolver", "Resolver", ""),
    ("config_database", "Datenbank", "Aufbewahrung der Abfragen"),
    ("config_misc", "Sonstiges", "u.a. dnsmasq_lines (Wildcard-Eintrag)"),
]
ALL_ITEMS = [k for k, _, _ in GRAVITY_ITEMS + CONFIG_ITEMS]
# Nie übertragen: wird vom Abgleich je Ziel verwaltet.
CONFIG_SKIP = {"dns": {"hosts"}}

GRAVITY_TIMEOUT = 900.0
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pihole")
_sync_lock = threading.Lock()


class PiholeApi(PiholeAdapter):
    """Pi-hole-v6-API über den bestehenden Adapter (Anmeldung, Abmeldung,
    erneute Anmeldung bei 401), ergänzt um Listen, Gruppen, Domains,
    Clients, Konfiguration, Versionen und Gravity."""

    def _call(self, method: str, path: str, ok: tuple[int, ...] = (200, 201, 204), **kwargs: Any) -> Any:
        resp = self._request(method, path, **kwargs)
        if resp.status_code not in ok:
            detail = ""
            try:
                error = resp.json().get("error", {})
                detail = ": " + " — ".join(str(x) for x in (error.get("message"), error.get("hint")) if x)
            except ValueError:
                detail = f": {resp.text[:200]}" if resp.text else ""
            if resp.status_code == 403:
                detail += " (App-Passwort? Dann braucht es webserver.api.app_sudo = true)"
            raise AdapterError(f"Pi-hole {self.label}: {method} {path} → {resp.status_code}{detail}")
        if resp.status_code == 204 or not resp.content:
            return None
        ctype = resp.headers.get("content-type", "")
        return resp.json() if "json" in ctype else resp.text

    # --- Lesen ---
    def version(self) -> dict:
        return (self._call("GET", "/api/info/version") or {}).get("version", {})

    def summary(self) -> dict:
        return self._call("GET", "/api/stats/summary") or {}

    def groups(self) -> list[dict]:
        return (self._call("GET", "/api/groups") or {}).get("groups", [])

    def adlists(self) -> list[dict]:
        return (self._call("GET", "/api/lists") or {}).get("lists", [])

    def domains(self) -> list[dict]:
        return (self._call("GET", "/api/domains") or {}).get("domains", [])

    def clients(self) -> list[dict]:
        return (self._call("GET", "/api/clients") or {}).get("clients", [])

    def config(self) -> dict:
        return (self._call("GET", "/api/config") or {}).get("config", {})

    # --- Schreiben ---
    def add_group(self, g: dict) -> None:
        self._call("POST", "/api/groups", json={"name": g["name"], "comment": g["comment"], "enabled": g["enabled"]})

    def put_group(self, current_name: str, g: dict) -> None:
        self._call("PUT", f"/api/groups/{quote(current_name, safe='')}",
                   json={"name": g["name"], "comment": g["comment"], "enabled": g["enabled"]})

    def delete_group(self, name: str) -> None:
        self._call("DELETE", f"/api/groups/{quote(name, safe='')}")

    def add_adlist(self, item: dict) -> None:
        self._call("POST", "/api/lists", params={"type": item["type"]},
                   json={"address": item["address"], "comment": item["comment"], "groups": item["groups"],
                         "enabled": item["enabled"]})

    def put_adlist(self, item: dict) -> None:
        self._call("PUT", f"/api/lists/{quote(item['address'], safe='')}", params={"type": item["type"]},
                   json={"type": item["type"], "comment": item["comment"], "groups": item["groups"],
                         "enabled": item["enabled"]})

    def delete_adlist(self, item: dict) -> None:
        self._call("DELETE", f"/api/lists/{quote(item['address'], safe='')}", params={"type": item["type"]})

    def add_domain(self, item: dict) -> None:
        self._call("POST", f"/api/domains/{item['type']}/{item['kind']}",
                   json={"domain": item["domain"], "comment": item["comment"], "groups": item["groups"],
                         "enabled": item["enabled"]})

    def put_domain(self, item: dict) -> None:
        self._call("PUT", f"/api/domains/{item['type']}/{item['kind']}/{quote(item['domain'], safe='')}",
                   json={"type": item["type"], "kind": item["kind"], "comment": item["comment"],
                         "groups": item["groups"], "enabled": item["enabled"]})

    def delete_domain(self, item: dict) -> None:
        self._call("DELETE", f"/api/domains/{item['type']}/{item['kind']}/{quote(item['domain'], safe='')}")

    def add_client(self, item: dict) -> None:
        self._call("POST", "/api/clients",
                   json={"client": item["client"], "comment": item["comment"], "groups": item["groups"]})

    def put_client(self, item: dict) -> None:
        self._call("PUT", f"/api/clients/{quote(item['client'], safe='')}",
                   json={"comment": item["comment"], "groups": item["groups"]})

    def delete_client(self, item: dict) -> None:
        self._call("DELETE", f"/api/clients/{quote(item['client'], safe='')}")

    def patch_config(self, section: str, values: dict) -> None:
        self._call("PATCH", "/api/config", json={"config": {section: values}})

    def run_gravity(self) -> str:
        """`pihole -g` — die Antwort ist die gestreamte Ausgabe; dauert je
        nach Listen einige Minuten."""
        text = self._call("POST", "/api/action/gravity", timeout=httpx.Timeout(GRAVITY_TIMEOUT, connect=10.0))
        return _ANSI.sub("", text or "")


def build_api(target: dict) -> PiholeApi:
    return PiholeApi(target)


# --- Einstellungen ----------------------------------------------------------------

def master_id() -> Optional[int]:
    raw = settings.get("pihole_master_target_id")
    return int(raw) if raw.isdigit() else None


def selected_items() -> list[str]:
    raw = settings.get("pihole_sync_items")
    return [k for k in ALL_ITEMS if k in raw.split(",")]


def excluded_ids() -> set[int]:
    return {int(x) for x in settings.get("pihole_sync_excluded").split(",") if x.strip().isdigit()}


def update_hosts() -> dict[int, int]:
    """Ziel-ID → Maschinen-Eintrag für `pihole -up` (von Hand zugeordnet)."""
    try:
        raw = json.loads(settings.get("pihole_update_hosts") or "{}")
    except ValueError:
        return {}
    return {int(k): int(v) for k, v in raw.items() if str(k).isdigit() and str(v).isdigit()}


def pihole_targets() -> list[dict]:
    return models.list_targets(kind="pihole")


def roles() -> tuple[Optional[dict], list[dict]]:
    """(Master, Replikas) — nur aktive Ziele; ohne gültigen Master keine Replikas."""
    mid = master_id()
    targets = [t for t in pihole_targets() if t["enabled"]]
    master = next((t for t in targets if t["id"] == mid), None)
    if not master:
        return None, []
    skip = excluded_ids()
    return master, [t for t in targets if t["id"] != mid and t["id"] not in skip]


# --- Zustand lesen und vergleichen --------------------------------------------------

def _norm_comment(value: Any) -> str:
    return "" if value is None else str(value)


def fetch_state(api: PiholeApi, items: list[str], adlists: Optional[list[dict]] = None) -> dict:
    """Liest, was für `items` gebraucht wird; `adlists` = schon gelesene Listen."""
    state: dict[str, Any] = {}
    gravity = {"groups", "adlists", "domains", "clients"} & set(items)
    if gravity:
        # Gruppen braucht jede Gravity-Art für die Zuordnung über den Namen.
        state["groups"] = api.groups()
    if "adlists" in items:
        state["adlists"] = adlists if adlists is not None else api.adlists()
    if "domains" in items:
        state["domains"] = api.domains()
    if "clients" in items:
        state["clients"] = api.clients()
    if any(i.startswith("config_") for i in items):
        state["config"] = api.config()
    return state


def _group_names(groups: list[dict]) -> dict[int, str]:
    return {int(g["id"]): g["name"] for g in groups}


def _map_groups(ids: list[int], master_names: dict[int, str], replica_ids: dict[str, int]) -> list[int]:
    """Gruppen-IDs des Masters → IDs der Replika (über den Namen; 0 bleibt 0).
    Fehlt eine Gruppe auf der Replika, entfällt sie."""
    result = set()
    for gid in ids or [0]:
        if int(gid) == 0:
            result.add(0)
            continue
        name = master_names.get(int(gid))
        if name is not None and name in replica_ids:
            result.add(replica_ids[name])
    return sorted(result) or [0]


def _diff_config(master: Any, replica: Any) -> Any:
    """Nur die abweichenden Blätter (verschachtelte dicts), sonst None."""
    if isinstance(master, dict) and isinstance(replica, dict):
        out = {}
        for key, value in master.items():
            sub = _diff_config(value, replica.get(key))
            if sub is not None:
                out[key] = sub
        return out or None
    return None if master == replica else master


def _plan_collection(kind: str, master_items: list[dict], replica_items: list[dict], key: Callable,
                     fields: tuple[str, ...], to_target: Callable[[dict], dict]) -> list[dict]:
    """Anlegen/Ändern/Löschen, damit `replica_items` `master_items` entspricht."""
    changes = []
    replica_by_key = {key(r): r for r in replica_items}
    master_keys = set()
    for m in master_items:
        k = key(m)
        master_keys.add(k)
        want = to_target(m)
        have = replica_by_key.get(k)
        if have is None:
            changes.append({"kind": kind, "op": "create", "key": k, "item": want})
            continue
        current = {f: (_norm_comment(have.get(f)) if f == "comment" else
                       sorted(have.get(f) or [0]) if f == "groups" else have.get(f)) for f in fields}
        target = {f: (_norm_comment(want.get(f)) if f == "comment" else want.get(f)) for f in fields}
        if current != target:
            changes.append({"kind": kind, "op": "update", "key": k, "item": want,
                            "fields": [f for f in fields if current[f] != target[f]]})
    for r in replica_items:
        if key(r) not in master_keys:
            changes.append({"kind": kind, "op": "delete", "key": key(r), "item": r})
    return changes


def plan(master_state: dict, replica_state: dict, items: list[str]) -> list[dict]:
    """Alle Änderungen für eine Replika. Gruppen zuerst, Löschungen von
    Gruppen zuletzt (siehe `apply`)."""
    changes: list[dict] = []
    m_groups = master_state.get("groups", [])
    r_groups = replica_state.get("groups", [])
    master_names = _group_names(m_groups)

    if "groups" in items:
        m_default = next((g for g in m_groups if int(g["id"]) == 0), None)
        r_default = next((g for g in r_groups if int(g["id"]) == 0), None)
        if m_default and r_default and (
                m_default["name"], _norm_comment(m_default.get("comment")), bool(m_default.get("enabled"))) != (
                r_default["name"], _norm_comment(r_default.get("comment")), bool(r_default.get("enabled"))):
            changes.append({"kind": "groups", "op": "update", "key": r_default["name"], "default": True,
                            "item": {"name": m_default["name"], "comment": _norm_comment(m_default.get("comment")),
                                     "enabled": bool(m_default.get("enabled"))}})
        changes += _plan_collection(
            "groups", [g for g in m_groups if int(g["id"]) != 0], [g for g in r_groups if int(g["id"]) != 0],
            key=lambda g: g["name"], fields=("comment", "enabled"),
            to_target=lambda g: {"name": g["name"], "comment": _norm_comment(g.get("comment")),
                                 "enabled": bool(g.get("enabled"))})

    # Gruppen-IDs der Replika nach dem Gruppen-Sync: vorhandene plus neu angelegte
    # (deren ID steht erst nach dem Anlegen fest — `apply` liest sie dann neu).
    replica_ids = {g["name"]: int(g["id"]) for g in r_groups}
    if "groups" in items:
        for c in changes:
            if c["kind"] == "groups" and c["op"] == "create":
                replica_ids.setdefault(c["key"], -1)

    def groups_of(item: dict) -> list[int]:
        return _map_groups(item.get("groups") or [0], master_names, replica_ids)

    if "adlists" in items:
        changes += _plan_collection(
            "adlists", master_state.get("adlists", []), replica_state.get("adlists", []),
            key=lambda a: (a["address"], a["type"]), fields=("comment", "enabled", "groups"),
            to_target=lambda a: {"address": a["address"], "type": a["type"], "comment": _norm_comment(a.get("comment")),
                                 "enabled": bool(a.get("enabled")), "groups": groups_of(a)})
    if "domains" in items:
        changes += _plan_collection(
            "domains", master_state.get("domains", []), replica_state.get("domains", []),
            key=lambda d: (d["domain"], d["type"], d["kind"]), fields=("comment", "enabled", "groups"),
            to_target=lambda d: {"domain": d["domain"], "type": d["type"], "kind": d["kind"],
                                 "comment": _norm_comment(d.get("comment")), "enabled": bool(d.get("enabled")),
                                 "groups": groups_of(d)})
    if "clients" in items:
        changes += _plan_collection(
            "clients", master_state.get("clients", []), replica_state.get("clients", []),
            key=lambda c: c["client"], fields=("comment", "groups"),
            to_target=lambda c: {"client": c["client"], "comment": _norm_comment(c.get("comment")),
                                 "groups": groups_of(c)})

    for item in items:
        if not item.startswith("config_"):
            continue
        section = item[len("config_"):]
        skip = CONFIG_SKIP.get(section, set())
        m_sec = {k: v for k, v in (master_state.get("config", {}).get(section) or {}).items() if k not in skip}
        r_sec = {k: v for k, v in (replica_state.get("config", {}).get(section) or {}).items() if k not in skip}
        diff = _diff_config(m_sec, r_sec)
        if diff:
            changes.append({"kind": "config", "op": "update", "key": section, "item": diff,
                            "fields": sorted(diff)})
    return changes


KIND_LABELS = {"groups": "Gruppe", "adlists": "Liste", "domains": "Domain", "clients": "Client", "config": "Konfiguration"}
OP_LABELS = {"create": "anlegen", "update": "ändern", "delete": "löschen"}


def describe(change: dict) -> str:
    key = change["key"]
    if isinstance(key, tuple):
        key = " · ".join(str(k) for k in key)
    text = f"{KIND_LABELS.get(change['kind'], change['kind'])} {OP_LABELS[change['op']]}: {key}"
    if change.get("fields"):
        text += f" ({', '.join(change['fields'])})"
    return text


def count(changes: list[dict]) -> dict:
    result = {"create": 0, "update": 0, "delete": 0}
    for c in changes:
        result[c["op"]] += 1
    return result


# --- Anwenden --------------------------------------------------------------------------

def apply(api: PiholeApi, changes: list[dict], master_state: dict, log: Callable[[str], None]) -> tuple[int, list[str]]:
    """Wendet die Änderungen an. Reihenfolge: Gruppen anlegen/ändern, dann
    Listen/Domains/Clients, dann Löschungen, zuletzt Gruppen löschen und
    Konfiguration. Liefert (erfolgreich, Fehler)."""
    done, errors = 0, []

    def run(change: dict, action: Callable[[], None]) -> None:
        nonlocal done
        try:
            action()
            done += 1
            log(f"  ✓ {describe(change)}\n")
        except AdapterError as exc:
            errors.append(f"{describe(change)}: {exc}")
            log(f"  ✗ {describe(change)}: {exc}\n")

    groups = [c for c in changes if c["kind"] == "groups"]
    for c in groups:
        if c["op"] == "create":
            run(c, lambda c=c: api.add_group(c["item"]))
        elif c["op"] == "update":
            run(c, lambda c=c: api.put_group(c["key"], c["item"]))

    others = [c for c in changes if c["kind"] in ("adlists", "domains", "clients")]
    if any(c["op"] != "delete" for c in others):
        # Neu angelegte Gruppen haben jetzt IDs — Zuordnung neu berechnen.
        master_names = _group_names(master_state.get("groups", []))
        replica_ids = {g["name"]: int(g["id"]) for g in api.groups()}
        for c in others:
            if c["op"] != "delete" and "groups" in c["item"]:
                master_item = c.get("master_groups")
                c["item"]["groups"] = _map_groups(master_item, master_names, replica_ids) if master_item is not None \
                    else [g for g in c["item"]["groups"] if g >= 0] or [0]

    writers = {
        "adlists": (api.add_adlist, api.put_adlist, api.delete_adlist),
        "domains": (api.add_domain, api.put_domain, api.delete_domain),
        "clients": (api.add_client, api.put_client, api.delete_client),
    }
    for c in others:
        add, put, _ = writers[c["kind"]]
        if c["op"] == "create":
            run(c, lambda c=c, add=add: add(c["item"]))
        elif c["op"] == "update":
            run(c, lambda c=c, put=put: put(c["item"]))
    for c in others:
        if c["op"] == "delete":
            _, _, delete = writers[c["kind"]]
            run(c, lambda c=c, delete=delete: delete(c["item"]))
    for c in groups:
        if c["op"] == "delete":
            run(c, lambda c=c: api.delete_group(c["key"]))
    for c in changes:
        if c["kind"] == "config":
            run(c, lambda c=c: api.patch_config(c["key"], c["item"]))
    return done, errors


def _attach_master_groups(changes: list[dict], master_state: dict) -> None:
    """Merkt sich die Gruppen-IDs des Masters je Änderung, damit `apply`
    nach dem Anlegen neuer Gruppen richtig zuordnen kann."""
    sources = {
        "adlists": {(a["address"], a["type"]): a for a in master_state.get("adlists", [])},
        "domains": {(d["domain"], d["type"], d["kind"]): d for d in master_state.get("domains", [])},
        "clients": {c["client"]: c for c in master_state.get("clients", [])},
    }
    for c in changes:
        if c["kind"] in sources and c["op"] != "delete":
            original = sources[c["kind"]].get(c["key"])
            if original is not None:
                c["master_groups"] = original.get("groups") or [0]


# --- Aufträge -----------------------------------------------------------------------------

class _Log:
    def __init__(self, job_id: int):
        self.job_id = job_id
        self.pending: list[str] = []
        self.last = time.monotonic()

    def __call__(self, text: str) -> None:
        self.pending.append(text)
        if time.monotonic() - self.last > 1.0 or sum(len(p) for p in self.pending) > 8000:
            self.flush()

    def flush(self) -> None:
        if self.pending:
            models.append_pihole_output(self.job_id, "".join(self.pending))
        self.pending, self.last = [], time.monotonic()


def start_sync(trigger: str, actor: Optional[str] = None, dry_run: bool = False) -> Optional[int]:
    """Legt einen Sync-Auftrag an und führt ihn im Hintergrund aus. `None`,
    wenn schon einer läuft."""
    if models.active_pihole_job("sync"):
        return None
    job_id = models.create_pihole_job(kind="sync", trigger=trigger, actor=actor, dry_run=1 if dry_run else 0,
                                      status="queued", created_at=models.now())
    _executor.submit(run_sync, job_id)
    return job_id


def run_sync(job_id: int) -> None:
    job = models.get_pihole_job(job_id)
    if not job:
        return
    dry_run = bool(job["dry_run"])
    log = _Log(job_id)
    summary: dict[str, Any] = {}
    status = "failed"
    with _sync_lock:
        models.update_pihole_job(job_id, status="running")
        try:
            master, replicas = roles()
            items = selected_items()
            if not master:
                raise AdapterError("Kein Master festgelegt (oder das Master-Ziel ist deaktiviert).")
            if not replicas:
                raise AdapterError("Keine Replikas — außer dem Master gibt es kein aktives, einbezogenes Pi-hole-Ziel.")
            if not items:
                raise AdapterError("Nichts zum Übertragen ausgewählt.")
            log(f"{'Probelauf' if dry_run else 'Sync'}: {master['label']} → "
                f"{', '.join(r['label'] for r in replicas)}\nÜbertragen: {', '.join(items)}\n\n")
            api = build_api(master)
            try:
                master_state = fetch_state(api, items)
            finally:
                api.close()
            failed = 0
            for replica in replicas:
                log(f"▶ {replica['label']}\n")
                api = build_api(replica)
                try:
                    changes = plan(master_state, fetch_state(api, items), items)
                    _attach_master_groups(changes, master_state)
                    counts = count(changes)
                    entry: dict[str, Any] = {**counts, "label": replica["label"], "errors": []}
                    if not changes:
                        log("  bereits synchron\n")
                    elif dry_run:
                        for c in changes:
                            log(f"  • {describe(c)}\n")
                    else:
                        _, errors = apply(api, changes, master_state, log)
                        entry["errors"] = errors
                        failed += bool(errors)
                        lists_changed = any(c["kind"] == "adlists" for c in changes)
                        if lists_changed and settings.get_bool("pihole_sync_gravity"):
                            log("  Gravity wird aktualisiert …\n")
                            log.flush()
                            output = api.run_gravity()
                            log("  " + (output.strip().splitlines() or ["fertig"])[-1] + "\n")
                    summary[str(replica["id"])] = entry
                except (AdapterError, ValueError, KeyError, TypeError) as exc:
                    failed += 1
                    summary[str(replica["id"])] = {"label": replica["label"], "errors": [str(exc)]}
                    log(f"  ✗ {exc}\n")
                finally:
                    api.close()
                log("\n")
            status = "success" if not failed else ("partial" if failed < len(replicas) else "failed")
        except AdapterError as exc:
            log(f"{exc}\n")
        except Exception as exc:  # der Auftrag muss immer einen Endzustand bekommen
            log(f"Unerwarteter Fehler: {type(exc).__name__}: {exc}\n")
        finally:
            log.flush()
            models.update_pihole_job(job_id, status=status, summary=json.dumps(summary, ensure_ascii=False),
                                     finished_at=models.now())
    audit.log("pihole", "probelauf" if dry_run else "sync", actor=job["actor"], auftrag=job_id, status=status,
              ausloeser=job["trigger"])


def start_gravity(target: dict, trigger: str, actor: Optional[str] = None) -> Optional[int]:
    if models.active_pihole_job("gravity", target["id"]):
        return None
    job_id = models.create_pihole_job(kind="gravity", target_id=target["id"], trigger=trigger, actor=actor,
                                      status="queued", created_at=models.now())
    _executor.submit(run_gravity, job_id)
    return job_id


def run_gravity(job_id: int) -> None:
    job = models.get_pihole_job(job_id)
    target = models.get_target(job["target_id"]) if job and job["target_id"] else None
    if not job:
        return
    models.update_pihole_job(job_id, status="running")
    status = "failed"
    log = _Log(job_id)
    try:
        if not target:
            raise AdapterError("Das Ziel wurde gelöscht.")
        log(f"Gravity auf {target['label']} (pihole -g) …\n\n")
        log.flush()
        api = build_api(target)
        try:
            log(api.run_gravity())
        finally:
            api.close()
        status = "success"
    except AdapterError as exc:
        log(f"\n{exc}\n")
    except Exception as exc:
        log(f"\nUnerwarteter Fehler: {type(exc).__name__}: {exc}\n")
    finally:
        log.flush()
        models.update_pihole_job(job_id, status=status, finished_at=models.now())
    audit.log("pihole", "gravity", actor=job["actor"], ziel=target["label"] if target else None, status=status)


def run_scheduled() -> None:
    master, replicas = roles()
    if master and replicas:
        job_id = start_sync(trigger="schedule")
        if job_id is None:
            audit.log("pihole", "sync_uebersprungen", grund="vorheriger Sync läuft noch")


# --- Stand je Pi-hole --------------------------------------------------------------------

def _version_info(version: dict) -> dict:
    components = []
    for key, label in (("core", "Core"), ("web", "Web"), ("ftl", "FTL")):
        part = version.get(key) or {}
        local = (part.get("local") or {}).get("version")
        remote = (part.get("remote") or {}).get("version")
        if local:
            components.append({"label": label, "local": local, "remote": remote,
                               "outdated": bool(remote and remote != local)})
    docker = version.get("docker") or {}
    docker_local = docker.get("local") if isinstance(docker, dict) else None
    docker_remote = docker.get("remote") if isinstance(docker, dict) else None
    return {
        "components": components,
        "docker": docker_local,
        "docker_remote": docker_remote,
        "docker_outdated": bool(docker_local and docker_remote and docker_local != docker_remote),
        "outdated": any(c["outdated"] for c in components) or bool(
            docker_local and docker_remote and docker_local != docker_remote),
    }


def instance_status(target: dict, master_state: Optional[dict], items: list[str]) -> dict:
    """Live-Stand eines Pi-holes. Fehler landen in `error`, nie als Ausnahme."""
    row: dict[str, Any] = {"target": target, "error": None}
    api = build_api(target)
    try:
        row["version"] = _version_info(api.version())
        gravity = (api.summary() or {}).get("gravity", {}) or {}
        last = gravity.get("last_update") or 0
        row["gravity_last"] = int(last) or None
        row["gravity_age_days"] = (time.time() - last) / 86400 if last else None
        row["gravity_domains"] = gravity.get("domains_being_blocked")
        lists = api.adlists()
        row["lists_total"] = len(lists)
        row["lists_enabled"] = sum(1 for a in lists if a.get("enabled"))
        # Status 3 = nicht erreichbar, lokale Kopie; 4 = nicht erreichbar, keine Kopie
        row["lists_failed"] = [a["address"] for a in lists if a.get("enabled") and a.get("status") in (3, 4)]
        max_age = settings.get_int("pihole_gravity_max_age_days")
        row["gravity_stale"] = row["gravity_age_days"] is None or row["gravity_age_days"] > max_age
        if master_state is not None:
            state = fetch_state(api, items, adlists=lists)
            changes = plan(master_state, state, items)
            row["changes"] = changes
            row["counts"] = count(changes)
    except AdapterError as exc:
        row["error"] = str(exc)
    except (ValueError, KeyError, TypeError) as exc:
        row["error"] = f"Unerwartete Antwort: {type(exc).__name__}: {exc}"
    finally:
        api.close()
    return row


def overview() -> dict:
    """Alle Pi-hole-Ziele mit Rolle, Stand und — für Replikas — Abweichung
    vom Master. Fragt live ab."""
    master, replicas = roles()
    items = selected_items()
    replica_ids = {r["id"] for r in replicas}
    master_state, master_error = None, None
    if master and items:
        api = build_api(master)
        try:
            master_state = fetch_state(api, items)
        except (AdapterError, ValueError, KeyError, TypeError) as exc:
            master_error = str(exc)
        finally:
            api.close()
    rows = []
    for target in pihole_targets():
        role = "master" if master and target["id"] == master["id"] else (
            "replica" if target["id"] in replica_ids else ("excluded" if target["enabled"] else "disabled"))
        if role == "disabled":
            rows.append({"target": target, "role": role, "error": None, "skipped": True})
            continue
        row = instance_status(target, master_state if role == "replica" else None, items)
        row["role"] = role
        rows.append(row)
    return {"master": master, "replicas": replicas, "rows": rows, "items": items, "master_error": master_error}


def auto_host_entry(target: dict) -> Optional[dict]:
    """Maschinen-Eintrag passend zum Hostnamen bzw. zur IP der Ziel-Adresse."""
    host = (urlparse(target["url"]).hostname or "").lower()
    if not host:
        return None
    for entry in models.list_entries(type_="host"):
        if host in (entry["name"].lower(), str(entry["target_address"]).lower()):
            return entry
    return None


def host_entry_for(target: dict) -> Optional[dict]:
    """Maschine, auf der dieses Pi-hole läuft: von Hand zugeordnet, sonst automatisch."""
    mapped = update_hosts().get(target["id"])
    if mapped:
        entry = models.get_entry(mapped)
        if entry and entry["type"] == "host":
            return entry
    return auto_host_entry(target)
