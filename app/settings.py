"""Einstellungen mit sinnvollen Vorgaben, sowie Ver- und Entschlüsselung
der in `targets.secret` abgelegten Zugangsdaten. Nichts davon ist eine
Umgebungsannahme — nur der `SECRET_KEY`, aus dem der Schlüssel für die
Verschlüsselung abgeleitet wird, kommt aus der Umgebung.
"""
from __future__ import annotations

import base64
import hashlib
import os
from functools import lru_cache
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app import models

DEFAULTS: dict[str, str] = {
    "managed_zone": "",
    "host_prefix": "",
    "default_scheme": "http",
    "default_port": "80",
    "sync_interval_minutes": "15",
    "schedule_enabled": "0",
    "dry_run": "1",
    "run_retention_days": "30",
    "audit_retention_days": "90",
    "abort_threshold": "0.5",
    # Pi-hole-Sync (Master → Replikas), siehe app/pihole_sync.py
    "pihole_master_target_id": "",
    "pihole_sync_items": "groups,adlists,domains,clients",
    "pihole_sync_excluded": "",
    "pihole_sync_enabled": "0",
    "pihole_sync_interval_minutes": "60",
    "pihole_sync_gravity": "1",
    "pihole_gravity_max_age_days": "8",
    "pihole_update_credential_id": "",
    "pihole_update_hosts": "{}",
    # Pi-hole-Updates (app/pihole_update.py): Stand prüfen, automatisch nach Zeitplan aktualisieren
    "pihole_version_check_hours": "6",
    "pihole_auto_update": "0",
    "pihole_auto_update_cron": "30 4 * * 0",
    "pihole_update_snapshot": "0",
    "pihole_update_gravity": "0",
    # Einrichtungs-Playbooks für Maschinen (Reiter „Docker & Proxmox“):
    # `builtin:<datei>` oder `<repo-id>:<pfad>`, siehe app/setup_actions.py
    "setup_docker_playbook": "builtin:docker_install.yml",
    "setup_hawser_playbook": "builtin:hawser_install.yml",
    "setup_sudo_playbook": "builtin:sudo_install.yml",
    "setup_sshkey_playbook": "builtin:ssh_key_deploy.yml",
    "setup_rootssh_playbook": "builtin:root_ssh_lxc.yml",
    "setup_credential_id": "",
    # MCP-Dienst (app/mcp.py): an/aus und welche Bereiche/Werkzeuge aktiv sind (JSON)
    "mcp_enabled": "0",
    "mcp_config": "{}",
    # Backup-Überwachung (app/backup.py)
    "backup_refresh_minutes": "30",
    "backup_grace_hours": "6",
    # Dashy-Sicherungen (app/dashy_backup.py): automatisch alle N Stunden (0 = aus), nur bei Änderung;
    # von den automatischen bleiben die letzten N, von Hand angelegte bleiben, bis man sie löscht
    "dashy_backup_hours": "24",
    "dashy_backup_keep": "30",
    # Sicherung des Hubs selbst (app/hub_backup.py): Kopie der Datenbank alle N Stunden (0 = aus),
    # Ordner leer = „backups“ neben der Datenbank
    "hub_backup_hours": "24",
    "hub_backup_keep": "14",
    "hub_backup_dir": "",
    # Snapshots (app/snapshots.py): Stand lesen alle N Minuten (0 = aus), Karenz für „zu alt“
    "snapshot_refresh_minutes": "30",
    "snapshot_grace_hours": "1",
    # Update-Stand (app/update_status.py): Abstand des Hintergrundabrufs in Minuten, 0 = aus
    "update_refresh_minutes": "15",
    # Neue Versionen über GitHub (app/github.py): Abstand je Repository in Stunden, 0 = aus;
    # das Token ist freiwillig (private Repositories, höheres Abfragelimit) und liegt verschlüsselt
    "github_refresh_hours": "6",
    "github_token": "",
    # Home Assistant (app/homeassistant.py): Sensoren übertragen, Benachrichtigungen senden
    "ha_enabled": "0",
    "ha_url": "",
    "ha_token": "",              # Langzeit-Zugriffstoken, verschlüsselt
    "ha_verify_tls": "1",
    "ha_prefix": "homelab_hub",  # Entitäten heißen sensor.<präfix>_…
    "ha_push_minutes": "5",
    "ha_push_machines": "1",
    "ha_push_services": "0",
    "ha_notify_services": "",    # durch Komma getrennt: persistent_notification, mobile_app_…
    "ha_notify_kinds": "offline,recovered,backup,sync,ansible,device,snapshot,backup_run",
    "ha_fire_events": "1",
    "ha_hub_url": "",            # Adresse des Hubs, für Links in Benachrichtigungen
    # Sensoren über MQTT statt REST (app/mqtt.py): als Gerät in Home Assistant, übersteht dessen Neustart
    "ha_transport": "rest",      # rest | mqtt
    "mqtt_host": "",
    "mqtt_port": "1883",
    "mqtt_username": "",
    "mqtt_password": "",         # verschlüsselt
    "mqtt_tls": "0",
    "mqtt_discovery": "homeassistant",
    "ha_memory": "{}",           # Gedächtnis: bekannte Probleme, zuletzt Übertragenes, letzter Stand
    # Geräte im Netz (app/devices.py): neu auftauchende Geräte markieren und melden;
    # `devices_primed`: Quellen, deren Bestand schon einmal still übernommen wurde
    "devices_watch": "1",
    "devices_primed": "",
    # E-Mail (app/mail.py): Benachrichtigungen und Statusmeldungen per SMTP
    "email_enabled": "0",
    "smtp_host": "",
    "smtp_port": "587",
    "smtp_security": "starttls",   # starttls | ssl | none
    "smtp_username": "",
    "smtp_password": "",         # verschlüsselt
    "email_from": "",
    "email_to": "",              # durch Komma getrennt
    "email_kinds": "offline,recovered,backup,sync,ansible,device,snapshot,backup_run",
    "email_memory": "{}",
    # Pushover (app/pushover.py): Benachrichtigungen direkt aufs Handy
    "pushover_enabled": "0",
    "pushover_token": "",        # Token der eigenen Pushover-Anwendung, verschlüsselt
    "pushover_user": "",         # Benutzer- oder Gruppenschlüssel, verschlüsselt
    "pushover_device": "",       # leer = alle Geräte
    "pushover_kinds": "offline,recovered,backup,sync,ansible,device,snapshot,backup_run",
    "pushover_urgent": "0",      # Ausfälle und fehlgeschlagene Läufe mit hoher Priorität
    "pushover_memory": "{}",
}

# Werte, deren Typ nicht einfach ein String ist.
_BOOL_KEYS = {"schedule_enabled", "dry_run", "pihole_sync_enabled", "pihole_sync_gravity", "ha_enabled",
              "ha_verify_tls", "ha_push_machines", "ha_push_services", "ha_fire_events", "mqtt_tls",
              "pushover_enabled", "pushover_urgent", "devices_watch", "email_enabled",
              "pihole_auto_update", "pihole_update_snapshot", "pihole_update_gravity"}
_INT_KEYS = {"sync_interval_minutes", "run_retention_days", "audit_retention_days",
             "pihole_sync_interval_minutes", "pihole_gravity_max_age_days", "backup_refresh_minutes",
             "backup_grace_hours", "ha_push_minutes", "update_refresh_minutes",
             "dashy_backup_hours", "dashy_backup_keep", "hub_backup_hours", "hub_backup_keep",
             "github_refresh_hours", "pihole_version_check_hours",
             "snapshot_refresh_minutes", "snapshot_grace_hours"}
_FLOAT_KEYS = {"abort_threshold"}


def get(key: str) -> str:
    if key not in DEFAULTS:
        raise KeyError(f"unbekannte Einstellung: {key}")
    value = models.get_setting_raw(key)
    return value if value is not None else DEFAULTS[key]


def get_bool(key: str) -> bool:
    return get(key) in ("1", "true", "True")


def get_int(key: str) -> int:
    return int(get(key))


def get_float(key: str) -> float:
    return float(get(key))


def set(key: str, value: str) -> None:
    if key not in DEFAULTS:
        raise KeyError(f"unbekannte Einstellung: {key}")
    models.set_setting_raw(key, str(value))


def all_effective() -> dict[str, str]:
    raw = models.all_settings_raw()
    return {k: raw.get(k, DEFAULTS[k]) for k in DEFAULTS}


# --- Verschlüsselung der Ziel-Zugangsdaten ---------------------------------

@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    secret_key = os.environ.get("SECRET_KEY")
    if not secret_key:
        raise RuntimeError("SECRET_KEY ist nicht gesetzt (Umgebungsvariable Pflicht)")
    digest = hashlib.sha256(secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plain: str) -> str:
    return _fernet().encrypt(plain.encode("utf-8")).decode("ascii")


UNREADABLE = ("gespeicherte Zugangsdaten lassen sich nicht entschlüsseln — SECRET_KEY geändert? "
              "Den bisherigen SECRET_KEY wieder setzen oder die Zugangsdaten neu eintragen.")


def decrypt_secret(cipher: str) -> str:
    try:
        return _fernet().decrypt(cipher.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Zugangsdaten lassen sich nicht entschlüsseln (SECRET_KEY geändert?)") from exc


# Tabellen mit verschlüsselten Geheimnissen — zum Prüfen, ob SECRET_KEY noch passt
_SECRET_COLUMNS = [("sources", "secret"), ("targets", "secret"), ("dockhand_connections", "secret"),
                   ("uptimekuma_connections", "secret"), ("termix_connections", "secret"), ("dashboards", "secret"),
                   ("dashy_connections", "secret"), ("ansible_credentials", "secret"), ("backup_shares", "secret")]
_key_check: dict[tuple, bool] = {}


def secret_key_mismatch() -> bool:
    """Wahr, wenn gespeicherte Zugangsdaten mit dem jetzigen SECRET_KEY nicht lesbar sind
    (z.B. neue .env beim Umzug). Geprüft wird das erste gespeicherte Geheimnis; das
    Ergebnis gilt bis zum Neustart (der Schlüssel ändert sich nur mit ihm)."""
    key = (models.db_path(), hashlib.sha256((os.environ.get("SECRET_KEY") or "").encode()).hexdigest())
    if key not in _key_check:
        sample = None
        try:
            with models.connect() as conn:
                for table, column in _SECRET_COLUMNS:
                    row = conn.execute(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != '' "
                                       "LIMIT 1").fetchone()
                    if row:
                        sample = row[0]
                        break
        except Exception:  # noqa: BLE001 - die Prüfung darf keine Seite verhindern
            sample = None
        try:
            mismatch = bool(sample) and not _decrypts(sample)
        except RuntimeError:   # SECRET_KEY gar nicht gesetzt
            mismatch = True
        _key_check[key] = mismatch
    return _key_check[key]


def _decrypts(cipher: str) -> bool:
    try:
        decrypt_secret(cipher)
        return True
    except ValueError:
        return False


def decrypt_for(cipher: Optional[str], error: type[Exception], label: str = "") -> str:
    """Wie `decrypt_secret`, aber ein nicht lesbares Geheimnis wird zum Fehler der
    Integration (`error`, z.B. DockhandError) — den fangen und zeigen deren Seiten
    ohnehin an, statt mit einem Fehler 500 abzubrechen. Leer bleibt leer."""
    if not cipher:
        return ""
    try:
        return decrypt_secret(cipher)
    except ValueError as exc:
        raise error(f"{label}: {UNREADABLE}" if label else UNREADABLE[0].upper() + UNREADABLE[1:]) from exc
