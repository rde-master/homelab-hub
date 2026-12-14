"""Fremdbestand: Objekte auf NPM/Pi-hole, die nicht zum Hub gehören.

„Nicht im Hub“ heißt: von keinem Mapping beansprucht *und* kein Eintrag
mit diesem Namen. Trägt ein unverknüpftes Objekt den Namen eines
Eintrags, ist es kein Fremdbestand, sondern ein Fall für die Prüfung am
Eintrag (`existence.py`) und wird hier nicht zum Löschen angeboten.

Lesen ist frei, Löschen geschieht nur ausdrücklich und prüft jedes
Objekt vor dem Löschen erneut.
"""
from __future__ import annotations

from typing import Optional

from app import audit, models
from app.targets import AdapterError, RemoteObject, build_adapter


def _names(obj: RemoteObject) -> set[str]:
    return {obj.name, *obj.aliases}


def _summary(obj: RemoteObject) -> str:
    f = obj.fields
    if f.get("forward_host"):
        return f"{f.get('forward_scheme') or 'http'}://{f['forward_host']}:{f.get('forward_port')}"
    return str(f.get("ip") or "")


def scan() -> list[dict]:
    """Je aktivem Ziel: nicht verwaltete Objekte, getrennt in unbekannte
    (löschbar) und solche, deren Name ein Eintrag trägt."""
    entries_by_name = {e["name"]: e for e in models.list_entries() if not e.get("external")}
    result = []
    for target in models.list_targets(enabled_only=True):
        mapped = {m["remote_id"] for m in models.list_mappings(target_id=target["id"])}
        group = {"target": target, "unknown": [], "name_known": [], "error": None, "total": 0}
        adapter = build_adapter(target)
        try:
            objects = adapter.list_state()
        except AdapterError as exc:
            group["error"] = str(exc)
            objects = []
        finally:
            adapter.close()
        group["total"] = len(objects)
        for obj in objects:
            if obj.remote_id in mapped:
                continue
            known = next((entries_by_name[n] for n in _names(obj) if n in entries_by_name), None)
            row = {
                "remote_id": obj.remote_id,
                "name": obj.name,
                "more_names": [n for n in obj.aliases if n != obj.name],
                "summary": _summary(obj),
                "entry_id": known["id"] if known else None,
                "entry_name": known["name"] if known else None,
            }
            group["name_known" if known else "unknown"].append(row)
        result.append(group)
    return result


def delete(selected: list[tuple[int, str]], actor: Optional[str] = None) -> dict:
    """Löscht die gewählten Objekte `(target_id, remote_id)` auf ihren
    Zielen. Jedes Objekt wird vorher neu gelesen und nur gelöscht, wenn es
    noch existiert und weiterhin nicht zum Hub gehört — die Liste im
    Formular kann veraltet sein.
    """
    entry_names = {e["name"] for e in models.list_entries() if not e.get("external")}
    by_target: dict[int, list[str]] = {}
    for target_id, remote_id in selected:
        by_target.setdefault(target_id, []).append(remote_id)

    deleted, skipped, errors = [], [], []
    for target_id, remote_ids in by_target.items():
        target = models.get_target(target_id)
        if not target:
            skipped.extend(remote_ids)
            continue
        mapped = {m["remote_id"] for m in models.list_mappings(target_id=target_id)}
        adapter = build_adapter(target)
        try:
            current = {o.remote_id: o for o in adapter.list_state()}
            for remote_id in remote_ids:
                obj = current.get(remote_id)
                if obj is None or remote_id in mapped or _names(obj) & entry_names:
                    skipped.append(remote_id)
                    continue
                try:
                    adapter.delete(remote_id)
                except AdapterError as exc:
                    errors.append(f"{target['label']}: {obj.name}: {exc}")
                    continue
                deleted.append(obj.name)
                # Alles Nötige, um das Objekt bei Bedarf von Hand neu anzulegen.
                audit.log("sync", "fremdobjekt_geloescht", actor=actor, ziel=target["label"],
                          name=obj.name, remote_id=remote_id, werte=obj.fields)
        except AdapterError as exc:
            errors.append(f"{target['label']}: {exc}")
        finally:
            adapter.close()
    return {"deleted": deleted, "skipped": skipped, "errors": errors}
