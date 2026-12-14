"""Prüfung, ob ein Eintrag auf den Zielen (NPM, Pi-hole) bereits existiert.

Nur Lesen. Läuft nach dem Anlegen eines Eintrags und auf Anforderung am
Eintrag. Ohne diese Prüfung würde der nächste Lauf ein zweites Objekt
anlegen (Pi-hole: zweiter Record mit anderer IP) oder am vorhandenen
scheitern (NPM: Domain bereits in Verwendung).
"""
from __future__ import annotations

from typing import Optional

from app import adopt, audit, models
from app.targets import AdapterError, build_adapter


def check_entry(entry: dict) -> dict:
    """Sucht `entry["name"]` auf allen aktiven, zuständigen Zielen.

    Liefert `{"findings": [...], "errors": [...], "checked": n}`. Ein
    Fund trägt, ob er schon mit diesem Eintrag verknüpft ist, ob ein
    anderer Eintrag ihn verwaltet, und die Abweichungen (Soll → Ist).
    """
    findings: list[dict] = []
    errors: list[str] = []
    checked = 0
    if entry.get("external"):
        return {"findings": findings, "errors": errors, "checked": checked}

    mappings_by_target = {t["id"]: {m["remote_id"]: m["entry_id"] for m in models.list_mappings(target_id=t["id"])}
                          for t in models.list_targets(enabled_only=True)}
    for target in models.list_targets(enabled_only=True):
        adapter = build_adapter(target)
        try:
            if not adapter.applies_to(entry) or models.is_excluded(entry["id"], target["id"]):
                continue
            checked += 1
            try:
                objects = adapter.list_state()
            except AdapterError as exc:
                errors.append(f"{target['label']}: {exc}")
                continue
            for obj in objects:
                if entry["name"] != obj.name and entry["name"] not in obj.aliases:
                    continue
                owner_id = mappings_by_target[target["id"]].get(obj.remote_id)
                try:
                    diffs = adapter.diff(entry, obj)
                except AdapterError as exc:
                    errors.append(f"{target['label']}: {exc}")
                    diffs = {}
                owner = models.get_entry(owner_id) if owner_id else None
                findings.append({
                    "target_id": target["id"],
                    "target_label": target["label"],
                    "kind": target["kind"],
                    "remote_id": obj.remote_id,
                    "remote_name": obj.name,
                    "linked": owner_id == entry["id"],
                    "owner_name": owner["name"] if owner and owner["id"] != entry["id"] else None,
                    "diffs": [
                        {"label": adopt.FIELD_LABELS.get(k, k), "soll": adopt._show(soll), "ist": adopt._show(ist)}
                        for k, (soll, ist) in diffs.items()
                    ],
                })
        finally:
            adapter.close()
    return {"findings": findings, "errors": errors, "checked": checked}


def link(entry_id: int, target_id: int, remote_id: str, pull: bool = False,
         actor: Optional[str] = None) -> bool:
    """Verknüpft den Eintrag mit einem vorhandenen Objekt. Ohne `pull`
    gelten künftig die Werte des Eintrags (der nächste Lauf gleicht das
    Ziel an), mit `pull` übernimmt der Eintrag die Werte des Ziels.

    Prüft erneut gegen das Ziel, statt den Formularwerten zu trauen, und
    verknüpft nie ein Objekt, das schon ein anderer Eintrag verwaltet.
    """
    entry = models.get_entry(entry_id)
    target = models.get_target(target_id)
    if not entry or not target:
        return False
    if any(m["remote_id"] == remote_id and m["entry_id"] != entry_id
           for m in models.list_mappings(target_id=target_id)):
        return False
    adapter = build_adapter(target)
    try:
        obj = next((o for o in adapter.list_state() if o.remote_id == remote_id), None)
    finally:
        adapter.close()
    if obj is None or (entry["name"] != obj.name and entry["name"] not in obj.aliases):
        return False
    if pull:
        return adopt.sync_from_target(entry_id, target_id, actor=actor)
    models.upsert_mapping(entry_id, target_id, remote_id)
    audit.log("entries", "eintrag_mit_ziel_verknuepft", actor=actor, name=entry["name"], ziel=target["label"])
    return True
