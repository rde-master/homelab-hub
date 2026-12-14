"""Wake-on-LAN: Paket, MAC-Adresse der Maschine, Ziele im Netz, Route und Anzeige."""
import json
import socket
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import devices, models, overview, settings, wol
from app.main import app
from tests.conftest import make_entry
from tests.test_dockhand_routes import _login


def _host(name="nas.int.example.invalid", address="10.0.5.8", **options):
    return make_entry(type="host", name=name, target_address=address, target_port=None, scheme=None,
                      options=json.dumps(options) if options else None)


def _unifi():
    return models.create_source(kind="unifi", label="haus", url="https://haus.invalid", username=None,
                                secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)


class FakeSocket:
    sent: list[tuple[bytes, tuple[str, int]]] = []
    fail: set[str] = set()
    local = "10.0.5.2"

    def __init__(self, *args):
        self.options = []

    def setsockopt(self, level, name, value):
        self.options.append((level, name, value))

    def connect(self, address):
        pass

    def getsockname(self):
        return (self.local, 40000)

    def sendto(self, data, address):
        if address[0] in self.fail:
            raise OSError(101, "Network is unreachable")
        FakeSocket.sent.append((data, address))

    def close(self):
        pass


@pytest.fixture
def net(monkeypatch):
    FakeSocket.sent, FakeSocket.fail, FakeSocket.local = [], set(), "10.0.5.2"
    # nur für das Modul — der Rest der Anwendung (Testserver) behält seine echten Sockets
    monkeypatch.setattr(wol, "socket", SimpleNamespace(socket=FakeSocket, AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM,
                                                       SOL_SOCKET=socket.SOL_SOCKET, SO_BROADCAST=socket.SO_BROADCAST))
    return FakeSocket


def test_magic_packet():
    data = wol.packet("AA-BB-CC-00-11-22")
    assert len(data) == 102 and data[:6] == b"\xff" * 6 and data[6:] == bytes.fromhex("aabbcc001122") * 16
    with pytest.raises(ValueError):
        wol.packet("kein mac")
    assert devices.clean_mac("aabb.cc00.1122") == "aa:bb:cc:00:11:22" and devices.clean_mac("zz:bb:cc:00:11:22") is None


def test_mac_comes_from_the_entry_the_unifi_link_or_what_was_last_seen():
    source = _unifi()
    devices.record(source, [{"name": "NAS", "ip": "10.0.5.8", "mac": "aa:00:00:00:00:08", "extra": {"wired": True}}], [])
    seen = _host()
    linked = _host("tv.int.example.invalid", "10.0.5.30", source_id=source, source_ref="AA:00:00:00:00:30")
    manual = _host("pc.int.example.invalid", "10.0.5.8", wol_mac="aa:00:00:00:00:99", source_id=source, source_ref="aa:00:00:00:00:31")
    unknown = _host("alt.int.example.invalid", "10.0.5.77", source_id=source + 50, source_ref="105")    # Proxmox-Kennung, keine MAC
    external = _host("vps.example.com", "10.0.5.8", wol_mac="aa:00:00:00:00:98")
    models.update_entry(external["id"], external=1)

    find = wol.resolver()
    assert find(seen) == {"mac": "aa:00:00:00:00:08", "origin": "zuletzt von UniFi unter dieser Adresse gesehen"}
    assert find(linked)["mac"] == "aa:00:00:00:00:30" and "Verknüpfung" in find(linked)["origin"]
    assert find(manual) == {"mac": "aa:00:00:00:00:99", "origin": "von Hand eingetragen"}
    assert find(unknown) is None and find(models.get_entry(external["id"])) is None
    assert find(make_entry()) is None                                     # Dienste weckt man nicht auf

    data = overview.build(kuma_for=lambda e: None, entry_url=lambda e: None)
    wake = {m["name"]: m.get("wake") for g in data["groups"] for m in g["machines"]}
    assert wake["nas.int.example.invalid"] == f"/entries/{seen['id']}/wake" and wake["alt.int.example.invalid"] is None


def test_packet_goes_to_the_broadcast_address_of_the_machines_network(net):
    host = _host(wol_mac="aa:bb:cc:00:11:22")
    result = wol.wake(host)
    assert result["sent"] == ["10.0.5.255", "255.255.255.255"] and result["same_net"] is True and result["errors"] == []
    assert [a for _, a in net.sent] == [("10.0.5.255", 9)] * 3 + [("255.255.255.255", 9)] * 3
    assert all(d == wol.packet("aa:bb:cc:00:11:22") for d, _ in net.sent)

    # das Netz aus der IP-Verwaltung geht dem angenommenen /24 vor; der Hub steht woanders (Docker-Bridge)
    models.create_ip_category(name="Server", network="10.0.4.0/22", range_start=None, range_end=None, note=None)
    net.local = "172.17.0.3"
    net.fail = {"255.255.255.255"}
    result = wol.wake(host)
    assert result["sent"] == ["10.0.7.255"] and result["same_net"] is False
    assert result["errors"] == ["255.255.255.255: Network is unreachable"]

    with pytest.raises(ValueError, match="keine MAC-Adresse bekannt"):
        wol.wake(_host("ohne.int.example.invalid", "10.0.5.9"))
    assert wol.targets("nas.fritz.box") == (["255.255.255.255"], None)       # Name statt Adresse: nur der allgemeine Broadcast


def test_route_form_and_overview_button(net, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        host = _host()
        plain = client.get(f"/entries/{host['id']}").text
        nothing = client.post(f"/entries/{host['id']}/wake", follow_redirects=False)
        bad = client.post(f"/entries/{host['id']}", data={"type": "host", "name": host["name"], "name_mode": "full", "enabled": "on",
                                                           "target_address": "10.0.5.8", "wol_mac": "nicht lesbar"})
        client.post(f"/entries/{host['id']}", data={"type": "host", "name": host["name"], "name_mode": "full", "enabled": "on",
                                                     "target_address": "10.0.5.8", "wol_mac": "AA-BB-CC-00-11-22"})
        page = client.get(f"/entries/{host['id']}").text
        woke = client.post(f"/entries/{host['id']}/wake", follow_redirects=False)
        from_home = client.post(f"/entries/{host['id']}/wake", data={"next": "home"}, follow_redirects=False)
        net.local = "172.17.0.3"
        elsewhere = client.post(f"/entries/{host['id']}/wake", follow_redirects=False)
        service = make_entry()
        wrong = client.post(f"/entries/{service['id']}/wake", follow_redirects=False)
        home = client.get("/").text

    assert "/wake" not in plain and 'name="wol_mac"' in plain
    assert "error=" in nothing.headers["location"] and "keine+MAC-Adresse" in nothing.headers["location"]
    assert bad.status_code == 200 and "MAC-Adresse ist nicht lesbar" in bad.text
    assert json.loads(models.get_entry(host["id"])["options"])["wol_mac"] == "aa:bb:cc:00:11:22"
    assert f"/entries/{host['id']}/wake" in page and 'value="aa:bb:cc:00:11:22"' in page
    assert "msg=" in woke.headers["location"] and len(net.sent) == 18
    assert from_home.headers["location"].startswith("/?msg=") and from_home.headers["location"].endswith(f"#m=m{host['id']}")
    assert "error=" in elsewhere.headers["location"] and "network_mode" in elsewhere.headers["location"]
    assert wrong.headers["location"] == "/"
    assert f'"wake": "/entries/{host["id"]}/wake"' in home or f'"wake":"/entries/{host["id"]}/wake"' in home
    assert any(a["event"] == "aufgeweckt" for a in models.list_audit(category="entries"))
