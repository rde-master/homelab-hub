import pytest

from app import models


def test_check_db_dir_ok(tmp_path, monkeypatch):
    monkeypatch.setenv("DOMAINHUB_DB_PATH", str(tmp_path / "neu" / "x.db"))
    models.check_db_dir()
    assert not (tmp_path / "neu" / ".schreibtest").exists()


def test_check_db_dir_explains_unwritable_folder(tmp_path, monkeypatch):
    blocker = tmp_path / "datei"
    blocker.write_text("x")
    monkeypatch.setenv("DOMAINHUB_DB_PATH", str(blocker / "x.db"))
    with pytest.raises(RuntimeError, match="nicht beschreibbar"):
        models.check_db_dir()
