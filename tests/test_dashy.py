import json

import pytest
import respx
from httpx import Response

from app import dashy, models, settings
from app.dashy import DashyAuthError, DashyClient, DashyError

BASE = "http://dashy.invalid:4000"

MAIN = {
    "pageInfo": {"title": "Homelab"},
    "pages": [{"name": "Kameras", "path": "kameras.yml"}, {"name": "Fern", "path": "https://x.example/fern.yml"},
              {"name": "Weg", "path": "fehlt.yml"}],
    "sections": [{"name": "Monitoring", "items": [{"title": "Grafana", "url": "https://grafana.home.lan"}]},
                 {"name": "Netz", "items": []}],
}
KAMERAS = {"sections": [{"name": "Außen", "items": [{"title": "Hof", "url": "http://10.60.1.4"}]}]}


def make_connection(token="tok", username="", password=""):
    cid = models.create_dashy_connection(label="dashy", url=BASE,
                                         secret=settings.encrypt_secret(token) if token else "",
                                         username=username,
                                         password=settings.encrypt_secret(password) if password else "",
                                         verify_tls=0, enabled=1)
    return models.get_dashy_connection(cid)


def _mock_reads():
    respx.get(f"{BASE}/api/config").mock(return_value=Response(200, json={"success": True,
                                                                          "files": ["conf.yml", "kameras.yml"]}))
    respx.get(f"{BASE}/api/config/conf.yml").mock(return_value=Response(200, json=MAIN))
    respx.get(f"{BASE}/api/config/kameras.yml").mock(return_value=Response(200, json=KAMERAS))


# --- Hilfsfunktionen ---------------------------------------------------------------

def test_page_file_only_for_local_yaml():
    assert dashy.page_file("kameras.yml") == "kameras.yml"
    assert dashy.page_file("/app/user-data/kameras.yaml") == "kameras.yaml"
    assert dashy.page_file("https://x.example/fern.yml") is None
    assert dashy.page_file("notes.txt") is None


def test_page_filename_is_free_and_safe():
    assert dashy.page_filename_for("Home Lab & Büro", ["conf.yml"]) == "home-lab-buero.yml"
    assert dashy.page_filename_for("Home Lab", ["home-lab.yml"]) == "home-lab-2.yml"
    assert dashy.page_filename_for("conf", []) == "conf-2.yml"


def test_match_item_prefers_name_then_ip_port_then_host():
    svc = {"id": 1, "type": "service", "name": "grafana.home.lan", "target_address": "10.1.2.5", "target_port": 3000}
    host = {"id": 2, "type": "host", "name": "host.grafana.home.lan", "target_address": "10.1.2.5", "target_port": None}
    entries = [svc, host]
    assert dashy.match_item("https://Grafana.home.lan/d/abc", entries) is svc
    assert dashy.match_item("http://10.1.2.5:3000", entries) is svc
    assert dashy.match_item("https://10.1.2.5:8006", entries) is host
    assert dashy.match_item("https://other.example", entries) is None
    assert dashy.match_item("", entries) is None


def test_build_item_uses_only_schema_fields():
    item = dashy.build_item("Grafana", "https://grafana.home.lan", icon="hl-grafana", description="Dashboards",
                            status_check=True, allow_insecure=True)
    assert item == {"title": "Grafana", "url": "https://grafana.home.lan", "icon": "hl-grafana", "target": "newtab",
                    "description": "Dashboards", "statusCheck": True, "statusCheckAllowInsecure": True}
    assert "statusCheck" not in dashy.build_item("X", "http://x", status_check=False)


def test_titles_and_icons():
    assert dashy.default_title("host.pihole-main.home.lan") == "Pihole Main"
    assert dashy.default_title("grafana.home.lan") == "Grafana"
    assert dashy.icon_for("hl", "grafana.home.lan") == "hl-grafana"
    assert dashy.icon_for("unsinn", "x") == "favicon"


# --- API-Client --------------------------------------------------------------------

@respx.mock
def test_read_dashboard_with_pages():
    _mock_reads()
    board = DashyClient(make_connection()).read_dashboard()

    names = [p["name"] for p in board["pages"]]
    assert names == ["Homelab", "Kameras", "Fern", "Weg"]
    assert board["pages"][1]["editable"] and board["pages"][1]["sections"][0]["name"] == "Außen"
    assert not board["pages"][2]["editable"] and "außerhalb" in board["pages"][2]["error"]
    assert not board["pages"][3]["editable"] and "nicht gefunden" in board["pages"][3]["error"]


@respx.mock
def test_bearer_token_or_basic_auth():
    route = respx.get(f"{BASE}/api/config").mock(return_value=Response(200, json={"files": []}))
    DashyClient(make_connection(token="geheim")).list_files()
    assert route.calls.last.request.headers["authorization"] == "Bearer geheim"
    DashyClient(make_connection(token="", username="alice", password="pw")).list_files()
    assert route.calls.last.request.headers["authorization"].startswith("Basic ")


@respx.mock
def test_disabled_api_is_explained():
    respx.get(f"{BASE}/api/config").mock(return_value=Response(
        404, json={"success": False, "message": "API not enabled. Set ENABLE_API=true to use the REST API."}))
    with pytest.raises(DashyError, match="ENABLE_API=true"):
        DashyClient(make_connection()).list_files()


@respx.mock
def test_unauthorized_raises_auth_error():
    respx.get(f"{BASE}/api/config").mock(return_value=Response(401, json={"success": False, "message": "Unauthorized"}))
    with pytest.raises(DashyAuthError):
        DashyClient(make_connection()).list_files()


@respx.mock
def test_add_to_existing_section_is_one_patch_with_all_items():
    respx.get(f"{BASE}/api/config/conf.yml").mock(return_value=Response(200, json=MAIN))
    patch = respx.patch(f"{BASE}/api/config/conf.yml/sections/0").mock(return_value=Response(200, json={"success": True}))
    new = [{"title": "Prometheus", "url": "http://prometheus.home.lan"}]

    DashyClient(make_connection()).add_items({"mode": "section", "file": "conf.yml", "index": 0,
                                              "name": "Monitoring"}, new)

    body = json.loads(patch.calls.last.request.content)
    assert [i["title"] for i in body["items"]] == ["Grafana", "Prometheus"]
    assert patch.call_count == 1


@respx.mock
def test_add_refuses_when_section_changed_meanwhile():
    respx.get(f"{BASE}/api/config/conf.yml").mock(return_value=Response(200, json=MAIN))
    patch = respx.patch(f"{BASE}/api/config/conf.yml/sections/0").mock(return_value=Response(200))
    with pytest.raises(DashyError, match="geändert"):
        DashyClient(make_connection()).add_items({"mode": "section", "file": "conf.yml", "index": 0,
                                                  "name": "Umbenannt"}, [{"title": "X", "url": "http://x"}])
    assert patch.call_count == 0


@respx.mock
def test_add_new_section():
    post = respx.post(f"{BASE}/api/config/kameras.yml/sections").mock(return_value=Response(201, json={"success": True}))
    DashyClient(make_connection()).add_items({"mode": "new_section", "file": "kameras.yml", "section": "Innen"},
                                             [{"title": "Flur", "url": "http://10.60.1.9"}])
    assert json.loads(post.calls.last.request.content) == {"name": "Innen", "items": [{"title": "Flur", "url": "http://10.60.1.9"}]}


@respx.mock
def test_add_new_page_creates_file_and_registers_it():
    _mock_reads()
    put_file = respx.put(f"{BASE}/api/config/dienste.yml").mock(return_value=Response(200, json={"success": True}))
    put_pages = respx.put(f"{BASE}/api/config/conf.yml/pages").mock(return_value=Response(200, json={"success": True}))

    where = DashyClient(make_connection()).add_items({"mode": "new_page", "page": "Dienste", "section": "Alle"},
                                                     [{"title": "A", "url": "http://a"}])

    assert json.loads(put_file.calls.last.request.content) == {
        "pageInfo": {"title": "Dienste"}, "sections": [{"name": "Alle", "items": [{"title": "A", "url": "http://a"}]}]}
    pages = json.loads(put_pages.calls.last.request.content)
    assert pages[-1] == {"name": "Dienste", "path": "dienste.yml"} and len(pages) == 4
    assert "dienste.yml" in where


@respx.mock
def test_remove_item_checks_url_first():
    respx.get(f"{BASE}/api/config/conf.yml").mock(return_value=Response(200, json=MAIN))
    delete = respx.delete(f"{BASE}/api/config/conf.yml/sections/0/items/0").mock(return_value=Response(200))
    client = DashyClient(make_connection())

    with pytest.raises(DashyError):
        client.remove_item("conf.yml", 0, 0, "https://anders.home.lan")
    assert delete.call_count == 0
    client.remove_item("conf.yml", 0, 0, "https://grafana.home.lan")
    assert delete.call_count == 1
