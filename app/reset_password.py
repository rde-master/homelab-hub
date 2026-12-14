"""Notausgang im Container: `python -m app.reset_password`.

Setzt für den einzigen Benutzer ein neues zufälliges Passwort und gibt es
auf stdout aus. Invalidiert dabei alle bestehenden Sitzungen.
"""
from __future__ import annotations

import secrets
import sys

from argon2 import PasswordHasher

from app import audit, models


def main() -> int:
    users = models.count_users()
    if users == 0:
        print("Kein Benutzer vorhanden. Starte die Anwendung einmal, um den "
              "Erststart-Benutzer anzulegen.", file=sys.stderr)
        return 1

    with models.connect() as conn:
        row = conn.execute("SELECT * FROM users LIMIT 1").fetchone()
    user = dict(row)

    password = secrets.token_urlsafe(24)
    password_hash = PasswordHasher().hash(password)
    models.update_user(user["id"], password_hash=password_hash)
    models.bump_session_version(user["id"])
    audit.log("auth", "passwort_zurueckgesetzt", actor=user["username"])

    print("\n" + "=" * 60)
    print(f"Neues Passwort für '{user['username']}': {password}")
    print("Alle bestehenden Sitzungen wurden ungültig gemacht.")
    print("=" * 60 + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
