import json
import re

import respx
from fastapi.testclient import TestClient
from httpx import Response

from app import models, settings, update_status
from app.main import app

DOCKHAND_BASE = "http://dockhand.invalid:3000"


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_index_shows_open_link_for_services(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_entry(
            type="service", name="app.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.5", target_port=8080, scheme="https", options=None, note=None,
        )
        resp = client.get("/list")

        assert resp.status_code == 200
        assert 'href="https://app.int.invalid"' in resp.text
        assert ">Öffnen<" in resp.text


def test_pages_say_when_no_update_source_is_configured(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        for path in ("/list", "/"):
            resp = client.get(path)
            assert "Update-Stand:" in resp.text and "eingerichtet" in resp.text
            assert "Updates aktualisieren" not in resp.text


def _dockhand_with_update(host=None):
    connection_id = models.create_dockhand_connection(
        label="dh1", url=DOCKHAND_BASE, secret=settings.encrypt_secret("dh_x"),
        verify_tls=0, enabled=1,
    )
    respx.get(f"{DOCKHAND_BASE}/api/environments").mock(return_value=Response(200, json=[
        {"id": 1, "name": "e1", "host": host, "publicIp": host}]))
    respx.get(f"{DOCKHAND_BASE}/api/containers/pending-updates", params={"env": "1"}).mock(
        return_value=Response(200, json={"environmentId": 1, "pendingUpdates": [
            {"containerId": "c1", "containerName": "nginx", "currentImage": "nginx:1",
             "checkedAt": "now", "hasImageUpdate": True},
        ]})
    )
    respx.get(f"{DOCKHAND_BASE}/api/containers", params={"env": "1", "all": "true"}).mock(
        return_value=Response(200, json=[{"id": "c1", "name": "nginx", "image": "nginx:1", "state": "running", "ports": []}]))
    return connection_id


@respx.mock
def test_index_shows_update_badge_after_refresh(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        connection_id = _dockhand_with_update()
        models.create_entry(
            type="service", name="nginx.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.5", target_port=8080, scheme="http",
            options={"dockhand_connection_id": connection_id, "dockhand_container_id": "c1"}, note=None,
        )

        # vor dem ersten Abruf: Seite wartet nicht, sagt aber Bescheid
        assert "wird gerade geladen" in client.get("/list").text

        refresh_resp = client.post("/update-status/refresh?next=/list", follow_redirects=False)
        assert refresh_resp.status_code == 303 and "Update-Stand+aktualisiert" in refresh_resp.headers["location"]

        resp = client.get("/list")
        assert "Update verfügbar" in resp.text and "1 Docker-Umgebung in Dockhand" in resp.text


@respx.mock
def test_docker_machine_shows_container_updates_on_overview_list_and_topology(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        _dockhand_with_update(host="10.0.0.5")   # Umgebung über die Adresse der Maschine zugeordnet
        host_id = models.create_entry(
            type="host", name="docker.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
        )
        update_status.refresh()

        home = client.get("/").text
        assert "1 Container-Update" in home and "Neues Image laut Dockhand: nginx" in home
        assert "1 Container" in client.get("/list").text
        node = client.get("/topology/data").json()["nodes"][0]
        assert node["containerUpdates"] == 1 and node["containerNames"] == ["nginx"] and node["hasUpdate"] is True
        assert "nginx" in client.get(f"/entries/{host_id}/tab/updates").text


@respx.mock
def test_refresh_errors_are_shown_on_the_page(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_dockhand_connection(label="dh-down", url=DOCKHAND_BASE, secret=settings.encrypt_secret("dh_x"),
                                          verify_tls=0, enabled=1)
        respx.get(f"{DOCKHAND_BASE}/api/environments").mock(return_value=Response(500, json={"error": "kaputt"}))

        resp = client.post("/update-status/refresh?next=/", follow_redirects=True)

        assert "Update-Stand nicht abrufbar" in resp.text and "dh-down" in resp.text


def test_topology_data_includes_has_update_flag(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_entry(
            type="host", name="nas.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None,
        )
        data = client.get("/topology/data").json()

        assert data["nodes"][0]["hasUpdate"] is False


@respx.mock
def test_assignment_page_links_systems_and_environments(capsys):
    DASH = "http://ludash.invalid:3001"
    with TestClient(app) as client:
        _login(client, capsys)
        _dockhand_with_update()   # Umgebung „e1“ ohne Adresse
        dashboard_id = models.create_dashboard(kind="linux_update_dashboard", label="ludash", url=DASH, username="admin",
                                               secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=1)
        respx.get(f"{DASH}/api/health").mock(return_value=Response(200, json={}, headers={"set-cookie": "ludash_csrf=c; Path=/"}))
        respx.post(f"{DASH}/api/auth/login").mock(return_value=Response(200, json={"status": "ok"}))
        respx.get(f"{DASH}/api/systems").mock(return_value=Response(200, json={"systems": [
            {"id": 7, "hostname": "10.9.9.9", "name": "Kathi Docker", "updateCount": 12, "securityCount": 3}]}))
        host_id = models.create_entry(type="host", name="host.kathi-docker.int.invalid", enabled=1, explicit_dns=0,
                                      target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None)
        update_status.refresh()

        page = client.get("/updates/assign").text
        assert "Kathi Docker" in page and "12 Pakete" in page and "e1" in page
        assert f'<option value="{host_id}" selected>' in page       # Vorschlag über den Namen
        assert "Jetzt zuordnen" in client.get("/list").text

        client.post("/updates/assign/system", data={"entry_id": host_id, "dashboard_id": dashboard_id, "system_id": "7"})
        client.post("/updates/assign/environment", data={"entry_id": host_id, "connection_id": "1", "environment_id": "1"})
        host = models.get_entry(host_id)
        assert update_status.host_update_count(host) == 12 and update_status.host_container_updates(host)["count"] == 1
        page = client.get("/updates/assign").text
        assert "Alle Systeme gehören zu einer Maschine" in page and "Von Hand verknüpfte Systeme" in page

        # Bearbeiten der Maschine verliert die Hand-Zuordnung nicht; „lösen“ entfernt sie
        client.post(f"/entries/{host_id}", data={"name": "kathi-docker", "name_mode": "short", "target_address": "10.0.0.5", "enabled": "on"})
        assert update_status.system_link(models.get_entry(host_id)) == (dashboard_id, 7)
        client.post("/updates/assign/system", data={"entry_id": host_id})
        assert update_status.host_update_count(models.get_entry(host_id)) is None


@respx.mock
def test_container_update_runs_in_background_and_relinks(capsys, monkeypatch):
    import time

    # Das Nachziehen absichtlich bremsen: der Auftrag darf erst als beendet gelten, wenn der
    # Stand aufgefrischt ist — sonst sieht man „Aktualisiert“ neben dem alten Stand.
    relink = update_status.sync_links
    monkeypatch.setattr(update_status, "sync_links", lambda: (time.sleep(0.3), relink())[1])

    with TestClient(app) as client:
        _login(client, capsys)
        connection_id = _dockhand_with_update(host="10.0.0.5")
        host_id = models.create_entry(type="host", name="docker.int.invalid", enabled=1, explicit_dns=0,
                                      target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None)
        service_id = models.create_entry(type="service", name="nginx.int.invalid", enabled=1, explicit_dns=0,
                                         target_address="10.0.0.5", target_port=8080, scheme="http", note=None,
                                         options={"dockhand_connection_id": connection_id, "dockhand_container_id": "c1"})
        update_status.refresh()
        tab = client.get(f"/entries/{host_id}/tab/updates").text
        assert "Ausgewählte aktualisieren" in tab and 'value="c1"' in tab
        assert "Image aktualisieren" in client.get(f"/entries/{service_id}/tab/dockhand").text

        # Dockhand wie es ist: Der Container bekommt eine neue ID und behält den Namen — die Meldung
        # „Update verfügbar“ bleibt aber unter der ALTEN ID stehen, bis Dockhand selbst wieder prüft.
        updated = []

        def batch_update(request):
            updated.append(json.loads(request.content))
            return Response(200, json={"success": True, "summary": {"total": 1, "success": 1, "failed": 0},
                                       "results": [{"containerId": "c9", "containerName": "nginx", "success": True}]})

        update = respx.post(f"{DOCKHAND_BASE}/api/containers/batch-update", params={"env": "1"}).mock(side_effect=batch_update)
        respx.get(f"{DOCKHAND_BASE}/api/containers", params={"env": "1", "all": "true"}).mock(
            side_effect=lambda request: Response(200, json=[{"id": "c9" if updated else "c1", "name": "nginx", "image": "nginx:1",
                                                             "state": "running", "ports": []}]))

        started = client.post(f"/entries/{host_id}/updates/containers", data={"container": "c1"}, follow_redirects=False)
        assert "Aktualisierung+gestartet" in started.headers["location"]
        for _ in range(100):
            job = update_status.container_job(connection_id, 1)
            if job and job["state"] != "running":
                break
            time.sleep(0.05)

        assert job["state"] == "done" and update.called and updated == [{"containerIds": ["c1"]}]
        opts = update_status._entry_options(models.get_entry(service_id))
        assert opts["dockhand_container_id"] == "c9" and opts["dockhand_container_name"] == "nginx"   # ID nachgeführt
        container = update_status.service_container(models.get_entry(service_id))
        assert container["id"] == "c9" and container["has_update"] is False   # die alte Meldung gilt dem neuen nicht
        tab = client.get(f"/entries/{service_id}/tab/dockhand").text
        assert "nicht gefunden" not in tab and "aktuell" in tab and "Image aktualisieren" not in tab
        assert update_status.host_container_updates(models.get_entry(host_id))["count"] == 0
        assert "Aktualisiert" in client.get(f"/entries/{host_id}/tab/updates").text
        # ohne offenes Update gibt es nichts anzustoßen
        again = client.post(f"/entries/{host_id}/updates/containers", follow_redirects=False)
        assert "kein+Image-Update" in again.headers["location"]


def test_package_update_starts_builtin_playbook(monkeypatch, capsys):
    from app import ansible

    submitted = []
    monkeypatch.setattr(ansible, "submit", lambda run_id: submitted.append(run_id))
    with TestClient(app) as client:
        _login(client, capsys)
        host_id = models.create_entry(type="host", name="nas.int.invalid", enabled=1, explicit_dns=0,
                                      target_address="10.0.0.5", target_port=None, scheme=None, options=None, note=None)
        credential_id = models.create_ansible_credential(label="root", kind="password", username="root",
                                                         secret=settings.encrypt_secret("pw"), public_key=None,
                                                         become_method="sudo", become_secret=None)
        missing = client.post(f"/entries/{host_id}/updates/packages", data={}, follow_redirects=False)
        assert "Zugangsdaten" in missing.headers["location"] and not submitted

        started = client.post(f"/entries/{host_id}/updates/packages", data={"credential_id": credential_id}, follow_redirects=False)
        assert started.headers["location"] == f"/ansible/runs/{submitted[0]}"
        run = models.get_ansible_run(submitted[0])
        assert run["playbook"] == ansible.BUILTIN_PREFIX + "system_update.yml" and "nas.int.invalid" in run["hosts"]
