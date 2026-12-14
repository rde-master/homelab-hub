"""Pushover: Benachrichtigungen bei Änderungen (eigenes Gedächtnis neben Home Assistant), Senden, Seite."""
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from app import homeassistant, models, pushover, settings
from app.main import app
from tests.test_dockhand_routes import _login
from tests.test_homeassistant import DOWN, UP, lab  # noqa: F401 - lab ist eine Fixture


class FakePushover:
    def __init__(self):
        self.sent: list[dict] = []
        self.validated = 0
        self.problem: tuple[int, dict] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        fields = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if self.problem:
            return httpx.Response(self.problem[0], json=self.problem[1])
        if fields.get("token") != "app-token" or fields.get("user") != "user-key":
            return httpx.Response(400, json={"status": 0, "errors": ["application token is invalid"]})
        if request.url.path == "/1/users/validate.json":
            self.validated += 1
            return httpx.Response(200, json={"status": 1, "devices": ["iphone", "ipad"]})
        self.sent.append(fields)
        return httpx.Response(200, json={"status": 1, "request": "r1"})


@pytest.fixture
def po(monkeypatch):
    fake = FakePushover()
    settings.set("pushover_token", settings.encrypt_secret("app-token"))
    settings.set("pushover_user", settings.encrypt_secret("user-key"))
    settings.set("pushover_enabled", "1")
    monkeypatch.setattr(pushover, "_client", lambda: httpx.Client(base_url=pushover.API,
                                                                 transport=httpx.MockTransport(fake.handle)))
    return fake


def test_changes_are_reported_once_with_link_and_priority(po, lab):  # noqa: F811
    settings.set("ha_hub_url", "https://hub.example.invalid")
    lab["kuma"]["nas.int.example.invalid"] = DOWN
    first = pushover.run()
    assert first["ok"] and first["sent"] == 0 and po.sent == []        # erster Lauf: nur merken

    lab["kuma"]["shop.int.example.invalid"] = DOWN
    result = pushover.run()
    assert result["events"] == 1 and result["sent"] == 1
    message = po.sent[0]
    assert message["title"] == "Homelab Hub: shop ist nicht erreichbar"
    assert message["message"] == "Dienst shop.int.example.invalid: nicht erreichbar"
    assert message["url"] == f"https://hub.example.invalid/entries/{lab['shop']['id']}" and message["priority"] == "0"
    assert pushover.run()["sent"] == 0 and len(po.sent) == 1               # nichts zweimal

    # Entwarnung normal, neuer Ausfall auf Wunsch mit hoher Priorität
    settings.set("pushover_urgent", "1")
    lab["kuma"]["shop.int.example.invalid"] = UP
    pushover.run()
    assert po.sent[-1]["title"] == "Homelab Hub: shop ist wieder erreichbar" and po.sent[-1]["priority"] == "0"
    lab["kuma"]["shop.int.example.invalid"] = DOWN
    pushover.run()
    assert po.sent[-1]["priority"] == "1"

    # Uptime Kuma selbst nicht abrufbar: keine falsche Entwarnung
    before = len(po.sent)
    lab["kuma"].clear()
    lab["reach_ok"] = False
    assert pushover.run()["events"] == 0 and len(po.sent) == before


def test_selection_device_and_independence_from_home_assistant(po, lab):  # noqa: F811
    settings.set("pushover_kinds", "backup")
    settings.set("pushover_device", "iphone")
    pushover.run()
    lab["kuma"]["nas.int.example.invalid"] = DOWN
    result = pushover.run()
    assert result["events"] == 1 and result["sent"] == 0 and po.sent == []   # „nicht erreichbar“ ist abgewählt
    assert homeassistant.memory() == {}                                         # eigenes Gedächtnis

    settings.set("pushover_kinds", "offline,sync")
    lab["kuma"]["shop.int.example.invalid"] = DOWN
    run_id = models.create_run(trigger="manual", dry_run=0)
    models.finish_run(run_id, "aborted", {})
    assert pushover.run()["sent"] == 2
    assert {m["title"] for m in po.sent} == {"Homelab Hub: shop ist nicht erreichbar", "Homelab Hub: Abgleich abgebrochen"}
    assert all(m["device"] == "iphone" and "url" not in m for m in po.sent)   # ohne Adresse des Hubs kein Link


def test_errors_are_kept_and_nothing_is_lost_silently(po, lab):  # noqa: F811
    pushover.run()
    po.problem = (400, {"status": 0, "errors": ["user identifier is invalid"]})
    lab["kuma"]["nas.int.example.invalid"] = DOWN
    result = pushover.run()
    assert result["ok"] is False and result["error"] == "Pushover lehnt ab: user identifier is invalid"
    assert pushover.memory()["last"]["error"] and any(a["event"] == "senden_fehlgeschlagen" for a in models.list_audit(category="pushover"))
    po.problem = (429, {"status": 0})
    with pytest.raises(pushover.PushoverError, match="Monatslimit"):
        pushover.send_test()

    settings.set("pushover_enabled", "0")
    po.problem = None
    pushover.run_scheduled()
    assert po.sent == []                      # ausgeschaltet: der Zeitplan tut nichts
    settings.set("pushover_user", "")
    assert pushover.run()["error"].startswith("Pushover ist nicht eingerichtet")


def test_page_settings_check_and_test_message(po, lab, capsys):  # noqa: F811
    settings.set("pushover_enabled", "0")
    settings.set("pushover_token", "")
    settings.set("pushover_user", "")
    with TestClient(app) as client:
        _login(client, capsys)
        empty = client.get("/pushover")
        half = client.post("/pushover/settings", data={"pushover_enabled": "on", "kind": ["offline"]}, follow_redirects=False)
        bad = client.post("/pushover/settings", data={"ha_hub_url": "hub.example"}, follow_redirects=False)
        saved = client.post("/pushover/settings", data={
            "pushover_enabled": "on", "pushover_token": "app-token", "pushover_user": "user-key", "pushover_urgent": "on",
            "kind": ["offline", "backup", "unbekannt"], "ha_hub_url": "https://hub.example.invalid/"}, follow_redirects=False)
        page = client.get("/pushover")
        check = client.post("/pushover/check", follow_redirects=False)
        test = client.post("/pushover/test", follow_redirects=False)
        ran = client.post("/pushover/run", follow_redirects=False)
        kept = client.post("/pushover/settings", data={"pushover_enabled": "on", "kind": ["offline"]}, follow_redirects=False)

    assert empty.status_code == 200 and "Token und Schlüssel eintragen" in empty.text
    assert "error=" in half.headers["location"] and "error=" in bad.headers["location"]
    assert "msg=" in saved.headers["location"]
    assert "app-token" not in page.text and "user-key" not in page.text and "Jetzt nachsehen" in page.text
    assert "iphone" in check.headers["location"] and po.validated == 1
    assert "msg=" in test.headers["location"] and po.sent[0]["title"] == "Homelab Hub: Testnachricht"
    assert po.sent[0]["url"] == "https://hub.example.invalid/"
    assert "msg=" in ran.headers["location"]
    assert "msg=" in kept.headers["location"] and pushover.configured()      # leere Felder lassen die Zugangsdaten stehen
    assert settings.get("pushover_kinds") == "offline" and settings.get("pushover_urgent") == "0"
    logged = str(models.list_audit(category="pushover"))
    assert "app-token" not in logged and "user-key" not in logged


def test_state_changes_reach_pushover_promptly(monkeypatch):
    from app import scheduler

    jobs = []
    monkeypatch.setattr(scheduler._scheduler, "add_job", lambda fn, **kw: jobs.append(kw["id"]))
    monkeypatch.setattr(type(scheduler._scheduler), "running", property(lambda self: True))
    scheduler.push_homeassistant_soon()
    assert jobs == []
    settings.set("pushover_token", settings.encrypt_secret("t"))
    settings.set("pushover_user", settings.encrypt_secret("u"))
    settings.set("pushover_enabled", "1")
    scheduler.push_homeassistant_soon()
    assert jobs == ["pushover-soon"]
