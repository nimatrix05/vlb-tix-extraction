#!/usr/bin/env bash
# Startpunkt des Bild-Containers.
#   api              Lauf-Endpunkte (GET /v1/run-book ...) auf Port 8001      (Standard)
#   login            manuelle VLB-TIX-Anmeldung in einem Browser unter http://127.0.0.1:6080/vnc.html
#   <Befehl> ...     jeder bild_service-Befehl, z. B. run-book --asin 3498007122, export-katalog --all
# Alle Nutzerdaten liegen in einem eingebundenen Ordner (BILD_HOME -> /bild-home): config.json, data/, outputs/,
# logs/, input/, batches/, chatgpt_results/ und auth/ (das VLB-TIX-Browserprofil - wie ein Passwort behandeln).
set -euo pipefail
SELF="$(readlink -f "$0")"

APP_DIR="${BILD_APP_DIR:-/app}"
HOME_DIR="${BILD_HOME_DIR:-/bild-home}"
export HOME="${BILD_USER_HOME:-/tmp/bild-user}"
mkdir -p "$HOME"

mkdir -p "$HOME_DIR" 2>/dev/null || true
if [ ! -w "$HOME_DIR" ]; then
  echo "FEHLER: $HOME_DIR ist für Benutzer $(id -u) nicht beschreibbar. Unter Linux BILD_UID/BILD_GID in .env auf" \
       "die eigenen IDs setzen (id -u / id -g) oder den Ordner uid 10001 übergeben." >&2
  exit 2
fi
for d in data outputs logs input batches chatgpt_results auth; do mkdir -p "$HOME_DIR/$d"; done
chmod 700 "$HOME_DIR/auth" 2>/dev/null || true

# links app folder -> BILD_HOME (already in the image; created here when missing, e.g. in tests)
link() { [ -e "$2" ] || [ -L "$2" ] || ln -s "$1" "$2"; }
for d in data outputs logs input batches chatgpt_results; do link "$HOME_DIR/$d" "$APP_DIR/$d"; done
link "$HOME_DIR/auth" "$APP_DIR/.auth"
link "$HOME_DIR/config.json" "$APP_DIR/config.json"

if [ -d "$HOME_DIR/config.json" ]; then
  echo "FEHLER: $HOME_DIR/config.json ist ein Ordner (Docker legt einen an, wenn die Datei fehlt). Löschen und" \
       "neu starten - dann wird eine config.json aus dem Beispiel angelegt." >&2
  exit 2
fi
if [ ! -f "$HOME_DIR/config.json" ]; then
  cp "$APP_DIR/deploy/config.example.json" "$HOME_DIR/config.json"
  echo "$HOME_DIR/config.json aus dem Beispiel angelegt. VLB-TIX und Gemini bleiben aus, bis dort die" \
       "Freigabereferenzen eingetragen sind (siehe README.md)."
fi

cd "$APP_DIR"
mode="${1:-api}"
case "$mode" in
  api)
    shift || true
    exec python -m api_service runs --host 0.0.0.0 --port "${BILD_API_PORT:-8001}" "$@"
    ;;
  login)
    shift || true
    if [ -z "${VNC_PASSWORD:-}" ] || [ "${#VNC_PASSWORD}" -lt 6 ]; then
      echo "FEHLER: VNC_PASSWORD in .env setzen (6-8 Zeichen; es schützt die Browseransicht)." >&2
      exit 2
    fi
    export DISPLAY=:99
    Xvfb :99 -screen 0 1440x900x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
    for _ in $(seq 1 50); do [ -e /tmp/.X11-unix/X99 ] && break; sleep 0.1; done
    mkdir -p "$HOME/.vnc"
    x11vnc -storepasswd "$VNC_PASSWORD" "$HOME/.vnc/passwd" >/dev/null 2>&1
    x11vnc -display :99 -rfbauth "$HOME/.vnc/passwd" -localhost -rfbport 5900 -forever -shared -quiet \
           -bg -o /tmp/x11vnc.log >/dev/null 2>&1
    websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/websockify.log 2>&1 &
    echo
    echo "Browseransicht: http://127.0.0.1:${VNC_WEB_PORT:-6080}/vnc.html öffnen und verbinden (Passwort = VNC_PASSWORD)."
    echo "Dort SELBST bei VLB-TIX anmelden (inklusive MFA); dann hierher zurückkommen und Enter drücken."
    echo
    exec python -m bild_service vlbtix-login "$@"
    ;;
  help|-h|--help)
    sed -n '2,7p' "$SELF"
    exec python -m bild_service --help
    ;;
  *)
    exec python -m bild_service "$@"
    ;;
esac
