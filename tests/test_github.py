"""Neue Versionen über GitHub: Repository am Dienst, Abruf, Vergleich, Anzeige und Routen."""
import json
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import attention, github, models, overview, settings
from app.main import app
from tests.conftest import make_entry
from tests.test_dockhand_routes import _login


class FakeGitHub:
    """Stellt api.github.com nach: je Repository ein Release, eine Tag-Liste oder nichts."""

    def __init__(self):
        self.releases: dict[str, dict] = {}
        self.tags: dict[str, list[str]] = {}
        self.limited = False
        self.broken = False
        self.calls: list[tuple[str, dict]] = []

    def release(self, repo, tag, name=None):
        self.releases[repo.lower()] = {"tag_name": tag, "name": name or tag, "published_at": "2026-11-17T15:26:08Z",
                                       "html_url": f"https://github.com/{repo}/releases/tag/{tag}"}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path, dict(request.headers)))
        if self.limited:
            return httpx.Response(403, json={"message": "API rate limit exceeded"},
                                  headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"})
        if self.broken:
            return httpx.Response(502, json={"message": "Bad Gateway"})
        found = re.fullmatch(r"/repos/([^/]+/[^/]+)/(releases/latest|tags)", request.url.path)
        repo, what = found.group(1).lower(), found.group(2)
        if what == "tags":
            if repo not in self.tags:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=[{"name": n} for n in self.tags[repo]], headers={"etag": '"tags"'})
        if repo not in self.releases:
            return httpx.Response(404, json={"message": "Not Found"})
        etag = '"' + self.releases[repo]["tag_name"] + '"'
        if request.headers.get("if-none-match") == etag:
            return httpx.Response(304)
        return httpx.Response(200, json=self.releases[repo], headers={"etag": etag})


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(github, "_client", lambda: httpx.Client(
        base_url=github.API, transport=httpx.MockTransport(fake.handle),
        headers={"Authorization": f"Bearer {github._token()}"} if github._token() else None))
    return fake


def _service(name="app.int.example.invalid", repo="acme/app", version=None, **more):
    options = {"github_repo": repo, **({"github_version": version} if version else {})}
    return make_entry(name=name, options=json.dumps(options), **more)


def _opts(entry_id):
    return json.loads(models.get_entry(entry_id)["options"] or "{}")


def _state(entry_id):
    return github.state(models.get_entry(entry_id))


def _age_rows(hours):
    with models.connect() as conn:
        conn.execute("UPDATE github_repos SET checked_at = ?",
                     ((datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(),))
    github.reset()


# --- Eingabe und Vergleich ---------------------------------------------------------------

@pytest.mark.parametrize("text, repo", [
    ("https://github.com/louislam/uptime-kuma", "louislam/uptime-kuma"),
    ("https://github.com/louislam/uptime-kuma/releases/tag/2.0.0?x=1#top", "louislam/uptime-kuma"),
    ("github.com/Finsys/dockhand/", "Finsys/dockhand"),
    ("git@github.com:acme/app.git", "acme/app"),
    ("  acme/app.js ", "acme/app.js"),
    ("https://gitlab.com/acme/app", None),
    ("acme", None),
    ("acme/..", None),
    ("a b/c", None),
    ("", None),
])
def test_parse_repo(text, repo):
    assert github.parse_repo(text) == repo


def test_repository_from_container_image():
    assert github.from_image("ghcr.io/immich-app/immich-server:release@sha256:abc") == "immich-app/immich-server"
    assert github.from_image("grafana/grafana:11") is None


@pytest.mark.parametrize("latest, installed, newer", [
    ("v1.10.0", "v1.9.3", True),
    ("1.2.3", "v1.2.3", False),
    ("v1.2", "1.2.0", False),
    ("v1.2.3", "v1.3.0", False),          # installiert ist schon weiter (Vorabversion)
    ("v2.0.0", "v2.0.0-rc1", True),
    ("v2.0.0-rc1", "v2.0.0", False),
    ("1.2.3-ls210", "1.2.3", False),
    ("2026-02-01", "2026-01-05", True),
    ("nightly", "stable", True),
    ("v1.0", "", False),
])
def test_is_newer(latest, installed, newer):
    assert github.is_newer(latest, installed) is newer


def test_newest_tag_prefers_finished_versions():
    assert github.newest(["v7.4-rc4", "v7.4-rc3", "v7.3", "v7.10", "v7.9"]) == "v7.10"
    assert github.newest(["v1.0-rc2", "v1.0-rc1"]) == "v1.0-rc2"
    assert github.newest(["latest", "edge"]) == "latest"
    assert github.newest([]) is None


# --- Abruf -----------------------------------------------------------------------------------

def test_first_check_takes_newest_as_installed_then_reports_new_version(gh):
    entry = _service()
    gh.release("acme/app", "v1.2.3")

    first = github.refresh()
    assert first == {"checked": 1, "errors": [], "new": [], "limited": False}
    state = _state(entry["id"])
    assert (state["installed"], state["latest"], state["has_update"]) == ("v1.2.3", "v1.2.3", False)
    assert state["release_url"] == "https://github.com/acme/app/releases/tag/v1.2.3"

    gh.release("acme/app", "v1.3.0")
    second = github.refresh(force=True)
    assert second["new"] == [{"repo": "acme/app", "version": "v1.3.0", "services": [entry["name"]]}]
    state = _state(entry["id"])
    assert (state["installed"], state["latest"], state["has_update"]) == ("v1.2.3", "v1.3.0", True)
    assert github.link(models.get_entry(entry["id"]))["state"] == "warn"
    assert any(a["event"] == "neue_version" for a in models.list_audit(category="github"))

    # dieselbe Version meldet sich nicht ein zweites Mal als neu
    assert github.refresh(force=True)["new"] == []

    assert github.set_installed(models.get_entry(entry["id"])) == "v1.3.0"
    assert _state(entry["id"])["has_update"] is False


def test_typed_version_is_kept_and_compared(gh):
    entry = _service(version="1.0.0")
    gh.release("acme/app", "v1.2.3")
    github.refresh()
    state = _state(entry["id"])
    assert (state["installed"], state["has_update"]) == ("1.0.0", True)


def test_only_due_repositories_are_asked_and_unchanged_ones_cost_a_conditional_request(gh):
    entry = _service()
    gh.release("acme/app", "v1.2.3")
    github.refresh()
    assert len(gh.calls) == 1

    assert github.refresh() == {"checked": 0, "errors": [], "new": [], "limited": False}
    assert len(gh.calls) == 1                     # Stand ist frisch: keine Abfrage

    _age_rows(hours=7)                            # älter als die eingestellten 6 Stunden
    assert github.refresh()["checked"] == 1
    assert gh.calls[-1][1]["if-none-match"] == '"v1.2.3"'
    assert _state(entry["id"])["latest"] == "v1.2.3"   # 304: der Stand bleibt stehen
    assert github._age(models.list_github_repos()[0]) < 60


def test_services_sharing_a_repository_cost_one_request(gh):
    a = _service(name="a.int.example.invalid", repo="acme/app")
    b = _service(name="b.int.example.invalid", repo="ACME/App", version="v1.0.0")
    gh.release("acme/app", "v1.2.3")
    github.refresh()
    assert len(gh.calls) == 1 and len(models.list_github_repos()) == 1
    assert _state(a["id"])["has_update"] is False and _state(b["id"])["has_update"] is True


def test_service_joining_a_known_repository_gets_the_current_version_without_a_request(gh):
    _service(name="a.int.example.invalid")
    gh.release("acme/app", "v1.2.3")
    github.refresh()
    late = _service(name="late.int.example.invalid")
    assert github.refresh()["checked"] == 0 and len(gh.calls) == 1
    assert _opts(late["id"])["github_version"] == "v1.2.3"

    _age_rows(hours=7)
    gh.release("acme/app", "v1.3.0")
    result = github.refresh()
    assert sorted(result["new"][0]["services"]) == ["a.int.example.invalid", "late.int.example.invalid"]


def test_project_without_releases_uses_highest_tag(gh):
    entry = _service(repo="torvalds/linux", version="v7.2")
    gh.tags["torvalds/linux"] = ["v7.4-rc4", "v7.4-rc3", "v7.3", "v7.2"]
    github.refresh()
    state = _state(entry["id"])
    assert (state["latest"], state["kind"], state["has_update"]) == ("v7.3", "tag", True)
    assert state["release_url"] == "https://github.com/torvalds/linux/releases/tag/v7.3"


def test_missing_repository_and_repository_without_versions(gh):
    gone = _service(name="gone.int.example.invalid", repo="acme/gone")
    empty = _service(name="empty.int.example.invalid", repo="acme/empty")
    gh.tags["acme/empty"] = []
    result = github.refresh()
    assert result["errors"] == [] and result["checked"] == 2
    assert _state(gone["id"])["status"] == "missing" and github.link(models.get_entry(gone["id"]))["state"] == "error"
    assert _state(empty["id"])["status"] == "empty" and _state(empty["id"])["has_update"] is False
    assert "github_version" not in _opts(gone["id"])

    data = overview.build(kuma_for=lambda e: None, entry_url=lambda e: None)
    items = attention.collect(data)
    assert [i["title"] for i in items if i["group"] == "setup"] == ["gone.int.example.invalid"]
    assert items[0]["href"] == f"/entries/{gone['id']}#github"


def test_error_keeps_last_version_and_is_retried(gh):
    entry = _service(version="v1.0.0")
    gh.release("acme/app", "v1.2.3")
    github.refresh()
    gh.broken = True
    result = github.refresh(force=True)
    assert result["errors"] == ["acme/app: GitHub antwortet mit 502: Bad Gateway"]
    state = _state(entry["id"])
    assert (state["status"], state["latest"], state["has_update"]) == ("error", "v1.2.3", True)

    gh.broken = False
    assert github.refresh()["checked"] == 1       # Fehler vom letzten Mal: sofort wieder, nicht erst nach 6 Stunden
    assert _state(entry["id"])["status"] == "ok"


def test_rate_limit_stops_the_run_and_later_runs_wait(gh):
    _service(name="a.int.example.invalid", repo="acme/a")
    _service(name="b.int.example.invalid", repo="acme/b")
    gh.limited = True
    result = github.refresh()
    assert result["limited"] is True and "Abfragelimit" in result["errors"][0]
    assert len(gh.calls) == 1 and github.limited_until() is not None

    gh.limited = False
    assert github.refresh()["limited"] is True and len(gh.calls) == 1   # wartet, ohne zu fragen
    assert github.refresh(force=True)["checked"] == 2                     # von Hand geht es trotzdem


def test_token_is_sent_and_unlinked_repositories_are_forgotten(gh):
    settings.set("github_token", settings.encrypt_secret("ghp_geheim"))
    entry = _service()
    gh.release("acme/app", "v1.2.3")
    github.refresh()
    assert gh.calls[0][1]["authorization"] == "Bearer ghp_geheim"

    models.update_entry(entry["id"], options={})
    github.refresh()
    assert models.list_github_repos() == []


def test_scheduled_run_respects_the_switch(gh):
    _service()
    gh.release("acme/app", "v1.2.3")
    settings.set("github_refresh_hours", "0")
    github.run_scheduled()
    assert gh.calls == []
    settings.set("github_refresh_hours", "12")
    github.run_scheduled()
    assert len(gh.calls) == 1


# --- Anzeige ---------------------------------------------------------------------------------

def test_new_version_shows_up_in_overview_and_attention(gh):
    entry = _service(version="v1.0.0")
    quiet = make_entry(name="quiet.int.example.invalid")
    gh.release("acme/app", "v1.2.3")
    github.refresh()

    data = overview.build(kuma_for=lambda e: None, entry_url=lambda e: None)
    views = {s["id"]: s for g in data["groups"] for m in g["machines"] for s in m["services"]}
    view = views[entry["id"]]
    assert view["has_update"] is True and view["image_update"] is False and view["state"] == "warn"
    assert view["github"] == {"repo": "acme/app", "url": "https://github.com/acme/app", "latest": "v1.2.3",
                              "installed": "v1.0.0", "has_update": True,
                              "release_url": "https://github.com/acme/app/releases/tag/v1.2.3"}
    assert [b["label"] for b in view["badges"]] == ["Neue Version"]
    assert views[quiet["id"]]["github"] is None and views[quiet["id"]]["has_update"] is False
    assert data["stats"]["updates"] == 1

    items = [i for i in attention.collect(data) if i["group"] == "updates"]
    assert [(i["title"], i["reason"], i["href"]) for i in items] == [
        (entry["name"], "neue Version v1.2.3 auf GitHub (installiert v1.0.0)", f"/entries/{entry['id']}#github")]


# --- Routen ----------------------------------------------------------------------------------

def test_tab_links_checks_confirms_and_unlinks(gh, capsys):
    gh.release("louislam/uptime-kuma", "2.5.12")
    with TestClient(app) as client:
        _login(client, capsys)
        entry = make_entry()
        empty = client.get(f"/entries/{entry['id']}/tab/github")
        bad = client.post(f"/entries/{entry['id']}/github/link", data={"repo": "https://gitlab.com/a/b"}, follow_redirects=False)
        unknown = client.post(f"/entries/{entry['id']}/github/link", data={"repo": "acme/nichts"}, follow_redirects=False)
        after_unknown = _opts(entry["id"])
        linked = client.post(f"/entries/{entry['id']}/github/link",
                             data={"repo": "https://github.com/louislam/uptime-kuma/releases", "version": "2.5.0"},
                             follow_redirects=False)
        tab = client.get(f"/entries/{entry['id']}/tab/github")
        page = client.get(f"/entries/{entry['id']}")
        listing = client.get("/list")
        confirmed = client.post(f"/entries/{entry['id']}/github/installed", data={}, follow_redirects=False)
        after_confirm = _opts(entry["id"])
        gh.release("louislam/uptime-kuma", "2.6.0")
        checked = client.post(f"/entries/{entry['id']}/github/check", follow_redirects=False)
        typed = client.post(f"/entries/{entry['id']}/github/installed", data={"version": " 2.6.0 "}, follow_redirects=False)
        after_typed = _opts(entry["id"])
        # das Formular des Dienstes kennt die Verknüpfung nicht — sie bleibt beim Sichern stehen
        client.post(f"/entries/{entry['id']}", data={
            "type": "service", "name": entry["name"], "name_mode": "full", "enabled": "on",
            "target_address": "10.0.0.10", "target_port": "8080", "scheme": "http"}, follow_redirects=False)
        after_save = _opts(entry["id"])
        unlinked = client.post(f"/entries/{entry['id']}/github/link", data={"repo": ""}, follow_redirects=False)

    assert empty.status_code == 200 and "Noch kein Repository hinterlegt" in empty.text
    assert "error=" in bad.headers["location"] and bad.headers["location"].endswith("#github")
    assert "error=" in unknown.headers["location"] and "github_repo" not in after_unknown
    assert "msg=" in linked.headers["location"] and "2.5.12" in linked.headers["location"]
    assert "louislam/uptime-kuma" in tab.text and "Update verfügbar" in tab.text and "2.5.12 ist installiert" in tab.text
    assert re.search(r'data-tab="github"[^>]*title="GitHub: neue Version 2\.5\.12 \(installiert 2\.5\.0\)"', page.text)
    assert "Neue Version auf GitHub (louislam/uptime-kuma), installiert 2.5.0" in listing.text
    assert "msg=" in confirmed.headers["location"] and after_confirm["github_version"] == "2.5.12"
    assert "2.6.0" in checked.headers["location"] and "msg=" in checked.headers["location"]
    assert after_typed["github_version"] == "2.6.0"
    assert (after_save["github_repo"], after_save["github_version"]) == ("louislam/uptime-kuma", "2.6.0")
    assert "msg=" in unlinked.headers["location"]
    assert not {"github_repo", "github_version"} & set(_opts(entry["id"]))


def test_link_is_kept_when_github_is_unreachable(capsys):
    with TestClient(app) as client:      # ohne nachgestelltes GitHub: jede Abfrage scheitert
        _login(client, capsys)
        entry = make_entry()
        resp = client.post(f"/entries/{entry['id']}/github/link", data={"repo": "acme/app"}, follow_redirects=False)
        tab = client.get(f"/entries/{entry['id']}/tab/github")

    assert "error=" in resp.headers["location"]
    assert _opts(entry["id"])["github_repo"] == "acme/app" and "noch nicht geprüft" in tab.text


def test_new_service_form_takes_repository(monkeypatch, capsys):
    asked = []
    monkeypatch.setattr("app.scheduler.refresh_github_soon", lambda: asked.append(True))
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "int.example.invalid")
        form = client.get("/entries/new?type=service&github=https://github.com/acme/app")
        host_form = client.get("/entries/new?type=host")
        data = {"type": "service", "name": "wiki", "enabled": "on", "target_address": "10.0.0.20",
                "target_port": "3000", "scheme": "http"}
        bad = client.post("/entries/new", data={**data, "github_repo": "kein repository"}, follow_redirects=False)
        ok = client.post("/entries/new", data={**data, "github_repo": "github.com/acme/app"}, follow_redirects=False)

    assert 'name="github_repo"' in form.text and 'value="acme/app"' in form.text
    assert 'name="github_repo"' not in host_form.text
    assert bad.status_code == 200 and "GitHub-Repository ist nicht lesbar" in bad.text and 'value="kein repository"' in bad.text
    assert ok.status_code in (302, 303)
    entry = models.get_entry_by_name("wiki.int.example.invalid")
    assert _opts(entry["id"])["github_repo"] == "acme/app" and asked == [True]


def test_settings_store_interval_and_token(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        base = {"managed_zone": "", "host_prefix": "", "default_scheme": "http", "default_port": "80",
                "sync_interval_minutes": "15", "run_retention_days": "30", "audit_retention_days": "90",
                "abort_threshold": "0.5"}
        client.post("/settings", data={**base, "github_refresh_hours": "12", "github_token": "ghp_geheim"})
        page = client.get("/settings")
        stored = settings.get("github_token")
        client.post("/settings", data={**base, "github_refresh_hours": "0", "github_token": "", "github_token_clear": "on"})

    assert stored and stored != "ghp_geheim" and settings.decrypt_secret(stored) == "ghp_geheim"
    assert "ghp_geheim" not in page.text and stored not in page.text and "Token entfernen" in page.text
    assert settings.get("github_token") == "" and settings.get_int("github_refresh_hours") == 0
    assert not any("ghp_geheim" in json.dumps(a) for a in models.list_audit())


# --- Versionshinweise ------------------------------------------------------------------------

def test_release_notes_are_stored_and_shown_safely(gh, capsys):
    gh.release("acme/app", "v1.2.3")
    gh.releases["acme/app"]["body"] = ("## Neu\r\n- #12 **Schneller** start, siehe [Doku](https://example.com/d?a=1&b=2)\r\n"
                                       "- <script>alert(1)</script> und [böse](javascript:alert(1))\r\n\r\n```\nmake <all>\n```")
    with TestClient(app) as client:
        _login(client, capsys)
        entry = _service(version="v1.0.0")
        github.refresh()
        tab = client.get(f"/entries/{entry['id']}/tab/github").text

    assert _state(entry["id"])["notes"].startswith("## Neu")
    assert "Versionshinweise zu v1.2.3" in tab and "<details" in tab and " open" in tab.split("Versionshinweise zu")[0][-200:]
    assert '<a href="https://github.com/acme/app/issues/12"' in tab and "<strong>Schneller</strong>" in tab
    assert '<a href="https://example.com/d?a=1&amp;b=2"' in tab and "<pre><code>make &lt;all&gt;</code></pre>" in tab
    assert "<script>alert(1)</script>" not in tab and "&lt;script&gt;alert(1)&lt;/script&gt;" in tab
    assert 'href="javascript:' not in tab


def test_notes_are_fetched_once_for_states_from_before_and_tags_have_none(gh):
    entry = _service()
    gh.release("acme/app", "v1.2.3")
    github.refresh()
    with models.connect() as conn:                 # Stand, wie ihn die Version davor abgelegt hat
        conn.execute("UPDATE github_repos SET body = NULL")
    github.reset()
    gh.releases["acme/app"]["body"] = "Jetzt mit Hinweisen"
    github.refresh(force=True)
    assert "if-none-match" not in gh.calls[-1][1] and _state(entry["id"])["notes"] == "Jetzt mit Hinweisen"
    github.refresh(force=True)
    assert gh.calls[-1][1]["if-none-match"] == '"v1.2.3"'      # danach wieder bedingt

    tagged = _service(name="t.int.example.invalid", repo="acme/tags")
    gh.tags["acme/tags"] = ["v2.0"]
    github.refresh()
    assert _state(tagged["id"])["notes"] == ""


def test_markdown_is_rendered_without_trusting_it():
    from app import markdown_lite

    html = str(markdown_lite.render("# Titel\n\nText mit `x<y` und *kursiv*\n1. eins\n2. zwei\n\n![Bild](https://example.com/a.png)\n"
                                    "<img src=x onerror=alert(1)> https://example.com/pfad.\n```\noffen <b>"))
    assert "<h3>Titel</h3>" in html and "<code>x&lt;y</code>" in html and "<em>kursiv</em>" in html
    assert "<ol>\n<li>eins</li>\n<li>zwei</li>\n</ol>" in html
    assert "<img" not in html and "&lt;img src=x onerror=alert(1)&gt;" in html
    assert '>Bild: Bild</a>' in html and '<a href="https://example.com/pfad"' in html
    assert html.endswith("<pre><code>offen &lt;b&gt;</code></pre>")          # nicht geschlossener Block
    assert str(markdown_lite.render(None)) == "" and "#5" in str(markdown_lite.render("#5 ohne Repository"))
    assert 'onmouseover="' not in str(markdown_lite.render('[x](https://e.invalid/"onmouseover="a)'))


def test_container_update_through_the_hub_confirms_the_new_version(gh, monkeypatch):
    from app import update_status

    def link(name, image):
        return json.dumps({"github_repo": "acme/app", "github_version": "v1.0.0", "dockhand_connection_id": 1,
                           "dockhand_environment_id": 5, "dockhand_container_name": name, "dockhand_container_id": name + "-id"})
    update_status._cache["dockhand:1:envs"] = {5: {"id": 5, "name": "nas", "host": None, "public_ip": None, "pending": [], "error": None,
        "containers": [{"id": "wandert-id", "name": "wandert", "image": "ghcr.io/acme/app:latest", "state": "running", "ports": []},
                       {"id": "fest-id", "name": "fest", "image": "ghcr.io/acme/app:1.0.0", "state": "running", "ports": []},
                       {"id": "andere-id", "name": "andere", "image": "ghcr.io/acme/app:release", "state": "running", "ports": []}]}}
    moving = make_entry(name="wandert.int.example.invalid", options=link("wandert", "latest"))
    pinned = make_entry(name="fest.int.example.invalid", options=link("fest", "1.0.0"))
    other = make_entry(name="andere.int.example.invalid", options=link("andere", "release"))
    gh.release("acme/app", "v1.2.3")
    github.refresh()

    done = github.after_container_update(1, 5, ["wandert", "fest"])
    assert done == ["wandert.int.example.invalid"]
    assert _state(moving["id"])["has_update"] is False and _opts(moving["id"])["github_version"] == "v1.2.3"
    assert _state(pinned["id"])["has_update"] is True        # Image mit fester Versionsnummer: bleibt, was es ist
    assert _state(other["id"])["has_update"] is True         # nicht aktualisiert
    assert github.after_container_update(2, 5, ["andere"]) == []      # andere Verbindung
