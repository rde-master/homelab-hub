import re

from fastapi.testclient import TestClient

from app import models, settings
from app.main import app
from app.sources.base import Candidate


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    password = match.group(1)
    client.post("/login", data={"username": "admin", "password": password})


class _FakeAdapter:
    def __init__(self, candidates):
        self._candidates = candidates

    def list_candidates(self):
        return self._candidates

    def close(self):
        pass


def test_entries_new_prefill_from_query_params(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.get("/entries/new?type=host&name=nas01.int.example.invalid&address=10.0.0.60&note=Proxmox")
        assert resp.status_code == 200
        assert 'value="nas01.int.example.invalid"' in resp.text
        assert 'value="10.0.0.60"' in resp.text
        assert "Proxmox" in resp.text


def test_browse_link_uses_short_name_and_does_not_create_entry(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "int.example.invalid")
        settings.set("host_prefix", "")

        source_id = models.create_source(
            kind="proxmox", label="pve1", url="https://pve.invalid:8006",
            username="root@pam!x", secret=settings.encrypt_secret("secret"),
            verify_tls=0, enabled=1,
        )
        candidate = Candidate(name="nas01", group="pve1", status="running", ip="10.0.0.61", mac=None, note="x")
        monkeypatch.setattr("app.main.build_source_adapter", lambda s: _FakeAdapter([candidate]))

        resp = client.get(f"/sources/{source_id}/browse")

        assert resp.status_code == 200
        # kein POST-Formular mehr, das sofort anlegt -- nur ein Link zum Formular
        assert f"/sources/{source_id}/adopt" not in resp.text
        # Link trägt den kurzen Namen -- das Formular setzt Präfix/Zone selbst zusammen
        assert "name=nas01" in resp.text
        assert "name=nas01.int.example.invalid" not in resp.text
        assert "address=10.0.0.61" in resp.text
        # nichts wurde durch das bloße Anzeigen der Seite angelegt
        assert models.get_entry_by_name("nas01.int.example.invalid") is None


def test_browse_replaces_spaces_in_name_with_hyphen(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")

        source_id = models.create_source(
            kind="unifi", label="unifi1", url="https://unifi.invalid",
            username=None, secret=settings.encrypt_secret("secret"),
            verify_tls=0, enabled=1,
        )
        candidate = Candidate(name="Wohnzimmer TV", group="Zuhause", status="kabelgebunden",
                              ip="10.0.0.90", mac="aa:bb:cc:dd:ee:99", note="x")
        monkeypatch.setattr("app.main.build_source_adapter", lambda s: _FakeAdapter([candidate]))

        resp = client.get(f"/sources/{source_id}/browse")

        assert resp.status_code == 200
        assert "name=wohnzimmer-tv" in resp.text
        assert "name=Wohnzimmer+TV" not in resp.text
        assert "name=Wohnzimmer%20TV" not in resp.text


def test_browse_marks_already_adopted_candidate(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")

        models.create_entry(
            type="host", name="printer", enabled=1, explicit_dns=0,
            target_address="10.0.0.70", target_port=None, scheme=None, options=None, note=None,
        )

        source_id = models.create_source(
            kind="proxmox", label="pve1", url="https://pve.invalid:8006",
            username="root@pam!x", secret=settings.encrypt_secret("secret"),
            verify_tls=0, enabled=1,
        )
        candidate = Candidate(name="printer", group="pve1", status="running", ip="10.0.0.70", mac=None, note="x")
        monkeypatch.setattr("app.main.build_source_adapter", lambda s: _FakeAdapter([candidate]))

        resp = client.get(f"/sources/{source_id}/browse")

        assert resp.status_code == 200
        assert "bereits übernommen" in resp.text
        assert "Übernehmen</a>" not in resp.text


def _proxmox_source():
    return models.create_source(
        kind="proxmox", label="pve1", url="https://pve.invalid:8006",
        username="root@pam!x", secret=settings.encrypt_secret("secret"),
        verify_tls=0, enabled=1,
    )


def test_browse_link_carries_stable_reference(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")
        source_id = _proxmox_source()
        candidate = Candidate(name="nas01", group="pve1", status="running", ip="10.0.0.61",
                              mac=None, note="x", ref="105")
        monkeypatch.setattr("app.main.build_source_adapter", lambda s: _FakeAdapter([candidate]))

        resp = client.get(f"/sources/{source_id}/browse")

        assert f"source_id={source_id}&amp;source_ref=105" in resp.text


def test_adopted_host_is_recognised_after_rename_on_either_side(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")
        source_id = _proxmox_source()

        # Übernahme über das Formular, wie es der Link aus der Liste ausfüllt
        resp = client.post("/entries/new", data={
            "type": "host", "name": "nas01", "target_address": "10.0.0.61", "enabled": "on",
            "source_id": str(source_id), "source_ref": "105",
        }, follow_redirects=False)
        assert resp.status_code == 303
        entry = models.get_entry_by_name("nas01")

        # in Proxmox und im Hub umbenannt -- der Name passt nirgends mehr
        models.update_entry(entry["id"], name="speicher")
        candidate = Candidate(name="nas-neu", group="pve1", status="running", ip="10.0.0.61",
                              mac=None, note="x", ref="105")
        monkeypatch.setattr("app.main.build_source_adapter", lambda s: _FakeAdapter([candidate]))

        resp = client.get(f"/sources/{source_id}/browse")

        assert "bereits übernommen" in resp.text
        assert f"/entries/{entry['id']}" in resp.text


def test_same_ref_in_other_source_is_not_mistaken_for_adopted(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")
        first, second = _proxmox_source(), _proxmox_source()
        models.create_entry(
            type="host", name="speicher", enabled=1, explicit_dns=0, target_address="10.0.0.61",
            target_port=None, scheme=None, note=None,
            options={"source_id": first, "source_ref": "105"},
        )
        candidate = Candidate(name="andere-vm", group="pve2", status="running", ip="10.0.0.99",
                              mac=None, note="x", ref="105")
        monkeypatch.setattr("app.main.build_source_adapter", lambda s: _FakeAdapter([candidate]))

        resp = client.get(f"/sources/{second}/browse")

        assert "bereits übernommen" not in resp.text


def test_legacy_entry_found_by_name_gets_linked(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        settings.set("managed_zone", "")
        settings.set("host_prefix", "")
        source_id = _proxmox_source()
        entry_id = models.create_entry(
            type="host", name="printer", enabled=1, explicit_dns=0, target_address="10.0.0.70",
            target_port=None, scheme=None, options=None, note=None,
        )
        candidate = Candidate(name="printer", group="pve1", status="running", ip="10.0.0.70",
                              mac=None, note="x", ref="200")
        monkeypatch.setattr("app.main.build_source_adapter", lambda s: _FakeAdapter([candidate]))

        client.get(f"/sources/{source_id}/browse")
        opts = models.get_entry(entry_id)["options"]
        assert f'"source_id": {source_id}' in opts and '"source_ref": "200"' in opts

        # danach hilft auch eine Umbenennung nicht mehr gegen das Wiedererkennen
        models.update_entry(entry_id, name="drucker")
        resp = client.get(f"/sources/{source_id}/browse")
        assert "bereits übernommen" in resp.text
