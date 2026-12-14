"""Integration mit Dashy (https://github.com/lissy93/dashy), Stand 4.7.

Dashy wird über YAML-Dateien konfiguriert: `conf.yml` ist die Startseite,
weitere Seiten stehen unter `pages:` als eigene Dateien (z.B.
`home-lab.yml`), jede mit `sections` → `items`. Seit 2026 gibt es dafür
eine REST-API (docs/api.md, services/endpoints/api/), die **ausdrücklich
eingeschaltet** werden muss (`ENABLE_API=true`, sonst antwortet jede
/api-Anfrage mit 404). Anmeldung per `API_TOKEN` (Bearer) oder Dashys
eigener Basic Auth.

Wichtig aus dem Quelltext:

- **Keine eigenen Felder.** Das Schema verbietet unbekannte Schlüssel
  (`additionalProperties: false`), Schreibzugriffe auf conf.yml werden
  dagegen geprüft.
- **`id` taugt nicht als Markierung.** Dashys Oberfläche vergibt IDs beim
  Laden neu und entfernt sie beim Speichern (SectionHelpers.js
  `applyItemId`/`stripItemIds`). Homelab Hub erkennt „seine“ Einträge
  deshalb an der URL — das übersteht auch Änderungen von Hand in Dashy.
- **Jeder Schreibzugriff schreibt die ganze Datei neu** und legt vorher
  eine Sicherung an; YAML-Kommentare gehen dabei verloren. Homelab Hub
  bündelt deshalb jede Aktion in genau einen Schreibzugriff.
- Neue Seiten: `PUT /api/config/<neu>.yml` legt die Datei an, danach wird
  sie in `pages:` von conf.yml eingetragen.
"""
from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import quote, urlparse

import httpx
from app import progress

MAIN_FILE = "conf.yml"
_SAFE_FILE = re.compile(r"^[^\\/\0\r\n]+\.ya?ml$", re.I)


class DashyError(Exception):
    """Dashy war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class DashyAuthError(DashyError):
    """Token/Zugangsdaten abgelehnt."""


def _message(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("message", ""))
    except (ValueError, AttributeError):
        return resp.text[:200]


# --- Struktur lesen -------------------------------------------------------------

def page_file(path: str) -> Optional[str]:
    """Dateiname einer Seite aus `pages[].path`, wenn sie im Datenverzeichnis
    von Dashy liegt (nur dann über die API bearbeitbar); sonst None (z.B.
    eine entfernte URL)."""
    if not path or re.match(r"^[a-z]+://", path, re.I):
        return None
    base = path.replace("\\", "/").rstrip("/").split("/")[-1]
    return base if _SAFE_FILE.match(base) else None


def page_filename_for(name: str, existing: list[str]) -> str:
    """Freier Dateiname für eine neue Seite, z.B. „Home Lab“ → home-lab.yml."""
    trans = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower().translate(trans)).strip("-") or "seite"
    candidate, n = f"{slug}.yml", 2
    lowered = {f.lower() for f in existing}
    while candidate.lower() in lowered or candidate.lower() == MAIN_FILE:
        candidate, n = f"{slug}-{n}.yml", n + 1
    return candidate


def item_target(url: str) -> tuple[str, Optional[int]]:
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if not host:
        return "", None
    port = parsed.port or (443 if parsed.scheme == "https" else 80 if parsed.scheme == "http" else None)
    return host, port


def match_item(url: str, entries: list[dict]) -> Optional[dict]:
    """Homelab-Hub-Eintrag zu einem Dashy-Link: zuerst exakt über den
    Domainnamen, dann Dienst über Ziel-IP + Port, zuletzt Maschine über die
    IP (z.B. https://10.1.0.2:8006 → Proxmox-Host)."""
    host, port = item_target(url)
    if not host:
        return None
    for entry in entries:
        if entry["name"].lower() == host:
            return entry
    for entry in entries:
        if (entry["type"] == "service" and str(entry["target_address"]).lower() == host
                and entry.get("target_port") == port):
            return entry
    for entry in entries:
        if entry["type"] == "host" and str(entry["target_address"]).lower() == host:
            return entry
    return None


def default_title(name: str) -> str:
    """Kurzer Anzeigename aus einem Hostnamen: grafana.home.lan → Grafana."""
    labels = name.split(".") if name else [""]
    # Präfix-Ebenen für Maschinen (z.B. „host.grafana.home.lan“) überspringen.
    if len(labels) > 1 and labels[0] in ("host", "srv", "vm", "lxc"):
        labels = labels[1:]
    first = re.sub(r"^(host|srv)[-_]", "", labels[0])
    return first.replace("-", " ").replace("_", " ").title() or name


def build_item(title: str, url: str, icon: str = "favicon", description: str = "",
               status_check: bool = True, allow_insecure: bool = False, target: str = "newtab") -> dict:
    """Item im Dashy-Schema — nur dort erlaubte Felder."""
    item: dict[str, Any] = {"title": title, "url": url, "icon": icon, "target": target}
    if description:
        item["description"] = description
    if status_check:
        item["statusCheck"] = True
        if allow_insecure:
            item["statusCheckAllowInsecure"] = True
    return item


def icon_for(mode: str, name: str) -> str:
    """Icon je nach gewählter Quelle; `hl-<name>` = Dashboard Icons
    (walkxcode), passend für bekannte Homelab-Anwendungen."""
    if mode == "hl":
        short = re.sub(r"[^a-z0-9-]", "", default_title(name).lower().replace(" ", "-"))
        return f"hl-{short}" if short else "favicon"
    return mode if mode in ("favicon", "favicon-local", "generative") else "favicon"


# --- API-Client -------------------------------------------------------------------

class DashyClient:
    kind = "dashy"

    def __init__(self, row: dict, client: Optional[httpx.Client] = None):
        self.connection_id = row["id"]
        self.label = row["label"]
        self.url = row["url"].rstrip("/")
        self.verify_tls = bool(row["verify_tls"])
        self._row = row
        self._client = client or httpx.Client(base_url=self.url, verify=self.verify_tls, timeout=10.0,
                                              event_hooks=progress.http_hooks(self.label))

    def _decrypt(self, value: Optional[str]) -> str:
        from app import settings
        return settings.decrypt_for(value, DashyError, self.label)

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        token = self._decrypt(self._row.get("secret"))
        headers = {"Accept": "application/json"}
        auth = None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        elif self._row.get("username"):
            auth = (self._row["username"], self._decrypt(self._row.get("password")))
        try:
            resp = self._client.request(method, f"/api{path}", headers=headers, auth=auth, **kwargs)
        except httpx.HTTPError as exc:
            raise DashyError(f"{self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code in (401, 403):
            raise DashyAuthError(f"{self.label}: Zugriff verweigert ({_message(resp) or resp.status_code}) — "
                                 "API-Token bzw. Zugangsdaten prüfen; Schreiben braucht Admin-Rechte")
        if resp.status_code == 404 and "not enabled" in _message(resp).lower():
            raise DashyError(f"{self.label}: REST-API ist in Dashy nicht eingeschaltet — "
                             "Umgebungsvariable ENABLE_API=true setzen und Dashy neu starten")
        if resp.status_code >= 400:
            raise DashyError(f"{self.label}: {method} /api{path} -> {resp.status_code} {_message(resp)}")
        return resp

    @staticmethod
    def _f(filename: str) -> str:
        return quote(filename, safe="")

    def list_files(self) -> list[str]:
        return list(self._request("GET", "/config").json().get("files") or [])

    def get_config(self, filename: str = MAIN_FILE) -> dict:
        return self._request("GET", f"/config/{self._f(filename)}").json() or {}

    def put_config(self, filename: str, config: dict) -> None:
        self._request("PUT", f"/config/{self._f(filename)}", json=config)

    def put_key(self, filename: str, key: str, value: Any) -> None:
        self._request("PUT", f"/config/{self._f(filename)}/{key}", json=value)

    def add_section(self, filename: str, section: dict) -> None:
        self._request("POST", f"/config/{self._f(filename)}/sections", json=section)

    def patch_section(self, filename: str, index: int, fields: dict) -> None:
        self._request("PATCH", f"/config/{self._f(filename)}/sections/{index}", json=fields)

    def delete_item(self, filename: str, section_index: int, item_index: int) -> None:
        self._request("DELETE", f"/config/{self._f(filename)}/sections/{section_index}/items/{item_index}")

    # --- zusammengesetzte Vorgänge -------------------------------------------------

    def read_dashboard(self) -> dict:
        """Startseite + alle Seiten mit Sektionen und Items."""
        files = self.list_files()
        main = self.get_config(MAIN_FILE)
        pages = [{"name": (main.get("pageInfo") or {}).get("title") or "Startseite", "file": MAIN_FILE,
                  "path": MAIN_FILE, "editable": True, "sections": main.get("sections") or [], "error": None}]
        for page in main.get("pages") or []:
            filename = page_file(str(page.get("path") or ""))
            info = {"name": page.get("name") or page.get("path"), "file": filename, "path": page.get("path"),
                    "editable": bool(filename and filename in files), "sections": [], "error": None}
            if info["editable"]:
                try:
                    info["sections"] = self.get_config(filename).get("sections") or []
                except DashyError as exc:
                    info["error"] = str(exc)
                    info["editable"] = False
            else:
                info["error"] = ("liegt außerhalb von Dashys Datenverzeichnis — nur anzeigbar"
                                 if not filename else f"Datei {filename} nicht gefunden")
            pages.append(info)
        return {"files": files, "pages": pages, "title": (main.get("pageInfo") or {}).get("title")}

    def add_items(self, target: dict, items: list[dict]) -> str:
        """Fügt Items mit **einem** Schreibzugriff hinzu. `target`:
        {"mode": "section", "file", "index", "name"} | {"mode": "new_section",
        "file", "section"} | {"mode": "new_page", "page", "section"}.
        Liefert eine lesbare Zielangabe."""
        mode = target["mode"]
        if mode == "section":
            config = self.get_config(target["file"])
            sections = config.get("sections") or []
            index = int(target["index"])
            # Schutz gegen zwischenzeitliche Änderungen in Dashy: Name muss noch stimmen.
            if index >= len(sections) or sections[index].get("name") != target["name"]:
                raise DashyError(f"{self.label}: Sektion „{target['name']}“ hat sich in Dashy geändert — "
                                 "Seite neu laden und erneut versuchen")
            existing = sections[index].get("items") or []
            self.patch_section(target["file"], index, {"items": existing + items})
            return f"{target['file']} › {target['name']}"
        if mode == "new_section":
            self.add_section(target["file"], {"name": target["section"], "items": items})
            return f"{target['file']} › {target['section']} (neu)"
        if mode == "new_page":
            filename = page_filename_for(target["page"], self.list_files())
            self.put_config(filename, {"pageInfo": {"title": target["page"]},
                                       "sections": [{"name": target["section"], "items": items}]})
            pages = self.get_config(MAIN_FILE).get("pages") or []
            self.put_key(MAIN_FILE, "pages", pages + [{"name": target["page"], "path": filename}])
            return f"{target['page']} ({filename}, neu) › {target['section']}"
        raise ValueError(f"unbekanntes Ziel: {mode}")

    def _section_at(self, config: dict, index: int, name: Optional[str]) -> dict:
        """Sektion an `index` — nur wenn sie noch so heißt wie erwartet."""
        sections = config.get("sections") or []
        if index < 0 or index >= len(sections) or (name is not None and sections[index].get("name") != name):
            raise DashyError(f"{self.label}: Sektion „{name}“ hat sich in Dashy geändert — Seite neu laden")
        return sections[index]

    def _item_at(self, config: dict, section_index: int, item_index: int, url: str) -> dict:
        sections = config.get("sections") or []
        try:
            item = sections[section_index]["items"][item_index]
        except (IndexError, KeyError, TypeError):
            item = None
        if not item or (item.get("url") or "") != url:
            raise DashyError(f"{self.label}: Eintrag hat sich in Dashy geändert — Seite neu laden")
        return item

    def update_item(self, filename: str, section_index: int, item_index: int, url: str, fields: dict,
                    target: Optional[dict] = None) -> str:
        """Ändert ein Item und verschiebt es auf Wunsch in eine andere Sektion.
        `fields` überschreibt die Felder (None = Feld entfernen), alle übrigen
        Felder des Items bleiben erhalten. `target` wie bei `add_items`; None
        oder dieselbe Sektion = an Ort und Stelle. Innerhalb einer Datei ein
        Schreibzugriff, über Dateigrenzen zwei (erst hinzufügen, dann entfernen)."""
        config = self.get_config(filename)
        item = dict(self._item_at(config, section_index, item_index, url))
        for key, value in fields.items():
            if value is None:
                item.pop(key, None)
            else:
                item[key] = value
        sections = config["sections"]
        same_place = (target is None or (target.get("mode") == "section" and target.get("file") == filename
                                         and int(target.get("index", -1)) == section_index))
        if same_place:
            sections[section_index]["items"][item_index] = item
            self.put_config(filename, config)
            return f"{filename} › {sections[section_index].get('name')}"
        if target.get("mode") in ("section", "new_section") and target.get("file") == filename:
            if target["mode"] == "section":
                destination = self._section_at(config, int(target["index"]), target.get("name"))
                destination.setdefault("items", [])
            else:
                destination = {"name": target["section"], "items": []}
                sections.append(destination)
            del sections[section_index]["items"][item_index]
            destination["items"].append(item)
            self.put_config(filename, config)
            return f"{filename} › {destination.get('name')}"
        where = self.add_items(target, [item])
        self.remove_item(filename, section_index, item_index, url)
        return where

    def change_section(self, filename: str, index: int, name: str, action: str, fields: Optional[dict] = None) -> str:
        """Sektion bearbeiten (`edit`: name/icon/collapsed), verschieben
        (`up`/`down`) oder löschen (`delete`, samt Einträgen) — ein Schreibzugriff."""
        config = self.get_config(filename)
        section = self._section_at(config, index, name)
        sections = config["sections"]
        if action == "edit":
            fields = fields or {}
            if fields.get("name"):
                section["name"] = fields["name"]
            if "icon" in fields:
                if fields["icon"]:
                    section["icon"] = fields["icon"]
                else:
                    section.pop("icon", None)
            if "collapsed" in fields:
                display = dict(section.get("displayData") or {})
                if fields["collapsed"]:
                    display["collapsed"] = True
                else:
                    display.pop("collapsed", None)
                if display:
                    section["displayData"] = display
                else:
                    section.pop("displayData", None)
        elif action in ("up", "down"):
            other = index - 1 if action == "up" else index + 1
            if 0 <= other < len(sections):
                sections[index], sections[other] = sections[other], sections[index]
        elif action == "delete":
            del sections[index]
        else:
            raise ValueError(f"unbekannte Aktion: {action}")
        self.put_config(filename, config)
        return section.get("name") or name

    def set_descriptions(self, filename: str, descriptions: dict[tuple[int, int, str], str]) -> int:
        """Beschreibungen für mehrere Items einer Datei setzen — ein
        Schreibzugriff. Schlüssel: (Sektion, Item, URL); geändert wird nur,
        was noch an derselben Stelle steht und keine Beschreibung hat."""
        config = self.get_config(filename)
        changed = 0
        for (s_index, i_index, url), text in descriptions.items():
            try:
                item = self._item_at(config, s_index, i_index, url)
            except DashyError:
                continue
            if not item.get("description"):
                item["description"] = text
                changed += 1
        if changed:
            self.put_config(filename, config)
        return changed

    def remove_item(self, filename: str, section_index: int, item_index: int, url: str) -> None:
        """Entfernt ein Item — nur wenn an der Stelle noch dasselbe steht."""
        self._item_at(self.get_config(filename), section_index, item_index, url)
        self.delete_item(filename, section_index, item_index)


def build_dashy_client(row: dict) -> DashyClient:
    return DashyClient(row)
