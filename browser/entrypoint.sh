#!/usr/bin/env bash
set -euo pipefail

export DISPLAY=:99
PROFILE=/data/user-data

mkdir -p "$PROFILE"
# Leftovers from a previous container: the hostname changes, so Chromium would
# think another machine owns the profile and refuse to start.
rm -f "$PROFILE"/Singleton* "$PROFILE"/DevToolsActivePort /tmp/.X99-lock /tmp/.X11-unix/X99

Xvfb "$DISPLAY" -screen 0 "${SCREEN_WIDTH:-1440}x${SCREEN_HEIGHT:-900}x24" >/tmp/xvfb.log 2>&1 &
for _ in $(seq 1 50); do
  [ -S /tmp/.X11-unix/X99 ] && break
  sleep 0.1
done
if [ ! -S /tmp/.X11-unix/X99 ]; then
  cat /tmp/xvfb.log >&2
  exit 1
fi

fluxbox >/tmp/fluxbox.log 2>&1 &
setxkbmap -layout us >/tmp/setxkbmap.log 2>&1 || true
# Any web page open on the host can reach a loopback WebSocket, so binding to
# 127.0.0.1 is not enough: the screen needs a password. Made once, kept with the profile.
VNC_PASSWORD_FILE="$PROFILE/.vnc-password"
if [ ! -s "$VNC_PASSWORD_FILE" ]; then
  (umask 077; python3 -c 'import secrets; print(secrets.token_hex(4))' >"$VNC_PASSWORD_FILE")
fi
x11vnc -display "$DISPLAY" -localhost -forever -shared -passwdfile "$VNC_PASSWORD_FILE" -rfbport 5900 -xkb >/tmp/x11vnc.log 2>&1 &
websockify --web=/usr/share/novnc/ 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
python3 /usr/local/bin/cdp-relay >/tmp/cdp-relay.log 2>&1 &

# --no-sandbox: the container runs as root and Chromium will not start otherwise.
exec chromium \
  --no-sandbox \
  --no-first-run \
  --no-default-browser-check \
  --disable-default-apps \
  --disable-sync \
  --user-data-dir="$PROFILE" \
  --remote-debugging-port=9222 \
  --lang="${BROWSER_LANG:-zh-CN}" \
  --window-size="${SCREEN_WIDTH:-1440},${SCREEN_HEIGHT:-900}" \
  --start-maximized \
  about:blank
