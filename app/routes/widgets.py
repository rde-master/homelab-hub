"""iOS-Widgets: Musterseite, Editor, Skript und der Abruf für Scriptable (Logik: app/widgets.py)."""
import json
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse

from app import audit
from app import models
from app import widgets
from app.web import URL_PREFIX, redirect, render, require_user

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}


def _overview() -> tuple[dict, bool]:
    return widgets.overview_provider() if widgets.overview_provider else ({"groups": []}, True)


def _hub_address(request: Request, form) -> str:
    """Adresse des Hubs fürs Skript: so, wie der Browser sie gerade nutzt (die Seite schickt
    `location.origin` mit — hinter einem Reverse Proxy kennt nur er sie sicher), sonst die der Anfrage."""
    origin = widgets.clean_origin(form.get("origin")) or str(request.base_url).rstrip("/")
    return origin + URL_PREFIX


def _layout_from(form) -> Optional[dict]:
    try:
        value = json.loads(str(form.get("layout") or ""))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _back(path: str, **params) -> RedirectResponse:
    query = urlencode({k: v for k, v in params.items() if v})
    return redirect(path + (f"?{query}" if query else ""))


def _editor_config() -> dict:
    """Was der Editor im Browser über Bausteine und Gestaltung wissen muss."""
    return {"kinds": [{"kind": k, "label": widgets.ITEM_LABELS[k]} for k in widgets.ITEM_KINDS],
            "counts": list(widgets.ISSUE_COUNTS), "max": widgets.MAX_ITEMS}


def _editor(request: Request, widget: Optional[dict], initial: dict, script: Optional[str] = None,
            error: Optional[str] = None, status_code: int = 200) -> HTMLResponse:
    overview, reliable = _overview()
    known = {a["id"] for a in widgets.areas_of(overview)}
    response = render(
        request, "widget_form.html", widget=widget, initial=initial, script=script,
        areas=widgets.areas_of(overview), gone=[a for a in initial["areas"] if a not in known],
        preview=widgets.payload(initial, overview, reliable), config=_editor_config(), w=widgets,
        msg=request.query_params.get("msg"), error=error or request.query_params.get("error"))
    response.status_code = status_code
    if script:
        response.headers["Cache-Control"] = "no-store"   # die Seite enthält das Token
    return response


# --- Musterseite und „Meine Widgets“ ----------------------------------------------------

@router.get("/widgets")
def widgets_page(request: Request) -> HTMLResponse:
    require_user(request)
    overview, reliable = _overview()
    areas = widgets.areas_of(overview)
    labels = {a["id"]: a["label"] for a in areas}
    samples = []
    for template in widgets.TEMPLATES:
        sample = {"template": template, "size": widgets.TEMPLATE_SIZES[template], "areas": [], "layout": None,
                  "name": widgets.TEMPLATE_INFO[template]["title"]}
        samples.append({**sample, **widgets.TEMPLATE_INFO[template], "preview": widgets.payload(sample, overview, reliable)})
    mine = models.list_widgets()
    for row in mine:
        row["area_labels"] = [labels.get(a, "nicht mehr vorhanden") for a in row["areas"]]
    return render(request, "widgets.html", samples=samples, mine=mine, areas=areas, w=widgets,
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/widgets/create")
async def widgets_create(request: Request) -> RedirectResponse:
    """Widget aus einer Vorlage der Musterseite."""
    user = require_user(request)
    form = await request.form()
    hub = _hub_address(request, form)
    try:
        widget_id, script = widgets.create(str(form.get("template") or ""), str(form.get("size") or ""),
                                           form.getlist("area"), hub, hub + "/api/widget")
    except widgets.WidgetError as exc:
        return _back("/widgets", error=str(exc))
    widget = models.get_widget(widget_id)
    audit.log("widgets", "angelegt", actor=user["username"], widget=widget["name"], groesse=widget["size"],
              vorlage=widget["template"])
    return _back(f"/widgets/{widget_id}", neu=widgets.keep_script(widget_id, script))


@router.post("/widgets/preview")
async def widgets_preview(request: Request) -> JSONResponse:
    """Vorschau für Editor und Musterseite: dieselbe Antwort, die das iPhone bekäme."""
    require_user(request)
    form = await request.form()
    template = str(form.get("template") or "")
    layout = _layout_from(form) if "layout" in form else None
    if "layout" in form:
        layout = widgets.parse_layout(layout)
        if layout is None:
            return JSONResponse({"message": "Das Layout ist ungültig."}, status_code=400, headers=NO_STORE)
    elif template not in widgets.TEMPLATES:
        return JSONResponse({"message": "Unbekannte Vorlage."}, status_code=400, headers=NO_STORE)
    sample = {"name": "", "template": template, "size": str(form.get("size") or ""),
              "areas": widgets.clean_areas(form.getlist("area")), "layout": layout}
    if sample["size"] not in widgets.SIZES:
        return JSONResponse({"message": "Unbekannte Größe."}, status_code=400, headers=NO_STORE)
    overview, reliable = _overview()
    return JSONResponse(widgets.payload(sample, overview, reliable), headers=NO_STORE)


# --- Editor -----------------------------------------------------------------------------

def _posted(form, fallback_name: str) -> dict:
    """Der Stand des Editors aus dem Formular — auch um ihn nach einem Fehler wieder zu zeigen."""
    layout = widgets.parse_layout(_layout_from(form))
    size = str(form.get("size") or "")
    return {"name": widgets.clean_name(form.get("name")) or fallback_name,
            "size": size if size in widgets.SIZES else "small", "areas": widgets.clean_areas(form.getlist("area")),
            "layout": layout or {"items": [dict(i) for i in widgets.BLANK_LAYOUT], "style": dict(widgets.DEFAULT_STYLE)}}


@router.get("/widgets/new")
def widget_new_form(request: Request) -> HTMLResponse:
    require_user(request)
    template = request.query_params.get("vorlage")
    known = template in widgets.TEMPLATES
    items = widgets.TEMPLATE_LAYOUTS[template] if known else widgets.BLANK_LAYOUT
    initial = {"name": widgets.TEMPLATE_INFO[template]["title"] if known else "Eigenes Widget",
               "size": widgets.TEMPLATE_SIZES[template] if known else "small", "areas": [],
               "layout": {"items": [dict(i) for i in items], "style": dict(widgets.DEFAULT_STYLE)}}
    return _editor(request, None, initial)


@router.post("/widgets/new")
async def widget_new_submit(request: Request) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    hub = _hub_address(request, form)
    try:
        widget_id, script = widgets.create("custom", str(form.get("size") or ""), form.getlist("area"), hub,
                                           hub + "/api/widget", name=str(form.get("name") or ""),
                                           layout=_layout_from(form))
    except widgets.WidgetError as exc:
        return _editor(request, None, _posted(form, "Eigenes Widget"), error=str(exc), status_code=400)
    widget = models.get_widget(widget_id)
    audit.log("widgets", "angelegt", actor=user["username"], widget=widget["name"], groesse=widget["size"],
              vorlage="custom")
    return _back(f"/widgets/{widget_id}", neu=widgets.keep_script(widget_id, script))


@router.get("/widgets/{widget_id}")
def widget_edit_form(request: Request, widget_id: int) -> HTMLResponse:
    require_user(request)
    widget = models.get_widget(widget_id)
    if not widget:
        return _back("/widgets", error="Dieses Widget gibt es nicht (mehr).")
    initial = {"name": widget["name"], "size": widget["size"], "areas": widget["areas"],
               "layout": widgets.layout_of(widget)}
    return _editor(request, widget, initial, script=widgets.take_script(request.query_params.get("neu"), widget_id))


@router.post("/widgets/{widget_id}")
async def widget_edit_submit(request: Request, widget_id: int) -> HTMLResponse:
    user = require_user(request)
    form = await request.form()
    widget = models.get_widget(widget_id)
    if not widget:
        return _back("/widgets", error="Dieses Widget gibt es nicht (mehr).")
    try:
        saved = widgets.save(widget_id, str(form.get("name") or ""), str(form.get("size") or ""),
                             form.getlist("area"), _layout_from(form))
    except widgets.WidgetError as exc:
        return _editor(request, widget, _posted(form, widget["name"]), error=str(exc), status_code=400)
    audit.log("widgets", "geaendert", actor=user["username"], widget=saved["name"], groesse=saved["size"])
    return _back(f"/widgets/{widget_id}", msg="Gesichert – das iPhone zeigt die Änderung beim nächsten Aktualisieren.")


@router.post("/widgets/{widget_id}/renew")
async def widget_renew(request: Request, widget_id: int) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    hub = _hub_address(request, form)
    try:
        script = widgets.renew(widget_id, hub, hub + "/api/widget")
    except widgets.WidgetError as exc:
        return _back("/widgets", error=str(exc))
    audit.log("widgets", "neues_skript", actor=user["username"], widget=models.get_widget(widget_id)["name"])
    return _back(f"/widgets/{widget_id}", neu=widgets.keep_script(widget_id, script))


@router.post("/widgets/{widget_id}/delete")
def widget_delete(request: Request, widget_id: int) -> RedirectResponse:
    user = require_user(request)
    widget = models.get_widget(widget_id)
    if widget:
        models.delete_widget(widget_id)
        audit.log("widgets", "widerrufen", actor=user["username"], widget=widget["name"])
    return _back("/widgets", msg="Widget widerrufen – es bekommt keine Werte mehr.")


# --- Abruf durch das Skript ---------------------------------------------------------------

@router.get("/api/widget")
def widget_api(request: Request) -> JSONResponse:
    """Blöcke und Farben für ein Widget-Token. Ohne Anmeldung: das Token ist der Zugang,
    und es öffnet nichts außer dieser einen, nur lesenden Antwort."""
    widget = widgets.by_bearer(request.headers.get("authorization"))
    if not widget:
        # `revoked` sagt dem Skript, dass die Absage vom Hub stammt — dann vergisst es seine gemerkten Werte
        return JSONResponse({"message": "Ungültiges oder widerrufenes Widget.", "revoked": True}, status_code=401,
                            headers=NO_STORE)
    models.touch_widget(widget["id"])
    return JSONResponse(widgets.current(widget), headers=NO_STORE)
