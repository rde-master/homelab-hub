"""Übernahme bestehender Einträge (Abschnitt 6 des Plans).

Eigener Ablauf, getrennt vom normalen Abgleich, und nur auf
Anforderung. Liest eine NPM- und eine Pi-hole-Instanz, zeigt Vorschläge,
und legt bei Bestätigung Einträge samt Mappings auf allen Zielen an, auf
denen ein gleichnamiges Objekt bereits existiert — sonst legt der erste
echte Lauf Duplikate an.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from app import audit, models
from app.targets import AdapterError, build_adapter

# Optionen, die aus einem NPM-Proxy-Host übernommen werden dürfen — alles
# andere in `entries.options` (Verknüpfungen zu Kuma, Docker, …) bleibt.
NPM_OPTION_KEYS = {
    "force_ssl", "hsts", "http2", "block_exploits", "websockets",
    "advanced_config", "certificate_domain",
}

FIELD_LABELS = {
    "target_address": "Ziel-Adresse", "target_port": "Port", "scheme": "Schema",
    "forward_host": "Ziel-Adresse", "forward_port": "Port", "forward_scheme": "Schema",
    "certificate_id": "Zertifikat", "ssl_forced": "SSL erzwingen", "hsts_enabled": "HSTS",
    "http2_support": "HTTP/2", "block_exploits": "Exploits blocken",
    "allow_websocket_upgrade": "Websockets", "advanced_config": "Erweiterte Konfiguration",
    "enabled": "Aktiv",
}


def list_candidates(npm_target_id: int, pihole_target_id: Optional[int] = None) -> list[dict]:
    existing_names = {e["name"] for e in models.list_entries()}
    candidates: list[dict] = []

    npm_target = models.get_target(npm_target_id)
    if npm_target:
        adapter = build_adapter(npm_target)
        try:
            for o in adapter.list_state():
                if o.name in existing_names:
                    continue
                values = adapter.entry_values(o)
                candidates.append({
                    "suggested_type": "service",
                    "name": o.name,
                    "target_address": values.get("target_address"),
                    "target_port": values.get("target_port"),
                    "scheme": values.get("scheme"),
                    "options": values.get("options"),
                    "options_json": json.dumps(values["options"]) if values.get("options") else "",
                    "source": "npm",
                    "source_target_id": npm_target_id,
                    "source_remote_id": o.remote_id,
                })
        finally:
            adapter.close()

    if pihole_target_id:
        pihole_target = models.get_target(pihole_target_id)
        if pihole_target:
            adapter = build_adapter(pihole_target)
            try:
                for o in adapter.list_state():
                    if o.name in existing_names:
                        continue
                    candidates.append({
                        "suggested_type": "host",
                        "name": o.name,
                        "target_address": adapter.entry_values(o).get("target_address"),
                        "target_port": None,
                        "scheme": None,
                        "options": None,
                        "options_json": "",
                        "source": "pihole",
                        "source_target_id": pihole_target_id,
                        "source_remote_id": o.remote_id,
                    })
            finally:
                adapter.close()

    return candidates


def _clean_options(raw: Any) -> Optional[dict]:
    """Nur bekannte NPM-Optionen durchlassen; Eingabe kommt aus einem Formular."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else None
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    cleaned = {k: v for k, v in raw.items() if k in NPM_OPTION_KEYS}
    return cleaned or None


def adopt(selected: list[dict]) -> list[int]:
    """`selected` sind vom Benutzer bestätigte, ggf. angepasste
    Kandidaten mit mindestens: type, name, target_address, target_port,
    scheme, note. Für jeden neuen Eintrag wird auf allen Zielen ein
    Mapping angelegt, sofern dort ein gleichnamiges Objekt existiert.
    """
    all_targets = models.list_targets(enabled_only=True)

    states: dict[int, dict[str, Any]] = {}
    for t in all_targets:
        adapter = build_adapter(t)
        try:
            states[t["id"]] = {o.name: o for o in adapter.list_state()}
        except AdapterError:
            states[t["id"]] = {}
        finally:
            adapter.close()

    created_ids = []
    for item in selected:
        if models.get_entry_by_name(item["name"]):
            continue
        entry_id = models.create_entry(
            type=item["type"],
            name=item["name"],
            enabled=1,
            explicit_dns=0,
            target_address=item["target_address"],
            target_port=item.get("target_port"),
            scheme=item.get("scheme"),
            options=_clean_options(item.get("options")),
            note=item.get("note") or "Übernommen",
        )
        created_ids.append(entry_id)
        for t in all_targets:
            match = states.get(t["id"], {}).get(item["name"])
            if match is not None:
                models.upsert_mapping(entry_id, t["id"], match.remote_id)
        audit.log("entries", "eintrag_uebernommen", name=item["name"])

    return created_ids


def _entry_options(entry: dict) -> dict:
    raw = entry.get("options")
    if not raw:
        return {}
    return raw if isinstance(raw, dict) else json.loads(raw)


def _show(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "ja" if value else "nein"
    return str(value)


def compare_existing(target_ids: list[int]) -> tuple[list[dict], int]:
    """Vergleicht bestehende Einträge mit dem, was auf den Zielen steht.

    Nur Lesen. Liefert die Abweichungen (eine Zeile je Eintrag und Ziel)
    und die Zahl der Einträge, die übereinstimmen. Es werden nur Einträge
    betrachtet, die auf dem Ziel unter ihrem Namen existieren und für die
    das Ziel zuständig ist.
    """
    entries = {e["name"]: e for e in models.list_entries() if not e.get("external")}
    rows: list[dict] = []
    in_sync = 0
    for tid in target_ids:
        target = models.get_target(tid)
        if not target:
            continue
        adapter = build_adapter(target)
        try:
            for obj in adapter.list_state():
                entry = entries.get(obj.name)
                if entry is None or not adapter.applies_to(entry):
                    continue
                diffs = adapter.diff(entry, obj)
                if not diffs:
                    in_sync += 1
                    continue
                rows.append({
                    "entry_id": entry["id"],
                    "name": entry["name"],
                    "target_id": tid,
                    "target_label": target["label"],
                    "diffs": [
                        {"label": FIELD_LABELS.get(k, k), "soll": _show(soll), "ist": _show(ist)}
                        for k, (soll, ist) in diffs.items()
                    ],
                })
        finally:
            adapter.close()
    return rows, in_sync


def sync_from_target(entry_id: int, target_id: int, actor: Optional[str] = None,
                     remote_id: Optional[str] = None) -> bool:
    """Übernimmt die Werte des Ziels in den Eintrag. Liest das Ziel dafür
    neu, statt Werten aus dem Formular zu vertrauen.
    """
    entry = models.get_entry(entry_id)
    target = models.get_target(target_id)
    if not entry or not target:
        return False
    adapter = build_adapter(target)
    try:
        obj = next((o for o in adapter.list_state()
                    if (o.remote_id == remote_id if remote_id else o.name == entry["name"])), None)
        if obj is None:
            return False
        values = adapter.entry_values(obj)
    finally:
        adapter.close()

    changes: dict[str, Any] = {k: v for k, v in values.items() if k != "options"}
    new_options = _clean_options(values.get("options"))
    if new_options is not None:
        merged = {k: v for k, v in _entry_options(entry).items() if k not in NPM_OPTION_KEYS}
        merged.update(new_options)
        changes["options"] = merged
    models.update_entry(entry_id, **changes)
    models.upsert_mapping(entry_id, target_id, obj.remote_id)
    audit.log("entries", "eintrag_aus_ziel_uebernommen", actor=actor,
              name=entry["name"], ziel=target["label"],
              felder=[k for k in changes if k != "options"] + (["options"] if "options" in changes else []))
    return True
