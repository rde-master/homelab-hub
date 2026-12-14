"""iOS-Widgets über Scriptable: Layout, Blöcke, Farben, Token, Seiten und das Skript selbst."""
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import models, widgets
from app.main import app

MOCK = Path(__file__).parent / "fixtures" / "scriptable_mock.js"


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _service(sid, name, reach=None, has_update=False, enabled=True):
    return {"id": sid, "name": name, "short": name.split(".")[0], "enabled": enabled, "reach": reach,
            "has_update": has_update, "container": {"image": "nginx:1.27"} if has_update else None}


def _machine(mid, name, short, reach=None, backup=None, packages=0, services=(), enabled=True):
    return {"id": mid, "key": f"m{mid}", "name": name, "short": short, "enabled": enabled, "reach": reach,
            "hub": f"/entries/{mid}", "kind_label": "LXC-Container", "has_update": bool(packages), "updates": packages,
            "backup": backup, "container_updates": None,
            "pkg_updates": {"count": packages, "security": 0, "reboot": False} if packages else None,
            "services": list(services)}


def _overview():
    """Zwei Bereiche: auf pve1 ist die NAS offline und ein Dienst hat ein Update, pve2 ist ruhig."""
    return {"groups": [
        {"id": "pve-pve1", "label": "pve1", "sub": "Proxmox-Host", "machines": [
            _machine(1, "host.nas.home.example", "nas", reach="error",
                     backup={"state": "warn", "reason": "letzte Sicherung vor 3 Tagen"},
                     services=[_service(11, "cloud.home.example", reach="ok", has_update=True)]),
            _machine(2, "host.dns.home.example", "dns", reach="ok", backup={"state": "ok", "reason": ""}, packages=4),
        ]},
        {"id": "pve-pve2", "label": "pve2", "sub": "Proxmox-Host", "machines": [
            _machine(3, "host.media.home.example", "media", reach="ok", backup={"state": "ok", "reason": ""},
                     services=[_service(31, "films.home.example", reach="ok")]),
        ]},
    ]}


def _by_label(blocks):
    return {b["label"]: b for b in blocks if b["type"] == "row"}


# --- Layout aus dem Editor ---------------------------------------------------------------

def test_layout_wird_geprueft_und_begrenzt():
    layout = widgets.parse_layout({
        "items": [{"kind": "title", "text": "  " + "x" * 60}, {"kind": "issues", "count": 99}, {"kind": "issues"},
                  {"kind": "spacer", "text": "wird verworfen"}],
        "style": {"appearance": "dark", "accent": "kariert", "background": "gradient", "fontSize": 7}})
    assert layout["items"] == [{"kind": "title", "text": "x" * 40}, {"kind": "issues", "count": 12},
                               {"kind": "issues", "count": 3}, {"kind": "spacer"}]
    assert layout["style"] == {"appearance": "dark", "accent": "state", "background": "gradient", "fontSize": "normal"}


def test_unbekannter_baustein_oder_zu_viele_machen_das_layout_ungueltig():
    assert widgets.parse_layout({"items": [{"kind": "kontostand"}]}) is None
    assert widgets.parse_layout({"items": [{"kind": "spacer"}] * (widgets.MAX_ITEMS + 1)}) is None
    assert widgets.parse_layout({"items": "title"}) is None and widgets.parse_layout(None) is None
    assert widgets.parse_layout({"items": []}) == {"items": [], "style": widgets.DEFAULT_STYLE}


def test_jede_vorlage_ist_ein_gueltiges_layout():
    for template in widgets.TEMPLATES:
        items = widgets.TEMPLATE_LAYOUTS[template]
        assert widgets.parse_layout({"items": items})["items"] == items
        assert widgets.TEMPLATE_SIZES[template] in widgets.SIZES and widgets.TEMPLATE_INFO[template]["title"]
    assert set(widgets.ITEM_LABELS) == set(widgets.ITEM_KINDS)


# --- Daten und Blöcke --------------------------------------------------------------------

def test_offene_punkte_zaehlen_wie_der_handlungsbedarf():
    data = widgets.collect(_overview())
    # NAS offline + Backup-Warnung, dns mit Paket-Updates, cloud mit neuem Image
    assert [(i["name"], i["brief"], i["state"]) for i in data["issues"]] == [
        ("nas", "offline", "error"), ("nas", "Backup-Warnung", "warn"),
        ("cloud", "neues Image", "warn"), ("dns", "4 Paket-Updates", "warn")]
    assert data["state"] == "error"
    assert (data["machines"], data["services"], data["monitored"], data["online"], data["offline"]) == (3, 2, 5, 4, 1)
    assert data["updates"] == 2 and data["backup"] == {"ok": 2, "warn": 1, "error": 0}
    assert data["healthy"] == pytest.approx(2 / 5)      # nas, cloud und dns haben etwas offen
    assert [(a["label"], a["open"], a["state"]) for a in data["areas"]] == [("pve1", 4, "error"), ("pve2", 0, "ok")]


def test_bloecke_der_statusvorlage():
    data = widgets.collect(_overview())
    blocks = widgets.layout_blocks(widgets.TEMPLATE_LAYOUTS["status"], "large", data)
    assert blocks[0] == {"type": "title", "text": "Homelab Hub"}
    assert blocks[1] == {"type": "big", "value": "4 offen", "color": "red"}
    assert blocks[2] == {"type": "bar", "value": 0.4, "color": "red"}
    rows = _by_label(blocks)
    assert rows["Erreichbar"] == {"type": "row", "label": "Erreichbar", "value": "4 / 5", "color": "red"}
    assert rows["Updates"]["value"] == "2" and rows["Updates"]["color"] == "orange"
    assert rows["Backup"]["value"] == "2 / 3" and rows["Backup"]["color"] == "orange"
    assert blocks[7:9] == [{"type": "row", "label": "nas", "value": "offline", "color": "red"},
                           {"type": "row", "label": "nas", "value": "Backup-Warnung", "color": "orange"}]


def test_was_nicht_in_die_groesse_passt_faellt_unten_weg():
    data = widgets.collect(_overview())
    small = widgets.layout_blocks(widgets.TEMPLATE_LAYOUTS["status"], "small", data)
    # Überschrift 1 + große Zahl 2 + Balken ½ + zwei Zeilen = 5½ von 6: Backup und die Liste passen nicht mehr
    assert [b["type"] for b in small] == ["title", "big", "bar", "spacer", "row", "row"]
    assert [b["label"] for b in small if b["type"] == "row"] == ["Erreichbar", "Updates"]
    issues = widgets.layout_blocks(widgets.TEMPLATE_LAYOUTS["issues"], "medium", data)
    assert len(issues) == 5 and issues[0]["text"] == "Handlungsbedarf"


def test_ruhiger_stand_und_leerer_hub():
    quiet = {"groups": [_overview()["groups"][1]]}
    blocks = widgets.layout_blocks(widgets.TEMPLATE_LAYOUTS["status"], "large", widgets.collect(quiet))
    assert blocks[1] == {"type": "big", "value": "Alles ok", "color": "accent"}
    assert blocks[2]["value"] == 1.0 and _by_label(blocks)["Updates"]["value"] == "keine"
    assert blocks[-1] == {"type": "row", "label": "Nichts offen", "value": ""}
    empty = widgets.layout_blocks(
        [{"kind": k} for k in widgets.ITEM_KINDS if k != "title"], "large", widgets.collect({"groups": []}))
    rows = _by_label(empty)
    assert rows["Erreichbar"]["value"] == "—" and rows["Backup"]["value"] == "—"
    assert rows["Abgleich"]["value"] == "noch keiner" and rows["Maschinen · Dienste"]["value"] == "0 · 0"


def test_ohne_uptime_kuma_ist_die_erreichbarkeit_unbekannt():
    data = widgets.collect(_overview(), reliable=False)
    assert _by_label(widgets.layout_blocks([{"kind": "reach"}], "small", data))["Erreichbar"]["value"] == "unbekannt"


def test_bereiche_beschraenken_das_widget():
    data = widgets.collect(_overview(), ["pve-pve2"])
    assert data["issues"] == [] and data["state"] == "ok" and data["single"] == "pve2"
    assert (data["machines"], data["services"]) == (1, 1)
    blocks = widgets.layout_blocks(widgets.TEMPLATE_LAYOUTS["areas"], "medium", data)
    assert blocks[0]["text"] == "Bereiche" and _by_label(blocks) == {"pve2": {"type": "row", "label": "pve2", "value": "ok", "color": "green"}}
    assert widgets.layout_blocks([{"kind": "title", "text": ""}], "small", data)[0]["text"] == "pve2"
    # nichts aus dem anderen Bereich in der Antwort
    assert "nas" not in json.dumps(widgets.payload({"size": "large", "areas": ["pve-pve2"], "template": "status"}, _overview()))


def test_ablaeufe_zaehlen_nur_im_widget_ueber_alles():
    run_id = models.create_run("manual", False)
    models.finish_run(run_id, "aborted", {})
    quiet = {"groups": [_overview()["groups"][1]]}
    everything = widgets.collect(quiet)
    assert [(i["name"], i["brief"], i["state"]) for i in everything["issues"]] == [("Letzter Abgleich", "abgebrochen", "error")]
    assert widgets.collect(quiet, ["pve-pve2"])["issues"] == []
    row = widgets.layout_blocks([{"kind": "lastRun"}], "small", everything)[0]
    assert row["label"].startswith("Abgleich ") and (row["value"], row["color"]) == ("abgebrochen", "red")
    top = widgets.layout_blocks([{"kind": "topIssue"}], "small", everything)[0]
    assert (top["label"], top["value"], top["color"]) == ("Dringend: Letzter Abgleich", "abgebrochen", "red")


def test_deaktivierte_eintraege_zaehlen_nicht():
    overview = {"groups": [{"id": "standalone", "label": "Eigenständige Geräte", "sub": "", "machines": [
        _machine(1, "host.alt.home.example", "alt", reach="error", enabled=False,
                 services=[_service(2, "x.home.example", reach="error", enabled=False)])]}]}
    data = widgets.collect(overview)
    assert data["issues"] == [] and data["machines"] == 0 and data["offline"] == 0
    assert _by_label(widgets.layout_blocks([{"kind": "areas"}], "small", data))["Eigenständige Geräte"]["value"] == "leer"


def test_sperrbildschirm():
    data = widgets.collect(_overview())
    items = widgets.TEMPLATE_LAYOUTS["status"]
    assert widgets.lock_content(items, "lockRect", data) == {"lines": ["Homelab Hub", "4 offen", "Erreichbar 4 / 5"], "gauge": None}
    assert widgets.lock_content(items, "lockCircle", data) == {"lines": [], "gauge": {"value": 0.4, "label": "4"}}
    assert widgets.lock_content(items, "lockInline", data)["lines"] == ["Homelab: 4 offen · 1 offline"]
    quiet = widgets.collect(_overview(), ["pve-pve2"])
    assert widgets.lock_content(items, "lockCircle", quiet)["gauge"] == {"value": 1.0, "label": "ok"}
    assert widgets.lock_content(items, "lockInline", quiet)["lines"] == ["pve2: alles ok"]
    body = widgets.payload({"size": "lockRect", "areas": [], "template": "status"}, _overview())
    assert body["blocks"] == [] and len(body["lock"]["lines"]) == 3


# --- Farben ------------------------------------------------------------------------------

def test_akzent_folgt_dem_zustand_oder_der_wahl():
    style = dict(widgets.DEFAULT_STYLE)
    assert widgets.palette(style, "ok")["accent"] == ["#34c759", "#30d158"]
    assert widgets.palette(style, "error")["accent"] == ["#ff3b30", "#ff453a"]
    assert widgets.palette({**style, "accent": "indigo"}, "error")["accent"] == ["#5856d6", "#5e5ce6"]
    assert widgets.palette({**style, "fontSize": "large"})["scale"] == 1.2


def test_hintergrund_und_erscheinungsbild():
    style = dict(widgets.DEFAULT_STYLE)
    mono = widgets.palette({**style, "background": "mono"})
    assert mono["bg"] == ["#ffffff", "#000000"] and mono["accent"] == ["#000000", "#ffffff"]
    gradient = widgets.palette({**style, "background": "gradient", "accent": "blue"})
    assert gradient["gradient"][0] == ["#007aff", "#0a84ff"] and gradient["text"] == ["#ffffff", "#ffffff"]
    assert gradient["track"] != gradient["accent"]        # sonst wäre der Balken auf seiner Spur unsichtbar
    dark = widgets.palette({**style, "appearance": "dark", "background": "gradient", "accent": "blue"})
    assert dark["bg"] == ["#1c1c1e", "#1c1c1e"] and dark["gradient"][0] == ["#0a84ff", "#0a84ff"]
    light = widgets.palette({**style, "appearance": "light"})
    assert light["text"] == ["#000000", "#000000"] and light["scale"] == 1
    # jede Farbe ist „#rrggbb“ oder „#rrggbbaa“ — mehr versteht das Skript nicht
    for color in re.findall(r'"(#[^"]*)"', json.dumps([mono, gradient, dark, light])):
        assert re.fullmatch(r"#[0-9a-f]{6}([0-9a-f]{2})?", color)


# --- Seiten, Token, Abruf ----------------------------------------------------------------

def _script_from(page):
    match = re.search(r'<textarea id="widget-script"[^>]*>(.*?)</textarea>', page, re.S)
    return html.unescape(match.group(1)) if match else None


def _token(script):
    return re.search(r'const TOKEN = "([^"]+)";', script).group(1)


def _create(client, **data):
    form = {"template": "status", "size": "small", "origin": "https://hub.home.example", **data}
    response = client.post("/widgets/create", data=form, follow_redirects=False)
    assert response.status_code == 303
    return response.headers["location"]


def test_seiten_nur_angemeldet_und_abruf_nur_mit_token():
    with TestClient(app) as client:
        for path in ("/widgets", "/widgets/new", "/widgets/1"):
            assert client.get(path, follow_redirects=False).headers["location"] == "/login"
        assert client.post("/widgets/preview", data={"template": "status", "size": "small"},
                           follow_redirects=False).headers["location"] == "/login"
        assert client.post("/widgets/create", data={"template": "status", "size": "small"},
                           follow_redirects=False).headers["location"] == "/login"
        for headers in ({}, {"Authorization": "Bearer " + "x" * 43}, {"Authorization": "Basic abc"}):
            response = client.get("/api/widget", headers=headers)
            assert response.status_code == 401 and response.json()["message"].startswith("Ungültiges")
            assert response.json()["revoked"] is True
    assert models.list_widgets() == []


def test_musterseite_zeigt_vorlagen_und_anleitung(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/widgets").text
        for template in widgets.TEMPLATES:
            assert widgets.TEMPLATE_INFO[template]["title"] in page and f'name="template" value="{template}"' in page
        assert "In drei Schritten" in page and "Scriptable" in page and "Noch kein Widget angelegt." in page
        assert page.count("data-widget-stage") == 3 and "widgets.js" in page
        assert 'href="/widgets"' in page and "iOS-Widgets" in page          # Menüpunkt


def test_anlegen_zeigt_das_skript_einmal_und_speichert_nur_den_hash(capsys, monkeypatch):
    monkeypatch.setattr(widgets, "overview_provider", lambda: (_overview(), True))
    with TestClient(app) as client:
        _login(client, capsys)
        location = _create(client, size="large", area=["pve-pve1"])
        script = _script_from(client.get(location).text)
        assert 'const URL = "https://hub.home.example/api/widget";' in script
        assert "Status auf einen Blick" in script and "homelab-hub-1.json" in script
        token = _token(script)
        assert _script_from(client.get(location).text) is None          # erneutes Laden zeigt es nicht mehr
        assert _script_from(client.get("/widgets/1").text) is None

        row = models.list_widgets()[0]
        assert row["token_hash"] == widgets.hash_token(token) and row["areas"] == ["pve-pve1"] and row["layout"] is None
        assert row["origin"] == "https://hub.home.example" and row["last_used_at"] is None
        with models.connect() as conn:
            assert token not in json.dumps([dict(r) for r in conn.execute("SELECT * FROM widgets")])
            assert token not in json.dumps([dict(r) for r in conn.execute("SELECT * FROM audit")])

        response = client.get("/api/widget", headers={"Authorization": f"Bearer {token}"})
        body = response.json()
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert body["size"] == "large" and body["appUrl"] == "https://hub.home.example" and body["lock"] is None
        assert body["blocks"][1] == {"type": "big", "value": "4 offen", "color": "red"}
        assert body["style"]["accent"] == ["#ff3b30", "#ff453a"]
        assert models.get_widget(1)["last_used_at"]
        assert "in Benutzung" in client.get("/widgets").text


def test_abruf_braucht_keine_anmeldung(capsys, monkeypatch):
    monkeypatch.setattr(widgets, "overview_provider", lambda: (_overview(), True))
    with TestClient(app) as client:
        _login(client, capsys)
        token = _token(_script_from(client.get(_create(client)).text))
    with TestClient(app) as phone:      # ohne Sitzung, wie das iPhone
        assert phone.get("/api/widget", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        assert phone.get("/widgets", follow_redirects=False).status_code == 303


def test_editor_aendert_das_widget_ohne_neues_skript(capsys, monkeypatch):
    monkeypatch.setattr(widgets, "overview_provider", lambda: (_overview(), True))
    with TestClient(app) as client:
        _login(client, capsys)
        token = _token(_script_from(client.get(_create(client)).text))
        layout = {"items": [{"kind": "title", "text": "Keller"}, {"kind": "issues", "count": 2}],
                  "style": {"appearance": "dark", "accent": "purple", "background": "default", "fontSize": "small"}}
        response = client.post("/widgets/1", data={"name": "  Mein   Widget ", "size": "medium", "area": ["pve-pve1"],
                                                   "layout": json.dumps(layout)}, follow_redirects=False)
        assert response.status_code == 303 and "msg=Gesichert" in response.headers["location"]
        saved = models.get_widget(1)
        assert (saved["name"], saved["size"], saved["areas"], saved["layout"]) == ("Mein Widget", "medium", ["pve-pve1"], layout)
        body = client.get("/api/widget", headers={"Authorization": f"Bearer {token}"}).json()
        assert [b.get("text") or b.get("label") for b in body["blocks"]] == ["Keller", "nas", "nas"]
        assert body["style"]["accent"] == ["#bf5af2", "#bf5af2"] and body["style"]["scale"] == 0.85
        page = client.get("/widgets/1").text
        assert "Keller" in page and 'value="purple" selected' in page and "Zuletzt abgerufen" in page

        bad = client.post("/widgets/1", data={"name": "x", "size": "medium", "layout": '{"items": [{"kind": "nix"}]}'})
        assert bad.status_code == 400 and "Das Layout ist ungültig." in bad.text
        assert models.get_widget(1)["layout"] == layout


def test_eigenes_widget_aus_dem_editor(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        form = client.get("/widgets/new?vorlage=issues").text
        assert 'value="Handlungsbedarf"' in form and "data-widget-editor" in form and "Offene Punkte (Liste)" in form
        layout = {"items": [{"kind": "status"}, {"kind": "inventory"}], "style": dict(widgets.DEFAULT_STYLE)}
        response = client.post("/widgets/new", data={"name": "", "size": "lockCircle", "layout": json.dumps(layout),
                                                     "origin": "javascript:alert(1)"}, follow_redirects=False)
        assert response.status_code == 303
        row = models.list_widgets()[0]
        assert (row["name"], row["template"], row["size"], row["layout"]) == ("Eigenes Widget", "custom", "lockCircle", layout)
        script = _script_from(client.get(response.headers["location"]).text)
        assert 'const URL = "http://testserver/api/widget";' in script      # unbrauchbare Adresse → die der Anfrage
        missing = client.post("/widgets/new", data={"name": "x", "size": "small"})
        assert missing.status_code == 400 and models.list_widgets() == [row]


def test_neues_skript_entwertet_das_alte_und_widerrufen_sperrt(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        old = _token(_script_from(client.get(_create(client)).text))
        response = client.post("/widgets/1/renew", data={"origin": "http://10.0.0.9:8080"}, follow_redirects=False)
        script = _script_from(client.get(response.headers["location"]).text)
        new = _token(script)
        assert new != old and 'const URL = "http://10.0.0.9:8080/api/widget";' in script
        assert client.get("/api/widget", headers={"Authorization": f"Bearer {old}"}).status_code == 401
        assert client.get("/api/widget", headers={"Authorization": f"Bearer {new}"}).status_code == 200

        gone = client.post("/widgets/1/delete", follow_redirects=False)
        assert "widerrufen" in gone.headers["location"] and models.list_widgets() == []
        assert client.get("/api/widget", headers={"Authorization": f"Bearer {new}"}).status_code == 401
        assert client.get("/widgets/1", follow_redirects=False).headers["location"].startswith("/widgets?error=")
        events = [e["event"] for e in models.list_audit(category="widgets")]
        assert sorted(events) == ["angelegt", "neues_skript", "widerrufen"]


def test_vorschau_liefert_dieselbe_antwort_wie_der_abruf(capsys, monkeypatch):
    monkeypatch.setattr(widgets, "overview_provider", lambda: (_overview(), True))
    with TestClient(app) as client:
        _login(client, capsys)
        preview = client.post("/widgets/preview", data={"template": "areas", "size": "medium", "area": ["pve-pve1", "pve-pve2"]})
        assert preview.status_code == 200 and preview.headers["cache-control"] == "no-store"
        assert [b.get("label") for b in preview.json()["blocks"] if b["type"] == "row"] == ["pve1", "pve2"]
        layout = {"items": [{"kind": "health"}], "style": {"background": "gradient", "accent": "teal"}}
        custom = client.post("/widgets/preview", data={"layout": json.dumps(layout), "size": "lockCircle"}).json()
        assert custom["lock"]["gauge"] == {"value": 0.4, "label": "4"} and custom["style"]["gradient"]
        for data in ({"template": "status", "size": "riesig"}, {"template": "nix", "size": "small"},
                     {"layout": "kein json", "size": "small"}):
            assert client.post("/widgets/preview", data=data).status_code == 400
        assert models.list_widgets() == []       # die Vorschau legt nichts an


def test_nur_brauchbare_adressen_kommen_ins_skript():
    assert widgets.clean_origin("https://hub.home.example/") == "https://hub.home.example"
    assert widgets.clean_origin("http://[fd00::1]:8080") == "http://[fd00::1]:8080"
    for bad in ("javascript:alert(1)", "https://hub.example/pfad", 'https://x"; alert(1); "', "", None, "ftp://x"):
        assert widgets.clean_origin(bad) is None
    script = widgets.script("https://hub.example/api/widget", "tok", 7, 'Zeile 1\n"; alert(1); //')
    assert "\n".join(script.splitlines()[:1]) == '// Homelab Hub – Widget „Zeile 1 "; alert(1); //“'


# --- Das Skript selbst, ausgeführt mit einer Nachbildung von Scriptable ------------------

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node fehlt")


def _run_script(tmp_path, scenario, widget=None):
    path = tmp_path / "widget.js"
    path.write_text(widgets.script("https://hub.home.example/api/widget", "geheimes-token-0123456789", 7, "Test"), encoding="utf-8")
    result = subprocess.run(["node", str(MOCK), str(path), json.dumps(scenario)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@needs_node
def test_skript_zeichnet_die_bloecke_und_merkt_sie_sich(tmp_path):
    body = widgets.payload({"name": "Test", "size": "large", "areas": [], "template": "status",
                            "origin": "https://hub.home.example"}, _overview())
    out = _run_script(tmp_path, {"status": 200, "body": body})
    assert out["requests"] == [{"url": "https://hub.home.example/api/widget", "authorization": "Bearer geheimes-token-0123456789"}]
    assert out["texts"][:2] == ["Homelab Hub", "4 offen"] and "nas" in out["texts"] and "offline" in out["texts"]
    assert out["texts"][-1].startswith("Stand ") and out["images"] == 1 and out["url"] == "https://hub.home.example"
    assert out["cache"] == body and out["presented"] == "widget"


@needs_node
def test_skript_zeigt_ohne_verbindung_den_gemerkten_stand(tmp_path):
    body = widgets.payload({"size": "small", "areas": [], "template": "status"}, _overview())
    body["generatedAt"] = "2026-01-02T03:04:05+00:00"
    out = _run_script(tmp_path, {"fail": True, "cache": body})
    assert out["texts"][1] == "4 offen" and re.fullmatch(r"offline · Stand 02\.01\.,? \d\d:\d\d", out["texts"][-1])
    nothing = _run_script(tmp_path, {"fail": True})
    assert nothing["texts"][0] == "Homelab Hub: keine Verbindung" and "timed out" in nothing["texts"][1]


@needs_node
def test_skript_vergisst_nach_dem_widerruf_die_gemerkten_werte(tmp_path):
    body = widgets.payload({"size": "small", "areas": [], "template": "status"}, _overview())
    out = _run_script(tmp_path, {"status": 401, "cache": body,
                                 "body": {"message": "Ungültiges oder widerrufenes Widget.", "revoked": True}})
    assert out["texts"][0] == "Homelab Hub: keine Verbindung" and "widerrufen" in out["texts"][1]
    assert out["cache"] is None and "4 offen" not in out["texts"]
    # die 401 eines Proxys vor dem Hub (unterwegs, ohne VPN) ist kein Widerruf: der gemerkte Stand bleibt
    proxy = _run_script(tmp_path, {"status": 401, "body": {"error": "unauthorized"}, "cache": body})
    assert proxy["texts"][1] == "4 offen" and proxy["texts"][-1].startswith("offline · Stand ") and proxy["cache"] == body


@needs_node
@pytest.mark.parametrize("size, background", [("lockRect", "default"), ("lockCircle", "default"), ("lockInline", "default"),
                                              ("medium", "gradient"), ("small", "mono")])
def test_skript_laeuft_in_jeder_groesse_und_gestaltung(tmp_path, size, background):
    layout = {"items": [{"kind": k, **({"text": ""} if k == "title" else {}), **({"count": 3} if k == "issues" else {})}
                        for k in widgets.ITEM_KINDS], "style": {**widgets.DEFAULT_STYLE, "background": background}}
    body = widgets.payload({"size": size, "areas": [], "template": "custom", "layout": layout}, _overview())
    out = _run_script(tmp_path, {"status": 200, "body": body, "inApp": size == "medium"})
    if size == "lockCircle":
        assert out["texts"] == [] and out["images"] == 1
    elif size == "lockInline":
        assert out["texts"] == ["Homelab: 4 offen · 1 offline"]
    elif size == "lockRect":
        assert out["texts"] == ["Homelab Hub", "4 offen", "Erreichbar 4 / 5"]
    else:
        assert out["texts"][1] == "4 offen" and out["presented"] == ("medium" if size == "medium" else "widget")
