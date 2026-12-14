"""SECRET_KEY geändert (z.B. neue .env beim Umzug): gespeicherte Zugangsdaten lassen
sich nicht mehr entschlüsseln. Keine Seite darf daran mit einem Fehler 500 scheitern —
betroffene Integrationen melden ihren Fehler, alles andere funktioniert weiter."""
import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import models, settings, uptimekuma, update_status
from app.main import app
from tests.conftest import make_entry

TABS = ["allgemein", "dns", "proxy", "kuma", "dockhand", "docker", "termix", "updates", "dashy", "github", "proxmox",
        "hardware", "backup", "dienste", "abhaengig", "sync", "ansible", "verlauf"]
SKIP = {"/logout", "/healthz", "/favicon.ico", "/login", "/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}


def _seed() -> dict:
    enc = settings.encrypt_secret
    host = make_entry(type="host", name="host.nas.int.example.invalid", target_address="10.0.0.5", target_port=None,
                      scheme=None)
    kuma = models.create_uptimekuma_connection(label="kuma", url="http://kuma.invalid:3001", username="a",
                                               secret=enc("p"), api_key=enc("k"), verify_tls=0, enabled=1)
    dockhand = models.create_dockhand_connection(label="dh", url="http://dockhand.invalid:3000", secret=enc("x"),
                                                 verify_tls=0, enabled=1)
    service = make_entry(name="wiki.int.example.invalid", target_address="10.0.0.5",
                         options={"kuma_connection_id": kuma, "kuma_monitor_id": 1,
                                  "dockhand_connection_id": dockhand, "dockhand_container_id": "c1"})
    models.create_termix_connection(label="tmx", url="http://termix.invalid:8080", secret=enc("x"), verify_tls=0, enabled=1)
    models.create_dashboard(kind="linux_update_dashboard", label="lud", url="http://lud.invalid:3001", username="admin",
                            secret=enc("pw"), verify_tls=0, enabled=1)
    models.create_dashy_connection(label="dashy", url="http://dashy.invalid:4000", secret=enc("t"), verify_tls=0, enabled=1)
    for kind in ("proxmox", "unifi"):
        models.create_source(kind=kind, label=kind, url=f"https://{kind}.invalid", username="u", secret=enc("s"),
                             verify_tls=0, enabled=1)
    for kind in ("npm", "pihole"):
        models.create_target(kind=kind, label=kind, url=f"http://{kind}.invalid", username="u", secret=enc("s"), enabled=1)
    cred = models.create_ansible_credential(label="ssh", username="root", secret=enc("pw"))
    settings.set("setup_credential_id", str(cred))
    settings.set("github_token", enc("ghp_x")) if "github_token" in settings.DEFAULTS else None
    return {"host": host, "service": service}


@pytest.fixture
def changed_key(monkeypatch):
    update_status._cache.clear()
    uptimekuma._cache.clear()
    settings._fernet.cache_clear()
    seeded = _seed()
    monkeypatch.setenv("SECRET_KEY", "ein-ganz-anderer-schluessel-nach-dem-umzug")
    settings._fernet.cache_clear()
    yield seeded
    monkeypatch.undo()
    settings._fernet.cache_clear()
    update_status._cache.clear()
    uptimekuma._cache.clear()


def _login(client, capsys):
    client.post("/login", data={"username": "admin",
                                "password": re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)},
                follow_redirects=False)


def _plain_get_paths() -> list[str]:
    """Alle GET-Seiten; Platzhalter, die IDs sind, mit 1 belegt (das erste angelegte Objekt
    jeder Art) — Seiten mit anderen Platzhaltern (Namen, Pfade) bleiben außen vor."""
    paths = []
    for route in app.routes:
        if not isinstance(route, APIRoute) or "GET" not in route.methods or route.path in SKIP:
            continue
        params = re.findall(r"{([^}:]+)(?::[^}]*)?}", route.path)
        if params and not all(p.endswith("_id") or p in ("id", "conn") for p in params):
            continue
        if params and any(p in ("entry_id",) for p in params) and "/tab/" in route.path:
            continue   # Reiter laufen unten über alle Namen
        paths.append(re.sub(r"{[^}]+}", "1", route.path))
    return sorted(set(paths))


def test_no_page_breaks_when_secret_key_changed(changed_key, capsys):
    with TestClient(app, raise_server_exceptions=False) as client:
        _login(client, capsys)
        broken = []
        paths = _plain_get_paths()
        for entry in changed_key.values():
            paths.append(f"/entries/{entry['id']}")
            paths += [f"/entries/{entry['id']}/tab/{tab}" for tab in TABS]
        for path in paths:
            resp = client.get(path)
            if resp.status_code >= 500:
                broken.append(path)
        assert not broken, broken


def test_overview_reports_the_undecryptable_kuma_connection(changed_key, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/").text
        assert "SECRET_KEY" in page and "kuma" in page


def test_banner_explains_a_changed_secret_key(changed_key, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        assert "SECRET_KEY passt nicht zu den gespeicherten Zugangsdaten" in client.get("/list").text


def test_no_banner_while_the_key_fits(capsys):
    settings._fernet.cache_clear()
    _seed()
    with TestClient(app) as client:
        _login(client, capsys)
        assert not settings.secret_key_mismatch()
        assert "SECRET_KEY passt nicht" not in client.get("/list").text
