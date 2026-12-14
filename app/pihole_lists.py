"""Übersichten für die Pi-hole-Reiter „Blocklisten“ und „Allow-/Denylist“.

Gezeigt und bearbeitet wird ein Pi-hole — der Master, solange einer
festgelegt ist (die Replikas übernehmen Änderungen per Sync), sonst das
gewählte. Für jeden Eintrag wird zusätzlich angezeigt, ob die anderen
aktiven Pi-holes ihn ebenso haben.
"""
from __future__ import annotations

import time
from typing import Any, Optional

from app import domain_info, pihole_sync
from app.targets.base import AdapterError


def selected_target(target_id: Optional[int]) -> tuple[Optional[dict], list[dict]]:
    """(Gewähltes Pi-hole, alle aktiven Pi-holes). Vorgabe: der Master."""
    targets = [t for t in pihole_sync.pihole_targets() if t["enabled"]]
    wanted = target_id or pihole_sync.master_id()
    selected = next((t for t in targets if t["id"] == wanted), None) or (targets[0] if targets else None)
    return selected, targets


def _read(target: dict, what: tuple[str, ...]) -> dict:
    api = pihole_sync.build_api(target)
    out: dict[str, Any] = {"error": None}
    try:
        for name in what:
            out[name] = getattr(api, name)()
    except (AdapterError, ValueError, KeyError, TypeError) as exc:
        out["error"] = str(exc)
    finally:
        api.close()
    return out


def _ago(ts: Optional[int]) -> Optional[float]:
    return (time.time() - ts) / 86400 if ts else None


def lists_view(target_id: Optional[int]) -> dict:
    selected, targets = selected_target(target_id)
    if not selected:
        return {"selected": None, "targets": targets}
    main = _read(selected, ("adlists", "groups", "summary"))
    others = {t["id"]: _read(t, ("adlists",)) for t in targets if t["id"] != selected["id"]}
    group_names = {int(g["id"]): g["name"] for g in main.get("groups", [])}
    rows = []
    for a in main.get("adlists", []):
        info = domain_info.list_info(a["address"], a.get("type", "block"))
        presence = {}
        for tid, data in others.items():
            if data["error"]:
                presence[tid] = {"state": "unknown"}
                continue
            twin = next((x for x in data.get("adlists", []) if x["address"] == a["address"] and x["type"] == a["type"]), None)
            if not twin:
                presence[tid] = {"state": "missing"}
            else:
                presence[tid] = {"state": "ok" if bool(twin.get("enabled")) == bool(a.get("enabled")) else "differs",
                                 "number": twin.get("number"), "status": twin.get("status")}
        status_label, status_variant = domain_info.LIST_STATUS.get(a.get("status") or 0, domain_info.LIST_STATUS[0])
        updated = a.get("date_updated") or None
        rows.append({**a, "info": info, "presence": presence, "groups_named": [group_names.get(int(g), f"#{g}") for g in a.get("groups") or []],
                     "status_label": status_label, "status_variant": status_variant,
                     "updated_days": _ago(updated)})
    rows.sort(key=lambda r: (not r.get("enabled"), r.get("type") != "block", -(r.get("number") or 0)))
    enabled = [r for r in rows if r.get("enabled") and r.get("type") == "block"]
    largest = max((r.get("number") or 0 for r in rows), default=0) or 1
    by_category: dict[str, dict] = {}
    for r in enabled:
        bucket = by_category.setdefault(r["info"]["category"], {"label": r["info"]["category_label"],
                                                               "variant": r["info"]["variant"], "color": r["info"]["color"],
                                                               "domains": 0, "lists": 0})
        bucket["domains"] += r.get("number") or 0
        bucket["lists"] += 1
    total_domains = sum(b["domains"] for b in by_category.values()) or 1
    for b in by_category.values():
        b["share"] = b["domains"] / total_domains
    gravity = (main.get("summary") or {}).get("gravity", {}) or {}
    present = {r["address"] for r in rows}
    return {
        "selected": selected, "targets": targets, "error": main["error"], "rows": rows,
        "suggested": [(n, a, t, a in present) for n, a, t in domain_info.SUGGESTED_LISTS],
        "others": {tid: t for tid, t in ((t["id"], t) for t in targets) if tid != selected["id"]},
        "other_errors": {tid: d["error"] for tid, d in others.items() if d["error"]},
        "groups": main.get("groups", []), "largest": largest,
        "categories": sorted(by_category.values(), key=lambda b: -b["domains"]),
        "stats": {
            "lists": len(rows), "enabled": len(enabled),
            "allow_lists": sum(1 for r in rows if r.get("type") == "allow"),
            "domains_in_lists": sum(r.get("number") or 0 for r in enabled),
            "invalid": sum(r.get("invalid_domains") or 0 for r in enabled),
            "failed": [r for r in rows if r.get("enabled") and r.get("status") in (3, 4)],
            "gravity_domains": gravity.get("domains_being_blocked"),
            "gravity_last": gravity.get("last_update") or None,
            "gravity_days": _ago(gravity.get("last_update") or None),
        },
    }


def domains_view(target_id: Optional[int], list_type: str) -> dict:
    selected, targets = selected_target(target_id)
    if not selected:
        return {"selected": None, "targets": targets}
    main = _read(selected, ("domains", "groups"))
    others = {t["id"]: _read(t, ("domains",)) for t in targets if t["id"] != selected["id"]}
    group_names = {int(g["id"]): g["name"] for g in main.get("groups", [])}
    all_domains = main.get("domains", [])
    rows = []
    for d in all_domains:
        if d.get("type") != list_type:
            continue
        presence = {}
        for tid, data in others.items():
            if data["error"]:
                presence[tid] = "unknown"
            else:
                presence[tid] = "ok" if any(x["domain"] == d["domain"] and x["type"] == d["type"] and x["kind"] == d["kind"]
                                            for x in data.get("domains", [])) else "missing"
        rows.append({**d, "info": domain_info.explain(d["domain"], d.get("kind", "exact"), list_type),
                     "presence": presence,
                     "groups_named": [group_names.get(int(g), f"#{g}") for g in d.get("groups") or []]})
    rows.sort(key=lambda r: (not r.get("enabled"), r["info"]["category_label"], r["domain"]))
    categories: dict[str, dict] = {}
    for r in rows:
        c = categories.setdefault(r["info"]["category"], {"key": r["info"]["category"], "label": r["info"]["category_label"],
                                                         "variant": r["info"]["variant"], "color": r["info"]["color"], "count": 0})
        c["count"] += 1
    return {
        "selected": selected, "targets": targets, "error": main["error"], "rows": rows, "list_type": list_type,
        "others": {t["id"]: t for t in targets if t["id"] != selected["id"]},
        "other_errors": {tid: d["error"] for tid, d in others.items() if d["error"]},
        "groups": main.get("groups", []),
        "categories": sorted(categories.values(), key=lambda c: -c["count"]),
        "counts": {
            "allow": sum(1 for d in all_domains if d.get("type") == "allow"),
            "deny": sum(1 for d in all_domains if d.get("type") == "deny"),
            "without_comment": sum(1 for r in rows if not (r.get("comment") or "").strip()),
            "unknown": sum(1 for r in rows if r["info"]["confidence"] == "unbekannt"),
        },
    }
