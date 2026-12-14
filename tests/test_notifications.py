"""Benachrichtigungen: E-Mail, Anlässe je Weg, Statusmeldungen (Inhalte, Zeitplan, Versand) und die Seite."""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import homeassistant, mail, models, pushover, reports, scheduler, settings
from app.main import app
from tests.test_dockhand_routes import _login
from tests.test_homeassistant import DOWN, UP, FakeHA, ha, lab  # noqa: F401 - Fixtures
from tests.test_pushover import FakePushover


class FakeSMTP:
    """smtplib.SMTP als Attrappe: merkt sich Verbindungen, Anmeldungen und Nachrichten."""
    sent: list = []
    logins: list = []
    refuse_login = False
    down = False

    def __init__(self, host, port, timeout=None, context=None):
        if FakeSMTP.down:
            raise OSError("Connection refused")
        self.host, self.port, self.tls = host, port, context is not None

    def starttls(self, context=None):
        self.tls = True

    def login(self, user, password):
        if FakeSMTP.refuse_login:
            import smtplib
            raise smtplib.SMTPAuthenticationError(535, b"nope")
        FakeSMTP.logins.append((user, password, self.tls))

    def noop(self):
        return (250, b"ok")

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)

    def quit(self):
        pass


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.logins, FakeSMTP.refuse_login, FakeSMTP.down = [], [], False, False
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)
    for key, value in {"smtp_host": "smtp.example.invalid", "smtp_port": "587", "smtp_security": "starttls",
                       "smtp_username": "hub", "email_from": "hub@example.invalid",
                       "email_to": "ich@example.invalid, du@example.invalid", "email_enabled": "1"}.items():
        settings.set(key, value)
    settings.set("smtp_password", settings.encrypt_secret("geheim"))
    return FakeSMTP


@pytest.fixture
def po(monkeypatch):
    fake = FakePushover()
    settings.set("pushover_token", settings.encrypt_secret("app-token"))
    settings.set("pushover_user", settings.encrypt_secret("user-key"))
    monkeypatch.setattr(pushover, "_client", lambda: httpx.Client(base_url=pushover.API, transport=httpx.MockTransport(fake.handle)))
    return fake


def _report(**fields):
    base = {"name": "Morgen", "enabled": 1, "schedule_kind": "daily", "hour": 7, "minute": 30, "weekdays": [],
            "every_hours": 6, "day_of_month": 1, "channels": ["email"], "sections": ["summary", "offline", "attention"],
            "areas": [], "only_issues": 0}
    return models.get_report(models.create_report(**{**base, **fields}))


# --- E-Mail ------------------------------------------------------------------------------------

def test_email_is_sent_with_starttls_and_login(smtp):
    assert mail.recipients() == ["ich@example.invalid", "du@example.invalid"] and mail.enabled()
    mail.send("Betreff", "Text")
    msg = smtp.sent[0]
    assert msg["Subject"] == "Betreff" and msg["To"] == "ich@example.invalid, du@example.invalid"
    assert msg["From"] == "hub@example.invalid" and msg.get_content().strip() == "Text"
    assert smtp.logins == [("hub", "geheim", True)]
    assert "Anmeldung gelungen" in mail.check()

    smtp.refuse_login = True
    with pytest.raises(mail.MailError, match="lehnt Benutzername oder Passwort ab"):
        mail.send("x", "y")
    smtp.refuse_login, smtp.down = False, True
    with pytest.raises(mail.MailError, match="nicht erreichbar"):
        mail.check()
    settings.set("email_to", "")
    assert mail.configured() is False


def test_email_reports_all_events_of_a_run_in_one_message(smtp, lab):  # noqa: F811
    settings.set("ha_hub_url", "https://hub.example.invalid")
    mail.run()                                                     # erster Lauf: nur merken
    assert smtp.sent == []
    lab["kuma"]["nas.int.example.invalid"] = DOWN
    lab["kuma"]["shop.int.example.invalid"] = DOWN
    result = mail.run()
    assert result["events"] == 2 and result["sent"] == 1 and len(smtp.sent) == 1
    body = smtp.sent[0].get_content()
    assert smtp.sent[0]["Subject"] == "Homelab Hub: 2 Probleme"
    assert "✖ nas ist nicht erreichbar" in body and "✖ shop ist nicht erreichbar" in body
    assert f"https://hub.example.invalid/entries/{lab['shop']['id']}" in body
    lab["kuma"]["shop.int.example.invalid"] = UP
    mail.run()
    assert smtp.sent[-1]["Subject"] == "Homelab Hub: shop ist wieder erreichbar"
    settings.set("email_kinds", "backup")
    lab["kuma"]["shop.int.example.invalid"] = DOWN
    assert mail.run()["sent"] == 0 and len(smtp.sent) == 2


# --- Statusmeldungen ---------------------------------------------------------------------------

def test_report_text_from_the_chosen_sections_and_areas(lab):  # noqa: F811
    lab["kuma"]["nas.int.example.invalid"] = DOWN
    built = reports.build(_report())
    labels = [s["label"] for s in built["sections"]]
    assert labels == ["Überblick", "Erreichbarkeit", "Handlungsbedarf"]
    assert "✖ nas" in built["text"] and "Zustand: mit Fehlern" in built["text"] and built["issues"] >= 2
    assert built["title"] == "Homelab Hub: Morgen"

    data, _ = homeassistant.overview_provider()
    web = next(g["id"] for g in data["groups"] for m in g["machines"] if m["name"].startswith("web"))
    nas = next(g["id"] for g in data["groups"] for m in g["machines"] if m["name"].startswith("nas"))
    if web != nas:   # nur die Bereiche des Webservers: der Ausfall des NAS gehört nicht dazu
        only_web = reports.build(_report(areas=[web], sections=["offline", "services"]))
        assert "nas" not in only_web["text"].split("ERREICHBARKEIT")[1] and "shop" in only_web["text"]

    every = reports.build(_report(sections=list(reports.SECTIONS)))
    assert [s["key"] for s in every["sections"]] == list(reports.SECTIONS)
    assert not any("nicht verfügbar" in line for s in every["sections"] for line in s["lines"])


def test_only_issues_and_delivery_over_all_channels(smtp, po, ha, lab):  # noqa: F811
    settings.set("ha_notify_services", "mobile_app_pixel")
    quiet = _report(only_issues=1, sections=["offline"], channels=["email"])
    assert reports.run(quiet["id"])["skipped"] is True and smtp.sent == []
    assert reports.run(quiet["id"], force=True)["sent"] == ["email"]          # „Jetzt senden“ geht immer

    lab["kuma"]["nas.int.example.invalid"] = DOWN
    big = _report(name="Alles", channels=["email", "pushover", "homeassistant"], sections=list(reports.SECTIONS))
    result = reports.run(big["id"], actor="admin")
    assert result["sent"] == ["email", "pushover", "homeassistant"] and result["errors"] == []
    assert smtp.sent[-1]["Subject"] == "Homelab Hub: Alles"
    assert len(po.sent[-1]["message"]) <= pushover.MAX_MESSAGE
    assert ha.calls[-1][0] == "notify/mobile_app_pixel" and ha.calls[-1][1]["title"] == "Homelab Hub: Alles"
    stored = models.get_report(big["id"])
    assert stored["last_sent_at"] and stored["last_error"] is None
    assert any(a["event"] == "statusmeldung_gesendet" for a in models.list_audit(category="notify"))

    settings.set("pushover_user", "")
    partial = reports.run(big["id"])
    assert partial["sent"] == ["email", "homeassistant"] and partial["errors"] == ["Pushover: Pushover ist nicht eingerichtet"]
    assert models.get_report(big["id"])["last_error"] == "Pushover: Pushover ist nicht eingerichtet"


def test_long_text_is_shortened_for_pushover():
    text = "\n".join(f"Zeile {i} " + "x" * 40 for i in range(80))
    short = reports._shorten(text, 1024, "… gekürzt")
    assert len(short) <= 1024 and short.endswith("… gekürzt") and short.splitlines()[0] == text.splitlines()[0]
    assert reports._shorten("kurz", 1024, "x") == "kurz"


def test_schedule_text_trigger_and_form_check():
    assert reports.schedule_text({"schedule_kind": "daily", "hour": 7, "minute": 5}) == "täglich um 07:05"
    assert reports.schedule_text({"schedule_kind": "weekly", "hour": 18, "minute": 0, "weekdays": [4, 0]}) == "Mo, Fr um 18:00"
    assert reports.schedule_text({"schedule_kind": "monthly", "hour": 6, "minute": 0, "day_of_month": 1}) == "am 1. jedes Monats um 06:00"
    assert reports.trigger_args({"schedule_kind": "hours", "every_hours": 6}) == ("interval", {"hours": 6})
    assert reports.trigger_args({"schedule_kind": "weekly", "hour": 18, "minute": 0, "weekdays": [4, 0]}) == \
        ("cron", {"hour": 18, "minute": 0, "day_of_week": "0,4"})

    class Form(dict):
        def getlist(self, key):
            value = self.get(key, [])
            return value if isinstance(value, list) else [value]

    good = Form(name=" Wochen  bericht ", schedule_kind="weekly", time="18:30", weekday=["6", "0", "9"], channel=["pushover", "x"],
                section=["hub", "summary", "kaputt"], area=["pve-a"], only_issues="on", enabled="on")
    fields, error = reports.clean(good)
    assert error is None and fields["name"] == "Wochen bericht" and fields["weekdays"] == [0, 6]
    assert fields["channels"] == ["pushover"] and fields["sections"] == ["summary", "hub"] and (fields["hour"], fields["minute"]) == (18, 30)
    for broken, message in ((Form(good, name=""), "Namen"), (Form(good, time="25:00"), "Uhrzeit"),
                            (Form(good, weekday=[]), "Wochentag"), (Form(good, channel=[]), "Weg"),
                            (Form(good, section=[]), "Inhalt"), (Form(good, schedule_kind="hours", every_hours="0"), "168")):
        assert message in reports.clean(broken)[1]


def test_scheduler_takes_the_reports(monkeypatch):
    added = []
    monkeypatch.setattr(scheduler._scheduler, "get_jobs", lambda: [])
    monkeypatch.setattr(scheduler._scheduler, "add_job", lambda fn, trigger, **kw: added.append((kw["id"], type(trigger).__name__, kw["args"])))
    daily = _report()
    hourly = _report(name="Häufig", schedule_kind="hours", every_hours=4)
    _report(name="Aus", enabled=0)
    scheduler.sync_report_jobs()
    assert sorted(added) == sorted([(f"report-{daily['id']}", "CronTrigger", [daily["id"]]),
                                    (f"report-{hourly['id']}", "IntervalTrigger", [hourly["id"]])])


# --- Seite ---------------------------------------------------------------------------------------

def test_page_matrix_email_settings_and_reports(smtp, po, monkeypatch, capsys):
    monkeypatch.setattr(scheduler, "sync_report_jobs", lambda: None)
    with TestClient(app) as client:
        _login(client, capsys)
        page = client.get("/notifications")
        matrix = client.post("/notifications/kinds", data={"kind_email": ["offline", "snapshot"], "kind_pushover": ["device"]},
                             follow_redirects=False)
        bad_mail = client.post("/notifications/email", data={"email_to": "kein empfänger"}, follow_redirects=False)
        saved_mail = client.post("/notifications/email", data={
            "email_enabled": "on", "smtp_host": "mail.example.invalid", "smtp_port": "465", "smtp_security": "ssl",
            "smtp_username": "hub", "smtp_password": "neu-geheim", "email_from": "hub@example.invalid",
            "email_to": "a@example.invalid; b@example.invalid"}, follow_redirects=False)
        checked = client.post("/notifications/email/check", follow_redirects=False)
        tested = client.post("/notifications/email/test", follow_redirects=False)
        test_subject = smtp.sent[-1]["Subject"]
        new_form = client.get("/notifications?neu=1")
        preview = client.post("/notifications/reports/preview", data={"name": "Test", "section": ["hub", "summary"]}).json()
        bad_report = client.post("/notifications/reports", data={"name": "x"}, follow_redirects=False)
        created = client.post("/notifications/reports", data={
            "name": "Abendbericht", "schedule_kind": "daily", "time": "21:00", "channel": ["email", "pushover"],
            "section": ["summary", "updates"], "enabled": "on"}, follow_redirects=False)
        report = models.list_reports()[0]
        edit = client.get(f"/notifications?edit={report['id']}")
        sent = client.post(f"/notifications/reports/{report['id']}/send", follow_redirects=False)
        listing = client.get("/notifications")
        deleted = client.post(f"/notifications/reports/{report['id']}/delete", follow_redirects=False)

    assert page.status_code == 200 and "Was über welchen Weg gemeldet wird" in page.text and "Noch keine Statusmeldung" in page.text
    assert "msg=" in matrix.headers["location"]
    assert settings.get("email_kinds") == "offline,snapshot" and settings.get("pushover_kinds") == "device"
    assert settings.get("ha_notify_kinds") == ""
    assert "error=" in bad_mail.headers["location"]
    assert "msg=" in saved_mail.headers["location"] and settings.get("email_to") == "a@example.invalid, b@example.invalid"
    assert settings.decrypt_secret(settings.get("smtp_password")) == "neu-geheim" and settings.get("smtp_security") == "ssl"
    assert "msg=" in checked.headers["location"] and "msg=" in tested.headers["location"]
    assert test_subject == "Homelab Hub: Testnachricht"
    assert "neu-geheim" not in listing.text and "neu-geheim" not in json.dumps(models.list_audit())
    assert "Neue Statusmeldung" in new_form.text and "Vorschau" in new_form.text
    assert preview["text"].index("ÜBERBLICK") < preview["text"].index("HOMELAB HUB") and preview["note"]
    assert "error=" in bad_report.headers["location"]
    assert "msg=" in created.headers["location"] and report["channels"] == ["email", "pushover"] and (report["hour"], report["minute"]) == (21, 0)
    assert "Statusmeldung bearbeiten" in edit.text and 'value="21:00"' in edit.text
    assert "msg=" in sent.headers["location"] and smtp.sent[-1]["Subject"] == "Homelab Hub: Abendbericht"
    assert po.sent[-1]["title"] == "Homelab Hub: Abendbericht"
    assert "Abendbericht" in listing.text and "täglich um 21:00" in listing.text
    assert "msg=" in deleted.headers["location"] and models.list_reports() == []
