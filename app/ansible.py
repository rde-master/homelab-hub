"""Eigene Ansible-Integration: Playbooks liegen in der GitLab-Instanz, das
Inventar sind die Maschinen-Einträge von Homelab Hub, die Zugangsdaten kommen
aus dem Zugangsdaten-Speicher (verschlüsselt, siehe settings.encrypt_secret).

Gestartet wird nie automatisch aus dem Abgleich heraus — nur per Klick im
Dashboard oder über einen ausdrücklich angelegten Zeitplan.

Sicherheitsgrenzen:
- Das Inventar eines Laufs enthält **nur die gewählten Maschinen**; ein
  Playbook kann nichts anderes erreichen, auch nicht mit `hosts: all`.
- Passwörter wandern weder in die Kommandozeile noch in die Umgebung,
  sondern in eine 0600-Datei (`--extra-vars @datei`), die nach dem Lauf
  gelöscht wird; aus der gespeicherten Ausgabe werden sie zusätzlich
  geschwärzt.
- Der GitLab-Token geht per `GIT_CONFIG_*`-Umgebung an git, nicht per
  Argument (sonst in `ps` sichtbar).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import yaml
from apscheduler.triggers.cron import CronTrigger

from app import audit, models, notify, progress, settings

RUN_TIMEOUT_SECONDS = 3600
GIT_TIMEOUT_SECONDS = 180
MAX_OUTPUT_BYTES = 2_000_000
FINISHED = {"success", "failed"}
_SKIP_DIRS = {".git", "roles", "group_vars", "host_vars", "collections", "molecule", "templates", "files",
              "vars", "defaults", "handlers", "meta", "tasks", ".gitlab", ".github"}

_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ansible")
_repo_locks: dict[int, threading.Lock] = {}
_repo_locks_guard = threading.Lock()


class AnsibleError(Exception):
    """Ein Schritt (git, Playbook-Auswahl, Start) ist fehlgeschlagen."""


# --- GitLab-Checkout ----------------------------------------------------------

def work_dir() -> Path:
    db = models.db_path()
    base = Path(tempfile.gettempdir()) / "Homelab Hub" if db == ":memory:" else Path(db).parent
    return base / "ansible"


def repo_dir(repo_id: int) -> Path:
    return work_dir() / "repos" / str(repo_id)


def ansible_env(**extra: str) -> dict:
    """Umgebung für ansible/ansible-playbook: ohne SECRET_KEY, mit beschreibbarem
    Ansible-Verzeichnis. Im Container läuft der Hub als Benutzer `app`, `HOME` kann
    aber noch auf /root zeigen — dann scheitert Ansible schon am Anlegen von
    ~/.ansible/tmp. ANSIBLE_HOME (Collections, SSH-ControlPath) liegt deshalb im
    Datenordner, die lokalen Temp-Dateien im System-Temp."""
    env = {k: v for k, v in os.environ.items() if k != "SECRET_KEY"}
    home = work_dir() / "home"
    try:
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        home = Path(tempfile.gettempdir()) / f"homelab-hub-ansible-{os.getuid()}"
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
    local_tmp = Path(tempfile.gettempdir()) / f"homelab-hub-ansible-tmp-{os.getuid()}"
    local_tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not os.access(env.get("HOME") or "/nonexistent", os.W_OK):
        env["HOME"] = str(home)   # auch ssh (known_hosts, ~/.ssh) braucht ein beschreibbares Zuhause
    env.update(ANSIBLE_HOME=str(home), ANSIBLE_LOCAL_TEMP=str(local_tmp), **extra)
    return env


def project_path_error(project: str) -> Optional[str]:
    """Der Projektpfad ist `gruppe/projekt` — keine Datei und keine URL."""
    project = project.strip().strip("/")
    if "://" in project:
        return "Als Projektpfad nur „gruppe/projekt“ eintragen, nicht die ganze Adresse."
    if ".git/" in project or project.lower().endswith((".yml", ".yaml")) or project.count("/") < 1:
        return ("Der Projektpfad muss „gruppe/projekt“ lauten (z. B. ansible/playbooks) — ohne Dateinamen; "
                "das Playbook wird später ausgewählt.")
    return None


def clone_url(repo: dict) -> str:
    project = repo["project"].strip().strip("/")
    if project.endswith(".git"):
        project = project[:-4]
    return f"{repo['url'].rstrip('/')}/{project}.git"


def _git_env(repo: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in {"SECRET_KEY"}}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="true", LC_ALL="C")
    if not repo["verify_tls"]:
        env["GIT_SSL_NO_VERIFY"] = "1"
    if repo.get("secret"):
        token = settings.decrypt_for(repo["secret"], AnsibleError, repo.get("label") or "Playbook-Quelle")
        basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    return env


def _git(args: list[str], cwd: Path, env: dict, redact: list[str]) -> str:
    try:
        done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
                              timeout=GIT_TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise AnsibleError("git ist nicht installiert.") from exc
    except subprocess.TimeoutExpired as exc:
        raise AnsibleError("git antwortet nicht (Zeitüberschreitung).") from exc
    if done.returncode != 0:
        message = (done.stderr or done.stdout).strip()
        for secret in redact:
            message = message.replace(secret, "***")
        if args[0] == "push":
            _push_error(message)
        if "/users/sign_in" in message or "Authentication failed" in message or "HTTP Basic: Access denied" in message:
            raise AnsibleError(
                "GitLab verlangt eine Anmeldung: Der Access-Token fehlt oder ist ungültig, hat kein "
                "Leserecht (read_repository) — oder der Projektpfad stimmt nicht (GitLab antwortet bei "
                "unbekannten Projekten genauso).")
        if "not found" in message.lower() and "repository" in message.lower():
            raise AnsibleError("Das Projekt wurde nicht gefunden — Projektpfad und Branch prüfen.")
        raise AnsibleError(f"git {args[0]}: {message[-500:] or 'Fehler'}")
    return done.stdout.strip()


def _push_error(message: str) -> None:
    """Verständliche Meldung, wenn GitLab einen Push ablehnt."""
    lower = message.lower()
    if "protected branch" in lower:
        raise AnsibleError("Der Branch ist in GitLab geschützt: Der Token darf dort nicht direkt pushen "
                           "(Settings → Repository → Protected branches).")
    if ("not allowed to push" in lower or "403" in message or "access denied" in lower
            or "authentication failed" in lower or "/users/sign_in" in message or "denied" in lower):
        raise AnsibleError("GitLab lehnt das Speichern ab: Der Access-Token braucht Schreibrecht "
                           "(write_repository, Rolle mindestens Developer). Deploy-Tokens müssen "
                           "„write_repository“ haben.")
    if "rejected" in lower or "fetch first" in lower or "non-fast-forward" in lower:
        raise AnsibleError("Der Branch wurde in GitLab inzwischen geändert — bitte erneut speichern.")


def _lock_for(repo_id: int) -> threading.Lock:
    with _repo_locks_guard:
        return _repo_locks.setdefault(repo_id, threading.Lock())


def sync_repo(repo: dict) -> str:
    """Holt den aktuellen Stand des Branches und gibt den Commit zurück.
    Die URL steht nicht im Checkout, Änderungen an der Verbindung wirken also
    sofort. Lokale Änderungen im Checkout werden verworfen."""
    target = repo_dir(repo["id"])
    redact = []
    if repo.get("secret"):
        redact = [settings.decrypt_for(repo["secret"], AnsibleError, repo.get("label") or "Playbook-Quelle")]
    with _lock_for(repo["id"]):
        return _sync_locked(repo, target, _git_env(repo), redact)


def _redact(repo: dict) -> list[str]:
    return [settings.decrypt_for(repo["secret"], AnsibleError, repo.get("label") or "Playbook-Quelle")] if repo.get("secret") else []


def _sync_locked(repo: dict, target: Path, env: dict, redact: list[str]) -> str:
    target.mkdir(parents=True, exist_ok=True)
    if not (target / ".git").exists():
        _git(["init", "-q"], target, env, redact)
    progress.phase(f"Playbook-Quelle „{repo['label']}“ abrufen", f"Zweig {repo['branch']}")
    with progress.step("git fetch — wartet auf den Git-Server"):
        _git(["fetch", "-q", "--depth", "1", clone_url(repo), repo["branch"]], target, env, redact)
    progress.phase(f"Playbook-Quelle „{repo['label']}“: Arbeitskopie auf den abgerufenen Stand setzen")
    _git(["reset", "-q", "--hard", "FETCH_HEAD"], target, env, redact)
    _git(["clean", "-qfdx"], target, env, redact)
    return _git(["rev-parse", "--short=12", "HEAD"], target, env, redact)


def current_commit(repo_id: int) -> Optional[str]:
    target = repo_dir(repo_id)
    if not (target / ".git").exists():
        return None
    try:
        return _git(["rev-parse", "--short=12", "HEAD"], target, dict(os.environ), [])
    except AnsibleError:
        return None


# --- Playbooks ------------------------------------------------------------------

def list_playbooks(root: Path) -> list[str]:
    """Relative Pfade aller YAML-Dateien, die wie ein Playbook aussehen
    (Liste mit mindestens einem Play: `hosts` oder `import_playbook`)."""
    found = []
    if not root.is_dir():
        return found
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for name in sorted(files):
            if not name.endswith((".yml", ".yaml")):
                continue
            path = Path(current) / name
            try:
                if path.stat().st_size > 1_000_000:
                    continue
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, yaml.YAMLError):
                continue
            if isinstance(data, list) and any(isinstance(p, dict) and ("hosts" in p or "import_playbook" in p)
                                              for p in data):
                found.append(path.relative_to(root).as_posix())
    return found


def resolve_playbook(root: Path, playbook: str) -> Path:
    path = (root / playbook).resolve()
    if root.resolve() not in path.parents or not path.is_file():
        raise AnsibleError(f"Playbook „{playbook}“ gibt es im Repository nicht.")
    return path


# --- Playbooks anlegen und bearbeiten ------------------------------------------------
# Gespeichert wird als Commit auf dem Branch der Quelle und per git push nach
# GitLab — der Token braucht dafür write_repository. Vor jedem Speichern wird
# der aktuelle Stand geholt; hat sich die Datei seit dem Öffnen im Editor
# geändert (Prüfsumme), wird nicht überschrieben.

MAX_PLAYBOOK_BYTES = 512_000
COMMIT_EMAIL = "homelab-hub@noreply.invalid"
_PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")

PLAYBOOK_TEMPLATE = """---
- name: Neues Playbook
  hosts: all
  become: true
  gather_facts: true

  tasks:
    - name: Verbindung prüfen
      ansible.builtin.ping:
"""


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_content(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text if text.endswith("\n") else text + "\n"


def playbook_path_error(path: str) -> Optional[str]:
    """Pfad relativ zum Repository, z.B. `playbooks/update.yml`."""
    if not path:
        return "Bitte einen Dateinamen angeben, z. B. playbooks/update.yml."
    if not path.endswith((".yml", ".yaml")):
        return "Der Dateiname muss auf .yml oder .yaml enden."
    if len(path) > 200 or not _PATH_RE.match(path) or ".." in path.split("/"):
        return ("Nur Buchstaben, Ziffern, „-“, „_“ und „.“, Ordner mit „/“ getrennt — "
                "ohne führenden Schrägstrich, „..“ oder versteckte Ordner.")
    if any(part in _SKIP_DIRS for part in path.split("/")[:-1]):
        return "In diesem Ordner (z. B. roles/, tasks/, group_vars/) werden keine Playbooks gesucht."
    return None


def playbook_content_error(text: str) -> Optional[str]:
    if len(text.encode("utf-8")) > MAX_PLAYBOOK_BYTES:
        return "Das Playbook ist zu groß (höchstens 500 KB)."
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (Zeile {mark.line + 1}, Spalte {mark.column + 1})" if mark else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        return f"Kein gültiges YAML{where}: {problem}"
    if not isinstance(data, list) or not any(isinstance(p, dict) and ("hosts" in p or "import_playbook" in p)
                                             for p in data):
        return "Ein Playbook ist eine Liste von Plays mit „hosts:“ (oder „import_playbook:“)."
    return None


def playbook_summary(root: Path, path: str) -> dict:
    """Plays (Name, Hosts) und Größe einer Playbook-Datei für die Übersicht."""
    file = root / path
    info: dict = {"path": path, "plays": [], "size": None, "modified": None}
    try:
        info["size"] = file.stat().st_size
        data = yaml.safe_load(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return info
    for play in data if isinstance(data, list) else []:
        if not isinstance(play, dict):
            continue
        if "import_playbook" in play:
            info["plays"].append({"name": play.get("name"), "hosts": None, "import": str(play["import_playbook"])})
        else:
            hosts = play.get("hosts")
            info["plays"].append({"name": play.get("name"),
                                  "hosts": ", ".join(map(str, hosts)) if isinstance(hosts, list) else str(hosts),
                                  "roles": len(play.get("roles") or []), "tasks": len(play.get("tasks") or [])})
    return info


def read_playbook(repo: dict, path: str) -> str:
    error = playbook_path_error(path)
    if error:
        raise AnsibleError(error)
    file = resolve_playbook(repo_dir(repo["id"]), path)
    return file.read_text(encoding="utf-8")


def _commit_and_push(repo: dict, target: Path, env: dict, redact: list[str], message: str, author: str) -> str:
    _git(["-c", f"user.name={author} (Homelab Hub)", "-c", f"user.email={COMMIT_EMAIL}",
          "commit", "-q", "-m", message], target, env, redact)
    try:
        _git(["push", "-q", clone_url(repo), f"HEAD:refs/heads/{repo['branch']}"], target, env, redact)
    except AnsibleError:
        try:  # lokalen Commit verwerfen, damit der Checkout wieder GitLab entspricht
            _sync_locked(repo, target, env, redact)
        except AnsibleError:
            pass
        raise
    return _git(["rev-parse", "--short=12", "HEAD"], target, env, redact)


def save_playbook(repo: dict, path: str, content: str, *, author: str, message: str = "",
                  base_hash: Optional[str] = None, create: bool = False) -> str:
    """Neues Playbook anlegen (`create`) oder ein bestehendes überschreiben —
    als Commit, der sofort nach GitLab gepusht wird. Gibt den Commit zurück."""
    error = playbook_path_error(path) or playbook_content_error(content)
    if error:
        raise AnsibleError(error)
    content = normalize_content(content)
    target = repo_dir(repo["id"])
    redact = _redact(repo)
    env = _git_env(repo)
    with _lock_for(repo["id"]):
        _sync_locked(repo, target, env, redact)
        file = target / path
        if create and file.exists():
            raise AnsibleError(f"„{path}“ gibt es im Repository schon — bitte einen anderen Namen wählen.")
        if not create:
            if not file.is_file():
                raise AnsibleError(f"„{path}“ wurde in GitLab inzwischen gelöscht oder umbenannt.")
            current = file.read_text(encoding="utf-8")
            if base_hash and content_hash(current) != base_hash:
                raise AnsibleError("Das Playbook wurde in GitLab geändert, seit es hier geöffnet wurde. "
                                   "Deine Fassung steht unten noch im Editor — bitte neu laden und die "
                                   "Änderungen übernehmen.")
            if current == content:
                return _git(["rev-parse", "--short=12", "HEAD"], target, env, redact)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
        _git(["add", "--", path], target, env, redact)
        default = f"{'Playbook anlegen' if create else 'Playbook ändern'}: {path}"
        return _commit_and_push(repo, target, env, redact, message.strip() or default, author)


def delete_playbook(repo: dict, path: str, *, author: str, message: str = "") -> str:
    error = playbook_path_error(path)
    if error:
        raise AnsibleError(error)
    target = repo_dir(repo["id"])
    redact = _redact(repo)
    env = _git_env(repo)
    with _lock_for(repo["id"]):
        _sync_locked(repo, target, env, redact)
        if not (target / path).is_file():
            raise AnsibleError(f"„{path}“ gibt es im Repository nicht mehr.")
        _git(["rm", "-q", "--", path], target, env, redact)
        return _commit_and_push(repo, target, env, redact, message.strip() or f"Playbook löschen: {path}", author)


def syntax_check(repo: dict, path: str, content: str) -> tuple[bool, str]:
    """`ansible-playbook --syntax-check` auf den Editor-Inhalt, ohne zu
    speichern. Die Datei liegt dafür kurz neben dem Ziel (relative Pfade zu
    Rollen und Includes stimmen so)."""
    error = playbook_path_error(path) or playbook_content_error(content)
    if error:
        return False, error
    target = repo_dir(repo["id"])
    with _lock_for(repo["id"]):
        if not (target / ".git").exists():
            _sync_locked(repo, target, _git_env(repo), _redact(repo))
        folder = (target / path).parent
        folder.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".hub-check-", suffix=".yml", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(normalize_content(content))
            env = ansible_env(ANSIBLE_NOCOLOR="1", ANSIBLE_FORCE_COLOR="0", ANSIBLE_RETRY_FILES_ENABLED="False")
            try:
                done = subprocess.run([os.environ.get("ANSIBLE_PLAYBOOK_BIN", "ansible-playbook"), "--syntax-check",
                                       "-i", "localhost,", temp], cwd=folder, env=env, capture_output=True,
                                      text=True, timeout=120, stdin=subprocess.DEVNULL)
            except FileNotFoundError:
                return False, "ansible-playbook ist nicht installiert."
            except subprocess.TimeoutExpired:
                return False, "Syntaxprüfung abgebrochen (Zeitüberschreitung)."
        finally:
            Path(temp).unlink(missing_ok=True)
    output = (done.stdout + "\n" + done.stderr).replace(temp, path).strip()
    output = "\n".join(line for line in output.splitlines()
                       if "provided hosts list is empty" not in line and line.strip() not in ("", f"playbook: {path}"))
    return done.returncode == 0, output or "Syntax in Ordnung."


# --- Eingebaute Playbooks ------------------------------------------------------------
# Liegen in app/playbooks und brauchen kein Repository (z.B. das Pi-hole-Update).
# Im Lauf steht `builtin:<datei>` als Playbook.

BUILTIN_PREFIX = "builtin:"
BUILTIN_LABEL = "Homelab Hub (eingebaut)"


def builtin_dir() -> Path:
    return Path(__file__).resolve().parent / "playbooks"


def is_builtin(playbook: str) -> bool:
    return playbook.startswith(BUILTIN_PREFIX)


def resolve_builtin(playbook: str) -> Path:
    name = playbook[len(BUILTIN_PREFIX):]
    path = (builtin_dir() / name).resolve()
    if path.parent != builtin_dir() or path.suffix not in (".yml", ".yaml") or not path.is_file():
        raise AnsibleError(f"Eingebautes Playbook nicht gefunden: {name}")
    return path


# --- Zugangsdaten → Verbindungsvariablen -------------------------------------------
# Art `password`: Benutzer + Passwort. Art `ssh_key`: Benutzer + privater
# Schlüssel (OpenSSH-Format, ohne Passphrase; `secret` verschlüsselt,
# `public_key` lesbar). Become über sudo oder su (Debian ohne sudo: su mit
# root-Passwort als Become-Passwort).

CREDENTIAL_KINDS = {"password": "Benutzer / Passwort", "ssh_key": "SSH-Schlüssel"}
BECOME_METHODS = {"sudo": "sudo", "su": "su (root-Passwort)"}


def generate_keypair(comment: str = "homelab-hub") -> tuple[str, str]:
    """Neues Ed25519-Schlüsselpaar (privat, öffentlich) im OpenSSH-Format."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    return private, f"{public} {comment}".strip()


def public_key_for(private_key: str, comment: str = "homelab-hub") -> str:
    """Öffentlichen Schlüssel aus einem eingefügten privaten bestimmen (prüft dabei das Format)."""
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    text = private_key.strip().replace("\r\n", "\n") + "\n"
    try:
        if "OPENSSH PRIVATE KEY" in text:
            key = serialization.load_ssh_private_key(text.encode(), password=None)
        else:
            key = serialization.load_pem_private_key(text.encode(), password=None)
    except TypeError as exc:
        raise AnsibleError("Schlüssel mit Passphrase werden nicht unterstützt — bitte ohne Passphrase exportieren.") from exc
    except UnsupportedAlgorithm as exc:  # OpenSSH-Schlüssel mit Passphrase (bcrypt-KDF)
        raise AnsibleError("Schlüssel mit Passphrase werden nicht unterstützt — bitte ohne Passphrase exportieren.") from exc
    except Exception as exc:  # noqa: BLE001 — unbekanntes Format
        raise AnsibleError("Das ist kein lesbarer privater SSH-Schlüssel (OpenSSH- oder PEM-Format).") from exc
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    return f"{public} {comment}".strip()


def connection_vars(credential: dict, tmp: Path) -> tuple[dict, list[str], bool]:
    """Ansible-Variablen für die Anmeldung, die zu schwärzenden Geheimnisse
    und ob Become aktiv ist. Ein privater Schlüssel landet als 0600-Datei in `tmp`."""
    try:
        secret = settings.decrypt_secret(credential["secret"])
        become = settings.decrypt_secret(credential["become_secret"]) if credential.get("become_secret") else ""
    except ValueError as exc:
        raise AnsibleError(str(exc)) from exc
    variables: dict = {"ansible_user": credential["username"]}
    secrets = [x for x in (become,) if x]
    if credential.get("kind") == "ssh_key":
        keyfile = tmp / "id_key"
        fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(secret.strip() + "\n")
        variables["ansible_ssh_private_key_file"] = str(keyfile)
        secrets += [line for line in secret.splitlines() if len(line) > 20]
    else:
        variables["ansible_password"] = secret
        secrets.append(secret)
    method = credential.get("become_method") or "sudo"
    if method != "sudo":
        variables["ansible_become_method"] = method
    if become:
        variables["ansible_become_password"] = become
    return variables, secrets, bool(become) or method == "su"


# --- Inventar ---------------------------------------------------------------------

def entry_host(entry: dict) -> dict:
    try:
        opts = json.loads(entry.get("options") or "{}") or {}
    except ValueError:
        opts = {}
    return {
        "name": entry["name"],
        "address": entry.get("target_address") or entry["name"],
        "docker": bool(opts.get("docker_connection_id")),
        "proxmox_node": opts.get("proxmox_node"),
    }


def _group_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", str(text))


ALL_GROUP = "homelab_hub"
# Gruppenname vor der Umbenennung des Projekts — als Alias erhalten, damit
# vorhandene Playbooks mit `hosts: domainhub` weiter laufen.
LEGACY_GROUPS = ("domainhub",)


def build_inventory(hosts: list[dict]) -> str:
    """INI-Inventar: Gruppen `homelab_hub` (alle, Alias `domainhub`),
    `docker`, `proxmox_<node>`. Gruppennamen dürfen nur Buchstaben, Ziffern
    und Unterstriche enthalten — sonst verwirft Ansible das ganze Inventar."""
    groups: dict[str, list[str]] = {ALL_GROUP: []}
    lines = []
    for host in hosts:
        groups[ALL_GROUP].append(host["name"])
        if host.get("docker"):
            groups.setdefault("docker", []).append(host["name"])
        if host.get("proxmox_node"):
            groups.setdefault("proxmox_" + _group_name(host["proxmox_node"]), []).append(host["name"])
    for host in hosts:
        lines.append(f"{host['name']} ansible_host={host['address']}")
    for group, members in groups.items():
        lines += ["", f"[{group}]", *members]
    for legacy in LEGACY_GROUPS:
        lines += ["", f"[{legacy}:children]", ALL_GROUP]
    return "\n".join(lines) + "\n"


# --- Zeitplan-Ausdrücke --------------------------------------------------------------

def validate_cron(expression: str) -> Optional[str]:
    try:
        CronTrigger.from_crontab(expression.strip())
    except (ValueError, KeyError) as exc:
        return f"Ungültiger Cron-Ausdruck (Minute Stunde Tag Monat Wochentag): {exc}"
    return None


# --- Ausführung ----------------------------------------------------------------------

def submit(run_id: int) -> None:
    _executor.submit(execute_run, run_id)


def create_run(*, repo: Optional[dict], playbook: str, credential: dict, hosts: list[dict], check_mode: bool,
               trigger: str, actor: Optional[str] = None, schedule_id: Optional[int] = None,
               extra_vars: Optional[dict] = None) -> int:
    """`repo` ist bei eingebauten Playbooks (`builtin:…`) `None`. `extra_vars`
    gehen zusätzlich an das Playbook; sie werden verschlüsselt gespeichert
    und in der Ausgabe geschwärzt (z.B. Tokens)."""
    return models.create_ansible_run(
        repo_id=repo["id"] if repo else None, repo_label=repo["label"] if repo else BUILTIN_LABEL, playbook=playbook,
        credential_id=credential["id"], credential_label=credential["label"],
        hosts=json.dumps(hosts), check_mode=1 if check_mode else 0, trigger=trigger,
        schedule_id=schedule_id, actor=actor, status="queued", output="",
        extra_vars=settings.encrypt_secret(json.dumps(extra_vars)) if extra_vars else None)


def run_extra_vars(run: dict) -> dict:
    if not run.get("extra_vars"):
        return {}
    try:
        return json.loads(settings.decrypt_secret(run["extra_vars"]))
    except (ValueError, TypeError):
        return {}


class _OutputBuffer:
    """Schreibt Ausgabe gebündelt in die Datenbank und schwärzt Geheimnisse."""

    def __init__(self, run_id: int, secrets: list[str]):
        self.run_id = run_id
        self.secrets = [s for s in secrets if s]
        self.pending: list[str] = []
        self.size = 0
        self.total = 0
        self.truncated = False
        self.last_flush = time.monotonic()

    def add(self, text: str) -> None:
        for secret in self.secrets:
            text = text.replace(secret, "***")
        if self.total >= MAX_OUTPUT_BYTES:
            if not self.truncated:
                self.truncated = True
                self.pending.append("\n[Ausgabe gekürzt — Grenze erreicht]\n")
        else:
            self.total += len(text)
            self.pending.append(text)
        self.size += len(text)
        if self.size > 8000 or time.monotonic() - self.last_flush > 1.0:
            self.flush()

    def flush(self) -> None:
        if self.pending:
            models.append_ansible_output(self.run_id, "".join(self.pending))
        self.pending, self.size, self.last_flush = [], 0, time.monotonic()


def execute_run(run_id: int) -> None:
    run = models.get_ansible_run(run_id)
    if not run:
        return
    models.update_ansible_run(run_id, status="running")
    buffer = _OutputBuffer(run_id, [])
    exit_code: Optional[int] = None
    status = "failed"
    tmp: Optional[Path] = None
    try:
        repo = models.get_ansible_repo(run["repo_id"]) if run["repo_id"] else None
        credential = models.get_ansible_credential(run["credential_id"]) if run["credential_id"] else None
        builtin = is_builtin(run["playbook"])
        if not repo and not builtin:
            raise AnsibleError("Das Playbook-Repository wurde gelöscht.")
        if not credential:
            raise AnsibleError("Die Zugangsdaten wurden gelöscht.")
        hosts = json.loads(run["hosts"])
        if not hosts:
            raise AnsibleError("Keine Maschine ausgewählt.")

        if builtin:
            commit = "eingebaut"
            playbook_path = resolve_builtin(run["playbook"])
        else:
            commit = sync_repo(repo)
            models.update_ansible_run(run_id, commit_id=commit)
            playbook_path = resolve_playbook(repo_dir(repo["id"]), run["playbook"])

        tmp = Path(tempfile.mkdtemp(prefix="domainhub-ansible-"))
        os.chmod(tmp, 0o700)
        login, login_secrets, _ = connection_vars(credential, tmp)
        extra = run_extra_vars(run)
        secrets = [str(v) for k, v in extra.items() if isinstance(v, str) and len(v) >= 8
                   and any(w in k for w in ("token", "secret", "password"))]
        buffer = _OutputBuffer(run_id, [*login_secrets, *secrets])

        inventory = tmp / "inventory.ini"
        inventory.write_text(build_inventory(hosts), encoding="utf-8")
        variables = {**extra, **login}
        varfile = tmp / "vars.json"
        fd = os.open(varfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(variables, handle)

        command = [os.environ.get("ANSIBLE_PLAYBOOK_BIN", "ansible-playbook"), "-i", str(inventory),
                   "--extra-vars", f"@{varfile}", str(playbook_path)]
        if run["check_mode"]:
            command += ["--check", "--diff"]
        env = ansible_env(ANSIBLE_HOST_KEY_CHECKING="False", ANSIBLE_NOCOLOR="1", ANSIBLE_FORCE_COLOR="0",
                   ANSIBLE_RETRY_FILES_ENABLED="False", PYTHONUNBUFFERED="1",
                   # Python auf dem Ziel selbst finden, ohne Warnung je Maschine im Protokoll.
                   ANSIBLE_PYTHON_INTERPRETER="auto_silent")

        buffer.add(f"$ ansible-playbook {run['playbook']}{' --check --diff' if run['check_mode'] else ''}"
                   f"  (Commit {commit}, {len(hosts)} Maschine{'n' if len(hosts) != 1 else ''})\n\n")
        try:
            proc = subprocess.Popen(command, cwd=playbook_path.parent, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    errors="replace", bufsize=1)
        except FileNotFoundError as exc:
            raise AnsibleError("ansible-playbook ist nicht installiert.") from exc
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(RUN_TIMEOUT_SECONDS, _kill)
        timer.start()
        try:
            for line in proc.stdout:
                buffer.add(line)
            exit_code = proc.wait()
        finally:
            timer.cancel()
        if timed_out.is_set():
            buffer.add(f"\n[Abbruch nach {RUN_TIMEOUT_SECONDS // 60} Minuten]\n")
        status = "success" if exit_code == 0 else "failed"
    except AnsibleError as exc:
        buffer.add(f"\n{exc}\n")
    except Exception as exc:  # der Lauf muss immer einen Endzustand bekommen
        buffer.add(f"\nUnerwarteter Fehler: {type(exc).__name__}: {exc}\n")
    finally:
        buffer.flush()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        models.update_ansible_run(run_id, status=status, exit_code=exit_code, finished_at=models.now())
        audit.log("ansible", "lauf_beendet", lauf=run_id, playbook=run["playbook"], status=status,
                  ausloeser=run["trigger"])
        notify.changed()


# --- Hardware-Fakten (ansible -m setup) ------------------------------------------------

FACTS_TIMEOUT_SECONDS = 180


# Rein lesend; jeder Teil darf fehlen (Werkzeug nicht installiert, kein root).
HARDWARE_SCRIPT = r"""
echo '##lspci'; if command -v lspci >/dev/null 2>&1; then lspci -mm -nn; else
  for d in /sys/bus/pci/devices/*; do [ -e "$d/class" ] && echo "SYS $(basename "$d") $(cat "$d/class") $(cat "$d/vendor") $(cat "$d/device")"; done; fi
echo '##lsusb'; lsusb 2>/dev/null
echo '##dmidecode'; dmidecode -t 17 2>/dev/null
echo '##nvidia'; nvidia-smi --query-gpu=name,memory.total,driver_version,temperature.gpu,utilization.gpu --format=csv,noheader,nounits 2>/dev/null
echo '##hwmon'; for h in /sys/class/hwmon/hwmon*; do n=$(cat "$h/name" 2>/dev/null); for t in "$h"/temp*_input; do
  [ -f "$t" ] && echo "$n|$(basename "$h")|$(cat "${t%_input}_label" 2>/dev/null)|$(cat "$t" 2>/dev/null)"; done; done
echo '##lsblk'; lsblk -J -d -o NAME,MODEL,SIZE,TYPE,TRAN,ROTA,SERIAL 2>/dev/null
echo '##end'
"""


def gather_facts(entry: dict, credential: dict) -> dict:
    """Liest per SSH die Ansible-Fakten einer Maschine (Modul `setup`) und
    dazu Hardware-Details, die `setup` nicht kennt (`HARDWARE_SCRIPT`:
    PCI-Geräte, RAM-Module, Temperaturen …). Gleiche Sicherheitsregeln wie
    bei Playbook-Läufen: Inventar nur mit dieser Maschine, Passwörter in
    einer 0600-Datei."""
    host = entry_host(entry)
    tmp = Path(tempfile.mkdtemp(prefix="domainhub-facts-"))
    try:
        os.chmod(tmp, 0o700)
        variables, secrets, become = connection_vars(credential, tmp)
        (tmp / "inventory.ini").write_text(build_inventory([host]), encoding="utf-8")
        fd = os.open(tmp / "vars.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(variables, handle)
        base = [os.environ.get("ANSIBLE_BIN", "ansible"), host["name"], "-i", str(tmp / "inventory.ini"),
                "--extra-vars", f"@{tmp / 'vars.json'}"] + (["--become"] if become else [])
        facts = reduce_facts(_adhoc(base + ["-m", "ansible.builtin.setup"], host["name"], secrets).get("ansible_facts") or {})
        try:
            extra = _adhoc(base + ["-m", "ansible.builtin.shell", "-a", HARDWARE_SCRIPT], host["name"], secrets)
            facts.update(parse_hardware(str(extra.get("stdout") or "")))
        except AnsibleError as exc:
            facts["extra_error"] = str(exc)
        return facts
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _adhoc(command: list[str], host: str, secrets: list[str]) -> dict:
    """Ein Ad-hoc-Aufruf; Ergebnis des Hosts aus dem Callback „minimal“
    („<host> | SUCCESS => {JSON}“ bzw. „CHANGED“/„UNREACHABLE!“/„FAILED!“)."""
    env = ansible_env(ANSIBLE_HOST_KEY_CHECKING="False", ANSIBLE_NOCOLOR="1", ANSIBLE_PYTHON_INTERPRETER="auto_silent",
               ANSIBLE_LOAD_CALLBACK_PLUGINS="1", ANSIBLE_STDOUT_CALLBACK="minimal")
    try:
        done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=FACTS_TIMEOUT_SECONDS,
                              stdin=subprocess.DEVNULL)
    except FileNotFoundError as exc:
        raise AnsibleError("ansible ist nicht installiert.") from exc
    except subprocess.TimeoutExpired as exc:
        raise AnsibleError(f"Keine Antwort nach {FACTS_TIMEOUT_SECONDS} Sekunden.") from exc

    def redact(text: str) -> str:
        for secret in secrets:
            text = text.replace(secret, "***")
        return text

    output = redact(done.stdout)
    first, _, rest = output.partition("\n")
    if first.rstrip().endswith(">>"):
        # Befehls-Module (shell/command): „<host> | CHANGED | rc=0 >>“, darunter die Ausgabe.
        rc = re.search(r"rc=(\d+)", first)
        if "FAILED" in first or "UNREACHABLE" in first or (rc and rc.group(1) != "0"):
            raise AnsibleError((rest.strip() or first)[-400:])
        return {"stdout": rest, "rc": int(rc.group(1)) if rc else 0}
    head, sep, payload = output.partition(" => ")
    try:
        task = json.loads(payload) if sep else None
    except ValueError:
        task = None
    if not isinstance(task, dict):
        message = redact((done.stderr or output).strip())
        raise AnsibleError(f"Ansible lieferte kein Ergebnis: {message[-400:] or 'leere Ausgabe'}")
    if not ("SUCCESS" in head or "CHANGED" in head) or task.get("unreachable") or task.get("failed"):
        raise AnsibleError(str(task.get("msg") or task.get("stderr") or "Maschine nicht erreichbar").strip()[:400])
    return task


# PCI-Klassen (erste zwei Stellen) → Bezeichnung; Bridges/SMBus u.ä. sind uninteressant.
PCI_CLASSES = {"03": "Grafik", "02": "Netzwerk", "01": "Speicher-Controller", "04": "Audio/Video",
               "0c03": "USB-Controller", "0d": "Funk (WLAN/Bluetooth)", "12": "Beschleuniger", "0b": "Prozessor"}
PCI_VENDORS = {"8086": "Intel", "10de": "NVIDIA", "1002": "AMD", "1022": "AMD", "10ec": "Realtek", "14e4": "Broadcom",
               "144d": "Samsung", "15b7": "Western Digital", "c0a9": "Micron/Crucial", "1987": "Phison", "1b4b": "Marvell",
               "1af4": "VirtIO (Red Hat)", "1b36": "QEMU", "15ad": "VMware", "1d6a": "Aquantia", "19e5": "Huawei",
               "1cc1": "ADATA", "126f": "Silicon Motion", "1c5c": "SK hynix", "8087": "Intel", "1344": "Micron/Crucial",
               "14c3": "MediaTek", "17cb": "Qualcomm", "168c": "Qualcomm Atheros", "1ed0": "Patriot/Maxio", "1e0f": "KIOXIA",
               "1e4b": "MAXIO", "1d97": "Shenzhen Longsys (Lexar)", "1bb1": "Seagate", "1c58": "HGST/WD"}


def pci_class(code: str) -> Optional[str]:
    code = code.lower().removeprefix("0x")
    return PCI_CLASSES.get(code[:4]) or PCI_CLASSES.get(code[:2])


def parse_hardware(text: str) -> dict:
    """Ausgabe von `HARDWARE_SCRIPT` → strukturierte Felder."""
    sections: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("##"):
            current = line[2:].strip()
            sections[current] = []
        elif current:
            sections[current].append(line)

    pci = []
    for line in sections.get("lspci", []):
        if line.startswith("SYS "):
            _, slot, cls, vendor, device = (line.split() + [""] * 5)[:5]
            category = pci_class(cls)
            if category:
                vid, did = vendor.lower().removeprefix("0x"), device.lower().removeprefix("0x")
                pci.append({"slot": slot, "category": category, "vendor": PCI_VENDORS.get(vid, vid),
                            "device": f"Gerät {did}", "ids": f"{vid}:{did}"})
            continue
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        if len(parts) < 4:
            continue
        code = re.search(r"\[([0-9a-f]{4})\]", parts[1])
        category = pci_class(code.group(1)) if code else None
        if not category:
            continue
        strip = lambda v: re.sub(r"\s*\[[0-9a-f]{4}\]$", "", v)
        pci.append({"slot": parts[0], "category": category, "vendor": strip(parts[2]), "device": strip(parts[3]),
                    "ids": ":".join(re.findall(r"\[([0-9a-f]{4})\]", parts[2] + parts[3])) or None})

    usb = []
    for line in sections.get("lsusb", []):
        match = re.match(r"Bus (\d+) Device (\d+): ID ([0-9a-f]{4}:[0-9a-f]{4})\s*(.*)", line)
        if match and "root hub" not in match.group(4).lower():
            usb.append({"id": match.group(3), "name": match.group(4).strip() or match.group(3)})

    modules, slots = [], 0
    block: dict[str, str] = {}
    for line in sections.get("dmidecode", []) + ["Memory Device"]:
        if line.startswith("Memory Device"):
            if block:
                slots += 1
                size = block.get("Size", "")
                if size and not size.startswith(("No Module", "Not Installed", "0")):
                    modules.append({"slot": block.get("Locator"), "size": size, "type": block.get("Type"),
                                    "speed": block.get("Configured Memory Speed") or block.get("Speed"),
                                    "manufacturer": block.get("Manufacturer"), "part": (block.get("Part Number") or "").strip() or None,
                                    "form": block.get("Form Factor")})
            block = {}
        elif ":" in line:
            key, _, value = line.strip().partition(":")
            value = value.strip()
            if value and value not in ("Unknown", "Not Specified", "None"):
                block[key.strip()] = value

    gpus = []
    for line in sections.get("nvidia", []):
        fields = [f.strip() for f in line.split(",")]
        if len(fields) >= 5 and fields[0]:
            gpus.append({"name": fields[0], "memory_mb": fields[1], "driver": fields[2], "temperature": fields[3],
                         "utilization": fields[4]})

    readings, chips = [], {}
    for line in sections.get("hwmon", []):
        parts = line.split("|")
        if len(parts) != 4:
            continue
        name, chip, label, value = parts
        try:
            celsius = int(value) / 1000
        except ValueError:
            continue
        if not 0 < celsius < 150 or (name == "coretemp" and label.startswith("Core ")):
            continue  # einzelne Kerne: der Wert „Package“ fasst sie zusammen
        chips.setdefault(name, [])
        if chip not in chips[name]:
            chips[name].append(chip)
        readings.append((name, chip, label, celsius))
    # Mehrere Chips gleichen Namens (z.B. drei NVMe-Laufwerke) durchnummerieren.
    temperatures = [{"sensor": name if len(chips[name]) == 1 else f"{name} {chips[name].index(chip) + 1}",
                     "label": label or name, "celsius": round(celsius, 1)} for name, chip, label, celsius in readings]

    drives = []
    try:
        for dev in json.loads("\n".join(sections.get("lsblk", [])) or "{}").get("blockdevices") or []:
            if dev.get("type") != "disk" or str(dev.get("name", "")).startswith(("zd", "loop", "ram", "nbd", "rbd")):
                continue
            drives.append({"name": dev.get("name"), "model": (dev.get("model") or "").strip() or None, "size": dev.get("size"),
                           "transport": dev.get("tran"), "rotational": str(dev.get("rota")) in ("1", "True", "true")})
    except ValueError:
        pass

    return {"pci": pci, "pci_unnamed": any(p["device"].startswith("Gerät ") for p in pci),
            "usb": usb, "memory_modules": modules, "memory_slots": slots or None, "gpus": gpus,
            "temperatures": temperatures[:16], "drives": drives}


def reduce_facts(facts: dict) -> dict:
    """Nur das, was die Hardware-Übersicht braucht — die vollständigen
    Fakten sind mehrere hundert KB groß."""
    def mb(value) -> Optional[int]:
        return int(value) if isinstance(value, (int, float)) else None

    disks = []
    for name, dev in sorted((facts.get("ansible_devices") or {}).items()):
        if name.startswith(("loop", "ram", "zram", "zd", "dm-", "sr", "fd", "nbd", "md", "rbd")) or not isinstance(dev, dict):
            continue
        disks.append({"name": name, "model": (dev.get("model") or "").strip() or None, "vendor": (dev.get("vendor") or "").strip() or None,
                      "size": dev.get("size"), "rotational": dev.get("rotational") == "1",
                      "removable": dev.get("removable") == "1", "partitions": len(dev.get("partitions") or {})})
    mounts = [{"mount": m.get("mount"), "fstype": m.get("fstype"), "size": m.get("size_total"), "free": m.get("size_available")}
              for m in facts.get("ansible_mounts") or []
              if m.get("size_total") and m.get("fstype") not in ("squashfs", "tmpfs", "overlay", "devtmpfs")]
    interfaces = []
    for name in facts.get("ansible_interfaces") or []:
        data = facts.get(f"ansible_{name.replace('-', '_').replace('.', '_')}") or {}
        if name == "lo" or not isinstance(data, dict) or name.startswith(("veth", "docker", "br-", "fwbr", "fwpr", "fwln", "tap")):
            continue
        ipv4 = data.get("ipv4") or {}
        interfaces.append({"name": name, "mac": (data.get("macaddress") or "").lower() or None, "type": data.get("type"),
                           "active": bool(data.get("active")), "speed": data.get("speed") if (data.get("speed") or 0) > 0 else None,
                           "ipv4": ipv4.get("address"), "netmask": ipv4.get("netmask"), "module": data.get("module"),
                           "mtu": data.get("mtu"), "bridge_ports": data.get("interfaces") if data.get("type") == "bridge" else None})
    processor = facts.get("ansible_processor") or []
    models = [p for p in processor if isinstance(p, str) and not p.isdigit() and p not in ("GenuineIntel", "AuthenticAMD")]
    return {
        "hostname": facts.get("ansible_hostname"), "fqdn": facts.get("ansible_fqdn"),
        "vendor": facts.get("ansible_system_vendor"), "product": facts.get("ansible_product_name"),
        "product_version": facts.get("ansible_product_version"), "serial": facts.get("ansible_product_serial"),
        "bios": " ".join(x for x in (facts.get("ansible_bios_vendor"), facts.get("ansible_bios_version"),
                                     facts.get("ansible_bios_date")) if x and x != "NA") or None,
        "board": " ".join(x for x in (facts.get("ansible_board_vendor"), facts.get("ansible_board_name"),
                                      facts.get("ansible_board_version")) if x and x not in ("NA", "Default string")) or None,
        "chassis": " ".join(x for x in (facts.get("ansible_chassis_vendor"), facts.get("ansible_chassis_version"))
                            if x and x not in ("NA", "Default string", "To Be Filled By O.E.M.")) or None,
        "form_factor": facts.get("ansible_form_factor") if facts.get("ansible_form_factor") not in (None, "NA", "Other", "Unknown") else None,
        "cpu_model": models[0] if models else None, "cpu_sockets": facts.get("ansible_processor_count"),
        "cpu_cores": facts.get("ansible_processor_cores"), "cpu_threads": facts.get("ansible_processor_vcpus"),
        "architecture": facts.get("ansible_architecture"),
        "memory_mb": mb(facts.get("ansible_memtotal_mb")), "memory_free_mb": mb(facts.get("ansible_memfree_mb")),
        "swap_mb": mb(facts.get("ansible_swaptotal_mb")),
        "os": " ".join(x for x in (facts.get("ansible_distribution"), facts.get("ansible_distribution_version")) if x) or None,
        "kernel": facts.get("ansible_kernel"),
        "virtualization": facts.get("ansible_virtualization_type"), "virtualization_role": facts.get("ansible_virtualization_role"),
        "uptime_seconds": facts.get("ansible_uptime_seconds"),
        "default_ipv4": (facts.get("ansible_default_ipv4") or {}).get("address"),
        "gateway": (facts.get("ansible_default_ipv4") or {}).get("gateway"),
        "disks": disks, "mounts": mounts, "interfaces": interfaces,
    }


def run_scheduled(schedule_id: int, force: bool = False) -> Optional[int]:
    """Wird vom Scheduler aufgerufen. Läuft synchron im Scheduler-Thread."""
    schedule = models.get_ansible_schedule(schedule_id)
    if not schedule or (not schedule["enabled"] and not force):
        return None
    previous = models.get_ansible_run(schedule["last_run_id"]) if schedule["last_run_id"] else None
    if previous and previous["status"] not in FINISHED:
        audit.log("ansible", "zeitplan_uebersprungen", zeitplan=schedule["label"], grund="vorheriger Lauf aktiv")
        return None
    repo = models.get_ansible_repo(schedule["repo_id"])
    credential = models.get_ansible_credential(schedule["credential_id"])
    entries = [models.get_entry(i) for i in json.loads(schedule["entry_ids"])]
    hosts = [entry_host(e) for e in entries if e and e["enabled"] and e["type"] == "host"]
    if not repo or not credential or not hosts:
        audit.log("ansible", "zeitplan_uebersprungen", zeitplan=schedule["label"],
                  grund="Repository, Zugangsdaten oder Maschinen fehlen")
        return None
    run_id = create_run(repo=repo, playbook=schedule["playbook"], credential=credential, hosts=hosts,
                        check_mode=bool(schedule["check_mode"]), trigger="schedule", schedule_id=schedule_id)
    models.update_ansible_schedule(schedule_id, last_run_id=run_id)
    execute_run(run_id)
    return run_id
