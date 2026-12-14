"""Dashy-Sicherungen: anlegen, vergleichen, zurückspielen, herunter- und hochladen."""
import copy
import io
import json
import re
import zipfile

import pytest
import yaml
from fastapi.testclient import TestClient

from app import dashy, dashy_backup, models, settings
from app.main import app

CONF = {"pageInfo": {"title": "Homelab"}, "appConfig": {"theme": "nord"},
        "pages": [{"name": "Medien", "path": "medien.yml"}],
        "sections": [{"name": "Monitoring", "items": [{"title": "Grafana", "url": "https://grafana.home.lan"},
                                                     {"title": "Kuma", "url": "https://kuma.home.lan"}]}]}
MEDIEN = {"pageInfo": {"title": "Medien"}, "sections": [{"name": "Filme", "items": [{"title": "Plex", "url": "https://plex.home.lan"}]}]}


class FakeDashy:
    """Dashy mit Dateien im Speicher; merkt sich jeden Schreibzugriff."""
    label = "dashy"

    def __init__(self, files=None, fail_on=None):
        self.files = copy.deepcopy(files if files is not None else {"conf.yml": CONF, "medien.yml": MEDIEN})
        self.fail_on = fail_on
        self.writes = []

    def list_files(self):
        return sorted(self.files)

    def get_config(self, filename="conf.yml"):
        return copy.deepcopy(self.files[filename])

    def put_config(self, filename, config):
        if filename == self.fail_on:
            raise dashy.DashyError(f"dashy: PUT /api/config/{filename} -> 400 ungültig")
        self.writes.append(filename)
        self.files[filename] = copy.deepcopy(config)

    read_dashboard = dashy.DashyClient.read_dashboard   # die echte Auswertung, nur ohne Netz

    def close(self):
        pass


@pytest.fixture
def lab(monkeypatch):
    fake = FakeDashy()
    monkeypatch.setattr(dashy_backup, "build_dashy_client", lambda row: fake)
    monkeypatch.setattr("app.main.build_dashy_client", lambda row: fake)
    cid = models.create_dashy_connection(label="dashy", url="http://dashy.invalid:4000",
                                         secret=settings.encrypt_secret("t"), verify_tls=0, enabled=1)
    return fake, models.get_dashy_connection(cid)


def _login(client, capsys):
    client.post("/login", data={"username": "admin", "password": re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)})


def test_backup_holds_all_files_encrypted(lab):
    fake, connection = lab
    result = dashy_backup.create(connection, "manual", "vor dem Umbau")

    assert result["stats"] == {"files": 2, "sections": 2, "items": 3, "bytes": result["stats"]["bytes"]}
    backup = models.get_dashy_backup(result["id"])
    assert backup["note"] == "vor dem Umbau" and backup["trigger"] == "manual"
    assert "grafana" not in backup["files"]                       # verschlüsselt abgelegt
    assert dashy_backup.files_of(backup) == {"conf.yml": CONF, "medien.yml": MEDIEN}
    assert list(dashy_backup.files_of(backup))[0] == "conf.yml"   # Startseite zuerst


def test_schedule_only_stores_changes_and_prunes(lab):
    fake, connection = lab
    settings.set("dashy_backup_keep", "2")
    dashy_backup.run_scheduled()
    dashy_backup.run_scheduled()                                   # unverändert → keine zweite
    assert len(models.list_dashy_backups(connection["id"])) == 1

    manual = dashy_backup.create(connection, "manual")["id"]
    for n in range(3):
        fake.files["conf.yml"]["pageInfo"]["title"] = f"Homelab {n}"
        dashy_backup.run_scheduled()
    backups = models.list_dashy_backups(connection["id"])
    # zwei automatische bleiben, die von Hand angelegte auch
    assert [b["trigger"] for b in backups].count("schedule") == 2 and manual in [b["id"] for b in backups]


def test_scheduled_backup_survives_unreachable_dashy(lab, monkeypatch):
    _, connection = lab

    def broken(row):
        raise dashy.DashyError("dashy: nicht erreichbar")
    monkeypatch.setattr(dashy_backup, "build_dashy_client", broken)
    dashy_backup.run_scheduled()                                   # darf nicht werfen
    assert models.list_dashy_backups(connection["id"]) == []


def test_restore_writes_only_differences_pages_first_and_keeps_safety_copy(lab):
    fake, connection = lab
    backup_id = dashy_backup.create(connection, "manual")["id"]
    # seitdem: Startseite geändert, Unterseite gelöscht, neue Datei dazu
    fake.files["conf.yml"]["sections"] = []
    del fake.files["medien.yml"]
    fake.files["neu.yml"] = {"sections": []}

    backup = models.get_dashy_backup(backup_id)
    rows = {r["file"]: r["state"] for r in dashy_backup.compare(dashy_backup.files_of(backup), fake.files)}
    assert rows == {"conf.yml": "changed", "medien.yml": "new", "neu.yml": "extra"}

    result = dashy_backup.restore(connection, backup, actor="admin")

    assert fake.writes == ["medien.yml", "conf.yml"]               # conf.yml verweist auf die Seite → zuletzt
    assert fake.files["conf.yml"] == CONF and fake.files["medien.yml"] == MEDIEN
    assert "neu.yml" in fake.files                                 # nur in Dashy: bleibt liegen
    safety = models.get_dashy_backup(result["safety_id"])
    assert safety["trigger"] == "restore" and dashy_backup.files_of(safety)["conf.yml"]["sections"] == []

    fake.writes.clear()
    assert dashy_backup.restore(connection, backup)["written"] == [] and fake.writes == []   # schon gleich


def test_restore_reports_what_was_written_when_dashy_rejects_a_file(lab):
    fake, connection = lab
    backup = models.get_dashy_backup(dashy_backup.create(connection, "manual")["id"])
    fake.files["conf.yml"]["sections"] = []
    fake.files["medien.yml"]["sections"] = []
    fake.fail_on = "conf.yml"

    with pytest.raises(dashy.DashyError) as err:
        dashy_backup.restore(connection, backup)

    assert "abgebrochen bei conf.yml" in str(err.value) and "bereits geschrieben: medien.yml" in str(err.value)
    assert [b["trigger"] for b in models.list_dashy_backups(connection["id"])] == ["restore", "manual"]


def test_zip_roundtrip_and_plain_yaml_upload(lab):
    _, connection = lab
    backup = models.get_dashy_backup(dashy_backup.create(connection, "manual", "notiz")["id"])
    data = dashy_backup.to_zip(backup)

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert set(archive.namelist()) == {"conf.yml", "medien.yml", dashy_backup.MANIFEST}
        assert yaml.safe_load(archive.read("conf.yml")) == CONF     # brauchbar für Dashys Datenverzeichnis
    files, meta = dashy_backup.from_upload(data, "x.zip")
    assert files == {"conf.yml": CONF, "medien.yml": MEDIEN} and meta["note"] == "notiz"

    # ZIP ohne Beschreibung (Dashys Datenverzeichnis): YAML der obersten Ebene, Unterordner zählen nicht
    plain = io.BytesIO()
    with zipfile.ZipFile(plain, "w") as archive:
        archive.writestr("conf.yml", yaml.safe_dump(CONF))
        archive.writestr("config-backups/conf.yml", "alt: true")
        archive.writestr("readme.txt", "hallo")
    assert dashy_backup.from_upload(plain.getvalue(), "daten.zip")[0] == {"conf.yml": CONF}
    assert dashy_backup.from_upload(yaml.safe_dump(MEDIEN).encode(), "medien.yml")[0] == {"medien.yml": MEDIEN}


@pytest.mark.parametrize("data, name, text", [
    (b"", "x.zip", "leer"),
    (b"- nur\n- eine\n- liste\n", "conf.yml", "kein gültiger Inhalt"),
    (b"a: [unbalanced", "conf.yml", "kein gültiges YAML"),
    (json.dumps({"files": {"../etc/passwd.yml": {}}}).encode(), "b.json", "Ungültiger Dateiname"),
    (json.dumps({"nichts": 1}).encode(), "b.json", "keine Homelab-Hub-Sicherung"),
    (b"irgendwas", "notiz.txt", "Unbekanntes Format"),
])
def test_upload_rejects_unusable_files(data, name, text):
    with pytest.raises(dashy_backup.BackupError) as err:
        dashy_backup.from_upload(data, name)
    assert text in str(err.value)


def test_pages_backup_download_upload_restore_and_delete(lab, capsys):
    fake, connection = lab
    cid = connection["id"]
    with TestClient(app) as client:
        _login(client, capsys)
        assert "Noch keine Sicherung" in client.get(f"/dashy/{cid}/backups").text

        created = client.post(f"/dashy/{cid}/backups", data={"note": "erste"}, follow_redirects=True)
        assert "Sicherung angelegt: 2 Datei(en), 2 Sektion(en), 3 Einträge." in created.text and "erste" in created.text
        backup_id = models.list_dashy_backups(cid)[0]["id"]
        assert "Sicherungen" in client.get("/dashy").text and "Sicherungen" in client.get(f"/dashy/{cid}/browse").text

        download = client.get(f"/dashy/{cid}/backups/{backup_id}/download")
        assert download.headers["content-type"] == "application/zip"
        assert download.headers["content-disposition"].startswith('attachment; filename="dashy-dashy-')

        # Stand ändern, dann das heruntergeladene ZIP hochladen: erst Vergleich, noch nichts geschrieben
        fake.files["conf.yml"]["sections"] = []
        uploaded = client.post(f"/dashy/{cid}/backups/upload", files={"file": ("sicherung.zip", download.content, "application/zip")},
                               follow_redirects=True)
        assert "Noch ist nichts in Dashy geändert" in uploaded.text and "wird überschrieben" in uploaded.text
        assert "unverändert" in uploaded.text and fake.writes == []
        upload_id = models.list_dashy_backups(cid)[0]["id"]

        done = client.post(f"/dashy/{cid}/backups/{upload_id}/restore", follow_redirects=True)
        assert "Zurückgespielt: conf.yml." in done.text and fake.files["conf.yml"] == CONF
        assert "vor dem Zurückspielen" in done.text
        assert "entspricht dieser Sicherung" in client.get(f"/dashy/{cid}/backups/{upload_id}/restore").text

        assert "Unbekanntes Format" in client.post(f"/dashy/{cid}/backups/upload", files={"file": ("x.txt", b"x", "text/plain")},
                                                   follow_redirects=True).text
        client.post(f"/dashy/{cid}/backups/{backup_id}/delete")
        assert models.get_dashy_backup(backup_id) is None

        saved = client.post(f"/dashy/{cid}/backups/settings", data={"dashy_backup_hours": "0", "dashy_backup_keep": "5"},
                            follow_redirects=True)
        assert "Einstellungen gespeichert" in saved.text and settings.get_int("dashy_backup_hours") == 0


def test_backups_outlive_their_connection_and_other_connections_cannot_touch_them(lab, capsys):
    fake, connection = lab
    backup_id = dashy_backup.create(connection, "manual")["id"]
    other = models.create_dashy_connection(label="zweites", url="http://dashy2.invalid", secret="", verify_tls=0, enabled=1)
    with TestClient(app) as client:
        _login(client, capsys)
        # fremde Sicherung: weder herunterladen noch zurückspielen
        assert client.get(f"/dashy/{other}/backups/{backup_id}/download", follow_redirects=False).status_code == 303
        client.post(f"/dashy/{other}/backups/{backup_id}/restore")
        assert fake.writes == []

        models.delete_dashy_connection(connection["id"])
        assert models.get_dashy_backup(backup_id)["connection_id"] is None
        page = client.get(f"/dashy/{other}/backups").text
        assert "Von gelöschten Verbindungen" in page and "aus „dashy“" in page


def test_restore_preview_names_items_that_return_vanish_or_change(lab, capsys):
    fake, connection = lab
    backup_id = dashy_backup.create(connection, "manual")["id"]
    section = fake.files["conf.yml"]["sections"][0]
    section["items"] = [{"title": "Grafana neu", "url": "https://grafana.home.lan"},      # geändert
                        {"title": "Wiki", "url": "https://wiki.home.lan"}]                # neu in Dashy; Kuma fehlt
    fake.files["conf.yml"]["appConfig"]["theme"] = "dracula"

    backup = models.get_dashy_backup(backup_id)
    row = dashy_backup.compare(dashy_backup.files_of(backup), fake.files)[0]
    ch = row["changes"]
    assert [i["title"] for i in ch["back"]] == ["Kuma"] and [i["title"] for i in ch["gone"]] == ["Wiki"]
    assert [i["title"] for i in ch["changed"]] == ["Grafana"] and ch["settings"] == ["appConfig"]

    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get(f"/dashy/{connection['id']}/backups/{backup_id}/restore").text
    assert "Kommt zurück" in page and "Verschwindet" in page and "Wird geändert" in page and "Aussehen und Verhalten" in page
