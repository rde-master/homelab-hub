"""Neue Versionen eines Dienstes über sein GitHub-Repository.

Am Dienst steht, wo sein Quelltext liegt (`github_repo` in den Optionen,
„besitzer/name“), und welche Version als installiert gilt (`github_version`).
Der Hub fragt GitHub regelmäßig nach der neuesten Version jedes hinterlegten
Repositorys und meldet am Dienst „Update“, sobald sie neuer ist als die
installierte.

- **Was „neueste Version“ heißt:** das neueste Release (ohne Entwürfe und
  Vorabversionen, so wie GitHub es als „Latest“ zeigt). Veröffentlicht ein
  Projekt keine Releases, zählt der höchste Tag — Vorabversionen (rc, beta …)
  nur, wenn es keinen anderen gibt.
- **Was „installiert“ heißt:** Das kann der Hub nicht nachsehen. Beim ersten
  Abruf gilt deshalb die dann neueste Version als installiert; steht tatsächlich
  eine ältere da, trägt man sie am Dienst ein. Nach einem Update bestätigt ein
  Klick die neue Version („ist installiert“).
- **Abruf:** stündlich im Hintergrund (app/scheduler.py), je Repository aber nur,
  wenn sein Stand älter ist als `github_refresh_hours` — ein Neustart löst so
  keine Abfragewelle aus. Mehrere Dienste mit demselben Repository kosten eine
  Abfrage. Ohne Token erlaubt GitHub 60 Abfragen je Stunde und Adresse; ist das
  Limit erreicht, bricht der Lauf ab und setzt später fort. Ein Token (nur für
  private Repositories oder sehr viele Dienste nötig) steht verschlüsselt in den
  Einstellungen.

Der gelesene Stand liegt in der Tabelle `github_repos` und übersteht Neustarts.
An GitHub geht nichts außer dem Namen des Repositorys.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote

import httpx

from app import models, notify, progress, settings

API = "https://api.github.com"
WEB = "https://github.com"
KEYS = ("github_repo", "github_version")
MAX_VERSION = 80
MAX_NOTES = 20000          # so viel der Versionshinweise wird aufbewahrt
_MOVING_TAG = re.compile(r"\d+\.\d+")   # ein Image-Tag mit Versionsnummer ist festgenagelt, alles andere wandert mit

_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_PREFIX = re.compile(r"^(?:git\+)?(?:(?:https?|ssh|git)://)?(?:git@)?(?:www\.)?github\.com[:/]+", re.I)
_NUMBERS = re.compile(r"\d+(?:[._-]\d+)*")
_PRE = re.compile(r"(?<![a-z])(?:rc|beta|alpha|pre|preview|dev|nightly|snapshot)(?![a-z])", re.I)

_lock = threading.Lock()
_rows_cache: Optional[dict[str, dict]] = None
_limited_until: float = 0.0


class GitHubError(Exception):
    """GitHub war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class RateLimited(GitHubError):
    """Das Abfragelimit ist erreicht; `until` ist der Zeitpunkt, ab dem es weitergeht."""

    def __init__(self, until: float):
        self.until = until
        super().__init__("Abfragelimit von GitHub erreicht — weiter ab " + _clock(until)
                         + ". Mit einem Token (Einstellungen → Update-Stand) liegt das Limit bei 5000 je Stunde.")


def reset() -> None:
    """Alles Vorgehaltene vergessen (Tests)."""
    global _rows_cache, _limited_until
    _rows_cache = None
    _limited_until = 0.0


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


# --- Repository und Version -------------------------------------------------------------

def parse_repo(value: Any) -> Optional[str]:
    """„besitzer/name“ aus einer Eingabe: Adresse der Projektseite (auch mit Unterseite wie
    /releases), Git-Adresse oder schon die Kurzform. `None`, wenn es kein GitHub-Repository ist."""
    text = _PREFIX.sub("", str(value or "").strip())
    parts = [p for p in text.split("?")[0].split("#")[0].split("/") if p]
    if len(parts) < 2:
        return None
    owner, name = parts[0], parts[1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    repo = f"{owner}/{name}"
    if not _REPO.fullmatch(repo) or name in (".", ".."):
        return None
    return repo


def repo_url(repo: str) -> str:
    return f"{WEB}/{repo}"


def from_image(image: Any) -> Optional[str]:
    """Vorschlag aus dem Image eines Containers: Images aus der GitHub-Registry
    (`ghcr.io/besitzer/name`) tragen ihr Repository im Namen."""
    text = str(image or "").strip().lower()
    if not text.startswith("ghcr.io/"):
        return None
    return parse_repo(text[len("ghcr.io/"):].split("@")[0].split(":")[0])


def clean_version(value: Any) -> Optional[str]:
    text = " ".join(str(value or "").split())[:MAX_VERSION]
    return text or None


def _plain(version: Any) -> str:
    text = str(version or "").strip().lower()
    return text[1:] if re.match(r"v\d", text) else text


def _numbers(version: Any) -> tuple[int, ...]:
    found = _NUMBERS.search(str(version or ""))
    if not found:
        return ()
    numbers = [int(n) for n in re.split(r"[._-]", found.group(0))]
    while len(numbers) > 1 and numbers[-1] == 0:   # 1.2 und 1.2.0 sind dieselbe Version
        numbers.pop()
    return tuple(numbers)


def is_newer(latest: Any, installed: Any) -> bool:
    """Ist `latest` neuer als `installed`? Verglichen werden die Zahlen (v1.10 > v1.9);
    ein vorangestelltes „v“ zählt nicht. Lassen sich keine Zahlen lesen, gilt jede
    Abweichung als neue Version."""
    a, b = _plain(latest), _plain(installed)
    if not a or not b or a == b:
        return False
    na, nb = _numbers(a), _numbers(b)
    if not na or not nb:
        return True
    if na != nb:
        return na > nb
    # gleiche Zahlen, anderer Zusatz: nur der Schritt von der Vorabversion zur fertigen zählt
    return bool(_PRE.search(b)) and not _PRE.search(a)


def newest(names: list[str]) -> Optional[str]:
    """Der höchste Tag einer Liste — fertige Versionen vor Vorabversionen."""
    if not names:
        return None
    numbered = [n for n in names if _numbers(n)]
    pool = [n for n in numbered if not _PRE.search(n)] or numbered
    return max(pool, key=_numbers) if pool else names[0]


# --- Optionen des Dienstes ----------------------------------------------------------------

def _options(entry: dict) -> dict:
    raw = entry.get("options")
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def entry_repo(entry: dict) -> Optional[str]:
    if entry.get("type") != "service":
        return None
    return parse_repo(_options(entry).get("github_repo"))


def link_options(repo: Optional[str], version: Any = None) -> dict:
    """Die Felder der Verknüpfung für die Optionen eines Dienstes (ohne Repository: leer)."""
    return {"github_repo": repo, "github_version": clean_version(version) if repo else None}


def carry(old_opts: dict, new_opts: Optional[dict]) -> Optional[dict]:
    """Beim Sichern des Formulars bleibt die Verknüpfung stehen — das Formular baut die
    Optionen neu auf und kennt sie nicht (gepflegt wird sie im Reiter „GitHub“)."""
    kept = {k: old_opts[k] for k in KEYS if old_opts.get(k)}
    return {**(new_opts or {}), **kept} if kept else new_opts


# --- gelesener Stand -----------------------------------------------------------------------

def _rows() -> dict[str, dict]:
    global _rows_cache
    if _rows_cache is None:
        _rows_cache = {r["repo"]: r for r in models.list_github_repos()}
    return _rows_cache


def _forget() -> None:
    global _rows_cache
    _rows_cache = None


def state(entry: dict) -> Optional[dict]:
    """Stand eines Dienstes: Repository, installierte und neueste Version, ob ein Update
    ansteht. `None`, wenn kein Repository hinterlegt ist. Ohne Abfrage bei GitHub."""
    repo = entry_repo(entry)
    if not repo:
        return None
    row = _rows().get(repo.lower()) or {}
    installed = clean_version(_options(entry).get("github_version"))
    latest = row.get("tag")
    return {"repo": repo, "url": repo_url(repo), "installed": installed, "latest": latest,
            "title": row.get("title"), "release_url": row.get("url") or repo_url(repo) + "/releases",
            "published": row.get("published_at"), "kind": row.get("kind"), "status": row.get("status"),
            "error": row.get("error"), "checked": row.get("checked_at"), "notes": row.get("body") or "",
            "has_update": bool(row.get("status") in ("ok", "error") and is_newer(latest, installed))}


def link(entry: dict) -> dict:
    """Farbpunkt am Reiter „GitHub“."""
    st = state(entry)
    if not st:
        return {"state": "none", "title": "kein Repository hinterlegt"}
    if st["status"] == "missing":
        return {"state": "error", "title": f"{st['repo']} nicht gefunden"}
    if st["has_update"]:
        return {"state": "warn", "title": f"neue Version {st['latest']} (installiert {st['installed']})"}
    if st["status"] == "empty":
        return {"state": "ok", "title": f"{st['repo']} — noch keine Version veröffentlicht"}
    if not st["latest"]:
        return {"state": "ok", "title": f"{st['repo']} — wird noch geprüft"}
    return {"state": "ok", "title": f"{st['repo']} — aktuell ({st['installed'] or st['latest']})"}


def limited_until() -> Optional[float]:
    """Bis wann GitHub keine Abfragen mehr annimmt (sonst `None`)."""
    return _limited_until if _limited_until > time.time() else None


def enabled() -> bool:
    return settings.get_int("github_refresh_hours") > 0


# --- Abruf ----------------------------------------------------------------------------------

def _token() -> Optional[str]:
    cipher = settings.get("github_token")
    if not cipher:
        return None
    try:
        return settings.decrypt_secret(cipher)
    except ValueError:
        return None


def _client() -> httpx.Client:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "homelab-hub"}
    token = _token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(base_url=API, headers=headers, timeout=10.0, follow_redirects=True,
                        event_hooks=progress.http_hooks("GitHub"))


def _get(client: httpx.Client, path: str, etag: Optional[str] = None, **params: Any) -> httpx.Response:
    try:
        resp = client.get(path, params=params or None, headers={"If-None-Match": etag} if etag else None)
    except httpx.HTTPError as exc:
        raise GitHubError(f"GitHub nicht erreichbar: {str(exc) or exc.__class__.__name__}") from exc
    if resp.status_code in (403, 429) and (resp.headers.get("x-ratelimit-remaining") == "0"
                                           or resp.headers.get("retry-after")):
        raise RateLimited(_reset_time(resp))
    if resp.status_code == 401:
        raise GitHubError("GitHub lehnt das Token ab (abgelaufen oder widerrufen) — unter Einstellungen erneuern.")
    return resp


def _reset_time(resp: httpx.Response) -> float:
    now = time.time()
    try:
        if resp.headers.get("retry-after"):
            return now + min(3600, max(60, int(resp.headers["retry-after"])))
        return min(now + 3600, max(now + 60, float(resp.headers["x-ratelimit-reset"])))
    except (KeyError, TypeError, ValueError):
        return now + 3600


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError as exc:
        raise GitHubError("GitHub hat keine lesbare Antwort geliefert.") from exc


def _problem(resp: httpx.Response) -> str:
    try:
        message = str((resp.json() or {}).get("message") or "")
    except (ValueError, AttributeError):
        message = ""
    return f"GitHub antwortet mit {resp.status_code}" + (f": {message[:200]}" if message else "")


def fetch(client: httpx.Client, repo: str, previous: Optional[dict] = None) -> Optional[dict]:
    """Der neueste Stand eines Repositorys als Felder für `github_repos`; `None`, wenn
    sich seit `previous` nichts geändert hat (bedingte Abfrage)."""
    previous = previous or {}
    etag = previous.get("etag") if previous.get("status") == "ok" else None
    if previous.get("kind") == "release" and previous.get("body") is None:
        etag = None   # Stand aus der Zeit vor den Versionshinweisen: einmal ganz lesen
    blank = {"tag": None, "title": None, "url": None, "published_at": None, "kind": None, "etag": None, "body": None}

    resp = _get(client, f"/repos/{repo}/releases/latest", etag if previous.get("kind") == "release" else None)
    if resp.status_code == 304:
        return None
    if resp.status_code == 200:
        data = _json(resp)
        tag = clean_version(data.get("tag_name")) if isinstance(data, dict) else None
        if tag:
            url = str(data.get("html_url") or "")
            return {"status": "ok", "error": None, "kind": "release", "tag": tag,
                    "title": clean_version(data.get("name")),
                    "url": url if url.startswith(WEB + "/") else f"{repo_url(repo)}/releases",
                    "published_at": data.get("published_at"), "etag": resp.headers.get("etag"),
                    "body": str(data.get("body") or "").strip()[:MAX_NOTES]}
    elif resp.status_code != 404:
        raise GitHubError(_problem(resp))

    # kein Release (oder das Repository gibt es nicht): die Tags entscheiden
    resp = _get(client, f"/repos/{repo}/tags", etag if previous.get("kind") == "tag" else None, per_page=100)
    if resp.status_code == 304:
        return None
    if resp.status_code == 404:
        return {**blank, "status": "missing",
                "error": "Repository nicht gefunden — Schreibweise prüfen; private Repositories brauchen ein Token."}
    if resp.status_code != 200:
        raise GitHubError(_problem(resp))
    data = _json(resp)
    names = [n for n in (clean_version(t.get("name")) for t in data if isinstance(t, dict)) if n] \
        if isinstance(data, list) else []
    tag = newest(names)
    if not tag:
        return {**blank, "status": "empty", "error": None}
    return {"status": "ok", "error": None, "kind": "tag", "tag": tag, "title": None,
            "url": f"{repo_url(repo)}/releases/tag/{quote(tag, safe='')}", "published_at": None,
            "etag": resp.headers.get("etag"), "body": None}


def _age(row: dict) -> float:
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return float("inf")


def _watched() -> dict[str, dict]:
    """Die hinterlegten Repositories: Schlüssel (klein) → {"repo", "entries"}."""
    found: dict[str, dict] = {}
    for entry in models.list_entries(type_="service"):
        repo = entry_repo(entry)
        if repo:
            found.setdefault(repo.lower(), {"repo": repo, "entries": []})["entries"].append(entry)
    return found


def _assume_installed(watched: dict[str, dict]) -> None:
    """Dienste ohne vermerkte Version: was gerade das Neueste ist, gilt als installiert —
    beim ersten Abruf und ebenso, wenn ein Dienst zu einem schon bekannten Repository dazukommt."""
    rows = {r["repo"]: r for r in models.list_github_repos()}
    for key, item in watched.items():
        tag = (rows.get(key) or {}).get("tag")
        if not tag:
            continue
        for entry in item["entries"]:
            opts = _options(entry)
            if not clean_version(opts.get("github_version")):
                models.update_entry(entry["id"], options={**opts, "github_version": tag})


def refresh(only: Optional[str] = None, force: bool = False) -> dict:
    """Fragt GitHub nach den neuesten Versionen. Ohne `force` nur für Repositories, deren
    Stand älter ist als das eingestellte Intervall (Fehler vom letzten Mal sofort wieder);
    `only` beschränkt auf ein Repository. Ein Fehler lässt die zuletzt gelesene Version stehen.

    Zurück: {"checked", "errors", "new": [{"repo", "version", "services"}], "limited"}.
    """
    global _limited_until
    with _lock:
        watched = _watched()
        rows = {r["repo"]: r for r in models.list_github_repos()}
        if only is None:
            for key in set(rows) - set(watched):   # an keinem Dienst mehr hinterlegt
                models.delete_github_repo(key)
        keys = [k for k in watched if only is None or k == only.lower()]
        max_age = max(1, settings.get_int("github_refresh_hours")) * 3600 - 300
        due = [k for k in keys if force or k not in rows or rows[k]["status"] == "error" or _age(rows[k]) >= max_age]
        due.sort(key=lambda k: rows[k]["checked_at"] if k in rows else "")
        result: dict = {"checked": 0, "errors": [], "new": [], "limited": False}
        if not due:
            _assume_installed(watched)
            _forget()
            return result
        if not force and _limited_until > time.time():
            result.update(limited=True, errors=[str(RateLimited(_limited_until))])
            return result

        progress.plan(len(due))
        changed = False
        client = _client()
        try:
            for key in due:
                repo, before = watched[key]["repo"], rows.get(key) or {}
                progress.phase(f"GitHub: neueste Version von {repo} lesen")
                try:
                    found = fetch(client, repo, before)
                except RateLimited as exc:
                    _limited_until = exc.until
                    result.update(limited=True)
                    result["errors"].append(str(exc))
                    progress.fail(str(exc))
                    break
                except GitHubError as exc:
                    models.save_github_repo(key, status="error", error=str(exc))
                    result["errors"].append(f"{repo}: {exc}")
                    progress.fail(str(exc))
                    progress.tick()
                    changed = changed or before.get("status") != "error"
                    continue
                models.save_github_repo(key, **(found or {}))
                result["checked"] += 1
                progress.tick()
                if found is None:
                    progress.note(f"{repo}: unverändert {before.get('tag') or ''}".rstrip())
                    continue
                changed = changed or (found["status"], found["tag"]) != (before.get("status"), before.get("tag"))
                if found["status"] != "ok":
                    progress.note(f"{repo}: " + (found["error"] or "noch keine Version veröffentlicht"), state="error")
                    continue
                progress.note(f"{repo}: {found['tag']}")
                waiting = [e["name"] for e in watched[key]["entries"]
                           if is_newer(found["tag"], _options(e).get("github_version"))]
                if waiting and found["tag"] != before.get("tag"):
                    result["new"].append({"repo": repo, "version": found["tag"], "services": waiting})
        finally:
            client.close()
            _assume_installed(watched)
            _forget()
    if result["new"]:
        from app import audit
        for item in result["new"]:
            audit.log("github", "neue_version", repository=item["repo"], version=item["version"], dienste=item["services"])
    if changed or result["new"]:
        notify.changed()
    return result


def run_scheduled() -> None:
    """Hintergrundlauf: darf nie eine Ausnahme nach außen tragen."""
    if not enabled():
        return
    try:
        refresh()
    except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
        from app import audit
        audit.log("system", "github_fehler", fehler=str(exc))


def check(repo: str) -> dict:
    """Ein Repository sofort lesen, ohne dass es schon an einem Dienst steht (beim
    Verknüpfen): der gelesene Stand, nichts wird gespeichert. Fehler als Ausnahme."""
    client = _client()
    try:
        return fetch(client, repo) or {}
    finally:
        client.close()


def remember(repo: str, found: dict) -> None:
    """Einen mit `check()` gelesenen Stand ablegen."""
    models.save_github_repo(repo.lower(), **found)
    _forget()


def set_installed(entry: dict, version: Any = None) -> Optional[str]:
    """Hält am Dienst fest, welche Version installiert ist — ohne Angabe die neueste bekannte.
    Zurück: die gesetzte Version (`None`, wenn es nichts zu setzen gab)."""
    st = state(entry)
    version = clean_version(version) or (st["latest"] if st else None)
    if not st or not version:
        return None
    models.update_entry(entry["id"], options={**_options(entry), "github_version": version})
    notify.changed()
    return version


def after_container_update(connection_id: Any, environment_id: Any, names: list[str]) -> list[str]:
    """Nach einem gelungenen Image-Update über den Hub: Dienste, die mit einem der neu
    angelegten Container verknüpft sind, gelten als auf der neuesten Version — sofern ihr
    Image einem wandernden Tag folgt (latest, release, stable …). Ein Tag mit Versionsnummer
    bleibt, was er ist; dort ändert ein neues Image die Version nicht. Zurück: die Dienste."""
    from app import audit, update_status

    done = []
    for entry in models.list_entries(type_="service"):
        st = state(entry)
        if not st or not st["has_update"]:
            continue
        container = update_status.service_container(entry)
        if not container or container["name"] not in names or \
                (str(container["connection_id"]), str(container["environment_id"])) != (str(connection_id), str(environment_id)):
            continue
        tag = str(container.get("image") or "").rsplit("/", 1)[-1].partition(":")[2]
        if _MOVING_TAG.search(tag):
            continue
        models.update_entry(entry["id"], options={**_options(entry), "github_version": st["latest"]})
        audit.log("github", "version_bestaetigt", name=entry["name"], repository=st["repo"], installiert=st["latest"],
                  anlass="Image-Update über Dockhand")
        done.append(entry["name"])
    if done:
        notify.changed()
    return done
