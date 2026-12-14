"""iOS-Widgets über die App Scriptable.

Ein Widget wird im Browser gestaltet (Größe, Bereiche, Bausteine, Farben) und als fertiges
Skript kopiert. Das Skript ist allgemein gehalten: Es ruft `/api/widget` mit seinem Token ab
und zeichnet, was der Hub schickt — fertige Blöcke und Farben. Änderungen im Editor kommen
deshalb beim nächsten Abruf an, ohne das Skript neu zu kopieren.

    Editor (Layout)  →  layout_blocks()  →  Blöcke  →  Skript zeichnet sie

Gelesen wird nur, was der Hub ohnehin weiß (Übersicht und Handlungsbedarf). Die Zahl der
offenen Punkte ist dieselbe wie auf der Seite „Handlungsbedarf“; ist das Widget auf Bereiche
beschränkt, zählen nur deren Maschinen und Dienste.

Zugriff: je Widget ein eigenes Token. In der Datenbank liegt nur dessen Hash, das Token
selbst steht einmalig im Skript. Es kann nichts außer diesem einen Abruf.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from app import attention, models

TEMPLATES = ("status", "issues", "areas")
TEMPLATE_INFO = {
    "status": {"title": "Status auf einen Blick",
               "text": "Was offen ist, dazu Erreichbarkeit, Updates und Backup."},
    "issues": {"title": "Handlungsbedarf", "text": "Die offenen Punkte, das Dringendste zuerst."},
    "areas": {"title": "Alle Bereiche", "text": "Je Bereich eine Zeile mit seinem Zustand, darüber der Gesamtstatus."},
}
TEMPLATE_SIZES = {"status": "small", "issues": "medium", "areas": "medium"}

SIZES = ("small", "medium", "large", "lockRect", "lockCircle", "lockInline")
SIZE_LABELS = {"small": "Klein", "medium": "Mittel", "large": "Groß", "lockRect": "Sperrbildschirm",
               "lockCircle": "Rund", "lockInline": "Zeile"}

ITEM_KINDS = ("title", "status", "health", "reach", "updates", "backup", "inventory", "topIssue", "issues",
              "areas", "lastRun", "spacer")
ITEM_LABELS = {
    "title": "Überschrift",
    "status": "Gesamtstatus (groß)",
    "health": "Fortschrittsbalken (Anteil in Ordnung)",
    "reach": "Erreichbarkeit",
    "updates": "Updates",
    "backup": "Backup",
    "inventory": "Maschinen und Dienste",
    "topIssue": "Dringendster Punkt",
    "issues": "Offene Punkte (Liste)",
    "areas": "Bereiche (je Zeile)",
    "lastRun": "Letzter Abgleich",
    "spacer": "Abstand",
}
ISSUE_COUNTS = (1, 2, 3, 4, 5, 6, 8, 10, 12)
MAX_ITEMS = 12
MAX_AREAS = 40

TEMPLATE_LAYOUTS: dict[str, list[dict]] = {
    "status": [{"kind": "title", "text": ""}, {"kind": "status"}, {"kind": "health"}, {"kind": "spacer"},
               {"kind": "reach"}, {"kind": "updates"}, {"kind": "backup"}, {"kind": "issues", "count": 6}],
    "issues": [{"kind": "title", "text": "Handlungsbedarf"}, {"kind": "issues", "count": 12}],
    "areas": [{"kind": "title", "text": "Bereiche"}, {"kind": "status"}, {"kind": "spacer"}, {"kind": "areas"}],
}
BLANK_LAYOUT = [{"kind": "title", "text": ""}, {"kind": "status"}]

APPEARANCES = {"system": "Wie iPhone", "light": "Immer hell", "dark": "Immer dunkel"}
BACKGROUNDS = {"default": "Standard", "gradient": "Verlauf", "mono": "Schwarz/Weiß"}
FONT_SIZES = {"small": "Klein", "normal": "Normal", "large": "Groß"}
# Akzentfarben: die Systemfarben von iOS als (Name, hell, dunkel). „state“ folgt dem Zustand.
COLORS = {
    "blue": ("Blau", "#007aff", "#0a84ff"), "green": ("Grün", "#34c759", "#30d158"),
    "teal": ("Türkis", "#30b0c7", "#40c8e0"), "indigo": ("Indigo", "#5856d6", "#5e5ce6"),
    "purple": ("Lila", "#af52de", "#bf5af2"), "pink": ("Pink", "#ff2d55", "#ff375f"),
    "red": ("Rot", "#ff3b30", "#ff453a"), "orange": ("Orange", "#ff9500", "#ff9f0a"),
    "brown": ("Braun", "#a2845e", "#ac8e68"), "gray": ("Grau", "#8e8e93", "#98989d"),
}
STATE_COLOR = {"ok": "green", "warn": "orange", "error": "red"}
DEFAULT_STYLE = {"appearance": "system", "accent": "state", "background": "default", "fontSize": "normal"}

# Platz je Größe in Zeilen (Überschrift und Zeile 1, große Zahl 2, Balken ½)
CAPACITY = {"small": 6, "medium": 6, "large": 14, "lockRect": 3, "lockCircle": 2, "lockInline": 1}
COST = {"title": 1, "big": 2, "row": 1, "bar": 0.5, "spacer": 0}

RUN_WORDS = {"success": ("ok", "green"), "partial": ("mit Fehlern", "orange"), "aborted": ("abgebrochen", "red"),
             "failed": ("fehlgeschlagen", "red"), "error": ("fehlgeschlagen", "red"), "running": ("läuft", "sub"),
             "skipped": ("übersprungen", "sub")}

# Liefert (Daten der Übersicht, Erreichbarkeit verlässlich?) — von main.py gesetzt.
overview_provider: Optional[Callable[[], tuple[dict, bool]]] = None


class WidgetError(Exception):
    pass


def is_lock(size: str) -> bool:
    return size.startswith("lock")


# --- Layout aus dem Editor ----------------------------------------------------------

def parse_layout(value: Any) -> Optional[dict]:
    """Prüft ein Layout aus dem Editor. Unbekannte Bausteine machen es ungültig (None),
    unbekannte Gestaltungswerte fallen auf die Vorgabe zurück."""
    if not isinstance(value, dict) or not isinstance(value.get("items"), list) or len(value["items"]) > MAX_ITEMS:
        return None
    items: list[dict] = []
    for raw in value["items"]:
        kind = raw.get("kind") if isinstance(raw, dict) else None
        if kind not in ITEM_KINDS:
            return None
        if kind == "title":
            text = raw.get("text")
            items.append({"kind": kind, "text": text.strip()[:40] if isinstance(text, str) else ""})
        elif kind == "issues":
            count = raw.get("count")
            ok = isinstance(count, int) and not isinstance(count, bool)
            items.append({"kind": kind, "count": min(12, max(1, count)) if ok else 3})
        else:
            items.append({"kind": kind})
    raw_style = value.get("style") if isinstance(value.get("style"), dict) else {}

    def pick(key: str, allowed) -> str:
        return raw_style[key] if isinstance(raw_style.get(key), str) and raw_style[key] in allowed else DEFAULT_STYLE[key]

    return {"items": items, "style": {
        "appearance": pick("appearance", APPEARANCES), "accent": pick("accent", ("state", *COLORS)),
        "background": pick("background", BACKGROUNDS), "fontSize": pick("fontSize", FONT_SIZES)}}


def layout_of(widget: dict) -> dict:
    """Das Layout, das ein Widget zeigt: sein eigenes oder das seiner Vorlage."""
    if widget.get("layout"):
        return widget["layout"]
    template = widget.get("template") if widget.get("template") in TEMPLATES else "status"
    return {"items": [dict(i) for i in TEMPLATE_LAYOUTS[template]], "style": dict(DEFAULT_STYLE)}


def clean_name(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:40]


def clean_areas(values: Any) -> list[str]:
    out: list[str] = []
    for v in values or []:
        v = str(v).strip()[:120]
        if v and v not in out:
            out.append(v)
    return out[:MAX_AREAS]


# --- Daten ----------------------------------------------------------------------------

def _brief(item: dict) -> str:
    """Der Grund eines offenen Punkts in zwei, drei Worten — die Zeile im Widget ist schmal."""
    group, reason = item["group"], item["reason"] or ""
    if group == "offline":
        return "offline"
    if group == "backup":
        return "Backup-Fehler" if item["state"] == "error" else "Backup-Warnung"
    if group == "setup":
        return "Einrichtung"
    text = re.split(r",|:| · ", reason)[0].strip()
    text = text.replace("Ansible-Lauf ", "").replace(" verfügbar", "").replace(" beendet", "")
    return text[:24] or "offen"


def _worst(states: list[str]) -> str:
    return "error" if "error" in states else ("warn" if "warn" in states else "ok")


def _clock(iso: Optional[str]) -> str:
    """Zeitstempel aus der DB als Ortszeit: heute „14:05“, sonst „24.11. 14:05“."""
    try:
        at = datetime.fromisoformat(iso).astimezone()
    except (TypeError, ValueError):
        return ""
    return at.strftime("%H:%M" if at.date() == datetime.now().astimezone().date() else "%d.%m. %H:%M")


def areas_of(overview: dict) -> list[dict]:
    """Die Bereiche der Übersicht zur Auswahl im Editor."""
    return [{"id": g["id"], "label": g["label"], "sub": g.get("sub") or ""} for g in overview.get("groups") or []]


def collect(overview: dict, areas: Optional[list[str]] = None, reliable: bool = True) -> dict:
    """Alles, was die Bausteine zeigen können — beschränkt auf die gewählten Bereiche
    (keiner gewählt = alle). `reliable` ist falsch, wenn Uptime Kuma gerade nicht antwortet."""
    chosen = set(areas or [])
    groups = [g for g in overview.get("groups") or [] if not chosen or g["id"] in chosen]
    short: dict[str, str] = {}
    area_of: dict[str, int] = {}
    area_rows: list[dict] = []
    machines: list[dict] = []
    services: list[dict] = []
    for n, g in enumerate(groups):
        own_machines = [m for m in g["machines"] if m["id"] and m["enabled"]]
        own_services = [s for m in g["machines"] for s in m["services"] if s["enabled"]]
        machines += own_machines
        services += own_services
        for thing in own_machines + own_services:
            short[thing["name"]] = thing["short"]
            area_of[thing["name"]] = n
        area_rows.append({"label": g["label"], "open": 0, "states": [], "things": len(own_machines) + len(own_services)})
    issues: list[dict] = []
    for item in attention.collect({"groups": groups}):
        if item["group"] in ("runs", "setup"):
            if chosen:   # Abläufe und Einrichtung gehören zu keinem Bereich — nur im Widget über alles
                continue
        elif item["title"] in area_of:
            row = area_rows[area_of[item["title"]]]
            row["open"] += 1
            row["states"].append(item["state"])
        issues.append(item)
    for row in area_rows:
        row["state"] = _worst(row.pop("states"))
    order = {gid: n for n, (gid, _, _) in enumerate(attention.GROUPS)}
    issues.sort(key=lambda i: (i["state"] != "error", order.get(i["group"], 9), i["title"].lower()))

    things = machines + services
    affected = {i["title"] for i in issues if i["title"] in short}
    backups = [m["backup"]["state"] for m in machines if m.get("backup")]
    runs = models.list_runs(limit=1)
    return {
        "areas": area_rows,
        "single": groups[0]["label"] if chosen and len(groups) == 1 else None,
        "machines": len(machines), "services": len(services),
        "reliable": reliable,
        "monitored": sum(1 for t in things if t["reach"] is not None),
        "online": sum(1 for t in things if t["reach"] == "ok"),
        "offline": sum(1 for t in things if t["reach"] == "error"),
        "updates": sum(1 for t in things if t["has_update"]),
        "backup": {s: backups.count(s) for s in ("ok", "warn", "error")},
        "issues": [{"name": short.get(i["title"], i["title"]), "brief": _brief(i), "state": i["state"]} for i in issues],
        "state": _worst([i["state"] for i in issues]),
        "healthy": 1 - len(affected) / len(things) if things else 1.0,
        "last_run": {"status": runs[0]["status"], "at": runs[0]["finished_at"] or runs[0]["started_at"]} if runs else None,
    }


# --- Blöcke -----------------------------------------------------------------------------

def _row(label: str, value: str = "", color: Optional[str] = None) -> dict:
    block = {"type": "row", "label": label, "value": value}
    if color:
        block["color"] = color
    return block


def layout_blocks(items: list[dict], size: str, d: dict) -> list[dict]:
    """Die Blöcke eines Layouts für die Daten; was nicht in die Größe passt, fällt unten weg."""
    out: list[dict] = []
    room = float(CAPACITY[size])
    # Zustand färbt Zahl und Balken: Fehler rot, Warnung orange, sonst die Akzentfarbe
    tone = {"error": "red", "warn": "orange"}.get(d["state"], "accent")
    issue_color = {"error": "red", "warn": "orange"}

    def add(block: dict) -> bool:
        nonlocal room
        cost = COST[block["type"]]
        if cost > room:
            return False
        room -= cost
        out.append(block)
        return True

    for item in items:
        kind = item["kind"]
        if kind == "title":
            add({"type": "title", "text": item.get("text") or d["single"] or "Homelab Hub"})
        elif kind == "status":
            n = len(d["issues"])
            add({"type": "big", "value": f"{n} offen" if n else "Alles ok", "color": tone})
        elif kind == "health":
            add({"type": "bar", "value": round(max(0.0, min(1.0, d["healthy"])), 3), "color": tone})
        elif kind == "reach":
            if not d["reliable"]:
                add(_row("Erreichbar", "unbekannt", "sub"))
            elif not d["monitored"]:
                add(_row("Erreichbar", "—", "sub"))
            else:
                add(_row("Erreichbar", f"{d['online']} / {d['monitored']}", "red" if d["offline"] else "green"))
        elif kind == "updates":
            add(_row("Updates", str(d["updates"]), "orange") if d["updates"] else _row("Updates", "keine", "green"))
        elif kind == "backup":
            b = d["backup"]
            rated = b["ok"] + b["warn"] + b["error"]
            if not rated:
                add(_row("Backup", "—", "sub"))
            else:
                add(_row("Backup", f"{b['ok']} / {rated}", "red" if b["error"] else ("orange" if b["warn"] else "green")))
        elif kind == "inventory":
            add(_row("Maschinen · Dienste", f"{d['machines']} · {d['services']}"))
        elif kind == "topIssue":
            top = d["issues"][0] if d["issues"] else None
            add(_row(f"Dringend: {top['name']}", top["brief"], issue_color[top["state"]]) if top else _row("Nichts offen"))
        elif kind == "issues":
            rows = d["issues"][:item.get("count") or 3]
            if not rows:
                add(_row("Nichts offen"))
            for i in rows:
                if not add(_row(i["name"], i["brief"], issue_color[i["state"]])):
                    break
        elif kind == "areas":
            for a in d["areas"]:
                value, color = (f"{a['open']} offen", issue_color[a["state"]]) if a["open"] else (
                    ("ok", "green") if a["things"] else ("leer", "sub"))
                if not add(_row(a["label"], value, color)):
                    break
        elif kind == "lastRun":
            run = d["last_run"]
            if not run:
                add(_row("Abgleich", "noch keiner", "sub"))
            else:
                word, color = RUN_WORDS.get(run["status"], (str(run["status"]), "sub"))
                add(_row(f"Abgleich {_clock(run['at'])}".strip(), word, color))
        elif kind == "spacer":
            add({"type": "spacer"})
    return out


def lock_content(items: list[dict], size: str, d: dict) -> dict:
    """Die Fassung für den Sperrbildschirm: dieselben Bausteine als kurze Zeilen bzw. als Ring.
    {"lines": [...], "gauge": {"value": 0..1, "label": "3"} oder None}"""
    n = len(d["issues"])
    if size == "lockCircle":
        return {"lines": [], "gauge": {"value": round(max(0.0, min(1.0, d["healthy"])), 3), "label": str(n) if n else "ok"}}
    if size == "lockInline":
        name = d["single"] or "Homelab"
        text = f"{name}: {n} offen" + (f" · {d['offline']} offline" if d["offline"] else "") if n else f"{name}: alles ok"
        return {"lines": [text], "gauge": None}
    lines = []
    for b in layout_blocks(items, "large", d):
        if b["type"] == "title":
            lines.append(b["text"])
        elif b["type"] == "big":
            lines.append(b["value"])
        elif b["type"] == "row":
            lines.append(f"{b['label']} {b['value']}".strip())
    return {"lines": lines[:3], "gauge": None}


# --- Farben -----------------------------------------------------------------------------

def _darken(color: str, factor: float) -> str:
    n = int(color[1:], 16)
    return "#" + "".join(f"{round(((n >> shift) & 255) * factor):02x}" for shift in (16, 8, 0))


def palette(style: dict, state: str = "ok") -> dict:
    """Farben des Widgets als Paare [hell, dunkel]. „Immer hell/dunkel“ setzt beide gleich."""
    name = style["accent"] if style["accent"] in COLORS else STATE_COLOR.get(state, "green")
    _, light, dark = COLORS[name]
    mono = style["background"] == "mono"
    p: dict[str, Any] = {
        "bg": ["#ffffff", "#000000"] if mono else ["#ffffff", "#1c1c1e"],
        "gradient": None,
        "text": ["#000000", "#ffffff"], "sub": ["#6c6c70", "#98989f"], "track": ["#e5e5ea", "#3a3a3c"],
        "accent": ["#000000", "#ffffff"] if mono else [light, dark],
        "red": ["#ff3b30", "#ff453a"], "orange": ["#ff9500", "#ff9f0a"], "green": ["#34c759", "#30d158"],
        "scale": {"small": 0.85, "large": 1.2}.get(style["fontSize"], 1),
    }
    if style["background"] == "gradient":
        white = ["#ffffff", "#ffffff"]
        p.update(gradient=[[light, dark], [_darken(light, 0.65), _darken(dark, 0.55)]],
                 text=white, sub=["#f2f2f7", "#e5e5ea"], track=["#ffffff4d", "#ffffff4d"], accent=white,
                 red=["#ffd6d4", "#ffd6d4"], orange=["#ffe2b8", "#ffe2b8"], green=white)
    if style["appearance"] != "system":
        i = 0 if style["appearance"] == "light" else 1
        for key, value in p.items():
            if key == "gradient" and value:
                p[key] = [[pair[i], pair[i]] for pair in value]
            elif isinstance(value, list):
                p[key] = [value[i], value[i]]
    return p


# --- Antwort für das Skript und die Vorschau --------------------------------------------

def payload(widget: dict, overview: dict, reliable: bool = True) -> dict:
    """Was `/api/widget` schickt — dasselbe zeichnet die Vorschau im Editor."""
    layout = layout_of(widget)
    size = widget["size"] if widget.get("size") in SIZES else "small"
    data = collect(overview, widget.get("areas") or [], reliable)
    lock = is_lock(size)
    return {
        "name": widget.get("name") or "",
        "size": size,
        "generatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "appUrl": widget.get("origin") or None,
        "state": data["state"],
        "blocks": [] if lock else layout_blocks(layout["items"], size, data),
        "lock": lock_content(layout["items"], size, data) if lock else None,
        "style": palette(layout["style"], data["state"]),
    }


def current(widget: dict) -> dict:
    """`payload` mit dem aktuellen Stand des Hubs."""
    overview, reliable = overview_provider() if overview_provider else ({"groups": []}, True)
    return payload(widget, overview, reliable)


# --- Token, Anlegen, Ändern -------------------------------------------------------------

TOKEN_PATTERN = re.compile(r"^Bearer\s+([A-Za-z0-9_-]{20,100})$", re.IGNORECASE)
ORIGIN_PATTERN = re.compile(r"^https?://[A-Za-z0-9.\-_\[\]:]+$")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clean_origin(value: Any) -> Optional[str]:
    """Adresse des Hubs, wie der Browser sie kennt („https://hub.home.example“), sonst None."""
    value = str(value or "").strip().rstrip("/")
    return value if ORIGIN_PATTERN.match(value) and len(value) <= 200 else None


def _fields(name: str, size: str, areas: Any, layout: Any, fallback_name: str) -> dict:
    if size not in SIZES:
        raise WidgetError("Bitte eine Größe wählen.")
    parsed = None
    if layout is not None:
        parsed = parse_layout(layout)
        if parsed is None:
            raise WidgetError("Das Layout ist ungültig.")
    return {"name": clean_name(name) or fallback_name, "size": size, "areas": clean_areas(areas), "layout": parsed}


def create(template: str, size: str, areas: Any, origin: str, api_url: str, name: str = "",
           layout: Any = None) -> tuple[int, str]:
    """Neues Widget mit eigenem Token. Gibt (Kennung, Skript) zurück — das Skript enthält
    das Token und lässt sich danach nicht mehr anzeigen, nur neu ausstellen."""
    if template not in TEMPLATES and template != "custom":
        raise WidgetError("Bitte eine Vorlage wählen.")
    if template == "custom" and layout is None:
        raise WidgetError("Das Layout ist ungültig.")
    fallback = "Eigenes Widget" if template == "custom" else TEMPLATE_INFO[template]["title"]
    fields = _fields(name, size, areas, layout if template == "custom" else None, fallback)
    token = secrets.token_urlsafe(32)
    widget_id = models.create_widget(template=template, origin=origin, token_hash=hash_token(token), **fields)
    return widget_id, script(api_url, token, widget_id, fields["name"])


def save(widget_id: int, name: str, size: str, areas: Any, layout: Any) -> dict:
    """Editor: Name, Größe, Bereiche, Layout. Das iPhone zeigt es beim nächsten Abruf."""
    widget = models.get_widget(widget_id)
    if not widget:
        raise WidgetError("Widget nicht gefunden.")
    if layout is None:
        raise WidgetError("Das Layout ist ungültig.")
    fields = _fields(name, size, areas, layout, widget["name"])
    models.update_widget(widget_id, **fields)
    return {**widget, **fields}


def renew(widget_id: int, origin: str, api_url: str) -> str:
    """Neues Token und Skript; das alte Skript bekommt danach nichts mehr."""
    widget = models.get_widget(widget_id)
    if not widget:
        raise WidgetError("Widget nicht gefunden.")
    token = secrets.token_urlsafe(32)
    models.update_widget(widget_id, token_hash=hash_token(token), origin=origin)
    return script(api_url, token, widget_id, widget["name"])


def by_bearer(header: Optional[str]) -> Optional[dict]:
    """Das Widget zum `Authorization`-Kopf, sonst None."""
    match = TOKEN_PATTERN.match((header or "").strip())
    return models.get_widget_by_token_hash(hash_token(match.group(1))) if match else None


# Frisch erzeugte Skripte: nach dem Anlegen wird umgeleitet, die Folgeseite holt das Skript
# genau einmal ab. So legt ein erneutes Laden der Seite kein zweites Widget an.
SCRIPT_KEEP_SECONDS = 600
_scripts: dict[str, tuple[float, int, str]] = {}


def keep_script(widget_id: int, text: str) -> str:
    now = time.time()
    for key in [k for k, (at, _, _) in _scripts.items() if now - at > SCRIPT_KEEP_SECONDS]:
        del _scripts[key]
    key = secrets.token_urlsafe(12)
    _scripts[key] = (now, widget_id, text)
    return key


def take_script(key: Optional[str], widget_id: int) -> Optional[str]:
    entry = _scripts.get(key or "")
    if not entry or entry[1] != widget_id:
        return None
    del _scripts[key]
    return entry[2] if time.time() - entry[0] <= SCRIPT_KEEP_SECONDS else None


def reset() -> None:
    _scripts.clear()


# --- Das Skript für Scriptable ----------------------------------------------------------

def script(api_url: str, token: str, widget_id: int, name: str) -> str:
    """Das Scriptable-Skript: lädt Blöcke und Farben vom Hub, merkt sich die letzten für unterwegs."""
    title = re.sub(r"[\r\n]+", " ", name)
    return (_SCRIPT
            .replace("__NAME__", title)
            .replace("__URL__", json.dumps(api_url))
            .replace("__TOKEN__", json.dumps(token))
            .replace("__CACHE__", json.dumps(f"homelab-hub-{widget_id}.json")))


_SCRIPT = r"""// Homelab Hub – Widget „__NAME__“
// Erstellt vom Homelab Hub. Layout und Daten kommen vom Server; dieses Skript enthält den Zugang.
const URL = __URL__;
const TOKEN = __TOKEN__;
const fm = FileManager.local();
const CACHE = fm.joinPath(fm.documentsDirectory(), __CACHE__);

// Farben und Schriftgröße kommen vom Server (Editor); das hier sind die Vorgaben.
const DEFAULTS = {
  text: ["#000000", "#ffffff"], sub: ["#6c6c70", "#98989f"], bg: ["#ffffff", "#1c1c1e"],
  track: ["#e5e5ea", "#3a3a3c"], red: ["#ff3b30", "#ff453a"], orange: ["#ff9500", "#ff9f0a"],
  green: ["#34c759", "#30d158"], accent: ["#34c759", "#30d158"]
};
function one(hex) {
  // "#rrggbb" oder "#rrggbbaa"
  return hex.length === 9 ? new Color(hex.slice(0, 7), parseInt(hex.slice(7), 16) / 255) : new Color(hex);
}
function pair(p) { return Color.dynamic(one(p[0]), one(p[1])); }
let C = {};
let SCALE = 1;
function palette(style) {
  const s = style || {};
  C = {};
  for (const k of Object.keys(DEFAULTS)) C[k] = pair(s[k] || DEFAULTS[k]);
  SCALE = s.scale || 1;
  return s;
}
palette(null);

async function load() {
  let revoked = false;
  try {
    const r = new Request(URL);
    r.headers = { Authorization: "Bearer " + TOKEN };
    r.timeoutInterval = 10;
    const d = await r.loadJSON();
    const status = r.response.statusCode;
    // Nur die Absage des Hubs selbst zählt als Widerruf – nicht die 401 eines Proxys davor.
    revoked = status === 401 && d && d.revoked === true;
    if (status !== 200) throw new Error((d && d.message) || "HTTP " + status);
    fm.writeString(CACHE, JSON.stringify(d));
    return { d, live: true };
  } catch (e) {
    if (revoked) {
      // Widget im Hub widerrufen: auch die gemerkten Werte nicht weiter zeigen
      if (fm.fileExists(CACHE)) fm.remove(CACHE);
      return { d: null, live: false, error: "Zugang widerrufen – im Hub ein neues Skript holen." };
    }
    if (fm.fileExists(CACHE)) return { d: JSON.parse(fm.readString(CACHE)), live: false };
    return { d: null, live: false, error: String(e) };
  }
}

function bar(value, color, width) {
  const dc = new DrawContext();
  dc.size = new Size(width, 6);
  dc.opaque = false;
  dc.respectScreenScale = true;
  const track = new Path();
  track.addRoundedRect(new Rect(0, 0, width, 6), 3, 3);
  dc.addPath(track);
  dc.setFillColor(C.track);
  dc.fillPath();
  const fill = new Path();
  fill.addRoundedRect(new Rect(0, 0, Math.max(6, width * value), 6), 3, 3);
  dc.addPath(fill);
  dc.setFillColor(C[color] || C.accent);
  dc.fillPath();
  return dc.getImage();
}

function ring(value, label) {
  // Ring des runden Sperrbildschirm-Widgets (aus Punkten gezeichnet; Scriptable kennt keine Bögen).
  const dc = new DrawContext();
  dc.size = new Size(60, 60);
  dc.opaque = false;
  dc.respectScreenScale = true;
  const arc = (from, to) => {
    const p = new Path();
    const pts = [];
    for (let a = from; a <= to; a += 0.05) pts.push(new Point(30 + 26 * Math.sin(a), 30 - 26 * Math.cos(a)));
    p.addLines(pts);
    return p;
  };
  dc.setLineWidth(5);
  dc.setStrokeColor(new Color("#ffffff", 0.3));
  dc.addPath(arc(0, Math.PI * 2));
  dc.strokePath();
  if (value > 0) {
    dc.setStrokeColor(Color.white());
    dc.addPath(arc(0, Math.PI * 2 * value));
    dc.strokePath();
  }
  dc.setTextColor(Color.white());
  dc.setFont(Font.boldRoundedSystemFont(label.length > 3 ? 13 : 16));
  dc.setTextAlignedCenter();
  dc.drawTextInRect(label, new Rect(0, 20, 60, 22));
  return dc.getImage();
}

function stamp(iso) {
  // Uhrzeit des Stands; liegt er nicht heute, mit Datum – sonst wirkt ein alter Stand frisch.
  const at = new Date(iso);
  const time = at.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
  if (at.toDateString() === new Date().toDateString()) return time;
  return at.toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit" }) + " " + time;
}

const { d, live, error } = await load();
const style = palette(d && d.style);
const size = (d && d.size) || config.widgetFamily || "small";
const w = new ListWidget();
const lock = d && d.lock;
if (lock) {
  // Sperrbildschirm: das System färbt das Widget ein, deshalb hier keine Farben.
  if (lock.gauge) {
    w.addAccessoryWidgetBackground = true;
    const img = w.addImage(ring(lock.gauge.value, lock.gauge.label));
    img.centerAlignImage();
  } else {
    lock.lines.forEach((line, i) => {
      const t = w.addText(line);
      t.font = i === 0 && lock.lines.length > 1 ? Font.semiboldSystemFont(13) : Font.systemFont(13);
      t.lineLimit = 1;
      t.minimumScaleFactor = 0.7;
    });
  }
  if (!live && !lock.gauge && size !== "lockInline") {
    const f = w.addText("offline · " + stamp(d.generatedAt));
    f.font = Font.systemFont(9);
  }
  if (d.appUrl) w.url = d.appUrl;
} else {
  if (style.gradient) {
    const g = new LinearGradient();
    g.colors = [pair(style.gradient[0]), pair(style.gradient[1])];
    g.locations = [0, 1];
    w.backgroundGradient = g;
  } else w.backgroundColor = C.bg;
  w.setPadding(12, 14, 12, 14);
  const width = size === "small" ? 130 : 300;
  if (!d) {
    const t = w.addText("Homelab Hub: keine Verbindung");
    t.textColor = C.red;
    t.font = Font.mediumSystemFont(12);
    const e = w.addText(error || "");
    e.textColor = C.sub;
    e.font = Font.systemFont(10);
  } else {
    for (const b of d.blocks) {
      if (b.type === "title") {
        const t = w.addText(b.text);
        t.font = Font.semiboldSystemFont(12 * SCALE);
        t.textColor = C.sub;
        t.lineLimit = 1;
      } else if (b.type === "big") {
        const t = w.addText(b.value);
        t.font = Font.boldRoundedSystemFont((size === "small" ? 24 : 28) * SCALE);
        t.textColor = C[b.color] || C.text;
        t.minimumScaleFactor = 0.5;
        t.lineLimit = 1;
      } else if (b.type === "row") {
        const s = w.addStack();
        s.centerAlignContent();
        const l = s.addText(b.label);
        l.font = Font.systemFont(12 * SCALE);
        l.textColor = C.sub;
        l.lineLimit = 1;
        s.addSpacer();
        const v = s.addText(b.value);
        v.font = Font.mediumSystemFont(12 * SCALE);
        v.textColor = C[b.color] || C.text;
        v.lineLimit = 1;
      } else if (b.type === "bar") {
        w.addSpacer(4);
        w.addImage(bar(b.value, b.color, width));
        w.addSpacer(4);
      } else if (b.type === "spacer") {
        w.addSpacer();
      }
    }
    w.addSpacer(4);
    const f = w.addText((live ? "" : "offline · ") + "Stand " + stamp(d.generatedAt));
    f.font = Font.systemFont(9);
    f.textColor = live ? C.sub : C.red;
    if (d.appUrl) w.url = d.appUrl;
  }
}
w.refreshAfterDate = new Date(Date.now() + 15 * 60 * 1000);
if (config.runsInWidget) Script.setWidget(w);
else if (size === "large") await w.presentLarge();
else if (size === "medium") await w.presentMedium();
else await w.presentSmall();
Script.complete();
"""
