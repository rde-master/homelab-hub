import re

from fastapi.testclient import TestClient

from app.main import app


def test_empty_start_shows_login_then_usable_dashboard(capsys):
    with TestClient(app) as client:
        captured = capsys.readouterr()
        match = re.search(r"Passwort: (\S+)", captured.out)
        assert match, "Erststart-Passwort wurde nicht ausgegeben"
        password = match.group(1)

        resp = client.get("/login")
        assert resp.status_code == 200

        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login"

        resp = client.post(
            "/login", data={"username": "admin", "password": password}, follow_redirects=False
        )
        assert resp.status_code == 303

        resp = client.get("/")
        assert resp.status_code == 200
        assert 'id="h3d"' in resp.text and "home3d.js" in resp.text   # Übersicht: 3D-Karte

        resp = client.get("/list")
        assert resp.status_code == 200
        assert "Noch keine Einträge" in resp.text

        resp = client.get("/targets")
        assert resp.status_code == 200
        assert "Noch keine Ziele" in resp.text

        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


def test_wrong_password_shows_error(capsys):
    with TestClient(app) as client:
        capsys.readouterr()
        resp = client.post("/login", data={"username": "admin", "password": "wrong"})
        assert resp.status_code == 200
        assert "falsch" in resp.text
