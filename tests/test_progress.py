"""Fortschritt der Aktualisieren-Knöpfe: Tracker, HTTP-Schritte, Middleware, Routen (app/progress.py)."""
import re
import threading
import time

import httpx
from fastapi.testclient import TestClient

from app import backup, hardware, models, progress, settings, update_status
from app.main import app
from tests.conftest import make_entry

PID = "test-progress-0001"


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _texts(pid=PID):
    return [(i["kind"], i["state"], i["text"]) for i in progress.snapshot(pid)["items"]]


def test_ohne_kennung_ist_alles_wirkungslos():
    progress.phase("egal")
    progress.note("egal")
    progress.plan(3)
    progress.tick()
    with progress.step("egal"):
        pass
    assert progress.current() is None and progress.detach() is None
    assert progress.snapshot("unbekannt-0001")["known"] is False


def test_abschnitte_schritte_und_zaehler():
    with progress.track(PID) as tracker:
        progress.plan(2)
        progress.phase("Erster Abschnitt")
        with progress.step("warten"):
            pass
        progress.tick()
        progress.phase("Zweiter Abschnitt")          # schließt den ersten
        progress.fail("nicht erreichbar")
        progress.note("letzter Stand bleibt")
        try:
            with progress.step("scheitert"):
                raise RuntimeError("kaputt")
        except RuntimeError:
            pass
        assert not tracker.snapshot()["finished"]
    snap = progress.snapshot(PID)
    assert snap["finished"] and snap["total"] == 2 and snap["done"] == 1 and snap["errors"] == 2
    assert _texts() == [("phase", "done", "Erster Abschnitt"), ("wait", "done", "warten"),
                        ("phase", "error", "Zweiter Abschnitt"), ("note", "done", "letzter Stand bleibt"),
                        ("wait", "error", "scheitert")]
    assert "nicht erreichbar" in snap["items"][2]["detail"] and "kaputt" in snap["items"][4]["detail"]


def test_http_anfragen_werden_zu_warteschritten_und_geheimes_bleibt_draussen():
    def answer(request):
        return httpx.Response(500 if request.url.path == "/kaputt" else 200, json={})

    with progress.track(PID):
        client = httpx.Client(base_url="http://dockhand.invalid", transport=httpx.MockTransport(answer),
                              event_hooks=progress.http_hooks("Keller"))
        client.get("/api/containers", params={"env": 3, "token": "streng-geheim"})
        client.get("/kaputt")
    items = progress.snapshot(PID)["items"]
    snap = progress.snapshot(PID)
    assert [(i["state"], i["text"]) for i in items] == [("done", "Keller: hat geantwortet"), ("warn", "Keller: antwortet mit Fehlercode")]
    assert snap["errors"] == 0 and snap["warnings"] == 1     # ein Fehlercode allein ist kein gescheiterter Schritt
    assert items[0]["detail"] == "GET /api/containers?env=3&token=… · Antwort 200"
    assert "streng-geheim" not in str(items) and items[1]["detail"].endswith("Antwort 500")


def test_ausbleibende_antwort_wird_als_fehler_abgeschlossen():
    def answer(request):
        raise httpx.ConnectError("weg")

    with progress.track(PID):
        client = httpx.Client(base_url="http://x.invalid", transport=httpx.MockTransport(answer), event_hooks=progress.http_hooks("Keller"))
        try:
            client.get("/a")
        except httpx.ConnectError:
            pass
        assert _texts() == [("wait", "running", "Keller: wartet auf Antwort")]   # noch offen …
    assert _texts() == [("wait", "error", "Keller: keine Antwort")]              # … am Ende als Fehler geschlossen


def test_hintergrundauftrag_uebernimmt_den_tracker():
    with progress.track(PID):
        tracker = progress.detach()
    assert not progress.snapshot(PID)["finished"] and progress.snapshot(PID)["detached"]

    def job():
        with progress.adopt(tracker):
            progress.phase("im Hintergrund")

    thread = threading.Thread(target=job)
    thread.start()
    thread.join()
    assert progress.snapshot(PID)["finished"] and _texts() == [("phase", "done", "im Hintergrund")]


def test_bind_traegt_den_tracker_in_einen_thread():
    seen = []
    with progress.track(PID):
        thread = threading.Thread(target=progress.bind(lambda: seen.append(progress.current())))
        thread.start()
        thread.join()
    assert seen and seen[0] is progress.get(PID)


def test_update_abruf_meldet_seine_schritte(capsys, monkeypatch):
    models.create_dashboard(kind="linux_update_dashboard", label="lud", url="http://lud.invalid", username="a",
                            secret=settings.encrypt_secret("p"), verify_tls=0, enabled=1)

    class Fake:
        def list_systems(self):
            return [{"id": 1, "hostname": "a"}]

        def close(self):
            pass

    monkeypatch.setattr("app.dashboards.build_dashboard", lambda row: Fake())
    with TestClient(app) as client:
        _login(client, capsys)
        assert client.get(f"/progress/{PID}").json()["known"] is False
        resp = client.post("/update-status/refresh?next=/list", headers={"X-Progress-Id": PID}, follow_redirects=False)
        # Weiterleitung wird zu 200 + Ziel im Kopf, damit das Skript erst nach dem letzten Schritt weitergeht
        assert resp.status_code == 200 and resp.headers["x-progress-location"].startswith("/list?msg=") and "location" not in resp.headers
        snap = client.get(f"/progress/{PID}").json()
        assert snap["finished"] and snap["total"] == 1 and snap["done"] == 1 and snap["errors"] == 0
        texts = [i["text"] for i in snap["items"]]
        assert texts[0] == "Update Dashboard „lud“: Systeme und Paket-Updates lesen" and "1 Systeme gelesen" in texts
        assert "Verknüpfungen der Dienste mit ihren Containern prüfen" in texts
        # ohne Kennung bleibt es die gewöhnliche Weiterleitung
        plain = client.post("/update-status/refresh?next=/list", follow_redirects=False)
        assert plain.status_code == 303 and plain.headers["location"].startswith("/list?msg=")
        assert client.get("/progress/zu-kurz").status_code == 400


def test_abfrage_nur_angemeldet():
    with TestClient(app) as client:
        assert client.get(f"/progress/{PID}", follow_redirects=False).status_code in (302, 303, 307)


def test_neu_einlesen_hebt_die_seite_auf_und_gibt_sie_genau_einmal_heraus(capsys, monkeypatch):
    cid = models.create_termix_connection(label="tmx", url="http://termix.invalid", secret=settings.encrypt_secret("x"),
                                          verify_tls=0, enabled=1)
    calls = []

    class Fake:
        def list_hosts(self):
            calls.append(1)
            return []

        def close(self):
            pass

    monkeypatch.setattr("app.main.build_termix_client", lambda row: Fake())
    with TestClient(app) as client:
        _login(client, capsys)
        first = client.get(f"/termix/{cid}/browse", headers={"X-Progress-Id": PID, "X-Progress-Capture": "1"})
        assert first.status_code == 200 and len(calls) == 1
        again = client.get(f"/termix/{cid}/browse?_progress_result={PID}")
        assert again.text == first.text and len(calls) == 1            # aus der Ablage, Termix nicht noch einmal gefragt
        third = client.get(f"/termix/{cid}/browse?_progress_result={PID}")
        assert third.status_code == 200 and len(calls) == 2            # nur einmal — danach wird neu gerechnet

        client.get(f"/termix/{cid}/browse", headers={"X-Progress-Id": "test-progress-0002", "X-Progress-Capture": "1"})
        assert len(calls) == 3
    with TestClient(app) as other:                                     # fremde Sitzung bekommt die Seite nicht
        assert other.get(f"/termix/{cid}/browse?_progress_result=test-progress-0002", follow_redirects=False).status_code != 200


def test_hardware_auslesen_laeuft_im_hintergrund_weiter(capsys, monkeypatch):
    host = make_entry(type="host", name="server.int.example.invalid", target_address="10.0.0.70", target_port=None, scheme=None)
    release = threading.Event()

    def slow_collect(entry):
        release.wait(5)
        return {"kind": "server", "errors": ["Dockhand: nicht erreichbar"], "path": []}

    monkeypatch.setattr(hardware, "collect", slow_collect)
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post(f"/entries/{host['id']}/hardware/refresh", headers={"X-Progress-Id": PID}, follow_redirects=False)
        assert resp.headers["x-progress-location"].endswith("#hardware")
        snap = client.get(f"/progress/{PID}").json()
        assert snap["detached"] and not snap["finished"]                # Antwort da, Arbeit läuft noch
        release.set()
        for _ in range(100):
            snap = client.get(f"/progress/{PID}").json()
            if snap["finished"]:
                break
            time.sleep(0.05)
        assert snap["finished"] and snap["errors"] == 1
        texts = [i["text"] for i in snap["items"]]
        assert texts[0] == "Proxmox, Dockhand und UniFi nach dieser Maschine fragen" and "Stand speichern" in texts


def test_backup_abruf_ohne_quelle_sagt_das(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/backup/refresh", data={"next": "/backup"}, headers={"X-Progress-Id": PID}, follow_redirects=False)
        assert resp.headers["x-progress-location"].startswith("/backup")
        texts = [i["text"] for i in client.get(f"/progress/{PID}").json()["items"]]
        assert texts[0] == "Keine aktive Proxmox-Quelle — nichts abzurufen"


def test_knoepfe_sind_markiert_und_das_skript_ist_eingebunden(capsys):
    host = make_entry(type="host", name="server.int.example.invalid", target_address="10.0.0.70", target_port=None, scheme=None)
    models.create_dashboard(kind="linux_update_dashboard", label="lud", url="http://lud.invalid", username="a",
                            secret=settings.encrypt_secret("p"), verify_tls=0, enabled=0)
    with TestClient(app) as client:
        _login(client, capsys)
        home = client.get("/").text
        assert "/static/progress.js" in home
        assert 'data-progress="Mit NPM und Pi-hole abgleichen"' in client.get("/list").text
        assert 'data-progress="Selbsttest"' in client.get("/selftest").text
        assert 'data-progress="Hardware auslesen"' in client.get(f"/entries/{host['id']}/tab/hardware").text
        assert "hubProgress.fetch" in client.get("/static/entry_tabs.js").text   # „Neu laden“ in den Reitern
    assert "/static/progress.js" not in TestClient(app).get("/login").text


def test_tracker_werden_begrenzt_und_vergessen():
    for n in range(progress.MAX_TRACKERS + 5):
        progress.start(f"voll-{n:08d}")
    assert len(progress._trackers) <= progress.MAX_TRACKERS and progress.get("voll-00000000") is None
    tracker = progress.start(PID)
    for n in range(progress.MAX_ITEMS + 20):
        tracker.note(str(n))
    assert len(tracker.snapshot()["items"]) == progress.MAX_ITEMS
