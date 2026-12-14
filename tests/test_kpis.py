"""Kennzahl-Karten über den Integrationsseiten (app/kpis.py) und der Baustein `ui.kpi`."""
import re

from fastapi.testclient import TestClient

from app import dashy_backup, kpis, models, settings, update_status, uptimekuma
from app.main import app
from app.termix import TermixError
from tests.conftest import make_entry


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _by_label(cards):
    return {c["label"]: c for c in cards}


def _dockhand(enabled=1):
    cid = models.create_dockhand_connection(label="dh", url="http://dockhand.invalid:3000",
                                            secret=settings.encrypt_secret("x"), verify_tls=0, enabled=enabled)
    return models.get_dockhand_connection(cid)


def _loaded():
    update_status._last_refresh = 1.0


def test_ohne_verbindung_keine_karten():
    assert kpis.dockhand([]) == [] and kpis.dashboards([]) == [] and kpis.termix([]) == []
    assert kpis.proxmox([]) == [] and kpis.unifi([]) == [] and kpis.uptimekuma_cards([]) == [] and kpis.dashy([]) == []


def test_dockhand_zaehlt_umgebungen_container_und_updates():
    c = _dockhand()
    make_entry(type="service", name="app.int.example.invalid", options={"dockhand_container_id": "abc"})
    update_status._cache[f"dockhand:{c['id']}:envs"] = {
        1: {"id": 1, "name": "nas", "host": "10.0.0.5", "public_ip": None, "error": None,
            "containers": [{"id": "a", "name": "web", "image": "nginx", "state": "running", "ports": []},
                           {"id": "b", "name": "db", "image": "postgres", "state": "exited", "ports": []}],
            "pending": [{"id": "a", "name": "web", "image": "nginx", "newer": True}]},
        2: {"id": 2, "name": "pi", "host": "10.0.0.6", "public_ip": None, "error": "nicht erreichbar",
            "containers": None, "pending": []},
    }
    _loaded()
    cards = _by_label(kpis.dockhand([c]))
    assert cards["Verbindungen"]["value"] == 1 and cards["Verbindungen"]["desc"] == "aktiv"
    assert cards["Umgebungen"]["value"] == 2 and cards["Umgebungen"]["tone"] == "warning" and "1 nicht abrufbar" in cards["Umgebungen"]["desc"]
    assert cards["Container"]["value"] == 2 and cards["Container"]["desc"] == "1 laufen · 1 gestoppt"
    assert cards["Updates"]["value"] == 1 and cards["Updates"]["tone"] == "warning" and cards["Updates"]["href"] == "/attention#updates"
    assert cards["Verknüpft"]["value"] == 1


def test_dockhand_ohne_stand_sagt_warum():
    assert _by_label(kpis.dockhand([_dockhand(enabled=0)]))["Umgebungen"]["desc"] == "Verbindung deaktiviert"
    active = models.get_dockhand_connection(models.create_dockhand_connection(
        label="dh2", url="http://dockhand2.invalid", secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1))
    assert _by_label(kpis.dockhand([active]))["Umgebungen"]["desc"] == "wird geladen"
    _loaded()
    assert _by_label(kpis.dockhand([active]))["Umgebungen"]["desc"] == "nicht abrufbar"


def test_update_dashboard_summiert_und_verweist_auf_die_zuordnung():
    did = models.create_dashboard(kind="linux_update_dashboard", label="lud", url="http://lud.invalid", username="a",
                                  secret=settings.encrypt_secret("p"), verify_tls=0, enabled=1)
    make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.0.5", target_port=None, scheme=None)
    update_status._cache[f"dashboard:{did}:systems"] = [
        {"id": 1, "name": "nas", "hostname": "nas.int.example.invalid", "updateCount": 4, "securityCount": 1, "needsReboot": True},
        {"id": 2, "name": "fremd", "hostname": "fremd.example.invalid", "updateCount": 0, "securityCount": 0, "needsReboot": False},
    ]
    _loaded()
    cards = _by_label(kpis.dashboards(models.list_dashboards()))
    assert cards["Systeme"]["value"] == 2 and cards["Systeme"]["desc"] == "1 ohne Maschine im Hub" and cards["Systeme"]["href"] == "/updates/assign"
    assert cards["Paket-Updates"]["value"] == 4 and cards["Paket-Updates"]["desc"] == "auf 1 System"
    assert cards["Sicherheit"]["value"] == 1 and cards["Sicherheit"]["tone"] == "error"
    assert cards["Neustart nötig"]["value"] == 1 and cards["Neustart nötig"]["tone"] == "warning"


def test_uptime_kuma_zaehlt_online_und_offline(monkeypatch):
    cid = models.create_uptimekuma_connection(label="kuma", url="http://kuma.invalid:3001", username="a",
                                              secret=settings.encrypt_secret("p"), api_key=None, verify_tls=0, enabled=1)
    make_entry(type="service", name="app.int.example.invalid", options={"kuma_connection_id": cid, "kuma_monitor_id": 1})
    make_entry(type="service", name="b.int.example.invalid")
    monkeypatch.setattr(uptimekuma, "statuses", lambda connections: ({
        (cid, 1): {"name": "App", "status": 1}, (cid, 2): {"name": "Docmost", "status": 0}, (cid, 3): {"name": "Alt", "status": 3},
    }, []))
    cards = _by_label(kpis.uptimekuma_cards(models.list_uptimekuma_connections()))
    assert cards["Monitore"]["value"] == 3 and "1 ausstehend oder in Wartung" in cards["Monitore"]["desc"]
    assert cards["Online"]["value"] == 1
    assert cards["Offline"]["value"] == 1 and cards["Offline"]["desc"] == "Docmost" and cards["Offline"]["tone"] == "error"
    assert cards["Verknüpft"]["value"] == "1 / 2"

    monkeypatch.setattr(uptimekuma, "statuses", lambda connections: ({}, ["kuma: nicht erreichbar"]))
    assert _by_label(kpis.uptimekuma_cards(models.list_uptimekuma_connections()))["Monitore"]["desc"] == "nicht abrufbar"


class _Termix:
    calls = 0

    def __init__(self, hosts=None, error=None):
        self.hosts, self.error = hosts, error

    def list_hosts(self):
        type(self).calls += 1
        if self.error:
            raise TermixError(self.error)
        return self.hosts

    def close(self):
        pass


def test_termix_vergleicht_mit_den_maschinen_und_merkt_sich_die_liste():
    cid = models.create_termix_connection(label="tmx", url="http://termix.invalid", secret=settings.encrypt_secret("x"),
                                          verify_tls=0, enabled=1)
    for name, ip in [("a.int.example.invalid", "10.0.0.1"), ("b.int.example.invalid", "10.0.0.2"), ("c.int.example.invalid", "10.0.0.3")]:
        make_entry(type="host", name=name, target_address=ip, target_port=None, scheme=None)
    _Termix.calls = 0
    fake = _Termix([{"id": 1, "ip": "a.int.example.invalid"}, {"id": 2, "ip": "10.0.0.2"}, {"id": 3, "ip": "fremd.example.invalid"}])
    connections = models.list_termix_connections()
    cards = _by_label(kpis.termix(connections, lambda row: fake))
    assert cards["SSH-Hosts"]["value"] == 3
    assert cards["Hinterlegt"]["value"] == "1 / 3"
    assert cards["Nur mit IP"]["value"] == 1 and cards["Nur mit IP"]["tone"] == "warning"
    assert cards["Fehlen"]["value"] == 1

    kpis.termix(connections, lambda row: fake)
    assert _Termix.calls == 1                      # zweite Ansicht: aus dem Merkspeicher
    kpis.forget_termix(cid)
    kpis.termix(connections, lambda row: fake)
    assert _Termix.calls == 2


def test_termix_nicht_erreichbar_bleibt_eine_karte():
    models.create_termix_connection(label="tmx", url="http://termix.invalid", secret=settings.encrypt_secret("x"),
                                    verify_tls=0, enabled=1)
    cards = _by_label(kpis.termix(models.list_termix_connections(), lambda row: _Termix(error="tmx: nicht erreichbar")))
    assert cards["SSH-Hosts"]["value"] == "—" and cards["SSH-Hosts"]["desc"] == "nicht abrufbar"


def test_dashy_nimmt_den_umfang_aus_der_letzten_sicherung():
    cid = models.create_dashy_connection(label="Dashy", url="http://dashy.invalid", secret="", verify_tls=0, enabled=1)
    connection = models.get_dashy_connection(cid)
    cards = _by_label(kpis.dashy([connection]))
    assert cards["Einträge"]["value"] == "—" and cards["Sicherungen"]["value"] == 0 and cards["Sicherungen"]["tone"] == "warning"
    assert cards["Automatisch"]["value"] == "alle 24 Std"

    dashy_backup.store(connection, {"conf.yml": {"sections": [{"name": "A", "items": [{"title": "x"}, {"title": "y"}]}]}}, "manual")
    settings.set("dashy_backup_hours", "0")
    cards = _by_label(kpis.dashy([connection], lambda value: "eben"))
    assert cards["Einträge"]["value"] == 2 and "1 Sektion in 1 Datei" in cards["Einträge"]["desc"]
    assert cards["Sicherungen"]["value"] == 1 and cards["Sicherungen"]["desc"] == "letzte eben"
    assert cards["Automatisch"]["value"] == "aus"


def test_proxmox_ohne_stand_und_unifi_deaktiviert():
    sid = models.create_source(kind="proxmox", label="pve", url="https://pve.invalid:8006", username="root@pam!x",
                               secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)
    make_entry(type="host", name="vm.int.example.invalid", target_address="10.0.0.9", target_port=None, scheme=None,
               options={"source_id": sid, "source_ref": "101"})
    cards = _by_label(kpis.proxmox(models.list_sources(kind="proxmox")))
    assert cards["Quellen"]["value"] == 1 and cards["Gäste"]["value"] == "—" and cards["Im Hub"]["value"] == 1

    models.create_source(kind="unifi", label="udm", url="https://udm.invalid", username="", secret=settings.encrypt_secret("x"),
                         verify_tls=0, enabled=0)
    cards = _by_label(kpis.unifi(models.list_sources(kind="unifi")))
    assert cards["Quellen"]["value"] == "0 / 1" and cards["Clients"]["desc"] == "Quelle deaktiviert"


def test_ein_fehler_beim_rechnen_verhindert_die_seite_nicht(monkeypatch):
    c = _dockhand()
    monkeypatch.setattr(update_status, "_all_envs", lambda: 1 / 0)
    assert [card["label"] for card in kpis.dockhand([c])] == ["Verbindungen"]


def test_seiten_zeigen_die_karten_im_muster_der_uebersicht(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        assert 'class="kpi"' not in client.get("/dockhand").text       # ohne Verbindung nur der leere Zustand
        c = _dockhand(enabled=0)
        page = client.get("/dockhand").text
        assert page.count('class="kpi"') == 3 and "Verbindung deaktiviert" in page and 'class="kpi-grid' in page
        assert 'class="tile tile-off" data-tone="info"' in page        # Kachel trägt die Farbe wie die Kennzahl
        home = client.get("/").text
        assert 'class="kpi" data-tone="primary"' in home and "h3d-kpi" not in home
        assert '<span class="kpi-value">0</span>' in home               # Zahl groß …
        page = client.get("/homeassistant").text
        assert '<span class="kpi-value kpi-value-text">nicht eingerichtet</span>' in page   # … Text kleiner
        assert page.count('class="kpi"') == 4
