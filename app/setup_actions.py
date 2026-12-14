"""Einrichtungs-Aktionen für Maschinen (Reiter „Docker & Proxmox“):

1. **Docker installieren** — startet das dafür festgelegte Playbook.
2. **Hawser installieren** — legt in Dockhand ein Environment für die
   Maschine an (bzw. nimmt das gleichnamige), setzt bzw. erzeugt dort das
   Hawser-Token, verknüpft die Maschine mit dem Environment und startet das
   Hawser-Playbook mit dem Token (verschlüsselt im Lauf, in der Ausgabe
   geschwärzt).

Welche Playbooks dafür laufen, wird unter „Ansible → Playbooks“ festgelegt
(Einstellungen `setup_docker_playbook` / `setup_hawser_playbook`): ein
eingebautes (`builtin:docker_install.yml`) oder eines aus einer Quelle
(`<repo-id>:<pfad>`).

Hawser-Modi (siehe https://github.com/Finsys/hawser):
- **standard** — Hawser lauscht auf einem Port (2376); Dockhand verbindet
  sich zur Adresse der Maschine und schickt das Token mit.
- **edge** — Hawser baut selbst eine WebSocket-Verbindung zu Dockhand auf
  (`wss://<dockhand>/api/hawser/connect`); gut, wenn Dockhand die Maschine
  nicht erreicht. Das Token erzeugt Dockhand.
"""
from __future__ import annotations

import json
import secrets
from typing import Optional

from app import ansible, models, settings
from app.dockhand import DockhandError, build_dockhand_client

ACTIONS = {
    "docker": {"label": "Docker installieren", "setting": "setup_docker_playbook", "builtin": "docker_install.yml"},
    "hawser": {"label": "Hawser installieren", "setting": "setup_hawser_playbook", "builtin": "hawser_install.yml"},
    "sudo": {"label": "sudo installieren", "setting": "setup_sudo_playbook", "builtin": "sudo_install.yml"},
    "sshkey": {"label": "SSH-Schlüssel hinterlegen", "setting": "setup_sshkey_playbook", "builtin": "ssh_key_deploy.yml"},
    "rootssh": {"label": "Root-SSH freischalten (LXC)", "setting": "setup_rootssh_playbook", "builtin": "root_ssh_lxc.yml"},
}
HAWSER_PORT = 2376


class SetupError(Exception):
    pass


def playbook_choices() -> list[dict]:
    """Auswahl für die Einstellung: eingebaute und alle Playbooks der Quellen."""
    choices = [{"value": ansible.BUILTIN_PREFIX + p, "label": f"{p} ({ansible.BUILTIN_LABEL})", "group": "Eingebaut"}
               for p in ansible.list_playbooks(ansible.builtin_dir())]
    for repo in models.list_ansible_repos(enabled_only=True):
        for p in ansible.list_playbooks(ansible.repo_dir(repo["id"])):
            choices.append({"value": f"{repo['id']}:{p}", "label": p, "group": repo["label"]})
    return choices


def resolve(action: str) -> tuple[Optional[dict], str]:
    """(Quelle oder None, Playbook) für eine Aktion — wie in `ansible_runs`."""
    value = settings.get(ACTIONS[action]["setting"]) or ansible.BUILTIN_PREFIX + ACTIONS[action]["builtin"]
    if ansible.is_builtin(value):
        ansible.resolve_builtin(value)
        return None, value
    repo_id, _, path = value.partition(":")
    repo = models.get_ansible_repo(int(repo_id)) if repo_id.isdigit() else None
    if not repo or not repo["enabled"]:
        raise SetupError(f"Die Playbook-Quelle für „{ACTIONS[action]['label']}“ gibt es nicht mehr — "
                         "unter Ansible → Playbooks neu festlegen.")
    return repo, path


def describe(action: str) -> dict:
    try:
        repo, playbook = resolve(action)
        return {"repo": repo, "playbook": playbook, "error": None,
                "playbook_label": (repo["label"] + ": " if repo else "") + playbook.removeprefix(ansible.BUILTIN_PREFIX)}
    except (SetupError, ansible.AnsibleError) as exc:
        return {"repo": None, "playbook": None, "error": str(exc), "playbook_label": None}


def default_credential() -> Optional[dict]:
    raw = settings.get("setup_credential_id")
    return models.get_ansible_credential(int(raw)) if raw.isdigit() else None


def start(action: str, entry: dict, credential: dict, actor: str, extra_vars: Optional[dict] = None,
          check_mode: bool = False, hosts: Optional[list[dict]] = None) -> int:
    """Lauf auf der Maschine starten (`hosts` überschreibt, z.B. Proxmox-Host statt LXC)."""
    repo, playbook = resolve(action)
    run_id = ansible.create_run(repo=repo, playbook=playbook, credential=credential,
                                hosts=hosts or [ansible.entry_host(entry)],
                                check_mode=check_mode, trigger="manual", actor=actor, extra_vars=extra_vars)
    ansible.submit(run_id)
    return run_id


def edge_url(connection: dict) -> str:
    url = connection["url"].rstrip("/")
    return ("wss://" + url[len("https://"):] if url.startswith("https://")
            else "ws://" + url[len("http://"):] if url.startswith("http://") else url) + "/api/hawser/connect"


def create_hawser_environment(connection: dict, *, name: str, mode: str, host: str, port: int = HAWSER_PORT,
                              token: Optional[str] = None) -> tuple[dict, str]:
    """Environment in Dockhand anlegen (oder das gleichnamige übernehmen) und
    das Token setzen bzw. erzeugen. Gibt (Environment, Token) zurück."""
    if mode not in ("standard", "edge"):
        raise SetupError("Unbekannter Hawser-Modus.")
    client = build_dockhand_client(connection)
    try:
        existing = next((e for e in client.list_environments() if str(e.get("name")).lower() == name.lower()), None)
        connection_type = "hawser-edge" if mode == "edge" else "hawser-standard"
        if existing and existing.get("connectionType") not in (connection_type, None):
            raise SetupError(f"In Dockhand gibt es „{name}“ schon als {existing.get('connectionType')} — "
                             "bitte einen anderen Namen wählen oder das Environment in Dockhand löschen.")
        fields = {"name": name, "connectionType": connection_type}
        if mode == "standard":
            fields.update(host=host, port=port, protocol="http")
        environment = existing or client.create_environment(**fields)
        if existing:
            client.update_environment(existing["id"], **{k: v for k, v in fields.items() if k != "name"})
        if mode == "standard":
            token = token or secrets.token_urlsafe(32)
            client.update_environment(environment["id"], hawserToken=token)
        else:
            token = token or client.create_hawser_token(environment["id"], f"Homelab Hub · {name}")
        return environment, token
    except DockhandError as exc:
        raise SetupError(str(exc)) from exc
    finally:
        client.close()


def test_environment(connection: dict, environment_id: int) -> tuple[bool, str]:
    client = build_dockhand_client(connection)
    try:
        result = client.test_environment(environment_id)
    except DockhandError as exc:
        return False, str(exc)
    finally:
        client.close()
    if result.get("success"):
        info = result.get("info") or {}
        parts = [f"Docker {info['serverVersion']}" if info.get("serverVersion") else None,
                 f"{info['containers']} Container" if info.get("containers") is not None else None,
                 "Edge" if result.get("isEdgeMode") else None]
        return True, "Verbunden" + (" — " + ", ".join(p for p in parts if p) if any(parts) else "")
    return False, str(result.get("error") or result.get("message") or "Dockhand erreicht den Agenten nicht.")


# --- LXC über den Proxmox-Host ----------------------------------------------------

def find_lxc(entry: dict) -> tuple[Optional[dict], Optional[str]]:
    """Den LXC-Container zur Maschine über die Proxmox-Quellen suchen (VM-ID aus
    der Übernahme, sonst Name, sonst IP). Gibt (Fund, Fehler) zurück; der Fund
    enthält Node, VM-ID, IP des Nodes und — falls im Hub — dessen Eintrag."""
    from app import hardware
    from app.sources import SourceError, build_source_adapter
    opts = json.loads(entry.get("options") or "{}") if isinstance(entry.get("options"), str) else (entry.get("options") or {})
    errors = []
    for source in models.list_sources(kind="proxmox", enabled_only=True):
        adapter = build_source_adapter(source)
        try:
            guest = hardware._find_guest(adapter, entry, opts, source["id"])
            if not guest:
                continue
            node_ip = adapter.node_ips().get(guest["node"])
            node_entry = next((e for e in models.list_entries(type_="host")
                               if node_ip and str(e["target_address"]) == node_ip), None)
            return {"source": source, "node": guest["node"], "vmid": int(guest["vmid"]), "type": guest.get("type"),
                    "name": guest.get("name"), "status": guest.get("status"), "node_ip": node_ip,
                    "node_entry": node_entry}, None
        except SourceError as exc:
            errors.append(str(exc))
        finally:
            adapter.close()
    if errors:
        return None, "; ".join(errors)
    if not models.list_sources(kind="proxmox", enabled_only=True):
        return None, "Keine Proxmox-Quelle eingerichtet."
    return None, "Kein passender Container in Proxmox gefunden (Zuordnung über VM-ID, Name oder IP)."


def node_host(found: dict) -> dict:
    """Inventar-Eintrag für den Proxmox-Host eines Funds."""
    if found.get("node_entry"):
        return ansible.entry_host(found["node_entry"])
    return {"name": found["node"], "address": found["node_ip"] or found["node"], "docker": False, "proxmox_node": None}
