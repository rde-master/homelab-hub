"""Nicht Erfasstes für die 3D-Übersicht: was Proxmox, UniFi und Dockhand kennen, der Hub aber nicht."""
import json
import re
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from app import discover, models, overview, settings, update_status
from app.main import app
from app.sources import SourceError
from app.sources.base import Candidate
from tests.conftest import make_entry
from tests.test_dockhand_routes import _login


def _source(kind, label):
    return models.create_source(kind=kind, label=label, url=f"https://{label}.invalid", username=None,
                                secret=settings.encrypt_secret("x"), verify_tls=0, enabled=1)


def _host(name, address, **options):
    return make_entry(type="host", name=name, target_address=address, target_port=None, scheme=None,
                      options=json.dumps(options) if options else None)


def _guest(name, ip, vmid, node="pve1", kind="lxc", status="running", mac=None):
    return {"name": name, "group": node, "status": status, "ip": ip, "mac": mac, "ref": str(vmid),
            "note": f"Proxmox keller: {kind} {vmid}", "extra": {"type": kind, "vmid": vmid, "node": node}}


def _client(name, ip, mac, wired=True):
    return {"name": name, "group": "Default", "status": "kabelgebunden" if wired else "WLAN", "ip": ip, "mac": mac,
            "ref": mac, "note": "UniFi haus", "extra": {"site": "s", "wired": wired}}


def _container(cid, name, port=None):
    return {"id": cid, "name": name, "image": f"{name}:latest", "state": "running", "ports": [port] if port else []}


def _found(cache, envs=None, connection_id=None):
    discover._cache = cache
    discover._last_refresh = 1.0
    if envs is not None:
        update_status._cache[f"dockhand:{connection_id}:envs"] = {
            i: {"id": i, "name": e["name"], "host": e.get("host"), "public_ip": e.get("host"),
                "containers": e["containers"], "pending": [], "error": None} for i, e in envs.items()}
    groups = overview.build(kuma_for=lambda e: None, entry_url=lambda e: None)["groups"]
    return discover.view(groups), groups


def _query(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def test_proxmox_guests_and_hosts_missing_from_the_hub_become_boxes():
    pve = _source("proxmox", "keller")
    _host("host.web.int.example.invalid", "10.0.0.20", proxmox_source_id=pve, proxmox_node="pve1")
    _host("host.alt.int.example.invalid", "10.0.0.99", source_id=pve, source_ref="105")    # umbenannt, über die VM-ID verknüpft
    _host("byname.int.example.invalid", "10.0.9.9")                                         # nur der Name passt
    view, groups = _found({pve: {"kind": "proxmox", "label": "keller", "error": None, "devices": [],
                                 "nodes": {"pve1": "10.0.0.2", "pve2": "10.0.0.3"},
                                 "candidates": [_guest("web", "10.0.0.20", 100), _guest("neu-name", "10.0.0.21", 105),
                                                _guest("ByName", None, 106), _guest("db", "10.0.0.22", 107, status="stopped"),
                                                _guest("Wiki Neu", "10.0.0.23", 108, kind="qemu", mac="AA:BB:CC:00:00:01"),
                                                _guest("mail", "10.0.0.40", 200, node="pve2")]}})

    assert [g["id"] for g in groups] == ["pve-pve1", "standalone"]
    here = view["groups"]["pve-pve1"]
    # der Host selbst zuerst, dann Laufendes vor Gestopptem; web, neu-name und ByName sind erfasst
    assert [(g["name"], g["kind"]) for g in here] == [("pve1", "node"), ("Wiki Neu", "qemu"), ("db", "lxc")]
    wiki = here[1]
    assert wiki["ghost"] and wiki["key"] == f"x-p{pve}-108" and wiki["kind_label"] == "Virtuelle Maschine"
    assert _query(wiki["add"]) == {"type": "host", "name": "wiki-neu", "address": "10.0.0.23", "note": "Proxmox keller: qemu 108",
                                   "source_id": str(pve), "source_ref": "108", "proxmox_key": f"{pve}:pve1"}
    assert ("VM-ID", "108") in [tuple(f[:2]) for f in wiki["facts"]]
    # ein Proxmox-Host, von dem der Hub nichts weiß, bekommt seinen eigenen Bereich
    assert [(g["id"], g["kind"], g["label"]) for g in view["new_groups"]] == [("pve-pve2", "proxmox", "pve2")]
    assert [g["name"] for g in view["groups"]["pve-pve2"]] == ["pve2", "mail"]
    assert view["counts"] == {"proxmox": 5, "unifi": 0, "docker": 0, "container": 0} and view["total"] == 5


def test_unifi_devices_appear_once_and_not_if_proxmox_or_the_hub_has_them():
    pve, unifi = _source("proxmox", "keller"), _source("unifi", "haus")
    _host("host.drucker.int.example.invalid", "10.0.5.5")
    _host("host.tv.int.example.invalid", "10.0.5.6", source_id=unifi, source_ref="aa:00:00:00:00:06")
    view, _ = _found({
        pve: {"kind": "proxmox", "label": "keller", "error": None, "devices": [], "nodes": {"pve1": "10.0.0.2"},
              "candidates": [_guest("wiki", "10.0.0.23", 108, mac="AA:BB:CC:00:00:01")]},
        unifi: {"kind": "unifi", "label": "haus", "error": None,
                "devices": [{"mac": "f0:00:00:00:00:01", "name": "Switch Keller", "ip": "10.0.0.21", "model": "USC8", "type": "usw",
                             "online": True, "version": "7.1", "ports": [{"up": True}, {"up": False}]},
                            {"mac": "f0:00:00:00:00:02", "name": "AP OG", "ip": "10.0.0.10", "model": "U7", "type": "uap",
                             "online": False, "version": None, "ports": []}],
                "candidates": [_client("wiki", "10.0.0.23", "aa:bb:cc:00:00:01"),       # derselbe Gast wie in Proxmox
                               _client("pve1", "10.0.0.2", "aa:00:00:00:00:02"),        # der Proxmox-Host
                               _client("Drucker", "10.0.5.5", "aa:00:00:00:00:05"),     # Adresse steht im Hub
                               _client("Fernseher", "10.0.5.77", "AA:00:00:00:00:06"),  # über die MAC verknüpft
                               _client("Wohnzimmer Lampe", "10.20.0.7", "aa:00:00:00:00:07", wired=False),
                               _client("NAS", "10.0.5.8", "aa:00:00:00:00:08")]}})

    net = view["groups"][f"unifi-{unifi}"]
    # Netzwerkgeräte zuerst, dann Kabel vor WLAN
    assert [(g["name"], g["kind"]) for g in net] == [("AP OG", "ap"), ("Switch Keller", "switch"), ("NAS", "client"),
                                                     ("Wohnzimmer Lampe", "wifi")]
    assert view["new_groups"][-1] == {"id": f"unifi-{unifi}", "kind": "network", "label": "Netzwerk",
                                      "sub": "UniFi haus · Geräte, die der Hub nicht führt", "compact": True}
    switch = net[1]
    assert ("Ports", "1 von 2 belegt") in [tuple(f[:2]) for f in switch["facts"]] and switch["status"] == "online"
    lamp = _query(net[3]["add"])
    assert lamp["name"] == "wohnzimmer-lampe" and lamp["source_ref"] == "aa:00:00:00:00:07" and lamp["address"] == "10.20.0.7"
    assert view["counts"]["unifi"] == 4 and view["counts"]["proxmox"] == 2   # pve1 und wiki


def test_containers_become_boxes_on_their_machine_or_on_the_box_of_their_host():
    pve = _source("proxmox", "keller")
    dh = models.create_dockhand_connection(label="Dockhand", url="http://dh.invalid", secret=settings.encrypt_secret("x"),
                                           verify_tls=0, enabled=1)
    docker = _host("host.docker.int.example.invalid", "10.0.0.50", docker_connection_id=dh, docker_environment_id=1)
    make_entry(name="grafana.int.example.invalid", target_address="10.0.0.50", target_port=3000,
               options=json.dumps({"dockhand_connection_id": dh, "dockhand_container_id": "alt",
                                   "dockhand_container_name": "grafana", "dockhand_environment_id": 1}))
    view, groups = _found(
        {pve: {"kind": "proxmox", "label": "keller", "error": None, "devices": [], "nodes": {},
               "candidates": [_guest("paperless", "10.0.0.60", 120)]}},
        envs={1: {"name": "docker01", "host": "10.0.0.50",
                  "containers": [_container("g2", "grafana", 3000), _container("r1", "redis"), _container("n1", "nodered", 1880)]},
              2: {"name": "Dokumente", "host": "10.0.0.60", "containers": [_container("p1", "paperless-web", 8010)]},
              3: {"name": "Socket", "host": None, "containers": [_container("s1", "dashy", 8090)]},
              4: {"name": "leer", "host": "10.0.0.70", "containers": []}},
        connection_id=dh)

    # auf der erfassten Maschine: alles außer dem verknüpften Container (der hat inzwischen eine neue ID), mit Port zuerst
    own = view["services"][f"m{docker['id']}"]
    assert [(s["name"], s["port"]) for s in own] == [("nodered", 1880), ("redis", None)]
    assert _query(own[0]["add"]) == {
        "type": "service", "name": "nodered", "address": "10.0.0.50", "port": "1880", "from_host": str(docker["id"]),
        "note": "Dockhand: nodered:latest", "dockhand_connection_id": str(dh), "dockhand_container_id": "n1",
        "dockhand_environment_id": "1", "dockhand_container_name": "nodered"}
    # die Umgebung läuft auf einem Proxmox-Gast, der selbst noch fehlt: Container am Kästchen, Docker im Formular vorgewählt
    ghost = view["groups"]["pve-pve1"][0]
    assert ghost["name"] == "paperless" and ghost["docker"] == "Dokumente" and _query(ghost["add"])["docker_key"] == f"{dh}:2"
    assert [s["name"] for s in view["services"][ghost["key"]]] == ["paperless-web"]
    assert "from_host" not in _query(view["services"][ghost["key"]][0]["add"])
    # eine Umgebung ohne Adresse und ohne Maschine wird selbst zum Kästchen; leere Umgebungen fehlen
    alone = view["groups"]["standalone"]
    assert [(g["name"], g["kind"], g["address"]) for g in alone] == [("Socket", "docker", None)]
    assert _query(alone[0]["add"]) == {"type": "host", "name": "socket", "note": "Dockhand: Umgebung Socket", "docker_key": f"{dh}:3"}
    assert view["counts"] == {"proxmox": 1, "unifi": 0, "docker": 1, "container": 4}
    assert [g["id"] for g in groups] == ["standalone"] and not any(g["id"] == "standalone" for g in view["new_groups"])


class _FakeAdapter:
    def __init__(self, kind, fail=False, legacy_fail=False):
        self.kind, self.fail, self.legacy_fail, self.closed = kind, fail, legacy_fail, False

    def list_candidates(self):
        if self.fail:
            raise SourceError("Proxmox keller: nicht erreichbar")
        if self.kind == "proxmox":
            return [Candidate(name="web", group="pve1", status="running", ip="10.0.0.20", ref="100",
                              extra={"type": "lxc", "vmid": 100, "node": "pve1"})]
        return [Candidate(name="NAS", group="Default", status="kabelgebunden", ip="10.0.5.8", mac="aa:00:00:00:00:08",
                          ref="aa:00:00:00:00:08", extra={"wired": True})]

    def node_ips(self):
        return {"pve1": "10.0.0.2"}

    def list_nodes(self):
        return ["pve1", "pve2"]

    def network_snapshot(self):
        if self.legacy_fail:
            raise SourceError("UniFi haus: Die interne Network-API lehnt den API-Key ab (401)")
        return {"devices": [{"mac": "f0:00:00:00:00:01", "name": "Switch", "ip": "10.0.0.21", "type": "usw", "ports": []}], "clients": []}

    def close(self):
        self.closed = True


def test_refresh_reads_sources_and_keeps_the_last_state_of_a_failing_one(monkeypatch):
    pve, unifi = _source("proxmox", "keller"), _source("unifi", "haus")
    state = {"fail": False, "legacy_fail": False}
    built = []

    def build(row):
        built.append(_FakeAdapter(row["kind"], fail=state["fail"] and row["kind"] == "proxmox", legacy_fail=state["legacy_fail"]))
        return built[-1]

    monkeypatch.setattr("app.sources.build_source_adapter", build)
    assert discover.loaded() is False

    assert discover.refresh() == [] and discover.loaded() and all(a.closed for a in built)
    assert discover._cache[pve]["nodes"] == {"pve1": "10.0.0.2", "pve2": None}
    assert [c["name"] for c in discover._cache[pve]["candidates"]] == ["web"]
    assert [d["name"] for d in discover._cache[unifi]["devices"]] == ["Switch"]

    state.update(fail=True, legacy_fail=True)
    errors = discover.refresh()

    assert sorted(errors) == ["Proxmox keller: nicht erreichbar", "UniFi haus: Die interne Network-API lehnt den API-Key ab (401)"]
    assert [c["name"] for c in discover._cache[pve]["candidates"]] == ["web"]      # der letzte Stand bleibt stehen
    assert [c["name"] for c in discover._cache[unifi]["candidates"]] == ["NAS"]    # Clients kommen auch ohne die interne API
    view = discover.view([])
    assert sorted(view["errors"]) == sorted(errors) and view["loaded"] and view["configured"]


def test_home_page_carries_the_boxes_but_counts_only_the_inventory(monkeypatch, capsys):
    pve = _source("proxmox", "keller")
    _host("host.web.int.example.invalid", "10.0.0.20", proxmox_source_id=pve, proxmox_node="pve1")
    monkeypatch.setattr("app.sources.build_source_adapter", lambda row: _FakeAdapter(row["kind"]))
    asked = []
    monkeypatch.setattr("app.scheduler.refresh_discovery_now", lambda: asked.append(1))   # die Suche im Hintergrund
    with TestClient(app) as client:
        assert client.get("/discover/status", follow_redirects=False).status_code in (302, 303, 401)
        _login(client, capsys)
        waiting = client.get("/").text   # stößt die erste Suche an, wartet aber nicht darauf
        assert asked and client.get("/discover/status").json() == {"loaded": False}
        done = client.post("/discover/refresh", follow_redirects=False)
        assert client.get("/discover/status").json() == {"loaded": True}
        home = client.get("/").text
        form = client.get(f"/entries/new?type=host&name=x&address=10.0.0.9&docker_key=7:3&proxmox_key={pve}:pve1").text

    assert "werden gerade gelesen" in waiting and '"loaded": false' in waiting
    assert "neu+eingelesen" in done.headers["location"]
    data = json.loads(re.search(r'<script type="application/json" id="h3d-data">(.*?)</script>', home, re.S).group(1))
    found = data["discovered"]
    assert [g["name"] for g in found["groups"]["pve-pve1"]] == ["pve1"] and [g["id"] for g in found["new_groups"]] == ["pve-pve2"]
    assert data["stats"]["machines"] == 1 and [g["id"] for g in data["groups"]] == ["pve-pve1"]   # der Bestand bleibt, was er ist
    assert "2 aus Proxmox" in home and "Neu einlesen" in home and 'data-act="ghosts"' in home and "nicht erfasst" in home
    assert 'id="docker_enabled" name="docker_enabled" checked' in form


def test_without_sources_there_is_nothing_to_show(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        home = client.get("/").text
    assert discover.view([])["configured"] is False
    assert 'data-act="ghosts"' not in home and "Neu einlesen" not in home
