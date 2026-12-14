"""Integration mit Dockhand (https://github.com/Finsys/dockhand), einem
selbst gehosteten Docker-Manager für beliebig viele Docker-„Environments“
(Docker-Hosts).

Anders als Proxmox/UniFi (app/sources/, liefern `host`-Vorschläge) liefert
Dockhand Container — die werden als `service`-Einträge übernommen, ein
Container ist ein Dienst, keine Maschine. Ein `host`-Eintrag kann
zusätzlich explizit mit einem Dockhand-Environment verknüpft werden
(„Läuft Docker“), weil ein Environment laut API oft keine brauchbare IP
trägt (Socket-Verbindungen haben `host: null`) und ein automatischer
Namens-/IP-Abgleich wie bei den anderen Quellen deshalb unzuverlässig
wäre.

**Authentifizierung per Bearer-Token** (`dh_...`, erzeugt in Dockhand
unter Settings → API Tokens — die Erzeugung selbst braucht laut
API-Referenz eine Sitzung, die Nutzung des fertigen Tokens nicht).

**Referenz ist die generierte OpenAPI-Spezifikation** des Projekts
(`src/lib/openapi.generated.json`, zur Build-Zeit erzeugt und mit
committet), Stand zum Zeitpunkt der Umsetzung — nicht ein Test gegen eine
echte Instanz. Insbesondere `GET /api/containers/{id}/inspect` liefert
laut Spezifikation nur „the full Docker inspect payload“ ohne eigenes
Schema; die Auswertung von `NetworkSettings.Ports` folgt dem
Standard-Docker-Engine-Format.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable, Optional

import httpx
from app import progress


class DockhandError(Exception):
    """Dockhand war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class DockhandAuthError(DockhandError):
    """API-Token ungültig, abgelaufen oder ohne die nötigen Rechte."""


def _error_text(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("error", ""))
    except ValueError:
        return ""


def first_published_port(inspect_data: dict) -> Optional[int]:
    """Liest den ersten veröffentlichten Host-Port aus einem
    Docker-Inspect-Ergebnis (`NetworkSettings.Ports`, Standardformat:
    `{"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}], ...}`,
    `null` statt einer Liste bei nicht veröffentlichten Ports).
    """
    ports = (inspect_data.get("NetworkSettings") or {}).get("Ports") or {}
    for bindings in ports.values():
        if not bindings:
            continue
        for binding in bindings:
            host_port = binding.get("HostPort")
            if host_port:
                try:
                    return int(host_port)
                except (TypeError, ValueError):
                    continue
    return None


class DockhandClient:
    kind = "dockhand"

    def __init__(self, row: dict, client: Optional[httpx.Client] = None):
        self.connection_id = row["id"]
        self.label = row["label"]
        self.url = row["url"].rstrip("/")
        self.verify_tls = bool(row["verify_tls"])
        self._secret_encrypted = row["secret"]
        self._client = client or httpx.Client(base_url=self.url, verify=self.verify_tls, timeout=10.0,
                                              event_hooks=progress.http_hooks(self.label))

    @property
    def _token(self) -> str:
        from app import settings
        return settings.decrypt_for(self._secret_encrypted, DockhandError, self.label)

    def close(self) -> None:
        self._client.close()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}"}

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = self._client.request(method, path, headers=self._headers(), **kwargs)
        except httpx.HTTPError as exc:
            raise DockhandError(f"{self.label}: nicht erreichbar ({exc})") from exc
        if resp.status_code == 401:
            raise DockhandAuthError(f"{self.label}: API-Token ungültig oder abgelehnt")
        if resp.status_code == 403:
            raise DockhandAuthError(f"{self.label}: fehlende Rechte ({_error_text(resp)})")
        if resp.status_code >= 400:
            raise DockhandError(f"{self.label}: {method} {path} -> {resp.status_code} {_error_text(resp)}")
        return resp

    def test_connection(self) -> tuple[bool, str]:
        try:
            self._request("GET", "/api/environments")
            return True, "ok"
        except DockhandError as exc:
            return False, str(exc)

    # --- Environments anlegen (Hawser-Agent) ---
    # Laut OpenAPI (1.0.59): POST /api/environments nimmt name, connectionType,
    # host, port, protocol, …; das Hawser-Token wird per PUT gesetzt
    # (`hawserToken`) bzw. für Edge per POST /api/hawser/tokens erzeugt.

    def create_environment(self, **fields: Any) -> dict:
        return self._request("POST", "/api/environments", json=fields).json()

    def update_environment(self, environment_id: int, **fields: Any) -> dict:
        return self._request("PUT", f"/api/environments/{environment_id}", json=fields).json()

    def create_hawser_token(self, environment_id: int, name: str) -> str:
        data = self._request("POST", "/api/hawser/tokens", json={"name": name, "environmentId": environment_id}).json()
        token = data.get("token")
        if not token:
            raise DockhandError(f"{self.label}: Dockhand hat kein Hawser-Token zurückgegeben")
        return token

    def test_environment(self, environment_id: int) -> dict:
        """Verbindungstest; Fehlschlag kommt als HTTP 200 mit success: false."""
        return self._request("POST", f"/api/environments/{environment_id}/test").json()

    def list_environments(self) -> list[dict]:
        return self._request("GET", "/api/environments").json()

    def list_containers(self, environment_id: int) -> list[dict]:
        return self._request(
            "GET", "/api/containers", params={"env": environment_id, "all": "true"}
        ).json()

    def inspect_container(self, container_id: str, environment_id: Optional[int] = None) -> dict:
        """Docker-Inspect eines Containers. Dockhand braucht dazu die Umgebung (`env`);
        ohne sie antwortet es mit 500 „Failed to inspect container“."""
        params = {"env": environment_id} if environment_id is not None else None
        return self._request("GET", f"/api/containers/{container_id}/inspect", params=params).json()

    def pending_updates(self, environment_id: int) -> list[dict]:
        data = self._request(
            "GET", "/api/containers/pending-updates", params={"env": environment_id}
        ).json()
        return data.get("pendingUpdates", [])

    def update_containers(self, environment_id: int, container_ids: list[str], timeout: float = 900.0) -> dict:
        """Container mit dem neuesten Image neu anlegen (alle Einstellungen bleiben). Dockhand
        arbeitet sie nacheinander ab und antwortet erst am Ende — deshalb das lange Zeitlimit.
        Braucht ein Token mit dem Recht „create“. Antwort: {"success", "results": [...], "summary"}."""
        return self._request("POST", "/api/containers/batch-update", params={"env": environment_id},
                             json={"containerIds": container_ids}, timeout=timeout).json()

    def pending_updates_by_container(self) -> dict[str, bool]:
        """Ausstehende Updates über alle Environments hinweg, zusammengeführt
        auf Container-ID — Dienste speichern nur die Verbindung und die
        Container-ID, kein Environment, deshalb wird hier zielübergreifend
        nachgeschaut.
        """
        result: dict[str, bool] = {}
        for env in self.list_environments():
            for update in self.pending_updates(env["id"]):
                result[update["containerId"]] = bool(update.get("hasImageUpdate"))
        return result


    # --- Backups (Beta seit Dockhand 1.0.38, braucht FEAT_BACKUPS_ENABLED=true) ---------
    # Gesteuert aus app/dockhand_backup.py. Was die API-Referenz nicht festlegt (Felder der
    # Antworten), liest app/dockhand_backup.py tolerant; lang laufende Aufrufe gehen über
    # `long_call`, das SSE, Job-Abfrage und direkte JSON-Antwort gleichermaßen versteht.

    def backup_configs(self, environment_id: Optional[int] = None) -> list[dict]:
        params = {"env": environment_id} if environment_id is not None else None
        return _as_list(self._request("GET", "/api/backup/configs", params=params).json())

    def backup_config(self, config_id: int) -> dict:
        return self._request("GET", f"/api/backup/configs/{config_id}").json()

    def create_backup_config(self, **fields: Any) -> dict:
        return self._request("POST", "/api/backup/configs", json=fields).json()

    def update_backup_config(self, config_id: int, **fields: Any) -> dict:
        return self._request("PUT", f"/api/backup/configs/{config_id}", json=fields).json()

    def delete_backup_config(self, config_id: int, delete_snapshots: bool = False) -> dict:
        return self._request("DELETE", f"/api/backup/configs/{config_id}",
                             params={"deleteSnapshots": "true" if delete_snapshots else "false"}).json()

    def stop_backup_config(self, config_id: int) -> dict:
        return self._request("POST", f"/api/backup/configs/{config_id}/stop").json()

    def backup_destinations(self) -> list[dict]:
        return _as_list(self._request("GET", "/api/backup/destinations").json())

    def backup_destination(self, destination_id: int) -> dict:
        return self._request("GET", f"/api/backup/destinations/{destination_id}").json()

    def create_backup_destination(self, **fields: Any) -> dict:
        return self._request("POST", "/api/backup/destinations", json=fields, timeout=120.0).json()

    def update_backup_destination(self, destination_id: int, **fields: Any) -> dict:
        return self._request("PUT", f"/api/backup/destinations/{destination_id}", json=fields, timeout=120.0).json()

    def delete_backup_destination(self, destination_id: int) -> dict:
        return self._request("DELETE", f"/api/backup/destinations/{destination_id}").json()

    def init_backup_destination(self, destination_id: int) -> dict:
        return self._request("POST", f"/api/backup/destinations/{destination_id}/init", timeout=120.0).json()

    def test_backup_destination(self, destination_id: int) -> dict:
        return self._request("POST", f"/api/backup/destinations/{destination_id}/test", timeout=60.0).json()

    def backup_instance(self) -> dict:
        return self._request("GET", "/api/backup/instance").json()

    def backup_snapshots(self, config_id: Optional[int] = None, destination_id: Optional[int] = None) -> list[dict]:
        params: dict = {}
        if config_id is not None:
            params["configId"] = config_id
        elif destination_id is not None:
            params["destinationId"] = destination_id
        return _as_list(self.long_call("GET", "/api/backup/snapshots", params=params))

    def browse_snapshot(self, snapshot_id: str, destination_id: int, path: str = "/",
                        environment_id: Optional[int] = None) -> Any:
        params: dict = {"destinationId": destination_id, "path": path or "/"}
        if environment_id is not None:
            params["env"] = environment_id
        return self.long_call("GET", f"/api/backup/snapshots/{snapshot_id}/browse", params=params)

    def snapshot_diff(self, destination_id: int, snapshot_a: str, snapshot_b: str) -> Any:
        return self.long_call("GET", "/api/backup/snapshots/diff",
                              params={"destinationId": destination_id, "snapshotA": snapshot_a, "snapshotB": snapshot_b})

    def delete_snapshot(self, snapshot_id: str, destination_id: int, environment_id: Optional[int] = None) -> dict:
        params: dict = {"destinationId": destination_id}
        if environment_id is not None:
            params["env"] = environment_id
        return self._request("DELETE", f"/api/backup/snapshots/{snapshot_id}", params=params, timeout=600.0).json()

    def delete_snapshots(self, destination_id: int, snapshot_ids: list[str]) -> dict:
        return self._request("POST", "/api/backup/snapshots/batch-delete",
                             json={"destinationId": destination_id, "snapshotIds": snapshot_ids}, timeout=1800.0).json()

    def restore_preview(self, **body: Any) -> Any:
        return self.long_call("POST", "/api/backup/restore/preview", json=body)

    def stop_restore(self, snapshot_id: Optional[str] = None, environment_id: Optional[int] = None) -> dict:
        body: dict = {}
        if snapshot_id:
            body["snapshotId"] = snapshot_id
        if environment_id is not None:
            body["environmentId"] = environment_id
        return self._request("POST", "/api/backup/restore/stop", json=body).json()

    def list_stacks(self, environment_id: int) -> list[dict]:
        return _as_list(self._request("GET", "/api/stacks", params={"env": environment_id}).json())

    def long_call(self, method: str, path: str, on_progress: Optional[Callable[[Any], None]] = None,
                  timeout: float = 6 * 3600, should_stop: Optional[Callable[[], bool]] = None, **kwargs: Any) -> Any:
        """Ein lang laufender Aufruf (Sicherung, Wiederherstellung, Prüfung, Snapshot-Liste).
        Dockhand antwortet je nach Version und Endpunkt

        - als **SSE-Stream** (`event: progress` …, zuletzt `event: result`),
        - mit einem **Job** (`{"jobId": …}`), der über `GET /api/jobs/{id}` abgefragt wird,
        - oder **direkt** mit dem Ergebnis (JSON).

        `on_progress` bekommt jede Fortschrittsmeldung (dict oder Text), zurück kommt das
        Ergebnis. `should_stop` beendet das Warten (der Aufrufer stoppt Dockhand selbst)."""
        headers = {**self._headers(), "Accept": "text/event-stream, application/json"}
        limits = httpx.Timeout(30.0, read=timeout)
        try:
            with self._client.stream(method, path, headers=headers, timeout=limits, **kwargs) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    self._raise_for(resp, method, path)
                kind = resp.headers.get("content-type", "")
                if "text/event-stream" in kind:
                    return _read_sse(resp.iter_lines(), on_progress, should_stop)
                resp.read()
                data = resp.json() if resp.content else {}
        except httpx.HTTPError as exc:
            raise DockhandError(f"{self.label}: nicht erreichbar ({exc})") from exc
        except ValueError as exc:
            raise DockhandError(f"{self.label}: {method} {path} -> keine lesbare Antwort") from exc
        if isinstance(data, dict) and data.get("jobId") and len(data) <= 3:
            return self._poll_job(str(data["jobId"]), on_progress, timeout, should_stop)
        return data

    def _raise_for(self, resp: httpx.Response, method: str, path: str) -> None:
        if resp.status_code == 401:
            raise DockhandAuthError(f"{self.label}: API-Token ungültig oder abgelehnt")
        if resp.status_code == 403:
            raise DockhandAuthError(f"{self.label}: fehlende Rechte ({_error_text(resp)})")
        raise DockhandError(f"{self.label}: {method} {path} -> {resp.status_code} {_error_text(resp)}".rstrip())

    def _poll_job(self, job_id: str, on_progress: Optional[Callable[[Any], None]], timeout: float,
                  should_stop: Optional[Callable[[], bool]]) -> Any:
        seen = 0
        end = time.monotonic() + timeout
        while True:
            job = self._request("GET", f"/api/jobs/{job_id}").json()
            lines = _job_lines(job)
            for line in lines[seen:]:
                if on_progress:
                    on_progress(line)
            seen = max(seen, len(lines))
            done, result = _job_done(job)
            if done:
                return result
            if (should_stop and should_stop()) or time.monotonic() > end:
                return {"status": "error", "error": "Warten auf Dockhand beendet"}
            time.sleep(self.poll_interval)

    poll_interval = 1.0


def _as_list(data: Any) -> list:
    """Listen kommen je nach Endpunkt nackt oder eingepackt ({"configs": [...]}, {"items": [...]})."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "data", "results", "configs", "destinations", "snapshots", "stacks", "result"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def _parse_data(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def _read_sse(lines, on_progress: Optional[Callable[[Any], None]], should_stop: Optional[Callable[[], bool]]) -> Any:
    """Server-Sent Events lesen: `progress` (und unbenannte) an `on_progress`, `result` zurück."""
    event, data, result = "message", [], None
    for raw in lines:
        if should_stop and should_stop():
            break
        line = raw.rstrip("\r")
        if not line:
            if data:
                payload = _parse_data("\n".join(data))
                if event in ("result", "done", "complete", "end"):
                    result = payload
                elif event == "error":
                    result = payload if isinstance(payload, dict) and "status" in payload else \
                        {"status": "error", "error": payload if isinstance(payload, str) else json.dumps(payload)}
                elif on_progress:
                    on_progress(payload)
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value.strip() or "message"
        elif field == "data":
            data.append(value)
    if data and result is None:
        payload = _parse_data("\n".join(data))
        if event in ("result", "done", "complete", "end"):
            result = payload
    if result is None:
        return {"status": "error", "error": "Dockhand hat den Stream ohne Ergebnis beendet"}
    return result


_JOB_LINE_KEYS = ("lines", "progress", "logs", "log", "messages", "events", "output")
_JOB_DONE = {"done", "completed", "complete", "finished", "success", "succeeded", "failed", "error", "warning",
             "skipped", "cancelled", "canceled", "stopped"}


def _job_lines(job: Any) -> list:
    if not isinstance(job, dict):
        return []
    for key in _JOB_LINE_KEYS:
        value = job.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, str) and key in ("log", "output"):
            return value.splitlines()
    return []


def _job_done(job: Any) -> tuple[bool, Any]:
    """Ist der Job fertig, und was ist sein Ergebnis? (Feldnamen sind nicht dokumentiert.)"""
    if not isinstance(job, dict):
        return True, job
    result = job.get("result")
    state = str(job.get("status") or job.get("state") or "").lower()
    if result is not None and (state in _JOB_DONE or not state or job.get("done") or job.get("finished")):
        return True, result
    if job.get("done") is True or job.get("finished") is True or job.get("completed") is True:
        return True, result if result is not None else job
    if state in _JOB_DONE:
        return True, result if result is not None else job
    return False, None


def build_dockhand_client(row: dict) -> DockhandClient:
    return DockhandClient(row)
