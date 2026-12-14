import re

from fastapi.testclient import TestClient

from app import models, settings
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    password = match.group(1)
    client.post("/login", data={"username": "admin", "password": password})


class _FakeDashboard:
    def __init__(self, systems=None, credentials=None, created_ids=None, renamed=None):
        self._systems = systems or []
        self._credentials = credentials or []
        self.created = []
        self.renamed = []

    def list_systems(self):
        return self._systems

    def list_credentials(self):
        return self._credentials

    def create_system(self, name, hostname, credential_id, port=22):
        self.created.append((name, hostname, credential_id, port))
        return 999

    def rename_system_hostname(self, system_id, new_hostname):
        self.renamed.append((system_id, new_hostname))

    def close(self):
        pass


def test_browse_classifies_missing_ip_and_domain_matches(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)

        models.create_entry(type="host", name="a.int.example.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.1", target_port=None, scheme=None, options=None, note=None)
        models.create_entry(type="host", name="b.int.example.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.2", target_port=None, scheme=None, options=None, note=None)
        models.create_entry(type="host", name="c.int.example.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.3", target_port=None, scheme=None, options=None, note=None)

        fake = _FakeDashboard(systems=[
            {"id": 1, "hostname": "a.int.example.invalid", "name": "a"},  # domain match
            {"id": 2, "hostname": "10.0.0.2", "name": "b"},               # ip match
            # c: not registered at all
        ])
        monkeypatch.setattr("app.main.build_dashboard", lambda row: fake)

        dashboard_id = models.create_dashboard(
            kind="linux_update_dashboard", label="ludash", url="http://ludash.invalid:3001",
            username="admin", secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=1,
        )

        resp = client.get(f"/dashboards/{dashboard_id}/browse")

        assert resp.status_code == 200
        assert "mit Domainnamen hinterlegt" in resp.text
        assert "mit IP hinterlegt" in resp.text
        assert "nicht angelegt" in resp.text
        assert "Auf Domainnamen umstellen" in resp.text
        assert f"/dashboards/{dashboard_id}/create?entry_id=" in resp.text


def test_browse_lists_systems_only_known_to_dashboard_for_adoption(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_entry(type="host", name="a.int.example.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.1", target_port=None, scheme=None, options=None, note=None)
        models.create_entry(type="host", name="off.int.example.invalid", enabled=0, explicit_dns=0,
                            target_address="10.0.0.9", target_port=None, scheme=None, options=None, note=None)
        fake = _FakeDashboard(systems=[
            {"id": 1, "hostname": "10.0.0.1", "name": "A"},  # bekannt per IP
            {"id": 2, "hostname": "10.0.0.9", "name": "Aus"},  # bekannt über deaktivierten Eintrag
            {"id": 3, "hostname": "10.0.0.50", "name": "Plex"},
            {"id": 4, "hostname": "10.1.0.2", "name": "Proxmox Kathi (Update über Weboberfläche)"},
            {"id": 5, "hostname": "nas.lan", "name": "NAS"},
        ])
        monkeypatch.setattr("app.main.build_dashboard", lambda row: fake)
        dashboard_id = models.create_dashboard(
            kind="linux_update_dashboard", label="ludash", url="http://ludash.invalid:3001",
            username="admin", secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=1,
        )

        resp = client.get(f"/dashboards/{dashboard_id}/browse")

    assert resp.status_code == 200
    assert "Nur im Update-Dashboard" in resp.text
    unknown_section = resp.text.split("Nur im Update-Dashboard", 1)[1]
    assert "/entries/new?type=host&amp;name=plex&amp;address=10.0.0.50" in unknown_section
    assert "name=proxmox-kathi&amp;address=10.1.0.2" in unknown_section
    # Hostname statt IP: Adresse bleibt leer, im Formular nachzutragen.
    assert "name=nas&amp;address=&amp;" in unknown_section
    assert ">A</td>" not in unknown_section
    assert ">Aus</td>" not in unknown_section


def test_suggest_short_name_from_dashboard_label():
    from app.main import _suggest_short_name

    assert _suggest_short_name("Proxmox Franzi (Update über Weboberfäche)") == "proxmox-franzi"
    assert _suggest_short_name("VS-Code Server KI-Entwiclung") == "vs-code-server-ki-entwiclung"
    assert _suggest_short_name("Größe  Übersicht") == "groesse-uebersicht"
    assert _suggest_short_name("Influx DB") == "influx-db"


def test_create_flow_requires_credential_selection(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        entry_id = models.create_entry(
            type="host", name="nas.int.example.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.9", target_port=None, scheme=None, options=None, note=None,
        )
        fake = _FakeDashboard(credentials=[{"id": 4, "name": "root-key", "summary": "root@ssh-key"}])
        monkeypatch.setattr("app.main.build_dashboard", lambda row: fake)

        dashboard_id = models.create_dashboard(
            kind="linux_update_dashboard", label="ludash", url="http://ludash.invalid:3001",
            username="admin", secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=1,
        )

        form_resp = client.get(f"/dashboards/{dashboard_id}/create?entry_id={entry_id}")
        assert form_resp.status_code == 200
        assert "root-key" in form_resp.text

        missing_cred = client.post(f"/dashboards/{dashboard_id}/create", data={"entry_id": entry_id, "port": "22"})
        assert missing_cred.status_code == 200
        assert "auswählen" in missing_cred.text
        assert fake.created == []

        ok_resp = client.post(
            f"/dashboards/{dashboard_id}/create",
            data={"entry_id": entry_id, "credential_id": "4", "port": "22"},
            follow_redirects=False,
        )
        assert ok_resp.status_code == 303
        assert fake.created == [("nas.int.example.invalid", "nas.int.example.invalid", 4, 22)]


def test_fix_hostname_calls_rename_with_domain_name(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        entry_id = models.create_entry(
            type="host", name="nas.int.example.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.9", target_port=None, scheme=None, options=None, note=None,
        )
        fake = _FakeDashboard()
        monkeypatch.setattr("app.main.build_dashboard", lambda row: fake)

        dashboard_id = models.create_dashboard(
            kind="linux_update_dashboard", label="ludash", url="http://ludash.invalid:3001",
            username="admin", secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=1,
        )

        resp = client.post(
            f"/dashboards/{dashboard_id}/fix-hostname",
            data={"entry_id": entry_id, "system_id": "77"},
            follow_redirects=False,
        )

        assert resp.status_code == 303
        assert fake.renamed == [(77, "nas.int.example.invalid")]


def test_form_accepts_token_only_and_requires_some_auth(capsys):
    from app import dashboards
    with TestClient(app) as client:
        _login(client, capsys)
        none = client.post("/dashboards/new", data={"label": "lu", "url": "http://lu.invalid"})
        half = client.post("/dashboards/new", data={"label": "lu", "url": "http://lu.invalid", "username": "admin"})
        ok = client.post("/dashboards/new", data={"label": "lu", "url": "http://lu.invalid/", "api_token": "ludash_x"},
                         follow_redirects=False)
        did = int(ok.headers["location"].split("/")[2].split("?")[0])
        stored = models.get_dashboard(did)
        dashboards._sessions[(did, "http://lu.invalid", "")] = {"ludash_session": "alt"}
        client.post(f"/dashboards/{did}", data={"label": "lu", "url": "http://lu.invalid", "username": "admin",
                                                "secret": "pw", "enabled": "on"})
        edited = models.get_dashboard(did)
        removed = client.post(f"/dashboards/{did}", data={"label": "lu", "url": "http://lu.invalid", "username": "",
                                                          "remove_api_token": "on", "enabled": "on"})

    assert "Bitte einen API-Token" in none.text and "nur zusammen" in half.text
    assert settings.decrypt_secret(stored["api_token"]) == "ludash_x" and stored["username"] == ""
    assert edited["username"] == "admin" and settings.decrypt_secret(edited["secret"]) == "pw"
    assert not any(k[0] == did for k in dashboards._sessions)  # Sitzung nach Änderung verworfen
    assert "Bitte einen API-Token" in removed.text  # sonst bliebe gar keine Anmeldung übrig
