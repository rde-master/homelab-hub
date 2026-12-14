"""Benutzer, Sitzungen, Sperrlogik. Genau ein Benutzer."""
from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone
from typing import Optional

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app import audit, models, version

SESSION_COOKIE = "domainhub_session"
SESSION_MAX_AGE = 7 * 24 * 3600  # 7 Tage
MIN_PASSWORD_LENGTH = 12
MAX_FAILURES = 5
LOCK_MINUTES = 5

_hasher = PasswordHasher()
# Fixer Dummy-Hash, damit ein unbekannter Benutzername genauso lange
# braucht wie ein falsches Passwort.
_DUMMY_HASH = PasswordHasher().hash(secrets.token_hex(16))


def _serializer() -> URLSafeTimedSerializer:
    secret_key = os.environ.get("SECRET_KEY")
    if not secret_key:
        raise RuntimeError("SECRET_KEY ist nicht gesetzt (Umgebungsvariable Pflicht)")
    return URLSafeTimedSerializer(secret_key, salt="domainhub-session")


def ensure_admin_created() -> None:
    """Erststart: genau ein Benutzer `admin` mit zufälligem Passwort.
    Das Passwort geht einmalig als abgesetzter Block nach stdout und
    niemals in die Datenbank.
    """
    if models.count_users() > 0:
        return
    password = secrets.token_urlsafe(24)  # > 24 Zeichen
    password_hash = _hasher.hash(password)
    models.create_user("admin", password_hash, seen_version=version.VERSION)   # kein „Was ist neu“ beim Erststart
    banner = (
        "\n"
        + "=" * 60
        + "\nErststart: Benutzer 'admin' wurde angelegt.\n"
        + f"Passwort: {password}\n"
        + "Dieses Passwort wird nirgends gespeichert und nur jetzt angezeigt.\n"
        + "=" * 60
        + "\n"
    )
    print(banner, flush=True)
    audit.log("system", "erststart_benutzer_angelegt", actor=None, username="admin")


def is_locked(ip: str) -> bool:
    row = models.get_login_attempt(ip)
    if not row or not row["locked_until"]:
        return False
    locked_until = datetime.fromisoformat(row["locked_until"])
    return datetime.now(timezone.utc) < locked_until


def authenticate(username: str, password: str, ip: str) -> Optional[dict]:
    if is_locked(ip):
        audit.log("auth", "anmeldung_gesperrt", actor=username, ip=ip)
        return None

    user = models.get_user_by_username(username)
    try:
        if user is None:
            _hasher.verify(_DUMMY_HASH, password)
            raise VerifyMismatchError()
        _hasher.verify(user["password_hash"], password)
    except VerifyMismatchError:
        models.register_failure(ip, LOCK_MINUTES, MAX_FAILURES)
        audit.log("auth", "anmeldung_fehlgeschlagen", actor=username, ip=ip)
        return None

    models.clear_failures(ip)
    audit.log("auth", "anmeldung_erfolgreich", actor=username, ip=ip)
    return user


def create_session_cookie(user: dict) -> str:
    return _serializer().dumps({"uid": user["id"], "v": user["session_version"]})


def verify_session_cookie(token: str) -> Optional[dict]:
    try:
        data = _serializer().loads(token, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    user = models.get_user(data.get("uid"))
    if not user or user["session_version"] != data.get("v"):
        return None
    return user


def change_password(user: dict, current_password: str, new_password: str) -> None:
    try:
        _hasher.verify(user["password_hash"], current_password)
    except VerifyMismatchError as exc:
        raise ValueError("aktuelles Passwort ist falsch") from exc
    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Passwort muss mindestens {MIN_PASSWORD_LENGTH} Zeichen haben")
    new_hash = _hasher.hash(new_password)
    models.update_user(user["id"], password_hash=new_hash)
    models.bump_session_version(user["id"])
    audit.log("auth", "passwort_geaendert", actor=user["username"])


def change_username(user: dict, current_password: str, new_username: str) -> None:
    try:
        _hasher.verify(user["password_hash"], current_password)
    except VerifyMismatchError as exc:
        raise ValueError("aktuelles Passwort ist falsch") from exc
    old_username = user["username"]
    models.update_user(user["id"], username=new_username)
    audit.log("auth", "benutzername_geaendert", actor=old_username, neuer_name=new_username)
