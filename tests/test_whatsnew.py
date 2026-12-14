"""Was ist neu: Seite, Fenster nach einem Update und was ein Benutzer schon gesehen hat."""
from pathlib import Path

from fastapi.testclient import TestClient

from app import models, version, whatsnew
from app.main import app
from tests.test_dockhand_routes import _login


def _admin():
    return models.get_user_by_username("admin")


def test_every_release_with_new_functions_has_an_entry():
    """Erinnerung beim Hochzählen der Version: Zu jeder neuen Version (x.y) gehört ein Eintrag."""
    newest = whatsnew.parse(whatsnew.RELEASES[0]["version"])
    assert newest[:2] == whatsnew.parse(version.VERSION)[:2], "app/whatsnew.py: Eintrag für die neue Version fehlt"
    versions = [whatsnew.parse(r["version"]) for r in whatsnew.RELEASES]
    assert versions == sorted(versions, reverse=True) and len(set(versions)) == len(versions)
    for release in whatsnew.RELEASES:
        assert release["title"] and release["items"] and len(release["date"]) == 10
        for icon, title, text, href in release["items"]:
            assert title and text and (href is None or href.startswith("/"))


def test_icons_of_all_entries_exist():
    icons = (Path(whatsnew.__file__).parent / "templates" / "_icons.html").read_text(encoding="utf-8")
    for release in whatsnew.RELEASES:
        for icon, *_ in release["items"]:
            assert f"'{icon}':" in icons, icon


def test_popup_shows_what_came_after_the_seen_version(monkeypatch):
    monkeypatch.setattr(version, "VERSION", "0.39.0")
    assert whatsnew.popup(None) is None
    assert whatsnew.popup({"id": 1, "seen_version": "0.39.0"}) is None
    assert whatsnew.popup({"id": 1, "seen_version": "0.39.4"}) is None

    fresh = whatsnew.popup({"id": 1, "seen_version": "0.37.1"})
    assert [r["version"] for r in fresh["releases"]] == ["0.39.0", "0.38.0"] and fresh["more"] == 0
    # was erst nach der laufenden Version kommt, wird nicht angekündigt
    assert all(whatsnew.parse(r["version"]) <= (0, 39, 0) for r in fresh["releases"])

    old = whatsnew.popup({"id": 1, "seen_version": None})   # Benutzer aus der Zeit vor dieser Funktion
    assert len(old["releases"]) == whatsnew.POPUP_RELEASES and old["more"] > 0


def test_first_start_has_no_popup_and_an_update_shows_it_once(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        first = client.get("/list")
        assert _admin()["seen_version"] == version.VERSION
        models.set_user_seen_version(_admin()["id"], whatsnew.RELEASES[1]["version"])   # wie nach einem Update
        after_update = client.get("/list")
        again = client.get("/settings")
        closed = client.post("/whatsnew/seen")
        after_close = client.get("/list")

    assert 'id="whatsnew"' not in first.text and "Was ist neu" in first.text   # nur der Menüpunkt
    newest, before = whatsnew.RELEASES[0], whatsnew.RELEASES[1]
    assert 'id="whatsnew"' in after_update.text and newest["items"][0][1] in after_update.text
    assert before["items"][0][2][:40] not in after_update.text                 # schon Gesehenes kommt nicht noch einmal
    assert 'id="whatsnew"' in again.text                       # bleibt, bis es geschlossen wird
    assert closed.status_code == 204 and 'id="whatsnew"' not in after_close.text
    assert _admin()["seen_version"] == version.VERSION


def test_page_lists_releases_marks_new_ones_and_counts_as_seen(capsys):
    with TestClient(app) as client:
        _login(client, capsys)
        models.set_user_seen_version(_admin()["id"], "0.38.0")
        updated_at = _admin()["updated_at"]
        page = client.get("/whatsnew")
        later = client.get("/whatsnew")
        anonymous = TestClient(app).get("/whatsnew", follow_redirects=False)

    assert page.status_code == 200 and 'id="whatsnew"' not in page.text   # die Seite selbst zeigt kein Fenster
    assert page.text.count(">neu</span>") == sum(1 for r in whatsnew.RELEASES if whatsnew.parse(r["version"]) > (0, 38, 0))
    assert all(r["title"] in page.text for r in whatsnew.RELEASES)
    assert ">neu</span>" not in later.text
    assert _admin()["seen_version"] == version.VERSION and _admin()["updated_at"] == updated_at
    assert anonymous.status_code in (302, 303, 307)
