#!/bin/sh
# Startet als root nur, um die Rechte des Datenordners zu richten (ein
# frisch angelegtes ./data oder ein neues Volume gehört root), und gibt sie
# dann ab: Die Anwendung selbst läuft als unprivilegierter Benutzer.
set -e
DATA_DIR="${DATA_DIR:-/data}"
APP_USER="${APP_USER:-app}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR"
    echo "[entrypoint] $DATA_DIR gehört $(stat -c %U:%G "$DATA_DIR") (Rechte $(stat -c %a "$DATA_DIR"))"
    if [ "$(stat -c %U "$DATA_DIR")" != "$APP_USER" ]; then
        chown -R "$APP_USER": "$DATA_DIR" \
            || echo "[entrypoint] WARNUNG: chown auf $DATA_DIR fehlgeschlagen (NFS/CIFS ohne Rechteänderung?)" >&2
    fi
    if ! setpriv --reuid="$(id -u "$APP_USER")" --regid="$(id -g "$APP_USER")" --init-groups \
            sh -c "touch '$DATA_DIR/.schreibtest' && rm -f '$DATA_DIR/.schreibtest'"; then
        echo "[entrypoint] FEHLER: $APP_USER darf in $DATA_DIR nicht schreiben." >&2
        echo "[entrypoint] Prüfen: Volume schreibgeschützt (:ro)? SELinux (Volume mit :Z)? NFS mit root_squash?" >&2
    fi
    # setpriv ändert HOME nicht: ohne das zeigte es weiter auf /root, und Ansible/ssh
    # scheiterten am Anlegen von ~/.ansible bzw. ~/.ssh.
    HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
    export HOME USER="$APP_USER" LOGNAME="$APP_USER"
    exec setpriv --reuid="$(id -u "$APP_USER")" --regid="$(id -g "$APP_USER")" --init-groups "$@"
fi
exec "$@"
