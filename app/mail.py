"""E-Mail: Benachrichtigungen und Statusmeldungen per SMTP.

Wie Pushover meldet der Hub per E-Mail, was sich geändert hat (dieselben Anlässe,
`homeassistant.KINDS`, eigene Auswahl und eigenes Gedächtnis `email_memory`). Anders als
bei Pushover kommt alles eines Laufs in **einer** E-Mail — wer gerade drei Ausfälle hat,
bekommt eine Nachricht, nicht drei. Dazu verschicken die Statusmeldungen
(app/reports.py) ihre Berichte über `send()`.

Versand über einen beliebigen SMTP-Server: STARTTLS (Port 587), SSL/TLS (Port 465) oder
unverschlüsselt (nur im eigenen Netz sinnvoll). Das Passwort liegt verschlüsselt in den
Einstellungen. An den Server gehen Betreff und Text der Meldung.
"""
from __future__ import annotations

import json
import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any, Optional

from app import audit, homeassistant, models, progress, settings

SECURITY = {"starttls": "STARTTLS (meist Port 587)", "ssl": "SSL/TLS (meist Port 465)", "none": "unverschlüsselt"}
_lock = threading.Lock()


class MailError(Exception):
    """Der SMTP-Server war nicht erreichbar oder hat die Nachricht abgelehnt."""


def recipients(value: Optional[str] = None) -> list[str]:
    text = settings.get("email_to") if value is None else value
    return [a for a in (p.strip() for p in str(text or "").replace(";", ",").split(",")) if "@" in a]


def configured() -> bool:
    return bool(settings.get("smtp_host").strip() and settings.get("email_from").strip() and recipients())


def enabled() -> bool:
    return settings.get_bool("email_enabled") and configured()


def kinds() -> set[str]:
    return {k for k in (part.strip() for part in settings.get("email_kinds").split(",")) if k in homeassistant.KINDS}


def memory() -> dict:
    try:
        data = json.loads(settings.get("email_memory") or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _remember(data: dict) -> None:
    settings.set("email_memory", json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def forget() -> None:
    _remember({})


def _password() -> str:
    cipher = settings.get("smtp_password")
    if not cipher:
        return ""
    try:
        return settings.decrypt_secret(cipher)
    except ValueError:
        return ""


def _connect() -> smtplib.SMTP:
    host = settings.get("smtp_host").strip()
    if not host:
        raise MailError("E-Mail ist nicht eingerichtet (SMTP-Server fehlt)")
    try:
        port = int(settings.get("smtp_port") or 0) or None
    except ValueError:
        port = None
    security = settings.get("smtp_security")
    context = ssl.create_default_context()
    try:
        with progress.step(f"SMTP-Server {host}: verbinden — wartet auf Antwort"):
            if security == "ssl":
                server: smtplib.SMTP = smtplib.SMTP_SSL(host, port or 465, timeout=15, context=context)
            else:
                server = smtplib.SMTP(host, port or 587, timeout=15)
                if security == "starttls":
                    server.starttls(context=context)
            username = settings.get("smtp_username").strip()
            if username:
                server.login(username, _password())
        return server
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError("Der SMTP-Server lehnt Benutzername oder Passwort ab.") from exc
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        raise MailError(f"SMTP-Server {host} nicht erreichbar oder abgelehnt ({type(exc).__name__}: {exc})") from exc


def _message(subject: str, body: str, to: list[str]) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject[:200]
    msg["From"] = settings.get("email_from").strip()
    msg["To"] = ", ".join(to)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="homelab-hub")
    msg.set_content(body)
    return msg


def send(subject: str, body: str, to: Optional[list[str]] = None) -> None:
    """Eine E-Mail an die eingetragenen Empfänger (oder `to`)."""
    to = to or recipients()
    if not to or not settings.get("email_from").strip():
        raise MailError("E-Mail ist nicht eingerichtet (Absender oder Empfänger fehlt)")
    server = _connect()
    try:
        server.send_message(_message(subject, body, to))
    except smtplib.SMTPRecipientsRefused as exc:
        raise MailError("Der SMTP-Server lehnt die Empfänger ab: " + ", ".join(exc.recipients)) from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise MailError(f"E-Mail nicht gesendet ({type(exc).__name__}: {exc})") from exc
    finally:
        try:
            server.quit()
        except (smtplib.SMTPException, OSError):
            pass


def check() -> str:
    """Verbindung und Anmeldung prüfen, ohne etwas zu senden."""
    server = _connect()
    try:
        server.noop()
    finally:
        try:
            server.quit()
        except (smtplib.SMTPException, OSError):
            pass
    return f"Verbindung zu {settings.get('smtp_host').strip()} steht" + (" — Anmeldung gelungen" if settings.get("smtp_username").strip() else "")


def send_test(actor: Optional[str] = None) -> None:
    send("Homelab Hub: Testnachricht", "Wenn du das liest, kommen E-Mails aus dem Homelab Hub an.\n"
         + (f"\n{homeassistant.hub_link('/notifications')}\n" if homeassistant.hub_link("/") else ""))
    audit.log("notify", "email_testnachricht", actor=actor, empfaenger=len(recipients()))


def _digest(messages: list[dict]) -> tuple[str, str]:
    """Betreff und Text einer E-Mail mit allen Meldungen eines Laufs."""
    if len(messages) == 1:
        subject = messages[0]["title"]
    else:
        problems = sum(1 for m in messages if m["type"] == "problem")
        parts = ([f"{problems} Problem{'e' if problems != 1 else ''}"] if problems else []) + (
            [f"{len(messages) - problems} Entwarnung{'en' if len(messages) - problems != 1 else ''}"] if len(messages) > problems else [])
        subject = "Homelab Hub: " + " und ".join(parts)
    lines = []
    for m in messages:
        lines.append(("✖ " if m["type"] == "problem" else "✔ ") + m["title"].removeprefix("Homelab Hub: "))
        lines.append("   " + m["message"])
        link = homeassistant.hub_link(m.get("path") or "/")
        if link:
            lines.append("   " + link)
        lines.append("")
    lines.append("— Homelab Hub")
    return subject, "\n".join(lines)


def run(trigger: str = "manual", actor: Optional[str] = None) -> dict:
    """Stand mit dem Gedächtnis vergleichen und Neues in einer E-Mail melden."""
    from app import update_status

    with _lock:
        mem = memory()
        result: dict[str, Any] = {"time": models.now(), "ok": False, "trigger": trigger, "events": 0, "sent": 0, "error": None}
        try:
            if not configured():
                raise MailError("E-Mail ist nicht eingerichtet (SMTP-Server, Absender oder Empfänger fehlt)")
            if homeassistant.overview_provider is None:
                raise MailError("Übersicht ist noch nicht bereit")
            data, reach_ok = homeassistant.overview_provider()
            events = homeassistant.changes(mem, data, reach_ok, update_status.last_refresh() is not None)
            result["events"] = len(events)
            wanted = [e for e in events if homeassistant.wanted(e, kinds())]
            if wanted:
                subject, body = _digest(homeassistant.messages(wanted))
                send(subject, body)
                result["sent"] = 1
            result["ok"] = True
        except MailError as exc:
            result["error"] = str(exc)
            progress.fail(str(exc))
        previous_error = (mem.get("last") or {}).get("error")
        mem["last"] = result
        _remember(mem)
        if result["error"] and (result["error"] != previous_error or trigger != "schedule"):
            audit.log("notify", "email_fehlgeschlagen", actor=actor, fehler=result["error"])
        elif result["sent"]:
            audit.log("notify", "email_gesendet", actor=actor, ereignisse=result["events"])
        return result


def run_scheduled() -> None:
    if not enabled():
        return
    try:
        run(trigger="schedule")
    except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
        audit.log("system", "email_fehler", fehler=str(exc))
