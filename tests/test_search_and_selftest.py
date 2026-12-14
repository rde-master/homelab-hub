"""Suche über alles (Verzeichnis) und Selbsttest gegen die Verbindungen."""
import re

import respx
from fastapi.testclient import TestClient
from httpx import Response

from app import models, selftest, settings, update_status
from app.main import app
from tests.conftest import make_entry

DOCKHAND = "http://dockhand.invalid:3000"


def _login(client, capsys):
    client.post("/login", data={"username": "admin", "password": re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)})


def test_search_index_lists_entries_connections_and_containers(capsys):
    wiki = make_entry(name="wiki.int.example.invalid", target_address="10.0.0.5", target_port=8080, note="Doku")
    cid = models.create_dockhand_connection(label="Dockhand Keller", url=DOCKHAND, secret=settings.encrypt_secret("x"),
                                            verify_tls=0, enabled=1)
    update_status._cache[f"dockhand:{cid}:envs"] = {1: {"id": 1, "name": "NAS", "host": None, "public_ip": None, "error": None,
                                                        "pending": [], "containers": [
                                                            {"id": "c1", "name": "immich_server", "image": "immich:release",
                                                             "state": "running", "ports": []}]}}
    with TestClient(app) as client:
        assert client.get("/search/index.json", follow_redirects=False).status_code in (302, 303, 401)   # nur angemeldet
        _login(client, capsys)
        items = {i["t"]: i for i in client.get("/search/index.json").json()}
        page = client.get("/list").text

    assert items["wiki.int.example.invalid"] == {"t": "wiki.int.example.invalid", "s": "10.0.0.5:8080",
                                                 "h": f"/entries/{wiki['id']}", "k": "Dienst", "x": "Doku"}
    assert items["Dockhand Keller"]["k"] == "Dockhand" and items["immich_server"]["s"] == "NAS · immich:release"
    assert 'id="cmdk"' in page and "data-search-open" in page and "search.js" in page


@respx.mock
def test_selftest_checks_connections_and_notices_changed_interfaces(capsys):
    models.create_dockhand_connection(label="Dockhand", url=DOCKHAND, secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
    respx.get(f"{DOCKHAND}/api/environments").mock(return_value=Response(200, json=[{"id": 1, "name": "e1"}]))
    respx.get(f"{DOCKHAND}/api/containers", params={"env": "1", "all": "true"}).mock(
        return_value=Response(200, json=[{"id": "c1", "name": "nginx", "image": "nginx:1"}]))
    # die Schnittstelle nennt das Feld plötzlich anders → muss auffallen
    respx.get(f"{DOCKHAND}/api/containers/pending-updates", params={"env": "1"}).mock(
        return_value=Response(200, json={"pendingUpdates": [{"container_id": "c1", "containerName": "nginx", "hasImageUpdate": True}]}))
    models.create_dashy_connection(label="Dashy", url="http://dashy.invalid", secret="", verify_tls=0, enabled=1)
    respx.get("http://dashy.invalid/api/config").mock(return_value=Response(500, json={"message": "kaputt"}))
    respx.get("http://dashy.invalid/api/config/conf.yml").mock(return_value=Response(200, json={"sections": [{}, {}]}))

    with TestClient(app) as client:
        _login(client, capsys)
        assert "Noch nicht gelaufen" in client.get("/selftest").text
        page = client.post("/selftest", follow_redirects=True).text

    checks = {(r["label"], c["name"]): c for s in selftest.last()["sections"] for r in s["rows"] for c in r["checks"]}
    assert checks[("Dockhand", "Container lesen")]["state"] == "ok"
    broken = checks[("Dockhand", "Image-Updates lesen")]
    assert broken["state"] == "error" and "containerId" in broken["detail"] and "Schnittstelle hat sich geändert" in broken["detail"]
    assert checks[("Dashy", "Dateien auflisten")]["state"] == "error"          # ein Fehler hält die übrigen nicht auf
    assert checks[("Dashy", "conf.yml lesen")]["detail"] == "2 Sektionen auf der Startseite"
    assert checks[("Hub", "Datenbank")]["state"] == "ok"
    assert "Schnittstelle hat sich geändert" in page and "Fehler" in page and "Selbsttest" in page
