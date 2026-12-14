import re

from fastapi.testclient import TestClient

from app import models, settings
from app.main import app


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


class _FakeTermixClient:
    def __init__(self, hosts=None, credentials=None):
        self._hosts = hosts or []
        self._credentials = credentials or []
        self.created = []
        self.renamed = []

    def list_hosts(self):
        return self._hosts

    def list_credentials(self):
        return self._credentials

    def create_host(self, name, ip, port, credential_id):
        self.created.append((name, ip, port, credential_id))
        return 999

    def rename_host_ip(self, host_id, new_ip):
        self.renamed.append((host_id, new_ip))

    def close(self):
        pass


def _make_connection():
    return models.create_termix_connection(
        label="termix1", url="http://termix.invalid:8080",
        secret=settings.encrypt_secret("tmx_x"), verify_tls=0, enabled=1,
    )


def test_browse_classifies_missing_ip_and_domain_matches(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.create_entry(type="host", name="a.int.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.1", target_port=None, scheme=None, options=None, note=None)
        models.create_entry(type="host", name="b.int.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.2", target_port=None, scheme=None, options=None, note=None)
        models.create_entry(type="host", name="c.int.invalid", enabled=1, explicit_dns=0,
                            target_address="10.0.0.3", target_port=None, scheme=None, options=None, note=None)

        fake = _FakeTermixClient(hosts=[
            {"id": 1, "name": "a", "ip": "a.int.invalid"},
            {"id": 2, "name": "b", "ip": "10.0.0.2"},
        ])
        monkeypatch.setattr("app.main.build_termix_client", lambda row: fake)
        connection_id = _make_connection()

        resp = client.get(f"/termix/{connection_id}/browse")

        assert resp.status_code == 200
        assert "mit Domainnamen hinterlegt" in resp.text
        assert "mit IP hinterlegt" in resp.text
        assert "nicht angelegt" in resp.text
        assert "Auf Domainnamen umstellen" in resp.text
        assert f"/termix/{connection_id}/create?entry_id=" in resp.text


def test_create_flow_requires_credential_selection(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        entry_id = models.create_entry(
            type="host", name="nas.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.9", target_port=None, scheme=None, options=None, note=None,
        )
        fake = _FakeTermixClient(credentials=[{"id": 4, "name": "root-key", "authType": "key", "username": "root"}])
        monkeypatch.setattr("app.main.build_termix_client", lambda row: fake)
        connection_id = _make_connection()

        form_resp = client.get(f"/termix/{connection_id}/create?entry_id={entry_id}")
        assert form_resp.status_code == 200
        assert "root-key" in form_resp.text

        missing_cred = client.post(f"/termix/{connection_id}/create", data={"entry_id": entry_id, "port": "22"})
        assert missing_cred.status_code == 200
        assert "auswählen" in missing_cred.text
        assert fake.created == []

        ok_resp = client.post(
            f"/termix/{connection_id}/create",
            data={"entry_id": entry_id, "credential_id": "4", "port": "22"},
            follow_redirects=False,
        )
        assert ok_resp.status_code == 303
        # Domainname als Adresse, nicht die IP
        assert fake.created == [("nas.int.invalid", "nas.int.invalid", 22, 4)]


def test_fix_ip_calls_rename_with_domain_name(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        entry_id = models.create_entry(
            type="host", name="nas.int.invalid", enabled=1, explicit_dns=0,
            target_address="10.0.0.9", target_port=None, scheme=None, options=None, note=None,
        )
        fake = _FakeTermixClient()
        monkeypatch.setattr("app.main.build_termix_client", lambda row: fake)
        connection_id = _make_connection()

        resp = client.post(
            f"/termix/{connection_id}/fix-ip",
            data={"entry_id": entry_id, "host_id": "77"},
            follow_redirects=False,
        )

        assert resp.status_code == 303
        assert fake.renamed == [(77, "nas.int.invalid")]
