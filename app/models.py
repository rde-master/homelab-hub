"""SQLite-Zugriff. Keine ORM, kein Query-Builder — reines sqlite3 mit
Row-Factory. Jede Funktion öffnet ihre eigene Verbindung; SQLite im
WAL-Modus verträgt das gut und macht die Module unabhängig vom
Ausführungskontext (App-Prozess oder Test).
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('service', 'host')),
    name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    explicit_dns INTEGER NOT NULL DEFAULT 0,
    target_address TEXT NOT NULL,
    target_port INTEGER,
    scheme TEXT,
    options TEXT,
    note TEXT,
    external INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS targets (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('npm', 'pihole')),
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    username TEXT,
    secret TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('proxmox', 'unifi')),
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    username TEXT,
    secret TEXT NOT NULL,
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dashboards (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('linux_update_dashboard')),
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    username TEXT NOT NULL,
    secret TEXT NOT NULL,
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    api_token TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dockhand_connections (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    secret TEXT NOT NULL,
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS termix_connections (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    secret TEXT NOT NULL,
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dashy_connections (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    secret TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Sicherungen der Dashy-Konfiguration (app/dashy_backup.py). Überleben das Löschen
-- der Verbindung (connection_id wird dann NULL), `files` ist verschlüsseltes JSON.
CREATE TABLE IF NOT EXISTS dashy_backups (
    id INTEGER PRIMARY KEY,
    connection_id INTEGER REFERENCES dashy_connections(id) ON DELETE SET NULL,
    connection_label TEXT NOT NULL,
    created_at TEXT NOT NULL,
    trigger TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    digest TEXT NOT NULL,
    stats TEXT NOT NULL,
    files TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS uptimekuma_connections (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    username TEXT NOT NULL,
    secret TEXT NOT NULL,
    api_key TEXT,
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ansible_repos (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    project TEXT NOT NULL,
    branch TEXT NOT NULL DEFAULT 'main',
    secret TEXT,
    verify_tls INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ansible_credentials (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'password',
    username TEXT NOT NULL,
    secret TEXT NOT NULL,
    become_secret TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ansible_schedules (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    repo_id INTEGER NOT NULL REFERENCES ansible_repos(id) ON DELETE CASCADE,
    playbook TEXT NOT NULL,
    credential_id INTEGER NOT NULL REFERENCES ansible_credentials(id) ON DELETE CASCADE,
    entry_ids TEXT NOT NULL,
    cron TEXT NOT NULL,
    check_mode INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Läufe von ansible-playbook; `output` wächst während des Laufs.
CREATE TABLE IF NOT EXISTS ansible_runs (
    id INTEGER PRIMARY KEY,
    repo_id INTEGER REFERENCES ansible_repos(id) ON DELETE SET NULL,
    repo_label TEXT NOT NULL,
    playbook TEXT NOT NULL,
    commit_id TEXT,
    credential_id INTEGER REFERENCES ansible_credentials(id) ON DELETE SET NULL,
    credential_label TEXT NOT NULL,
    hosts TEXT NOT NULL,
    check_mode INTEGER NOT NULL DEFAULT 0,
    trigger TEXT NOT NULL,
    schedule_id INTEGER REFERENCES ansible_schedules(id) ON DELETE SET NULL,
    actor TEXT,
    status TEXT NOT NULL,
    exit_code INTEGER,
    output TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT
);

-- Pi-hole-Sync (Master → Replikas) und Gravity-Aktualisierungen; `output`
-- ist das Protokoll, `summary` die Zählung je Replika (JSON).
CREATE TABLE IF NOT EXISTS pihole_jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('sync', 'gravity', 'update')),
    target_id INTEGER REFERENCES targets(id) ON DELETE SET NULL,
    trigger TEXT NOT NULL,
    actor TEXT,
    dry_run INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    summary TEXT,
    output TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT
);

-- Zuletzt gelesener Versionsstand je Pi-hole (app/pihole_update.py) — für
-- Handlungsbedarf und Benachrichtigungen, die nicht jedes Pi-hole live fragen.
CREATE TABLE IF NOT EXISTS pihole_versions (
    target_id INTEGER PRIMARY KEY REFERENCES targets(id) ON DELETE CASCADE,
    data TEXT,
    error TEXT,
    checked_at TEXT NOT NULL
);

-- Per SSH gelesene Hardware-Fakten je Maschine (Reiter „Hardware & Netz“);
-- `status`: running / success / failed.
CREATE TABLE IF NOT EXISTS host_facts (
    entry_id INTEGER PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
    credential_id INTEGER REFERENCES ansible_credentials(id) ON DELETE SET NULL,
    status TEXT NOT NULL,
    facts TEXT,
    error TEXT,
    collected_at TEXT NOT NULL
);

-- Zwischengespeicherter Stand des Reiters „Hardware & Netz“ (Proxmox,
-- Dockhand, UniFi-Weg) — wird nur auf Klick neu ausgelesen.
CREATE TABLE IF NOT EXISTS hardware_cache (
    entry_id INTEGER PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    data TEXT,
    error TEXT,
    collected_at TEXT NOT NULL
);

-- Backup-Überwachung: Stand je Proxmox-Quelle (Jobs, Speicher, Sicherungen
-- je Gast, Tasks) als JSON, siehe app/backup.py.
CREATE TABLE IF NOT EXISTS backup_snapshots (
    source_id INTEGER PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    data TEXT,
    error TEXT,
    collected_at TEXT NOT NULL
);

-- IP-Adressverwaltung: Kategorien (Netz, optional ein Bereich daraus) und
-- manuelle Reservierungen (einzelne Adresse oder Bereich, z.B. DHCP-Pool).
-- kind: fixed = feste Reservierung, planned = für etwas Neues vorgemerkt
-- (planned_type host|service|device, optional fällig bis `due`).
CREATE TABLE IF NOT EXISTS ip_categories (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    network TEXT NOT NULL,
    range_start TEXT,
    range_end TEXT,
    gateway TEXT,
    vlan INTEGER,
    color TEXT NOT NULL DEFAULT 'primary',
    note TEXT,
    virtual INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ip_reservations (
    id INTEGER PRIMARY KEY,
    address TEXT NOT NULL,
    address_end TEXT,
    label TEXT NOT NULL,
    mac TEXT,
    note TEXT,
    kind TEXT NOT NULL DEFAULT 'fixed',
    planned_type TEXT,
    due TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Container-Assistent (app/provision.py): Ressourcen-Profile für neue LXC-Container
-- und je Anlage ein Auftrag mit Schritten (JSON) und Protokoll.
CREATE TABLE IF NOT EXISTS lxc_profiles (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    cores INTEGER NOT NULL,
    memory INTEGER NOT NULL,
    swap INTEGER NOT NULL DEFAULT 512,
    disk INTEGER NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provision_jobs (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    status TEXT NOT NULL,
    source_id INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    node TEXT,
    vmid INTEGER,
    entry_id INTEGER REFERENCES entries(id) ON DELETE SET NULL,
    params TEXT,
    steps TEXT,
    output TEXT NOT NULL DEFAULT '',
    actor TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

-- MCP-Dienst (app/mcp.py): Zugangstokens für MCP-Clients (nur der Hash wird
-- gespeichert) mit eigenen Rechten je Bereich (JSON {bereich: none|read|write}),
-- und die letzten Aufrufe der Werkzeuge.
CREATE TABLE IF NOT EXISTS mcp_tokens (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    hint TEXT NOT NULL,
    scopes TEXT NOT NULL DEFAULT '{}',
    expires_at TEXT,
    revoked_at TEXT,
    last_used_at TEXT,
    last_ip TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_calls (
    id INTEGER PRIMARY KEY,
    token_id INTEGER REFERENCES mcp_tokens(id) ON DELETE SET NULL,
    token_label TEXT,
    tool TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT,
    duration_ms INTEGER,
    ip TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entry_exclusions (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    reason TEXT,
    PRIMARY KEY (entry_id, target_id)
);

CREATE TABLE IF NOT EXISTS mappings (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    remote_id TEXT NOT NULL,
    last_synced_at TEXT,
    PRIMARY KEY (entry_id, target_id)
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    session_version INTEGER NOT NULL DEFAULT 1,
    seen_version TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    dry_run INTEGER NOT NULL DEFAULT 1,
    summary TEXT
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    target_id INTEGER,
    entry_id INTEGER,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    category TEXT NOT NULL,
    event TEXT NOT NULL,
    actor TEXT,
    detail TEXT
);

-- iOS-Widgets (app/widgets.py): je Widget ein eigenes Token, hier nur dessen Hash.
-- `areas`: JSON-Liste der Bereiche (leer = alle), `layout`: JSON aus dem Editor oder NULL (= Vorlage).
CREATE TABLE IF NOT EXISTS widgets (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    template TEXT NOT NULL,
    size TEXT NOT NULL,
    areas TEXT NOT NULL DEFAULT '[]',
    layout TEXT,
    origin TEXT,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_used_at TEXT
);

-- GitHub-Repositories, die an Diensten hinterlegt sind (app/github.py): der zuletzt
-- gelesene Stand je Repository. `repo`: „besitzer/name“ klein geschrieben;
-- `status`: ok / empty (weder Release noch Tag) / missing (nicht gefunden) / error;
-- `kind`: release oder tag; `etag` für bedingte Abfragen; `body`: Versionshinweise (Markdown).
CREATE TABLE IF NOT EXISTS github_repos (
    repo TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    tag TEXT,
    title TEXT,
    url TEXT,
    published_at TEXT,
    kind TEXT,
    etag TEXT,
    error TEXT,
    body TEXT,
    checked_at TEXT NOT NULL
);

-- Geräte im Netz (app/devices.py): jede MAC-Adresse, die UniFi je gemeldet hat.
-- `status`: new (seit dem letzten Abhaken neu aufgetaucht) / known; `kind`: client, wifi,
-- switch, ap, router …
CREATE TABLE IF NOT EXISTS net_devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT NOT NULL UNIQUE,
    source_id INTEGER,
    name TEXT,
    ip TEXT,
    kind TEXT,
    status TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);

-- Abhängigkeiten (app/dependencies.py): `entry_id` braucht `needs_id` — fällt `needs_id`
-- aus, ist `entry_id` mit betroffen.
CREATE TABLE IF NOT EXISTS entry_dependencies (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    needs_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    PRIMARY KEY (entry_id, needs_id)
);

-- Snapshots der Proxmox-Gäste (app/snapshots.py): gelesener Stand je Quelle …
CREATE TABLE IF NOT EXISTS snapshot_cache (
    source_id INTEGER PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    data TEXT,
    error TEXT,
    collected_at TEXT NOT NULL
);

-- … und Zeitpläne, nach denen der Hub selbst Snapshots anlegt. `source_id` NULL = alle
-- Quellen; `vmids`/`exclude`: JSON-Listen; `keep`: so viele eigene Snapshots je Gast
-- bleiben (0 = alle); `last_result`: JSON {"ok": [...], "failed": {vmid: Fehler}}.
CREATE TABLE IF NOT EXISTS snapshot_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    source_id INTEGER REFERENCES sources(id) ON DELETE CASCADE,
    selection TEXT NOT NULL DEFAULT 'all',
    vmids TEXT NOT NULL DEFAULT '[]',
    exclude TEXT NOT NULL DEFAULT '[]',
    running_only INTEGER NOT NULL DEFAULT 1,
    interval_hours INTEGER NOT NULL,
    keep INTEGER NOT NULL DEFAULT 7,
    last_run_at TEXT,
    last_result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Statusmeldungen (app/reports.py): regelmäßige Berichte. `schedule_kind`: daily, weekly,
-- monthly, hours; `weekdays` (0 = Montag), `channels`, `sections`, `areas`: JSON-Listen.
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    schedule_kind TEXT NOT NULL DEFAULT 'daily',
    hour INTEGER NOT NULL DEFAULT 7,
    minute INTEGER NOT NULL DEFAULT 0,
    weekdays TEXT NOT NULL DEFAULT '[]',
    every_hours INTEGER NOT NULL DEFAULT 6,
    day_of_month INTEGER NOT NULL DEFAULT 1,
    channels TEXT NOT NULL DEFAULT '[]',
    sections TEXT NOT NULL DEFAULT '[]',
    areas TEXT NOT NULL DEFAULT '[]',
    only_issues INTEGER NOT NULL DEFAULT 0,
    last_run_at TEXT,
    last_sent_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Datei-Backup (app/file_backup.py): Netzwerk-Shares als Ziel. `kind` smb: rclone schreibt
-- direkt auf die Freigabe (host/share/username/secret/domain/port); nfs: das Share ist im
-- Container unter `local_path` eingehängt (Docker-Volume), host/share nur zur Anzeige.
-- `base_dir`: Unterordner im Share, unter dem alle Jobs ihren Ordner bekommen.
CREATE TABLE IF NOT EXISTS backup_shares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('smb', 'nfs')),
    host TEXT NOT NULL DEFAULT '',
    share TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    secret TEXT,
    domain TEXT NOT NULL DEFAULT '',
    port INTEGER,
    local_path TEXT NOT NULL DEFAULT '',
    base_dir TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- … und die Jobs: welche Pfade einer Maschine (per SFTP mit Ansible-Zugangsdaten) wohin
-- gespiegelt werden. `paths`/`excludes`: JSON-Listen; `keep_days`: so lange bleiben die
-- Versionsordner mit geänderten/gelöschten Dateien (0 = immer).
CREATE TABLE IF NOT EXISTS file_backup_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    credential_id INTEGER REFERENCES ansible_credentials(id) ON DELETE SET NULL,
    share_id INTEGER REFERENCES backup_shares(id) ON DELETE SET NULL,
    ssh_port INTEGER NOT NULL DEFAULT 22,
    paths TEXT NOT NULL DEFAULT '[]',
    excludes TEXT NOT NULL DEFAULT '[]',
    target_dir TEXT NOT NULL DEFAULT '',
    cron TEXT NOT NULL,
    keep_days INTEGER NOT NULL DEFAULT 30,
    use_sudo INTEGER NOT NULL DEFAULT 0,
    skip_links INTEGER NOT NULL DEFAULT 0,
    bwlimit TEXT NOT NULL DEFAULT '',
    last_run_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Dockhand-Backups (app/dockhand_backup.py): die Konfiguration liegt in Dockhand, der
-- Zeitplan im Hub (Dockhand bekommt keinen Cron), damit jeder Lauf mit Log in die Historie kommt.
CREATE TABLE IF NOT EXISTS dockhand_backup_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id INTEGER NOT NULL REFERENCES dockhand_connections(id) ON DELETE CASCADE,
    config_id INTEGER NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    cron TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (connection_id, config_id)
);

-- Historie aller Sicherungsläufe (app/backup_runs.py): Datei-Backups und alles, was der Hub in
-- Dockhand auslöst (Sicherung, Wiederherstellung, Prüfung, Wartung, Snapshots löschen).
-- Das vollständige Log liegt als Datei neben der Datenbank (backup-logs/<id>.log),
-- `summary` ist die Zählung (JSON).
CREATE TABLE IF NOT EXISTS backup_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    job_id INTEGER,
    connection_id INTEGER,
    ref TEXT,
    label TEXT NOT NULL,
    target TEXT,
    trigger TEXT NOT NULL,
    actor TEXT,
    dry_run INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    summary TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS backup_runs_job ON backup_runs (kind, job_id, id);

CREATE TABLE IF NOT EXISTS login_attempts (
    ip TEXT PRIMARY KEY,
    failures INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT
);
"""


def db_path() -> str:
    return os.environ.get("DOMAINHUB_DB_PATH", "/data/domainhub.db")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextlib.contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = db_path()
    if path != ":memory:":
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def check_db_dir() -> None:
    """Klare Meldung statt „unable to open database file“, wenn der
    Datenordner nicht beschreibbar ist (häufig bei Docker-Volumes)."""
    path = db_path()
    if path == ":memory:":
        return
    folder = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, ".schreibtest")
        with open(probe, "w"):
            pass
        os.remove(probe)
    except OSError as exc:
        try:
            st = os.stat(folder)
            owner = f"UID {st.st_uid}, Rechte {oct(st.st_mode & 0o777)}"
        except OSError:
            owner = "nicht vorhanden"
        raise RuntimeError(
            f"Datenordner {folder} ist für UID {os.getuid()} nicht beschreibbar ({exc.strerror}; "
            f"Ordner: {owner}). Bei Docker: Volume nicht schreibgeschützt? Bei SELinux ':Z' am Volume, "
            "bei NFS root_squash prüfen, Ordner dem Benutzer 1000 geben.") from exc


DEFAULT_LXC_PROFILES = [("Klein", 1, 512, 512, 8, "Einzelner Dienst, z.B. Pi-hole"),
                        ("Mittel", 2, 2048, 512, 16, "Docker mit ein paar Containern"),
                        ("Groß", 4, 4096, 1024, 32, "Mehrere Dienste oder Datenbanken")]


def init_db() -> None:
    with connect() as conn:
        fresh_profiles = not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'lxc_profiles'").fetchone()
        conn.executescript(SCHEMA)
        _migrate(conn)
        if fresh_profiles:   # Startwerte einmalig — danach gehören die Profile dem Benutzer
            ts = now()
            conn.executemany("INSERT INTO lxc_profiles (name, cores, memory, swap, disk, note, created_at, updated_at) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [(*p, ts, ts) for p in DEFAULT_LXC_PROFILES])


def _migrate(conn: sqlite3.Connection) -> None:
    """Nachträglich hinzugekommene Spalten in bestehenden Datenbanken
    ergänzen — CREATE TABLE IF NOT EXISTS ändert vorhandene Tabellen nicht."""
    github_columns = {row[1] for row in conn.execute("PRAGMA table_info(github_repos)")}
    if "body" not in github_columns:
        # Versionshinweise des Releases (Markdown, wie GitHub sie liefert).
        conn.execute("ALTER TABLE github_repos ADD COLUMN body TEXT")
    user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    if "seen_version" not in user_columns:
        # „Was ist neu“: bis zu welcher Version der Benutzer die Neuerungen gesehen hat.
        conn.execute("ALTER TABLE users ADD COLUMN seen_version TEXT")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(entries)")}
    if "external" not in columns:
        # Externe Dienste/Maschinen: nicht in NPM/Pi-hole, sonst wie alle Einträge.
        conn.execute("ALTER TABLE entries ADD COLUMN external INTEGER NOT NULL DEFAULT 0")
    dashboard_columns = {row[1] for row in conn.execute("PRAGMA table_info(dashboards)")}
    if "api_token" not in dashboard_columns:
        # API-Token (Bearer) für lesende Abfragen — ohne Login, also ohne Login-Limit.
        conn.execute("ALTER TABLE dashboards ADD COLUMN api_token TEXT")
    credential_columns = {row[1] for row in conn.execute("PRAGMA table_info(ansible_credentials)")}
    if "become_method" not in credential_columns:
        # Become über sudo (Standard) oder su (Debian ohne sudo: root-Passwort).
        conn.execute("ALTER TABLE ansible_credentials ADD COLUMN become_method TEXT NOT NULL DEFAULT 'sudo'")
    if "public_key" not in credential_columns:
        # Art „ssh_key“: `secret` ist der private Schlüssel, hier der öffentliche.
        conn.execute("ALTER TABLE ansible_credentials ADD COLUMN public_key TEXT")
    run_columns = {row[1] for row in conn.execute("PRAGMA table_info(ansible_runs)")}
    if "extra_vars" not in run_columns:
        # Zusätzliche Variablen eines Laufs (z.B. Hawser-Token), verschlüsseltes JSON.
        conn.execute("ALTER TABLE ansible_runs ADD COLUMN extra_vars TEXT")
    pihole_sql = (conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'pihole_jobs'")
                  .fetchone() or [""])[0] or ""
    if pihole_sql and "'update'" not in pihole_sql:
        # Pi-hole-Updates (Rollout) als dritte Auftragsart: SQLite ändert ein CHECK nur durch Neuanlegen.
        conn.execute("ALTER TABLE pihole_jobs RENAME TO pihole_jobs_alt")
        conn.execute(pihole_sql.replace("'gravity')", "'gravity', 'update')")
                     .replace("pihole_jobs_alt", "pihole_jobs"))
        conn.execute("INSERT INTO pihole_jobs SELECT * FROM pihole_jobs_alt")
        conn.execute("DROP TABLE pihole_jobs_alt")
    ipam_columns = {row[1] for row in conn.execute("PRAGMA table_info(ip_categories)")}
    if "virtual" not in ipam_columns:
        # Bereich für virtuelle Server: zeigt je Adresse den Proxmox-Host dahinter.
        conn.execute("ALTER TABLE ip_categories ADD COLUMN virtual INTEGER NOT NULL DEFAULT 0")
    reservation_columns = {row[1] for row in conn.execute("PRAGMA table_info(ip_reservations)")}
    if "kind" not in reservation_columns:
        # Vormerkungen für Neues neben festen Reservierungen.
        conn.execute("ALTER TABLE ip_reservations ADD COLUMN kind TEXT NOT NULL DEFAULT 'fixed'")
        conn.execute("ALTER TABLE ip_reservations ADD COLUMN planned_type TEXT")
        conn.execute("ALTER TABLE ip_reservations ADD COLUMN due TEXT")
        conn.execute("ALTER TABLE ip_reservations ADD COLUMN created_by TEXT")


def _row(r: Optional[sqlite3.Row]) -> Optional[dict]:
    return dict(r) if r is not None else None


def _rows(rs) -> list[dict]:
    return [dict(r) for r in rs]


# --- entries ---------------------------------------------------------

def list_entries(type_: Optional[str] = None) -> list[dict]:
    with connect() as conn:
        if type_:
            rows = conn.execute(
                "SELECT * FROM entries WHERE type = ? ORDER BY name", (type_,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM entries ORDER BY name").fetchall()
        return _rows(rows)


def get_entry(entry_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone())


def get_entry_by_name(name: str) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM entries WHERE name = ?", (name,)).fetchone())


def create_entry(**fields: Any) -> int:
    ts = now()
    fields.setdefault("options", None)
    fields.setdefault("external", 0)
    if isinstance(fields.get("options"), dict):
        fields["options"] = json.dumps(fields["options"])
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO entries
               (type, name, enabled, explicit_dns, target_address, target_port,
                scheme, options, note, external, created_at, updated_at)
               VALUES (:type, :name, :enabled, :explicit_dns, :target_address,
                       :target_port, :scheme, :options, :note, :external, :created_at, :updated_at)""",
            {**fields, "created_at": ts, "updated_at": ts},
        )
        return cur.lastrowid


def update_entry(entry_id: int, **fields: Any) -> None:
    if not fields:
        return
    if isinstance(fields.get("options"), dict):
        fields["options"] = json.dumps(fields["options"])
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE entries SET {cols} WHERE id = :id", {**fields, "id": entry_id})


def delete_entry(entry_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))


# --- targets -----------------------------------------------------------

def list_targets(kind: Optional[str] = None, enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM targets WHERE 1=1"
        params: list[Any] = []
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY label"
        return _rows(conn.execute(sql, params).fetchall())


def get_target(target_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone())


def create_target(**fields: Any) -> int:
    ts = now()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO targets (kind, label, url, username, secret, enabled, created_at, updated_at)
               VALUES (:kind, :label, :url, :username, :secret, :enabled, :created_at, :updated_at)""",
            {**fields, "created_at": ts, "updated_at": ts},
        )
        return cur.lastrowid


def update_target(target_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE targets SET {cols} WHERE id = :id", {**fields, "id": target_id})


def delete_target(target_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM targets WHERE id = ?", (target_id,))


# --- sources (Phase 2: Proxmox/UniFi, nur Lesequellen, kein Abgleich) -----

def list_sources(kind: Optional[str] = None, enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM sources WHERE 1=1"
        params: list[Any] = []
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY label"
        return _rows(conn.execute(sql, params).fetchall())


def get_source(source_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone())


def create_source(**fields: Any) -> int:
    ts = now()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO sources (kind, label, url, username, secret, verify_tls, enabled, created_at, updated_at)
               VALUES (:kind, :label, :url, :username, :secret, :verify_tls, :enabled, :created_at, :updated_at)""",
            {**fields, "created_at": ts, "updated_at": ts},
        )
        return cur.lastrowid


def update_source(source_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE sources SET {cols} WHERE id = :id", {**fields, "id": source_id})


def delete_source(source_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))


# --- dashboards (Linux Update Dashboard: manuelle Anlage/Umstellung) ------

def list_dashboards(enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM dashboards WHERE 1=1"
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY label"
        return _rows(conn.execute(sql).fetchall())


def get_dashboard(dashboard_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM dashboards WHERE id = ?", (dashboard_id,)).fetchone())


def create_dashboard(**fields: Any) -> int:
    ts = now()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO dashboards (kind, label, url, username, secret, api_token, verify_tls, enabled,
                                       created_at, updated_at)
               VALUES (:kind, :label, :url, :username, :secret, :api_token, :verify_tls, :enabled,
                       :created_at, :updated_at)""",
            {"api_token": None, **fields, "created_at": ts, "updated_at": ts},
        )
        return cur.lastrowid


def update_dashboard(dashboard_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE dashboards SET {cols} WHERE id = :id", {**fields, "id": dashboard_id})


def delete_dashboard(dashboard_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM dashboards WHERE id = ?", (dashboard_id,))


# --- termix_connections (manuelle Anlage/Umstellung, kein Abgleich) -------

def list_termix_connections(enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM termix_connections WHERE 1=1"
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY label"
        return _rows(conn.execute(sql).fetchall())


def get_termix_connection(connection_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute(
            "SELECT * FROM termix_connections WHERE id = ?", (connection_id,)
        ).fetchone())


def create_termix_connection(**fields: Any) -> int:
    ts = now()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO termix_connections (label, url, secret, verify_tls, enabled, created_at, updated_at)
               VALUES (:label, :url, :secret, :verify_tls, :enabled, :created_at, :updated_at)""",
            {**fields, "created_at": ts, "updated_at": ts},
        )
        return cur.lastrowid


def update_termix_connection(connection_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE termix_connections SET {cols} WHERE id = :id", {**fields, "id": connection_id})


def delete_termix_connection(connection_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM termix_connections WHERE id = ?", (connection_id,))


# --- dockhand_connections (Container-Übernahme + Update-Anzeige) ---------

def list_dockhand_connections(enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM dockhand_connections WHERE 1=1"
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY label"
        return _rows(conn.execute(sql).fetchall())


def get_dockhand_connection(connection_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute(
            "SELECT * FROM dockhand_connections WHERE id = ?", (connection_id,)
        ).fetchone())


def create_dockhand_connection(**fields: Any) -> int:
    ts = now()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO dockhand_connections (label, url, secret, verify_tls, enabled, created_at, updated_at)
               VALUES (:label, :url, :secret, :verify_tls, :enabled, :created_at, :updated_at)""",
            {**fields, "created_at": ts, "updated_at": ts},
        )
        return cur.lastrowid


def update_dockhand_connection(connection_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE dockhand_connections SET {cols} WHERE id = :id", {**fields, "id": connection_id})


def delete_dockhand_connection(connection_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM dockhand_connections WHERE id = ?", (connection_id,))


# --- dashy_connections (Dashboard-Einträge per Klick) ----------------------

def list_dashy_connections(enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM dashy_connections WHERE 1=1"
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY label"
        return _rows(conn.execute(sql).fetchall())


def get_dashy_connection(connection_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM dashy_connections WHERE id = ?", (connection_id,)).fetchone())


def create_dashy_connection(**fields: Any) -> int:
    ts = now()
    for key in ("secret", "username", "password"):
        fields.setdefault(key, "")
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO dashy_connections (label, url, secret, username, password, verify_tls, enabled,
                   created_at, updated_at)
               VALUES (:label, :url, :secret, :username, :password, :verify_tls, :enabled, :created_at, :updated_at)""",
            {**fields, "created_at": ts, "updated_at": ts},
        )
        return cur.lastrowid


def update_dashy_connection(connection_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE dashy_connections SET {cols} WHERE id = :id", {**fields, "id": connection_id})


def delete_dashy_connection(connection_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM dashy_connections WHERE id = ?", (connection_id,))


# --- dashy_backups (Sicherungen der Dashy-Konfiguration) ---------------------

_DASHY_BACKUP_COLS = "id, connection_id, connection_label, created_at, trigger, note, digest, stats"


def _dashy_backup(row: Optional[dict]) -> Optional[dict]:
    if row:
        row["stats"] = json.loads(row["stats"] or "{}")
    return row


def create_dashy_backup(connection_id: Optional[int], connection_label: str, trigger: str, note: str,
                        digest: str, stats: dict, files: str) -> int:
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO dashy_backups (connection_id, connection_label, created_at, trigger, note, digest, stats, files)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (connection_id, connection_label, now(), trigger, note, digest, json.dumps(stats), files))
        return cur.lastrowid


def list_dashy_backups(connection_id: Optional[int]) -> list[dict]:
    """Sicherungen einer Verbindung, neueste zuerst — ohne Inhalt. `None`: die verwaisten
    (Verbindung inzwischen gelöscht)."""
    with connect() as conn:
        where = "connection_id IS NULL" if connection_id is None else "connection_id = ?"
        params = () if connection_id is None else (connection_id,)
        rows = _rows(conn.execute(
            f"SELECT {_DASHY_BACKUP_COLS} FROM dashy_backups WHERE {where} ORDER BY created_at DESC, id DESC", params).fetchall())
    return [_dashy_backup(r) for r in rows]


def get_dashy_backup(backup_id: int) -> Optional[dict]:
    with connect() as conn:
        return _dashy_backup(_row(conn.execute("SELECT * FROM dashy_backups WHERE id = ?", (backup_id,)).fetchone()))


def delete_dashy_backup(backup_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM dashy_backups WHERE id = ?", (backup_id,))


def dashy_backup_summary() -> dict[int, dict]:
    """Je Verbindung: Anzahl und Zeitpunkt der letzten Sicherung."""
    with connect() as conn:
        rows = conn.execute("""SELECT connection_id, COUNT(*) AS count, MAX(created_at) AS last
                               FROM dashy_backups WHERE connection_id IS NOT NULL GROUP BY connection_id""").fetchall()
    return {r["connection_id"]: {"count": r["count"], "last": r["last"]} for r in rows}


# --- uptimekuma_connections (Monitore anlegen + Status) ------------------

def list_uptimekuma_connections(enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM uptimekuma_connections WHERE 1=1"
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY label"
        return _rows(conn.execute(sql).fetchall())


def get_uptimekuma_connection(connection_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute(
            "SELECT * FROM uptimekuma_connections WHERE id = ?", (connection_id,)
        ).fetchone())


def create_uptimekuma_connection(**fields: Any) -> int:
    ts = now()
    fields.setdefault("api_key", None)
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO uptimekuma_connections (label, url, username, secret, api_key, verify_tls, enabled,
                   created_at, updated_at)
               VALUES (:label, :url, :username, :secret, :api_key, :verify_tls, :enabled, :created_at, :updated_at)""",
            {**fields, "created_at": ts, "updated_at": ts},
        )
        return cur.lastrowid


def update_uptimekuma_connection(connection_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE uptimekuma_connections SET {cols} WHERE id = :id", {**fields, "id": connection_id})


def delete_uptimekuma_connection(connection_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM uptimekuma_connections WHERE id = ?", (connection_id,))


# --- ansible_* (Playbooks aus GitLab, Zugangsdaten, Zeitpläne, Läufe) ----

# Tabellen ohne `updated_at` (Läufe/Aufträge: haben stattdessen `finished_at`).
_NO_UPDATED_AT = {"ansible_runs", "pihole_jobs", "backup_runs", "provision_jobs", "mcp_calls"}


def _insert(table: str, fields: dict) -> int:
    ts = now()
    fields = {**fields, "created_at": ts, **({"updated_at": ts} if table not in _NO_UPDATED_AT else {})}
    cols = ", ".join(fields)
    marks = ", ".join(f":{k}" for k in fields)
    with connect() as conn:
        return conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", fields).lastrowid


def _update(table: str, row_id: int, fields: dict) -> None:
    if not fields:
        return
    if table not in _NO_UPDATED_AT:
        fields = {**fields, "updated_at": now()}
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE {table} SET {cols} WHERE id = :id", {**fields, "id": row_id})


def _get(table: str, row_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone())


def _delete(table: str, row_id: int) -> None:
    with connect() as conn:
        conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))


def list_ip_categories() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM ip_categories ORDER BY name COLLATE NOCASE"))


def get_ip_category(category_id: int) -> Optional[dict]:
    return _get("ip_categories", category_id)


def create_ip_category(**fields: Any) -> int:
    return _insert("ip_categories", fields)


def update_ip_category(category_id: int, **fields: Any) -> None:
    _update("ip_categories", category_id, fields)


def delete_ip_category(category_id: int) -> None:
    _delete("ip_categories", category_id)


def list_ip_reservations() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM ip_reservations ORDER BY address"))


def get_ip_reservation(reservation_id: int) -> Optional[dict]:
    return _get("ip_reservations", reservation_id)


def create_ip_reservation(**fields: Any) -> int:
    return _insert("ip_reservations", fields)


def update_ip_reservation(reservation_id: int, **fields: Any) -> None:
    _update("ip_reservations", reservation_id, fields)


def delete_ip_reservation(reservation_id: int) -> None:
    _delete("ip_reservations", reservation_id)


def list_ansible_repos(enabled_only: bool = False) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM ansible_repos" + (" WHERE enabled = 1" if enabled_only else "") + " ORDER BY label"
        return _rows(conn.execute(sql).fetchall())


def get_ansible_repo(repo_id: int) -> Optional[dict]:
    return _get("ansible_repos", repo_id)


def create_ansible_repo(**fields: Any) -> int:
    fields.setdefault("secret", None)
    return _insert("ansible_repos", fields)


def update_ansible_repo(repo_id: int, **fields: Any) -> None:
    _update("ansible_repos", repo_id, fields)


def delete_ansible_repo(repo_id: int) -> None:
    _delete("ansible_repos", repo_id)


def list_ansible_credentials() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM ansible_credentials ORDER BY label").fetchall())


def get_ansible_credential(credential_id: int) -> Optional[dict]:
    return _get("ansible_credentials", credential_id)


def create_ansible_credential(**fields: Any) -> int:
    fields.setdefault("become_secret", None)
    fields.setdefault("kind", "password")
    fields.setdefault("become_method", "sudo")
    fields.setdefault("public_key", None)
    return _insert("ansible_credentials", fields)


def update_ansible_credential(credential_id: int, **fields: Any) -> None:
    _update("ansible_credentials", credential_id, fields)


def delete_ansible_credential(credential_id: int) -> None:
    _delete("ansible_credentials", credential_id)


def list_ansible_schedules() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM ansible_schedules ORDER BY label").fetchall())


def get_ansible_schedule(schedule_id: int) -> Optional[dict]:
    return _get("ansible_schedules", schedule_id)


def create_ansible_schedule(**fields: Any) -> int:
    fields.setdefault("last_run_id", None)
    return _insert("ansible_schedules", fields)


def update_ansible_schedule(schedule_id: int, **fields: Any) -> None:
    _update("ansible_schedules", schedule_id, fields)


def delete_ansible_schedule(schedule_id: int) -> None:
    _delete("ansible_schedules", schedule_id)


def create_ansible_run(**fields: Any) -> int:
    fields.setdefault("commit_id", None)
    fields.setdefault("schedule_id", None)
    fields.setdefault("actor", None)
    fields.setdefault("extra_vars", None)
    return _insert("ansible_runs", fields)


def get_ansible_run(run_id: int) -> Optional[dict]:
    return _get("ansible_runs", run_id)


def update_ansible_run(run_id: int, **fields: Any) -> None:
    _update("ansible_runs", run_id, fields)


def append_ansible_output(run_id: int, text: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE ansible_runs SET output = output || ? WHERE id = ?", (text, run_id))


def list_ansible_runs(limit: int = 50, schedule_id: Optional[int] = None) -> list[dict]:
    cols = "id, repo_id, repo_label, playbook, credential_label, hosts, check_mode, trigger, schedule_id, actor, status, exit_code, created_at, finished_at"
    with connect() as conn:
        if schedule_id is None:
            rows = conn.execute(f"SELECT {cols} FROM ansible_runs ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = conn.execute(f"SELECT {cols} FROM ansible_runs WHERE schedule_id = ? ORDER BY id DESC LIMIT ?",
                                (schedule_id, limit))
        return _rows(rows.fetchall())


def fail_orphaned_ansible_runs() -> int:
    """Nach einem Neustart läuft kein Prozess mehr zu Läufen, die noch „running“ sind."""
    with connect() as conn:
        return conn.execute(
            "UPDATE ansible_runs SET status = 'failed', finished_at = ?, "
            "output = output || '\n[Homelab Hub wurde neu gestartet — Lauf abgebrochen]\n' WHERE status IN ('running', 'queued')",
            (now(),)).rowcount


# --- pihole_jobs -----------------------------------------------------------

def create_pihole_job(**fields: Any) -> int:
    fields.setdefault("target_id", None)
    fields.setdefault("actor", None)
    fields.setdefault("dry_run", 0)
    fields.setdefault("summary", None)
    fields.setdefault("output", "")
    return _insert("pihole_jobs", fields)


def get_pihole_job(job_id: int) -> Optional[dict]:
    return _get("pihole_jobs", job_id)


def update_pihole_job(job_id: int, **fields: Any) -> None:
    _update("pihole_jobs", job_id, fields)


def append_pihole_output(job_id: int, text: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE pihole_jobs SET output = output || ? WHERE id = ?", (text, job_id))


def list_pihole_jobs(limit: int = 20) -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute(
            "SELECT id, kind, target_id, trigger, actor, dry_run, status, summary, created_at, finished_at "
            "FROM pihole_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall())


def active_pihole_job(kind: str, target_id: Optional[int] = None) -> Optional[dict]:
    """Ein noch laufender Auftrag dieser Art (bei Gravity: für dieses Ziel)."""
    with connect() as conn:
        sql = "SELECT * FROM pihole_jobs WHERE kind = ? AND status IN ('queued', 'running')"
        params: list[Any] = [kind]
        if target_id is not None:
            sql += " AND (target_id = ? OR target_id IS NULL)"
            params.append(target_id)
        return _row(conn.execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone())


# --- Container-Assistent ---------------------------------------------------

def list_lxc_profiles() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM lxc_profiles ORDER BY cores, memory, disk, name COLLATE NOCASE"))


def get_lxc_profile(profile_id: int) -> Optional[dict]:
    return _get("lxc_profiles", profile_id)


def create_lxc_profile(**fields: Any) -> int:
    return _insert("lxc_profiles", fields)


def update_lxc_profile(profile_id: int, **fields: Any) -> None:
    _update("lxc_profiles", profile_id, fields)


def delete_lxc_profile(profile_id: int) -> None:
    _delete("lxc_profiles", profile_id)


def create_provision_job(**fields: Any) -> int:
    return _insert("provision_jobs", fields)


def get_provision_job(job_id: int) -> Optional[dict]:
    return _get("provision_jobs", job_id)


def update_provision_job(job_id: int, **fields: Any) -> None:
    _update("provision_jobs", job_id, fields)


def append_provision_output(job_id: int, text: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE provision_jobs SET output = output || ? WHERE id = ?", (text, job_id))


def list_provision_jobs(limit: int = 20) -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT id, label, status, source_id, node, vmid, entry_id, params, steps, actor, "
                                  "created_at, finished_at FROM provision_jobs ORDER BY id DESC LIMIT ?", (limit,)))


def fail_orphaned_provision_jobs() -> int:
    with connect() as conn:
        return conn.execute(
            "UPDATE provision_jobs SET status = 'failed', finished_at = ?, "
            "output = output || '\n[Homelab Hub wurde neu gestartet — abgebrochen]\n' WHERE status IN ('running', 'queued')",
            (now(),)).rowcount


# --- MCP-Dienst (app/mcp.py) -----------------------------------------------------

def list_mcp_tokens() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM mcp_tokens ORDER BY revoked_at IS NOT NULL, label COLLATE NOCASE"))


def get_mcp_token(token_id: int) -> Optional[dict]:
    return _get("mcp_tokens", token_id)


def get_mcp_token_by_hash(token_hash: str) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM mcp_tokens WHERE token_hash = ?", (token_hash,)).fetchone())


def create_mcp_token(**fields: Any) -> int:
    return _insert("mcp_tokens", fields)


def update_mcp_token(token_id: int, **fields: Any) -> None:
    _update("mcp_tokens", token_id, fields)


def delete_mcp_token(token_id: int) -> None:
    _delete("mcp_tokens", token_id)


def touch_mcp_token(token_id: int, ip: str) -> None:
    """Zuletzt benutzt — ohne updated_at, das zeigt Änderungen an den Rechten."""
    with connect() as conn:
        conn.execute("UPDATE mcp_tokens SET last_used_at = ?, last_ip = ? WHERE id = ?", (now(), ip, token_id))


def add_mcp_call(keep: int = 1000, **fields: Any) -> int:
    call_id = _insert("mcp_calls", fields)
    if call_id % 50 == 0:   # gelegentlich aufräumen: nur die letzten `keep` Aufrufe bleiben
        with connect() as conn:
            conn.execute("DELETE FROM mcp_calls WHERE id <= ?", (call_id - keep,))
    return call_id


def list_mcp_calls(limit: int = 50, token_id: Optional[int] = None) -> list[dict]:
    with connect() as conn:
        if token_id:
            return _rows(conn.execute("SELECT * FROM mcp_calls WHERE token_id = ? ORDER BY id DESC LIMIT ?",
                                      (token_id, limit)))
        return _rows(conn.execute("SELECT * FROM mcp_calls ORDER BY id DESC LIMIT ?", (limit,)))


def fail_orphaned_pihole_jobs() -> int:
    with connect() as conn:
        return conn.execute(
            "UPDATE pihole_jobs SET status = 'failed', finished_at = ?, "
            "output = output || '\n[Homelab Hub wurde neu gestartet — abgebrochen]\n' WHERE status IN ('running', 'queued')",
            (now(),)).rowcount


def list_pihole_update_jobs(limit: int = 20) -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute(
            "SELECT id, kind, target_id, trigger, actor, dry_run, status, summary, created_at, finished_at "
            "FROM pihole_jobs WHERE kind = 'update' ORDER BY id DESC LIMIT ?", (limit,)).fetchall())


def get_pihole_version(target_id: int) -> Optional[dict]:
    with connect() as conn:
        row = _row(conn.execute("SELECT * FROM pihole_versions WHERE target_id = ?", (target_id,)).fetchone())
    if row:
        row["data"] = json.loads(row["data"]) if row["data"] else None
    return row


def save_pihole_version(target_id: int, data: Optional[dict], error: Optional[str]) -> None:
    with connect() as conn:
        conn.execute("INSERT INTO pihole_versions (target_id, data, error, checked_at) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT(target_id) DO UPDATE SET data = excluded.data, error = excluded.error, "
                     "checked_at = excluded.checked_at",
                     (target_id, json.dumps(data) if data is not None else None, error, now()))


def delete_pihole_jobs_older_than(cutoff_iso: str) -> int:
    with connect() as conn:
        return conn.execute("DELETE FROM pihole_jobs WHERE created_at < ?", (cutoff_iso,)).rowcount


# --- host_facts ---------------------------------------------------------------

def get_host_facts(entry_id: int) -> Optional[dict]:
    with connect() as conn:
        row = _row(conn.execute("SELECT * FROM host_facts WHERE entry_id = ?", (entry_id,)).fetchone())
    if row and row["facts"]:
        row["facts"] = json.loads(row["facts"])
    return row


def set_host_facts(entry_id: int, status: str, credential_id: Optional[int] = None,
                   facts: Optional[dict] = None, error: Optional[str] = None) -> None:
    """Neuer Stand; bei `running`/`failed` bleiben die zuletzt gelesenen Fakten erhalten."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO host_facts (entry_id, credential_id, status, facts, error, collected_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(entry_id) DO UPDATE SET status = excluded.status,
                   credential_id = COALESCE(excluded.credential_id, host_facts.credential_id),
                   facts = COALESCE(excluded.facts, host_facts.facts), error = excluded.error,
                   collected_at = CASE WHEN excluded.facts IS NULL THEN host_facts.collected_at ELSE excluded.collected_at END""",
            (entry_id, credential_id, status, json.dumps(facts) if facts is not None else None, error, now()))


def get_hardware_cache(entry_id: int) -> Optional[dict]:
    with connect() as conn:
        row = _row(conn.execute("SELECT * FROM hardware_cache WHERE entry_id = ?", (entry_id,)).fetchone())
    if row and row["data"]:
        row["data"] = json.loads(row["data"])
    return row


def get_backup_snapshot(source_id: int) -> Optional[dict]:
    with connect() as conn:
        row = _row(conn.execute("SELECT * FROM backup_snapshots WHERE source_id = ?", (source_id,)).fetchone())
    if row and row["data"]:
        row["data"] = json.loads(row["data"])
    return row


def set_backup_snapshot(source_id: int, status: str, data: Optional[dict] = None, error: Optional[str] = None,
                        keep_time: bool = False) -> None:
    """Stand speichern. `keep_time`: Zeitpunkt des letzten erfolgreichen
    Abrufs behalten (Fehlschlag, alter Stand bleibt sichtbar)."""
    now = datetime.now(timezone.utc).isoformat()
    with connect() as conn:
        previous = conn.execute("SELECT collected_at FROM backup_snapshots WHERE source_id = ?", (source_id,)).fetchone()
        collected = previous[0] if keep_time and previous and data else now
        conn.execute(
            "INSERT INTO backup_snapshots (source_id, status, data, error, collected_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(source_id) DO UPDATE SET status = excluded.status, data = excluded.data, "
            "error = excluded.error, collected_at = excluded.collected_at",
            (source_id, status, json.dumps(data) if data is not None else None, error, collected))


def set_hardware_cache(entry_id: int, status: str, data: Optional[dict] = None, error: Optional[str] = None) -> None:
    """Neuer Stand; bei `running`/`failed` bleibt der zuletzt gelesene Stand erhalten."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO hardware_cache (entry_id, status, data, error, collected_at) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(entry_id) DO UPDATE SET status = excluded.status, error = excluded.error,
                   data = COALESCE(excluded.data, hardware_cache.data),
                   collected_at = CASE WHEN excluded.data IS NULL THEN hardware_cache.collected_at ELSE excluded.collected_at END""",
            (entry_id, status, json.dumps(data, default=str) if data is not None else None, error, now()))


def fail_orphaned_host_facts() -> int:
    with connect() as conn:
        conn.execute("UPDATE hardware_cache SET status = 'failed', error = 'Homelab Hub wurde neu gestartet' "
                     "WHERE status = 'running'")
        return conn.execute("UPDATE host_facts SET status = 'failed', error = 'Homelab Hub wurde neu gestartet' "
                            "WHERE status = 'running'").rowcount


# --- entry_exclusions ----------------------------------------------------

def list_exclusions_for_entry(entry_id: int) -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute(
            "SELECT * FROM entry_exclusions WHERE entry_id = ?", (entry_id,)
        ).fetchall())


def is_excluded(entry_id: int, target_id: int) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM entry_exclusions WHERE entry_id = ? AND target_id = ?",
            (entry_id, target_id),
        ).fetchone()
        return row is not None


def set_exclusion(entry_id: int, target_id: int, reason: Optional[str] = None) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO entry_exclusions (entry_id, target_id, reason) VALUES (?, ?, ?)
               ON CONFLICT (entry_id, target_id) DO UPDATE SET reason = excluded.reason""",
            (entry_id, target_id, reason),
        )


def clear_exclusion(entry_id: int, target_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM entry_exclusions WHERE entry_id = ? AND target_id = ?",
            (entry_id, target_id),
        )


def set_exclusions(entry_id: int, target_ids: set[int], reason: Optional[str] = None) -> None:
    """Ersetzt die Ausschlussmenge eines Eintrags durch genau `target_ids`."""
    with connect() as conn:
        current = {
            r["target_id"]
            for r in conn.execute(
                "SELECT target_id FROM entry_exclusions WHERE entry_id = ?", (entry_id,)
            ).fetchall()
        }
        for tid in target_ids - current:
            conn.execute(
                "INSERT INTO entry_exclusions (entry_id, target_id, reason) VALUES (?, ?, ?)",
                (entry_id, tid, reason),
            )
        for tid in current - target_ids:
            conn.execute(
                "DELETE FROM entry_exclusions WHERE entry_id = ? AND target_id = ?",
                (entry_id, tid),
            )


# --- mappings ------------------------------------------------------------

def get_mapping(entry_id: int, target_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute(
            "SELECT * FROM mappings WHERE entry_id = ? AND target_id = ?",
            (entry_id, target_id),
        ).fetchone())


def list_mappings(target_id: Optional[int] = None, entry_id: Optional[int] = None) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM mappings WHERE 1=1"
        params: list[Any] = []
        if target_id is not None:
            sql += " AND target_id = ?"
            params.append(target_id)
        if entry_id is not None:
            sql += " AND entry_id = ?"
            params.append(entry_id)
        return _rows(conn.execute(sql, params).fetchall())


def count_mappings() -> int:
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) AS c FROM mappings").fetchone()["c"]


def upsert_mapping(entry_id: int, target_id: int, remote_id: str) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO mappings (entry_id, target_id, remote_id, last_synced_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT (entry_id, target_id)
               DO UPDATE SET remote_id = excluded.remote_id, last_synced_at = excluded.last_synced_at""",
            (entry_id, target_id, remote_id, now()),
        )


def delete_mapping(entry_id: int, target_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM mappings WHERE entry_id = ? AND target_id = ?",
            (entry_id, target_id),
        )


# --- users -----------------------------------------------------------------

def count_users() -> int:
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]


def get_user_by_username(username: str) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone())


def get_user(user_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def create_user(username: str, password_hash: str, seen_version: Optional[str] = None) -> int:
    ts = now()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO users (username, password_hash, session_version, seen_version, created_at, updated_at)
               VALUES (?, ?, 1, ?, ?, ?)""",
            (username, password_hash, seen_version, ts, ts),
        )
        return cur.lastrowid


def set_user_seen_version(user_id: int, seen_version: str) -> None:
    """„Was ist neu“ gesehen — ohne `updated_at` anzufassen (keine Änderung am Zugang)."""
    with connect() as conn:
        conn.execute("UPDATE users SET seen_version = ? WHERE id = ?", (seen_version, user_id))


def update_user(user_id: int, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = now()
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE users SET {cols} WHERE id = :id", {**fields, "id": user_id})


def bump_session_version(user_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE users SET session_version = session_version + 1, updated_at = ? WHERE id = ?",
            (now(), user_id),
        )


# --- settings ----------------------------------------------------------

def get_setting_raw(key: str) -> Optional[str]:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_setting_raw(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO settings (key, value) VALUES (?, ?)
               ON CONFLICT (key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )


def all_settings_raw() -> dict[str, str]:
    with connect() as conn:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}


# --- runs / actions ------------------------------------------------------

def create_run(trigger: str, dry_run: bool) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO runs (started_at, trigger, status, dry_run) VALUES (?, ?, 'running', ?)",
            (now(), trigger, int(dry_run)),
        )
        return cur.lastrowid


def finish_run(run_id: int, status: str, summary: dict) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, summary = ? WHERE id = ?",
            (now(), status, json.dumps(summary), run_id),
        )


def any_run_active() -> bool:
    with connect() as conn:
        row = conn.execute("SELECT 1 FROM runs WHERE status = 'running' LIMIT 1").fetchone()
        return row is not None


def list_runs(limit: int = 50) -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute(
            "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall())


def get_run(run_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone())


def add_action(run_id: int, action: str, status: str, detail: str,
                target_id: Optional[int] = None, entry_id: Optional[int] = None) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO actions (run_id, target_id, entry_id, action, status, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (run_id, target_id, entry_id, action, status, detail, now()),
        )


def list_actions(run_id: int) -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute(
            "SELECT * FROM actions WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall())


def list_actions_for_entry(entry_id: int, limit: int = 50) -> list[dict]:
    """Letzte Abgleich-Aktionen eines Eintrags über alle Läufe, neueste zuerst."""
    with connect() as conn:
        return _rows(conn.execute(
            """SELECT a.*, r.dry_run, r.trigger FROM actions a JOIN runs r ON r.id = a.run_id
               WHERE a.entry_id = ? ORDER BY a.id DESC LIMIT ?""", (entry_id, limit)
        ).fetchall())


def delete_runs_older_than(cutoff_iso: str) -> int:
    with connect() as conn:
        cur = conn.execute("DELETE FROM runs WHERE started_at < ?", (cutoff_iso,))
        return cur.rowcount


# --- audit ---------------------------------------------------------------

def insert_audit(category: str, event: str, actor: Optional[str], detail: dict) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit (ts, category, event, actor, detail) VALUES (?, ?, ?, ?, ?)",
            (now(), category, event, actor, json.dumps(detail, ensure_ascii=False)),
        )


def list_audit(category: Optional[str] = None, since: Optional[str] = None,
                until: Optional[str] = None, limit: int = 200) -> list[dict]:
    with connect() as conn:
        sql = "SELECT * FROM audit WHERE 1=1"
        params: list[Any] = []
        if category:
            sql += " AND category = ?"
            params.append(category)
        if since:
            sql += " AND ts >= ?"
            params.append(since)
        if until:
            sql += " AND ts <= ?"
            params.append(until)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return _rows(conn.execute(sql, params).fetchall())


def list_audit_mentioning(text: str, limit: int = 50) -> list[dict]:
    """Audit-Ereignisse, deren Details `text` enthalten (z.B. den Namen
    eines Eintrags), neueste zuerst."""
    pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with connect() as conn:
        return _rows(conn.execute(
            "SELECT * FROM audit WHERE detail LIKE ? ESCAPE '\\' ORDER BY id DESC LIMIT ?", (pattern, limit)
        ).fetchall())


def delete_audit_older_than(cutoff_iso: str) -> int:
    with connect() as conn:
        cur = conn.execute("DELETE FROM audit WHERE ts < ?", (cutoff_iso,))
        return cur.rowcount


# --- widgets (iOS-Widgets über Scriptable, app/widgets.py) ------------------

def _widget(row: Optional[dict]) -> Optional[dict]:
    if row:
        row["areas"] = json.loads(row["areas"] or "[]")
        row["layout"] = json.loads(row["layout"]) if row["layout"] else None
    return row


def _widget_fields(fields: dict) -> dict:
    fields = dict(fields)
    if "areas" in fields:
        fields["areas"] = json.dumps(fields["areas"] or [])
    if "layout" in fields:
        fields["layout"] = json.dumps(fields["layout"]) if fields["layout"] else None
    return fields


def list_widgets() -> list[dict]:
    with connect() as conn:
        return [_widget(r) for r in _rows(conn.execute("SELECT * FROM widgets ORDER BY id DESC"))]


def get_widget(widget_id: int) -> Optional[dict]:
    return _widget(_get("widgets", widget_id))


def get_widget_by_token_hash(token_hash: str) -> Optional[dict]:
    with connect() as conn:
        return _widget(_row(conn.execute("SELECT * FROM widgets WHERE token_hash = ?", (token_hash,)).fetchone()))


def create_widget(**fields: Any) -> int:
    return _insert("widgets", _widget_fields(fields))


def update_widget(widget_id: int, **fields: Any) -> None:
    _update("widgets", widget_id, _widget_fields(fields))


def touch_widget(widget_id: int) -> None:
    """Abruf durch das iPhone vermerken (ohne `updated_at` anzufassen)."""
    with connect() as conn:
        conn.execute("UPDATE widgets SET last_used_at = ? WHERE id = ?", (now(), widget_id))


def delete_widget(widget_id: int) -> None:
    _delete("widgets", widget_id)


# --- github (neue Versionen je Repository, app/github.py) -------------------

def list_github_repos() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM github_repos ORDER BY repo"))


def save_github_repo(repo: str, **fields: Any) -> None:
    """Stand eines Repositorys ablegen. Nicht genannte Spalten bleiben, wie sie sind —
    nach einem Fehler steht so weiter die zuletzt gelesene Version da."""
    fields = {"status": "ok", "error": None, **fields, "checked_at": now()}
    cols = ", ".join(fields)
    marks = ", ".join(f":{k}" for k in fields)
    keep = ", ".join(f"{k} = excluded.{k}" for k in fields)
    with connect() as conn:
        conn.execute(f"INSERT INTO github_repos (repo, {cols}) VALUES (:repo, {marks}) "
                     f"ON CONFLICT (repo) DO UPDATE SET {keep}", {**fields, "repo": repo})


def delete_github_repo(repo: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM github_repos WHERE repo = ?", (repo,))


# --- net_devices (Geräte im Netz, app/devices.py) ---------------------------

def list_net_devices(status: Optional[str] = None) -> list[dict]:
    with connect() as conn:
        if status:
            return _rows(conn.execute("SELECT * FROM net_devices WHERE status = ? ORDER BY first_seen DESC, id DESC", (status,)))
        return _rows(conn.execute("SELECT * FROM net_devices ORDER BY last_seen DESC, id DESC"))


def get_net_device(device_id: int) -> Optional[dict]:
    return _get("net_devices", device_id)


def record_net_devices(source_id: int, seen: list[dict], new_status: str) -> list[dict]:
    """Gesehene Geräte festhalten ({"mac", "name", "ip", "kind"}): bekannte bekommen Name,
    Adresse und „zuletzt gesehen“ nachgeführt, unbekannte werden mit `new_status` angelegt.
    Zurück kommen die neu angelegten Zeilen."""
    ts = now()
    created = []
    with connect() as conn:
        known = {r["mac"] for r in conn.execute("SELECT mac FROM net_devices")}
        for d in seen:
            if d["mac"] in known:
                conn.execute("UPDATE net_devices SET name = COALESCE(?, name), ip = COALESCE(?, ip), kind = ?, "
                             "source_id = ?, last_seen = ? WHERE mac = ?",
                             (d.get("name"), d.get("ip"), d.get("kind"), source_id, ts, d["mac"]))
                continue
            known.add(d["mac"])
            cur = conn.execute("INSERT INTO net_devices (mac, source_id, name, ip, kind, status, first_seen, last_seen) "
                               "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                               (d["mac"], source_id, d.get("name"), d.get("ip"), d.get("kind"), new_status, ts, ts))
            created.append({**d, "id": cur.lastrowid, "status": new_status, "source_id": source_id, "first_seen": ts})
    return created


def set_net_device_status(device_ids: Optional[list[int]], status: str) -> int:
    """Status setzen — für die genannten Geräte, ohne Angabe für alle neuen. Zurück: Anzahl geänderter."""
    with connect() as conn:
        if device_ids is None:
            return conn.execute("UPDATE net_devices SET status = ? WHERE status = 'new'", (status,)).rowcount
        if not device_ids:
            return 0
        marks = ", ".join("?" for _ in device_ids)
        return conn.execute(f"UPDATE net_devices SET status = ? WHERE id IN ({marks}) AND status != ?",
                            (status, *device_ids, status)).rowcount


def delete_net_device(device_id: int) -> None:
    _delete("net_devices", device_id)


def max_net_device_id() -> int:
    with connect() as conn:
        return conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM net_devices").fetchone()["m"]


# --- entry_dependencies (app/dependencies.py) --------------------------------

def list_dependencies() -> list[tuple[int, int]]:
    """Alle Abhängigkeiten als (Eintrag, braucht)."""
    with connect() as conn:
        return [(r["entry_id"], r["needs_id"]) for r in conn.execute("SELECT entry_id, needs_id FROM entry_dependencies")]


def add_dependency(entry_id: int, needs_id: int) -> None:
    with connect() as conn:
        conn.execute("INSERT OR IGNORE INTO entry_dependencies (entry_id, needs_id) VALUES (?, ?)", (entry_id, needs_id))


def remove_dependency(entry_id: int, needs_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM entry_dependencies WHERE entry_id = ? AND needs_id = ?", (entry_id, needs_id))


# --- snapshots (app/snapshots.py) --------------------------------------------

def get_snapshot_cache(source_id: int) -> Optional[dict]:
    with connect() as conn:
        row = _row(conn.execute("SELECT * FROM snapshot_cache WHERE source_id = ?", (source_id,)).fetchone())
    if row and row["data"]:
        row["data"] = json.loads(row["data"])
    return row


def set_snapshot_cache(source_id: int, status: str, data: Optional[dict] = None, error: Optional[str] = None,
                       keep_time: bool = False) -> None:
    ts = now()
    with connect() as conn:
        previous = conn.execute("SELECT collected_at FROM snapshot_cache WHERE source_id = ?", (source_id,)).fetchone()
        collected = previous[0] if keep_time and previous and data else ts
        conn.execute(
            "INSERT INTO snapshot_cache (source_id, status, data, error, collected_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(source_id) DO UPDATE SET status = excluded.status, data = excluded.data, "
            "error = excluded.error, collected_at = excluded.collected_at",
            (source_id, status, json.dumps(data) if data is not None else None, error, collected))


def _schedule(row: Optional[dict]) -> Optional[dict]:
    if row:
        row["vmids"] = json.loads(row["vmids"] or "[]")
        row["exclude"] = json.loads(row["exclude"] or "[]")
        row["last_result"] = json.loads(row["last_result"]) if row["last_result"] else None
    return row


def _schedule_fields(fields: dict) -> dict:
    fields = dict(fields)
    for key in ("vmids", "exclude"):
        if key in fields:
            fields[key] = json.dumps(sorted({int(v) for v in fields[key] or []}))
    if "last_result" in fields:
        fields["last_result"] = json.dumps(fields["last_result"]) if fields["last_result"] is not None else None
    return fields


def list_snapshot_schedules() -> list[dict]:
    with connect() as conn:
        return [_schedule(r) for r in _rows(conn.execute("SELECT * FROM snapshot_schedules ORDER BY name COLLATE NOCASE, id"))]


def get_snapshot_schedule(schedule_id: int) -> Optional[dict]:
    return _schedule(_get("snapshot_schedules", schedule_id))


def create_snapshot_schedule(**fields: Any) -> int:
    return _insert("snapshot_schedules", _schedule_fields(fields))


def update_snapshot_schedule(schedule_id: int, **fields: Any) -> None:
    _update("snapshot_schedules", schedule_id, _schedule_fields(fields))


def delete_snapshot_schedule(schedule_id: int) -> None:
    _delete("snapshot_schedules", schedule_id)


# --- reports (Statusmeldungen, app/reports.py) --------------------------------

_REPORT_LISTS = ("weekdays", "channels", "sections", "areas")


def _report(row: Optional[dict]) -> Optional[dict]:
    if row:
        for key in _REPORT_LISTS:
            row[key] = json.loads(row[key] or "[]")
    return row


def _report_fields(fields: dict) -> dict:
    return {k: (json.dumps(v) if k in _REPORT_LISTS else v) for k, v in fields.items()}


def list_reports() -> list[dict]:
    with connect() as conn:
        return [_report(r) for r in _rows(conn.execute("SELECT * FROM reports ORDER BY name COLLATE NOCASE, id"))]


def get_report(report_id: int) -> Optional[dict]:
    return _report(_get("reports", report_id))


def create_report(**fields: Any) -> int:
    return _insert("reports", _report_fields(fields))


def update_report(report_id: int, **fields: Any) -> None:
    _update("reports", report_id, _report_fields(fields))


def delete_report(report_id: int) -> None:
    _delete("reports", report_id)


# --- Datei-Backup und Dockhand-Backup (app/file_backup.py, app/dockhand_backup.py) ----------

def list_backup_shares() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM backup_shares ORDER BY label COLLATE NOCASE, id"))


def get_backup_share(share_id: int) -> Optional[dict]:
    return _get("backup_shares", share_id)


def create_backup_share(**fields: Any) -> int:
    return _insert("backup_shares", fields)


def update_backup_share(share_id: int, **fields: Any) -> None:
    _update("backup_shares", share_id, fields)


def delete_backup_share(share_id: int) -> None:
    _delete("backup_shares", share_id)


def _file_job(row: Optional[dict]) -> Optional[dict]:
    if row:
        row["paths"] = json.loads(row["paths"] or "[]")
        row["excludes"] = json.loads(row["excludes"] or "[]")
    return row


def _file_job_fields(fields: dict) -> dict:
    fields = dict(fields)
    for key in ("paths", "excludes"):
        if key in fields and not isinstance(fields[key], str):
            fields[key] = json.dumps(list(fields[key] or []))
    return fields


def list_file_backup_jobs(entry_id: Optional[int] = None) -> list[dict]:
    with connect() as conn:
        if entry_id is None:
            rows = conn.execute("SELECT * FROM file_backup_jobs ORDER BY name COLLATE NOCASE, id")
        else:
            rows = conn.execute("SELECT * FROM file_backup_jobs WHERE entry_id = ? ORDER BY name COLLATE NOCASE, id",
                                (entry_id,))
        return [_file_job(r) for r in _rows(rows)]


def get_file_backup_job(job_id: int) -> Optional[dict]:
    return _file_job(_get("file_backup_jobs", job_id))


def create_file_backup_job(**fields: Any) -> int:
    fields.setdefault("last_run_id", None)
    return _insert("file_backup_jobs", _file_job_fields(fields))


def update_file_backup_job(job_id: int, **fields: Any) -> None:
    _update("file_backup_jobs", job_id, _file_job_fields(fields))


def delete_file_backup_job(job_id: int) -> None:
    _delete("file_backup_jobs", job_id)


def list_dockhand_backup_schedules(connection_id: Optional[int] = None) -> list[dict]:
    with connect() as conn:
        if connection_id is None:
            rows = conn.execute("SELECT * FROM dockhand_backup_schedules ORDER BY id")
        else:
            rows = conn.execute("SELECT * FROM dockhand_backup_schedules WHERE connection_id = ? ORDER BY id",
                                (connection_id,))
        return _rows(rows)


def get_dockhand_backup_schedule(schedule_id: int) -> Optional[dict]:
    return _get("dockhand_backup_schedules", schedule_id)


def find_dockhand_backup_schedule(connection_id: int, config_id: int) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM dockhand_backup_schedules WHERE connection_id = ? AND config_id = ?",
                                 (connection_id, config_id)).fetchone())


def upsert_dockhand_backup_schedule(connection_id: int, config_id: int, **fields: Any) -> int:
    """Zeitplan je Dockhand-Konfiguration anlegen oder ändern; gibt die ID zurück."""
    existing = find_dockhand_backup_schedule(connection_id, config_id)
    if existing:
        _update("dockhand_backup_schedules", existing["id"], fields)
        return existing["id"]
    fields.setdefault("last_run_id", None)
    return _insert("dockhand_backup_schedules", {"connection_id": connection_id, "config_id": config_id, **fields})


def update_dockhand_backup_schedule(schedule_id: int, **fields: Any) -> None:
    _update("dockhand_backup_schedules", schedule_id, fields)


def delete_dockhand_backup_schedule(schedule_id: int) -> None:
    _delete("dockhand_backup_schedules", schedule_id)


def _backup_run(row: Optional[dict]) -> Optional[dict]:
    if row:
        try:
            row["summary"] = json.loads(row["summary"]) if row["summary"] else {}
        except ValueError:
            row["summary"] = {}
    return row


def create_backup_run(**fields: Any) -> int:
    for key in ("job_id", "connection_id", "ref", "target", "actor", "summary", "error", "started_at", "finished_at"):
        fields.setdefault(key, None)
    fields.setdefault("dry_run", 0)
    if isinstance(fields.get("summary"), dict):
        fields["summary"] = json.dumps(fields["summary"])
    return _insert("backup_runs", fields)


def get_backup_run(run_id: int) -> Optional[dict]:
    return _backup_run(_get("backup_runs", run_id))


def update_backup_run(run_id: int, **fields: Any) -> None:
    if isinstance(fields.get("summary"), dict):
        fields["summary"] = json.dumps(fields["summary"])
    _update("backup_runs", run_id, fields)


def list_backup_runs(limit: int = 100, kinds: Optional[list[str]] = None, job_id: Optional[int] = None,
                     connection_id: Optional[int] = None, status: Optional[str] = None,
                     before_id: Optional[int] = None) -> list[dict]:
    sql, params = "SELECT * FROM backup_runs WHERE 1=1", []
    if kinds:
        sql += f" AND kind IN ({', '.join('?' for _ in kinds)})"
        params += list(kinds)
    if job_id is not None:
        sql += " AND job_id = ?"
        params.append(job_id)
    if connection_id is not None:
        sql += " AND connection_id = ?"
        params.append(connection_id)
    if status:
        sql += " AND status = ?"
        params.append(status)
    if before_id:
        sql += " AND id < ?"
        params.append(before_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with connect() as conn:
        return [_backup_run(r) for r in _rows(conn.execute(sql, params))]


def fail_orphaned_backup_runs() -> list[int]:
    """Nach einem Neustart läuft zu „running“/„queued“ nichts mehr — als abgebrochen markieren."""
    with connect() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM backup_runs WHERE status IN ('running', 'queued')")]
        conn.execute("UPDATE backup_runs SET status = 'failed', finished_at = ?, "
                     "error = 'Homelab Hub wurde während des Laufs neu gestartet' WHERE status IN ('running', 'queued')",
                     (now(),))
        return ids


def old_backup_runs(cutoff_iso: str) -> list[int]:
    """Läufe vor dem Stichtag — außer dem jeweils letzten eines Jobs (der bleibt als Stand stehen)."""
    with connect() as conn:
        return [r[0] for r in conn.execute(
            "SELECT id FROM backup_runs WHERE created_at < ? AND status NOT IN ('running', 'queued') "
            "AND id NOT IN (SELECT MAX(id) FROM backup_runs WHERE job_id IS NOT NULL GROUP BY kind, job_id)",
            (cutoff_iso,))]


def delete_backup_runs(ids: list[int]) -> None:
    if not ids:
        return
    with connect() as conn:
        conn.executemany("DELETE FROM backup_runs WHERE id = ?", [(i,) for i in ids])


# --- login attempts --------------------------------------------------------

def get_login_attempt(ip: str) -> Optional[dict]:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM login_attempts WHERE ip = ?", (ip,)).fetchone())


def register_failure(ip: str, lock_minutes: int, max_failures: int) -> None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM login_attempts WHERE ip = ?", (ip,)).fetchone()
        failures = (row["failures"] if row else 0) + 1
        locked_until = None
        if failures >= max_failures:
            from datetime import timedelta
            locked_until = (datetime.now(timezone.utc) + timedelta(minutes=lock_minutes)).isoformat()
            failures = 0
        conn.execute(
            """INSERT INTO login_attempts (ip, failures, locked_until) VALUES (?, ?, ?)
               ON CONFLICT (ip) DO UPDATE SET failures = excluded.failures,
                                               locked_until = excluded.locked_until""",
            (ip, failures, locked_until),
        )


def clear_failures(ip: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM login_attempts WHERE ip = ?", (ip,))
