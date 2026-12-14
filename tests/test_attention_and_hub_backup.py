"""Handlungsbedarf (Seite und Menü-Zähler) und die Sicherung des Hubs selbst."""
import os
import re
import sqlite3

from fastapi.testclient import TestClient

from app import attention, hub_backup, models, settings, update_status
from app.main import app
from tests.conftest import make_entry


def _login(client, capsys):
    client.post("/login", data={"username": "admin", "password": re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)})


def test_attention_lists_open_points_and_menu_counts_them(monkeypatch, capsys):
    host = make_entry(type="host", name="host.nas.int.example.invalid", target_address="10.0.0.5", target_port=None, scheme=None)
    service = make_entry(name="wiki.int.example.invalid", target_address="10.0.0.5",
                         options={"dockhand_connection_id": 1, "dockhand_container_id": "weg"})
    info = {"count": 4, "security": 2, "reboot": True, "reachable": True, "checked": None, "check_error": None,
            "system": "nas", "system_id": 1, "dashboard_id": 1}
    monkeypatch.setattr(update_status, "host_update_info", lambda e: info if e["id"] == host["id"] else None)
    # Dockhand ist geladen, der verknüpfte Container aber verschwunden; eine Quelle fiel aus
    update_status._cache["dockhand:1:envs"] = {1: {"id": 1, "name": "e1", "host": None, "public_ip": None, "error": None,
                                                    "containers": [], "pending": []}}
    update_status._last_refresh = 1.0
    update_status._errors[:] = ["Dockhand: nicht erreichbar"]
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/attention").text
        assert "4 Paket-Updates, davon 2 sicherheitsrelevant · Neustart nötig" in page
        assert "nicht mehr auffindbar" in page and service["name"] in page
        assert "Update-Stand nicht abrufbar" in page and "Dockhand: nicht erreichbar" in page
        # Zähler am Menüpunkt, auf jeder Seite
        badge = re.search(r'href="/attention"[^>]*>.*?<span class="nav-badge nav-badge-(\w+)">(\d+)</span>', client.get("/list").text, re.S)
        assert badge and badge.group(1) == "warning" and int(badge.group(2)) == 3


def test_attention_is_calm_without_findings_and_never_breaks_a_page(monkeypatch, capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        assert "Kein Handlungsbedarf" in client.get("/attention").text
        assert "nav-badge" not in client.get("/list").text

        def broken():
            raise RuntimeError("kaputt")
        monkeypatch.setattr(attention, "provider", broken)
        attention.reset()
        assert client.get("/list").status_code == 200


def test_hub_backup_copy_download_and_pruning(tmp_path, capsys):
    make_entry(name="wiki.int.example.invalid")
    folder = tmp_path / "ziel"
    with TestClient(app) as client:
        _login(client, capsys)
        saved = client.post("/settings/hub-backup", data={"hub_backup_hours": "12", "hub_backup_keep": "2",
                                                         "hub_backup_dir": str(folder), "action": "now"}, follow_redirects=True)
        assert "Gesichert: homelab-hub-" in saved.text and settings.get_int("hub_backup_hours") == 12
        copies = hub_backup.copies()
        assert len(copies) == 1 and copies[0]["name"] in saved.text

        # die Kopie ist eine vollständige, lesbare Datenbank
        conn = sqlite3.connect(os.path.join(folder, copies[0]["name"]))
        assert conn.execute("SELECT name FROM entries").fetchall() == [("wiki.int.example.invalid",)]
        conn.close()

        fresh = client.get("/settings/hub-backup/download")
        assert fresh.content[:15] == b"SQLite format 3" and "homelab-hub-" in fresh.headers["content-disposition"]
        assert client.get(f"/settings/hub-backup/download?name={copies[0]['name']}").content[:15] == b"SQLite format 3"
        # kein Pfad von außen
        assert client.get("/settings/hub-backup/download?name=../domainhub.db", follow_redirects=False).status_code == 303

    for stamp in ("20260101-000000", "20260102-000000", "20260103-000000"):
        (folder / f"homelab-hub-{stamp}.db").write_bytes(b"x")
    assert hub_backup.prune() == 2 and len(hub_backup.copies()) == 2


def test_hub_backup_reports_unwritable_folder(tmp_path, capsys):
    blocker = tmp_path / "datei"
    blocker.write_text("keine Mappe")
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.post("/settings/hub-backup", data={"hub_backup_hours": "0", "hub_backup_keep": "3",
                                                        "hub_backup_dir": str(blocker / "unter"), "action": "now"},
                           follow_redirects=True).text
    assert "fehlgeschlagen" in page
    hub_backup.run_scheduled()   # der Zeitplan darf daran nicht scheitern
