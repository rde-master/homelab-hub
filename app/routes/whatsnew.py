"""Was ist neu: Seite mit den Neuerungen je Version und das Abhaken des Fensters (Inhalt: app/whatsnew.py)."""
from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import Response

from app import whatsnew
from app.web import render, require_user

router = APIRouter()


@router.get("/whatsnew")
def whatsnew_page(request: Request) -> HTMLResponse:
    """Alle Neuerungen; was seit dem letzten Besuch dazukam, ist markiert. Wer die Seite
    öffnet, hat alles gesehen — das Fenster kommt danach nicht mehr."""
    user = require_user(request)
    releases = whatsnew.releases(user.get("seen_version"))
    whatsnew.mark_seen(user)
    return render(request, "whatsnew.html", releases=releases)


@router.post("/whatsnew/seen")
def whatsnew_seen(request: Request) -> Response:
    """Das Fenster wurde geschlossen."""
    whatsnew.mark_seen(require_user(request))
    return Response(status_code=204)
