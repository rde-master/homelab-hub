"""Datei-Backup der Maschinen auf ein Netzwerk-Share, mit rclone (https://rclone.org).

**Ablauf eines Laufs.** rclone läuft im Container des Hubs. Es liest die Dateien per SFTP von
der Maschine — angemeldet mit den Ansible-Zugangsdaten (Passwort oder SSH-Schlüssel), auf der
Maschine muss also nichts installiert sein — und schreibt sie

- bei **SMB** direkt auf die Freigabe (eingebautes SMB-Backend von rclone, kein Einhängen),
- bei **NFS** in ein Verzeichnis des Containers, unter dem das Share eingehängt ist (rclone
  kennt kein NFS; das Einhängen übernimmt Docker als Volume, siehe README).

**Nur Geändertes wird kopiert:** `rclone sync` vergleicht Größe und Änderungszeit und überträgt
nur neue oder geänderte Dateien. Auf dem Share liegt je Job

    <Basisordner>/<Zielordner>/current/<Pfad auf der Maschine>      ← immer der aktuelle Stand
    <Basisordner>/<Zielordner>/versions/<JJJJ-MM-TT_HHMMSS>/<Pfad>   ← was dieser Lauf überschrieb oder löschte

Die Versionsordner (`--backup-dir`) bleiben `keep_days` Tage, danach räumt der Lauf sie ab.

**Vollständiges Log:** rclone schreibt mit `--use-json-log -v` jede kopierte, ersetzte,
verschobene und gelöschte Datei als eine JSON-Zeile; der Hub macht daraus lesbare Zeilen im Log
des Laufs (app/backup_runs.py) und zählt mit.

**Als root lesen:** Mit `use_sudo` startet rclone auf der Maschine den SFTP-Server über
`sudo -n` — das braucht sudo ohne Passwort für den Benutzer. Passwörter wandern nie in die
Kommandozeile: die Verbindungsdaten gehen als Umgebung (`RCLONE_CONFIG_<REMOTE>_…`) an rclone,
Passwörter darin „obscured“ (rclone-Format), ein Schlüssel als 0600-Datei, die nach dem Lauf
gelöscht wird.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from app import backup_runs, models, settings

RUN_TIMEOUT_SECONDS = 12 * 3600
TEST_TIMEOUT_SECONDS = 45
STAMP_FORMAT = "%Y-%m-%d_%H%M%S"
SRC, DST = "hubsrc", "hubdst"
CRON_PRESETS = [("0 2 * * *", "täglich 02:00"), ("0 3 * * *", "täglich 03:00"), ("0 */6 * * *", "alle 6 Stunden"),
                ("0 * * * *", "stündlich"), ("30 1 * * 0", "sonntags 01:30"), ("0 4 1 * *", "monatlich am 1., 04:00")]
DEFAULT_EXCLUDES = ["*.tmp", "*.swp", ".cache/**", "lost+found/**"]
# Wo der SFTP-Server je nach Distribution liegt (Debian/Ubuntu, RHEL/Fedora, Alpine/Arch, BSD).
SFTP_SERVERS = ["/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server", "/usr/lib/ssh/sftp-server",
                "/usr/libexec/sftp-server", "/usr/lib/sftp-server"]
_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]+")


class FileBackupError(Exception):
    """Ein Job lässt sich so nicht ausführen (Zugangsdaten fehlen, rclone fehlt, …)."""


# --- Eingaben prüfen -------------------------------------------------------------------

def rclone_bin() -> str:
    return os.environ.get("RCLONE_BIN", "rclone")


def available() -> bool:
    return shutil.which(rclone_bin()) is not None


def clean_source_path(raw: str) -> tuple[Optional[str], Optional[str]]:
    """Ein Quellpfad auf der Maschine: absolut, ohne „..“, nicht „/“ selbst."""
    text = str(raw or "").strip()
    if not text:
        return None, None
    if not text.startswith("/"):
        return None, f"„{text}“: bitte einen absoluten Pfad angeben (beginnt mit /)."
    if any(part == ".." for part in text.split("/")):
        return None, f"„{text}“: „..“ ist nicht erlaubt."
    path = posixpath.normpath(text)
    if path == "/":
        return None, "Die ganze Maschine („/“) lässt sich nicht sichern — /proc, /sys und /dev sind keine Dateien. Bitte Ordner wie /etc, /home, /opt angeben."
    return path, None


def clean_dir(raw: str) -> str:
    """Ordnername(n) auf dem Share: nur harmlose Zeichen, Unterordner mit „/“ erlaubt."""
    parts = [_SAFE_SEGMENT.sub("-", p).strip("-.") for p in str(raw or "").replace("\\", "/").split("/")]
    return "/".join(p for p in parts if p and p != "..")


def default_target_dir(entry: dict) -> str:
    return clean_dir(str(entry.get("name") or "host").split(".")[0]) or "host"


# --- Verbindungen für rclone ------------------------------------------------------------

def obscure(secret: str) -> str:
    """Passwort im Format, das rclone in der Konfiguration erwartet (`rclone obscure`).
    Über stdin, damit es nicht in der Prozessliste steht."""
    try:
        result = subprocess.run([rclone_bin(), "obscure", "-"], input=secret, capture_output=True, text=True,
                                timeout=20)
    except FileNotFoundError as exc:
        raise FileBackupError("rclone ist nicht installiert.") from exc
    except subprocess.TimeoutExpired as exc:
        raise FileBackupError("rclone obscure hat nicht geantwortet.") from exc
    if result.returncode != 0 or not result.stdout.strip():
        raise FileBackupError(f"rclone obscure fehlgeschlagen: {result.stderr.strip()[:200]}")
    return result.stdout.strip()


def _decrypt(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        return settings.decrypt_secret(value)
    except ValueError as exc:
        raise FileBackupError(f"Gespeichertes Geheimnis nicht lesbar: {exc}") from exc


def share_env(share: dict) -> tuple[dict, list[str]]:
    """Umgebung für das Ziel-Remote `hubdst` (nur SMB) und die zu schwärzenden Werte."""
    if share["kind"] != "smb":
        return {}, []
    prefix = f"RCLONE_CONFIG_{DST.upper()}_"
    env = {prefix + "TYPE": "smb", prefix + "HOST": share["host"], prefix + "USER": share["username"] or "guest"}
    secrets: list[str] = []
    password = _decrypt(share.get("secret"))
    if password:
        hidden = obscure(password)
        env[prefix + "PASS"] = hidden
        secrets += [password, hidden]
    if share.get("domain"):
        env[prefix + "DOMAIN"] = share["domain"]
    if share.get("port"):
        env[prefix + "PORT"] = str(share["port"])
    return env, secrets


def share_root(share: dict) -> str:
    """Wurzel des Shares für rclone, inklusive Basisordner."""
    base = clean_dir(share.get("base_dir") or "")
    if share["kind"] == "smb":
        parts = [p for p in (share["share"].strip("/"), base) if p]
        return f"{DST}:" + "/".join(parts)
    root = (share.get("local_path") or "").rstrip("/") or "/"
    return posixpath.join(root, base) if base else root


def job_root(job: dict, share: dict) -> str:
    target = clean_dir(job.get("target_dir") or "") or "host"
    return share_root(share).rstrip("/") + "/" + target


def source_env(job: dict, entry: dict, credential: dict, tmp: Path) -> tuple[dict, list[str]]:
    """Umgebung für das Quell-Remote `hubsrc` (SFTP zur Maschine)."""
    prefix = f"RCLONE_CONFIG_{SRC.upper()}_"
    env = {prefix + "TYPE": "sftp", prefix + "HOST": entry.get("target_address") or entry["name"],
           prefix + "USER": credential["username"], prefix + "PORT": str(job.get("ssh_port") or 22),
           prefix + "SHELL_TYPE": "unix"}
    secret = _decrypt(credential.get("secret"))
    secrets: list[str] = []
    if credential.get("kind") == "ssh_key":
        keyfile = tmp / "id_key"
        fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(secret.strip() + "\n")
        env[prefix + "KEY_FILE"] = str(keyfile)
        secrets += [line for line in secret.splitlines() if len(line) > 20]
    else:
        hidden = obscure(secret)
        env[prefix + "PASS"] = hidden
        secrets += [secret, hidden]
    if job.get("use_sudo"):
        env[prefix + "SERVER_COMMAND"] = sudo_server_command()
    if job.get("skip_links"):
        env[prefix + "SKIP_LINKS"] = "true"
    return env, secrets


def sudo_server_command() -> str:
    candidates = " ".join(SFTP_SERVERS)
    return ("sudo -n sh -c 'for p in " + candidates + "; do [ -x \"$p\" ] && exec \"$p\"; done; "
            "echo \"sftp-server nicht gefunden\" >&2; exit 127'")


def base_env(tmp: Path) -> dict:
    """Prozessumgebung ohne den Schlüssel des Hubs; eigene, leere rclone-Konfiguration."""
    config = tmp / "rclone.conf"
    config.touch(mode=0o600)
    env = {k: v for k, v in os.environ.items() if k != "SECRET_KEY" and not k.startswith("RCLONE_")}
    env.update(RCLONE_CONFIG=str(config), RCLONE_CACHE_DIR=str(tmp / "cache"), HOME=str(tmp))
    return env


def common_flags(job: dict, dry_run: bool) -> list[str]:
    flags = ["--use-json-log", "-v", "--stats", "1m", "--stats-one-line", "--stats-log-level", "NOTICE",
             "--retries", "3", "--low-level-retries", "10", "--transfers", "4", "--checkers", "8",
             "--create-empty-src-dirs"]
    for pattern in job.get("excludes") or []:
        flags += ["--exclude", pattern]
    if (job.get("bwlimit") or "").strip():
        flags += ["--bwlimit", job["bwlimit"].strip()]
    if dry_run:
        flags.append("--dry-run")
    return flags


def build_commands(job: dict, share: dict, stamp: str, dry_run: bool = False) -> list[tuple[str, list[str]]]:
    """Je Quellpfad ein `rclone sync` mit Versionsordner. Ergebnis: [(Pfad, argv), …]."""
    root = job_root(job, share)
    commands = []
    for path in job["paths"]:
        rel = path.lstrip("/")
        argv = [rclone_bin(), "sync", f"{SRC}:{path}", f"{root}/current/{rel}",
                "--backup-dir", f"{root}/versions/{stamp}/{rel}", *common_flags(job, dry_run)]
        commands.append((path, argv))
    return commands


# --- Log von rclone lesen -----------------------------------------------------------------

def new_counts() -> dict:
    return {"copied": 0, "versioned": 0, "deleted": 0, "touched": 0, "errors": 0, "planned": 0, "bytes": 0,
            "checks": 0, "pruned": 0}


def parse_record(line: str, counts: dict) -> tuple[str, Optional[str]]:
    """Eine Zeile der rclone-Ausgabe → (lesbarer Text, Uhrzeit oder None). Zählt nebenbei.
    Zeilen, die kein JSON sind, kommen unverändert durch."""
    try:
        record = json.loads(line)
    except ValueError:
        return line.rstrip(), None
    if not isinstance(record, dict):
        return line.rstrip(), None
    level = str(record.get("level") or "info").lower()
    msg = str(record.get("msg") or "").strip()
    obj = str(record.get("object") or "")
    if obj and msg.startswith(obj + ": "):
        msg = msg[len(obj) + 2:]
    stats = record.get("stats")
    if isinstance(stats, dict):
        counts["bytes"] = max(counts["bytes"], int(stats.get("bytes") or 0))
        counts["checks"] = max(counts["checks"], int(stats.get("checks") or 0))
    stamp = None
    raw_time = record.get("time")
    if raw_time:
        try:
            stamp = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
        except ValueError:
            stamp = None
    if "--dry-run" in msg:
        counts["planned"] += 1
    elif msg.startswith("Copied"):
        counts["copied"] += 1
    elif msg.startswith("Moved"):
        counts["versioned"] += 1
    elif msg.startswith("Deleted"):
        counts["deleted"] += 1
    elif msg.startswith("Updated modification time"):
        counts["touched"] += 1
    if level in ("error", "critical", "fatal"):
        counts["errors"] += 1
    word = {"error": "FEHLER", "critical": "FEHLER", "fatal": "FEHLER", "warning": "WARNUNG", "notice": "HINWEIS",
            "info": "", "debug": "DEBUG"}.get(level, level.upper())
    text = f"{obj}: {msg}" if obj else msg
    if isinstance(stats, dict) and msg.replace("\n", " ").strip() == "":
        text = "Stand: " + stats_text(stats)
    return (f"{word:<8} {text}" if word else f"{'':<8} {text}").rstrip(), stamp


def stats_text(stats: dict) -> str:
    return (f"{stats.get('transfers', 0)} übertragen, {stats.get('checks', 0)} geprüft, "
            f"{stats.get('deletes', 0)} gelöscht, {stats.get('errors', 0)} Fehler")


# --- Ausführen ----------------------------------------------------------------------------

def _run_rclone(argv: list[str], env: dict, log: backup_runs.RunLog, run_id: int, counts: dict,
                timeout: int = RUN_TIMEOUT_SECONDS, on_line: Optional[Callable[[str], None]] = None) -> int:
    try:
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)
    except FileNotFoundError as exc:
        raise FileBackupError("rclone ist nicht installiert (im Docker-Image enthalten, sonst RCLONE_BIN setzen).") from exc
    timed_out = threading.Event()

    def _stop() -> None:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()

    def _timeout() -> None:
        timed_out.set()
        _stop()

    backup_runs.register_cancel(run_id, _stop)
    timer = threading.Timer(timeout, _timeout)
    timer.start()
    try:
        for line in proc.stdout:
            if on_line:
                on_line(line)
            text, stamp = parse_record(line, counts)
            if text:
                log.line(text, stamp)
        code = proc.wait()
    finally:
        timer.cancel()
    if timed_out.is_set():
        log.line(f"[Abbruch nach {timeout // 3600} Stunden]")
    return code


def _status_for(code: int, before: dict, after: dict) -> str:
    if code == 0:
        return "success"
    progressed = any(after[k] > before[k] for k in ("copied", "versioned", "deleted", "touched", "planned"))
    return "partial" if progressed else "failed"


def prune_versions(root: str, keep_days: int, env: dict, log: backup_runs.RunLog, run_id: int, counts: dict,
                   now: Optional[datetime] = None) -> str:
    """Versionsordner älter als `keep_days` löschen. Gibt den Status des Schritts zurück."""
    if keep_days <= 0:
        return "success"
    now = now or datetime.now()
    cutoff = now - timedelta(days=keep_days)
    try:
        listing = subprocess.run([rclone_bin(), "lsjson", f"{root}/versions", "--dirs-only"], env=env,
                                 capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        log.line("WARNUNG  Versionsordner ließen sich nicht auflisten (Zeitüberschreitung)")
        return "partial"
    if listing.returncode != 0:
        if "directory not found" in (listing.stdout + listing.stderr).lower() or listing.returncode == 3:
            return "success"
        log.line(f"WARNUNG  Versionsordner ließen sich nicht auflisten: {listing.stderr.strip()[-300:]}")
        return "partial"
    try:
        names = [str(d.get("Name") or d.get("Path") or "") for d in json.loads(listing.stdout or "[]")]
    except ValueError:
        names = []
    status = "success"
    for name in sorted(names):
        try:
            when = datetime.strptime(name, STAMP_FORMAT)
        except ValueError:
            continue   # fremde Ordner bleiben
        if when >= cutoff or backup_runs.is_cancelled(run_id):
            continue
        result = subprocess.run([rclone_bin(), "purge", f"{root}/versions/{name}"], env=env, capture_output=True,
                                text=True, timeout=3600)
        if result.returncode == 0:
            counts["pruned"] += 1
            log.line(f"{'':<8} Versionsordner {name} gelöscht (älter als {keep_days} Tage)")
        else:
            status = "partial"
            log.line(f"FEHLER   Versionsordner {name} nicht gelöscht: {result.stderr.strip()[-300:]}")
    return status


def _prepare(job: dict) -> tuple[dict, dict, dict]:
    entry = models.get_entry(job["entry_id"])
    credential = models.get_ansible_credential(job["credential_id"]) if job.get("credential_id") else None
    share = models.get_backup_share(job["share_id"]) if job.get("share_id") else None
    if not entry:
        raise FileBackupError("Die Maschine gibt es nicht mehr.")
    if not credential:
        raise FileBackupError("Keine Zugangsdaten gewählt (oder sie wurden gelöscht).")
    if not share:
        raise FileBackupError("Kein Ziel-Share gewählt (oder es wurde gelöscht).")
    if not job["paths"]:
        raise FileBackupError("Keine Pfade angegeben.")
    if share["kind"] == "nfs" and not os.path.isdir(share.get("local_path") or ""):
        raise FileBackupError(f"Das NFS-Share ist im Container nicht eingehängt: {share.get('local_path') or '(kein Pfad)'} "
                              "gibt es nicht. Das Volume in docker-compose.yml ergänzen (siehe README).")
    return entry, credential, share


def execute(run_id: int, job_id: int, dry_run: bool = False) -> None:
    """Ein Lauf eines Jobs (im Hintergrund-Thread). Bekommt immer einen Endzustand."""
    run = models.get_backup_run(run_id)
    if not run or run["status"] in backup_runs.FINISHED:
        return
    backup_runs.start(run_id)
    log = backup_runs.RunLog(run_id)
    counts = new_counts()
    statuses: list[str] = []
    error: Optional[str] = None
    tmp: Optional[Path] = None
    try:
        job = models.get_file_backup_job(job_id)
        if not job:
            raise FileBackupError("Den Job gibt es nicht mehr.")
        entry, credential, share = _prepare(job)
        tmp = Path(tempfile.mkdtemp(prefix="domainhub-rclone-"))
        os.chmod(tmp, 0o700)
        env = base_env(tmp)
        src_env, src_secrets = source_env(job, entry, credential, tmp)
        dst_env, dst_secrets = share_env(share)
        env.update(src_env)
        env.update(dst_env)
        for secret in src_secrets + dst_secrets:
            log.add_secret(secret)
        stamp = datetime.now().strftime(STAMP_FORMAT)
        root = job_root(job, share)
        log.line(f"Datei-Backup „{job['name']}“ — {entry['name']} → {share['label']} ({share['kind'].upper()})"
                 + (" — PROBELAUF, es wird nichts geschrieben" if dry_run else ""))
        log.line(f"Ziel: {root}/current · geänderte und gelöschte Dateien nach {root}/versions/{stamp}")
        log.line(f"Anmeldung: {credential['username']}@{entry.get('target_address') or entry['name']}:{job.get('ssh_port') or 22}"
                 + (" · als root über sudo" if job.get("use_sudo") else ""))
        if job.get("excludes"):
            log.line("Ausgenommen: " + ", ".join(job["excludes"]))
        for path, argv in build_commands(job, share, stamp, dry_run):
            if backup_runs.is_cancelled(run_id):
                break
            log.line("")
            log.line(f"── {path} " + "─" * max(4, 60 - len(path)))
            before = dict(counts)
            code = _run_rclone(argv, env, log, run_id, counts)
            status = _status_for(code, before, counts)
            statuses.append(status)
            log.line(f"{'':<8} {path}: fertig mit Code {code} — {counts['copied'] - before['copied']} kopiert, "
                     f"{counts['versioned'] - before['versioned']} in Versionen, {counts['deleted'] - before['deleted']} gelöscht"
                     + (f", {counts['errors'] - before['errors']} Fehler" if counts["errors"] > before["errors"] else ""))
        if not dry_run and not backup_runs.is_cancelled(run_id) and job.get("keep_days"):
            log.line("")
            log.line(f"── Aufräumen: Versionsordner älter als {job['keep_days']} Tage")
            statuses.append(prune_versions(root, int(job["keep_days"]), env, log, run_id, counts))
        final = backup_runs.worst(statuses) if statuses else "failed"
        if backup_runs.is_cancelled(run_id):
            final = "cancelled"
            log.line("[abgebrochen]")
    except FileBackupError as exc:
        final, error = "failed", str(exc)
        log.line(f"FEHLER   {exc}")
    except Exception as exc:  # noqa: BLE001 - der Lauf muss immer einen Endzustand bekommen
        final, error = "failed", f"Unerwarteter Fehler: {type(exc).__name__}: {exc}"
        log.line(f"FEHLER   {error}")
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    log.line("")
    log.line(f"Ergebnis: {backup_runs.STATUS_LABELS.get(final, final)} — {summary_text(counts, dry_run)}")
    log.close()
    if final != "success" and not error:
        error = f"{counts['errors']} Fehler im Log" if counts["errors"] else None
    backup_runs.finish(run_id, final, summary={**counts, "dry_run": dry_run}, error=error)


def summary_text(counts: dict, dry_run: bool = False) -> str:
    if dry_run:
        return f"{counts.get('planned', 0)} Änderungen geplant (Probelauf)"
    parts = [f"{counts.get('copied', 0)} kopiert", f"{counts.get('versioned', 0)} in Versionen",
             f"{counts.get('deleted', 0)} gelöscht"]
    if counts.get("pruned"):
        parts.append(f"{counts['pruned']} alte Versionsordner entfernt")
    if counts.get("errors"):
        parts.append(f"{counts['errors']} Fehler")
    return ", ".join(parts)


def start_run(job_id: int, trigger: str, actor: Optional[str] = None, dry_run: bool = False,
              background: bool = True) -> Optional[int]:
    """Lauf anlegen und starten. `None`, wenn der Job noch läuft."""
    job = models.get_file_backup_job(job_id)
    if not job:
        return None
    if backup_runs.active("file", job_id):
        return None
    entry = models.get_entry(job["entry_id"]) or {}
    share = models.get_backup_share(job["share_id"]) if job.get("share_id") else None
    run_id = backup_runs.create("file", job["name"], trigger, actor, job_id=job_id, dry_run=1 if dry_run else 0,
                                target=f"{entry.get('name', '?')} → {share['label'] if share else '?'}")
    if not dry_run:
        models.update_file_backup_job(job_id, last_run_id=run_id)
    if background:
        backup_runs.submit(execute, run_id, job_id, dry_run)
    else:
        execute(run_id, job_id, dry_run)
    return run_id


def run_scheduled(job_id: int) -> None:
    """Vom Scheduler (Cron des Jobs). Läuft synchron im Scheduler-Thread."""
    job = models.get_file_backup_job(job_id)
    if not job or not job["enabled"]:
        return
    if backup_runs.active("file", job_id):
        from app import audit
        audit.log("backup", "datei_backup_uebersprungen", job=job["name"], grund="vorheriger Lauf aktiv")
        return
    start_run(job_id, "schedule", background=False)


# --- Verbindung testen -------------------------------------------------------------------

def _probe(argv: list[str], env: dict) -> tuple[bool, str]:
    try:
        result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=TEST_TIMEOUT_SECONDS)
    except FileNotFoundError:
        return False, "rclone ist nicht installiert."
    except subprocess.TimeoutExpired:
        return False, f"keine Antwort in {TEST_TIMEOUT_SECONDS} Sekunden"
    if result.returncode == 0:
        return True, result.stdout
    lines = [ln for ln in (result.stderr or result.stdout).splitlines() if ln.strip()]
    messages = []
    for ln in lines[-4:]:
        try:
            messages.append(str(json.loads(ln).get("msg") or ln))
        except (ValueError, AttributeError):
            messages.append(ln)
    return False, " · ".join(messages)[-600:] or f"Code {result.returncode}"


def test_share(share: dict) -> tuple[bool, str]:
    """Share erreichbar und beschreibbar? Legt den Basisordner an (falls nötig) und listet ihn."""
    if share["kind"] == "nfs" and not os.path.isdir(share.get("local_path") or ""):
        return False, f"{share.get('local_path') or '(kein Pfad)'} gibt es im Container nicht — Volume eingehängt?"
    tmp = Path(tempfile.mkdtemp(prefix="domainhub-rclone-"))
    try:
        env = base_env(tmp)
        try:
            dst_env, _ = share_env(share)
        except FileBackupError as exc:
            return False, str(exc)
        env.update(dst_env)
        root = share_root(share)
        ok, out = _probe([rclone_bin(), "mkdir", root, "--use-json-log"], env)
        if not ok:
            return False, out
        ok, out = _probe([rclone_bin(), "lsjson", root, "--max-depth", "1", "--use-json-log"], env)
        if not ok:
            return False, out
        try:
            count = len(json.loads(out or "[]"))
        except ValueError:
            count = 0
        return True, f"erreichbar, {root} enthält {count} Einträge"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_source(job: dict) -> tuple[bool, str]:
    """Anmeldung per SFTP und Lesbarkeit jedes Quellpfads prüfen."""
    entry = models.get_entry(job["entry_id"])
    credential = models.get_ansible_credential(job["credential_id"]) if job.get("credential_id") else None
    if not entry or not credential:
        return False, "Maschine oder Zugangsdaten fehlen."
    tmp = Path(tempfile.mkdtemp(prefix="domainhub-rclone-"))
    os.chmod(tmp, 0o700)
    try:
        env = base_env(tmp)
        try:
            src_env, _ = source_env(job, entry, credential, tmp)
        except FileBackupError as exc:
            return False, str(exc)
        env.update(src_env)
        results = []
        ok_all = True
        for path in job["paths"]:
            ok, out = _probe([rclone_bin(), "lsjson", f"{SRC}:{path}", "--max-depth", "1", "--use-json-log"], env)
            if ok:
                try:
                    count = len(json.loads(out or "[]"))
                except ValueError:
                    count = 0
                results.append(f"{path}: lesbar ({count} Einträge)")
            else:
                ok_all = False
                results.append(f"{path}: {out}")
        return ok_all, " · ".join(results)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --- Anzeige -----------------------------------------------------------------------------

def share_location(share: dict) -> str:
    if share["kind"] == "smb":
        return f"//{share['host']}/{share['share'].strip('/')}" + (f"/{clean_dir(share['base_dir'])}" if share.get("base_dir") else "")
    where = f"{share['host']}:{share['share']}" if share.get("host") else "NFS"
    return f"{where} → {share.get('local_path') or '?'}" + (f"/{clean_dir(share['base_dir'])}" if share.get("base_dir") else "")


def compose_snippet(share: dict) -> str:
    """Docker-Compose-Ergänzung, mit der Docker das NFS-Share in den Container hängt."""
    name = "backup_" + (clean_dir(share.get("label") or "nfs").replace("/", "_").replace("-", "_").lower() or "nfs")
    export = share.get("share") or "/export/pfad"
    return (f"services:\n  homelab-hub:\n    volumes:\n      - {name}:{share.get('local_path') or '/mnt/backup'}\n\n"
            f"volumes:\n  {name}:\n    driver: local\n    driver_opts:\n      type: nfs\n"
            f"      o: \"addr={share.get('host') or 'nas.example'},rw,nfsvers=4.1\"\n      device: \":{export}\"\n")


def overview(next_run: Optional[Callable[[int], Optional[datetime]]] = None) -> dict:
    entries = {e["id"]: e for e in models.list_entries("host")}
    shares = {s["id"]: s for s in models.list_backup_shares()}
    credentials = {c["id"]: c for c in models.list_ansible_credentials()}
    jobs = []
    for job in models.list_file_backup_jobs():
        last = models.get_backup_run(job["last_run_id"]) if job.get("last_run_id") else None
        running = backup_runs.active("file", job["id"])
        jobs.append({**job, "entry": entries.get(job["entry_id"]), "share": shares.get(job["share_id"]),
                     "credential": credentials.get(job["credential_id"]), "last": last, "running": running,
                     "next_run": next_run(job["id"]) if next_run and job["enabled"] else None})
    return {"jobs": jobs, "shares": list(shares.values()), "rclone": available()}
