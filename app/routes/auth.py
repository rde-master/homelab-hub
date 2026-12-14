"""Anmelden und Abmelden."""
from app import audit
from app import auth
from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse

from app.web import client_ip, current_user, redirect, render

router = APIRouter()


# --- Login / Logout ---------------------------------------------------------

@router.get("/login")
def login_form(request: Request) -> HTMLResponse:
    if current_user(request):
        return redirect("/")
    return render(request, "login.html", error=None)


@router.post("/login")
async def login_submit(request: Request) -> HTMLResponse:
    form = await request.form()
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    ip = client_ip(request)
    user = auth.authenticate(username, password, ip)
    if not user:
        return render(request, "login.html", error="Benutzername oder Passwort falsch.")
    resp = redirect("/")
    token = auth.create_session_cookie(user)
    resp.set_cookie(
        auth.SESSION_COOKIE, token, max_age=auth.SESSION_MAX_AGE,
        httponly=True, samesite="lax",
    )
    return resp


@router.post("/logout")
def logout(request: Request) -> RedirectResponse:
    user = current_user(request)
    if user:
        audit.log("auth", "abmeldung", actor=user["username"])
    resp = redirect("/login")
    resp.delete_cookie(auth.SESSION_COOKIE)
    return resp
