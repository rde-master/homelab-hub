"""Von einer Maschine aus einen Dienst anlegen: Reiter „Dienste“, vorbelegtes Formular,
Container aus Dockhand als Dienst übernehmen."""
import json
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app import models, settings
from app.main import app
from tests.conftest import make_entry
from tests.test_dockhand_routes import _FakeDockhandClient, _login


def _host(**opts):
    host = make_entry(type="host", name="docker1", target_address="10.0.0.40", target_port=None, scheme=None)
    if opts:
        models.update_entry(host["id"], options=opts)
    return models.get_entry(host["id"])


def test_services_tab_new_form_prefilled_and_indicator(capsys):
    host = _host()
    make_entry(name="app", target_address="10.0.0.40", target_port=8080)
    make_entry(name="other", target_address="10.0.0.99", target_port=80)
    with TestClient(app) as client:
        _login(client, capsys)
        edit = client.get(f"/entries/{host['id']}").text
        assert 'data-tab="dienste"' in edit and "1 Dienst auf dieser Maschine" in edit
        assert f"from_host={host['id']}" in edit  # Knopf „Dienst anlegen“ in der Kopfzeile

        tab = client.get(f"/entries/{host['id']}/tab/dienste").text
        assert ">app<" in tab and ">other<" not in tab and "Neuen Dienst auf dieser Maschine" in tab

        form = client.get(f"/entries/new?type=service&from_host={host['id']}").text
        assert 'value="10.0.0.40"' in form and "Dienst auf docker1" in form
        # Ein Dienst ohne Maschine hat keinen Reiter „Dienste“
        service = models.list_entries(type_="service")[0]
        assert 'data-tab="dienste"' not in client.get(f"/entries/{service['id']}").text


def test_dockhand_containers_offered_as_services(capsys, monkeypatch):
    cid = models.create_dockhand_connection(label="dh", url="http://dockhand.invalid",
                                            secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
    host = _host(docker_connection_id=cid, docker_environment_id=3)
    make_entry(name="grafana", target_address="10.0.0.40", target_port=3000, options=json.dumps(
        {"dockhand_connection_id": cid, "dockhand_container_id": "c-grafana"}))
    fake = _FakeDockhandClient(
        containers_by_env={3: [{"id": "c-grafana", "name": "grafana", "image": "grafana/grafana", "state": "running"},
                               {"id": "c-cloud", "name": "Nextcloud App", "image": "nextcloud:29", "state": "running"},
                               {"id": "c-db", "name": "postgres", "image": "postgres:16", "state": "exited"}]},
        inspect_by_id={"c-cloud": {"NetworkSettings": {"Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8081"}]}}}})
    monkeypatch.setattr("app.main.build_dockhand_client", lambda row: fake)
    with TestClient(app) as client:
        _login(client, capsys)
        tab = client.get(f"/entries/{host['id']}/tab/dienste").text
        assert "Container aus Dockhand (dh)" in tab and "schon als Dienst" in tab and "exited" in tab
        link = next(part.split('"')[0] for part in tab.split('href="')[1:] if "c-cloud" in part)
        query = parse_qs(urlparse(link.replace("&amp;", "&")).query)
        assert query["address"] == ["10.0.0.40"] and query["port"] == ["8081"]
        assert query["dockhand_container_id"] == ["c-cloud"] and query["from_host"] == [str(host["id"])]
        assert query["name"][0] == "nextcloud-app"
        form = client.get(link.replace("&amp;", "&")).text
        assert 'value="8081"' in form and "c-cloud" in form


def test_host_page_shows_services_overview(capsys):
    host = _host()
    make_entry(name="app", target_address="10.0.0.40", target_port=8080)
    make_entry(name="alt", target_address="docker1", target_port=9000, enabled=0)
    empty = make_entry(type="host", name="leer", target_address="10.0.0.41", target_port=None, scheme=None)
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/entries/{host['id']}").text
        overview = page[page.index("Dienste auf dieser Maschine"):page.index('id="entry-tabs"')]
        assert ">app<" in overview and ":8080" in overview and ">alt<" in overview and "opacity-60" in overview
        assert "noch keiner" in client.get(f"/entries/{empty['id']}").text
        service = models.list_entries(type_="service")[0]
        assert "Dienste auf dieser Maschine" not in client.get(f"/entries/{service['id']}").text


def test_new_service_form_from_host_offers_containers(capsys, monkeypatch):
    cid = models.create_dockhand_connection(label="dh", url="http://dockhand.invalid",
                                            secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
    host = _host(docker_connection_id=cid, docker_environment_id=3)
    plain = make_entry(type="host", name="ohne-docker", target_address="10.0.0.42", target_port=None, scheme=None)
    fake = _FakeDockhandClient(
        containers_by_env={3: [{"id": "c-cloud", "name": "nextcloud", "image": "nextcloud:29", "state": "running"}]},
        inspect_by_id={"c-cloud": {"NetworkSettings": {"Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8081"}]}}}})
    monkeypatch.setattr("app.main.build_dockhand_client", lambda row: fake)
    with TestClient(app) as client:
        _login(client, capsys)
        form = client.get(f"/entries/new?type=service&from_host={host['id']}").text
        assert "Docker-Container auf docker1 übernehmen" in form and "nextcloud:29" in form and ">übernehmen<" in form.replace("</svg>", ">")
        picked = client.get(f"/entries/new?type=service&from_host={host['id']}&name=nextcloud&port=8081"
                            f"&dockhand_connection_id={cid}&dockhand_container_id=c-cloud").text
        assert "übernommen</span>" in picked and 'value="8081"' in picked
        assert "Docker-Container auf" not in client.get(f"/entries/new?type=service&from_host={plain['id']}").text
        assert "Docker-Container auf" not in client.get("/entries/new?type=service").text
