"""„Speichern & abgleichen“ im Eintragsformular: speichert und schreibt nur diesen Eintrag
sofort in die Ziele (auch im Probelauf-Modus); ohne den Knopf bleibt alles beim nächsten Lauf."""
import re

from fastapi.testclient import TestClient

from app import models, settings
from app.main import app
from tests.conftest import make_entry, make_target
from tests.test_reconcile import fake_registry  # noqa: F401 - Fixture


def _login(client, capsys):
    match = re.search(r"Passwort: (\S+)", capsys.readouterr().out)
    client.post("/login", data={"username": "admin", "password": match.group(1)})


def _form(entry, target, **extra):
    return {"name": entry["name"], "name_mode": "full", "enabled": "on", "target_address": entry["target_address"],
            "target_port": str(entry["target_port"]), "scheme": "http", "note": "", f"target_{target['id']}": "on",
            **extra}


def test_save_and_sync_writes_only_this_entry(fake_registry, capsys):  # noqa: F811
    npm = make_target("npm", label="NPM")
    entry = make_entry(name="app.int.example.invalid")
    other = make_entry(name="other.int.example.invalid")
    settings.set("dry_run", "1")                       # Probelauf-Modus: der Knopf schreibt trotzdem
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/entries/{entry['id']}")
        assert 'name="sync" value="1"' in page.text and "Speichern &amp; abgleichen" in page.text

        plain = client.post(f"/entries/{entry['id']}", data=_form(entry, npm, target_address="10.0.0.20"))
        assert "msg=gespeichert" in str(plain.url) and models.get_mapping(entry["id"], npm["id"]) is None

        synced = client.post(f"/entries/{entry['id']}", data=_form(entry, npm, target_address="10.0.0.21", sync="1"))
        assert "Gespeichert+und+abgeglichen" in str(synced.url) and "NPM%3A+angelegt" in str(synced.url)
        mapping = models.get_mapping(entry["id"], npm["id"])
        assert mapping and fake_registry["stores"][npm["id"]][mapping["remote_id"]].fields["addr"] == "10.0.0.21"
        assert models.get_mapping(other["id"], npm["id"]) is None
        run = models.list_runs(limit=1)[0]
        assert run["dry_run"] == 0 and run["trigger"] == "eintrag:admin"

        again = client.post(f"/entries/{entry['id']}", data=_form(entry, npm, target_address="10.0.0.21", sync="1"))
        assert "schon+aktuell" in str(again.url)

        fake_registry["fail_flags"][npm["id"]] = True
        broken = client.post(f"/entries/{entry['id']}", data=_form(entry, npm, target_address="10.0.0.22", sync="1"))
        assert "error=Abgleich+mit+Problemen" in str(broken.url)
        assert models.get_entry(entry["id"])["target_address"] == "10.0.0.22"   # gespeichert ist es trotzdem


def test_new_entry_with_sync(fake_registry, capsys):  # noqa: F811
    npm = make_target("npm", label="NPM")
    with TestClient(app) as client:
        _login(client, capsys)
        assert 'name="sync" value="1"' in client.get("/entries/new?type=service").text
        response = client.post("/entries/new", data={"type": "service", "name": "neu", "enabled": "on",
                                                     "target_address": "10.0.0.30", "target_port": "8080",
                                                     "scheme": "http", f"target_{npm['id']}": "on", "sync": "1"})
        entry = models.get_entry_by_name("neu")
        assert entry and models.get_mapping(entry["id"], npm["id"])
        assert "abgeglichen" in str(response.url)


def test_mcp_entry_tools_can_sync(fake_registry):  # noqa: F811
    from app import mcp
    npm = make_target("npm", label="NPM")
    token_id, _ = mcp.create_token("c", {a: "write" for a in mcp.AREA_IDS}, None, "admin")
    token = models.get_mcp_token(token_id)
    settings.set("mcp_enabled", "1")
    mcp.save_config({"areas": {a: {"read": True, "write": True} for a in mcp.AREA_IDS}, "tools": {}})
    preview = mcp.call_tool(token, "entry_create", {"type": "service", "name": "app", "address": "10.0.0.5",
                                                    "port": 80, "sync": True})
    assert '"preview": true' in preview["content"][0]["text"] and models.get_entry_by_name("app") is None
    done = mcp.call_tool(token, "entry_create", {"type": "service", "name": "app", "address": "10.0.0.5", "port": 80,
                                                 "sync": True, "confirm": True})
    assert "abgeglichen" in done["content"][0]["text"]
    entry = models.get_entry_by_name("app")
    assert models.get_mapping(entry["id"], npm["id"])
    moved = mcp.call_tool(token, "entry_update", {"entry": "app", "address": "10.0.0.6", "sync": True, "confirm": True})
    assert "NPM: geändert" in moved["content"][0]["text"]
