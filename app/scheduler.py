"""Zeitplan für den automatischen Abgleichlauf. Intervall und
Ein/Aus-Schalter kommen aus den Einstellungen und wirken sofort über
`reschedule()`, ohne Neustart der Anwendung.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app import ansible, audit, backup, backup_runs, dashy_backup, dockhand_backup, file_backup, discover, github, homeassistant, hub_backup, mail, models, pihole_sync, pihole_update, pushover, reconcile, reports, settings, snapshots, update_status

_JOB_ID = "reconcile"
_PIHOLE_JOB_ID = "pihole-sync"
_PIHOLE_VERSION_JOB_ID = "pihole-versions"
_PIHOLE_UPDATE_JOB_ID = "pihole-update"
_CLEANUP_JOB_ID = "cleanup"
_BACKUP_JOB_ID = "backup-monitor"
_HA_JOB_ID = "homeassistant"
_UPDATES_JOB_ID = "update-status"
_DISCOVER_JOB_ID = "discover"
_GITHUB_JOB_ID = "github"
_PUSHOVER_JOB_ID = "pushover"
_SNAPSHOT_JOB_ID = "snapshot-refresh"
_EMAIL_JOB_ID = "email"
_REPORT_PREFIX = "report-"
_SNAPSHOT_RUN_JOB_ID = "snapshot-schedules"
_DASHY_BACKUP_JOB_ID = "dashy-backup"
_HUB_BACKUP_JOB_ID = "hub-backup"
_ANSIBLE_PREFIX = "ansible-"
_FILE_BACKUP_PREFIX = "file-backup-"
_DOCKHAND_BACKUP_PREFIX = "dockhand-backup-"
PUSHOVER_MINUTES = 3
_scheduler = BackgroundScheduler()


def _job() -> None:
    reconcile.run(trigger="schedule")


def _cleanup_job() -> None:
    now = datetime.now(timezone.utc)
    run_cutoff = (now - timedelta(days=settings.get_int("run_retention_days"))).isoformat()
    audit_cutoff = (now - timedelta(days=settings.get_int("audit_retention_days"))).isoformat()
    removed_runs = models.delete_runs_older_than(run_cutoff)
    removed_audit = models.delete_audit_older_than(audit_cutoff)
    models.delete_pihole_jobs_older_than(run_cutoff)
    backup_runs.cleanup()
    if removed_runs or removed_audit:
        audit.log("system", "aufraeumen", laeufe_entfernt=removed_runs, protokoll_entfernt=removed_audit)


def start() -> None:
    if not _scheduler.running:
        _scheduler.start()
    if not _scheduler.get_job(_CLEANUP_JOB_ID):
        _scheduler.add_job(_cleanup_job, IntervalTrigger(hours=24), id=_CLEANUP_JOB_ID, replace_existing=True)
    reschedule()
    reschedule_pihole()
    reschedule_pihole_updates()
    reschedule_backup()
    reschedule_snapshots()
    reschedule_homeassistant()
    reschedule_pushover()
    reschedule_email()
    sync_report_jobs()
    reschedule_updates()
    reschedule_github()
    reschedule_dashy_backup()
    reschedule_hub_backup()
    sync_ansible_jobs()
    sync_backup_jobs()


def reschedule_backup() -> None:
    """Backup-Stand der Proxmox-Quellen regelmäßig abrufen (0 = aus).
    Der erste Abruf kommt kurz nach dem Start."""
    if _scheduler.get_job(_BACKUP_JOB_ID):
        _scheduler.remove_job(_BACKUP_JOB_ID)
    minutes = settings.get_int("backup_refresh_minutes")
    if minutes > 0:
        _scheduler.add_job(backup.run_scheduled, IntervalTrigger(minutes=max(5, minutes)), id=_BACKUP_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2))


def reschedule_snapshots() -> None:
    """Snapshots: Stand lesen im eingestellten Takt (0 = aus); die Zeitpläne alle fünf Minuten prüfen."""
    for job_id in (_SNAPSHOT_JOB_ID, _SNAPSHOT_RUN_JOB_ID):
        if _scheduler.get_job(job_id):
            _scheduler.remove_job(job_id)
    minutes = settings.get_int("snapshot_refresh_minutes")
    if minutes > 0:
        _scheduler.add_job(snapshots.run_refresh_scheduled, IntervalTrigger(minutes=max(5, minutes)), id=_SNAPSHOT_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3))
    _scheduler.add_job(snapshots.run_due_scheduled, IntervalTrigger(minutes=5), id=_SNAPSHOT_RUN_JOB_ID,
                       replace_existing=True, max_instances=1, coalesce=True,
                       next_run_time=datetime.now(timezone.utc) + timedelta(minutes=1))


def run_snapshot_schedule_now(schedule_id: int, actor: Optional[str] = None) -> None:
    """Einen Zeitplan sofort im Hintergrund ausführen (Knopf „Jetzt ausführen“)."""
    schedule = models.get_snapshot_schedule(schedule_id)
    if schedule:
        _scheduler.add_job(snapshots.run_schedule, args=[schedule, actor], id=f"snapshot-now-{schedule_id}",
                           replace_existing=True)


def reschedule_homeassistant() -> None:
    """Sensoren regelmäßig an Home Assistant übertragen und Änderungen melden (nur wenn eingeschaltet)."""
    if _scheduler.get_job(_HA_JOB_ID):
        _scheduler.remove_job(_HA_JOB_ID)
    if homeassistant.enabled():
        minutes = max(1, settings.get_int("ha_push_minutes"))
        _scheduler.add_job(homeassistant.run_scheduled, IntervalTrigger(minutes=minutes), id=_HA_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(seconds=45))


def reschedule_updates() -> None:
    """Update-Stand (Update Dashboard, Dockhand) regelmäßig abrufen (0 = aus).
    Der erste Abruf kommt gleich nach dem Start, damit die Übersicht nicht leer bleibt."""
    for job_id in (_UPDATES_JOB_ID, _DISCOVER_JOB_ID):
        if _scheduler.get_job(job_id):
            _scheduler.remove_job(job_id)
    minutes = settings.get_int("update_refresh_minutes")
    if minutes > 0:
        _scheduler.add_job(update_status.run_scheduled, IntervalTrigger(minutes=max(5, minutes)), id=_UPDATES_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(seconds=5))
        # im selben Takt: was Proxmox und UniFi kennen, der Hub aber nicht (Kästchen in der 3D-Übersicht)
        _scheduler.add_job(discover.run_scheduled, IntervalTrigger(minutes=max(5, minutes)), id=_DISCOVER_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(seconds=20))


def reschedule_github() -> None:
    """Neue Versionen über GitHub (0 Stunden = aus). Der Lauf kommt stündlich, fragt aber
    nur die Repositories ab, deren Stand älter ist als das eingestellte Intervall."""
    if _scheduler.get_job(_GITHUB_JOB_ID):
        _scheduler.remove_job(_GITHUB_JOB_ID)
    if github.enabled():
        _scheduler.add_job(github.run_scheduled, IntervalTrigger(hours=1), id=_GITHUB_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(seconds=90))


def refresh_github_soon() -> None:
    """Gleich nach dem Anlegen eines Dienstes mit Repository: nicht bis zum nächsten Lauf warten."""
    if _scheduler.running and github.enabled():
        _scheduler.add_job(github.run_scheduled, id=_GITHUB_JOB_ID + "-soon", replace_existing=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(seconds=2))


def reschedule_pushover() -> None:
    """Pushover: alle paar Minuten nachsehen, ob es etwas zu melden gibt (nur wenn eingeschaltet)."""
    if _scheduler.get_job(_PUSHOVER_JOB_ID):
        _scheduler.remove_job(_PUSHOVER_JOB_ID)
    if pushover.enabled():
        _scheduler.add_job(pushover.run_scheduled, IntervalTrigger(minutes=PUSHOVER_MINUTES), id=_PUSHOVER_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(seconds=60))


def reschedule_email() -> None:
    """E-Mail: alle paar Minuten nachsehen, ob es etwas zu melden gibt (nur wenn eingeschaltet)."""
    if _scheduler.get_job(_EMAIL_JOB_ID):
        _scheduler.remove_job(_EMAIL_JOB_ID)
    if mail.enabled():
        _scheduler.add_job(mail.run_scheduled, IntervalTrigger(minutes=PUSHOVER_MINUTES), id=_EMAIL_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(seconds=75))


def sync_report_jobs() -> None:
    """Statusmeldungen aus der Datenbank in den Zeitplan übernehmen (Uhrzeiten in Ortszeit des Servers)."""
    for job in _scheduler.get_jobs():
        if job.id.startswith(_REPORT_PREFIX):
            job.remove()
    for report in models.list_reports():
        if not report["enabled"]:
            continue
        kind, args = reports.trigger_args(report)
        trigger = IntervalTrigger(**args) if kind == "interval" else CronTrigger(**args)
        _scheduler.add_job(reports.run_scheduled, trigger, args=[report["id"]], id=f"{_REPORT_PREFIX}{report['id']}",
                           replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=1800)


def report_next_run(report_id: int) -> Optional[datetime]:
    job = _scheduler.get_job(f"{_REPORT_PREFIX}{report_id}")
    return getattr(job, "next_run_time", None) if job else None


def push_homeassistant_soon(delay_seconds: int = 10) -> None:
    """Home Assistant und Pushover gleich nach einer Änderung bedienen, statt bis zum nächsten Takt
    zu warten (Update-Abruf, Backup-Abruf, beendeter Abgleich oder Ansible-Lauf). Mehrere Auslöser
    kurz hintereinander ergeben einen einzigen Lauf."""
    if not _scheduler.running:
        return
    soon = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
    if homeassistant.enabled():
        _scheduler.add_job(homeassistant.run_scheduled, id=_HA_JOB_ID + "-soon", replace_existing=True, next_run_time=soon)
    if pushover.enabled():
        _scheduler.add_job(pushover.run_scheduled, id=_PUSHOVER_JOB_ID + "-soon", replace_existing=True, next_run_time=soon)
    if mail.enabled():
        _scheduler.add_job(mail.run_scheduled, id=_EMAIL_JOB_ID + "-soon", replace_existing=True, next_run_time=soon)


def reschedule_hub_backup() -> None:
    """Datenbank des Hubs regelmäßig in den Sicherungsordner kopieren (0 = aus)."""
    if _scheduler.get_job(_HUB_BACKUP_JOB_ID):
        _scheduler.remove_job(_HUB_BACKUP_JOB_ID)
    hours = settings.get_int("hub_backup_hours")
    if hours > 0:
        _scheduler.add_job(hub_backup.run_scheduled, IntervalTrigger(hours=hours), id=_HUB_BACKUP_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(minutes=10))


def reschedule_dashy_backup() -> None:
    """Dashy-Konfiguration regelmäßig sichern (0 = aus) — gespeichert wird nur bei Änderung."""
    if _scheduler.get_job(_DASHY_BACKUP_JOB_ID):
        _scheduler.remove_job(_DASHY_BACKUP_JOB_ID)
    hours = settings.get_int("dashy_backup_hours")
    if hours > 0:
        _scheduler.add_job(dashy_backup.run_scheduled, IntervalTrigger(hours=hours), id=_DASHY_BACKUP_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3))


def refresh_updates_now() -> None:
    """Einmaliger Abruf im Hintergrund (wenn eine Seite merkt, dass noch nichts geladen ist)."""
    if _scheduler.running and not _scheduler.get_job(_UPDATES_JOB_ID + "-now"):
        _scheduler.add_job(update_status.run_scheduled, id=_UPDATES_JOB_ID + "-now", replace_existing=True)


def refresh_discovery_now() -> None:
    """Einmalige Bestandssuche im Hintergrund (die Übersicht merkt, dass noch nichts gelesen ist)."""
    if _scheduler.running and not _scheduler.get_job(_DISCOVER_JOB_ID + "-now"):
        _scheduler.add_job(discover.run_scheduled, id=_DISCOVER_JOB_ID + "-now", replace_existing=True)


def refresh_backup_now() -> None:
    _scheduler.add_job(backup.refresh)


def sync_ansible_jobs() -> None:
    """Ansible-Zeitpläne aus der Datenbank in den Scheduler übernehmen."""
    for job in _scheduler.get_jobs():
        if job.id.startswith(_ANSIBLE_PREFIX):
            job.remove()
    for schedule in models.list_ansible_schedules():
        if not schedule["enabled"]:
            continue
        try:
            trigger = CronTrigger.from_crontab(schedule["cron"])
        except ValueError:
            continue
        _scheduler.add_job(ansible.run_scheduled, trigger, args=[schedule["id"]],
                           id=f"{_ANSIBLE_PREFIX}{schedule['id']}", replace_existing=True,
                           max_instances=1, coalesce=True, misfire_grace_time=300)


def run_ansible_schedule_now(schedule_id: int) -> None:
    _scheduler.add_job(ansible.run_scheduled, args=[schedule_id, True])


def sync_backup_jobs() -> None:
    """Zeitpläne der Datei-Backups und der Dockhand-Sicherungen (Cron) in den Scheduler übernehmen."""
    for job in _scheduler.get_jobs():
        if job.id.startswith((_FILE_BACKUP_PREFIX, _DOCKHAND_BACKUP_PREFIX)):
            job.remove()
    plans = [(_FILE_BACKUP_PREFIX, file_backup.run_scheduled, j["id"], j["cron"], j["enabled"])
             for j in models.list_file_backup_jobs()]
    plans += [(_DOCKHAND_BACKUP_PREFIX, dockhand_backup.run_scheduled, s["id"], s["cron"], s["enabled"])
              for s in models.list_dockhand_backup_schedules()]
    for prefix, func, item_id, cron, enabled in plans:
        if not enabled or not (cron or "").strip():
            continue
        try:
            trigger = CronTrigger.from_crontab(cron.strip())
        except ValueError:
            continue
        _scheduler.add_job(func, trigger, args=[item_id], id=f"{prefix}{item_id}", replace_existing=True,
                           max_instances=1, coalesce=True, misfire_grace_time=900)


def file_backup_next_run(job_id: int) -> Optional[datetime]:
    job = _scheduler.get_job(f"{_FILE_BACKUP_PREFIX}{job_id}")
    return getattr(job, "next_run_time", None) if job else None


def dockhand_backup_next_run(schedule_id: int) -> Optional[datetime]:
    job = _scheduler.get_job(f"{_DOCKHAND_BACKUP_PREFIX}{schedule_id}")
    return getattr(job, "next_run_time", None) if job else None


def reschedule() -> None:
    if _scheduler.get_job(_JOB_ID):
        _scheduler.remove_job(_JOB_ID)
    if settings.get_bool("schedule_enabled"):
        minutes = max(1, settings.get_int("sync_interval_minutes"))
        _scheduler.add_job(_job, IntervalTrigger(minutes=minutes), id=_JOB_ID, replace_existing=True)
        audit.log("system", "zeitplan_aktiviert", intervall_minuten=minutes)
    else:
        audit.log("system", "zeitplan_deaktiviert")


def reschedule_pihole() -> None:
    """Zeitplan des Pi-hole-Syncs (Master → Replikas) aus den Einstellungen."""
    if _scheduler.get_job(_PIHOLE_JOB_ID):
        _scheduler.remove_job(_PIHOLE_JOB_ID)
    if settings.get_bool("pihole_sync_enabled"):
        minutes = max(5, settings.get_int("pihole_sync_interval_minutes"))
        _scheduler.add_job(pihole_sync.run_scheduled, IntervalTrigger(minutes=minutes), id=_PIHOLE_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True)


def reschedule_pihole_updates() -> None:
    """Pi-hole-Versionen regelmäßig prüfen (0 = aus) und — wenn eingeschaltet — nach Zeitplan
    aktualisieren (nur, wenn ein Pi-hole ein Update hat)."""
    for job_id in (_PIHOLE_VERSION_JOB_ID, _PIHOLE_UPDATE_JOB_ID):
        if _scheduler.get_job(job_id):
            _scheduler.remove_job(job_id)
    hours = settings.get_int("pihole_version_check_hours")
    if hours > 0:
        _scheduler.add_job(pihole_update.run_scheduled_check, IntervalTrigger(hours=hours), id=_PIHOLE_VERSION_JOB_ID,
                           replace_existing=True, max_instances=1, coalesce=True,
                           next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3))
    if settings.get_bool("pihole_auto_update"):
        try:
            trigger = CronTrigger.from_crontab(settings.get("pihole_auto_update_cron").strip())
        except ValueError:
            return
        _scheduler.add_job(pihole_update.run_scheduled, trigger, id=_PIHOLE_UPDATE_JOB_ID, replace_existing=True,
                           max_instances=1, coalesce=True, misfire_grace_time=1800)


def pihole_update_next_run() -> Optional[datetime]:
    job = _scheduler.get_job(_PIHOLE_UPDATE_JOB_ID)
    return getattr(job, "next_run_time", None) if job else None


def shutdown() -> None:
    if _scheduler.running:
        _scheduler.shutdown(wait=False)
