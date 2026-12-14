"""Home Assistant: Einstellungen, Verbindungstest, Übertragung, Testnachricht (Logik: app/homeassistant.py)."""
from app import audit
from app import homeassistant
from app import scheduler
from app import settings
from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from urllib.parse import urlencode

from app.web import redirect, render, require_user

router = APIRouter()


# --- Home Assistant (Sensoren übertragen, Benachrichtigungen, app/homeassistant.py) ---

@router.get("/homeassistant")
def homeassistant_page(request: Request) -> HTMLResponse:
    require_user(request)
    values = settings.all_effective()
    info, services, connect_error, preview = None, [], None, []
    if homeassistant.configured():
        try:
            client = homeassistant.build_client()
            try:
                info = client.info()
                services = client.notify_services()
            finally:
                client.close()
        except (homeassistant.HomeAssistantError, ValueError) as exc:
            connect_error = str(exc)
    try:
        _, preview, _ = homeassistant.collect()
    except homeassistant.HomeAssistantError:
        preview = []
    chosen = homeassistant.notify_targets()
    known = [homeassistant.PERSISTENT] + [s for s in services if s != homeassistant.PERSISTENT]
    return render(request, "homeassistant.html", values=values, configured=homeassistant.configured(),
                  has_token=bool(values["ha_token"]), info=info, connect_error=connect_error,
                  services=known + [s for s in chosen if s not in known], chosen=chosen,
                  kinds=homeassistant.KINDS, chosen_kinds=homeassistant.notify_kinds(),
                  last=homeassistant.memory().get("last"), preview=preview, prefix=homeassistant.prefix(),
                  event_type=homeassistant.EVENT_TYPE, persistent=homeassistant.PERSISTENT,
                  examples=homeassistant.examples(),
                  msg=request.query_params.get("msg"), error=request.query_params.get("error"))


@router.post("/homeassistant/settings")
async def homeassistant_settings(request: Request) -> RedirectResponse:
    user = require_user(request)
    form = await request.form()
    url = str(form.get("ha_url") or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        return redirect("/homeassistant?" + urlencode({"error": "Die Adresse muss mit http:// oder https:// beginnen."}))
    hub_url = str(form.get("ha_hub_url") or "").strip().rstrip("/")
    if hub_url and not hub_url.startswith(("http://", "https://")):
        return redirect("/homeassistant?" + urlencode({"error": "Die Adresse des Hubs muss mit http:// oder https:// beginnen."}))
    before = settings.all_effective()
    token = str(form.get("ha_token") or "").strip()
    if token:
        settings.set("ha_token", settings.encrypt_secret(token))
    minutes = str(form.get("ha_push_minutes") or "").strip()
    services = [str(v).strip().removeprefix("notify.") for v in form.getlist("notify_service")]
    services += [part.strip().removeprefix("notify.") for part in str(form.get("notify_extra") or "").split(",")]
    values = {
        "ha_url": url, "ha_hub_url": hub_url,
        "ha_prefix": homeassistant.slug(form.get("ha_prefix")) or settings.DEFAULTS["ha_prefix"],
        "ha_push_minutes": str(max(1, int(minutes))) if minutes.isdigit() else before["ha_push_minutes"],
        "ha_notify_services": ",".join(dict.fromkeys(s for s in services if s)),
        "ha_notify_kinds": ",".join(k for k in homeassistant.KINDS if k in form.getlist("kind")),
    }
    for key in ("ha_enabled", "ha_verify_tls", "ha_push_machines", "ha_push_services", "ha_fire_events", "mqtt_tls"):
        values[key] = "1" if form.get(key) == "on" else "0"
    port = str(form.get("mqtt_port") or "").strip()
    values.update({
        "ha_transport": "mqtt" if form.get("ha_transport") == "mqtt" else "rest",
        "mqtt_host": str(form.get("mqtt_host") or "").strip(),
        "mqtt_port": port if port.isdigit() and 0 < int(port) < 65536 else before["mqtt_port"],
        "mqtt_username": str(form.get("mqtt_username") or "").strip(),
        "mqtt_discovery": str(form.get("mqtt_discovery") or "").strip().strip("/") or settings.DEFAULTS["mqtt_discovery"],
    })
    if values["ha_transport"] == "mqtt" and not values["mqtt_host"]:
        return redirect("/homeassistant?" + urlencode({"error": "Für MQTT fehlt der Broker."}) + "#mqtt")
    if before["ha_transport"] != values["ha_transport"]:
        homeassistant.switch_transport(before["ha_transport"])   # mit den alten Einstellungen abräumen
    mqtt_password = str(form.get("mqtt_password") or "")
    if mqtt_password:
        settings.set("mqtt_password", settings.encrypt_secret(mqtt_password))
    for key, value in values.items():
        settings.set(key, value)
    if before["ha_url"] != url:
        homeassistant.forget()   # andere Installation: nichts Altes melden, alles neu senden
    scheduler.reschedule_homeassistant()
    changed = sorted(k for k, v in values.items() if before[k] != v) + (["ha_token"] if token else [])
    if changed:
        audit.log("homeassistant", "einstellungen_geaendert", actor=user["username"], schluessel=changed)
    return redirect("/homeassistant?" + urlencode({"msg": "Gespeichert."}))


@router.post("/homeassistant/check")
def homeassistant_check(request: Request) -> RedirectResponse:
    require_user(request)
    from app import mqtt
    mqtt_text = ""
    if mqtt.active():
        try:
            mqtt_text = " " + mqtt.check() + "."
        except (mqtt.MqttError, ValueError) as exc:
            return redirect("/homeassistant?" + urlencode({"error": str(exc)}) + "#mqtt")
        if not homeassistant.configured():
            return redirect("/homeassistant?" + urlencode({"msg": mqtt_text.strip() + " Ohne Adresse und Token gibt es nur Sensoren, keine Benachrichtigungen."}))
    try:
        client = homeassistant.build_client()
        try:
            info = client.info()
        finally:
            client.close()
    except (homeassistant.HomeAssistantError, ValueError) as exc:
        return redirect("/homeassistant?" + urlencode({"error": str(exc)}))
    return redirect("/homeassistant?" + urlencode({
        "msg": f"Verbindung steht: {info.get('name') or 'Home Assistant'}, Version {info.get('version') or 'unbekannt'}." + mqtt_text}))


@router.post("/homeassistant/push")
def homeassistant_push(request: Request) -> RedirectResponse:
    user = require_user(request)
    result = homeassistant.push(trigger="manual", actor=user["username"])
    if not result["ok"]:
        return redirect("/homeassistant?" + urlencode({"error": "Übertragung fehlgeschlagen: " + (result["error"] or "")}))
    text = (f"{result['entities']} Sensoren übertragen ({result['changed']} gesendet"
            + (f", {result['removed']} entfernt" if result["removed"] else "") + ")"
            + (f", {result['sent']} Benachrichtigung(en)" if result["sent"] else "") + ".")
    if result["error"]:
        return redirect("/homeassistant?" + urlencode({"msg": text, "error": result["error"]}))
    return redirect("/homeassistant?" + urlencode({"msg": text}))


@router.post("/homeassistant/test")
def homeassistant_test(request: Request) -> RedirectResponse:
    user = require_user(request)
    if not homeassistant.notify_targets():
        return redirect("/homeassistant?" + urlencode({"error": "Erst einen Benachrichtigungsdienst auswählen und speichern."}))
    try:
        sent, errors = homeassistant.send_test(actor=user["username"])
    except (homeassistant.HomeAssistantError, ValueError) as exc:
        return redirect("/homeassistant?" + urlencode({"error": str(exc)}))
    params = {"msg": f"Testnachricht an {sent} Dienst(e) gesendet."} if sent else {}
    if errors:
        params["error"] = "; ".join(errors)
    return redirect("/homeassistant?" + urlencode(params))
