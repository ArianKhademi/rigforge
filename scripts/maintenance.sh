#!/usr/bin/env bash
# A static maintenance page for https://rigforge.khademi.tech while the k3s VM
# is off, served from this Mac without the VM, the tunnel config or DNS
# changing: cloudflared sends the host name to localhost:80, and with the VM
# stopped nothing else holds that port (deploy/hosted/maintenance/serve.py).
#
#   scripts/maintenance.sh on "Wednesday 9 December 2026"   install and start it
#   scripts/maintenance.sh off                              stop and remove it
#   scripts/maintenance.sh status
#   scripts/maintenance.sh preview "<back by>" [PORT]       run it in the foreground
#                                                           on PORT (default 8089)
#
# "on" runs the server as a LaunchAgent, so it outlives the shell and comes
# back after a restart until "off". Turn it on before `scripts/hosted.sh down`:
# it waits for port 80 and answers within a second of Lima releasing it.
# Turn it off before `scripts/hosted.sh up`, since Lima needs port 80 for
# the ingress when the VM starts.
#
# The page and server are copied out of the repository first: a LaunchAgent
# reading files under ~/Documents would stop at a macOS privacy prompt.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/deploy/hosted/maintenance"
LABEL="tech.khademi.rigforge-maintenance"
DIR="$HOME/Library/Application Support/Rigforge/maintenance"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/rigforge-maintenance.log"
PY=/usr/bin/python3
DOMAIN="rigforge.khademi.tech"
DOMAIN_UID="gui/$(id -u)"

# The page with the "back by" text filled in, HTML-escaped.
render() {
  "$PY" -c 'import html, sys; page = open(sys.argv[1]).read(); sys.stdout.write(page.replace("__BACK_BY__", html.escape(sys.argv[2])))' \
    "$SRC/index.html" "$1"
}

loaded() { launchctl print "$DOMAIN_UID/$LABEL" >/dev/null 2>&1; }

on() {
  local back_by="${1:?say when the site is back, e.g. \"Wednesday 9 December 2026\"}"
  mkdir -p "$DIR" "$(dirname "$PLIST")" "$(dirname "$LOG")"
  cp "$SRC/serve.py" "$DIR/serve.py"
  render "$back_by" >"$DIR/index.html"
  cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>$DIR/serve.py</string>
    <string>$DIR/index.html</string>
    <string>80</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>$LOG</string>
  <key>StandardOutPath</key><string>$LOG</string>
</dict>
</plist>
EOF
  if loaded; then launchctl bootout "$DOMAIN_UID/$LABEL" 2>/dev/null || true; fi
  launchctl bootstrap "$DOMAIN_UID" "$PLIST"
  echo "maintenance page installed (back by: $back_by); it serves port 80 once the VM releases it"
  status
}

off() {
  if loaded; then launchctl bootout "$DOMAIN_UID/$LABEL"; fi
  rm -f "$PLIST"
  # bootout returns before the process has closed its socket.
  for _ in $(seq 1 20); do
    if ! lsof -nP -iTCP:80 -sTCP:LISTEN 2>/dev/null | grep -q python; then break; fi
    sleep 0.25
  done
  echo "maintenance page removed; port 80 is free for the VM"
}

status() {
  if loaded; then echo "agent: $LABEL loaded"; else echo "agent: not loaded"; fi
  local holder
  holder="$( (lsof -nP -iTCP:80 -sTCP:LISTEN 2>/dev/null || true) | awk 'NR > 1 {print $1}' | sort -u | tr '\n' ' ')"
  echo "port 80: ${holder:-free}"
  local code
  code="$(curl -s -m 5 -o /dev/null -w '%{http_code}' -H "Host: $DOMAIN" http://127.0.0.1:80/ 2>/dev/null || true)"
  echo "local answer for $DOMAIN: ${code:-none}"
}

preview() {
  local back_by="${1:?back-by text}" port="${2:-8089}" tmp
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT
  render "$back_by" >"$tmp/index.html"
  echo "http://127.0.0.1:$port/"
  "$PY" "$SRC/serve.py" "$tmp/index.html" "$port"
}

case "${1:-}" in
on) shift; on "$@" ;;
off) off ;;
status) status ;;
preview) shift; preview "$@" ;;
*)
  sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
  ;;
esac
