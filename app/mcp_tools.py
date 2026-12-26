"""Werkzeuge des MCP-Dienstes (Rahmen, Freigabe und Protokoll: app/mcp.py).

Jedes Werkzeug ist eine Funktion (ctx, args) → dict, angemeldet mit
`@tool(name, bereich, read|write, Titel, Beschreibung, params=…)`. Sie rufen
dieselben Funktionen auf wie die Seiten des Hubs und protokollieren
Änderungen mit `ctx.actor` („mcp:<Token>“) als Auslöser. Geheimnisse filtert
`mcp.clean` aus jeder Antwort; trotzdem gibt kein Werkzeug Zugangsdaten
bewusst heraus. Gefährliche Werkzeuge (`dangerous`) prüfen erst alles und
antworten ohne `ctx.confirmed` mit `ctx.preview(…)`.
"""
from __future__ import annotations

import ipaddress
import json
import re
from typing import Any, Optional

from app import (ansible, attention, audit, backup, backup_runs, devices, dockhand_backup, existence, file_backup,
                 ipam, models, notify, pihole_sync, pihole_update, proxmox_actions, provision, reconcile, scheduler,
                 selftest, settings, snapshots, update_status, uptimekuma, version, wol)
from app.mcp import Ctx, ToolError, tool
from app.sources import SourceError, build_source_adapter

ENTRY_REF = {"type": ["integer", "string"],
             "description": "Eintrag: ID oder Name (voll oder kurz, z.B. „nas“ für nas.home.example)"}
LIMIT = {"type": "integer", "description": "höchstens so viele (Vorgabe 50)"}


def _main():
    from app import main   # Hilfsfunktionen der Seiten (Namensbildung, Uptime Kuma, Übersicht)
    return main


def _limit(args: dict, default: int = 50, top: int = 500) -> int:
    return max(1, min(top, int(args.get("limit") or default)))


def _opts(entry: dict) -> dict:
    raw = entry.get("options")
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}") or {}
    except ValueError:
        return {}


def _json(raw: Any) -> Any:
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def find_entry(ref: Any, type_: Optional[str] = None) -> dict:
    """Eintrag per ID, vollem oder kurzem Namen."""
    entry = None
    text = str(ref if ref is not None else "").strip().lower()
    if not text:
        raise ToolError("Bitte einen Eintrag angeben (ID oder Name).")
    if isinstance(ref, int) or text.isdigit():
        entry = models.get_entry(int(text))
    else:
        entry = models.get_entry_by_name(text)
        main = _main()
        for kind in ("host", "service"):
            if not entry:
                entry = models.get_entry_by_name(main._compose_full_name(kind, text))
        if not entry:
            matches = [e for e in models.list_entries() if e["name"].split(".")[0] == text]
            if len(matches) > 1:
                raise ToolError(f"„{ref}“ ist nicht eindeutig: " + ", ".join(f"{e['name']} (ID {e['id']})" for e in matches))
            entry = matches[0] if matches else None
    if not entry:
        raise ToolError(f"Keinen Eintrag „{ref}“ gefunden — entries_list zeigt alle.")
    if type_ == "host" and entry["type"] != "host":
        raise ToolError(f"„{entry['name']}“ ist ein Dienst, keine Maschine.")
    if type_ == "service" and entry["type"] != "service":
        raise ToolError(f"„{entry['name']}“ ist eine Maschine, kein Dienst.")
    return entry


def brief(entry: dict) -> dict:
    out = {"id": entry["id"], "type": "machine" if entry["type"] == "host" else "service", "name": entry["name"],
           "address": entry.get("target_address"), "enabled": bool(entry["enabled"])}
    if entry["type"] == "service":
        out.update(port=entry.get("target_port"), scheme=entry.get("scheme"))
    if entry.get("external"):
        out["external"] = True
    if entry.get("note"):
        out["note"] = entry["note"]
    return out


def _overview() -> dict:
    return attention.provider() if attention.provider else _main()._overview_data()[0]


def _states(data: dict) -> dict[int, dict]:
    """Zustand je Eintrag aus der Übersicht: ok / warn / error / off / none, mit Gründen."""
    found: dict[int, dict] = {}

    def add(view: dict) -> None:
        if view.get("id"):
            found[view["id"]] = {"state": view.get("state"), "reasons": view.get("reasons") or [],
                                 "reachable": {"ok": True, "error": False}.get(view.get("reach"))}
    for group in data.get("groups", []):
        for machine in group.get("machines", []):
            add(machine)
            for service in machine.get("services", []):
                add(service)
    return found


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, [], {}, "")}


# =====================================================================================
# Überblick
# =====================================================================================

@tool("hub_status", "overview", "read", "Zustand des Heimnetzes",
      "Kennzahlen des Hubs: Maschinen, Dienste, erreichbar/nicht erreichbar, Updates, Backup-Stand, offene Punkte "
      "im Handlungsbedarf, letzter DNS/Proxy-Abgleich und Version.")
def hub_status(ctx: Ctx, args: dict) -> dict:
    data = _overview()
    items = attention.collect(data)
    runs = models.list_runs(limit=1)
    stats = data.get("stats", {})
    return {
        "version": version.VERSION, "zone": settings.get("managed_zone") or None,
        "machines": stats.get("machines"), "services": stats.get("services"),
        "online": stats.get("online"), "offline": stats.get("offline"), "monitored": stats.get("monitored"),
        "with_updates": stats.get("updates"), "package_updates": stats.get("update_packages"),
        "container_updates": stats.get("update_containers"),
        "backup": (stats.get("backup") or {}).get("overall"),
        "attention": {"total": len(items), "errors": sum(1 for i in items if i["state"] == "error"),
                      "by_group": {g: n for g, n in ((gid, sum(1 for i in items if i["group"] == gid))
                                                       for gid, _, _ in attention.GROUPS) if n}},
        "new_devices": devices.new_count(),
        "last_sync": {"id": runs[0]["id"], "status": runs[0]["status"], "started": runs[0]["started_at"],
                      "dry_run": bool(runs[0]["dry_run"])} if runs else None,
        "dry_run_mode": settings.get_bool("dry_run"),
    }


@tool("attention_list", "overview", "read", "Handlungsbedarf",
      "Alle offenen Punkte (Ausfälle, Fehler, Updates, Backups, Einrichtung …) mit Grund und Fakten, Fehler zuerst.",
      params={"group": {"type": "string", "description": "nur diese Gruppe",
                        "enum": [g[0] for g in attention.GROUPS]}, "limit": LIMIT})
def attention_list(ctx: Ctx, args: dict) -> dict:
    items = attention.collect(_overview())
    if args.get("group"):
        items = [i for i in items if i["group"] == args["group"]]
    groups = {gid: label for gid, label, _ in attention.GROUPS}
    out = [_drop_none({"group": groups.get(i["group"], i["group"]), "state": i["state"], "title": i["title"],
                       "what": i.get("what"), "reason": i["reason"], "facts": dict(i.get("facts") or []),
                       "fix": (i.get("action") or {}).get("label"), "page": i.get("href")})
           for i in items[:_limit(args)]]
    return {"count": len(items), "items": out}


@tool("network_map", "overview", "read", "Heimnetz nach Bereichen",
      "Die Übersicht als Baum: Bereiche (Proxmox-Knoten, Netze) → Maschinen → Dienste, je mit Adresse, Zustand und "
      "Gründen (nicht erreichbar, Update, Backup …).")
def network_map(ctx: Ctx, args: dict) -> dict:
    data = _overview()
    groups = []
    for g in data.get("groups", []):
        machines = []
        for m in g.get("machines", []):
            machines.append(_drop_none({
                "id": m.get("id"), "name": m["name"], "kind": m.get("kind_label"), "address": m.get("address"),
                "state": m.get("state"), "reasons": m.get("reasons"),
                "services": [_drop_none({"id": s.get("id"), "name": s["name"], "port": s.get("port"),
                                         "state": s.get("state"), "reasons": s.get("reasons")})
                             for s in m.get("services", [])]}))
        groups.append({"area": g.get("label"), "kind": g.get("kind"), "machines": machines})
    return {"groups": groups}


@tool("audit_log", "overview", "read", "Protokoll",
      "Letzte Ereignisse im Protokoll des Hubs (wer hat wann was geändert).",
      params={"category": {"type": "string", "enum": sorted(audit.CATEGORIES)},
              "contains": {"type": "string", "description": "nur Ereignisse, deren Details diesen Text enthalten"},
              "limit": LIMIT})
def audit_log(ctx: Ctx, args: dict) -> dict:
    limit = _limit(args)
    rows = (models.list_audit_mentioning(args["contains"], limit=limit * 3) if args.get("contains")
            else models.list_audit(category=args.get("category"), limit=limit))
    if args.get("category"):
        rows = [r for r in rows if r["category"] == args["category"]]
    return {"events": [{"at": r["ts"], "category": r["category"], "event": r["event"], "actor": r["actor"],
                        "detail": _json(r["detail"])} for r in rows[:limit]]}


@tool("selftest_run", "overview", "read", "Selbsttest",
      "Prüft Erreichbarkeit und Zugang aller Verbindungen (Ziele, Quellen, Integrationen) — nur lesend.")
def selftest_run(ctx: Ctx, args: dict) -> dict:
    result = selftest.run()
    return {"at": result.get("at"), "sections": [
        {"title": s["title"], "rows": [_drop_none({k: r.get(k) for k in ("label", "state", "text", "detail")})
                                       for r in s["rows"]], "hint": s.get("hint") or None}
        for s in result.get("sections", [])]}


# =====================================================================================
# Einträge
# =====================================================================================

@tool("entries_list", "entries", "read", "Einträge auflisten",
      "Maschinen und Dienste mit Adresse, Port und Zustand (ok/warn/error/off). Filter nach Art, Text und Zustand.",
      params={"type": {"type": "string", "enum": ["machine", "service"]},
              "query": {"type": "string", "description": "Teil von Name, Adresse oder Notiz"},
              "state": {"type": "string", "enum": ["ok", "warn", "error", "off", "none"]},
              "limit": {"type": "integer", "description": "höchstens so viele (Vorgabe 200)"}})
def entries_list(ctx: Ctx, args: dict) -> dict:
    states = _states(_overview())
    kind = {"machine": "host", "service": "service"}.get(args.get("type") or "")
    query = (args.get("query") or "").lower()
    out = []
    for e in models.list_entries(type_=kind):
        if query and query not in " ".join(str(e.get(k) or "") for k in ("name", "target_address", "note")).lower():
            continue
        st = states.get(e["id"], {"state": "none" if e["enabled"] else "off", "reasons": []})
        if args.get("state") and st["state"] != args["state"]:
            continue
        out.append({**brief(e), "state": st["state"], **({"reasons": st["reasons"]} if st["reasons"] else {})})
    limit = _limit(args, 200, 1000)
    return {"count": len(out), "entries": out[:limit]}


@tool("entry_get", "entries", "read", "Eintrag im Detail",
      "Alles zu einem Eintrag: Felder, Verknüpfungen (Proxmox, Docker, Uptime Kuma, GitHub), Zustand, Updates, "
      "Backup und Ziele, auf denen er steht.", params={"entry": ENTRY_REF}, required=["entry"])
def entry_get(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"])
    main = _main()
    st = _states(_overview()).get(entry["id"], {})
    opts = _opts(entry)
    links = _drop_none({
        "proxmox": {"source_id": opts.get("proxmox_source_id") or opts.get("source_id"), "node": opts.get("proxmox_node"),
                    "vmid": opts.get("source_ref")} if (opts.get("proxmox_node") or opts.get("source_ref")) else None,
        "docker_environment": {"connection_id": opts.get("docker_connection_id"),
                               "environment_id": opts.get("docker_environment_id")} if opts.get("docker_environment_id") else None,
        "container": {"connection_id": opts.get("dockhand_connection_id"), "name": opts.get("dockhand_container_name")}
        if opts.get("dockhand_container_name") else None,
        "uptime_kuma": {"connection_id": opts.get("kuma_connection_id"), "monitor_id": opts.get("kuma_monitor_id")}
        if opts.get("kuma_monitor_id") else None,
        "github": opts.get("github_repo"), "wol_mac": opts.get("wol_mac"),
    })
    proxy = {k: opts.get(k) for k in ("websockets", "block_exploits", "http2", "hsts", "force_ssl", "certificate_domain")
             if k in opts} if entry["type"] == "service" else None
    updates = main._entry_updates(entry)
    excluded = {x["target_id"] for x in models.list_exclusions_for_entry(entry["id"])}
    relevant = main._relevant_targets_for_type(entry["type"], models.list_targets()) if not entry.get("external") else []
    return _drop_none({
        **brief(entry), "explicit_dns": bool(entry.get("explicit_dns")), "state": st.get("state"),
        "reasons": st.get("reasons"), "reachable": st.get("reachable"), "links": links, "proxy": proxy,
        "updates": _drop_none({"count": updates.get("count"),
                               "packages": updates.get("packages") and {k: updates["packages"].get(k) for k in
                                                                        ("count", "security", "reboot", "checked")},
                               "containers": updates.get("containers") and [
                                   {"name": c.get("name"), "image": c.get("image")}
                                   for c in updates["containers"].get("containers", [])],
                               "container": updates.get("container") and {
                                   k: updates["container"].get(k) for k in ("name", "image", "has_update")},
                               "github": updates.get("github") and {
                                   k: updates["github"].get(k) for k in ("repo", "latest", "installed", "has_update")}}),
        "backup": (backup.for_entry(entry) or {}).get("state") if entry["type"] == "host" else None,
        "targets": [{"id": t["id"], "kind": t["kind"], "label": t["label"], "included": t["id"] not in excluded}
                    for t in relevant],
        "created": entry.get("created_at"), "updated": entry.get("updated_at"),
    })


def _validate_entry_fields(kind: str, name: str, address: str, port: Optional[int], scheme: Optional[str],
                           entry_id: Optional[int] = None) -> None:
    main = _main()
    error = main._validate_name(name, entry_id=entry_id)
    if error:
        raise ToolError(error)
    if kind == "host" and not address:
        raise ToolError("Bitte eine IP-Adresse angeben.")
    if address:
        try:
            ipaddress.ip_address(address)
        except ValueError:
            if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", address):
                raise ToolError("Adresse: eine IP oder ein Hostname.")
    if kind == "service":
        if port is not None and not 1 <= port <= 65535:
            raise ToolError("Port: 1 bis 65535.")
        if scheme and scheme not in ("http", "https"):
            raise ToolError("Schema: http oder https.")


@tool("entry_create", "entries", "write", "Eintrag anlegen",
      "Neue Maschine (Name + IP) oder neuen Dienst (Name, Adresse, Port, http/https) anlegen. Der Name ist kurz "
      "(ohne Zone); Präfix und Zone setzt der Hub wie im Formular. Der Dienst landet auf allen Pi-holes "
      "(DNS) und — als Dienst — im Nginx Proxy Manager, beim nächsten Abgleich. Eine vorgemerkte Adresse wird "
      "eingelöst.",
      params={"type": {"type": "string", "enum": ["machine", "service"]},
              "name": {"type": "string", "description": "kurzer Name, z.B. „grafana“"},
              "address": {"type": "string", "description": "IP-Adresse (bei Diensten auch Hostname der Maschine)"},
              "port": {"type": "integer"}, "scheme": {"type": "string", "enum": ["http", "https"]},
              "note": {"type": "string"}, "enabled": {"type": "boolean", "description": "Vorgabe true"},
              "explicit_dns": {"type": "boolean", "description": "Dienst bekommt einen eigenen DNS-Eintrag"},
              "websockets": {"type": "boolean"}, "force_ssl": {"type": "boolean"},
              "certificate_domain": {"type": "string", "description": "Zertifikat (Domain) im NPM"},
              "sync": {"type": "boolean", "description": "gleich danach nur diesen Eintrag in Pi-hole und NPM schreiben"}},
      required=["type", "name", "address"], dangerous=lambda a: bool(a.get("sync")))
def entry_create(ctx: Ctx, args: dict) -> dict:
    main = _main()
    kind = "host" if args["type"] == "machine" else "service"
    name = main._compose_full_name(kind, args["name"])
    address = args["address"].strip().lower()
    port = args.get("port") if kind == "service" else None
    if kind == "service" and port is None:
        port = settings.get_int("default_port")
    scheme = (args.get("scheme") or settings.get("default_scheme")) if kind == "service" else None
    _validate_entry_fields(kind, name, address, port, scheme)
    if not ctx.confirmed:
        return ctx.preview(f"{name} anlegen und sofort in Pi-hole und NPM schreiben",
                           entry={"type": args["type"], "name": name, "address": address, "port": port, "scheme": scheme})
    options = None
    if kind == "service":
        options = {"websockets": bool(args.get("websockets")), "block_exploits": True, "http2": True, "hsts": False,
                   "force_ssl": bool(args.get("force_ssl")), "advanced_config": "",
                   "certificate_domain": (args.get("certificate_domain") or "").strip() or None}
    entry_id = models.create_entry(type=kind, name=name, enabled=0 if args.get("enabled") is False else 1,
                                   explicit_dns=1 if args.get("explicit_dns") else 0, target_address=address,
                                   target_port=port, scheme=scheme, options=options,
                                   note=(args.get("note") or "").strip() or None, external=0)
    update_status.sync_links()
    if kind == "host" and devices.settle():
        attention.reset()
    audit.log("entries", "eintrag_angelegt", actor=ctx.actor, name=name, type=kind)
    redeemed = ipam.redeem(address)
    for plan in redeemed:
        audit.log("ipam", "vormerkung_eingeloest", actor=ctx.actor, label=plan["label"], address=plan["address"],
                  eintrag=name)
    entry = models.get_entry(entry_id)
    findings = existence.check_entry(entry)["findings"]
    message, sync_error = f"{name} angelegt — DNS und Proxy folgen mit dem nächsten Abgleich (sync_run).", None
    if args.get("sync") and findings:
        sync_error = "Nicht abgeglichen: den Namen gibt es schon auf einem Ziel — erst im Hub entscheiden (entry_check)."
    elif args.get("sync"):
        message, sync_error = main.sync_entry_now(entry_id, ctx.actor)
        message = message or f"{name} angelegt."
    return _drop_none({"message": message, "sync_error": sync_error,
                       "entry": brief(entry), "redeemed_planned_ip": [p["label"] for p in redeemed],
                       "warning": "Den Namen gibt es schon auf einem Ziel: " + "; ".join(
                           str(f.get("text") or f) for f in findings) if findings else None})


@tool("entry_update", "entries", "write", "Eintrag ändern",
      "Felder eines Eintrags ändern: Name (kurz), Adresse, Port, Schema, Notiz, aktiv, eigener DNS-Eintrag. "
      "Nur angegebene Felder ändern sich; DNS und Proxy folgen mit dem nächsten Abgleich.",
      params={"entry": ENTRY_REF, "name": {"type": "string", "description": "neuer kurzer Name"},
              "address": {"type": "string"}, "port": {"type": "integer"},
              "scheme": {"type": "string", "enum": ["http", "https"]}, "note": {"type": "string"},
              "enabled": {"type": "boolean"}, "explicit_dns": {"type": "boolean"}, "sync": {"type": "boolean", "description": "gleich danach nur diesen Eintrag in Pi-hole und NPM schreiben"}},
      required=["entry"],
      dangerous=lambda a: a.get("enabled") is False or "name" in a or "address" in a or bool(a.get("sync")))
def entry_update(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"])
    if entry.get("external"):
        raise ToolError("Externe Einträge bitte im Hub bearbeiten.")
    main = _main()
    fields: dict[str, Any] = {}
    if args.get("name"):
        fields["name"] = main._compose_full_name(entry["type"], args["name"])
    if "address" in args:
        fields["target_address"] = args["address"].strip().lower()
    if "port" in args and entry["type"] == "service":
        fields["target_port"] = args["port"]
    if "scheme" in args and entry["type"] == "service":
        fields["scheme"] = args["scheme"]
    if "note" in args:
        fields["note"] = args["note"].strip() or None
    if "enabled" in args:
        fields["enabled"] = 1 if args["enabled"] else 0
    if "explicit_dns" in args:
        fields["explicit_dns"] = 1 if args["explicit_dns"] else 0
    if not fields and not args.get("sync"):
        raise ToolError("Nichts zu ändern — mindestens ein Feld angeben.")
    merged = {**entry, **fields}
    _validate_entry_fields(entry["type"], merged["name"], merged.get("target_address") or "", merged.get("target_port"),
                           merged.get("scheme"), entry_id=entry["id"])
    changes = {k: {"old": entry.get(k), "new": v} for k, v in fields.items() if entry.get(k) != v}
    if not changes and not args.get("sync"):
        return {"message": "Keine Änderung — die Werte stehen schon so.", "entry": brief(entry)}
    if not ctx.confirmed:
        return ctx.preview(f"{entry['name']} ändern" + (" und sofort in Pi-hole und NPM schreiben" if args.get("sync") else ""),
                           changes=changes or None)
    if not changes:   # nur abgleichen
        message, error = main.sync_entry_now(entry["id"], ctx.actor)
        return _drop_none({"message": message, "sync_error": error, "entry": brief(entry)})
    models.update_entry(entry["id"], **fields)
    update_status.sync_links()
    audit.log("entries", "eintrag_geaendert", actor=ctx.actor, name=merged["name"],
              alt={k: c["old"] for k, c in changes.items()}, neu={k: c["new"] for k, c in changes.items()})
    if "target_address" in fields:
        for plan in ipam.redeem(fields["target_address"]):
            audit.log("ipam", "vormerkung_eingeloest", actor=ctx.actor, label=plan["label"], address=plan["address"],
                      eintrag=merged["name"])
    message, sync_error = f"{merged['name']} geändert — DNS und Proxy folgen mit dem nächsten Abgleich.", None
    if args.get("sync"):
        message, sync_error = main.sync_entry_now(entry["id"], ctx.actor)
        message = message or f"{merged['name']} geändert."
    return _drop_none({"message": message, "sync_error": sync_error, "changes": changes,
                       "entry": brief(models.get_entry(entry["id"]))})


@tool("entry_delete", "entries", "write", "Eintrag löschen",
      "Eintrag löschen und seine DNS-Einträge und Proxy Hosts von allen Zielen entfernen.",
      params={"entry": ENTRY_REF}, required=["entry"], dangerous=True)
def entry_delete(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"])
    services = [e["name"] for e in models.list_entries(type_="service") if e.get("target_address") in
                (entry.get("target_address"), entry["name"])] if entry["type"] == "host" else []
    if not ctx.confirmed:
        return ctx.preview(f"{entry['name']} löschen und von allen Zielen (DNS, Proxy) entfernen",
                           entry=brief(entry), services_on_this_machine_stay=services or None)
    reconcile.remove_entry_everywhere(entry["id"])
    models.delete_entry(entry["id"])
    audit.log("entries", "eintrag_geloescht", actor=ctx.actor, name=entry["name"])
    return {"message": f"{entry['name']} gelöscht und von den Zielen entfernt."}


@tool("entry_check", "entries", "read", "Eintrag auf Zielen prüfen",
      "Steht der Name des Eintrags schon (anders) auf einem Ziel — DNS-Eintrag oder Proxy Host?",
      params={"entry": ENTRY_REF}, required=["entry"])
def entry_check(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"])
    return {"entry": brief(entry), **existence.check_entry(entry)}


# =====================================================================================
# DNS & Proxy
# =====================================================================================

@tool("targets_list", "sync", "read", "Ziele",
      "Ziele des Abgleichs: Pi-holes (DNS) und Nginx Proxy Manager, mit Adresse und ob aktiv (ohne Zugangsdaten).")
def targets_list(ctx: Ctx, args: dict) -> dict:
    master = pihole_sync.master_id()
    return {"targets": [_drop_none({"id": t["id"], "kind": t["kind"], "label": t["label"], "url": t["url"],
                                    "enabled": bool(t["enabled"]),
                                    "pihole_master": True if t["id"] == master else None})
                        for t in models.list_targets()]}


@tool("sync_runs", "sync", "read", "Abgleichläufe",
      "Letzte DNS/Proxy-Abgleiche mit Status, Probelauf ja/nein und Zählern.", params={"limit": LIMIT})
def sync_runs(ctx: Ctx, args: dict) -> dict:
    return {"runs": [{"id": r["id"], "status": r["status"], "trigger": r["trigger"], "dry_run": bool(r["dry_run"]),
                      "started": r["started_at"], "finished": r["finished_at"], "summary": _json(r["summary"])}
                     for r in models.list_runs(limit=_limit(args, 10, 100))]}


@tool("sync_run_get", "sync", "read", "Abgleichlauf im Detail",
      "Ein Abgleichlauf mit allen Aktionen (angelegt, geändert, gelöscht, Fehler) je Ziel und Eintrag.",
      params={"run_id": {"type": "integer"}, "only_changes": {"type": "boolean", "description": "nur Änderungen und Fehler"}},
      required=["run_id"])
def sync_run_get(ctx: Ctx, args: dict) -> dict:
    run = models.get_run(args["run_id"])
    if not run:
        raise ToolError("Diesen Lauf gibt es nicht.")
    targets = {t["id"]: t["label"] for t in models.list_targets()}
    entries = {e["id"]: e["name"] for e in models.list_entries()}
    actions = []
    for a in models.list_actions(run["id"]):
        if args.get("only_changes") and a["action"] in ("noop", "unchanged") and a["status"] == "ok":
            continue
        actions.append(_drop_none({"target": targets.get(a["target_id"], a["target_id"]),
                                   "entry": entries.get(a["entry_id"], a["entry_id"]), "action": a["action"],
                                   "status": a["status"], "detail": _json(a["detail"])}))
    return {"id": run["id"], "status": run["status"], "trigger": run["trigger"], "dry_run": bool(run["dry_run"]),
            "started": run["started_at"], "finished": run["finished_at"], "summary": _json(run["summary"]),
            "actions": actions[:400]}


@tool("sync_run", "sync", "write", "Jetzt abgleichen",
      "Alle Einträge jetzt in die Ziele schreiben (Pi-hole-DNS, Proxy Hosts). Mit dry_run=true nur durchspielen. "
      "Ohne Angabe gilt die Einstellung des Hubs.",
      params={"dry_run": {"type": "boolean"}}, dangerous=lambda a: a.get("dry_run") is not True)
def sync_run(ctx: Ctx, args: dict) -> dict:
    dry = args.get("dry_run")
    effective = settings.get_bool("dry_run") if dry is None else dry
    if not ctx.confirmed:
        targets = [t["label"] for t in models.list_targets(enabled_only=True)]
        return ctx.preview("Abgleich aller Einträge" + (" als Probelauf" if effective else " — schreibt in die Ziele"),
                           targets=targets, entries=len(models.list_entries()), dry_run=effective)
    result = reconcile.run(trigger=ctx.actor, dry_run=dry)
    if result.get("status") == "skipped":
        raise ToolError("Es läuft bereits ein Abgleich.")
    return {"message": f"Abgleich {result.get('status')}" + (" (Probelauf)" if effective else ""),
            "run_id": result.get("run_id"), "counters": result.get("counters"), "reason": result.get("reason")}


# =====================================================================================
# IP-Adressen
# =====================================================================================

def _slot(a: dict) -> dict:
    return _drop_none({"ip": a.get("ip"), "status": a.get("status"), "label": a.get("label"),
                       "machines": [h["name"] for h in a.get("hosts") or []],
                       "services": [s["name"] for s in a.get("services") or []],
                       "devices": [c.get("name") or c.get("mac") for c in a.get("clients") or []],
                       "planned": [p["label"] for p in a.get("planned") or []], "conflict": a.get("conflict") or None})


@tool("ipam_overview", "ipam", "read", "IP-Übersicht",
      "Alle IP-Kategorien (Netze) mit Größe, belegt, reserviert, vorgemerkt, frei; dazu Adressen ohne Kategorie "
      "und alle Vormerkungen mit Zustand.")
def ipam_overview(ctx: Ctx, args: dict) -> dict:
    data = ipam.overview()
    return {
        "totals": data["totals"],
        "categories": [_drop_none({"id": s["category"]["id"], "name": s["category"]["name"],
                                   "network": s["category"]["network"], "range": f"{s['start']} – {s['end']}",
                                   "gateway": s.get("gateway"), "vlan": s["category"].get("vlan"), "size": s["size"],
                                   "used": s["used"], "reserved": s["reserved"], "planned": s["planned"],
                                   "free": s["free"], "percent": s["percent"], "next_free": s["next_free"],
                                   "conflicts": s["conflicts"] or None})
                       for s in data["summaries"]],
        "without_category": [_slot(a) for a in data["orphans"][:100]],
        "planned": [_planned(p) for p in data["planned"]],
        "warnings": data["warnings"] or None,
    }


def _planned(p: dict) -> dict:
    return _drop_none({"id": p["id"], "address": p["address"] + (f" – {p['address_end']}" if p.get("address_end") else ""),
                       "label": p["label"], "type": p.get("planned_type"), "state": p["state"], "due": p.get("due"),
                       "note": p.get("note"), "category": (p.get("category") or {}).get("name")})


@tool("ipam_category", "ipam", "read", "IP-Kategorie im Detail",
      "Alle Adressen einer Kategorie mit Belegung (Maschinen, Dienste, Geräte, Reservierungen, Vormerkungen).",
      params={"category": {"type": ["integer", "string"], "description": "ID oder Name der Kategorie"},
              "status": {"type": "string", "enum": ["used", "reserved", "planned", "seen", "free"],
                         "description": "nur Adressen mit diesem Zustand"}},
      required=["category"])
def ipam_category(ctx: Ctx, args: dict) -> dict:
    cat = _category(args["category"])
    d = ipam.detail(cat["id"])
    rows = [a for a in d["addresses"] if not args.get("status") or a["status"] == args["status"]]
    return {"category": {"id": cat["id"], "name": cat["name"], "network": cat["network"]},
            "free": d["free"], "used": d["used"], "free_blocks": d["free_blocks"][:20],
            "addresses": [_slot(a) for a in rows if a.get("status") != "free" or args.get("status") == "free"][:512]}


def _category(ref: Any) -> dict:
    cats = models.list_ip_categories()
    text = str(ref).strip().lower()
    found = [c for c in cats if str(c["id"]) == text or c["name"].lower() == text]
    if not found:
        raise ToolError(f"Keine Kategorie „{ref}“. Vorhanden: " + ", ".join(c["name"] for c in cats))
    return found[0]


@tool("ipam_lookup", "ipam", "read", "Adresse nachschlagen",
      "Wer benutzt diese IP? Eintrag, Gerät im Netz, Reservierung oder Vormerkung — und in welcher Kategorie.",
      params={"ip": {"type": "string"}}, required=["ip"])
def ipam_lookup(ctx: Ctx, args: dict) -> dict:
    ip = ipam.parse_ip(args["ip"])
    if ip is None:
        raise ToolError("Keine gültige IP-Adresse.")
    usage, _ = ipam.collect_usage()
    slot = usage.get((ip.version, int(ip)))
    cat = ipam.category_of(ip, models.list_ip_categories())
    return {"ip": str(ip), "category": cat["name"] if cat else None,
            **(_slot(slot) if slot else {"status": "free"})}


@tool("ipam_free", "ipam", "read", "Freie Adressen",
      "Die nächsten freien Adressen einer Kategorie (ohne Belegung, Reservierung, Vormerkung).",
      params={"category": {"type": ["integer", "string"]}, "count": {"type": "integer", "description": "Vorgabe 5"}},
      required=["category"])
def ipam_free(ctx: Ctx, args: dict) -> dict:
    cat = _category(args["category"])
    return {"category": cat["name"], "free": ipam.free_addresses(cat["id"], max(1, min(64, args.get("count") or 5)))}


@tool("ipam_plan", "ipam", "write", "Adresse vormerken",
      "Adresse für etwas Neues vormerken (violett markiert, wird beim Anlegen des Eintrags eingelöst): eine "
      "bestimmte (`address`) oder die nächste(n) freie(n) einer Kategorie (`category`, `count`).",
      params={"label": {"type": "string", "description": "wofür, z.B. „neuer NAS“"},
              "address": {"type": "string"}, "category": {"type": ["integer", "string"]},
              "count": {"type": "integer", "description": "bei category: so viele (höchstens 32)"},
              "type": {"type": "string", "enum": list(ipam.PLANNED_TYPES)},
              "due": {"type": "string", "description": "geplant bis, JJJJ-MM-TT"}, "note": {"type": "string"}},
      required=["label"])
def ipam_plan(ctx: Ctx, args: dict) -> dict:
    if not args.get("address") and args.get("category") is None:
        raise ToolError("Bitte `address` oder `category` angeben.")
    values = {"label": args["label"], "address": args.get("address") or "", "kind": "planned",
              "planned_type": args.get("type") or "host", "due": args.get("due") or "", "note": args.get("note") or ""}
    category_id = _category(args["category"])["id"] if args.get("category") is not None and not args.get("address") else None
    created, error = ipam.create_reservations(values, category_id=category_id, count=args.get("count") or 1,
                                              actor=ctx.actor)
    if error:
        raise ToolError(error)
    return {"message": "Vorgemerkt: " + ", ".join(c["address"] for c in created),
            "planned": [{"address": c["address"], "label": c["label"]} for c in created]}


@tool("ipam_reserve", "ipam", "write", "Adresse fest reservieren",
      "Adresse oder Bereich fest reservieren (z.B. DHCP-Pool, Drucker), optional mit MAC.",
      params={"label": {"type": "string"}, "address": {"type": "string"},
              "address_end": {"type": "string", "description": "Ende eines Bereichs"},
              "mac": {"type": "string"}, "note": {"type": "string"}},
      required=["label", "address"])
def ipam_reserve(ctx: Ctx, args: dict) -> dict:
    values = {"label": args["label"], "address": args["address"], "address_end": args.get("address_end") or "",
              "mac": args.get("mac") or "", "note": args.get("note") or "", "kind": "fixed"}
    created, error = ipam.create_reservations(values, actor=ctx.actor)
    if error:
        raise ToolError(error)
    return {"message": f"Reserviert: {created[0]['address']}" + (f" – {created[0]['address_end']}" if created[0].get("address_end") else "")}


@tool("ipam_release", "ipam", "write", "Reservierung/Vormerkung aufheben",
      "Eine feste Reservierung oder Vormerkung löschen (ID aus ipam_overview bzw. ipam_reservations).",
      params={"reservation_id": {"type": "integer"}}, required=["reservation_id"], dangerous=True)
def ipam_release(ctx: Ctx, args: dict) -> dict:
    r = models.get_ip_reservation(args["reservation_id"])
    if not r:
        raise ToolError("Diese Reservierung gibt es nicht.")
    planned = r.get("kind") == "planned"
    what = "Vormerkung" if planned else "Reservierung"
    if not ctx.confirmed:
        return ctx.preview(f"{what} „{r['label']}“ ({r['address']}) aufheben")
    models.delete_ip_reservation(r["id"])
    audit.log("ipam", "vormerkung_aufgehoben" if planned else "reservierung_geloescht", actor=ctx.actor,
              label=r["label"], address=r["address"])
    return {"message": f"{what} „{r['label']}“ aufgehoben."}


@tool("ipam_reservations", "ipam", "read", "Feste Reservierungen",
      "Alle festen Reservierungen (Vormerkungen stehen in ipam_overview).")
def ipam_reservations(ctx: Ctx, args: dict) -> dict:
    return {"reservations": [_drop_none({"id": r["id"], "address": r["address"], "address_end": r.get("address_end"),
                                         "label": r["label"], "mac": r.get("mac"), "note": r.get("note")})
                             for r in models.list_ip_reservations() if r.get("kind") != "planned"]}


# =====================================================================================
# Proxmox
# =====================================================================================

@tool("proxmox_guests", "proxmox", "read", "Proxmox-Gäste",
      "Alle VMs und LXC-Container aller Proxmox-Quellen mit Knoten, Zustand, CPU/RAM und zugehörigem Eintrag.",
      params={"status": {"type": "string", "enum": ["running", "stopped"]}})
def proxmox_guests(ctx: Ctx, args: dict) -> dict:
    by_ref: dict[tuple, dict] = {}
    for e in models.list_entries(type_="host"):
        o = _opts(e)
        if o.get("source_id") and o.get("source_ref"):
            by_ref[(int(o["source_id"]), str(o["source_ref"]))] = e
    out, errors = [], []
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        adapter = build_source_adapter(source)
        try:
            for g in adapter.cluster_guests():
                if args.get("status") and g.get("status") != args["status"]:
                    continue
                entry = by_ref.get((source["id"], str(g.get("vmid"))))
                out.append(_drop_none({"source": source["label"], "node": g.get("node"), "vmid": g.get("vmid"),
                                       "type": g.get("type"), "name": g.get("name"), "status": g.get("status"),
                                       "cpus": g.get("maxcpu"), "memory_mb": int(g["maxmem"] / 1048576) if g.get("maxmem") else None,
                                       "uptime_s": g.get("uptime") or None, "tags": g.get("tags"),
                                       "entry": entry["name"] if entry else None}))
        except SourceError as exc:
            errors.append(f"{source['label']}: {exc}")
        finally:
            adapter.close()
    return _drop_none({"guests": sorted(out, key=lambda g: (g["source"], g.get("vmid") or 0)), "errors": errors})


@tool("proxmox_guest", "proxmox", "read", "Gast einer Maschine",
      "Proxmox-Gast einer Maschine: Zustand, Laufzeit, Snapshots und welche Aktionen das Token darf.",
      params={"entry": ENTRY_REF}, required=["entry"])
def proxmox_guest(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"], "host")
    view = proxmox_actions.view(entry)
    return _drop_none({"entry": entry["name"], "guest": view["guest"], "snapshots": view["snapshots"],
                       "actions": [a["id"] for a in view["actions"] if a["allowed"] and a["fits"]],
                       "missing_rights": view["missing"], "errors": view["errors"]})


@tool("proxmox_power", "proxmox", "write", "Gast starten/stoppen",
      "Proxmox-Gast einer Maschine starten, herunterfahren, neu starten oder hart stoppen.",
      params={"entry": ENTRY_REF, "action": {"type": "string", "enum": list(proxmox_actions.ACTIONS)}},
      required=["entry", "action"], dangerous=lambda a: a.get("action") != "start")
def proxmox_power(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"], "host")
    if entry.get("external"):
        raise ToolError("Externe Maschinen steuert der Hub nicht.")
    action = args["action"]
    if not ctx.confirmed:
        services = [e["name"] for e in models.list_entries(type_="service")
                    if e.get("target_address") in (entry.get("target_address"), entry["name"])]
        return ctx.preview(f"{entry['name']}: {proxmox_actions.ACTIONS[action][0]}",
                           affected_services=services or None)
    try:
        result = proxmox_actions.run(entry, action)
    except proxmox_actions.ActionError as exc:
        audit.log("sources", "gast_aktion_fehlgeschlagen", actor=ctx.actor, maschine=entry["name"], aktion=action,
                  fehler=str(exc))
        raise ToolError(str(exc)) from exc
    audit.log("sources", "gast_" + action, actor=ctx.actor, maschine=entry["name"], gast=result["label"],
              fertig=bool(result["done"]))
    notify.changed()
    return {"message": result["text"], "done": bool(result["done"]), "vmid": result["vmid"], "node": result["node"]}


@tool("proxmox_snapshot", "proxmox", "write", "Snapshot anlegen",
      "Snapshot des Proxmox-Gasts einer Maschine anlegen (Name leer = aus Datum und Uhrzeit).",
      params={"entry": ENTRY_REF, "name": {"type": "string"}, "description": {"type": "string"}},
      required=["entry"])
def proxmox_snapshot(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"], "host")
    try:
        result = proxmox_actions.snapshot(entry, (args.get("name") or "").strip() or None,
                                          (args.get("description") or "").strip() or "Angelegt über MCP")
    except proxmox_actions.ActionError as exc:
        raise ToolError(str(exc)) from exc
    audit.log("sources", "snapshot_angelegt", actor=ctx.actor, maschine=entry["name"], gast=result["label"],
              snapshot=result["name"])
    return {"message": result["text"], "snapshot": result["name"], "done": bool(result["done"])}


@tool("snapshots_overview", "proxmox", "read", "Snapshot-Stand",
      "Snapshots je Gast (Anzahl, neuester, regelmäßig?) und die Snapshot-Zeitpläne des Hubs.")
def snapshots_overview(ctx: Ctx, args: dict) -> dict:
    data = snapshots.overview()
    return {"overall": data["overall"], "kpi": data["kpi"], "errors": data["errors"] or None,
            "guests": [_drop_none({"label": g.get("label"), "vmid": g.get("vmid"), "state": g.get("state"),
                                   "count": g.get("count"), "newest": g.get("last"), "reason": g.get("reason")})
                       for g in data["guests"]],
            "schedules": [_drop_none({"id": s.get("id"), "name": s.get("name"), "enabled": s.get("enabled"),
                                      "state": s.get("state"), "keep": s.get("keep"), "cron": s.get("cron")})
                          for s in data["schedules"]]}


@tool("snapshot_schedule_run", "proxmox", "write", "Snapshot-Zeitplan ausführen",
      "Einen Snapshot-Zeitplan jetzt ausführen (legt Snapshots an, löscht eigene überzählige).",
      params={"schedule_id": {"type": "integer"}}, required=["schedule_id"], dangerous=True)
def snapshot_schedule_run(ctx: Ctx, args: dict) -> dict:
    schedule = models.get_snapshot_schedule(args["schedule_id"])
    if not schedule:
        raise ToolError("Diesen Zeitplan gibt es nicht.")
    if not ctx.confirmed:
        return ctx.preview(f"Zeitplan „{schedule['name']}“ jetzt ausführen — Snapshots anlegen und eigene überzählige löschen")
    scheduler.run_snapshot_schedule_now(schedule["id"], actor=ctx.actor)
    return {"message": f"Zeitplan „{schedule['name']}“ läuft im Hintergrund."}


# =====================================================================================
# Container-Assistent
# =====================================================================================

@tool("lxc_choices", "lxc", "read", "Auswahl für neue Container",
      "Was der Container-Assistent anbietet: Proxmox-Knoten, Profile, vorgemerkte und freie IP-Adressen (mit Präfix, "
      "Gateway, VLAN), root-Zugangsdaten, Dockhand- und Uptime-Kuma-Verbindungen.")
def lxc_choices(ctx: Ctx, args: dict) -> dict:
    return {
        "targets": [{"source_id": t["source"]["id"], "source": t["source"]["label"], "nodes": t["nodes"],
                     **({"error": t["error"]} if t["error"] else {})} for t in provision.targets()],
        "profiles": [{k: p[k] for k in ("id", "name", "cores", "memory", "swap", "disk", "note")}
                     for p in models.list_lxc_profiles()],
        "ip_choices": provision.ip_choices(),
        "root_credentials": [{"id": c["id"], "label": c["label"], "kind": c["kind"]}
                             for c in models.list_ansible_credentials() if c["username"] == "root"],
        "node_credentials": [{"id": c["id"], "label": c["label"], "user": c["username"]}
                             for c in models.list_ansible_credentials()],
        "dockhand_connections": [{"id": c["id"], "label": c["label"]}
                                 for c in models.list_dockhand_connections(enabled_only=True)],
        "kuma_connections": [{"id": c["id"], "label": c["label"]}
                             for c in models.list_uptimekuma_connections(enabled_only=True)],
    }


@tool("lxc_node_options", "lxc", "read", "Knoten für neuen Container",
      "Storages, vorhandene Templates, Bridges, nächste VM-ID und fehlende Rechte eines Proxmox-Knotens.",
      params={"source_id": {"type": "integer"}, "node": {"type": "string"}}, required=["source_id", "node"])
def lxc_node_options(ctx: Ctx, args: dict) -> dict:
    try:
        data = provision.node_options(args["source_id"], args["node"])
    except provision.ProvisionError as exc:
        raise ToolError(str(exc)) from exc
    return {**data, "commands": [c["command"] for c in data["commands"]] or None}


@tool("lxc_create", "lxc", "write", "LXC-Container anlegen",
      "Neuen LXC-Container auf Proxmox anlegen und einrichten (wie der Container-Assistent). Auswahl vorher mit "
      "lxc_choices und lxc_node_options. Ressourcen aus `profile` (ID/Name) oder einzeln. Danach optional: Eintrag "
      "im Hub (Vorgabe an), SSH+Python, Docker+Dockhand, Uptime-Kuma-Monitor. Läuft als Auftrag — Stand mit lxc_job.",
      params={"source_id": {"type": "integer"}, "node": {"type": "string"},
              "hostname": {"type": "string", "description": "Kleinbuchstaben, Ziffern, „-“"},
              "template": {"type": "string", "description": "volid, z.B. local:vztmpl/debian-12-…tar.zst"},
              "storage": {"type": "string", "description": "Storage für die Festplatte"},
              "profile": {"type": ["integer", "string"]}, "cores": {"type": "integer"}, "memory": {"type": "integer",
              "description": "MB"}, "swap": {"type": "integer"}, "disk": {"type": "integer", "description": "GB"},
              "ip": {"type": "string", "description": "IPv4 oder „dhcp“"},
              "planned_id": {"type": "integer", "description": "ID der Vormerkung, wenn die IP vorgemerkt ist"},
              "prefix": {"type": "integer"}, "gateway": {"type": "string"}, "vlan": {"type": "integer"},
              "bridge": {"type": "string", "description": "Vorgabe vmbr0"}, "vmid": {"type": "integer"},
              "credential_id": {"type": "integer", "description": "root-Zugangsdaten (Ansible)"},
              "node_credential_id": {"type": "integer", "description": "nur bei Passwort + ssh: Zugang zum Knoten"},
              "onboot": {"type": "boolean"}, "entry": {"type": "boolean"}, "ssh": {"type": "boolean"},
              "docker": {"type": "boolean"}, "dockhand_connection_id": {"type": "integer"},
              "kuma": {"type": "boolean"}, "kuma_connection_id": {"type": "integer"}},
      required=["source_id", "node", "hostname", "template", "storage", "ip", "credential_id"], dangerous=True)
def lxc_create(ctx: Ctx, args: dict) -> dict:
    form: dict[str, str] = {}
    profile = None
    if args.get("profile") is not None:
        text = str(args["profile"]).strip().lower()
        profile = next((p for p in models.list_lxc_profiles() if str(p["id"]) == text or p["name"].lower() == text), None)
        if not profile:
            raise ToolError(f"Kein Profil „{args['profile']}“.")
    for key in ("cores", "memory", "swap", "disk"):
        value = args.get(key, profile[key] if profile else None)
        if value is None:
            raise ToolError(f"„{key}“ fehlt — oder ein Profil angeben.")
        form[key] = str(value)
    ip = args["ip"].strip().lower()
    if ip != "dhcp" and args.get("prefix") is None:   # Netzdaten aus der IP-Kategorie, wie im Assistenten
        cat = ipam.category_of(ipam.parse_ip(ip), models.list_ip_categories()) if ipam.parse_ip(ip) else None
        if cat:
            net = provision._category_net(cat)
            args = {"prefix": net["prefix"], "gateway": net["gateway"], "vlan": net["vlan"], **args}
    for key in ("source_id", "node", "hostname", "template", "storage", "planned_id", "prefix", "gateway", "vlan",
                "vmid", "credential_id", "node_credential_id", "dockhand_connection_id", "kuma_connection_id"):
        if args.get(key) is not None:
            form[key] = str(args[key])
    form["ip"] = ip
    form["bridge"] = args.get("bridge") or "vmbr0"
    if args.get("planned_id") is None and ip != "dhcp":
        plan = next((p for p in provision.ip_choices()["planned"] if p["ip"] == ip), None)
        if plan:
            form["planned_id"] = str(plan["planned_id"])
    for flag, default in (("onboot", True), ("entry", True), ("ssh", False), ("docker", False), ("kuma", False)):
        if args.get(flag, default):
            form["onboot" if flag == "onboot" else f"after_{flag}"] = "on"
    full = _main()._compose_full_name("host", form["hostname"])
    params, error = provision.validate(form, full)
    if error:
        raise ToolError(error)
    steps = [s["label"] for s in provision.plan_steps({**params, "start": True})]
    if not ctx.confirmed:
        return ctx.preview(
            f"LXC-Container „{params['hostname']}“ auf {params['node']} ({params['source']}) anlegen",
            template=params["template"].split("/")[-1], storage=params["storage"],
            resources=f"{params['cores']} Kern(e), {params['memory']} MB RAM, {params['swap']} MB Swap, {params['disk']} GB",
            network=params["ip"] if params["ip"] == "dhcp" else
            f"{params['ip']}/{params['prefix']} gw {params['gateway'] or '—'} vlan {params['vlan'] or '—'} auf {params['bridge']}",
            entry_name=params["name"] if params["after"]["entry"] else None, steps=steps)
    job_id = provision.start(params, ctx.actor)
    return {"message": f"Auftrag #{job_id} gestartet — Stand mit lxc_job abfragen.", "job_id": job_id, "steps": steps}


@tool("lxc_jobs", "lxc", "read", "Container-Aufträge", "Letzte Aufträge des Container-Assistenten.",
      params={"limit": LIMIT})
def lxc_jobs(ctx: Ctx, args: dict) -> dict:
    return {"jobs": [{"id": j["id"], "hostname": j["label"], "status": j["status"], "node": j["node"],
                      "vmid": j["vmid"], "started": j["created_at"], "finished": j["finished_at"]}
                     for j in models.list_provision_jobs(limit=_limit(args, 10, 100))]}


@tool("lxc_job", "lxc", "read", "Container-Auftrag",
      "Stand eines Container-Auftrags: Schritte mit Zustand und Meldung, Protokoll (Ende).",
      params={"job_id": {"type": "integer"}, "log_lines": {"type": "integer", "description": "Vorgabe 40"}},
      required=["job_id"])
def lxc_job(ctx: Ctx, args: dict) -> dict:
    job = models.get_provision_job(args["job_id"])
    if not job:
        raise ToolError("Diesen Auftrag gibt es nicht.")
    lines = (job.get("output") or "").splitlines()
    return {"id": job["id"], "hostname": job["label"], "status": job["status"], "vmid": job["vmid"],
            "entry_id": job["entry_id"],
            "steps": [_drop_none({"step": s["label"], "status": provision.STATUS_LABELS.get(s["status"], s["status"]),
                                  "message": s.get("message"), "ansible_run": s.get("run_id")})
                      for s in provision.steps_of(job)],
            "log": "\n".join(lines[-max(1, min(400, args.get("log_lines") or 40)):])}


# =====================================================================================
# Ansible
# =====================================================================================

@tool("ansible_playbooks", "ansible", "read", "Playbooks",
      "Playbook-Quellen mit ihren Playbooks und die Zugangsdaten (nur Bezeichnung, Benutzer, Art) für ansible_run.")
def ansible_playbooks(ctx: Ctx, args: dict) -> dict:
    repos = []
    for repo in models.list_ansible_repos():
        try:
            books = ansible.list_playbooks(ansible.repo_dir(repo["id"]))
        except Exception:  # noqa: BLE001 - noch nicht geklont o.ä.
            books = []
        repos.append({"id": repo["id"], "label": repo["label"], "enabled": bool(repo.get("enabled", 1)),
                      "playbooks": books})
    return {"repos": repos,
            "credentials": [{"id": c["id"], "label": c["label"], "user": c["username"], "kind": c["kind"]}
                            for c in models.list_ansible_credentials()],
            "schedules": [{"id": s["id"], "label": s["label"], "playbook": s["playbook"], "cron": s.get("cron"),
                           "enabled": bool(s.get("enabled"))} for s in models.list_ansible_schedules()]}


@tool("ansible_runs", "ansible", "read", "Ansible-Läufe", "Letzte Ansible-Läufe mit Status, Playbook und Maschinen.",
      params={"limit": LIMIT})
def ansible_runs(ctx: Ctx, args: dict) -> dict:
    return {"runs": [{"id": r["id"], "playbook": r["playbook"], "status": r["status"], "trigger": r["trigger"],
                      "actor": r.get("actor"), "check_mode": bool(r["check_mode"]),
                      "hosts": [h.get("name") for h in _json(r["hosts"]) or []],
                      "started": r["created_at"], "finished": r.get("finished_at")}
                     for r in models.list_ansible_runs(limit=_limit(args, 20, 200))]}


@tool("ansible_run_get", "ansible", "read", "Ansible-Lauf",
      "Ein Ansible-Lauf mit Status und dem Ende der Ausgabe (PLAY RECAP).",
      params={"run_id": {"type": "integer"}, "log_lines": {"type": "integer", "description": "Vorgabe 60"}},
      required=["run_id"])
def ansible_run_get(ctx: Ctx, args: dict) -> dict:
    run = models.get_ansible_run(args["run_id"])
    if not run:
        raise ToolError("Diesen Lauf gibt es nicht.")
    lines = (run.get("output") or "").splitlines()
    return {"id": run["id"], "playbook": run["playbook"], "status": run["status"], "check_mode": bool(run["check_mode"]),
            "hosts": [h.get("name") for h in _json(run["hosts"]) or []], "started": run["created_at"],
            "finished": run.get("finished_at"),
            "output": "\n".join(lines[-max(1, min(1000, args.get("log_lines") or 60)):])}


@tool("ansible_run", "ansible", "write", "Playbook ausführen",
      "Ein Playbook einer Quelle auf Maschinen ausführen (check_mode=true: nur prüfen, nichts ändern).",
      params={"repo_id": {"type": "integer"}, "playbook": {"type": "string"},
              "machines": {"type": "array", "items": {"type": ["integer", "string"]},
                           "description": "Maschinen (ID oder Name)"},
              "credential_id": {"type": "integer"}, "check_mode": {"type": "boolean"}},
      required=["repo_id", "playbook", "machines", "credential_id"], dangerous=lambda a: a.get("check_mode") is not True)
def ansible_run(ctx: Ctx, args: dict) -> dict:
    repo = models.get_ansible_repo(args["repo_id"])
    credential = models.get_ansible_credential(args["credential_id"])
    if not repo:
        raise ToolError("Diese Playbook-Quelle gibt es nicht (ansible_playbooks).")
    if not credential:
        raise ToolError("Diese Zugangsdaten gibt es nicht (ansible_playbooks).")
    entries = [find_entry(ref, "host") for ref in args["machines"]]
    if not entries:
        raise ToolError("Bitte mindestens eine Maschine angeben.")
    disabled = [e["name"] for e in entries if not e["enabled"]]
    if disabled:
        raise ToolError("Deaktiviert: " + ", ".join(disabled))
    try:
        ansible.resolve_playbook(ansible.repo_dir(repo["id"]), args["playbook"])
    except ansible.AnsibleError as exc:
        raise ToolError(str(exc)) from exc
    check = bool(args.get("check_mode"))
    if not ctx.confirmed:
        return ctx.preview(f"{args['playbook']} aus „{repo['label']}“ auf {len(entries)} Maschine(n) ausführen",
                           machines=[e["name"] for e in entries], credential=credential["label"], check_mode=check)
    run_id = ansible.create_run(repo=repo, playbook=args["playbook"], credential=credential,
                                hosts=[ansible.entry_host(e) for e in entries], check_mode=check, trigger="mcp",
                                actor=ctx.actor)
    audit.log("ansible", "lauf_gestartet", actor=ctx.actor, lauf=run_id, playbook=args["playbook"],
              maschinen=[e["name"] for e in entries], check_mode=check)
    ansible.submit(run_id)
    return {"message": f"Ansible-Lauf #{run_id} gestartet — Stand mit ansible_run_get.", "run_id": run_id}


@tool("ansible_rerun", "ansible", "write", "Ansible-Lauf wiederholen",
      "Einen früheren Lauf mit demselben Playbook, denselben Zugangsdaten und Maschinen erneut starten.",
      params={"run_id": {"type": "integer"}}, required=["run_id"], dangerous=True)
def ansible_rerun(ctx: Ctx, args: dict) -> dict:
    run = models.get_ansible_run(args["run_id"])
    if not run:
        raise ToolError("Diesen Lauf gibt es nicht.")
    repo = models.get_ansible_repo(run["repo_id"]) if run["repo_id"] else None
    credential = models.get_ansible_credential(run["credential_id"]) if run["credential_id"] else None
    if (not repo and not ansible.is_builtin(run["playbook"])) or not credential:
        raise ToolError("Quelle oder Zugangsdaten wurden inzwischen gelöscht.")
    hosts = [ansible.entry_host(e) for e in (models.get_entry_by_name(h["name"]) for h in _json(run["hosts"]) or [])
             if e and e["type"] == "host" and e["enabled"]]
    if not hosts:
        raise ToolError("Keine der Maschinen existiert noch oder ist aktiv.")
    if not ctx.confirmed:
        return ctx.preview(f"{run['playbook']} erneut ausführen", machines=[h["name"] for h in hosts],
                           check_mode=bool(run["check_mode"]))
    new_id = ansible.create_run(repo=repo, playbook=run["playbook"], credential=credential, hosts=hosts,
                                check_mode=bool(run["check_mode"]), trigger="mcp", actor=ctx.actor,
                                extra_vars=ansible.run_extra_vars(run) or None)
    audit.log("ansible", "lauf_wiederholt", actor=ctx.actor, lauf=new_id, vorlage=run["id"], playbook=run["playbook"],
              maschinen=[h["name"] for h in hosts])
    ansible.submit(new_id)
    return {"message": f"Ansible-Lauf #{new_id} gestartet.", "run_id": new_id}


@tool("ansible_schedule_run", "ansible", "write", "Ansible-Zeitplan ausführen",
      "Einen Ansible-Zeitplan jetzt ausführen.", params={"schedule_id": {"type": "integer"}},
      required=["schedule_id"], dangerous=True)
def ansible_schedule_run(ctx: Ctx, args: dict) -> dict:
    schedule = models.get_ansible_schedule(args["schedule_id"])
    if not schedule:
        raise ToolError("Diesen Zeitplan gibt es nicht.")
    if not ctx.confirmed:
        return ctx.preview(f"Zeitplan „{schedule['label']}“ ({schedule['playbook']}) jetzt ausführen")
    scheduler.run_ansible_schedule_now(schedule["id"])
    audit.log("ansible", "zeitplan_manuell", actor=ctx.actor, label=schedule["label"])
    return {"message": f"Zeitplan „{schedule['label']}“ gestartet — Stand mit ansible_runs."}


# =====================================================================================
# Updates
# =====================================================================================

@tool("updates_overview", "updates", "read", "Update-Stand",
      "Welche Maschinen Paket-Updates (Update Dashboard) oder Container-Updates (Dockhand) haben, welche Dienste "
      "ein neues Image oder eine neue GitHub-Version.",
      params={"only_pending": {"type": "boolean", "description": "Vorgabe true: nur mit Updates"}})
def updates_overview(ctx: Ctx, args: dict) -> dict:
    main = _main()
    pending_only = args.get("only_pending", True)
    machines, services = [], []
    for e in models.list_entries():
        u = main._entry_updates(e)
        if pending_only and not u.get("count"):
            continue
        if not u.get("known") and not u.get("count"):
            continue
        if e["type"] == "host":
            pkg, docker = u.get("packages"), u.get("containers")
            machines.append(_drop_none({"id": e["id"], "name": e["name"], "total": u["count"],
                                        "packages": pkg and {k: pkg.get(k) for k in ("count", "security", "reboot", "checked")},
                                        "containers": docker and [c.get("name") for c in docker.get("containers", [])]}))
        else:
            c, gh = u.get("container"), u.get("github")
            services.append(_drop_none({"id": e["id"], "name": e["name"], "total": u["count"],
                                        "image_update": c and c.get("has_update") and c.get("image"),
                                        "github": gh and gh.get("has_update") and f"{gh.get('installed')} → {gh.get('latest')}"}))
    status = update_status.status()
    return {"loaded": status["loaded"], "age": status["age"], "errors": status["errors"] or None,
            "machines": machines, "services": services}


@tool("updates_refresh", "updates", "write", "Update-Stand neu lesen",
      "Update Dashboard und Dockhand jetzt neu abfragen (ändert nichts an den Maschinen).", idempotent=True)
def updates_refresh(ctx: Ctx, args: dict) -> dict:
    result = update_status.refresh()
    audit.log("system", "update_status_aktualisiert", actor=ctx.actor, fehler=result["errors"],
              nachgezogen=[h["name"] for h in result["healed"]] or None)
    return {"message": "Update-Stand aktualisiert", "errors": result["errors"] or None}


@tool("update_packages", "updates", "write", "Paket-Updates einspielen",
      "Paket-Updates einer Maschine per Ansible einspielen (eingebautes Playbook system_update.yml), optional "
      "vorher Proxmox-Snapshot.",
      params={"entry": ENTRY_REF, "credential_id": {"type": "integer", "description": "SSH-Zugangsdaten; leer = "
                                                                                       "Vorgabe der Einrichtung"},
              "snapshot": {"type": "boolean", "description": "vorher Snapshot (Vorgabe false)"}},
      required=["entry"], dangerous=True)
def update_packages(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"], "host")
    raw = args.get("credential_id") or settings.get("setup_credential_id")
    credential = models.get_ansible_credential(int(raw)) if str(raw or "").isdigit() else None
    if not credential:
        raise ToolError("Bitte credential_id angeben (ansible_playbooks listet die Zugangsdaten).")
    info = _main()._entry_updates(entry).get("packages")
    if not ctx.confirmed:
        return ctx.preview(f"Paket-Updates auf {entry['name']} einspielen" + (" (vorher Snapshot)" if args.get("snapshot") else ""),
                           pending=info and {k: info.get(k) for k in ("count", "security", "reboot")},
                           credential=credential["label"])
    if args.get("snapshot"):
        try:
            snap = proxmox_actions.snapshot(entry, proxmox_actions.snapshot_name("vor-update"),
                                            "Vor dem Paket-Update durch Homelab Hub (MCP)")
        except proxmox_actions.ActionError as exc:
            raise ToolError(f"Update nicht gestartet — der Snapshot ist gescheitert: {exc}") from exc
        audit.log("sources", "snapshot_angelegt", actor=ctx.actor, maschine=entry["name"], gast=snap["label"],
                  snapshot=snap["name"], anlass="vor Paket-Update")
        if not snap["done"]:
            raise ToolError(f"Update nicht gestartet — {snap['text']}")
    run_id = ansible.create_run(repo=None, playbook=ansible.BUILTIN_PREFIX + "system_update.yml", credential=credential,
                                hosts=[ansible.entry_host(entry)], check_mode=False, trigger="mcp", actor=ctx.actor)
    audit.log("ansible", "paket_update_gestartet", actor=ctx.actor, maschine=entry["name"], lauf=run_id)
    ansible.submit(run_id)
    return {"message": f"Paket-Update läuft als Ansible-Lauf #{run_id}.", "run_id": run_id}


@tool("update_containers", "updates", "write", "Container aktualisieren",
      "Container mit neuem Image über Dockhand neu anlegen: alle mit Update auf einer Docker-Maschine (oder nur "
      "`containers`), bzw. den Container eines Dienstes.",
      params={"entry": ENTRY_REF, "containers": {"type": "array", "items": {"type": "string"},
                                                 "description": "nur diese (Namen)"}},
      required=["entry"], dangerous=True)
def update_containers(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"])
    if entry["type"] == "host":
        docker = update_status.host_container_updates(entry)
        pending = docker["containers"] if docker else []
        target = (docker["connection_id"], docker["environment_id"]) if docker else None
    else:
        container = update_status.service_container(entry)
        pending = [container] if container and container["has_update"] else []
        target = (container["connection_id"], container["environment_id"]) if container else None
    wanted = set(args.get("containers") or [])
    chosen = [c for c in pending if c.get("id") and (not wanted or c["name"] in wanted)]
    if not target or not chosen:
        raise ToolError("Dafür meldet Dockhand kein Image-Update (Stand ggf. mit updates_refresh neu lesen).")
    names = [c["name"] for c in chosen]
    if not ctx.confirmed:
        return ctx.preview(f"{len(names)} Container auf {entry['name']} mit neuem Image neu anlegen", containers=names)
    if not update_status.start_container_update(target[0], target[1], [c["id"] for c in chosen], names, actor=ctx.actor):
        raise ToolError("Für diese Docker-Umgebung läuft bereits eine Aktualisierung.")
    audit.log("dockhand", "container_aktualisierung_gestartet", actor=ctx.actor, name=entry["name"], container=names)
    return {"message": "Aktualisierung gestartet: " + ", ".join(names) + " — kann einige Minuten dauern."}


# =====================================================================================
# Pi-hole
# =====================================================================================

@tool("pihole_status", "pihole", "read", "Pi-hole-Stand",
      "Pi-holes mit Rolle (Master/Replika), Abweichungen vom Master, Version und verfügbarem Update.")
def pihole_status(ctx: Ctx, args: dict) -> dict:
    data = pihole_sync.overview()
    versions = {r["target"]["id"]: r for r in pihole_update.rows()}
    rows = []
    for r in data["rows"]:
        v = versions.get(r["target"]["id"], {})
        rows.append(_drop_none({"id": r["target"]["id"], "label": r["target"]["label"], "role": r.get("role"),
                                "error": r.get("error"), "in_sync": r.get("in_sync"), "differences": r.get("counts"),
                                "version": v.get("text"), "update_available": v.get("outdated") or None,
                                "update_method": (v.get("method") or {}).get("label")}))
    last = (models.list_pihole_jobs(limit=1) or [None])[0]
    return _drop_none({"master": (data["master"] or {}).get("label"), "items": data["items"], "pihole": rows,
                       "master_error": data["master_error"],
                       "last_job": last and {"id": last["id"], "kind": last.get("kind"), "status": last["status"],
                                             "at": last.get("finished_at") or last.get("created_at")}})


@tool("pihole_sync", "pihole", "write", "Pi-hole-Sync",
      "Blocklisten, Gruppen, Domains und Clients vom Master auf die Replikas übertragen (dry_run: nur zeigen).",
      params={"dry_run": {"type": "boolean"}}, dangerous=lambda a: not a.get("dry_run"))
def pihole_sync_run(ctx: Ctx, args: dict) -> dict:
    master, replicas = pihole_sync.roles()
    if not master or not replicas:
        raise ToolError("Erst einen Master und mindestens eine Replika festlegen.")
    if not ctx.confirmed:
        return ctx.preview(f"Sync von {master['label']} auf " + ", ".join(r["label"] for r in replicas),
                           items=pihole_sync.selected_items())
    job_id = pihole_sync.start_sync(trigger=ctx.actor, actor=ctx.actor, dry_run=bool(args.get("dry_run")))
    if job_id is None:
        raise ToolError("Es läuft bereits ein Sync.")
    return {"message": f"Sync gestartet (Auftrag #{job_id}) — Stand mit pihole_job.", "job_id": job_id}


@tool("pihole_gravity", "pihole", "write", "Gravity aktualisieren",
      "Blocklisten neu laden (Gravity) auf einem Pi-hole oder allen.",
      params={"target_id": {"type": ["integer", "string"], "description": "ID oder „all“"}}, required=["target_id"])
def pihole_gravity(ctx: Ctx, args: dict) -> dict:
    raw = str(args["target_id"])
    targets = [t for t in pihole_sync.pihole_targets() if t["enabled"] and (raw == "all" or str(t["id"]) == raw)]
    if not targets:
        raise ToolError("Kein aktives Pi-hole mit dieser ID (targets_list).")
    started = [j for j in (pihole_sync.start_gravity(t, trigger=ctx.actor, actor=ctx.actor) for t in targets) if j]
    if not started:
        raise ToolError("Gravity läuft dort bereits.")
    return {"message": f"Gravity gestartet auf {len(started)} Pi-hole(s).", "job_ids": started}


@tool("pihole_update", "pihole", "write", "Pi-holes aktualisieren",
      "Pi-hole-Software aktualisieren — nacheinander, Replikas zuerst, Master zuletzt, mit Gesundheitsprüfung.",
      params={"targets": {"type": ["array", "string"], "items": {"type": "integer"},
                          "description": "IDs, oder „outdated“ (alle mit Update, Vorgabe) bzw. „all“"},
              "snapshot": {"type": "boolean"}, "gravity": {"type": "boolean"}},
      dangerous=True)
def pihole_update_run(ctx: Ctx, args: dict) -> dict:
    raw = args.get("targets", "outdated")
    rows = pihole_update.rows()
    if raw in ("all", "outdated"):
        ids, only_outdated = None, raw == "outdated"
        chosen = [r for r in rows if not only_outdated or r["outdated"]]
    elif isinstance(raw, list):
        ids, only_outdated = [int(v) for v in raw], False
        chosen = [r for r in rows if r["target"]["id"] in ids]
        if not chosen:
            raise ToolError("Kein aktives Pi-hole mit diesen IDs.")
    else:
        raise ToolError("targets: Liste von IDs, „outdated“ oder „all“.")
    if not chosen:
        return {"message": "Alle Pi-holes sind auf dem neuesten Stand (zuletzt geprüft) — nichts zu tun."}
    if all(r["method"]["kind"] == "none" for r in chosen):
        raise ToolError("Kein Weg zum Aktualisieren — " + "; ".join(f"{r['target']['label']}: {r['method']['reason']}"
                                                                     for r in chosen))
    if not ctx.confirmed:
        return ctx.preview("Pi-holes nacheinander aktualisieren: " + " → ".join(r["target"]["label"] for r in chosen),
                           versions={r["target"]["label"]: r["text"] for r in chosen})
    job_id = pihole_update.start_rollout(trigger=ctx.actor, actor=ctx.actor, target_ids=ids, only_outdated=only_outdated,
                                         snapshot=args.get("snapshot"), gravity=args.get("gravity"))
    if job_id is None:
        raise ToolError("Es läuft bereits ein Pi-hole-Update — oder es gibt nichts zu aktualisieren.")
    return {"message": f"Rollout gestartet (Auftrag #{job_id}) — Stand mit pihole_job.", "job_id": job_id}


@tool("pihole_job", "pihole", "read", "Pi-hole-Auftrag", "Stand eines Pi-hole-Auftrags (Sync, Gravity, Update).",
      params={"job_id": {"type": "integer"}, "log_lines": {"type": "integer", "description": "Vorgabe 40"}},
      required=["job_id"])
def pihole_job(ctx: Ctx, args: dict) -> dict:
    job = models.get_pihole_job(args["job_id"])
    if not job:
        raise ToolError("Diesen Auftrag gibt es nicht.")
    lines = (job.get("output") or "").splitlines()
    out = {"id": job["id"], "kind": job.get("kind"), "status": job["status"], "started": job["created_at"],
           "finished": job.get("finished_at"),
           "log": "\n".join(lines[-max(1, min(400, args.get("log_lines") or 40)):])}
    if job.get("kind") == "update":
        out["steps"] = [_drop_none({"pihole": s.get("label"), "status": s.get("status"), "message": s.get("message")})
                        for s in pihole_update.steps_of(job)]
    return out


def _pihole_target(raw: Any) -> dict:
    if raw in (None, ""):
        master = pihole_sync.master_id()
        target = models.get_target(master) if master else None
    else:
        target = models.get_target(int(raw)) if str(raw).isdigit() else None
    if not target or target["kind"] != "pihole" or not target["enabled"]:
        raise ToolError("Kein aktives Pi-hole — target_id angeben oder einen Master festlegen.")
    return target


def _after_master_write(ctx: Ctx, target: dict) -> Optional[int]:
    master, replicas = pihole_sync.roles()
    if master and master["id"] == target["id"] and replicas:
        return pihole_sync.start_sync(trigger=ctx.actor, actor=ctx.actor)
    return None


@tool("pihole_domain_add", "pihole", "write", "Domain erlauben/sperren",
      "Domain auf die Allow- oder Denylist eines Pi-holes setzen (Vorgabe: Master, danach Sync auf die Replikas). "
      "mode: exact, wildcard (mit Subdomains) oder regex.",
      params={"domain": {"type": "string"}, "list": {"type": "string", "enum": ["deny", "allow"]},
              "mode": {"type": "string", "enum": ["exact", "wildcard", "regex"]}, "comment": {"type": "string"},
              "target_id": {"type": "integer"}},
      required=["domain", "list"])
def pihole_domain_add(ctx: Ctx, args: dict) -> dict:
    from app import domain_info
    from app.targets import AdapterError
    target = _pihole_target(args.get("target_id"))
    mode, raw = args.get("mode") or "exact", args["domain"].strip()
    if mode == "regex":
        try:
            re.compile(raw)
        except re.error as exc:
            raise ToolError(f"Kein gültiger regulärer Ausdruck: {exc}") from exc
        value, kind = raw, "regex"
    else:
        host = raw.lower().removeprefix("*.").removeprefix("http://").removeprefix("https://").split("/")[0]
        if not domain_info.HOSTNAME.match(host):
            raise ToolError("Keine gültige Domain.")
        value, kind = (domain_info.wildcard_regex(host), "regex") if mode == "wildcard" else (host, "exact")
    api = pihole_sync.build_api(target)
    try:
        api.add_domain({"domain": value, "type": args["list"], "kind": kind,
                        "comment": args.get("comment") or f"über MCP ({ctx.token['label']})", "groups": [0],
                        "enabled": True})
    except AdapterError as exc:
        raise ToolError(str(exc)) from exc
    finally:
        api.close()
    audit.log("pihole", "domain_hinzugefuegt", actor=ctx.actor, ziel=target["label"], liste=args["list"],
              domains=[value], fehler=[])
    job = _after_master_write(ctx, target)
    return _drop_none({"message": f"{value} auf der {'Denylist' if args['list'] == 'deny' else 'Allowlist'} von "
                                  f"{target['label']}", "sync_job": job})


@tool("pihole_domain_remove", "pihole", "write", "Domain entfernen",
      "Eintrag von der Allow- oder Denylist eines Pi-holes entfernen (genau wie gelistet; Vorgabe: Master).",
      params={"domain": {"type": "string"}, "list": {"type": "string", "enum": ["deny", "allow"]},
              "kind": {"type": "string", "enum": ["exact", "regex"]}, "target_id": {"type": "integer"}},
      required=["domain", "list"], dangerous=True)
def pihole_domain_remove(ctx: Ctx, args: dict) -> dict:
    from app.targets import AdapterError
    target = _pihole_target(args.get("target_id"))
    item = {"domain": args["domain"].strip(), "type": args["list"], "kind": args.get("kind") or "exact"}
    if not ctx.confirmed:
        return ctx.preview(f"{item['domain']} von der {item['type']}-Liste von {target['label']} entfernen")
    api = pihole_sync.build_api(target)
    try:
        api.delete_domain(item)
    except AdapterError as exc:
        raise ToolError(str(exc)) from exc
    finally:
        api.close()
    audit.log("pihole", "domain_entfernt", actor=ctx.actor, ziel=target["label"], domain=item["domain"],
              liste=item["type"])
    job = _after_master_write(ctx, target)
    return _drop_none({"message": f"{item['domain']} entfernt", "sync_job": job})


@tool("pihole_domains", "pihole", "read", "Allow-/Denylist",
      "Einträge der Allow- und Denylist eines Pi-holes (Vorgabe: Master).",
      params={"target_id": {"type": "integer"}, "query": {"type": "string"}, "limit": LIMIT})
def pihole_domains(ctx: Ctx, args: dict) -> dict:
    from app.targets import AdapterError
    target = _pihole_target(args.get("target_id"))
    api = pihole_sync.build_api(target)
    try:
        rows = api.domains()
    except AdapterError as exc:
        raise ToolError(str(exc)) from exc
    finally:
        api.close()
    q = (args.get("query") or "").lower()
    rows = [r for r in rows if not q or q in str(r.get("domain", "")).lower()]
    return {"pihole": target["label"], "count": len(rows),
            "domains": [_drop_none({"domain": r.get("domain"), "list": r.get("type"), "kind": r.get("kind"),
                                    "enabled": bool(r.get("enabled")), "comment": r.get("comment")})
                        for r in rows[:_limit(args, 100, 1000)]]}


# =====================================================================================
# Backup
# =====================================================================================

@tool("backup_overview", "backup", "read", "Backup-Stand",
      "Proxmox-Backups je Gast (ok/Warnung/Fehler, letztes Backup), Datei-Backup-Jobs und Fehlschläge der letzten 24 h.")
def backup_overview(ctx: Ctx, args: dict) -> dict:
    data = backup.overview()
    files = file_backup.overview()
    return _drop_none({
        "overall": data.get("overall"), "kpi": data.get("kpi"), "errors": data.get("errors"),
        "guests": [_drop_none({"label": g.get("label"), "vmid": g.get("vmid"), "state": g.get("state"),
                               "reason": g.get("reason"), "last": (g.get("last") or {}).get("ctime")})
                   for g in data.get("guests", []) if g.get("state") != "ok"] or None,
        "file_jobs": [_drop_none({"id": j.get("id"), "name": j.get("name"), "machine": (j.get("entry") or {}).get("name"),
                                  "enabled": j.get("enabled"), "state": j.get("state"),
                                  "last": (j.get("last") or {}).get("status")})
                      for j in files.get("jobs", [])],
        "failures_24h": [{"id": r["id"], "kind": r["kind"], "label": r["label"], "status": r["status"]}
                         for r in backup_runs.recent_failures(24)],
    })


@tool("backup_runs", "backup", "read", "Backup-Läufe",
      "Letzte Läufe von Datei-Backup und Dockhand-Backup mit Status und Dauer.", params={"limit": LIMIT})
def backup_runs_list(ctx: Ctx, args: dict) -> dict:
    return {"runs": [_drop_none({"id": r["id"], "kind": r["kind"], "label": r["label"], "status": r["status"],
                                "trigger": r["trigger"], "started": r.get("started_at") or r.get("created_at"),
                                "duration": backup_runs.duration_text(r), "error": r.get("error")})
                     for r in models.list_backup_runs(limit=_limit(args, 20, 200))]}


@tool("backup_refresh", "backup", "write", "Backup-Stand neu lesen",
      "Backup-Stand aus Proxmox jetzt neu lesen (ändert nichts).", idempotent=True)
def backup_refresh(ctx: Ctx, args: dict) -> dict:
    errors = backup.refresh()
    attention.reset()
    return {"message": "Backup-Stand aktualisiert", "errors": errors or None}


@tool("file_backup_run", "backup", "write", "Datei-Backup starten",
      "Einen Datei-Backup-Job jetzt ausführen (dry_run: nur durchspielen).",
      params={"job_id": {"type": "integer"}, "dry_run": {"type": "boolean"}}, required=["job_id"])
def file_backup_run(ctx: Ctx, args: dict) -> dict:
    job = models.get_file_backup_job(args["job_id"])
    if not job:
        raise ToolError("Diesen Job gibt es nicht (backup_overview).")
    dry = bool(args.get("dry_run"))
    run_id = file_backup.start_run(job["id"], "manual", ctx.actor, dry_run=dry)
    if run_id is None:
        raise ToolError("Der Job läuft bereits.")
    audit.log("backup", "datei_backup_gestartet", actor=ctx.actor, name=job["name"], probelauf=dry or None)
    return {"message": f"Datei-Backup „{job['name']}“ gestartet (Lauf #{run_id}).", "run_id": run_id}


@tool("dockhand_backups", "backup", "read", "Dockhand-Sicherungen",
      "Backup-Konfigurationen einer Dockhand-Verbindung (für dockhand_backup_run).",
      params={"connection_id": {"type": "integer"}})
def dockhand_backups(ctx: Ctx, args: dict) -> dict:
    conns = dockhand_backup.connections()
    if args.get("connection_id"):
        conns = [c for c in conns if c["id"] == args["connection_id"]]
    out = []
    for c in conns:
        try:
            st = dockhand_backup.state(c["id"])
            out.append({"connection_id": c["id"], "connection": c["label"],
                        "configs": [_drop_none({"id": x.get("id"), "name": x.get("name"), "schedule": x.get("schedule"),
                                                "last": x.get("last")}) for x in st.get("configs", [])],
                        **({"error": st["error"]} if st.get("error") else {})})
        except Exception as exc:  # noqa: BLE001
            out.append({"connection_id": c["id"], "connection": c["label"], "error": dockhand_backup.explain(exc)})
    return {"connections": out}


@tool("dockhand_backup_run", "backup", "write", "Dockhand-Backup starten",
      "Eine Backup-Konfiguration in Dockhand jetzt ausführen.",
      params={"connection_id": {"type": "integer"}, "config_id": {"type": "integer"}},
      required=["connection_id", "config_id"])
def dockhand_backup_run(ctx: Ctx, args: dict) -> dict:
    if not models.get_dockhand_connection(args["connection_id"]):
        raise ToolError("Diese Dockhand-Verbindung gibt es nicht.")
    run_id = dockhand_backup.start_backup(args["connection_id"], args["config_id"], "manual", ctx.actor)
    if run_id is None:
        raise ToolError("Diese Sicherung läuft bereits.")
    audit.log("backup", "dockhand_backup_gestartet", actor=ctx.actor, konfiguration=args["config_id"])
    return {"message": f"Dockhand-Backup gestartet (Lauf #{run_id}).", "run_id": run_id}


# =====================================================================================
# Netz & Geräte
# =====================================================================================

@tool("devices_list", "network", "read", "Geräte im Netz",
      "Geräte, die UniFi im Netz sieht: neue (noch nicht bestätigt) und bekannte, mit MAC, IP, Hersteller.",
      params={"status": {"type": "string", "enum": ["new", "known"], "description": "Vorgabe: new"}, "limit": LIMIT})
def devices_list(ctx: Ctx, args: dict) -> dict:
    data = devices.overview()
    rows = data["known"] if args.get("status") == "known" else data["new"]
    keys = ("id", "name", "mac", "ip", "vendor", "source", "first_seen", "last_seen", "status", "entry")
    return {"total": data["total"], "new": len(data["new"]), "watching": data["watching"],
            "devices": [_drop_none({k: d.get(k) for k in keys}) for d in rows[:_limit(args, 100, 1000)]]}


@tool("devices_ack", "network", "write", "Geräte als bekannt markieren",
      "Neue Geräte als bekannt vermerken (einzelne IDs oder alle).",
      params={"ids": {"type": "array", "items": {"type": "integer"}},
              "all": {"type": "boolean", "description": "alle neuen"}})
def devices_ack(ctx: Ctx, args: dict) -> dict:
    ids = None if args.get("all") else [int(v) for v in args.get("ids") or []]
    if ids == []:
        raise ToolError("ids oder all=true angeben.")
    names = [d["name"] or d["mac"] for d in models.list_net_devices("new") if ids is None or d["id"] in ids]
    count = devices.acknowledge(ids)
    if count:
        audit.log("system", "geraete_bekannt", actor=ctx.actor, geraete=names[:40], anzahl=count)
        attention.reset()
    return {"message": f"{count} Gerät(e) als bekannt vermerkt."}


@tool("wake_machine", "network", "write", "Maschine aufwecken",
      "Wake-on-LAN-Paket an eine Maschine senden.", params={"entry": ENTRY_REF}, required=["entry"])
def wake_machine(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"], "host")
    try:
        result = wol.wake(entry)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    audit.log("entries", "aufgeweckt", actor=ctx.actor, name=entry["name"], mac=result["mac"],
              gesendet_an=result["sent"], fehler=result["errors"] or None)
    if not result["sent"]:
        raise ToolError("Aufweck-Paket nicht gesendet: " + "; ".join(result["errors"]))
    note = (" Der Hub steht aber nicht im Netz der Maschine — das Paket kommt vermutlich nicht an."
            if result["same_net"] is False else "")
    return {"message": f"Aufweck-Paket an {result['mac']} gesendet ({', '.join(result['sent'])}).{note}"}


# =====================================================================================
# Uptime Kuma
# =====================================================================================

@tool("kuma_status", "monitoring", "read", "Monitor-Status",
      "Status der Uptime-Kuma-Monitore aller verknüpften Einträge (oben/unten, Antwortzeit).",
      params={"only_down": {"type": "boolean"}})
def kuma_status(ctx: Ctx, args: dict) -> dict:
    connections = models.list_uptimekuma_connections(enabled_only=True)
    if not connections:
        return {"message": "Keine Uptime-Kuma-Verbindung eingerichtet.", "monitors": []}
    status_map, errors = uptimekuma.statuses(connections)
    main = _main()
    out = []
    for e in models.list_entries():
        st = main._kuma_status_for(e, status_map)
        if not st:
            continue
        row = _drop_none({"entry": e["name"], **{k: st.get(k) for k in ("state", "label", "text", "ping", "title")}})
        if args.get("only_down") and st.get("state") != "error":
            continue
        out.append(row)
    linked = {(o.get("kuma_connection_id"), o.get("kuma_monitor_id")) for o in map(_opts, models.list_entries())}
    without = [e["name"] for e in models.list_entries()
               if e["enabled"] and not _opts(e).get("kuma_monitor_id")]
    return _drop_none({"monitors": out, "errors": errors, "entries_without_monitor": without[:100],
                       "linked": len(linked - {(None, None)})})


@tool("kuma_monitor_create", "monitoring", "write", "Monitor anlegen",
      "Uptime-Kuma-Monitor für einen Eintrag anlegen (Art nach Vorgabe: Dienste HTTP, Maschinen Ping) und verknüpfen.",
      params={"entry": ENTRY_REF, "connection_id": {"type": "integer", "description": "leer = einzige Verbindung"},
              "interval": {"type": "integer", "description": "Sekunden"}},
      required=["entry"])
def kuma_monitor_create(ctx: Ctx, args: dict) -> dict:
    entry = find_entry(args["entry"])
    if _opts(entry).get("kuma_monitor_id"):
        raise ToolError(f"{entry['name']} hat schon einen Monitor.")
    connections = models.list_uptimekuma_connections(enabled_only=True)
    connection = next((c for c in connections if c["id"] == args.get("connection_id")), None) if args.get(
        "connection_id") else (connections[0] if len(connections) == 1 else None)
    if not connection:
        raise ToolError("Bitte connection_id angeben: " + ", ".join(f"{c['id']} = {c['label']}" for c in connections)
                        if connections else "Keine Uptime-Kuma-Verbindung eingerichtet.")
    main = _main()
    client = uptimekuma.build_uptimekuma_client(connection)
    try:
        with client.session() as session:
            groups = {int(g["id"]) for g in session.groups()}
            payload = main._kuma_payload_for(entry, {"interval": str(args.get("interval") or "")}, groups,
                                             session.default_notification_ids())
            monitor_id = session.add_monitor(payload)
    except (uptimekuma.UptimeKumaError, ValueError) as exc:
        raise ToolError(str(exc)) from exc
    finally:
        client.close()
    main._set_kuma_link(entry, connection["id"], monitor_id)
    uptimekuma.clear_cache(connection["id"])
    audit.log("uptimekuma", "monitore_angelegt", actor=ctx.actor, label=connection["label"], angelegt=[entry["name"]],
              fehler=[])
    return {"message": f"Monitor für {entry['name']} in „{connection['label']}“ angelegt.", "monitor_id": monitor_id}
