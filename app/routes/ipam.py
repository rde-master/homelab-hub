"""IP-Adressen: Netze, Bereiche, Reservierungen (Logik: app/ipam.py)."""
from app import audit
from app import ipam
from app import models
from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from typing import Optional
from urllib.parse import urlencode

from app.web import redirect, render, require_user

router = APIRouter()


# --- IP-Adressen ----------------------------------------------------------

def _ipam_form(form) -> dict:
    return {k: str(form.get(k, "")) for k in
            ("name", "network", "range_start", "range_end", "gateway", "vlan", "color", "note",
             "label", "address", "address_end", "mac", "virtual", "kind", "planned_type", "due")}


@router.get("/ipam")
def ipam_page(request: Request) -> HTMLResponse:
    require_user(request)
    data = ipam.overview()
    fixed = [r for r in models.list_ip_reservations() if r.get("kind") != "planned"]
    return render(request, "ipam.html", **data, reservations=fixed, categories=models.list_ip_categories(),
                  planned_types=ipam.PLANNED_TYPES, planned_states=ipam.PLANNED_STATES,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/ipam/new")
def ipam_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    prefill = {"network": request.query_params.get("network", ""), "color": "primary"}
    return render(request, "ipam_form.html", category=None, values=prefill, colors=ipam.COLORS)


@router.post("/ipam/new")
async def ipam_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    values = _ipam_form(await request.form())
    fields, error = ipam.validate_category(values)
    if error:
        return render(request, "ipam_form.html", category=None, values=values, colors=ipam.COLORS, error=error)
    category_id = models.create_ip_category(**fields)
    audit.log("ipam", "kategorie_angelegt", actor=user["username"], name=fields["name"], network=fields["network"])
    return redirect(f"/ipam/{category_id}?msg=Kategorie angelegt.")


@router.get("/ipam/{category_id}")
def ipam_detail(request: Request, category_id: int) -> HTMLResponse:
    require_user(request)
    summary = ipam.detail(category_id)
    if not summary:
        return redirect("/ipam?error=Kategorie nicht gefunden.")
    show_all = request.query_params.get("all") == "1" and summary["full_list_possible"]
    rows = ipam.full_list(summary) if show_all else summary["addresses"]
    return render(request, "ipam_detail.html", s=summary, rows=rows, show_all=show_all,
                  planned_types=ipam.PLANNED_TYPES,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.get("/ipam/{category_id}/edit")
def ipam_edit_form(request: Request, category_id: int) -> HTMLResponse:
    require_user(request)
    category = models.get_ip_category(category_id)
    if not category:
        return redirect("/ipam?error=Kategorie nicht gefunden.")
    values = {k: ("" if v is None else str(v)) for k, v in category.items()}
    return render(request, "ipam_form.html", category=category, values=values, colors=ipam.COLORS)


@router.post("/ipam/{category_id}/edit")
async def ipam_edit_submit(request: Request, category_id: int) -> HTMLResponse:
    user = require_user(request)
    category = models.get_ip_category(category_id)
    if not category:
        return redirect("/ipam?error=Kategorie nicht gefunden.")
    values = _ipam_form(await request.form())
    fields, error = ipam.validate_category(values)
    if error:
        return render(request, "ipam_form.html", category=category, values=values, colors=ipam.COLORS, error=error)
    models.update_ip_category(category_id, **fields)
    changes = {k: v for k, v in fields.items() if category.get(k) != v}
    audit.log("ipam", "kategorie_geaendert", actor=user["username"], name=fields["name"], changes=changes)
    return redirect(f"/ipam/{category_id}?msg=Gespeichert.")


@router.post("/ipam/{category_id}/delete")
def ipam_delete(request: Request, category_id: int) -> RedirectResponse:
    user = require_user(request)
    category = models.get_ip_category(category_id)
    if category:
        models.delete_ip_category(category_id)
        audit.log("ipam", "kategorie_geloescht", actor=user["username"], name=category["name"],
                  network=category["network"])
    return redirect("/ipam?msg=Kategorie gelöscht.")


def _ipam_back(form, msg: Optional[str] = None, error: Optional[str] = None) -> RedirectResponse:
    back = str(form.get("next") or "/ipam")
    if back == "attention":
        back = "/attention"
    elif not back.startswith("/ipam"):
        back = "/ipam"
    sep = "&" if "?" in back else "?"
    return redirect(back + sep + urlencode({"msg": msg} if msg else {"error": error}))


MAX_PLANNED_AT_ONCE = 32


@router.post("/ipam/reservations/new")
async def ipam_reservation_new(request: Request) -> RedirectResponse:
    """Feste Reservierung oder Vormerkung für Neues. Eine Vormerkung ohne Adresse, aber mit
    Kategorie nimmt die nächste(n) freie(n) Adresse(n) dort (`count`, höchstens 32)."""
    user = require_user(request)
    form = await request.form()
    values = _ipam_form(form)
    planned = values["kind"] == "planned"
    raw_category = str(form.get("category_id") or "")
    raw_count = str(form.get("count") or "1")
    count = max(1, min(MAX_PLANNED_AT_ONCE, int(raw_count))) if raw_count.isdigit() else 1
    if planned and not values["address"].strip() and raw_category.isdigit():
        category = models.get_ip_category(int(raw_category))
        if not category:
            return _ipam_back(form, error="Kategorie nicht gefunden.")
        addresses = ipam.free_addresses(category["id"], count)
        if len(addresses) < count:
            return _ipam_back(form, error=f"In „{category['name']}“ sind nur noch {len(addresses)} Adressen frei.")
    else:
        addresses = [values["address"]]
    created = []
    for index, address in enumerate(addresses):
        label = values["label"] if len(addresses) == 1 else f"{values['label'].strip()} ({index + 1}/{len(addresses)})"
        fields, error = ipam.validate_reservation({**values, "address": address, "label": label})
        if error:
            return _ipam_back(form, error=error)
        if planned:
            clash = ipam.taken_by_reservation(fields["address"], fields["address_end"])
            if clash:
                what = "vorgemerkt" if clash.get("kind") == "planned" else "reserviert"
                return _ipam_back(form, error=f"{fields['address']} ist schon {what}: {clash['label']}")
            usage, _ = ipam.collect_usage(include_unifi=False)
            start = ipam.parse_ip(fields["address"])
            end = ipam.parse_ip(fields["address_end"]) or start
            busy = next((u for v in range(int(start), min(int(end), int(start) + 4095) + 1)
                         if (u := usage.get((start.version, v))) and u["status"] == "used"), None)
            if busy:
                return _ipam_back(form, error=f"{busy['ip']} ist schon belegt: {busy['label']}")
        models.create_ip_reservation(**fields, created_by=user["username"])
        created.append(fields)
    first, last = created[0], created[-1]
    span = first["address"] + (f" – {last['address_end'] or last['address']}" if len(created) > 1 or first["address_end"] else "")
    audit.log("ipam", "vormerkung_angelegt" if planned else "reservierung_angelegt", actor=user["username"],
              label=values["label"], adressen=[c["address"] for c in created], address_end=first["address_end"],
              art=first["planned_type"], bis=first["due"])
    return _ipam_back(form, msg=(f"Vorgemerkt für {values['label'].strip()}: " if planned else "Reserviert: ") + span)


@router.post("/ipam/reservations/{reservation_id}/delete")
async def ipam_reservation_delete(request: Request, reservation_id: int) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    reservation = models.get_ip_reservation(reservation_id)
    planned = bool(reservation) and reservation.get("kind") == "planned"
    if reservation:
        models.delete_ip_reservation(reservation_id)
        audit.log("ipam", "vormerkung_aufgehoben" if planned else "reservierung_geloescht", actor=user["username"],
                  label=reservation["label"], address=reservation["address"])
    return _ipam_back(form, msg="Vormerkung aufgehoben." if planned else "Reservierung aufgehoben.")


@router.get("/ipam/{category_id}/next-free")
def ipam_next_free(request: Request, category_id: int) -> JSONResponse:
    require_user(request)
    return JSONResponse({"address": ipam.next_free_in(category_id)})
