import respx
from httpx import Response

from app import models, settings
from app.dashboards import DashboardAuthError, DashboardError, LinuxUpdateDashboard

DASH_BASE = "http://ludash.invalid:3001"


def make_dashboard(label="ludash", username="Homelab Hub", secret="pw", verify_tls=0):
    did = models.create_dashboard(
        kind="linux_update_dashboard", label=label, url=DASH_BASE, username=username,
        secret=settings.encrypt_secret(secret), verify_tls=verify_tls, enabled=1,
    )
    return models.get_dashboard(did)


def _csrf_cookie_response():
    return Response(200, json={"status": "ok"}, headers={"set-cookie": "ludash_csrf=csrf-token-1; Path=/"})


@respx.mock
def test_login_fetches_csrf_cookie_before_posting():
    health_route = respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    login_route = respx.post(f"{DASH_BASE}/api/auth/login").mock(
        return_value=Response(200, json={"status": "ok", "user": {"id": 1, "username": "Homelab Hub"}})
    )
    systems_route = respx.get(f"{DASH_BASE}/api/systems").mock(return_value=Response(200, json={"systems": []}))

    dashboard = make_dashboard()
    conn = LinuxUpdateDashboard(dashboard)
    conn.list_systems()

    assert health_route.called
    login_request = login_route.calls.last.request
    assert login_request.headers["x-csrf-token"] == "csrf-token-1"
    assert systems_route.called


@respx.mock
def test_auth_failure_raises_with_server_message():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(
        return_value=Response(401, json={"error": "Invalid credentials"})
    )

    dashboard = make_dashboard()
    conn = LinuxUpdateDashboard(dashboard)
    try:
        conn.list_systems()
        assert False, "hätte DashboardAuthError werfen müssen"
    except DashboardAuthError as exc:
        assert "Invalid credentials" in str(exc)


@respx.mock
def test_totp_required_is_surfaced_clearly():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(
        return_value=Response(401, json={"error": "Authenticator code required", "requiresTotp": True})
    )

    dashboard = make_dashboard()
    ok, message = LinuxUpdateDashboard(dashboard).test_connection()

    assert ok is False
    assert "Authenticator code required" in message


@respx.mock
def test_list_systems_returns_parsed_list():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={"status": "ok"}))
    respx.get(f"{DASH_BASE}/api/systems").mock(return_value=Response(200, json={"systems": [
        {"id": 5, "name": "nas", "hostname": "10.0.0.5", "port": 22, "credentialId": 1},
    ]}))

    dashboard = make_dashboard()
    systems = LinuxUpdateDashboard(dashboard).list_systems()

    assert systems == [{"id": 5, "name": "nas", "hostname": "10.0.0.5", "port": 22, "credentialId": 1}]


@respx.mock
def test_create_system_sends_required_fields_and_csrf():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={"status": "ok"}))
    create_route = respx.post(f"{DASH_BASE}/api/systems").mock(return_value=Response(201, json={"id": 42}))

    dashboard = make_dashboard()
    system_id = LinuxUpdateDashboard(dashboard).create_system(
        name="nas.int.example.invalid", hostname="nas.int.example.invalid", credential_id=3, port=22,
    )

    assert system_id == 42
    request = create_route.calls.last.request
    assert request.headers["x-csrf-token"] == "csrf-token-1"
    import json
    body = json.loads(request.content)
    assert body == {
        "name": "nas.int.example.invalid",
        "hostname": "nas.int.example.invalid",
        "credentialId": 3,
        "port": 22,
    }


@respx.mock
def test_create_system_rejected_for_api_token_style_error_is_surfaced():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={"status": "ok"}))
    respx.post(f"{DASH_BASE}/api/systems").mock(
        return_value=Response(403, json={"error": "API tokens cannot configure SSH connections"})
    )

    dashboard = make_dashboard()
    try:
        LinuxUpdateDashboard(dashboard).create_system(name="x", hostname="x", credential_id=1)
        assert False, "hätte DashboardError werfen müssen"
    except DashboardError as exc:
        assert "API tokens cannot configure SSH connections" in str(exc)


@respx.mock
def test_rename_system_hostname_preserves_existing_fields():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={"status": "ok"}))
    respx.get(f"{DASH_BASE}/api/systems/7").mock(return_value=Response(200, json={"system": {
        "id": 7, "name": "nas", "hostname": "10.0.0.5", "port": 2222, "credentialId": 9,
        "hostKeyVerificationEnabled": 0,
    }}))
    put_route = respx.put(f"{DASH_BASE}/api/systems/7").mock(return_value=Response(200, json={"status": "ok"}))

    dashboard = make_dashboard()
    LinuxUpdateDashboard(dashboard).rename_system_hostname(7, "nas.int.example.invalid")

    import json
    body = json.loads(put_route.calls.last.request.content)
    assert body == {
        "name": "nas",
        "hostname": "nas.int.example.invalid",
        "port": 2222,
        "credentialId": 9,
        "hostKeyVerificationEnabled": False,
    }
    assert put_route.calls.last.request.headers["x-csrf-token"] == "csrf-token-1"


@respx.mock
def test_list_credentials():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={"status": "ok"}))
    respx.get(f"{DASH_BASE}/api/credentials").mock(return_value=Response(200, json={"credentials": [
        {"id": 1, "name": "root-key", "kind": "sshKey", "summary": "root@ssh-key", "referenceCount": 2, "references": []},
    ]}))

    dashboard = make_dashboard()
    credentials = LinuxUpdateDashboard(dashboard).list_credentials()

    assert credentials[0]["name"] == "root-key"


# --- API-Token und wiederverwendete Sitzung -----------------------------------------

def make_token_dashboard(username="", secret="", token="ludash_tok"):
    did = models.create_dashboard(
        kind="linux_update_dashboard", label="ludash", url=DASH_BASE, username=username,
        secret=settings.encrypt_secret(secret) if secret else "", api_token=settings.encrypt_secret(token),
        verify_tls=0, enabled=1,
    )
    return models.get_dashboard(did)


@respx.mock
def test_token_reads_without_login():
    login = respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={}))
    systems = respx.get(f"{DASH_BASE}/api/systems").mock(return_value=Response(200, json={"systems": [{"id": 1}]}))

    conn = LinuxUpdateDashboard(make_token_dashboard())
    assert conn.list_systems() == [{"id": 1}]
    assert conn.list_systems() == [{"id": 1}]

    assert not login.called
    assert systems.calls.last.request.headers["authorization"] == "Bearer ludash_tok"


@respx.mock
def test_token_without_login_cannot_create():
    conn = LinuxUpdateDashboard(make_token_dashboard())
    try:
        conn.create_system("a", "a.lan", credential_id=1)
        assert False, "hätte DashboardAuthError werfen müssen"
    except DashboardAuthError as exc:
        assert "Benutzername und Passwort" in str(exc)


@respx.mock
def test_writes_use_session_even_with_token():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    login = respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={}))
    create = respx.post(f"{DASH_BASE}/api/systems").mock(return_value=Response(200, json={"id": 7}))

    conn = LinuxUpdateDashboard(make_token_dashboard(username="admin", secret="pw"))
    assert conn.create_system("a", "a.lan", credential_id=1) == 7
    assert login.called and "authorization" not in create.calls.last.request.headers


@respx.mock
def test_session_is_reused_across_connections():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    login = respx.post(f"{DASH_BASE}/api/auth/login").mock(
        return_value=Response(200, json={}, headers={"set-cookie": "ludash_session=s1; Path=/"}))
    systems = respx.get(f"{DASH_BASE}/api/systems").mock(return_value=Response(200, json={"systems": []}))

    dashboard = make_dashboard()
    for _ in range(4):  # z.B. Übersicht, Reiter am Eintrag, Verknüpfungs-Punkte …
        conn = LinuxUpdateDashboard(dashboard)
        conn.list_systems()
        conn.close()

    assert login.call_count == 1
    assert "ludash_session=s1" in systems.calls.last.request.headers["cookie"]


@respx.mock
def test_expired_session_logs_in_once_more():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    login = respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={}))
    respx.get(f"{DASH_BASE}/api/systems").mock(side_effect=[
        Response(200, json={"systems": []}), Response(401, json={"error": "expired"}), Response(200, json={"systems": [{"id": 2}]})])

    dashboard = make_dashboard()
    LinuxUpdateDashboard(dashboard).list_systems()
    assert LinuxUpdateDashboard(dashboard).list_systems() == [{"id": 2}]
    assert login.call_count == 2


@respx.mock
def test_login_rate_limit_is_explained():
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf_cookie_response())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(429, json={"error": "Too many requests"}))
    try:
        LinuxUpdateDashboard(make_dashboard()).list_systems()
        assert False, "hätte DashboardAuthError werfen müssen"
    except DashboardAuthError as exc:
        assert "5 pro Minute" in str(exc) and "API-Token" in str(exc)


@respx.mock
def test_test_connection_reports_token_and_login():
    respx.get(f"{DASH_BASE}/api/systems").mock(return_value=Response(200, json={"systems": [{"id": 1}, {"id": 2}]}))
    ok, message = LinuxUpdateDashboard(make_token_dashboard()).test_connection()
    assert ok and "API-Token: ok, 2 Systeme" in message and "keine Zugangsdaten" in message


def test_migration_adds_api_token_to_existing_table(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "alt.db"
    with sqlite3.connect(db) as conn:  # Tabelle im Format vor 0.11
        conn.execute("""CREATE TABLE dashboards (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL,
                        url TEXT NOT NULL, username TEXT NOT NULL, secret TEXT NOT NULL, verify_tls INTEGER NOT NULL DEFAULT 0,
                        enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO dashboards VALUES (1, 'linux_update_dashboard', 'alt', 'http://x', 'admin', 'geheim', 0, 1, 't', 't')")
    monkeypatch.setenv("DOMAINHUB_DB_PATH", str(db))
    models.init_db()
    row = models.get_dashboard(1)
    assert row["api_token"] is None and row["username"] == "admin"
