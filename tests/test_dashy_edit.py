"""Dashy: Einträge bearbeiten/verschieben, Abschnitte bearbeiten, IP als
Beschreibung — gegen eine im Speicher nachgebildete Dashy-REST-API, damit
der echte DashyClient (Lesen-Ändern-Schreiben) mitgetestet wird."""
import copy
import json
import re
from urllib.parse import unquote

import httpx
from fastapi.testclient import TestClient

from app import dashy, models, settings
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


class FakeDashyApi:
    def __init__(self, files):
        self.files = copy.deepcopy(files)
        self.writes = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        parts = [unquote(p) for p in request.url.raw_path.decode().split("?")[0].strip("/").split("/")][2:]  # nach api/config
        body = json.loads(request.content) if request.content else None
        if request.method != "GET":
            self.writes.append((request.method, "/".join(parts)))
        if not parts:
            return httpx.Response(200, json={"files": list(self.files)})
        name = parts[0]
        if request.method == "GET":
            return httpx.Response(200, json=self.files[name])
        if request.method == "PUT" and len(parts) == 1:
            self.files[name] = body
        elif request.method == "PUT":
            self.files[name][parts[1]] = body
        elif request.method == "POST" and parts[1:] == ["sections"]:
            self.files[name].setdefault("sections", []).append(body)
        elif request.method == "PATCH":
            self.files[name]["sections"][int(parts[2])].update(body)
        elif request.method == "DELETE":
            del self.files[name]["sections"][int(parts[2])]["items"][int(parts[4])]
        return httpx.Response(200, json={"ok": True})


FILES = {
    "conf.yml": {"pageInfo": {"title": "Homelab"}, "pages": [{"name": "Medien", "path": "medien.yml"}], "sections": [
        {"name": "Apps", "icon": "fas fa-box", "items": [
            {"title": "Grafana", "url": "https://grafana.home.lan", "icon": "favicon", "statusCheck": True,
             "tags": ["monitoring"]},
            {"title": "Fremd", "url": "https://github.com", "description": "Code"},
        ]},
        {"name": "Netz", "items": []},
    ]},
    "medien.yml": {"pageInfo": {"title": "Medien"}, "sections": [{"name": "Streaming", "items": []}]},
}


def _setup(monkeypatch):
    fake = FakeDashyApi(FILES)
    monkeypatch.setattr("app.main.build_dashy_client", lambda row: dashy.DashyClient(
        row, client=httpx.Client(base_url=row["url"], transport=httpx.MockTransport(fake.handle))))
    settings.set("managed_zone", "home.lan")
    cid = models.create_dashy_connection(label="dashy", url="http://dashy.invalid", secret=settings.encrypt_secret("t"),
                                         verify_tls=0, enabled=1)
    entry_id = models.create_entry(type="service", name="grafana.home.lan", enabled=1, explicit_dns=0,
                                   target_address="10.1.2.5", target_port=3000, scheme="https", options=None, note=None)
    return fake, cid, entry_id


def _target(file, index, name):
    return json.dumps({"mode": "section", "file": file, "index": index, "name": name})


def test_edit_in_place_keeps_unknown_fields(monkeypatch, capsys):
    fake, cid, entry_id = _setup(monkeypatch)
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/dashy/{cid}/item?file=conf.yml&section=0&item=0").text
        resp = client.post(f"/dashy/{cid}/item", data={
            "file": "conf.yml", "section_index": 0, "item_index": 0, "original_url": "https://grafana.home.lan",
            "title": "Grafana Dashboards", "url": "https://grafana.home.lan", "description": "10.1.2.5:3000",
            "icon": "hl-grafana", "open_in": "sametab", "target": _target("conf.yml", 0, "Apps")}, follow_redirects=False)

    assert "IP 10.1.2.5:3000" in page and "Homelab › Apps" in page   # IP-Knopf, aktueller Abschnitt
    assert re.search(r'<option value="[^"]*&#34;index&#34;: 0[^"]*" selected>Apps', page)
    item = fake.files["conf.yml"]["sections"][0]["items"][0]
    assert item == {"title": "Grafana Dashboards", "url": "https://grafana.home.lan", "icon": "hl-grafana",
                    "target": "sametab", "description": "10.1.2.5:3000", "tags": ["monitoring"]}  # Status-Check aus
    assert fake.writes == [("PUT", "conf.yml")]
    assert resp.headers["location"].startswith(f"/dashy/{cid}/browse")


def test_move_to_other_section_and_page(monkeypatch, capsys):
    fake, cid, entry_id = _setup(monkeypatch)
    base = {"file": "conf.yml", "section_index": 0, "item_index": 0, "original_url": "https://grafana.home.lan",
            "title": "Grafana", "url": "https://grafana.home.lan", "status_check": "on",
            "entry_tab": "dashy", "entry_id": entry_id}
    with TestClient(app) as client:
        _login(client, capsys)
        same_file = client.post(f"/dashy/{cid}/item", data={**base, "target": _target("conf.yml", 1, "Netz")},
                                follow_redirects=False)
        moved = dict(fake.files["conf.yml"]["sections"][1]["items"][0])
        client.post(f"/dashy/{cid}/item", data={**base, "section_index": 1,
                                                "target": _target("medien.yml", 0, "Streaming")})

    assert moved["title"] == "Grafana" and moved["statusCheck"] is True
    assert same_file.headers["location"].endswith("#dashy")  # zurück zum Reiter am Eintrag
    assert fake.files["conf.yml"]["sections"][1]["items"] == []
    assert [i["title"] for i in fake.files["conf.yml"]["sections"][0]["items"]] == ["Fremd"]
    assert fake.files["medien.yml"]["sections"][0]["items"][0]["url"] == "https://grafana.home.lan"


def test_edit_refuses_changed_item(monkeypatch, capsys):
    fake, cid, _ = _setup(monkeypatch)
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post(f"/dashy/{cid}/item", data={
            "file": "conf.yml", "section_index": 0, "item_index": 0, "original_url": "https://anders.lan",
            "title": "X", "url": "https://x", "target": _target("conf.yml", 0, "Apps")}, follow_redirects=False)
    assert "error=" in resp.headers["location"] and not fake.writes


def test_sections_edit_move_delete_add(monkeypatch, capsys):
    fake, cid, _ = _setup(monkeypatch)
    with TestClient(app) as client:
        _login(client, capsys)
        client.post(f"/dashy/{cid}/section", data={"action": "edit", "file": "conf.yml", "index": 1,
                                                   "expected_name": "Netz", "name": "Netzwerk", "icon": "fas fa-network-wired",
                                                   "collapsed": "on"})
        client.post(f"/dashy/{cid}/section", data={"action": "up", "file": "conf.yml", "index": 1, "expected_name": "Netzwerk"})
        names_after_move = [s["name"] for s in fake.files["conf.yml"]["sections"]]
        stale = client.post(f"/dashy/{cid}/section", data={"action": "delete", "file": "conf.yml", "index": 0,
                                                           "expected_name": "Apps"}, follow_redirects=False)
        client.post(f"/dashy/{cid}/section", data={"action": "delete", "file": "conf.yml", "index": 0, "expected_name": "Netzwerk"})
        client.post(f"/dashy/{cid}/section", data={"action": "add", "file": "medien.yml", "name": "Musik"})
        page = client.get(f"/dashy/{cid}/browse").text

    assert names_after_move == ["Netzwerk", "Apps"]
    assert "error=" in stale.headers["location"]  # Index 0 heißt inzwischen „Netzwerk“
    assert [s["name"] for s in fake.files["conf.yml"]["sections"]] == ["Apps"]
    assert [s["name"] for s in fake.files["medien.yml"]["sections"]] == ["Streaming", "Musik"]
    assert "Abschnitt bearbeiten" in page and "Musik" in page


def test_section_edit_sets_icon_and_collapsed(monkeypatch, capsys):
    fake, cid, _ = _setup(monkeypatch)
    with TestClient(app) as client:
        _login(client, capsys)
        client.post(f"/dashy/{cid}/section", data={"action": "edit", "file": "conf.yml", "index": 0,
                                                   "expected_name": "Apps", "name": "Apps", "icon": "", "collapsed": "on"})
    section = fake.files["conf.yml"]["sections"][0]
    assert "icon" not in section and section["displayData"] == {"collapsed": True}


def test_ip_as_description(monkeypatch, capsys):
    fake, cid, entry_id = _setup(monkeypatch)
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/dashy/{cid}/browse").text
        client.post(f"/dashy/{cid}/describe")
        # Schnell-Hinzufügen ohne Beschreibungsfeld → IP; Formular mit Feld → Eingabe gilt
        client.post(f"/dashy/{cid}/add", data={"entry_id": entry_id, "icon_mode": "favicon",
                                               "target": _target("medien.yml", 0, "Streaming")})
        client.post(f"/dashy/{cid}/add", data={"entry_id": entry_id, "icon_mode": "favicon", "description": "eigene",
                                               "target": _target("medien.yml", 0, "Streaming")})
        add_form = client.get(f"/dashy/{cid}/add?entry_id={entry_id}").text

    assert "IP als Beschreibung ergänzen (1)" in page
    items = fake.files["conf.yml"]["sections"][0]["items"]
    assert items[0]["description"] == "10.1.2.5:3000" and items[1]["description"] == "Code"  # Fremdes bleibt
    streaming = fake.files["medien.yml"]["sections"][0]["items"]
    assert [i.get("description") for i in streaming] == ["10.1.2.5:3000", "eigene"]
    assert 'value="10.1.2.5:3000"' in add_form


def test_ip_description_helper():
    from app.main import _entry_ip_description
    assert _entry_ip_description({"type": "host", "name": "nas.lan", "target_address": "10.0.0.5"}) == "10.0.0.5"
    assert _entry_ip_description({"type": "service", "name": "a.lan", "target_address": "10.0.0.6", "target_port": 8080}) == "10.0.0.6:8080"
    assert _entry_ip_description({"type": "host", "name": "vps.example.com", "target_address": "vps.example.com"}) == ""
    assert _entry_ip_description({"type": "service", "name": "x.example.com", "target_address": "", "target_port": None}) == ""
