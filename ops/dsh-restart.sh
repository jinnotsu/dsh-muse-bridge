#!/bin/sh
# dsh-restart.sh — restart DSH web safely and write the new token URL out.
#
# Usage: sh ~/dsh-restart.sh [seconds to wait before stopping]
#
# Configuration comes from the environment contract (see <repo>/.env.example):
# real environment variable > .env > built-in default. This script reads:
#   DSH_BASE_URL / DSH_HOST / DSH_PORT   endpoint to stop and probe
#   DSH_TOKEN_LOGS                       colon-separated logs to scan
#   DSH_PROJECTS_DIR                     default working directory
#   DSH_LAST_URL_FILE                    the URL carrier file to write
#   DSH_WINDOWS_HOME                     Windows home (desktop shortcut files)
#   DSH_TAILNET_HOST                     --trusted-host; REQUIRED
# A standard layout with DSH_TAILNET_HOST set behaves exactly like before.

set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
DSH_OPS_DIR=$SCRIPT_DIR
. "$SCRIPT_DIR/dsh-env.sh"

dsh_env_load
dsh_env_defaults

WAIT="${1:-0}"
case $WAIT in
  ''|*[!0-9]*) printf 'usage: %s [seconds]\n' "$0" >&2; exit 2 ;;
esac

PORT=$(dsh_env_url_port)
HOST=$(dsh_env_url_host)
TOKLOG=$(printf '%s' "$DSH_TOKEN_LOGS" | cut -d: -f1)
URLFILE=${DSH_LAST_URL_FILE:-$HOME/dsh-url.txt}

dsh_env_require_tailnet
TRUSTED=$DSH_TAILNET_HOST

printf 'env file: %s\n' "${DSH_OPS_ENV_FILE:-<none>}"
printf 'endpoint: %s:%s (log: %s, url file: %s)\n' "$HOST" "$PORT" "$TOKLOG" "$URLFILE"

sleep "$WAIT"

port_free() {
  ! python3 -c "import socket,sys; s=socket.socket(); s.settimeout(0.5); sys.exit(0 if s.connect_ex((sys.argv[1],int(sys.argv[2])))==0 else 1)" "$HOST" "$PORT" 2>/dev/null
}

# 1. Stop the existing web runtime.
OLD=$(pgrep -f "bin/dsh web --no-open" | head -1 || true)
if [ -n "${OLD:-}" ]; then
  kill "$OLD" 2>/dev/null
  for _ in $(seq 1 60); do port_free && break; sleep 0.5; done
  port_free || kill -9 "$OLD" 2>/dev/null
  sleep 1
fi

# 2. Start it again with the same settings.
DSH_BIN=$(dsh_env_find_dsh) || {
  printf 'ERROR: cannot find the dsh executable (PATH, ~/.local/bin, ~/.local/share/dsh-node/bin).\n' >&2
  exit 1
}
cd "$DSH_PROJECTS_DIR" 2>/dev/null || cd "$HOME" || exit 1
: > "$TOKLOG" 2>/dev/null || true
setsid nohup "$DSH_BIN" web --no-open --trusted-host "$TRUSTED" >>"$TOKLOG" 2>&1 </dev/null &
disown 2>/dev/null || true

# 3. Wait for the launch URL.
URL=""
for _ in $(seq 1 120); do
  URL=$(grep -oE 'http://[^[:space:]]+' "$TOKLOG" 2>/dev/null | head -1)
  [ -n "$URL" ] && break
  sleep 1
done

if [ -z "$URL" ]; then
  {
    printf '起動に失敗しました。%s を確認してください。\n' "$TOKLOG"
    tail -20 "$TOKLOG" 2>/dev/null
  } > "$URLFILE"
  exit 1
fi

# 4. Rewrite the loopback host as the tailnet name and save it.
case $URL in
  *"$HOST:$PORT"*)
    _prefix=${URL%%"$HOST:$PORT"*}
    _suffix=${URL#*"$HOST:$PORT"}
    TAIL_URL="$_prefix$TRUSTED$_suffix" ;;
  *) TAIL_URL=$URL ;;
esac
mkdir -p "$(dirname -- "$URLFILE")" 2>/dev/null || true
printf '%s\n' "$TAIL_URL" > "$URLFILE"

# 5. Best effort: the Windows desktop shortcut files, when that home exists.
WIN_HOME=$(dsh_env_windows_home) || WIN_HOME=""
if [ -n "$WIN_HOME" ] && [ -d "$WIN_HOME/Desktop" ]; then
  printf '%s\n' "$TAIL_URL" > "$WIN_HOME/Desktop/dsh-url.txt"
  {
    echo "[InternetShortcut]"
    echo "URL=$TAIL_URL"
  } > "$WIN_HOME/Desktop/DSH.url"
  chmod 644 "$WIN_HOME/Desktop/dsh-url.txt" "$WIN_HOME/Desktop/DSH.url" 2>/dev/null
else
  printf 'note: Windows desktop not found (set DSH_WINDOWS_HOME); skipped the .url shortcut\n' >&2
fi

printf 'OK %s\n' "$TAIL_URL"
