"""MCP-Dienst: Protokoll (Streamable HTTP, JSON-RPC), Anmeldung, Freigabe in drei Stufen
(Dienst, Bereich/Werkzeug, Token), Vorschau gefährlicher Werkzeuge, Geheimnisse, Werkzeuge
und Verwaltungsseite."""
import json
import re

import pytest
from fastapi.testclient import TestClient

from app import audit, ipam, mcp, models, settings
from app.main import app
from tests.conftest import make_entry, make_target

ALL_WRITE = {a: "write" for a in mcp.AREA_IDS}


@pytest.fixture(autouse=True)
def _fresh_limits():
    mcp.reset_failures()
    yield
    mcp.reset_failures()


def _token(scopes=None, label="claude"):
    token_id, plain = mcp.create_token(label, scopes if scopes is not None else ALL_WRITE, None, "admin")
    return models.get_mcp_token(token_id), plain


def _allow_all(write=True):
    settings.set("mcp_enabled", "1")
    mcp.save_config({"areas": {a: {"read": True, "write": write} for a in mcp.AREA_IDS}, "tools": {}})


def _rpc(client, plain, method, params=None, msg_id=1):
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers={"Authorization": f"Bearer {plain}"})


def _call(token, tool_name, **args):
    result = mcp.call_tool(token, tool_name, args)
    text = result["content"][0]["text"]
    return result["isError"], (json.loads(text) if not result["isError"] else text)


def _category():
    fields, error = ipam.validate_category({"name": "Server", "network": "10.0.0.0/24", "range_start": "10.0.0.10",
                                            "range_end": "10.0.0.29", "gateway": "10.0.0.1"})
    assert error is None
    return models.create_ip_category(**fields)


# --- Protokoll und Anmeldung -------------------------------------------------------------

def test_endpoint_auth_disabled_and_lockout():
    _, plain = _token()
    client = TestClient(app)
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
    wrong = client.post("/mcp", json={}, headers={"Authorization": "Bearer hhmcp_falsch"})
    assert wrong.status_code == 401 and "WWW-Authenticate" in wrong.headers
    assert _rpc(client, plain, "ping").status_code == 503            # Dienst ab Werk aus
    settings.set("mcp_enabled", "1")
    assert _rpc(client, plain, "ping").json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    for _ in range(mcp.FAIL_LIMIT):
        client.post("/mcp", json={}, headers={"Authorization": "Bearer hhmcp_x"})
    assert _rpc(client, plain, "ping").status_code == 429           # auch mit richtigem Token gesperrt


def test_initialize_notifications_and_methods():
    _, plain = _token()
    settings.set("mcp_enabled", "1")
    client = TestClient(app)
    init = _rpc(client, plain, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                              "clientInfo": {"name": "test", "version": "1"}}).json()["result"]
    assert init["protocolVersion"] == "2025-03-26" and init["serverInfo"]["name"] == "homelab-hub"
    assert "tools" in init["capabilities"] and "confirm" in init["instructions"]
    assert _rpc(client, plain, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == \
        mcp.PROTOCOL_VERSIONS[0]
    note = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                       headers={"Authorization": f"Bearer {plain}"})
    assert note.status_code == 202 and note.content == b""
    assert _rpc(client, plain, "gibtsnicht").json()["error"]["code"] == -32601
    assert _rpc(client, plain, "tools/call", {"name": "gibtsnicht"}).json()["error"]["code"] == -32602
    batch = client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                      {"jsonrpc": "2.0", "method": "notifications/initialized"}],
                        headers={"Authorization": f"Bearer {plain}"}).json()
    assert batch == [{"jsonrpc": "2.0", "id": 1, "result": {}}]
    assert client.get("/mcp").status_code == 405
    assert models.get_mcp_token_by_hash(mcp.hash_token(plain))["last_used_at"]


def test_tools_list_follows_config_and_token_scopes():
    reader, reader_plain = _token({"entries": "read", "ipam": "write"}, label="leser")
    writer, writer_plain = _token(label="schreiber")
    settings.set("mcp_enabled", "1")
    client = TestClient(app)

    def names(plain):
        return {t["name"] for t in _rpc(client, plain, "tools/list").json()["result"]["tools"]}

    assert "entries_list" in names(writer_plain) and "entry_create" not in names(writer_plain)   # Ändern ab Werk aus
    assert names(reader_plain) == {t.name for t in mcp.tools() if t.area in ("entries", "ipam") and t.kind == "read"}
    cfg = mcp.config()
    cfg["areas"]["entries"]["write"] = True
    cfg["tools"]["entry_delete"] = False
    mcp.save_config(cfg)
    assert {"entry_create", "entry_update"} <= names(writer_plain) and "entry_delete" not in names(writer_plain)
    assert "entry_create" not in names(reader_plain)                     # Token darf in Einträgen nur lesen
    tool = next(t for t in _rpc(client, writer_plain, "tools/list").json()["result"]["tools"] if t["name"] == "entry_update")
    assert tool["annotations"]["destructiveHint"] is True and "confirm" in tool["inputSchema"]["properties"]
    assert tool["inputSchema"]["additionalProperties"] is False

    blocked = _rpc(client, reader_plain, "tools/call", {"name": "entry_create", "arguments": {}}).json()["result"]
    assert blocked["isError"] and "darf" in blocked["content"][0]["text"]
    off = _rpc(client, writer_plain, "tools/call", {"name": "entry_delete", "arguments": {"entry": 1}}).json()["result"]
    assert off["isError"] and "ausgeschaltet" in off["content"][0]["text"]
    assert models.list_mcp_calls()[0]["status"] == "blocked"


def test_revoked_and_expired_tokens_fail():
    token, plain = _token()
    settings.set("mcp_enabled", "1")
    client = TestClient(app)
    assert _rpc(client, plain, "ping").status_code == 200
    models.update_mcp_token(token["id"], revoked_at=models.now())
    assert _rpc(client, plain, "ping").status_code == 401
    token2, plain2 = _token(label="alt")
    models.update_mcp_token(token2["id"], expires_at="2000-01-01T00:00:00+00:00")
    assert mcp.token_state(models.get_mcp_token(token2["id"])) == "expired"
    assert _rpc(client, plain2, "ping").status_code == 401


# --- Argumente, Geheimnisse ------------------------------------------------------------------

def test_argument_checks_and_secret_cleaning():
    token, _ = _token()
    _allow_all()
    error, text = _call(token, "entries_list", unbekannt=1)
    assert error and "Unbekannte Parameter" in text
    error, text = _call(token, "entries_list", type="rakete")
    assert error and "erlaubt sind" in text
    error, data = _call(token, "entries_list", limit="2")       # Zahl als Text wird angenommen
    assert not error
    error, text = _call(token, "entry_get")
    assert error and "fehlt" in text

    assert mcp.clean({"label": "x", "secret": "s", "nested": [{"api_token": "t", "ok": 1}], "smtp_password": "p"}) == \
        {"label": "x", "nested": [{"ok": 1}]}
    make_target("pihole", label="pi1", secret="streng-geheim")
    error, data = _call(token, "targets_list")
    assert not error and data["targets"][0]["label"] == "pi1" and "streng-geheim" not in json.dumps(data)


# --- Werkzeuge: Einträge ------------------------------------------------------------------------

def test_entry_create_update_delete_with_preview_and_audit():
    token, _ = _token(label="laptop")
    _allow_all()
    _category()
    fields, _ = ipam.validate_reservation({"address": "10.0.0.15", "label": "grafana-host", "kind": "planned"})
    models.create_ip_reservation(**fields)

    error, data = _call(token, "entry_create", type="machine", name="Mon1", address="10.0.0.15")
    assert not error, data
    entry = models.get_entry_by_name("mon1")
    assert entry and data["redeemed_planned_ip"] == ["grafana-host"]
    error, data = _call(token, "entry_create", type="service", name="grafana", address="10.0.0.15", port=3000)
    service = models.get_entry_by_name("grafana")
    assert json.loads(service["options"])["block_exploits"] is True and service["scheme"] == "http"
    error, text = _call(token, "entry_create", type="machine", name="mon1", address="10.0.0.16")
    assert error and "vergeben" in text

    error, data = _call(token, "entry_update", entry="mon1", note="Monitoring")   # harmlos: sofort
    assert not error and models.get_entry(entry["id"])["note"] == "Monitoring"
    error, data = _call(token, "entry_update", entry="mon1", enabled=False)      # abschalten: Vorschau
    assert data["preview"] and data["changes"]["enabled"] == {"old": 1, "new": 0}
    assert models.get_entry(entry["id"])["enabled"] == 1
    error, data = _call(token, "entry_update", entry="mon1", enabled=False, confirm=True)
    assert not error and models.get_entry(entry["id"])["enabled"] == 0

    error, data = _call(token, "entry_delete", entry="grafana")
    assert data["preview"] and models.get_entry(service["id"])
    error, data = _call(token, "entry_delete", entry=service["id"], confirm=True)
    assert not error and models.get_entry(service["id"]) is None

    events = models.list_audit(category="entries")
    assert {e["actor"] for e in events} == {"mcp:laptop"}
    mcp_events = models.list_audit(category="mcp")
    assert any(json.loads(e["detail"])["werkzeug"] == "entry_delete" for e in mcp_events)
    statuses = [c["status"] for c in models.list_mcp_calls(limit=20)]
    assert "preview" in statuses and "ok" in statuses


def test_find_entry_by_short_name_and_ambiguity():
    from app import mcp_tools
    make_entry(type="host", name="nas.a.example", target_address="10.0.0.5", target_port=None, scheme=None)
    make_entry(type="host", name="nas.b.example", target_address="10.0.0.6", target_port=None, scheme=None)
    make_entry(type="host", name="pve.a.example", target_address="10.0.0.7", target_port=None, scheme=None)
    assert mcp_tools.find_entry("pve")["name"] == "pve.a.example"
    with pytest.raises(mcp.ToolError, match="nicht eindeutig"):
        mcp_tools.find_entry("nas")
    assert mcp_tools.find_entry("nas.b.example")["target_address"] == "10.0.0.6"


# --- Werkzeuge: IP-Adressen und Abgleich ------------------------------------------------------

def test_ipam_tools_plan_reserve_release_lookup():
    token, _ = _token()
    _allow_all()
    _category()
    make_entry(type="host", name="srv", target_address="10.0.0.10", target_port=None, scheme=None)
    error, data = _call(token, "ipam_plan", label="k8s", category="Server", count=3)
    assert not error and [p["address"] for p in data["planned"]] == ["10.0.0.11", "10.0.0.12", "10.0.0.13"]
    error, text = _call(token, "ipam_plan", label="x", address="10.0.0.10")
    assert error and "belegt" in text
    error, data = _call(token, "ipam_reserve", label="Drucker", address="10.0.0.20", mac="aa:bb:cc:dd:ee:ff")
    assert not error
    error, data = _call(token, "ipam_lookup", ip="10.0.0.10")
    assert data["status"] == "used" and data["machines"] == ["srv"] and data["category"] == "Server"
    error, data = _call(token, "ipam_overview")
    assert data["totals"]["planned"] == 3 and data["categories"][0]["reserved"] == 1
    rid = _call(token, "ipam_reservations")[1]["reservations"][0]["id"]
    assert _call(token, "ipam_release", reservation_id=rid)[1]["preview"]
    _call(token, "ipam_release", reservation_id=rid, confirm=True)
    assert models.get_ip_reservation(rid) is None
    # Mehrere auf einmal: scheitert eine, wird keine angelegt
    before = len(models.list_ip_reservations())
    created, error = ipam.create_reservations({"label": "zu viele", "kind": "planned", "address": ""},
                                              category_id=models.list_ip_categories()[0]["id"], count=40)
    assert error and len(models.list_ip_reservations()) == before


def test_sync_run_previews_unless_dry_run(monkeypatch):
    token, _ = _token()
    _allow_all()
    calls = []
    monkeypatch.setattr("app.reconcile.run", lambda trigger, dry_run=None: calls.append((trigger, dry_run)) or
                        {"status": "success", "run_id": 7, "counters": {}})
    settings.set("dry_run", "0")
    error, data = _call(token, "sync_run")
    assert data["preview"] and calls == []
    error, data = _call(token, "sync_run", dry_run=True)
    assert not error and calls == [("mcp:claude", True)]
    error, data = _call(token, "sync_run", confirm=True)
    assert data["run_id"] == 7 and calls[-1] == ("mcp:claude", None)


def test_every_read_tool_answers_on_an_empty_hub():
    token, _ = _token()
    _allow_all(write=False)
    make_entry(type="host", name="nas", target_address="10.0.0.10", target_port=None, scheme=None)
    needs = {"entry_get": {"entry": "nas"}, "entry_check": {"entry": "nas"}, "sync_run_get": {"run_id": 1},
             "ipam_category": {"category": "x"}, "ipam_lookup": {"ip": "10.0.0.10"}, "ipam_free": {"category": "x"},
             "proxmox_guest": {"entry": "nas"}, "lxc_node_options": {"source_id": 1, "node": "x"},
             "lxc_job": {"job_id": 1}, "ansible_run_get": {"run_id": 1}, "pihole_job": {"job_id": 1}}
    for t in mcp.tools():
        if t.kind != "read":
            continue
        result = mcp.call_tool(token, t.name, needs.get(t.name, {}))
        assert "Interner Fehler" not in result["content"][0]["text"], (t.name, result)


def test_every_tool_is_documented():
    names = set()
    for t in mcp.tools():
        assert t.title and len(t.description) > 20 and t.name not in names
        names.add(t.name)
        for key, spec in t.params.items():
            assert "type" in spec, (t.name, key)
    assert {a for a in mcp.AREA_IDS} == {t.area for t in mcp.tools()}
    assert len(names) >= 60


# --- Verwaltungsseite ------------------------------------------------------------------------------

def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_settings_page_tokens_and_config(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/mcp/settings")
        assert page.status_code == 200 and "MCP-Dienst" in page.text and "entry_create" in page.text
        assert 'href="/mcp/settings"' in client.get("/").text                  # Navigation

        client.post("/mcp/settings/enabled", data={"enabled": "1"})
        assert settings.get_bool("mcp_enabled")
        form = {"label": "Laptop", "expires_days": "30", **{f"scope_{a}": "read" for a in mcp.AREA_IDS},
                "scope_entries": "write"}
        created = client.post("/mcp/tokens", data=form, follow_redirects=False)
        page = client.get(created.headers["location"])
        plain = re.search(r"(hhmcp_[A-Za-z0-9_-]+)", page.text).group(1)
        assert "claude mcp add --transport http homelab-hub" in page.text
        assert client.get(created.headers["location"]).text.count(plain) == 0   # nur einmal sichtbar
        token = models.list_mcp_tokens()[0]
        assert token["expires_at"] and mcp.scopes_of(token)["entries"] == "write"
        assert plain not in json.dumps(models.list_audit(category="mcp"))
        assert "error=" in str(client.post("/mcp/tokens", data=form).url)   # gleicher Name, aktiv

        config_form = {"area_entries_read": "on", "area_entries_write": "on", "tool_entries_list": "on",
                       "tool_entry_create": "on"}
        client.post("/mcp/settings/config", data=config_form)
        cfg = mcp.config()
        assert cfg["areas"]["entries"] == {"read": True, "write": True} and cfg["areas"]["ipam"]["read"] is False
        assert cfg["tools"].get("entry_delete") is False and "entry_create" not in cfg["tools"]

        tools = {t["name"] for t in _rpc(client, plain, "tools/list").json()["result"]["tools"]}
        assert tools == {"entries_list", "entry_create"}

        client.post("/mcp/tokens", data={"token_id": str(token["id"]), "label": "Laptop neu",
                                         **{f"scope_{a}": "none" for a in mcp.AREA_IDS}})
        assert mcp.scopes_of(models.get_mcp_token(token["id"]))["entries"] == "none"
        client.post(f"/mcp/tokens/{token['id']}/revoke")
        assert _rpc(client, plain, "ping").status_code == 401
        assert "widerrufen" in client.get("/mcp/settings").text
        client.post(f"/mcp/tokens/{token['id']}/delete")
        assert models.list_mcp_tokens() == []
        assert {e["event"] for e in models.list_audit(category="mcp")} >= {
            "dienst_eingeschaltet", "token_angelegt", "konfiguration_geaendert", "token_widerrufen", "token_geloescht"}
    assert "mcp" in audit.CATEGORIES


def test_lxc_create_preview_then_job(monkeypatch):
    from app import provision
    from tests.test_provision import TEMPLATE, FakePve
    fake = FakePve()
    monkeypatch.setattr(provision, "build_source_adapter", lambda source: fake)
    submitted = []
    monkeypatch.setattr(provision._executor, "submit", lambda fn, job_id: submitted.append(job_id))
    source_id = models.create_source(kind="proxmox", label="keller", url="https://pve.invalid:8006", username="hub@pve!hub",
                                     secret=settings.encrypt_secret("s"), verify_tls=0, enabled=1)
    _category()
    fields, _ = ipam.validate_reservation({"address": "10.0.0.14", "label": "docker2", "kind": "planned"})
    plan_id = models.create_ip_reservation(**fields)
    cred = models.create_ansible_credential(label="root", username="root", secret=settings.encrypt_secret("geheim-pw"))
    token, _ = _token(label="claude")
    _allow_all()
    args = dict(source_id=source_id, node="pve1", hostname="docker2", template=TEMPLATE, storage="local-lvm",
                profile="Mittel", ip="10.0.0.14", credential_id=cred)
    error, data = _call(token, "lxc_create", **args)
    assert not error, data
    assert data["preview"] and data["resources"].startswith("2 Kern(e), 2048 MB")
    assert data["network"].startswith("10.0.0.14/24 gw 10.0.0.1") and submitted == []
    error, data = _call(token, "lxc_create", **args, confirm=True)
    job = models.get_provision_job(data["job_id"])
    params = provision.params_of(job)
    assert submitted == [job["id"]] and job["actor"] == "mcp:claude"
    assert params["planned_id"] == plan_id and "geheim-pw" not in job["params"]
    error, data = _call(token, "lxc_job", job_id=job["id"])
    assert data["steps"][0]["step"] == "Prüfen"
