"""Statusmeldungen: regelmäßige Berichte über den Stand des Heimnetzes — frei zusammengestellt.

Eine Statusmeldung (`reports`) hat einen Namen, einen Zeitplan (täglich, an bestimmten
Wochentagen, monatlich oder alle N Stunden, jeweils zu einer Uhrzeit), die Wege, über die sie
geht (E-Mail, Pushover, Home Assistant), und ihre **Inhalte** — Abschnitte aus allem, was der
Hub weiß (`SECTIONS`). Wahlweise gilt sie nur für bestimmte Bereiche der Übersicht und geht
nur, wenn es etwas zu tun gibt.

Erzeugt wird reiner Text (`build`): je Abschnitt eine Überschrift und kurze Zeilen. Pushover
nimmt höchstens 1024 Zeichen — dort wird gekürzt und auf die E-Mail bzw. den Hub verwiesen.
Nichts hier fragt ein fremdes System ab außer dem Versand selbst; alles stammt aus dem, was der
Hub ohnehin vorhält (Übersicht, Backup- und Snapshot-Stand, Läufe, Geräte, IP-Verwaltung).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from app import audit, homeassistant, mail, models, pushover, settings, version

CHANNELS = {"email": "E-Mail", "pushover": "Pushover", "homeassistant": "Home Assistant"}
KINDS = {"daily": "täglich", "weekly": "an bestimmten Wochentagen", "monthly": "monatlich", "hours": "alle N Stunden"}
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
PUSHOVER_LIMIT = 1024
HA_LIMIT = 6000
MAX_LINES = 25          # Zeilen je Abschnitt, der Rest als „… und N weitere“
STATE_MARK = {"error": "✖", "warn": "▲", "ok": "✔", "none": "·", "off": "○"}


class ReportError(Exception):
    """Die Statusmeldung ließ sich nicht erzeugen oder über keinen Weg senden."""


# --- Abschnitte -------------------------------------------------------------------------------

def _short(name: Any) -> str:
    return str(name or "").split(".")[0] if "." in str(name or "") and not str(name).replace(".", "").isdigit() else str(name or "")


def _clip(lines: list[str]) -> list[str]:
    return lines[:MAX_LINES] + ([f"… und {len(lines) - MAX_LINES} weitere"] if len(lines) > MAX_LINES else [])


def _things(groups: list[dict]) -> tuple[list[dict], list[dict]]:
    machines = [m for g in groups for m in g["machines"] if m["id"] and m["enabled"]]
    services = [s for g in groups for m in g["machines"] for s in m["services"] if s["enabled"]]
    return machines, services


def _sec_summary(ctx: dict) -> tuple[list[str], int]:
    from app import widgets
    d = widgets.collect({"groups": ctx["groups"]}, None, ctx["reliable"])
    state = {"ok": "alles in Ordnung", "warn": "mit Warnungen", "error": "mit Fehlern"}.get(d["state"], "in Ordnung")
    lines = [f"Zustand: {state}",
             f"{d['machines']} Maschinen, {d['services']} Dienste",
             f"Erreichbar: {d['online']} von {d['monitored']} überwachten" + ("" if d["reliable"] else " (Uptime Kuma gerade nicht abrufbar)"),
             f"Offene Punkte: {len(d['issues'])}", f"Updates: {d['updates']}"]
    if sum(d["backup"].values()):
        lines.append(f"Backup: {d['backup']['ok']} ok, {d['backup']['warn']} Warnungen, {d['backup']['error']} Fehler")
    return lines, len(d["issues"])


def _sec_attention(ctx: dict) -> tuple[list[str], int]:
    from app import attention
    items = attention.collect({"groups": ctx["groups"]})
    if ctx["areas"]:
        items = [i for i in items if i["group"] not in ("runs", "setup")]
    labels = {gid: label for gid, label, _ in attention.GROUPS}
    lines = [f"{STATE_MARK[i['state']]} {_short(i['title'])} — {i['reason']} ({labels.get(i['group'], i['group'])})" for i in items]
    return _clip(lines) or ["Nichts offen."], len(items)


def _sec_offline(ctx: dict) -> tuple[list[str], int]:
    machines, services = _things(ctx["groups"])
    down = [t for t in machines + services if t["reach"] == "error"]
    lines = []
    for t in down:
        extra = (f" — Ursache: {', '.join(t['affected_by'])}" if t.get("affected_by")
                 else (f" — betrifft auch: {', '.join(t['affects'])}" if t.get("affects") else ""))
        lines.append(f"✖ {t['short']}{extra}")
    monitored = sum(1 for t in machines + services if t["reach"] is not None)
    return _clip(lines) or [f"Alles erreichbar ({monitored} überwacht)."], len(down)


def _sec_updates(ctx: dict) -> tuple[list[str], int]:
    machines, services = _things(ctx["groups"])
    lines = []
    for m in machines:
        parts = []
        pkg, docker = m.get("pkg_updates") or {}, m.get("container_updates") or {}
        if pkg.get("count"):
            parts.append(f"{pkg['count']} Pakete" + (f" ({pkg['security']} Sicherheit)" if pkg.get("security") else ""))
        if pkg.get("reboot"):
            parts.append("Neustart nötig")
        if docker.get("count"):
            parts.append(f"{docker['count']} Container: " + ", ".join(c["name"] for c in docker["containers"][:6]))
        if parts:
            lines.append(f"▲ {m['short']}: " + "; ".join(parts))
    for s in services:
        if s.get("image_update"):
            lines.append(f"▲ {s['short']}: neues Image")
        gh = s.get("github") or {}
        if gh.get("has_update"):
            lines.append(f"▲ {s['short']}: {gh['latest']} auf GitHub (installiert {gh['installed']})")
    return _clip(lines) or ["Keine Updates offen."], len(lines)


def _sec_github(ctx: dict) -> tuple[list[str], int]:
    _, services = _things(ctx["groups"])
    watched = [s for s in services if s.get("github")]
    new = [s for s in watched if s["github"]["has_update"]]
    lines = [f"▲ {s['short']}: {s['github']['latest']} (installiert {s['github']['installed']})" for s in new]
    if not watched:
        return ["Kein Dienst mit GitHub-Repository."], 0
    return _clip(lines) or [f"Alle {len(watched)} Repositories aktuell."], len(new)


def _sec_backup(ctx: dict) -> tuple[list[str], int]:
    from app import backup
    if not models.list_sources(kind="proxmox", enabled_only=True):
        return ["Keine Proxmox-Quelle."], 0
    data = backup.overview()
    if not data.get("has_data"):
        return ["Noch kein Backup-Stand."], 0
    c = data["counts"]
    lines = [f"{c['ok']} gesichert, {c['warn']} Warnungen, {c['error']} Fehler, {c['none']} ohne Backup"]
    bad = [g for g in data["guests"] if g["state"] in ("error", "warn")]
    lines += [f"{STATE_MARK[g['state']]} {g['name'] or g['vmid']}: {g['reason']}" for g in bad]
    return _clip(lines), len(bad)


def _sec_snapshots(ctx: dict) -> tuple[list[str], int]:
    from app import snapshots
    if not snapshots.available():
        return ["Keine Proxmox-Quelle."], 0
    data = snapshots.overview()
    if not data["has_data"]:
        return ["Noch kein Snapshot-Stand."], 0
    c = data["counts"]
    lines = [f"{c['ok']} regelmäßig, {c['warn']} ausgeblieben, {c['error']} Fehler, {c['none']} ohne Rhythmus"]
    for s in data["schedules"]:
        if s["enabled"]:
            lines.append(f"Zeitplan „{s['name']}“ ({s['interval_text']}): letzter Lauf "
                         + (datetime.fromisoformat(s["last_run_at"]).astimezone().strftime("%d.%m. %H:%M") if s["last_run_at"] else "noch nie")
                         + (f", {len(s['failed'])} fehlgeschlagen" if s["failed"] else ""))
    bad = [g for g in data["guests"] if g["state"] in ("error", "warn")]
    lines += [f"{STATE_MARK[g['state']]} {g['name'] or g['vmid']}: {g['reason']}" for g in bad]
    return _clip(lines), len(bad)


def _sec_devices(ctx: dict) -> tuple[list[str], int]:
    fresh = models.list_net_devices("new")
    lines = [f"▲ {d['name'] or d['mac']} — {d['ip'] or 'keine Adresse'}, {d['mac']}" for d in fresh]
    total = len(models.list_net_devices())
    return _clip(lines) or [f"Kein unbekanntes Gerät ({total} bekannt)."], len(fresh)


def _sec_runs(ctx: dict) -> tuple[list[str], int]:
    lines, problems = [], 0
    runs = models.list_runs(limit=1)
    if runs:
        r = runs[0]
        bad = r["status"] in ("error", "aborted", "partial")
        problems += bad
        lines.append(f"{'✖' if bad else '✔'} Letzter Abgleich: {r['status']}" + (" (Trockenlauf)" if r.get("dry_run") else "")
                     + f", {_clock(r['finished_at'] or r['started_at'])}")
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    recent = [r for r in models.list_ansible_runs(limit=50) if (r["finished_at"] or r["created_at"] or "") >= since]
    failed = [r for r in recent if r["status"] == "failed"]
    problems += len(failed)
    lines.append(f"Ansible (24 Std): {len(recent)} Läufe, {len(failed)} fehlgeschlagen")
    lines += [f"✖ {r['playbook'].split(':')[-1]} — {_clock(r['finished_at'] or r['created_at'])}" for r in failed[:10]]
    jobs = models.list_pihole_jobs(limit=1)
    if jobs:
        bad = jobs[0]["status"] not in ("success", "queued", "running")
        problems += bad
        lines.append(f"{'✖' if bad else '✔'} Pi-hole-Sync: {jobs[0]['status']}, {_clock(jobs[0]['finished_at'] or jobs[0]['created_at'])}")
    return lines or ["Noch keine Läufe."], problems


def _sec_machines(ctx: dict) -> tuple[list[str], int]:
    machines, _ = _things(ctx["groups"])
    lines = [f"{STATE_MARK.get(m['state'], '·')} {m['short']} ({m['kind_label']}, {m['address'] or '—'})"
             + (f" — {', '.join(m['reasons'])}" if m["reasons"] else "") for m in machines]
    return _clip(lines) or ["Keine Maschinen."], sum(1 for m in machines if m["state"] in ("error", "warn"))


def _sec_services(ctx: dict) -> tuple[list[str], int]:
    _, services = _things(ctx["groups"])
    lines = [f"{STATE_MARK.get(s['state'], '·')} {s['short']}" + (f":{s['port']}" if s.get("port") else "")
             + (f" — {', '.join(s['reasons'])}" if s["reasons"] else "") for s in services]
    return _clip(lines) or ["Keine Dienste."], sum(1 for s in services if s["state"] in ("error", "warn"))


def _sec_areas(ctx: dict) -> tuple[list[str], int]:
    lines = []
    for g in ctx["groups"]:
        c = g.get("counts") or {}
        lines.append(f"{g['label']}: {len(g['machines'])} Maschinen, {g.get('services', 0)} Dienste"
                     + (f" — {c.get('error', 0)} Fehler, {c.get('warn', 0)} Warnungen" if c.get("error") or c.get("warn") else ""))
    return lines or ["Keine Bereiche."], 0


def _sec_ipam(ctx: dict) -> tuple[list[str], int]:
    from app import ipam
    data = ipam.overview(include_unifi=False)
    lines = [f"{s['category']['name']} ({s['category']['network']}): {s['used']} belegt, {s['reserved']} reserviert, "
             f"{s['free']} frei — {s['percent']} %" for s in data["summaries"]]
    if data["totals"]["orphans"]:
        lines.append(f"▲ {data['totals']['orphans']} Adressen in keinem Netz")
    return lines or ["Keine Netze angelegt."], 0


def _sec_hub(ctx: dict) -> tuple[list[str], int]:
    from app import discover, hub_backup, selftest, update_status
    lines = [f"Version {version.VERSION}"]
    copies = hub_backup.copies()
    lines.append("Letzte Sicherung des Hubs: " + (copies[0]["name"] if copies else "noch keine"))
    lines.append("Update-Stand: " + (update_status.age_label() or "noch nicht geladen"))
    lines.append("Bestandssuche: " + (discover.age() or "noch nicht gelesen"))
    st = selftest.last()
    if st.get("at"):
        bad = sum(1 for sec in st.get("sections") or [] for c in sec.get("checks") or [] if c.get("state") == "error")
        lines.append(f"Selbsttest: {update_status.age_label(st['at'])}" + (f", {bad} Fehler" if bad else ", in Ordnung"))
    return lines, 0


def _clock(iso: Optional[str]) -> str:
    try:
        return datetime.fromisoformat(str(iso)).astimezone().strftime("%d.%m. %H:%M")
    except (TypeError, ValueError):
        return "—"


# Schlüssel → (Überschrift, Beschreibung für die Auswahl, Erzeuger, beachtet Bereiche)
SECTIONS: dict[str, tuple[str, str, Callable[[dict], tuple[list[str], int]], bool]] = {
    "summary": ("Überblick", "Zustand, Maschinen und Dienste, Erreichbarkeit, offene Punkte, Updates", _sec_summary, True),
    "attention": ("Handlungsbedarf", "alle offenen Punkte, schlimmste zuerst", _sec_attention, True),
    "offline": ("Erreichbarkeit", "was nicht erreichbar ist — mit Ursache und Betroffenem", _sec_offline, True),
    "updates": ("Updates", "Paket-, Container- und Image-Updates, neue Versionen", _sec_updates, True),
    "github": ("Neue Versionen (GitHub)", "Dienste, für die es eine neuere Version gibt", _sec_github, True),
    "backup": ("Backup", "Zustand der Proxmox-Sicherungen und was fehlt", _sec_backup, False),
    "snapshots": ("Snapshots", "Rhythmus, Zeitpläne und ausgebliebene Snapshots", _sec_snapshots, False),
    "devices": ("Neue Geräte im Netz", "unbekannte Geräte, die UniFi gesehen hat", _sec_devices, False),
    "runs": ("Abläufe", "letzter Abgleich, Ansible-Läufe der letzten 24 Stunden, Pi-hole-Sync", _sec_runs, False),
    "machines": ("Maschinen", "alle Maschinen mit Zustand", _sec_machines, True),
    "services": ("Dienste", "alle Dienste mit Zustand", _sec_services, True),
    "areas": ("Bereiche", "je Bereich Maschinen, Dienste, Fehler", _sec_areas, True),
    "ipam": ("IP-Adressen", "Belegung je Netz aus der IP-Verwaltung", _sec_ipam, False),
    "hub": ("Homelab Hub", "Version, Sicherung des Hubs, Alter der Stände, Selbsttest", _sec_hub, False),
}
DEFAULT_SECTIONS = ["summary", "attention", "updates", "backup", "snapshots"]


# --- Zusammenstellen und senden ----------------------------------------------------------------

def schedule_text(report: dict) -> str:
    time_text = f"{report['hour']:02d}:{report['minute']:02d}"
    kind = report["schedule_kind"]
    if kind == "hours":
        return f"alle {report['every_hours']} Stunden"
    if kind == "weekly":
        days = ", ".join(WEEKDAYS[d] for d in sorted(report["weekdays"])) or "—"
        return f"{days} um {time_text}"
    if kind == "monthly":
        return f"am {report['day_of_month']}. jedes Monats um {time_text}"
    return f"täglich um {time_text}"


def build(report: dict, data: Optional[dict] = None, reliable: bool = True) -> dict:
    """Die Statusmeldung als Text: {"title", "sections": [{"key", "label", "lines", "issues"}], "issues", "text"}."""
    if data is None:
        if homeassistant.overview_provider is None:
            raise ReportError("Übersicht ist noch nicht bereit")
        data, reliable = homeassistant.overview_provider()
    chosen = set(report.get("areas") or [])
    groups = [g for g in data.get("groups") or [] if not chosen or g["id"] in chosen]
    ctx = {"groups": groups, "areas": chosen, "reliable": reliable}
    sections = []
    for key in report.get("sections") or []:
        if key not in SECTIONS:
            continue
        label, _, builder, _ = SECTIONS[key]
        try:
            lines, issues = builder(ctx)
        except Exception as exc:  # noqa: BLE001 - ein kaputter Abschnitt darf die Meldung nicht verhindern
            lines, issues = [f"nicht verfügbar ({type(exc).__name__})"], 0
        sections.append({"key": key, "label": label, "lines": lines, "issues": issues})
    issues = sum(s["issues"] for s in sections)
    stamp = datetime.now().strftime("%d.%m.%Y %H:%M")
    title = f"Homelab Hub: {report['name']}"
    head = [f"{report['name']} · {stamp}"]
    if chosen:
        head.append("Bereiche: " + ", ".join(g["label"] for g in groups))
    body = []
    for s in sections:
        body += ["", s["label"].upper()] + [f"  {line}" for line in s["lines"]]
    link = homeassistant.hub_link("/attention" if issues else "/")
    text = "\n".join(head + body + ([f"\nIm Hub: {link}"] if link else []))
    return {"title": title, "sections": sections, "issues": issues, "text": text, "link": link}


def _shorten(text: str, limit: int, note: str) -> str:
    if len(text) <= limit:
        return text
    return text[:limit - len(note) - 2].rsplit("\n", 1)[0] + "\n" + note


def deliver(report: dict, built: dict) -> tuple[list[str], list[str]]:
    """Über die Wege der Statusmeldung senden. Zurück: (gesendet über, Fehler)."""
    sent, errors = [], []
    for channel in report.get("channels") or []:
        try:
            if channel == "email":
                if not mail.configured():
                    raise ReportError("E-Mail ist nicht eingerichtet")
                mail.send(built["title"], built["text"] + "\n\n— Homelab Hub")
            elif channel == "pushover":
                if not pushover.configured():
                    raise ReportError("Pushover ist nicht eingerichtet")
                note = "… gekürzt — vollständig " + ("per E-Mail" if "email" in report["channels"] else "im Hub")
                client = pushover._client()
                try:
                    pushover.send(client, built["title"], _shorten(built["text"], pushover.MAX_MESSAGE, note),
                                  "/attention" if built["issues"] else "/")
                finally:
                    client.close()
            elif channel == "homeassistant":
                targets = homeassistant.notify_targets()
                if not homeassistant.configured() or not targets:
                    raise ReportError("Home Assistant ist nicht eingerichtet oder kein Benachrichtigungsdienst gewählt")
                client = homeassistant.build_client()
                try:
                    message = _shorten(built["text"], HA_LIMIT, "… gekürzt — vollständig im Hub")
                    for target in targets:
                        client.notify(target, built["title"], message, {"tag": f"homelab-hub-report-{report['id']}"},
                                      tag=f"homelab-hub-report-{report['id']}")
                finally:
                    client.close()
            else:
                continue
            sent.append(channel)
        except (ReportError, mail.MailError, pushover.PushoverError, homeassistant.HomeAssistantError, ValueError) as exc:
            errors.append(f"{CHANNELS.get(channel, channel)}: {exc}")
    return sent, errors


def run(report_id: int, actor: Optional[str] = None, force: bool = False) -> dict:
    """Statusmeldung erzeugen und senden. Mit „nur bei Handlungsbedarf“ geht sie ohne offene
    Punkte nicht raus (außer `force`, „Jetzt senden“). Zurück: {"sent", "errors", "skipped", "issues"}."""
    report = models.get_report(report_id)
    if not report:
        raise ReportError("Diese Statusmeldung gibt es nicht (mehr).")
    built = build(report)
    if report["only_issues"] and not built["issues"] and not force:
        models.update_report(report_id, last_run_at=models.now())
        return {"sent": [], "errors": [], "skipped": True, "issues": 0}
    sent, errors = deliver(report, built)
    models.update_report(report_id, last_run_at=models.now(), last_sent_at=models.now() if sent else report["last_sent_at"],
                         last_error="; ".join(errors) or None)
    audit.log("notify", "statusmeldung_gesendet" if sent else "statusmeldung_fehlgeschlagen", actor=actor,
              statusmeldung=report["name"], wege=sent or None, fehler=errors or None, offene_punkte=built["issues"])
    if not report["channels"]:
        errors.append("Kein Weg gewählt.")
    return {"sent": sent, "errors": errors, "skipped": False, "issues": built["issues"]}


def run_scheduled(report_id: int) -> None:
    try:
        run(report_id)
    except Exception as exc:  # noqa: BLE001 - der Zeitplan muss weiterlaufen
        audit.log("system", "statusmeldung_fehler", statusmeldung=report_id, fehler=str(exc))


def trigger_args(report: dict) -> tuple[str, dict]:
    """Art und Angaben des Zeitplans für APScheduler: ("cron", {...}) oder ("interval", {...})."""
    kind = report["schedule_kind"]
    if kind == "hours":
        return "interval", {"hours": max(1, int(report["every_hours"] or 1))}
    base = {"hour": int(report["hour"]), "minute": int(report["minute"])}
    if kind == "weekly":
        return "cron", {**base, "day_of_week": ",".join(str(d) for d in sorted(report["weekdays"])) or "0"}
    if kind == "monthly":
        return "cron", {**base, "day": int(report["day_of_month"] or 1)}
    return "cron", base


def clean(form: Any) -> tuple[Optional[dict], Optional[str]]:
    """Felder einer Statusmeldung aus dem Formular. Zurück: (Felder, Fehlermeldung)."""
    name = " ".join(str(form.get("name") or "").split())[:80]
    if not name:
        return None, "Bitte einen Namen eingeben."
    kind = str(form.get("schedule_kind") or "daily")
    if kind not in KINDS:
        return None, "Unbekannter Zeitplan."
    try:
        hour, minute = (int(p) for p in str(form.get("time") or "07:00").split(":")[:2])
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError
    except ValueError:
        return None, "Die Uhrzeit ist nicht lesbar (z.B. 07:30)."
    weekdays = sorted({int(d) for d in form.getlist("weekday") if str(d).isdigit() and 0 <= int(d) <= 6})
    if kind == "weekly" and not weekdays:
        return None, "Bitte mindestens einen Wochentag wählen."
    raw_hours, raw_day = str(form.get("every_hours") or "6"), str(form.get("day_of_month") or "1")
    if kind == "hours" and (not raw_hours.isdigit() or not 1 <= int(raw_hours) <= 168):
        return None, "„Alle N Stunden“ muss zwischen 1 und 168 liegen."
    if kind == "monthly" and (not raw_day.isdigit() or not 1 <= int(raw_day) <= 28):
        return None, "Der Tag im Monat muss zwischen 1 und 28 liegen."
    channels = [c for c in CHANNELS if c in form.getlist("channel")]
    if not channels:
        return None, "Bitte mindestens einen Weg wählen (E-Mail, Pushover, Home Assistant)."
    picked = set(form.getlist("section"))
    sections = [s for s in SECTIONS if s in picked]   # immer in derselben Reihenfolge
    if not sections:
        return None, "Bitte mindestens einen Inhalt wählen."
    areas = sorted({str(a) for a in form.getlist("area") if str(a).strip()})[:40]
    return {"name": name, "enabled": 1 if form.get("enabled") == "on" else 0, "schedule_kind": kind, "hour": hour,
            "minute": minute, "weekdays": weekdays, "every_hours": int(raw_hours) if raw_hours.isdigit() else 6,
            "day_of_month": int(raw_day) if raw_day.isdigit() else 1, "channels": channels, "sections": sections,
            "areas": areas, "only_issues": 1 if form.get("only_issues") == "on" else 0}, None


def channel_states() -> dict[str, dict]:
    """Zustand der drei Wege für das Dashboard."""
    ha_targets = homeassistant.notify_targets()
    return {
        "email": {"label": "E-Mail", "configured": mail.configured(), "enabled": mail.enabled(),
                  "detail": ", ".join(mail.recipients()) or "keine Empfänger", "kinds": mail.kinds(),
                  "last": mail.memory().get("last"), "href": "/notifications#email"},
        "pushover": {"label": "Pushover", "configured": pushover.configured(), "enabled": pushover.enabled(),
                     "detail": settings.get("pushover_device") or "alle Geräte", "kinds": pushover.kinds(),
                     "last": pushover.memory().get("last"), "href": "/pushover"},
        "homeassistant": {"label": "Home Assistant", "configured": homeassistant.configured() and bool(ha_targets),
                          "enabled": homeassistant.enabled() and bool(ha_targets),
                          "detail": ", ".join(ha_targets) or "kein Benachrichtigungsdienst gewählt",
                          "kinds": homeassistant.notify_kinds(), "last": homeassistant.memory().get("last"),
                          "href": "/homeassistant"},
    }


def parse_json(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default
