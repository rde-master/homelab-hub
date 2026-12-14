"""Fortschritt eines Aktualisieren-Vorgangs, Schritt für Schritt — für das Feld, das
beim Klick auf einen Aktualisieren-Knopf aufgeht (app/static/progress.js).

Ablauf: Der Browser denkt sich eine Kennung aus und schickt sie im Kopf
`X-Progress-Id` mit der eigentlichen Anfrage. `ProgressMiddleware` legt dazu einen
`Tracker` an und merkt ihn für die Dauer der Anfrage als „den aktuellen“ vor. Alles,
was unterwegs passiert, trägt sich dort ein:

  progress.phase("Dockhand „Keller“: Umgebungen lesen")   Abschnitt beginnt
  with progress.step("SSH: Fakten sammeln"): ...           eigener Warteschritt
  progress.note("Verknüpfung nachgezogen: immich")         eine Zeile ohne Dauer
  progress.http_hooks("Dockhand Keller")                   jede HTTP-Anfrage eines
                                                            httpx-Clients als Schritt
                                                            „wartet auf Antwort“

Währenddessen fragt der Browser `GET /progress/<Kennung>` ab und zeigt die Schritte.
Ohne Kennung (Zeitplan, Tests, Aufrufe ohne JavaScript) sind alle Funktionen hier
wirkungslos — der Code darf sie also überall bedenkenlos aufrufen.

Läuft die Arbeit nach der Antwort im Hintergrund weiter (Hardware auslesen, Container
aktualisieren), übernimmt der Hintergrundauftrag den Tracker mit `detach()` und
`adopt()`; fertig ist er dann erst, wenn der Auftrag endet.
"""
from __future__ import annotations

import contextvars
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional
from urllib.parse import parse_qsl

HEADER = "x-progress-id"
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
KEEP_SECONDS = 600
MAX_TRACKERS = 200
MAX_ITEMS = 400
_SECRET_KEYS = re.compile(r"auth|token|key|pass|secret|sid|pwd", re.I)

_current: contextvars.ContextVar[Optional["Tracker"]] = contextvars.ContextVar("progress_tracker", default=None)
_trackers: dict[str, "Tracker"] = {}
_lock = threading.Lock()


class Tracker:
    """Die Schritte eines Vorgangs. Jeder Eintrag: Art (`phase` Abschnitt, `wait` warten
    auf eine Gegenstelle, `note` Hinweis), Text, Einzelheit, Zustand (`running`, `done`,
    `warn` Antwort mit Fehlercode, `error` gescheitert), Beginn und Ende."""

    def __init__(self, pid: str):
        self.id = pid
        self.created = time.time()
        self.items: list[dict] = []
        self.finished: Optional[float] = None
        self.detached = False
        self.total = 0
        self.done = 0
        self._lock = threading.Lock()
        self._open_phase: dict[int, dict] = {}   # je Thread der offene Abschnitt
        self._result: Optional[tuple] = None      # (Zeit, Status, Kopfzeilen, Seite, Cookie)

    # --- eintragen -------------------------------------------------------------------
    def _add(self, kind: str, text: str, detail: str = "", state: str = "running") -> dict:
        now = time.time()
        item = {"kind": kind, "text": str(text), "detail": str(detail or ""), "state": state,
                "started": now, "ended": None if state == "running" else now}
        with self._lock:
            if len(self.items) < MAX_ITEMS:
                self.items.append(item)
        return item

    def _close(self, item: Optional[dict], state: str = "done", detail: Optional[str] = None,
               text: Optional[str] = None) -> None:
        if not item or item["state"] != "running":
            return
        with self._lock:
            item["state"] = state
            item["ended"] = time.time()
            if text:
                item["text"] = text
            if detail:
                item["detail"] = (item["detail"] + " · " if item["detail"] else "") + detail

    def phase(self, text: str, detail: str = "") -> None:
        thread = threading.get_ident()
        self._close(self._open_phase.get(thread))
        self._open_phase[thread] = self._add("phase", text, detail)

    def fail(self, detail: str) -> None:
        """Der laufende Abschnitt dieses Threads ist gescheitert."""
        self._close(self._open_phase.pop(threading.get_ident(), None), "error", detail)

    def note(self, text: str, detail: str = "", state: str = "done") -> None:
        self._add("note", text, detail, state)

    def plan(self, total: int) -> None:
        with self._lock:
            self.total += max(0, int(total))

    def tick(self, count: int = 1) -> None:
        with self._lock:
            self.done += count

    def finish(self) -> None:
        """Vorgang beendet: was noch offen ist, hat keine Antwort mehr bekommen."""
        with self._lock:
            if self.finished:
                return
            now = time.time()
            open_phases = {id(i) for i in self._open_phase.values()}
            for item in self.items:
                if item["state"] == "running":
                    item["state"] = "done" if id(item) in open_phases else "error"
                    item["ended"] = now
                    if item["state"] == "error" and item["kind"] == "wait" and item["text"].endswith("wartet auf Antwort"):
                        item["text"] = item["text"][:-len("wartet auf Antwort")] + "keine Antwort"
            self._open_phase.clear()
            self.finished = now

    # --- fertige Seite aufheben (siehe ProgressMiddleware) --------------------------------
    def keep_result(self, status: int, headers: list, body: bytes, cookie: str) -> None:
        self._result = (time.time(), status, headers, body, cookie)

    def take_result(self, cookie: str) -> Optional[tuple[int, list, bytes]]:
        result, self._result = self._result, None
        if not result or time.time() - result[0] > RESULT_SECONDS or not cookie or cookie != result[4]:
            return None
        return result[1], result[2], result[3]

    # --- auslesen --------------------------------------------------------------------
    def snapshot(self) -> dict:
        now = time.time()
        with self._lock:
            items = [{"kind": i["kind"], "text": i["text"], "detail": i["detail"], "state": i["state"],
                      "ms": int(((i["ended"] or now) - i["started"]) * 1000)} for i in self.items]
            return {"known": True, "finished": self.finished is not None, "detached": self.detached,
                    "ms": int(((self.finished or now) - self.created) * 1000),
                    "total": self.total, "done": min(self.done, self.total) if self.total else self.done,
                    "errors": sum(1 for i in items if i["state"] == "error"),
                    "warnings": sum(1 for i in items if i["state"] == "warn"), "items": items}


# --- Verwaltung ---------------------------------------------------------------------------

def valid_id(pid: Optional[str]) -> bool:
    return bool(pid and ID_PATTERN.match(pid))


def start(pid: str) -> Tracker:
    """Legt den Tracker zu einer Kennung an (oder liefert den vorhandenen)."""
    now = time.time()
    with _lock:
        for key in [k for k, t in _trackers.items() if now - t.created > KEEP_SECONDS]:
            del _trackers[key]
        while len(_trackers) >= MAX_TRACKERS:
            del _trackers[next(iter(_trackers))]
        tracker = _trackers.get(pid)
        if tracker is None:
            tracker = _trackers[pid] = Tracker(pid)
        return tracker


def get(pid: str) -> Optional[Tracker]:
    with _lock:
        return _trackers.get(pid)


def snapshot(pid: str) -> dict:
    tracker = get(pid)
    return tracker.snapshot() if tracker else {"known": False, "finished": False, "items": [], "total": 0, "done": 0,
                                               "errors": 0, "warnings": 0, "ms": 0, "detached": False}


def reset() -> None:
    with _lock:
        _trackers.clear()


def current() -> Optional[Tracker]:
    return _current.get()


@contextmanager
def track(pid: str) -> Iterator[Tracker]:
    """Für die Dauer des Blocks ist der Tracker „der aktuelle“; am Ende ist der Vorgang
    fertig — außer ein Hintergrundauftrag hat ihn mit `detach()` übernommen."""
    tracker = start(pid)
    token = _current.set(tracker)
    try:
        yield tracker
    finally:
        _current.reset(token)
        if not tracker.detached:
            tracker.finish()


def detach() -> Optional[Tracker]:
    """Für Arbeit, die nach der Antwort im Hintergrund weiterläuft: gibt den aktuellen
    Tracker heraus; fertig wird er erst durch `adopt()` im Hintergrundauftrag."""
    tracker = _current.get()
    if tracker:
        tracker.detached = True
    return tracker


@contextmanager
def adopt(tracker: Optional[Tracker]) -> Iterator[None]:
    """Im Hintergrundauftrag: den übernommenen Tracker weiterführen und am Ende abschließen."""
    if tracker is None:
        yield
        return
    token = _current.set(tracker)
    try:
        yield
    finally:
        _current.reset(token)
        tracker.finish()


def bind(fn: Callable) -> Callable:
    """Für Arbeit in einem Thread-Pool: der Tracker des Aufrufers gilt auch dort."""
    tracker = _current.get()
    if tracker is None:
        return fn

    def run(*args: Any, **kwargs: Any) -> Any:
        token = _current.set(tracker)
        try:
            return fn(*args, **kwargs)
        finally:
            _current.reset(token)
    return run


# --- Kurzformen, wirkungslos ohne Tracker ------------------------------------------------

def phase(text: str, detail: str = "") -> None:
    tracker = _current.get()
    if tracker:
        tracker.phase(text, detail)


def fail(detail: str) -> None:
    tracker = _current.get()
    if tracker:
        tracker.fail(str(detail))


def note(text: str, detail: str = "", state: str = "done") -> None:
    tracker = _current.get()
    if tracker:
        tracker.note(text, detail, state)


def plan(total: int) -> None:
    tracker = _current.get()
    if tracker:
        tracker.plan(total)


def tick(count: int = 1) -> None:
    tracker = _current.get()
    if tracker:
        tracker.tick(count)


@contextmanager
def step(text: str, detail: str = "") -> Iterator[None]:
    """Ein Warteschritt um einen Block: läuft, bis der Block endet; scheitert mit ihm."""
    tracker = _current.get()
    if tracker is None:
        yield
        return
    item = tracker._add("wait", text, detail)
    try:
        yield
    except BaseException as exc:
        tracker._close(item, "error", str(exc)[:200] or type(exc).__name__)
        raise
    else:
        tracker._close(item)


# --- HTTP: jede Anfrage eines httpx-Clients als Schritt „wartet auf Antwort“ -------------

def _safe_path(url: Any) -> str:
    """Pfad und Abfrage einer Adresse, Geheimes in der Abfrage unkenntlich."""
    path = url.path or "/"
    query = url.query.decode("ascii", "replace") if isinstance(url.query, bytes) else str(url.query or "")
    if query:
        pairs = [(k, "…" if _SECRET_KEYS.search(k) else v) for k, v in parse_qsl(query, keep_blank_values=True)]
        path += "?" + "&".join(f"{k}={v}" for k, v in pairs)
    return path if len(path) <= 90 else path[:89] + "…"


def http_hooks(label: str) -> dict:
    """`event_hooks` für `httpx.Client(...)`: trägt jede Anfrage als Warteschritt ein und
    schließt ihn mit der Antwort (Statuscode). Bleibt die Antwort aus, schließt ihn der
    nächste Schritt desselben Threads bzw. das Ende des Vorgangs als „keine Antwort“."""
    pending: dict[int, tuple[Tracker, dict]] = {}

    def on_request(request: Any) -> None:
        tracker = _current.get()
        thread = threading.get_ident()
        stale = pending.pop(thread, None)
        if stale:
            stale[0]._close(stale[1], "error", text=f"{label}: keine Antwort")
        if tracker is None:
            return
        item = tracker._add("wait", f"{label}: wartet auf Antwort", f"{request.method} {_safe_path(request.url)}")
        pending[thread] = (tracker, item)

    def on_response(response: Any) -> None:
        entry = pending.pop(threading.get_ident(), None)
        if entry:
            code = response.status_code
            # Ein Fehlercode ist hier nur ein Hinweis (`warn`): oft gehört er zum Ablauf (401 vor der
            # Anmeldung). Was wirklich scheitert, meldet der Ablauf selbst mit `fail()`.
            entry[0]._close(entry[1], "warn" if code >= 400 else "done", f"Antwort {code}",
                            text=f"{label}: " + ("antwortet mit Fehlercode" if code >= 400 else "hat geantwortet"))

    return {"request": [on_request], "response": [on_response]}


# --- Middleware ----------------------------------------------------------------------------

RESULT_PARAM = "_progress_result"
CAPTURE_HEADER = "x-progress-capture"
MAX_CAPTURE_BYTES = 5_000_000
RESULT_SECONDS = 60


def _header(scope: dict, name: str) -> str:
    wanted = name.encode()
    for key, value in scope.get("headers") or []:
        if key == wanted:
            return value.decode("latin-1")
    return ""


class ProgressMiddleware:
    """Reines ASGI (kein BaseHTTPMiddleware): so gilt der vorgemerkte Tracker auch in den
    Worker-Threads, in denen die synchronen Routen laufen.

    Drei Dinge für das Zusammenspiel mit dem Browser (app/static/progress.js):

    * Anfragen mit `X-Progress-Id` bekommen einen Tracker.
    * Eine Weiterleitung als Antwort wird zu „200 + X-Progress-Location“. So erfährt das
      Skript das Ziel samt Sprungmarke (#hardware) und kann erst dorthin gehen, wenn auch
      die Arbeit im Hintergrund fertig ist.
    * Mit `X-Progress-Capture` (Aktualisieren-Links, die eine Seite neu laden) wird die
      fertige Seite kurz aufgehoben. Der Browser holt sie danach mit `?_progress_result=…`
      ab, statt die Gegenstellen ein zweites Mal abzufragen. Ausgeliefert wird sie nur an
      dieselbe Sitzung (gleiches Cookie), genau einmal.
    """

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path", "").startswith("/progress/"):
            await self.app(scope, receive, send)
            return
        query = scope.get("query_string", b"").decode("latin-1")
        if RESULT_PARAM + "=" in query and scope.get("method") == "GET":
            wanted = dict(parse_qsl(query)).get(RESULT_PARAM, "")
            tracker = get(wanted) if valid_id(wanted) else None
            result = tracker.take_result(_header(scope, "cookie")) if tracker else None
            if result:
                status, headers, body = result
                await send({"type": "http.response.start", "status": status, "headers": headers})
                await send({"type": "http.response.body", "body": body})
                return
        pid = _header(scope, HEADER)
        if not valid_id(pid):
            await self.app(scope, receive, send)
            return

        capture = scope.get("method") == "GET" and _header(scope, CAPTURE_HEADER) == "1"
        cookie = _header(scope, "cookie")
        state: dict[str, Any] = {"status": 200, "headers": [], "body": [], "size": 0, "keep": False}

        async def relay(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                location = next((v for k, v in headers if k.lower() == b"location"), None)
                if location is not None and message["status"] in (301, 302, 303, 307, 308):
                    headers = [(k, v) for k, v in headers if k.lower() not in (b"location", b"content-length")]
                    headers += [(b"x-progress-location", location), (b"content-length", b"0")]
                    state["redirect"] = True
                    await send({**message, "status": 200, "headers": headers})
                    return
                content_type = next((v for k, v in headers if k.lower() == b"content-type"), b"")
                state.update(status=message["status"], keep=capture and content_type.startswith(b"text/html"),
                             headers=[(k, v) for k, v in headers if k.lower() != b"set-cookie"])
            elif message["type"] == "http.response.body":
                if state.get("redirect"):
                    if not message.get("more_body"):
                        await send({"type": "http.response.body", "body": b""})
                    return
                if state["keep"]:
                    chunk = message.get("body", b"")
                    state["size"] += len(chunk)
                    if state["size"] > MAX_CAPTURE_BYTES:
                        state["keep"] = False
                        state["body"] = []
                    else:
                        state["body"].append(chunk)
                    if state["keep"] and not message.get("more_body"):
                        tracker.keep_result(state["status"], state["headers"], b"".join(state["body"]), cookie)
            await send(message)

        with track(pid) as tracker:
            await self.app(scope, receive, relay)
