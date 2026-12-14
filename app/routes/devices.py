"""Geräte im Netz: was UniFi sieht, neue Geräte abhaken (Logik: app/devices.py)."""
from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse

from app import attention
from app import audit
from app import devices
from app import discover
from app import models
from app import settings
from app.web import redirect, render, require_user

router = APIRouter()


def _back(msg: str = "", error: str = "", page: str = "/devices") -> RedirectResponse:
    params = {k: v for k, v in (("msg", msg), ("error", error)) if v}
    return redirect(page + (f"?{urlencode(params)}" if params else ""))


@router.get("/devices")
def devices_page(request: Request) -> HTMLResponse:
    require_user(request)
    devices.settle()   # was inzwischen als Maschine im Hub steht, ist nicht mehr neu
    return render(request, "devices.html", data=devices.overview(), age=discover.age(),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/devices/ack")
async def devices_ack(request: Request) -> RedirectResponse:
    """„Kenne ich“: einzelne Geräte (`id`, mehrfach) oder alle neuen (`all=1`)."""
    user = require_user(request)
    form = await request.form()
    ids = None if form.get("all") == "1" else [int(v) for v in form.getlist("id") if str(v).isdigit()]
    names = [d["name"] or d["mac"] for d in models.list_net_devices("new") if ids is None or d["id"] in ids]
    count = devices.acknowledge(ids)
    if count:
        audit.log("system", "geraete_bekannt", actor=user["username"], geraete=names[:40], anzahl=count)
        attention.reset()
    return _back(msg=f"{count} Gerät{'e' if count != 1 else ''} als bekannt vermerkt" if count else "",
                 error="" if count else "Kein neues Gerät ausgewählt.",
                 page="/attention" if form.get("next") == "attention" else "/devices")


@router.post("/devices/{device_id}/forget")
def devices_forget(request: Request, device_id: int) -> RedirectResponse:
    """Gerät aus der Liste nehmen. Taucht es wieder auf, gilt es als neu."""
    user = require_user(request)
    device = models.get_net_device(device_id)
    if device:
        models.delete_net_device(device_id)
        audit.log("system", "geraet_vergessen", actor=user["username"], geraet=device["name"] or device["mac"])
        attention.reset()
    return _back(msg="Gerät vergessen — taucht es wieder auf, gilt es als neu.")


@router.post("/devices/settings")
async def devices_settings(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    value = "1" if form.get("devices_watch") == "on" else "0"
    if settings.get("devices_watch") != value:
        settings.set("devices_watch", value)
        audit.log("settings", "einstellung_geaendert", actor=user["username"], schluessel="devices_watch", neu=value)
    return _back(msg="Gespeichert — neue Geräte werden " + ("gemeldet." if value == "1" else "nur noch still gemerkt."))
