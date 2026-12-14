"""Bearbeiten-Maske mit Reitern: welche Reiter es je Eintragsart gibt, die
nachgeladenen Reiter der Integrationen und ihre Aktionen, die auf den
Reiter zurückführen."""
import json
import re
import time

from fastapi.testclient import TestClient

from app import models, settings
from app.main import app
from tests.conftest import make_entry, make_target
from tests.test_dashboard_routes import _FakeDashboard
from tests.test_dashy_routes import _FakeDashy
from tests.test_dockhand_routes import _FakeDockhandClient
from tests.test_termix_routes import _FakeTermixClient


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _tabs(html: str) -> list[str]:
    return re.findall(r'data-tab="([a-z]+)"', html)


def _opts(entry_id):
    return json.loads(models.get_entry(entry_id)["options"] or "{}")


def _host(**overrides):
    fields = dict(type="host", name="nas.int.example.invalid", target_address="10.0.0.5",
                  target_port=None, scheme=None)
    fields.update(overrides)
    return make_entry(**fields)


def test_tabs_depend_on_entry_kind(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        service = make_entry()
        host = _host()
        external = make_entry(name="status.example.com", target_address="", external=1, scheme="https")
        pages = {k: client.get(f"/entries/{e['id']}").text for k, e in
                 (("service", service), ("host", host), ("external", external))}
        new_service = client.get("/entries/new?type=service").text

    assert _tabs(pages["service"]) == ["allgemein", "proxy", "dns", "sync", "kuma", "dashy", "hardware", "dockhand", "github",
                                       "abhaengig", "verlauf"]
    assert _tabs(pages["host"]) == ["allgemein", "dns", "docker", "sync", "kuma", "dashy", "dienste", "hardware", "termix",
                                    "updates", "backup", "proxmox", "ansible", "abhaengig", "verlauf"]
    assert _tabs(pages["external"]) == ["allgemein", "kuma", "dashy", "hardware", "github", "abhaengig", "verlauf"]
    # Neue Einträge: nur die Formular-Reiter, Integrationen erst nach dem Speichern.
    assert _tabs(new_service) == ["allgemein", "proxy", "dns"]


def test_lazy_tabs_render_without_connections_and_reject_foreign_tabs(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        service = make_entry()
        host = _host()
        make_target("npm", label="npm1", enabled=0)
        ok = {tab: client.get(f"/entries/{service['id']}/tab/{tab}") for tab in ("sync", "kuma", "dashy", "dockhand")}
        ok.update({tab: client.get(f"/entries/{host['id']}/tab/{tab}") for tab in ("termix", "updates")})
        foreign = client.get(f"/entries/{service['id']}/tab/termix")
        unknown = client.get(f"/entries/{service['id']}/tab/verlauf")

    for tab, resp in ok.items():
        assert resp.status_code == 200, (tab, resp.text[:300])
        assert "<html" not in resp.text  # Fragment, keine ganze Seite
    assert "npm1" in ok["sync"].text
    assert "Keine aktive Dashy-Verbindung" in ok["dashy"].text
    assert foreign.status_code == 404 and unknown.status_code == 404


def test_saving_returns_to_active_tab(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        entry = make_entry(name="app.invalid")
        resp = client.post(f"/entries/{entry['id']}", data={
            "type": "service", "name": "app.invalid", "name_mode": "full", "enabled": "on",
            "target_address": "10.0.0.11", "target_port": "8080", "scheme": "http", "entry_tab": "proxy",
            "websockets": "on",
        }, follow_redirects=False)

    assert resp.headers["location"] == f"/entries/{entry['id']}?msg=gespeichert#proxy"
    assert _opts(entry["id"])["websockets"] is True


def test_dockhand_tab_links_and_unlinks_container(monkeypatch, capsys):
    fake = _FakeDockhandClient(environments=[{"id": 1, "name": "docker01"}], containers_by_env={1: [
        {"id": "abc123", "name": "grafana", "image": "grafana/grafana:11", "state": "running", "status": "Up 2 days"},
    ]})
    monkeypatch.setattr("app.main.build_dockhand_client", lambda row: fake)
    with TestClient(app) as client:
        _login(client, capsys)
        cid = models.create_dockhand_connection(label="dh1", url="http://dockhand.invalid:3000",
                                                secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
        entry = make_entry()
        before = client.get(f"/entries/{entry['id']}/tab/dockhand").text
        linked = client.post(f"/entries/{entry['id']}/dockhand/link", data={"container": f"{cid}:abc123"},
                             follow_redirects=False)
        after = client.get(f"/entries/{entry['id']}/tab/dockhand").text
        opts_linked = _opts(entry["id"])
        client.post(f"/entries/{entry['id']}/dockhand/link", data={"container": ""})

    assert "Noch kein Container verknüpft" in before and "grafana/grafana:11" in before
    assert linked.headers["location"].endswith("#dockhand")
    assert opts_linked["dockhand_connection_id"] == cid and opts_linked["dockhand_container_id"] == "abc123"
    assert "Verknüpfung lösen" in after and "Up 2 days" in after
    assert _opts(entry["id"])["dockhand_container_id"] is None


def test_kuma_link_from_tab_refuses_monitor_of_other_entry(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        cid = models.create_uptimekuma_connection(label="kuma", url="http://kuma.invalid:3001", username="a",
                                                  secret=settings.encrypt_secret("p"), api_key=None,
                                                  verify_tls=0, enabled=1)
        first = make_entry(name="a.int.example.invalid")
        second = make_entry(name="b.int.example.invalid")
        ok = client.post(f"/entries/{first['id']}/kuma/link", data={"connection_id": cid, "monitor_id": 5},
                         follow_redirects=False)
        taken = client.post(f"/entries/{second['id']}/kuma/link", data={"connection_id": cid, "monitor_id": 5},
                            follow_redirects=False)
        unlinked = client.post(f"/entries/{first['id']}/kuma/unlink", data={"entry_tab": "kuma"},
                               follow_redirects=False)

    assert ok.headers["location"].endswith("#kuma")
    assert "error=" in taken.headers["location"]
    assert _opts(second["id"]) == {}
    assert unlinked.headers["location"].endswith("#kuma")
    assert _opts(first["id"]) == {}


def test_termix_tab_shows_status_and_fix_returns_to_tab(monkeypatch, capsys):
    fake = _FakeTermixClient(hosts=[{"id": 4, "name": "nas", "ip": "10.0.0.5", "port": 22}])
    monkeypatch.setattr("app.main.build_termix_client", lambda row: fake)
    with TestClient(app) as client:
        _login(client, capsys)
        cid = models.create_termix_connection(label="tmx", url="http://termix.invalid:8080",
                                              secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
        host = _host()
        tab = client.get(f"/entries/{host['id']}/tab/termix").text
        resp = client.post(f"/termix/{cid}/fix-ip", data={"entry_id": host["id"], "host_id": 4, "entry_tab": "termix"},
                           follow_redirects=False)

    assert "mit IP hinterlegt" in tab
    assert fake.renamed == [(4, "nas.int.example.invalid")]
    assert resp.headers["location"].startswith(f"/entries/{host['id']}?msg=")
    assert resp.headers["location"].endswith("#termix")


def test_updates_tab_shows_pending_updates(monkeypatch, capsys):
    fake = _FakeDashboard(systems=[{"id": 2, "name": "NAS", "hostname": "nas.int.example.invalid", "updateCount": 3}])
    monkeypatch.setattr("app.main.build_dashboard", lambda row: fake)
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_dashboard(kind="linux_update_dashboard", label="ludash", url="http://ludash.invalid:3001",
                                username="admin", secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=1)
        host = _host()
        tab = client.get(f"/entries/{host['id']}/tab/updates").text

    assert "mit Domainnamen hinterlegt" in tab and "3 Updates" in tab


def test_dashy_tab_lists_places_and_remove_returns_to_tab(monkeypatch, capsys):
    board = {"files": ["conf.yml"], "title": "Homelab", "pages": [
        {"name": "Homelab", "file": "conf.yml", "path": "conf.yml", "editable": True, "error": None, "sections": [
            {"name": "Apps", "items": [{"title": "App", "url": "http://app.int.example.invalid"}]},
        ]},
    ]}
    fake = _FakeDashy(board)
    monkeypatch.setattr("app.main.build_dashy_client", lambda row: fake)
    with TestClient(app) as client:
        _login(client, capsys)
        cid = models.create_dashy_connection(label="dashy", url="http://dashy.invalid:4000",
                                             secret=settings.encrypt_secret("t"), verify_tls=0, enabled=1)
        entry = make_entry()
        tab = client.get(f"/entries/{entry['id']}/tab/dashy").text
        removed = client.post(f"/dashy/{cid}/remove", data={
            "entry_tab": "dashy", "entry_id": entry["id"], "file": "conf.yml", "section_index": 0,
            "item_index": 0, "url": "http://app.int.example.invalid"}, follow_redirects=False)
        added = client.post(f"/dashy/{cid}/add", data={
            "entry_tab": "dashy", "entry_id": entry["id"], "icon_mode": "favicon",
            "target": json.dumps({"mode": "section", "file": "conf.yml", "index": 0, "name": "Apps"})},
            follow_redirects=False)

    assert "Homelab ›" in tab and "Apps" in tab and "Entfernen" in tab
    assert fake.removed == [("conf.yml", 0, 0, "http://app.int.example.invalid")]
    assert removed.headers["location"].endswith("#dashy")
    assert len(fake.added) == 1 and added.headers["location"].endswith("#dashy")


def test_history_tab_lists_audit_events_of_entry(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        entry = make_entry(name="app.invalid")
        client.post(f"/entries/{entry['id']}", data={
            "type": "service", "name": "app.invalid", "name_mode": "full", "enabled": "on",
            "target_address": "10.0.0.12", "target_port": "8080", "scheme": "http"})
        page = client.get(f"/entries/{entry['id']}").text

    history = page.split('data-tab-panel="verlauf"', 1)[1]
    assert "eintrag_geaendert" in history and "10.0.0.12" in history


def test_kuma_tab_suggests_matching_free_monitor(monkeypatch, capsys):
    from tests.test_uptimekuma_routes import METRICS, MONITORS, _FakeKuma, _setup
    from app import uptimekuma
    uptimekuma.clear_cache()
    fake = _FakeKuma(MONITORS, METRICS)
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        cid, ids = _setup(monkeypatch, fake)
        # Monitor 6 (NAS ping) gehört schon einem anderen Eintrag — darf nicht zur Auswahl stehen.
        client.post(f"/uptimekuma/{cid}/link", data={"link": f"{ids['nas']}:6"})
        tab = client.get(f"/entries/{ids['service']}/tab/kuma").text
    uptimekuma.clear_cache()

    assert "Passender Monitor gefunden" in tab and "Grafana" in tab
    assert "NAS ping" not in tab and "Gruppe-X" not in tab
    assert f"/uptimekuma/{cid}/create?entry_id={ids['service']}&amp;entry_tab=kuma" in tab


# --- Verknüpfungs-Punkte an den Reitern -----------------------------------------

def _states(links):
    return {k: v["state"] for k, v in links.items()}


def test_quick_links_from_database():
    from app.main import entry_links_quick
    npm = make_target("npm", label="npm1")
    make_target("pihole", label="ph1")
    entry = make_entry()
    host = _host(options=json.dumps({"proxmox_source_id": 1, "proxmox_node": "pve"}))

    before = _states(entry_links_quick(entry))
    models.upsert_mapping(entry["id"], npm["id"], "17")
    after = _states(entry_links_quick(models.get_entry(entry["id"])))
    run = models.create_run(trigger="test", dry_run=False)
    time.sleep(0.01)
    models.add_action(run, "update", "error", "kaputt", target_id=npm["id"], entry_id=entry["id"])
    failed = entry_links_quick(models.get_entry(entry["id"]))

    assert before["proxy"] == "warn" and before["dns"] == "none"  # noch nicht übertragen / kein eigener DNS-Eintrag
    assert after["proxy"] == "ok"
    assert failed["proxy"]["state"] == "error" and "npm1" in failed["proxy"]["title"]
    host_links = _states(entry_links_quick(host))
    assert host_links["docker"] == "ok" and host_links["dns"] == "warn"
    assert "kuma" not in before and "termix" not in host_links  # keine Verbindung → kein Punkt


def test_links_route_checks_integrations(monkeypatch, capsys):
    monkeypatch.setattr("app.main.build_termix_client",
                        lambda row: _FakeTermixClient(hosts=[{"id": 4, "name": "nas", "ip": "10.0.0.5"}]))
    monkeypatch.setattr("app.main.build_dashboard", lambda row: _FakeDashboard(
        systems=[{"id": 2, "name": "NAS", "hostname": "nas.int.example.invalid", "updateCount": 0}]))
    monkeypatch.setattr("app.main.build_dashy_client", lambda row: _FakeDashy({"files": [], "title": "", "pages": []}))
    monkeypatch.setattr("app.main.build_dockhand_client", lambda row: _FakeDockhandClient(
        environments=[{"id": 1, "name": "d"}], containers_by_env={1: []}))
    monkeypatch.setattr("app.existence.check_entry", lambda entry: {"findings": [], "errors": [], "checked": 0})
    enc = settings.encrypt_secret("x")
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_termix_connection(label="tmx", url="http://t.invalid", secret=enc, verify_tls=0, enabled=1)
        models.create_dashboard(kind="linux_update_dashboard", label="lu", url="http://l.invalid", username="a",
                                secret=enc, verify_tls=0, enabled=1)
        models.create_dashy_connection(label="dashy", url="http://d.invalid", secret=enc, verify_tls=0, enabled=1)
        dh = models.create_dockhand_connection(label="dh", url="http://dh.invalid", secret=enc, verify_tls=0, enabled=1)
        host = _host()
        service = make_entry(options=json.dumps({"dockhand_connection_id": dh, "dockhand_container_id": "weg"}))
        page = client.get(f"/entries/{host['id']}").text
        host_links = client.get(f"/entries/{host['id']}/links").json()
        service_links = client.get(f"/entries/{service['id']}/links").json()

    assert 'data-state="loading"' in page and "nicht verknüpft" in page  # Punkt wartet, Legende steht
    assert host_links["termix"]["state"] == "warn"      # nur per IP hinterlegt
    assert host_links["updates"]["state"] == "ok"       # per Domainname, keine Updates offen
    assert host_links["dashy"]["state"] == "none"
    assert service_links["dockhand"]["state"] == "error"  # verknüpfter Container existiert nicht mehr
    assert all(v["state"] != "loading" for v in host_links.values())


def test_dockhand_link_is_by_environment_and_name_and_survives_a_new_container_id(monkeypatch, capsys):
    """Verknüpft wird über Umgebung und Namen: Ein neu angelegter Container (neue ID) bleibt verknüpft —
    auch ohne geladenen Update-Stand, und auch wenn eine andere Umgebung gerade nicht antwortet."""
    from app.dockhand import DockhandError

    class _OneEnvDown(_FakeDockhandClient):
        def list_containers(self, env_id):
            if env_id == 2:
                raise DockhandError("dh1: Umgebung aus")
            return super().list_containers(env_id)

    grafana = {"id": "abc123", "name": "grafana", "image": "grafana/grafana:11", "state": "running", "status": "Up 2 days"}
    fake = _OneEnvDown(environments=[{"id": 2, "name": "aus"}, {"id": 1, "name": "docker01"}],
                       containers_by_env={1: [grafana, {**grafana, "id": "r1", "name": "redis"}]})
    monkeypatch.setattr("app.main.build_dockhand_client", lambda row: fake)
    with TestClient(app) as client:
        _login(client, capsys)
        cid = models.create_dockhand_connection(label="dh1", url="http://dockhand.invalid:3000",
                                                secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
        entry, other = make_entry(), make_entry(name="redis.int.example.invalid")
        form = client.get(f"/entries/{entry['id']}/tab/dockhand").text
        client.post(f"/entries/{entry['id']}/dockhand/link", data={"container": f"{cid}:1:abc123:grafana"})
        client.post(f"/entries/{other['id']}/dockhand/link", data={"container": f"{cid}:1:r1:redis"})
        linked = _opts(entry["id"])

        fake._containers_by_env[1] = [{**grafana, "id": "neu999", "status": "Up 5 seconds"},
                                      {**grafana, "id": "r2", "name": "redis"}]
        after = client.get(f"/entries/{entry['id']}/tab/dockhand").text
        links = client.get(f"/entries/{entry['id']}/links").json()

        fake._containers_by_env[1] = []
        gone = client.get(f"/entries/{entry['id']}/tab/dockhand").text

    assert f'value="{cid}:1:abc123:grafana"' in form
    assert linked["dockhand_container_name"] == "grafana" and linked["dockhand_environment_id"] == 1
    assert "Up 5 seconds" in after and "nicht gefunden" not in after and "Verknüpfung lösen" in after
    assert "bereits bei redis.int.example.invalid" in after          # der Nachbar zählt auch nach seinem ID-Wechsel
    assert links["dockhand"]["state"] != "error"
    assert _opts(entry["id"])["dockhand_container_id"] == "neu999"   # ID nachgeführt
    assert "nicht gefunden" in gone and "<b>grafana</b>" in gone


def test_entry_form_carries_container_name_and_environment(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        cid = models.create_dockhand_connection(label="dh1", url="http://dockhand.invalid:3000",
                                                secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
        new_form = client.get(f"/entries/new?type=service&dockhand_connection_id={cid}&dockhand_container_id=c1"
                              "&dockhand_environment_id=4&dockhand_container_name=immich_server").text
        client.post("/entries/new", data={
            "type": "service", "name": "immich.invalid", "enabled": "on", "target_address": "10.0.0.20",
            "target_port": "2283", "scheme": "http", "dockhand_connection_id": str(cid), "dockhand_container_id": "c1",
            "dockhand_container_name": "immich_server", "dockhand_environment_id": "4"})
        entry = models.get_entry_by_name("immich.invalid")
        created = _opts(entry["id"])
        # der Hub hat inzwischen die neue ID nachgeführt; das Formular im Browser ist älter
        models.update_entry(entry["id"], options={**created, "dockhand_container_id": "c2"})
        edit_form = client.get(f"/entries/{entry['id']}").text
        client.post(f"/entries/{entry['id']}", data={
            "type": "service", "name": "immich.invalid", "name_mode": "full", "enabled": "on", "target_address": "10.0.0.20",
            "target_port": "2283", "scheme": "http", "dockhand_connection_id": str(cid), "dockhand_container_id": "c1",
            "dockhand_container_name": "immich_server", "dockhand_environment_id": "4"})

    assert 'name="dockhand_container_name" value="immich_server"' in new_form
    assert 'name="dockhand_environment_id" value="4"' in new_form
    assert created["dockhand_container_name"] == "immich_server" and created["dockhand_environment_id"] == 4
    assert 'name="dockhand_container_name" value="immich_server"' in edit_form and 'name="dockhand_container_id" value="c2"' in edit_form
    saved = _opts(entry["id"])
    assert saved["dockhand_container_id"] == "c2" and saved["dockhand_container_name"] == "immich_server"
