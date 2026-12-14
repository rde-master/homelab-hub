"""Abhängigkeiten: eintragen (ohne Kreis), Auswirkung eines Ausfalls in Übersicht, Handlungsbedarf und Benachrichtigungen."""
import pytest
from fastapi.testclient import TestClient

from app import attention, dependencies, homeassistant, models, overview, update_status
from app.main import app
from tests.conftest import make_entry
from tests.test_dockhand_routes import _login

DOWN = {"label": "offline", "variant": "error", "status": 0, "detail": "", "monitor_url": None}
UP = {"label": "online", "variant": "success", "status": 1, "detail": "", "monitor_url": None}


def _host(name, address):
    return make_entry(type="host", name=name, target_address=address, target_port=None, scheme=None)


@pytest.fixture
def lab():
    """nas ← db ← fotos (Dienste auf web); wiki läuft auf nas; dns steht für sich."""
    e = {"nas": _host("nas.int.example.invalid", "10.0.0.30"), "web": _host("web.int.example.invalid", "10.0.0.20"),
         "dns": _host("dns.int.example.invalid", "10.0.0.2"),
         "db": make_entry(name="db.int.example.invalid", target_address="10.0.0.20", target_port=5432),
         "fotos": make_entry(name="fotos.int.example.invalid", target_address="10.0.0.20", target_port=2283),
         "wiki": make_entry(name="wiki.int.example.invalid", target_address="10.0.0.30", target_port=3000)}
    assert dependencies.add(e["db"]["id"], e["nas"]["id"]) is None
    assert dependencies.add(e["fotos"]["id"], e["db"]["id"]) is None
    return e


def _views(kuma):
    data = overview.build(kuma_for=lambda entry: kuma.get(entry["name"].split(".")[0]), entry_url=lambda entry: None)
    views = {}
    for g in data["groups"]:
        for m in g["machines"]:
            views[m["short"]] = m
            for s in m["services"]:
                views[s["short"]] = s
    return data, views


def test_adding_refuses_circles_and_unknown_entries(lab):
    ids = {k: v["id"] for k, v in lab.items()}
    assert "Kreis" in dependencies.add(ids["nas"], ids["fotos"])               # nas ← db ← fotos
    assert "sich selbst" in dependencies.add(ids["db"], ids["db"])
    assert "nicht (mehr)" in dependencies.add(ids["db"], 9999)
    assert dependencies.add(ids["fotos"], ids["db"]) is None                    # doppelt eintragen schadet nicht
    assert sorted(models.list_dependencies()) == sorted([(ids["db"], ids["nas"]), (ids["fotos"], ids["db"])])

    view = dependencies.view(models.get_entry(ids["nas"]))
    assert [n["name"] for n in view["needed_by"]] == ["db.int.example.invalid"]
    assert [n["name"] for n in view["also"]] == ["fotos.int.example.invalid"]    # mittelbar
    assert {c["name"].split(".")[0] for c in view["choices"]} == {"web", "dns", "wiki"}      # db und fotos ergäben einen Kreis
    assert dependencies.link(models.get_entry(ids["nas"])) == {"state": "ok", "title": "gebraucht von 1"}
    assert dependencies.link(models.get_entry(ids["dns"]))["state"] == "none"

    models.delete_entry(ids["db"])                                              # Abhängigkeiten gehen mit dem Eintrag
    assert models.list_dependencies() == []


def test_outage_marks_everything_that_needs_it(lab):
    quiet, views = _views({"nas": UP, "fotos": UP})
    assert all(v["affected_by"] == [] and v["affects"] == [] for v in views.values())
    assert views["fotos"]["needs"] == [{"id": lab["db"]["id"], "name": "db.int.example.invalid", "short": "db"}]
    assert [n["short"] for n in views["nas"]["needed_by"]] == ["db"] and quiet["stats"]["attention"] == 0

    data, views = _views({"nas": DOWN, "fotos": DOWN, "db": UP})
    nas, db, fotos, wiki, dns = (views[k] for k in ("nas", "db", "fotos", "wiki", "dns"))
    assert nas["affects"] == ["db", "fotos", "wiki"] and "betrifft auch: db, fotos, wiki" in nas["reasons"]
    # db ist überwacht und läuft — aber ohne das NAS nützt sie nichts: Warnung „betroffen“
    assert db["affected_by"] == ["nas"] and db["state"] == "warn" and "betroffen" in [b["label"] for b in db["badges"]]
    # wiki läuft auf dem NAS (keine eingetragene Abhängigkeit nötig) und wird gar nicht überwacht
    assert wiki["affected_by"] == ["nas"] and wiki["state"] == "warn"
    # fotos ist selbst nicht erreichbar: Ursache ist das NAS
    assert fotos["affected_by"] == ["nas"] and fotos["state"] == "error" and "Ursache: nas nicht erreichbar" in fotos["reasons"]
    assert dns["affected_by"] == [] and dns["state"] != "warn"

    # in der Übersicht und unter Handlungsbedarf steht nur die Ursache
    assert [a["name"] for a in data["attention"]] == ["nas.int.example.invalid"]
    offline = [i for i in attention.collect(data) if i["group"] == "offline"]
    assert [(i["title"], i["reason"]) for i in offline] == [
        ("nas.int.example.invalid", "nicht erreichbar — betrifft auch: db, fotos, wiki")]


def test_affected_entries_keep_their_own_matters(lab):
    """Wer betroffen ist, aber daneben ein eigenes Anliegen hat (Update), bleibt aufgeführt."""
    update_status._cache["dockhand:1:envs"] = {5: {"id": 5, "name": "web", "host": None, "public_ip": None, "error": None,
        "containers": [{"id": "c1", "name": "fotos", "image": "fotos:latest", "state": "running", "ports": []}],
        "pending": [{"id": "c1", "name": "fotos", "image": "fotos:latest", "newer": None}]}}
    models.update_entry(lab["fotos"]["id"], options={"dockhand_connection_id": 1, "dockhand_environment_id": 5,
                                                      "dockhand_container_name": "fotos", "dockhand_container_id": "c1"})
    data, views = _views({"nas": DOWN})
    assert views["fotos"]["affected_by"] == ["nas"] and views["fotos"]["has_update"] is True
    assert sorted(a["name"].split(".")[0] for a in data["attention"]) == ["fotos", "nas"]


def test_notifications_name_the_cause_once_and_never_recover_what_was_not_announced(lab):
    kuma = {"nas": UP, "fotos": UP, "db": UP}
    mem: dict = {}

    def step():
        data, _ = _views(kuma)
        events, mem["problems"] = homeassistant.detect(mem, data)
        mem["primed"] = True
        return [(e["type"], e["name"].split(".")[0], e["reason"]) for e in events]

    assert step() == []
    kuma.update(nas=DOWN, fotos=DOWN)                                 # beides zugleich: nur die Ursache wird gemeldet
    assert step() == [("problem", "nas", "nicht erreichbar — betrifft auch: db, fotos, wiki")]
    kuma.update(fotos=UP)                                             # die Folge erholt sich: keine Entwarnung für Ungemeldetes
    assert step() == []
    kuma.update(fotos=DOWN)
    assert step() == []
    kuma.update(nas=UP)                                               # Ursache behoben, fotos ist aber immer noch aus → jetzt eigens
    assert step() == [("problem", "fotos", "nicht erreichbar"), ("recovered", "nas", "wieder erreichbar")]
    kuma.update(nas=DOWN)                                             # fotos war schon gemeldet: bleibt bekannt …
    assert step() == [("problem", "nas", "nicht erreichbar — betrifft auch: db, fotos, wiki")]
    kuma.update(nas=UP, fotos=UP)                                     # … und bekommt deshalb auch seine Entwarnung
    assert sorted(step()) == [("recovered", "fotos", "wieder erreichbar"), ("recovered", "nas", "wieder erreichbar")]


def test_tab_and_routes(lab, capsys):
    ids = {k: v["id"] for k, v in lab.items()}
    with TestClient(app) as client:
        _login(client, capsys)
        tab = client.get(f"/entries/{ids['fotos']}/tab/abhaengig")
        nas_tab = client.get(f"/entries/{ids['nas']}/tab/abhaengig")
        added = client.post(f"/entries/{ids['fotos']}/dependencies", data={"needs": str(ids["dns"])}, follow_redirects=False)
        circle = client.post(f"/entries/{ids['nas']}/dependencies", data={"needs": str(ids["fotos"])}, follow_redirects=False)
        empty = client.post(f"/entries/{ids['fotos']}/dependencies", data={}, follow_redirects=False)
        page = client.get(f"/entries/{ids['fotos']}")
        removed = client.post(f"/entries/{ids['fotos']}/dependencies", data={"remove": str(ids["db"])}, follow_redirects=False)
        home = client.get("/").text

    assert tab.status_code == 200 and "db.int.example.invalid" in tab.text and "web.int.example.invalid" in tab.text
    assert f'<option value="{ids["nas"]}">' in tab.text and f'<option value="{ids["db"]}">' not in tab.text
    assert "fotos.int.example.invalid" in nas_tab.text and "mittelbar" in nas_tab.text
    assert "msg=" in added.headers["location"] and added.headers["location"].endswith("#abhaengig")
    assert "error=" in circle.headers["location"] and "Kreis" in circle.headers["location"]
    assert "error=" in empty.headers["location"]
    assert 'data-tab="abhaengig"' in page.text and "braucht 2" in page.text
    assert "msg=" in removed.headers["location"]
    assert sorted(models.list_dependencies()) == sorted([(ids["db"], ids["nas"]), (ids["fotos"], ids["dns"])])
    assert '"needs"' in home and '"needed_by"' in home
    events = [a["event"] for a in models.list_audit(category="entries")]
    assert "abhaengigkeit_eingetragen" in events and "abhaengigkeit_entfernt" in events
