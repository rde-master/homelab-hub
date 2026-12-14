"""Rauchtest der Oberfläche: jede Seite rendert mit Daten fehlerfrei und
bindet das gebaute Stylesheet ein. Fängt Template-Fehler (falsche Makro-
Aufrufe, fehlende Variablen) ab, die die fachlichen Tests nicht berühren.
Verbindungen sind deaktiviert angelegt, damit keine Seite nach außen fragt.
"""
import re

import pytest
from fastapi.testclient import TestClient

from app import models, settings
from app.main import app
from tests.conftest import make_entry, make_target


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _seed() -> dict:
    npm = make_target("npm", label="npm1", enabled=0)
    make_target("pihole", label="pihole1", enabled=0)
    service_id = make_entry(type="service", name="app.int.example.invalid")["id"]
    host_id = make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.0.5",
                         target_port=None, scheme=None)["id"]
    source_id = models.create_source(kind="proxmox", label="pve", url="https://pve.invalid:8006",
                                     username="root@pam!x", secret=settings.encrypt_secret("x"),
                                     verify_tls=0, enabled=0)
    dashboard_id = models.create_dashboard(kind="linux_update_dashboard", label="ludash",
                                           url="http://ludash.invalid:3001", username="admin",
                                           secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=0)
    termix_id = models.create_termix_connection(label="tmx", url="http://termix.invalid:8080",
                                                secret=settings.encrypt_secret("tmx_x"), verify_tls=0, enabled=0)
    dockhand_id = models.create_dockhand_connection(label="dh", url="http://dockhand.invalid:3000",
                                                    secret=settings.encrypt_secret("dh_x"), verify_tls=0, enabled=0)
    kuma_id = models.create_uptimekuma_connection(label="kuma", url="http://kuma.invalid:3001", username="a",
                                                  secret=settings.encrypt_secret("p"), api_key=None,
                                                  verify_tls=0, enabled=0)
    ansible_repo = models.create_ansible_repo(label="gl", url="http://gitlab.invalid", project="infra/ansible",
                                              branch="main", verify_tls=1, enabled=1)
    ansible_cred = models.create_ansible_credential(label="root", username="root",
                                                    secret=settings.encrypt_secret("pw"))
    ansible_schedule = models.create_ansible_schedule(label="nachts", repo_id=ansible_repo, playbook="site.yml",
                                                      credential_id=ansible_cred, entry_ids=f"[{host_id}]",
                                                      cron="0 3 * * *", check_mode=0, enabled=1)
    ansible_run = models.create_ansible_run(repo_id=ansible_repo, repo_label="gl", playbook="site.yml",
                                            credential_id=ansible_cred, credential_label="root",
                                            hosts='[{"name": "nas.int.example.invalid"}]', check_mode=0,
                                            trigger="manual", status="success", output="ok\n")
    dashy_id = models.create_dashy_connection(label="dashy", url="http://dashy.invalid:4000", verify_tls=0, enabled=0)
    models.create_entry(type="service", name="status.example.com", enabled=1, explicit_dns=0, target_address="",
                        target_port=None, scheme="https", options=None, note=None, external=1)
    run_id = models.create_run(trigger="test", dry_run=True)
    models.add_action(run_id, "create", "dry_run", "würde anlegen", target_id=npm["id"], entry_id=service_id)
    models.finish_run(run_id, "success", {"angelegt": 1})
    pihole_job = models.create_pihole_job(kind="sync", trigger="test", dry_run=1, status="success",
                                          summary='{"1": {"label": "ph", "create": 1, "update": 0, "delete": 0, "errors": []}}',
                                          output="ok\n", created_at=models.now())
    return {"service": service_id, "host": host_id, "target": npm["id"], "source": source_id,
            "dashboard": dashboard_id, "termix": termix_id, "dockhand": dockhand_id, "run": run_id,
            "kuma": kuma_id, "pihole_job": pihole_job,
            "dashy": dashy_id, "ansible_repo": ansible_repo, "ansible_cred": ansible_cred,
            "ansible_schedule": ansible_schedule, "ansible_run": ansible_run}


PAGES = [
    "/", "/list", "/list?type=host", "/list?type=service", "/topology",
    "/entries/new?type=service", "/entries/new?type=host", "/entries/{service}", "/entries/{host}",
    "/targets", "/targets/new", "/targets/{target}",
    "/sources/proxmox", "/sources/unifi", "/sources/proxmox/new", "/sources/unifi/new", "/sources/{source}",
    "/dashboards", "/dashboards/new", "/dashboards/{dashboard}", "/homeassistant", "/attention", "/updates/assign", "/selftest",
    "/termix", "/termix/new", "/termix/{termix}",
    "/dockhand", "/dockhand/new", "/dockhand/{dockhand}",
    
    "/uptimekuma", "/uptimekuma/new", "/uptimekuma/{kuma}",
    "/dashy", "/dashy/new", "/dashy/{dashy}",
    "/ansible", "/ansible/run", "/ansible/run?host={host}", "/ansible/runs/{ansible_run}",
    "/ansible/repos", "/ansible/repos/new", "/ansible/repos/{ansible_repo}",
    "/ansible/credentials", "/ansible/credentials/new", "/ansible/credentials/{ansible_cred}",
    "/ansible/schedules", "/ansible/schedules/new", "/ansible/schedules/{ansible_schedule}",
    "/external", "/entries/new?type=service&external=1", "/entries/new?type=host&external=1",
    "/runs", "/runs/{run}", "/audit", "/adopt", "/unmanaged", "/settings", "/pihole", "/pihole/jobs/{pihole_job}", "/pihole/lists", "/pihole/domains", "/pihole/domains?type=deny",
]


@pytest.mark.parametrize("page", PAGES)
def test_page_renders(page, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        ids = _seed()
        resp = client.get(page.format(**ids))

    assert resp.status_code == 200, resp.text[:500]
    assert "/static/css/app.css" in resp.text
    assert 'class="drawer lg:drawer-open"' in resp.text


def test_login_page_renders_without_sidebar():
    with TestClient(app) as client:
        resp = client.get("/login")

    assert resp.status_code == 200
    assert "/static/css/app.css" in resp.text
    assert "drawer" not in resp.text


def test_sidebar_marks_current_section(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/sources/unifi")

    active = re.findall(r'<a href="(/[^"]*)" class="[^"]*menu-active', resp.text)
    assert active == ["/sources/unifi"]


def test_sidebar_groups_collapse_and_open_for_the_current_page(capsys):
    def groups(html):
        return {gid: bool(is_open) for gid, is_open in
                re.findall(r'<details class="nav-group" data-nav-group="(\w+)"[^>]*?( open)?>', html)}

    with TestClient(app) as client:
        _login(client, capsys)
        home = client.get("/").text
        integration = client.get("/dockhand").text
        audit = client.get("/audit").text

    # selten gebrauchte Integrationen sind eingeklappt — außer man ist gerade dort
    assert groups(home) == {"heimnetz": True, "betrieb": True, "abgleich": True, "integrationen": False}
    assert groups(integration)["integrationen"] is True
    # Protokoll und Einstellungen stehen fest unten und heißen in den Brotkrumen „System“
    assert re.findall(r'<a href="(/[^"]*)" class="[^"]*menu-active', audit) == ["/audit"]
    assert ">System</span>" in audit


def test_connection_lists_are_tiles_with_empty_state(capsys):
    from app import models, settings

    with TestClient(app) as client:
        _login(client, capsys)
        empty = client.get("/targets").text
        assert 'class="tile-empty"' in empty and "Noch keine Ziele angelegt" in empty and "<table" not in empty

        models.create_target(kind="pihole", label="Pi-hole Keller", url="http://pihole.invalid", username=None,
                             secret=settings.encrypt_secret("x"), enabled=0)
        page = client.get("/targets").text

    assert 'class="tile tile-off"' in page and "Pi-hole Keller" in page and "http://pihole.invalid" in page
    assert "deaktiviert" in page and "<dt>Wirksam</dt>" in page and "tile-empty" not in page


def test_static_assets_carry_version_that_changes_with_content(tmp_path, monkeypatch):
    # Ohne Versions-Parameter liefe nach einem Update neues HTML mit einem
    # vom Browser zwischengespeicherten alten Skript.
    from app import web as main   # das Gerüst liegt seit der Aufteilung in app/web.py

    monkeypatch.setattr(main, "BASE_DIR", tmp_path)
    (tmp_path / "static").mkdir()
    script = tmp_path / "static" / "x.js"
    script.write_text("alt")
    first = main.asset("x.js")
    script.write_text("neu, länger")

    assert first.startswith("/static/x.js?v=")
    assert main.asset("x.js") != first
    assert main.asset("fehlt.js") == "/static/fehlt.js"


def test_topology_page_references_versioned_scripts(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/topology")

    assert re.search(r'src="/static/topology\.js\?v=[0-9a-f]+"', resp.text)


def test_sidebar_shows_version(capsys):
    from app import version
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/")

    assert f"Version {version.VERSION}" in resp.text


def test_icons_are_linked_and_served():
    with TestClient(app) as client:
        page = client.get("/login").text
        for name in ("favicon.ico", "logo.svg", "apple-touch-icon.png", "manifest.webmanifest"):
            assert f"/static/icons/{name}" in page
        assert client.get("/favicon.ico").headers["content-type"] == "image/x-icon"
        manifest = client.get("/static/icons/manifest.webmanifest")
        assert manifest.headers["content-type"].startswith("application/manifest+json")
        for icon in manifest.json()["icons"]:
            assert client.get(f"/static/icons/{icon['src']}").status_code == 200
