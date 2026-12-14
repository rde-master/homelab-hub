#!/usr/bin/env sh
# Baut app/static/css/app.css aus frontend/app.css (Tailwind CSS + daisyUI).
# Nur für Entwicklung nötig — das Ergebnis ist eingecheckt, Betrieb und
# Docker-Image brauchen weder Node noch diesen Schritt.
#
#   frontend/build.sh           einmal bauen (minifiziert)
#   frontend/build.sh --watch   bei jeder Template-Änderung neu bauen
set -eu
cd "$(dirname "$0")"

TAILWIND_VERSION="v4.3.3"
BIN=".bin/tailwindcss-$TAILWIND_VERSION"

if [ ! -x "$BIN" ]; then
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64)  asset="tailwindcss-linux-x64" ;;
    Linux-aarch64) asset="tailwindcss-linux-arm64" ;;
    Darwin-arm64)  asset="tailwindcss-macos-arm64" ;;
    Darwin-x86_64) asset="tailwindcss-macos-x64" ;;
    *) echo "Keine Tailwind-Standalone-Binary für $(uname -s)-$(uname -m)" >&2; exit 1 ;;
  esac
  mkdir -p .bin
  echo "Lade Tailwind CSS $TAILWIND_VERSION …"
  curl -sSfL -o "$BIN" "https://github.com/tailwindlabs/tailwindcss/releases/download/$TAILWIND_VERSION/$asset"
  chmod +x "$BIN"
fi

if [ "${1:-}" = "--watch" ]; then
  exec "$BIN" -i app.css -o ../app/static/css/app.css --watch
fi
exec "$BIN" -i app.css -o ../app/static/css/app.css --minify
