"""MCP-Dienst: Endpunkt /mcp für MCP-Clients und die Verwaltungsseite (Logik: app/mcp.py, app/mcp_tools.py)."""
import json
import secrets
import time
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.requests import ClientDisconnect

from app import audit, mcp, models, settings
from app.web import client_ip, redirect, render, require_user

router = APIRouter()

EXPIRY_CHOICES = [(0, "nie"), (7, "7 Tage"), (30, "30 Tage"), (90, "90 Tage"), (365, "1 Jahr")]
_fresh: dict[str, tuple[str, float]] = {}   # neu erzeugte Tokens, einmal anzeigen (Schlüssel → Klartext, Zeit)


def _back(msg: str = "", error: str = "", **extra: str) -> RedirectResponse:
    params = {k: v for k, v in (("msg", msg), ("error", error), *extra.items()) if v}
    return redirect("/mcp/settings" + (f"?{urlencode(params)}" if params else ""))


def _rpc_error(status: int, message: str, code: int = -32000, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}},
                        status_code=status, headers=headers)


# --- Endpunkt -----------------------------------------------------------------------------

@router.post("/mcp")
async def mcp_endpoint(request: Request) -> Response:
    ip = client_ip(request)
    if mcp.locked(ip):
        return _rpc_error(429, "Zu viele falsche Tokens — später erneut versuchen.")
    token = await run_in_threadpool(mcp.authenticate, request.headers.get("authorization"))
    if not token:
        mcp.note_failure(ip)
        return _rpc_error(401, "Token fehlt, ist falsch, abgelaufen oder widerrufen (Authorization: Bearer hhmcp_…).",
                          headers={"WWW-Authenticate": 'Bearer realm="homelab-hub"'})
    if not mcp.enabled():
        return _rpc_error(503, "Der MCP-Dienst ist im Hub ausgeschaltet (Integrationen → MCP-Dienst).")
    try:
        body = await request.json()
    except ValueError:
        return _rpc_error(400, "Kein gültiges JSON.", code=-32700)
    except ClientDisconnect:   # Client hat mitten im Senden aufgegeben — niemand wartet auf eine Antwort
        return Response(status_code=400)
    await run_in_threadpool(models.touch_mcp_token, token["id"], ip)
    if isinstance(body, list):
        if not body:
            return _rpc_error(400, "Leerer Stapel.", code=-32600)
        answers = [a for a in [await run_in_threadpool(mcp.handle, m, token, ip) for m in body] if a is not None]
        return JSONResponse(answers) if answers else Response(status_code=202)
    answer = await run_in_threadpool(mcp.handle, body, token, ip)
    if answer is None:
        return Response(status_code=202)
    return JSONResponse(answer)


@router.get("/mcp")
def mcp_get(request: Request) -> Response:
    """Kein SSE-Strom (zustandsloser Server) — Browser landen auf der Verwaltungsseite."""
    if "text/html" in request.headers.get("accept", ""):
        return redirect("/mcp/settings")
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("/mcp")
def mcp_delete() -> Response:
    return Response(status_code=405, headers={"Allow": "POST"})


# --- Verwaltung -----------------------------------------------------------------------------

def _endpoint(request: Request) -> str:
    """Adresse für die Clients: die in den Einstellungen hinterlegte Adresse des Hubs, sonst die aufgerufene."""
    base = (settings.get("ha_hub_url") or "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    return base + "/mcp"


def _area_view(cfg: dict) -> list[dict]:
    all_tools = mcp.tools()
    return [{"id": aid, "label": label, "icon": icon, "note": note, "read": cfg["areas"][aid]["read"],
             "write": cfg["areas"][aid]["write"],
             "tools": [{"name": t.name, "title": t.title, "kind": t.kind, "description": t.description,
                        "dangerous": bool(t.dangerous), "on": cfg["tools"].get(t.name, True),
                        "active": mcp.tool_active(t, cfg)} for t in all_tools if t.area == aid]}
            for aid, label, icon, note in mcp.AREAS]


@router.get("/mcp/settings")
def mcp_settings_page(request: Request) -> HTMLResponse:
    require_user(request)
    q = request.query_params
    fresh = None
    key = q.get("neu") or ""
    for k, (_, at) in list(_fresh.items()):
        if time.time() - at > 600:
            _fresh.pop(k, None)
    if key in _fresh:
        fresh = _fresh.pop(key)[0]
    cfg = mcp.config()
    tokens = models.list_mcp_tokens()
    for t in tokens:
        t["state"] = mcp.token_state(t)
        t["scope_map"] = mcp.scopes_of(t)
    editing = models.get_mcp_token(int(q["edit"])) if q.get("edit", "").isdigit() else None
    areas = _area_view(cfg)
    active = sum(1 for a in areas for t in a["tools"] if t["active"])
    return render(request, "mcp.html", enabled=mcp.enabled(), areas=areas, tokens=tokens, endpoint=_endpoint(request),
                  fresh=fresh, editing=editing, editing_scopes=mcp.scopes_of(editing) if editing else None,
                  calls=models.list_mcp_calls(limit=40), expiry_choices=EXPIRY_CHOICES, scopes=mcp.SCOPES,
                  total_tools=sum(len(a["tools"]) for a in areas), active_tools=active,
                  msg=q.get("msg"), error=q.get("error"))


@router.post("/mcp/settings/enabled")
async def mcp_toggle(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    on = form.get("enabled") == "1"
    settings.set("mcp_enabled", "1" if on else "0")
    audit.log("mcp", "dienst_eingeschaltet" if on else "dienst_ausgeschaltet", actor=user["username"])
    return _back(msg="MCP-Dienst eingeschaltet." if on else "MCP-Dienst ausgeschaltet.")


@router.post("/mcp/settings/config")
async def mcp_config_save(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    before = mcp.config()
    cfg = {"areas": {a: {"read": form.get(f"area_{a}_read") == "on", "write": form.get(f"area_{a}_write") == "on"}
                     for a in mcp.AREA_IDS},
           "tools": {t.name: False for t in mcp.tools() if form.get(f"tool_{t.name}") != "on"}}
    mcp.save_config(cfg)
    after = mcp.config()
    changed_areas = {a: after["areas"][a] for a in mcp.AREA_IDS if after["areas"][a] != before["areas"][a]}
    off_now = sorted(k for k in after["tools"] if k not in before["tools"])
    on_now = sorted(k for k in before["tools"] if k not in after["tools"])
    audit.log("mcp", "konfiguration_geaendert", actor=user["username"], bereiche=changed_areas or None,
              werkzeuge_aus=off_now or None, werkzeuge_an=on_now or None)
    return _back(msg="Konfiguration gespeichert.")


def _scopes_from(form) -> dict:
    return mcp.clean_scopes({a: str(form.get(f"scope_{a}") or "none") for a in mcp.AREA_IDS})


@router.post("/mcp/tokens")
async def mcp_token_save(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    label = str(form.get("label") or "").strip()
    if not label:
        return _back(error="Bitte eine Bezeichnung angeben (z.B. „Claude Desktop Laptop“).")
    scopes = _scopes_from(form)
    raw_id = str(form.get("token_id") or "")
    if raw_id.isdigit():
        token = models.get_mcp_token(int(raw_id))
        if not token:
            return _back(error="Token nicht gefunden.")
        models.update_mcp_token(token["id"], label=label[:60], scopes=json.dumps(scopes))
        audit.log("mcp", "token_geaendert", actor=user["username"], token=label, rechte=scopes)
        return _back(msg=f"Token „{label}“ gespeichert.")
    if any(t["label"].lower() == label.lower() and mcp.token_state(t) == "active" for t in models.list_mcp_tokens()):
        return _back(error=f"Ein aktives Token „{label}“ gibt es schon.")
    raw_days = str(form.get("expires_days") or "0")
    days = int(raw_days) if raw_days.isdigit() else 0
    token_id, plain = mcp.create_token(label, scopes, days or None, user["username"])
    audit.log("mcp", "token_angelegt", actor=user["username"], token=label, rechte=scopes,
              ablauf=f"{days} Tage" if days else "nie")
    key = secrets.token_urlsafe(12)
    _fresh[key] = (plain, time.time())
    return _back(msg=f"Token „{label}“ angelegt — jetzt kopieren, es wird nur einmal angezeigt.", neu=key)


@router.post("/mcp/tokens/{token_id}/revoke")
def mcp_token_revoke(request: Request, token_id: int) -> RedirectResponse:
    user = require_user(request)
    token = models.get_mcp_token(token_id)
    if token and not token["revoked_at"]:
        models.update_mcp_token(token_id, revoked_at=models.now())
        audit.log("mcp", "token_widerrufen", actor=user["username"], token=token["label"])
    return _back(msg="Token widerrufen — es funktioniert ab sofort nicht mehr.")


@router.post("/mcp/tokens/{token_id}/delete")
def mcp_token_delete(request: Request, token_id: int) -> RedirectResponse:
    user = require_user(request)
    token = models.get_mcp_token(token_id)
    if token:
        models.delete_mcp_token(token_id)
        audit.log("mcp", "token_geloescht", actor=user["username"], token=token["label"])
    return _back(msg="Token gelöscht.")
