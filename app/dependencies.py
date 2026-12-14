"""Abhängigkeiten: was ein Dienst oder eine Maschine braucht, um zu funktionieren.

Am Eintrag steht, was er **braucht** (Reiter „Abhängigkeiten“): die Fotosammlung
braucht ihre Datenbank und das NAS, alles braucht den DNS-Server. Daraus ergibt sich,
was **mit betroffen** ist, wenn etwas ausfällt — auch über mehrere Stufen. Ein Dienst
braucht außerdem immer die Maschine, auf der er läuft; das muss niemand eintragen.

Ausgewertet wird das in der Übersicht (`apply()`), aus der Handlungsbedarf,
Benachrichtigungen, Home Assistant und Widgets ihre Angaben nehmen:

- Was etwas Ausgefallenes braucht, bekommt den Hinweis „betroffen“ und zählt als
  Warnung — auch wenn es selbst gar nicht überwacht wird.
- Ist das Betroffene selbst nicht erreichbar, gilt der Ausfall dessen, was es braucht,
  als Ursache: gemeldet wird dann **die Ursache** mit „betrifft auch …“, nicht jede
  Folge einzeln.

Ein Kreis (A braucht B, B braucht A) lässt sich nicht eintragen.
"""
from __future__ import annotations

from typing import Optional

from app import models


def graph() -> dict[int, set[int]]:
    """Eintrag → was er (ausdrücklich) braucht."""
    needs: dict[int, set[int]] = {}
    for entry_id, needs_id in models.list_dependencies():
        needs.setdefault(entry_id, set()).add(needs_id)
    return needs


def _reach(start: int, edges: dict[int, set[int]]) -> set[int]:
    """Alles, was von `start` aus über `edges` erreichbar ist (ohne `start` selbst)."""
    seen: set[int] = set()
    todo = list(edges.get(start, ()))
    while todo:
        node = todo.pop()
        if node in seen or node == start:
            continue
        seen.add(node)
        todo.extend(edges.get(node, ()))
    return seen


def _reverse(edges: dict[int, set[int]]) -> dict[int, set[int]]:
    back: dict[int, set[int]] = {}
    for node, targets in edges.items():
        for target in targets:
            back.setdefault(target, set()).add(node)
    return back


def add(entry_id: int, needs_id: int) -> Optional[str]:
    """Trägt ein, dass `entry_id` `needs_id` braucht. Zurück: Fehlermeldung oder `None`."""
    if entry_id == needs_id:
        return "Ein Eintrag kann nicht von sich selbst abhängen."
    entry, needed = models.get_entry(entry_id), models.get_entry(needs_id)
    if not entry or not needed:
        return "Diesen Eintrag gibt es nicht (mehr)."
    if entry_id in _reach(needs_id, graph()):
        return f"Das ergäbe einen Kreis: {needed['name']} braucht (direkt oder über andere) schon {entry['name']}."
    models.add_dependency(entry_id, needs_id)
    return None


def remove(entry_id: int, needs_id: int) -> None:
    models.remove_dependency(entry_id, needs_id)


def _row(entry: dict) -> dict:
    return {"id": entry["id"], "name": entry["name"], "type": entry["type"],
            "kind": "Maschine" if entry["type"] == "host" else "Dienst", "enabled": bool(entry["enabled"])}


def view(entry: dict) -> dict:
    """Für den Reiter: was der Eintrag braucht, wer ihn braucht, was sich noch eintragen lässt."""
    entries = {e["id"]: e for e in models.list_entries()}
    needs = graph()
    back = _reverse(needs)
    own = needs.get(entry["id"], set())
    blocked = _reach(entry["id"], back) | own | {entry["id"]}     # wer den Eintrag schon braucht, ergäbe einen Kreis
    by_name = lambda e: e["name"].lower()   # noqa: E731
    return {
        "needs": sorted((_row(entries[i]) for i in own if i in entries), key=by_name),
        "needed_by": sorted((_row(entries[i]) for i in back.get(entry["id"], ()) if i in entries), key=by_name),
        "also": sorted((_row(entries[i]) for i in _reach(entry["id"], back) - back.get(entry["id"], set()) if i in entries),
                       key=by_name),
        "choices": sorted((_row(e) for i, e in entries.items() if i not in blocked), key=lambda r: (r["type"] != "host", r["name"].lower())),
    }


def link(entry: dict) -> dict:
    """Farbpunkt am Reiter (nur Datenbank)."""
    needs = graph()
    own, others = len(needs.get(entry["id"], ())), len(_reverse(needs).get(entry["id"], ()))
    if not own and not others:
        return {"state": "none", "title": "keine Abhängigkeiten eingetragen"}
    parts = ([f"braucht {own}"] if own else []) + ([f"gebraucht von {others}"] if others else [])
    return {"state": "ok", "title": " · ".join(parts)}


def apply(groups: list[dict], worst) -> None:
    """Trägt in die fertigen Ansichten der Übersicht ein, was wovon abhängt und was gerade
    mit betroffen ist: `needs`/`needed_by` (ausdrückliche Abhängigkeiten), `affected_by`
    (Ausgefallenes, das der Eintrag braucht) und `affects` (wer den ausgefallenen Eintrag
    braucht). Betroffenes wird zur Warnung. `worst` wählt den schlimmeren zweier Zustände."""
    needs = {k: set(v) for k, v in graph().items()}
    views: dict[int, dict] = {}
    for g in groups:
        for m in g["machines"]:
            if m["id"]:
                views[m["id"]] = m
            for s in m["services"]:
                views[s["id"]] = s
                if m["id"]:
                    needs.setdefault(s["id"], set()).add(m["id"])   # ein Dienst braucht seine Maschine
    explicit = graph()
    back_explicit = _reverse(explicit)

    def label(v: dict) -> dict:
        return {"id": v["id"], "name": v["name"], "short": v["short"]}

    for entry_id, v in views.items():
        v["needs"] = sorted((label(views[i]) for i in explicit.get(entry_id, ()) if i in views), key=lambda r: r["short"])
        v["needed_by"] = sorted((label(views[i]) for i in back_explicit.get(entry_id, ()) if i in views), key=lambda r: r["short"])
        v["affected_by"], v["affects"] = [], []

    down = {i for i, v in views.items() if v.get("reach") == "error" and v.get("enabled")}
    if not down:
        return
    back = _reverse(needs)
    for entry_id, v in views.items():
        if not v.get("enabled"):
            continue
        causes = sorted(_reach(entry_id, needs) & down, key=lambda i: views[i]["short"])
        if not causes:
            continue
        v["affected_by"] = [views[i]["short"] for i in causes]
        names = ", ".join(v["affected_by"])
        if entry_id in down:
            v["reasons"].append(f"Ursache: {names} nicht erreichbar")
        else:
            v["badges"].append({"label": "betroffen", "tone": "warning", "title": f"{names} nicht erreichbar"})
            v["reasons"].append(f"betroffen: {names} nicht erreichbar")
            v["state"] = worst([v["state"], "warn"])
    for entry_id in down:
        v = views[entry_id]
        v["affects"] = sorted(views[i]["short"] for i in _reach(entry_id, back) if views[i].get("enabled"))
        if v["affects"] and not v["affected_by"]:
            v["reasons"].append("betrifft auch: " + ", ".join(v["affects"]))
