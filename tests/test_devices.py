"""Geräte im Netz: merken, was UniFi sieht; Neues markieren, melden, abhaken."""
import json

from fastapi.testclient import TestClient

from app import attention, devices, discover, homeassistant, models, overview, settings
from app.main import app
from app.sources import SourceError
from app.sources.base import Candidate
from tests.conftest import make_entry
from tests.test_dockhand_routes import _login


def _unifi(label="haus"):
    return models.create_source(kind="unifi", label=label, url=f"https://{label}.invalid", username=None,
                                secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)


def _client(name, ip, mac, wired=True):
    return {"name": name, "ip": ip, "mac": mac, "extra": {"wired": wired}}


def _names(status=None):
    return sorted(d["name"] for d in models.list_net_devices(status))


def test_first_read_is_the_baseline_and_later_arrivals_are_new():
    source = _unifi()
    switch = {"mac": "AA:00:00:00:00:01", "name": "Switch", "model": "USW-24", "ip": "10.0.0.2", "type": "usw"}
    first = devices.record(source, [_client("NAS", "10.0.5.8", "aa:00:00:00:00:08"), _client("ohne-mac", "10.0.5.9", None)], [switch])
    assert first == [] and _names("known") == ["NAS", "Switch"] and _names("new") == []

    arrived = devices.record(source, [_client("NAS", "10.0.5.80", "AA-00-00-00-00-08"),
                                      _client("Handy", "10.0.7.3", "f2:11:22:33:44:55", wired=False)], [switch])
    assert [d["name"] for d in arrived] == ["Handy"] and _names("new") == ["Handy"]
    by_name = {d["name"]: d for d in models.list_net_devices()}
    assert by_name["NAS"]["ip"] == "10.0.5.80" and by_name["NAS"]["first_seen"] <= by_name["NAS"]["last_seen"]
    assert (by_name["Handy"]["kind"], by_name["Switch"]["kind"]) == ("wifi", "switch")
    assert devices.record(source, [_client("Handy", "10.0.7.3", "f2:11:22:33:44:55", wired=False)], []) == []   # nur einmal neu

    view = devices.overview()
    assert [d["name"] for d in view["new"]] == ["Handy"] and view["new"][0]["private"] is True
    assert "source_ref=f2%3A11%3A22%3A33%3A44%3A55" in view["new"][0]["add"] and "name=handy" in view["new"][0]["add"]
    assert devices.lookup_mac("10.0.5.80") == "aa:00:00:00:00:08" and devices.lookup_mac("10.9.9.9") is None

    assert devices.acknowledge() == 1 and _names("new") == []


def test_a_second_source_gets_its_own_baseline_and_watching_can_be_switched_off():
    a, b = _unifi("haus"), _unifi("garten")
    devices.record(a, [_client("NAS", "10.0.5.8", "aa:00:00:00:00:08")], [])
    assert devices.record(b, [_client("Kamera", "10.1.0.4", "aa:00:00:00:00:10")], []) == []     # erster Abruf dieser Quelle
    settings.set("devices_watch", "0")
    assert devices.record(a, [_client("Gast", "10.0.7.9", "aa:00:00:00:00:99")], []) == [] and _names("new") == []
    settings.set("devices_watch", "1")
    assert [d["name"] for d in devices.record(b, [_client("Drucker", "10.1.0.5", "aa:00:00:00:00:11")], [])] == ["Drucker"]


def test_devices_taken_into_the_hub_are_no_longer_new():
    source = _unifi()
    devices.record(source, [], [])
    make_entry(type="host", name="drucker.int.example.invalid", target_address="10.0.5.20", target_port=None, scheme=None)
    make_entry(type="host", name="x.int.example.invalid", target_address="10.9.9.9", target_port=None, scheme=None,
               options=json.dumps({"source_id": source, "source_ref": "aa:00:00:00:00:31"}))
    arrived = devices.record(source, [_client("Drucker", "10.0.5.20", "aa:00:00:00:00:30"),       # dieselbe Adresse
                                      _client("umbenannt", "10.0.5.21", "aa:00:00:00:00:31"),     # über die MAC verknüpft
                                      _client("Fremd", "10.0.5.22", "aa:00:00:00:00:32")], [])
    assert [d["name"] for d in arrived] == ["Fremd"] and _names("new") == ["Fremd"]


def test_new_devices_show_up_under_attention_and_as_notifications():
    source = _unifi()
    devices.record(source, [], [])
    mem: dict = {}
    assert devices.events(mem) == [] and mem["device_mark"] == 0           # erstes Mal: nur die Marke
    devices.record(source, [_client("Handy", "10.0.7.3", "f2:11:22:33:44:55", wired=False),
                            _client("TV", "10.0.7.4", "aa:00:00:00:00:44")], [])

    events = devices.events(mem)
    assert [(e["kind"], e["name"], e["path"]) for e in events] == [("device", "Handy", "/devices"), ("device", "TV", "/devices")]
    assert events[0]["reason"] == "10.0.7.3 · f2:11:22:33:44:55 · WLAN · private Adresse"
    assert events[0]["title"] == "Homelab Hub: neues Gerät im Netz — Handy"
    assert devices.events(mem) == []                                        # jedes Gerät genau einmal
    assert homeassistant.wanted(events[0], {"device"}) and not homeassistant.wanted(events[0], {"offline"})
    many = [dict(events[0], id=f"device|{i}", name=f"g{i}") for i in range(5)]
    batch = homeassistant.messages(many)
    assert [(m["title"], m["path"]) for m in batch] == [("Homelab Hub: 5 neue Geräte im Netz", "/devices")]

    data = overview.build(kuma_for=lambda e: None, entry_url=lambda e: None)
    items = [i for i in attention.collect(data) if i["group"] == "devices"]
    assert sorted(i["title"] for i in items) == ["Handy", "TV"] and {i["href"] for i in items} == {"/devices"}
    assert "device" in homeassistant.KINDS and "device" in settings.DEFAULTS["pushover_kinds"]


class _Adapter:
    def __init__(self, clients, fail=False):
        self.clients, self.fail = clients, fail

    def list_candidates(self):
        if self.fail:
            raise SourceError("UniFi haus: nicht erreichbar")
        return [Candidate(name=n, group="Default", status="WLAN", ip=ip, mac=mac, ref=mac, extra={"wired": False})
                for n, ip, mac in self.clients]

    def network_snapshot(self):
        return {"devices": [], "clients": []}

    def close(self):
        pass


def test_discovery_records_devices_and_page_lets_you_tick_them_off(monkeypatch, capsys):
    _unifi()
    state = {"clients": [("NAS", "10.0.5.8", "aa:00:00:00:00:08")], "fail": False}
    monkeypatch.setattr("app.sources.build_source_adapter", lambda row: _Adapter(state["clients"], state["fail"]))
    monkeypatch.setattr("app.scheduler.refresh_discovery_now", lambda: None)
    changed = []
    monkeypatch.setattr("app.notify.changed", lambda: changed.append(1))
    with TestClient(app) as client:
        _login(client, capsys)
        discover.refresh()
        assert changed == [] and _names("new") == []
        state["clients"] = state["clients"] + [("Handy", "10.0.7.3", "f2:11:22:33:44:55"), ("TV", "10.0.7.4", "aa:00:00:00:00:44")]
        refreshed = client.post("/discover/refresh?next=/devices", follow_redirects=False)
        assert changed == [1] and _names("new") == ["Handy", "TV"]
        state["fail"] = True
        discover.refresh()                                   # Ausfall der Quelle: nichts geht verloren, nichts wird neu
        assert _names("new") == ["Handy", "TV"] and _names("known") == ["NAS"]

        attention.reset()
        page = client.get("/devices")
        handy = next(d for d in models.list_net_devices("new") if d["name"] == "Handy")
        one = client.post("/devices/ack", data={"id": str(handy["id"])}, follow_redirects=False)
        none = client.post("/devices/ack", data={}, follow_redirects=False)
        # das zweite Gerät als Maschine aufnehmen (Formular vorbelegt): danach ist es nicht mehr neu
        settings.set("managed_zone", "int.example.invalid")
        client.post("/entries/new", data={"type": "host", "name": "tv", "enabled": "on", "target_address": "10.0.7.4"},
                    follow_redirects=False)
        after = client.get("/devices")
        nas = next(d for d in models.list_net_devices() if d["name"] == "NAS")
        forgot = client.post(f"/devices/{nas['id']}/forget", follow_redirects=False)
        off = client.post("/devices/settings", data={}, follow_redirects=False)

    assert refreshed.headers["location"].startswith("/devices?msg=")
    assert "Neu im Netz" in page.text and "Handy" in page.text and "private Adresse" in page.text and "Alle kenne ich" in page.text
    assert 'nav-badge nav-badge-warning">2<' in page.text.replace("\n", "")
    assert "msg=" in one.headers["location"] and "error=" in none.headers["location"]
    assert _names("new") == [] and "Kein unbekanntes Gerät" in after.text
    assert "msg=" in forgot.headers["location"] and "NAS" not in _names()
    assert "msg=" in off.headers["location"] and settings.get("devices_watch") == "0"
