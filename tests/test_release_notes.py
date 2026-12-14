import importlib.util
from pathlib import Path

_path = Path(__file__).resolve().parent.parent / "tools" / "release_notes.py"
_spec = importlib.util.spec_from_file_location("release_notes", _path)
release_notes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_notes)

RELEASES = [
    {"version": "1.2.0", "date": "", "title": "Neues", "items": [("folder", "Funktion B", "Text B.", None)]},
    {"version": "1.1.0", "date": "", "title": "Älteres", "items": [("folder", "Funktion A", "Text A.", "/a")]},
    {"version": "1.0.0", "date": "", "title": "Uralt", "items": [("folder", "Funktion 0", "Text 0.", None)]},
]


def test_whatsnew_is_readable_without_import():
    releases = release_notes.load_releases()
    assert releases and all({"version", "title", "items"} <= set(r) for r in releases)


def test_render_collects_news_since_previous_version():
    notes = release_notes.render("1.2.1", "1.0.5", RELEASES, ["fix x (1.2.1)", "feature b (1.2.0)"])
    assert notes.index("Neu in 1.2.0: Neues") < notes.index("Neu in 1.1.0: Älteres")
    assert "Funktion 0" not in notes
    assert "- **Funktion B** — Text B." in notes
    assert "- fix x (1.2.1)" in notes
    assert "docker pull ghcr.io/rde-master/homelab-hub:1.2.1" in notes
    assert "Erste Veröffentlichung" not in notes


def test_render_patch_release_without_news():
    notes = release_notes.render("1.2.1", "1.2.0", RELEASES, ["fix x (1.2.1)"])
    assert "## Neu" not in notes and "- fix x (1.2.1)" in notes


def test_render_first_release():
    notes = release_notes.render("1.1.0", None, RELEASES, ["start"])
    assert "Neu in 1.1.0" in notes and "Neu in 1.0.0" not in notes
    assert "Erste Veröffentlichung" in notes
