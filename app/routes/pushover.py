"""Pushover: Einstellungen, Prüfung der Zugangsdaten, Testnachricht (Logik: app/pushover.py)."""
from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse

from app import audit
from app import homeassistant
from app import pushover
from app import scheduler
from app import settings
from app.web import redirect, render, require_user

router = APIRouter()


def _back(msg: str = "", error: str = "") -> RedirectResponse:
    params = {k: v for k, v in (("msg", msg), ("error", error)) if v}
    return redirect("/pushover" + (f"?{urlencode(params)}" if params else ""))


@router.get("/pushover")
def pushover_page(request: Request) -> HTMLResponse:
    require_user(request)
    values = settings.all_effective()
    return render(request, "pushover.html", values=values, configured=pushover.configured(), enabled=pushover.enabled(),
                  has_token=bool(values["pushover_token"]), has_user=bool(values["pushover_user"]),
                  kinds=homeassistant.KINDS, chosen_kinds=pushover.kinds(), last=pushover.memory().get("last"),
                  minutes=scheduler.PUSHOVER_MINUTES, urgent_kinds=pushover.URGENT_KINDS,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/pushover/settings")
async def pushover_settings(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    hub_url = str(form.get("ha_hub_url") or "").strip().rstrip("/")
    if hub_url and not hub_url.startswith(("http://", "https://")):
        return _back(error="Die Adresse des Hubs muss mit http:// oder https:// beginnen.")
    before = settings.all_effective()
    changed = []
    for key in ("pushover_token", "pushover_user"):
        secret = str(form.get(key) or "").strip()
        if secret:
            settings.set(key, settings.encrypt_secret(secret))
            changed.append(key)
    values = {
        "pushover_enabled": "1" if form.get("pushover_enabled") == "on" else "0",
        "pushover_urgent": "1" if form.get("pushover_urgent") == "on" else "0",
        "pushover_device": str(form.get("pushover_device") or "").strip()[:25],
        "pushover_kinds": ",".join(k for k in homeassistant.KINDS if k in form.getlist("kind")),
        "ha_hub_url": hub_url,
    }
    for key, value in values.items():
        settings.set(key, value)
    changed += sorted(k for k, v in values.items() if before[k] != v)
    if "pushover_user" in changed or (values["pushover_enabled"] == "1" and before["pushover_enabled"] != "1"):
        pushover.forget()   # neu eingeschaltet oder anderer Empfänger: nichts Altes melden
    scheduler.reschedule_pushover()
    if changed:
        audit.log("pushover", "einstellungen_geaendert", actor=user["username"], schluessel=changed)
    if values["pushover_enabled"] == "1" and not pushover.configured():
        return _back(error="Gespeichert — zum Senden fehlen noch Anwendungs-Token und Benutzerschlüssel.")
    return _back(msg="Gespeichert.")


@router.post("/pushover/check")
def pushover_check(request: Request) -> RedirectResponse:
    require_user(request)
    try:
        return _back(msg=pushover.check() + ".")
    except pushover.PushoverError as exc:
        return _back(error=str(exc))


@router.post("/pushover/test")
def pushover_test(request: Request) -> RedirectResponse:
    user = require_user(request)
    try:
        pushover.send_test(actor=user["username"])
    except pushover.PushoverError as exc:
        return _back(error=str(exc))
    return _back(msg="Testnachricht gesendet.")


@router.post("/pushover/run")
def pushover_run(request: Request) -> RedirectResponse:
    """Jetzt nachsehen, ob es etwas zu melden gibt (sonst alle paar Minuten im Hintergrund)."""
    user = require_user(request)
    result = pushover.run(trigger="manual", actor=user["username"])
    if result["error"]:
        return _back(error=result["error"])
    return _back(msg=f"{result['events']} Ereignis(se) seit dem letzten Mal, {result['sent']} Benachrichtigung(en) gesendet.")
