"""Der Abgleichlauf (Abschnitt 5 des Plans).

Ablauf: Einträge und Ziele laden, je Ziel Ist- gegen Sollzustand
vergleichen, Aktionen planen, Abbruchschwelle gegen den *gesamten* Plan
prüfen, erst dann schreiben. Jedes Ziel wird für sich behandelt — ein
nicht erreichbares Ziel blockiert die anderen nicht.
"""
from __future__ import annotations

import threading
from typing import Optional

from app import audit, models, notify, progress, settings
from app.targets import AdapterError, NoCertificateError, RemoteObject, TargetAdapter, build_adapter

_run_lock = threading.Lock()


class _TargetPlan:
    def __init__(self, target: dict, adapter: TargetAdapter):
        self.target = target
        self.adapter = adapter
        self.read_error: Optional[str] = None
        self.to_create: list[dict] = []
        self.to_update: list[tuple[dict, str]] = []
        self.to_delete: list[tuple[int, str]] = []
        self.unmanaged: list[RemoteObject] = []


def _build_plan(target: dict, entries: list[dict], only_entry_id: Optional[int] = None) -> _TargetPlan:
    progress.phase(f"Ziel „{target['label']}“: vorhandene Einträge lesen")
    adapter = build_adapter(target)
    plan = _TargetPlan(target, adapter)
    try:
        remote_objects = adapter.list_state()
    except AdapterError as exc:
        plan.read_error = str(exc)
        progress.fail(str(exc))
        return plan

    remote_by_id = {o.remote_id: o for o in remote_objects}
    existing_mappings = {m["entry_id"]: m for m in models.list_mappings(target_id=target["id"])}
    desired_entries = [
        e for e in entries
        # Externe Einträge (fremde Domains, Hosts außerhalb) gehören nie in NPM/Pi-hole.
        if e["enabled"] and not e.get("external") and adapter.applies_to(e)
        and not models.is_excluded(e["id"], target["id"])
    ]
    if only_entry_id is not None:   # nur dieser Eintrag: alles andere bleibt, wie es ist
        desired_entries = [e for e in desired_entries if e["id"] == only_entry_id]
        existing_mappings = {k: m for k, m in existing_mappings.items() if k == only_entry_id}
    desired_ids = {e["id"] for e in desired_entries}
    claimed_remote_ids: set[str] = set()

    for e in desired_entries:
        mapping = existing_mappings.get(e["id"])
        if mapping and mapping["remote_id"] in remote_by_id:
            current = remote_by_id[mapping["remote_id"]]
            claimed_remote_ids.add(mapping["remote_id"])
            if adapter.needs_update(e, current):
                plan.to_update.append((e, mapping["remote_id"]))
        else:
            plan.to_create.append(e)

    for entry_id, mapping in existing_mappings.items():
        if entry_id not in desired_ids:
            plan.to_delete.append((entry_id, mapping["remote_id"]))
            claimed_remote_ids.add(mapping["remote_id"])

    # Fremdes nur bei einem vollen Lauf melden — bei einem einzelnen Eintrag wäre sonst alles „fremd“.
    plan.unmanaged = [] if only_entry_id is not None else [o for o in remote_objects if o.remote_id not in claimed_remote_ids]
    return plan


def run(trigger: str, dry_run: Optional[bool] = None, only_target_id: Optional[int] = None,
        only_entry_id: Optional[int] = None) -> dict:
    """Führt einen Abgleichlauf aus. `dry_run=None` verwendet die
    Einstellung, `only_target_id` beschränkt den Lauf auf ein Ziel (für
    den Probelauf beim Anlegen eines neuen Ziels), `only_entry_id` auf
    einen Eintrag („Speichern & abgleichen“ im Eintragsformular) — dann
    gilt die Abbruchschwelle nicht, es geht ja nur um diesen einen.
    """
    with _run_lock:
        if models.any_run_active():
            audit.log("sync", "lauf_uebersprungen", grund="ein Lauf ist bereits aktiv")
            return {"status": "skipped"}
        run_dry_run = settings.get_bool("dry_run") if dry_run is None else dry_run
        run_id = models.create_run(trigger, run_dry_run)

    audit.log("sync", "lauf_gestartet", auslöser=trigger, trockenlauf=run_dry_run, run_id=run_id,
              **({"eintrag": only_entry_id} if only_entry_id is not None else {}))

    entries = models.list_entries()
    targets = models.list_targets(enabled_only=True)
    if only_target_id is not None:
        targets = [t for t in targets if t["id"] == only_target_id]

    total_mappings_before = models.count_mappings()
    if not targets:
        progress.note("Kein aktives Ziel — nichts abzugleichen", state="error")
    plans = [_build_plan(t, entries, only_entry_id) for t in targets]

    total_planned_deletions = sum(len(p.to_delete) for p in plans)
    threshold = settings.get_float("abort_threshold")
    if only_entry_id is None and total_mappings_before > 0 and (total_planned_deletions / total_mappings_before) > threshold:
        reason = (
            f"{total_planned_deletions} von {total_mappings_before} Mappings würden "
            f"gelöscht (Schwelle {threshold:.0%})"
        )
        for p in plans:
            p.adapter.close()
        models.finish_run(run_id, "aborted", {"reason": reason})
        audit.log("sync", "lauf_abgebrochen", grund=reason, run_id=run_id)
        return {"status": "aborted", "reason": reason, "run_id": run_id}

    counters = {"created": 0, "updated": 0, "deleted": 0, "skipped_no_cert": 0, "unmanaged": 0, "errors": 0}
    any_error = False

    for plan in plans:
        target = plan.target
        adapter = plan.adapter
        changes = len(plan.to_create) + len(plan.to_update) + len(plan.to_delete)
        if not plan.read_error:
            progress.phase(f"Ziel „{target['label']}“: " + ("nichts zu ändern" if not changes else
                           (f"{changes} Änderungen " + ("nur anzeigen (Trockenlauf)" if run_dry_run else "schreiben"))),
                           f"{len(plan.to_create)} anlegen · {len(plan.to_update)} ändern · {len(plan.to_delete)} löschen")

        if plan.read_error:
            any_error = True
            counters["errors"] += 1
            models.add_action(run_id, "read", "error", plan.read_error, target_id=target["id"])
            audit.log("sync", "ziel_nicht_lesbar", ziel=target["label"], fehler=plan.read_error, run_id=run_id)
            adapter.close()
            continue

        for e in plan.to_create:
            if run_dry_run:
                models.add_action(run_id, "create", "dry_run", e["name"], target_id=target["id"], entry_id=e["id"])
                continue
            try:
                remote_id = adapter.create(e)
                models.upsert_mapping(e["id"], target["id"], remote_id)
                models.add_action(run_id, "create", "ok", e["name"], target_id=target["id"], entry_id=e["id"])
                counters["created"] += 1
            except NoCertificateError as exc:
                counters["skipped_no_cert"] += 1
                models.add_action(run_id, "create", "warning", str(exc), target_id=target["id"], entry_id=e["id"])
                audit.log("sync", "kein_zertifikat", ziel=target["label"], eintrag=e["name"], run_id=run_id)
            except AdapterError as exc:
                any_error = True
                counters["errors"] += 1
                models.add_action(run_id, "create", "error", str(exc), target_id=target["id"], entry_id=e["id"])

        for e, remote_id in plan.to_update:
            if run_dry_run:
                models.add_action(run_id, "update", "dry_run", e["name"], target_id=target["id"], entry_id=e["id"])
                continue
            try:
                new_remote_id = adapter.update(e, remote_id)
                models.upsert_mapping(e["id"], target["id"], new_remote_id)
                models.add_action(run_id, "update", "ok", e["name"], target_id=target["id"], entry_id=e["id"])
                counters["updated"] += 1
            except NoCertificateError as exc:
                counters["skipped_no_cert"] += 1
                models.add_action(run_id, "update", "warning", str(exc), target_id=target["id"], entry_id=e["id"])
                audit.log("sync", "kein_zertifikat", ziel=target["label"], eintrag=e["name"], run_id=run_id)
            except AdapterError as exc:
                any_error = True
                counters["errors"] += 1
                models.add_action(run_id, "update", "error", str(exc), target_id=target["id"], entry_id=e["id"])

        for entry_id, remote_id in plan.to_delete:
            if run_dry_run:
                models.add_action(run_id, "delete", "dry_run", remote_id, target_id=target["id"], entry_id=entry_id)
                continue
            try:
                adapter.delete(remote_id)
                models.delete_mapping(entry_id, target["id"])
                models.add_action(run_id, "delete", "ok", remote_id, target_id=target["id"], entry_id=entry_id)
                counters["deleted"] += 1
            except AdapterError as exc:
                any_error = True
                counters["errors"] += 1
                models.add_action(run_id, "delete", "error", str(exc), target_id=target["id"], entry_id=entry_id)

        for o in plan.unmanaged:
            counters["unmanaged"] += 1
            models.add_action(
                run_id, "unmanaged", "info", f"{o.name} ({o.remote_id})", target_id=target["id"]
            )

        adapter.close()

    status = "partial" if any_error else "success"
    models.finish_run(run_id, status, counters)
    audit.log("sync", "lauf_beendet", status=status, run_id=run_id, **counters)
    notify.changed()
    return {"status": status, "run_id": run_id, "counters": counters}


def remove_entry_everywhere(entry_id: int) -> None:
    """Entfernt einen Eintrag von allen Zielen, auf denen er verwaltet
    wird. Wird vor dem harten Löschen einer Entry-Zeile aufgerufen, weil
    `mappings` per ON DELETE CASCADE sonst mit der Zeile verschwindet und
    die Kenntnis über das Fernobjekt verloren ginge.
    """
    entry = models.get_entry(entry_id)
    if not entry:
        return
    for m in models.list_mappings(entry_id=entry_id):
        target = models.get_target(m["target_id"])
        if not target:
            models.delete_mapping(entry_id, m["target_id"])
            continue
        adapter = build_adapter(target)
        try:
            adapter.delete(m["remote_id"])
            audit.log("sync", "objekt_entfernt", ziel=target["label"], eintrag=entry["name"])
        except AdapterError as exc:
            audit.log(
                "sync", "objekt_entfernen_fehlgeschlagen",
                ziel=target["label"], eintrag=entry["name"], fehler=str(exc),
            )
        finally:
            adapter.close()
        models.delete_mapping(entry_id, m["target_id"])
