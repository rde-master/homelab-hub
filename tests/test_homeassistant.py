"""Home Assistant: Sensoren aus dem Bestand, Übertragung über die REST-API (nur Geändertes, alles neu
nach einem Neustart, Abräumen), Erkennen von Änderungen, Benachrichtigungen und die Seite."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import homeassistant, models, overview, settings, update_status
from app.main import app
from tests.conftest import make_entry
from tests.test_dockhand_routes import _login

UP = {"label": "online", "variant": "success", "status": 1, "detail": "", "monitor_url": None}
DOWN = {"label": "offline", "variant": "error", "status": 0, "detail": "", "monitor_url": None}


class FakeHA:
    """Home Assistant als Attrappe: merkt sich Zustände, Dienstaufrufe und Ereignisse."""

    def __init__(self):
        self.states, self.calls, self.events, self.posts = {}, [], [], 0
        self.fail_notify = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, body = request.url.path, json.loads(request.content or b"null")
        if request.headers.get("authorization") != "Bearer geheim":
            return httpx.Response(401)
        if path == "/api/config":
            return httpx.Response(200, json={"version": "2026.11.1", "location_name": "Zuhause"})
        if path == "/api/services":
            return httpx.Response(200, json=[{"domain": "light", "services": {"turn_on": {}}},
                                             {"domain": "notify", "services": {"mobile_app_pixel": {}, "notify": {}}}])
        if path.startswith("/api/states/"):
            entity = path.rsplit("/", 1)[1]
            if request.method == "GET":
                return httpx.Response(200, json=self.states[entity]) if entity in self.states else httpx.Response(404)
            if request.method == "DELETE":
                self.states.pop(entity, None)
                return httpx.Response(200, json={})
            self.posts += 1
            self.states[entity] = body
            return httpx.Response(201, json=body)
        if path.startswith("/api/services/"):
            if self.fail_notify:
                return httpx.Response(400, text="kein solcher Dienst")
            self.calls.append((path[len("/api/services/"):], body))
            return httpx.Response(200, json=[])
        if path.startswith("/api/events/"):
            self.events.append((path.rsplit("/", 1)[1], body))
            return httpx.Response(200, json={"message": "fired"})
        return httpx.Response(404)


@pytest.fixture
def ha(monkeypatch):
    fake = FakeHA()
    settings.set("ha_url", "http://ha.invalid:8123")
    settings.set("ha_token", settings.encrypt_secret("geheim"))
    monkeypatch.setattr(homeassistant, "build_client", lambda: homeassistant.HomeAssistantClient(
        "http://ha.invalid:8123", settings.decrypt_secret(settings.get("ha_token")),
        client=httpx.Client(base_url="http://ha.invalid:8123", transport=httpx.MockTransport(fake.handle))))
    return fake


@pytest.fixture
def lab(monkeypatch):
    """Zwei Maschinen, zwei Dienste; `lab["kuma"]` stellt die Erreichbarkeit, `lab["reach_ok"]` ihre Verlässlichkeit."""
    nas = make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.0.30", target_port=None, scheme=None)
    web = make_entry(type="host", name="web.int.example.invalid", target_address="10.0.0.20", target_port=None, scheme=None)
    shop = make_entry(name="shop.int.example.invalid", target_address="10.0.0.20", target_port=8080)
    make_entry(name="blog.int.example.invalid", target_address="10.0.0.20", target_port=8081)
    state = {"kuma": {"nas.int.example.invalid": UP, "shop.int.example.invalid": UP}, "reach_ok": True,
             "nas": nas, "web": web, "shop": shop}
    monkeypatch.setattr(homeassistant, "overview_provider", lambda: (
        overview.build(kuma_for=lambda e: state["kuma"].get(e["name"]), entry_url=lambda e: f"https://{e['name']}"),
        state["reach_ok"]))
    monkeypatch.setattr(update_status, "_last_refresh", 1.0)
    return state


def test_entities_from_inventory(lab):
    settings.set("ha_hub_url", "https://hub.example.invalid")
    lab["kuma"]["shop.int.example.invalid"] = DOWN
    data, sensors, reach_ok = homeassistant.collect()
    by_id = {e["entity_id"]: e for e in sensors}
    status = by_id["sensor.homelab_hub_status"]
    assert status["state"] == "fehler" and status["attributes"]["liste"] == ["shop.int.example.invalid: nicht erreichbar"]
    assert status["attributes"]["maschinen"] == 2 and status["attributes"]["hub"] == "https://hub.example.invalid"
    assert by_id["binary_sensor.homelab_hub_problem"]["state"] == "on"
    assert by_id["binary_sensor.homelab_hub_problem"]["attributes"]["device_class"] == "problem"
    assert by_id["sensor.homelab_hub_offline"]["state"] == 1 and by_id["sensor.homelab_hub_offline"]["attributes"]["erreichbar"] == 1
    assert by_id["sensor.homelab_hub_dienste"]["state"] == 2
    nas = by_id["sensor.homelab_hub_maschine_nas"]
    assert nas["state"] == "ok" and nas["attributes"]["erreichbar"] is True and nas["attributes"]["adresse"] == "10.0.0.30"
    assert nas["attributes"]["hub"] == f"https://hub.example.invalid/entries/{lab['nas']['id']}"
    assert by_id["sensor.homelab_hub_maschine_web"]["attributes"]["dienste"] == ["shop", "blog"]
    assert by_id["sensor.homelab_hub_bereich_eigenstaendige_geraete"]["state"] == "fehler"
    assert not any("_dienst_" in e for e in by_id)   # Dienste einzeln: erst mit Schalter
    settings.set("ha_push_services", "1")
    settings.set("ha_push_machines", "0")
    by_id = {e["entity_id"]: e for e in homeassistant.collect()[1]}
    assert by_id["sensor.homelab_hub_dienst_shop"]["state"] == "fehler" and "sensor.homelab_hub_maschine_nas" not in by_id
    assert by_id["sensor.homelab_hub_dienst_shop"]["attributes"]["maschine"] == "web"
    assert homeassistant.slug("Eigenständige Geräte / Süd") == "eigenstaendige_geraete_sued"


def test_push_sends_changes_only_and_cleans_up(ha, lab):
    first = homeassistant.push()
    assert first["ok"] and first["entities"] == first["changed"] == len(ha.states) and first["events"] == 0
    assert ha.states["sensor.homelab_hub_status"]["state"] == "ok" and "stand" in ha.states["sensor.homelab_hub_status"]["attributes"]
    # nichts geändert: nur das Lebenszeichen
    ha.posts = 0
    second = homeassistant.push()
    assert second["changed"] == 1 and ha.posts == 1
    # Home Assistant neu gestartet: alles ist weg → alles neu
    ha.states.clear()
    assert homeassistant.push()["changed"] == first["entities"] and "sensor.homelab_hub_maschine_nas" in ha.states
    # Maschine gelöscht: ihr Sensor wird abgeräumt
    models.delete_entry(lab["nas"]["id"])
    result = homeassistant.push()
    assert result["removed"] == 1 and "sensor.homelab_hub_maschine_nas" not in ha.states
    assert homeassistant.memory()["last"]["ok"]


def test_notifications_on_change_and_recovery(ha, lab):
    settings.set("ha_notify_services", "persistent_notification,mobile_app_pixel")
    settings.set("ha_hub_url", "https://hub.example.invalid")
    lab["kuma"]["nas.int.example.invalid"] = DOWN
    assert homeassistant.push()["sent"] == 0 and ha.calls == [] and ha.events == []   # erster Lauf: nur merken

    lab["kuma"]["shop.int.example.invalid"] = DOWN
    result = homeassistant.push()
    assert result["events"] == 1 and result["sent"] == 2
    (bell, bell_data), (phone, phone_data) = ha.calls
    assert bell == "persistent_notification/create" and bell_data["title"] == "Homelab Hub: shop ist nicht erreichbar"
    assert f"https://hub.example.invalid/entries/{lab['shop']['id']}" in bell_data["message"]
    assert phone == "notify/mobile_app_pixel" and phone_data["message"] == "Dienst shop.int.example.invalid: nicht erreichbar"
    assert phone_data["data"]["clickAction"].endswith(f"/entries/{lab['shop']['id']}") and phone_data["data"]["tag"]
    assert ha.events == [(homeassistant.EVENT_TYPE, {
        "type": "problem", "kind": "offline", "name": "shop.int.example.invalid", "what": "Dienst", "state": "error",
        "reason": "nicht erreichbar", "title": "Homelab Hub: shop ist nicht erreichbar",
        "url": f"https://hub.example.invalid/entries/{lab['shop']['id']}"})]

    # Uptime Kuma selbst nicht abrufbar: keine falsche Entwarnung
    ha.calls.clear()
    lab["kuma"].clear()
    lab["reach_ok"] = False
    assert homeassistant.push()["events"] == 0 and ha.calls == []
    # wirklich wieder da → Entwarnung für beide
    lab["reach_ok"] = True
    lab["kuma"].update({"nas.int.example.invalid": UP, "shop.int.example.invalid": UP})
    assert homeassistant.push()["events"] == 2
    assert sorted(c[1]["title"] for c in ha.calls if c[0].startswith("notify/")) == [
        "Homelab Hub: nas ist wieder erreichbar", "Homelab Hub: shop ist wieder erreichbar"]
    # Entwarnung abgewählt → nichts mehr; Ereignis kommt trotzdem
    ha.calls.clear()
    settings.set("ha_notify_kinds", "offline")
    lab["kuma"]["nas.int.example.invalid"] = DOWN
    assert homeassistant.push()["sent"] == 2
    lab["kuma"]["nas.int.example.invalid"] = UP
    before = len(ha.events)
    assert homeassistant.push()["sent"] == 2 - 2 and len(ha.events) == before + 1


def test_batch_updates_and_failed_runs(ha, lab, monkeypatch):
    settings.set("ha_notify_services", "mobile_app_pixel")
    settings.set("ha_notify_kinds", "offline,updates,sync,ansible")
    for n in range(5):
        make_entry(name=f"app{n}.int.example.invalid", target_address="10.0.0.30", target_port=9000 + n)
    homeassistant.push()
    # fünf auf einmal offline → eine Sammelmeldung
    for n in range(5):
        lab["kuma"][f"app{n}.int.example.invalid"] = DOWN
    assert homeassistant.push()["sent"] == 1
    assert ha.calls[-1][1]["title"] == "Homelab Hub: 5 nicht erreichbar" and "app0, app1" in ha.calls[-1][1]["message"]

    # Updates: gemeldet, sobald der Stand geladen ist — ohne geladenen Stand bleibt der alte stehen
    info = {"count": 4, "security": 1, "reboot": False, "reachable": True, "checked": None, "check_error": None,
            "system": "nas", "system_id": 1, "dashboard_id": 1}
    monkeypatch.setattr(update_status, "host_update_info", lambda e: info if e["name"].startswith("nas") else None)
    assert homeassistant.push()["sent"] == 1 and ha.calls[-1][1]["message"].endswith("4 Paket-Updates verfügbar")
    monkeypatch.setattr(update_status, "host_update_info", lambda e: None)
    monkeypatch.setattr(update_status, "_last_refresh", None)
    homeassistant.push()
    assert any(k.endswith("|updates") for k in homeassistant.memory()["problems"])

    # fehlgeschlagener Abgleich und Ansible-Lauf
    run_id = models.create_run(trigger="schedule", dry_run=0)
    models.finish_run(run_id, "error", {"fehler": "NPM nicht erreichbar"})
    ansible_id = models.create_ansible_run(repo_id=None, repo_label="eingebaut", playbook="builtin:docker_install.yml",
                                           credential_label="root", hosts=json.dumps([{"name": "web.int.example.invalid"}]),
                                           check_mode=0, trigger="manual", status="failed", output="", created_at=models.now())
    result = homeassistant.push()
    titles = [c[1]["title"] for c in ha.calls[-2:]]
    assert result["sent"] == 2 and titles == ["Homelab Hub: Abgleich fehlgeschlagen",
                                              "Homelab Hub: Ansible-Lauf fehlgeschlagen (docker_install.yml)"]
    assert "auf web" in ha.calls[-1][1]["message"] and ansible_id
    assert homeassistant.push()["events"] == 0   # nur einmal


def test_errors_are_reported(ha, lab):
    settings.set("ha_notify_services", "mobile_app_weg")
    homeassistant.push()
    lab["kuma"]["nas.int.example.invalid"] = DOWN
    ha.fail_notify = True
    result = homeassistant.push()
    assert result["ok"] and "mobile_app_weg" in result["error"]   # Sensoren kamen an, die Nachricht nicht
    settings.set("ha_token", settings.encrypt_secret("falsch"))
    result = homeassistant.push()
    assert not result["ok"] and "401" in result["error"] and homeassistant.memory()["last"]["error"] == result["error"]


def test_page_settings_and_actions(ha, lab, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/homeassistant").text
        assert "Zuhause" in page and "Version 2026.11.1" in page and "notify.mobile_app_pixel" in page
        assert "sensor.homelab_hub_maschine_nas" in page and 'href="/homeassistant"' in page
        assert "event_type: homelab_hub_event" in page and "sensor.homelab_hub_status" in page

        resp = client.post("/homeassistant/settings", data={
            "ha_url": "http://ha.invalid:8123/", "ha_token": "", "ha_verify_tls": "on", "ha_enabled": "on",
            "ha_prefix": "Mein Lab", "ha_push_minutes": "2", "ha_push_machines": "on", "ha_hub_url": "https://hub.example.invalid/",
            "notify_service": ["persistent_notification", "mobile_app_pixel"], "notify_extra": "notify.familie",
            "kind": ["offline", "backup"]}, follow_redirects=False)
        assert resp.status_code == 303
        assert settings.get("ha_prefix") == "mein_lab" and settings.get("ha_push_minutes") == "2"
        assert settings.get("ha_notify_services") == "persistent_notification,mobile_app_pixel,familie"
        assert settings.get("ha_notify_kinds") == "offline,backup" and settings.get("ha_hub_url") == "https://hub.example.invalid"
        assert settings.get("ha_fire_events") == "0" and settings.decrypt_secret(settings.get("ha_token")) == "geheim"
        bad = client.post("/homeassistant/settings", data={"ha_url": "ftp://x"}, follow_redirects=False)
        assert "error=" in bad.headers["location"] and settings.get("ha_url") == "http://ha.invalid:8123"

        assert "Verbindung+steht" in client.post("/homeassistant/check", follow_redirects=False).headers["location"]
        location = client.post("/homeassistant/push", follow_redirects=False).headers["location"]
        assert "Sensoren+%C3%BCbertragen" in location and "sensor.mein_lab_status" in ha.states
        location = client.post("/homeassistant/test", follow_redirects=False).headers["location"]
        assert "Testnachricht+an+3" in location
        assert [c[1]["title"] for c in ha.calls] == ["Homelab Hub: Testnachricht"] * 3
        assert "gesendet" in client.get("/homeassistant").text


def test_state_changes_trigger_a_prompt_push(monkeypatch):
    """Update-Abruf, Backup-Abruf, Abgleich und Ansible melden „geändert“ — der Zeitplan überträgt dann gleich."""
    from app import notify, scheduler

    calls = []
    monkeypatch.setattr(scheduler, "push_homeassistant_soon", lambda *a, **k: calls.append(1))
    update_status.refresh()
    assert calls == [1]

    def broken(*a, **k):
        raise RuntimeError("Scheduler kaputt")
    monkeypatch.setattr(scheduler, "push_homeassistant_soon", broken)
    notify.changed()   # darf den Auslöser nie stören
