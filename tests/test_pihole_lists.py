"""Pi-hole-Reiter „Blocklisten“ und „Allow-/Denylist“, inkl. Erklärungen."""
import re

from fastapi.testclient import TestClient

from app import domain_info, models
from app.main import app
from tests.test_pihole_sync import piholes  # noqa: F401  (Fixture)


def _login(client, capsys):
    captured = capsys.readouterr()
    match = re.search(r"Passwort: (\S+)", captured.out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def test_lists_page_shows_catalog_stats_and_replica_state(capsys, piholes):  # noqa: F811
    master_t, replica_t, fakes = piholes
    fakes[master_t["id"]].lists[0].update(address="https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts",
                                          number=81234, date_updated=1_700_000_000)
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/pihole/lists").text

    assert "StevenBlack Unified Hosts" in page and "81.234" in page
    assert "Wogegen die Listen schützen" in page
    assert "nicht erreichbar · keine Kopie" in page          # Status 4 der Kinder-Liste
    assert 'title="ph-replica: fehlt"' in page               # Replika hat die Liste nicht


def test_add_list_fills_comment_starts_gravity_and_syncs(capsys, piholes):  # noqa: F811
    master_t, replica_t, fakes = piholes
    url = "https://cdn.jsdelivr.net/gh/hagezi/dns-blocklists@latest/adblock/pro.txt"
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/pihole/lists/add", data={"target_id": master_t["id"], "address": url + "\n", "type": "block",
                                                      "gravity": "on"}, follow_redirects=False)

    added = next(a for a in fakes[master_t["id"]].lists if a["address"] == url)
    assert added["comment"].startswith("HaGeZi Pro")
    assert fakes[master_t["id"]].gravity_runs == 1
    assert any(a["address"] == url for a in fakes[replica_t["id"]].lists)  # per Sync übertragen
    assert "Replika" in resp.headers["location"]


def test_toggle_and_delete_list(capsys, piholes):  # noqa: F811
    master_t, _, fakes = piholes
    address = "https://lists.example/ads.txt"
    with TestClient(app) as client:
        _login(client, capsys)
        client.post("/pihole/lists/toggle", data={"target_id": master_t["id"], "address": address, "type": "block", "enabled": "0"})
        disabled = next(a for a in fakes[master_t["id"]].lists if a["address"] == address)["enabled"]
        client.post("/pihole/lists/delete", data={"target_id": master_t["id"], "address": address, "type": "block"})

    assert disabled is False
    assert not any(a["address"] == address for a in fakes[master_t["id"]].lists)


def test_invalid_list_address_is_rejected(capsys, piholes):  # noqa: F811
    master_t, _, fakes = piholes
    before = len(fakes[master_t["id"]].lists)
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/pihole/lists/add", data={"target_id": master_t["id"], "address": "keine-url"},
                           follow_redirects=False)
    assert "error=" in resp.headers["location"] and len(fakes[master_t["id"]].lists) == before


def test_domains_page_explains_entries(capsys, piholes):  # noqa: F811
    master_t, _, fakes = piholes
    fakes[master_t["id"]].domains.append({"id": 5, "domain": "s.youtube.com", "type": "allow", "kind": "exact",
                                          "comment": None, "groups": [0], "enabled": True, "date_added": 1_700_000_000})
    with TestClient(app) as client:
        _login(client, capsys)
        allow = client.get("/pihole/domains").text
        deny = client.get("/pihole/domains?type=deny").text

    assert "YouTube (Google)" in allow and "Wiedergabeverlauf" in allow and "Erklärung als Kommentar übernehmen" in allow
    assert "tracker/[a-z]+" in deny and "Suchmuster" in deny     # Regex der Denylist
    assert "s.youtube.com" not in deny


def test_add_wildcard_domain_with_explanation_and_sync(capsys, piholes):  # noqa: F811
    master_t, replica_t, fakes = piholes
    with TestClient(app) as client:
        _login(client, capsys)
        resp = client.post("/pihole/domains/add", data={
            "target_id": master_t["id"], "type": "allow", "mode": "wildcard",
            "domain": "https://ct.sendgrid.net/ls/click?x=1", "auto_comment": "on"}, follow_redirects=False)
        bad = client.post("/pihole/domains/add", data={"target_id": master_t["id"], "type": "allow", "mode": "exact",
                                                       "domain": "kein domain!"}, follow_redirects=False)

    entry = next(d for d in fakes[master_t["id"]].domains if "sendgrid" in d["domain"])
    assert entry["domain"] == domain_info.wildcard_regex("ct.sendgrid.net") and entry["kind"] == "regex"
    assert "SendGrid" in entry["comment"] and "E-Mails" in entry["comment"]
    assert any("sendgrid" in d["domain"] for d in fakes[replica_t["id"]].domains)
    assert "type=allow" in resp.headers["location"]
    assert "error=" in bad.headers["location"]


def test_domain_comment_toggle_delete(capsys, piholes):  # noqa: F811
    master_t, _, fakes = piholes
    form = {"target_id": master_t["id"], "domain": "ok.example", "type": "allow", "kind": "exact"}
    with TestClient(app) as client:
        _login(client, capsys)
        client.post("/pihole/domains/comment", data=form)
        commented = next(d for d in fakes[master_t["id"]].domains if d["domain"] == "ok.example")["comment"]
        client.post("/pihole/domains/toggle", data={**form, "enabled": "0"})
        enabled = next(d for d in fakes[master_t["id"]].domains if d["domain"] == "ok.example")["enabled"]
        client.post("/pihole/domains/delete", data=form)

    assert commented  # Erklärung (hier: Vermutung bzw. Grundtext) eingetragen
    assert enabled is False
    assert not any(d["domain"] == "ok.example" for d in fakes[master_t["id"]].domains)


def test_explain_endpoint(capsys, piholes):  # noqa: F811
    with TestClient(app) as client:
        _login(client, capsys)
        info = client.get("/pihole/domains/explain?domain=captive.apple.com&type=allow&mode=exact").json()
        wildcard = client.get("/pihole/domains/explain?domain=*.netflix.com&type=deny&mode=wildcard").json()

    assert info["provider"] == "Apple" and info["category"] == "system"
    assert wildcard["provider"] == "Netflix" and wildcard["subdomains"] is True and "Gesperrt" in wildcard["why"]


def test_explain_knowledge_base():
    assert domain_info.explain("foo.googlevideo.com")["provider"] == "YouTube (Google)"
    assert domain_info.explain("unbekannt.example")["confidence"] == "unbekannt"
    assert domain_info.explain(r"^ad[0-9]+\.", "regex", "deny")["domain"] is None
    assert domain_info.regex_to_domain(r"(\.|^)example\.com$") == ("example.com", True)
    assert domain_info.list_info("https://v.firebog.net/hosts/RPiList-Phishing.txt")["category"] == "malware"
