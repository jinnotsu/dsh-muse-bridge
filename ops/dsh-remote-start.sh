#!/bin/sh
# dsh-remote-start.sh — called over SSH from the operator PC.
#
# Makes sure DSH web is running WITH --trusted-host (restarting it if the
# running instance was started without it) and prints the authenticated
# tailnet URL on one line.
#
# Configuration: same environment contract as the other ops scripts
# (environment > .env > default). Required: DSH_TAILNET_HOST.
# Read here: DSH_BASE_URL/DSH_HOST/DSH_PORT, DSH_TOKEN_LOGS,
# DSH_PROJECTS_DIR, DSH_WINDOWS_HOME (URL fallback carrier).

set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
DSH_OPS_DIR=$SCRIPT_DIR
. "$SCRIPT_DIR/dsh-env.sh"

dsh_env_load
dsh_env_defaults

PORT=$(dsh_env_url_port)
HOST=$(dsh_env_url_host)
TOKLOG=$(printf '%s' "$DSH_TOKEN_LOGS" | cut -d: -f1)

# Windows launcher carrier: the historical fallback when the log has no token.
URLFILE=$(dsh_env_windows_url_file) || URLFILE=""

dsh_env_require_tailnet
TSNAME=$DSH_TAILNET_HOST

RUNNING=$(pgrep -f 'bin/ds[h] web' 2>/dev/null | head -1)
NEED_START=1

if [ -n "$RUNNING" ]; then
  if tr '\0' ' ' < "/proc/$RUNNING/cmdline" 2>/dev/null | grep -q -- '--trusted-host'; then
    NEED_START=0
  else
    kill "$RUNNING" 2>/dev/null
    for _ in $(seq 1 20); do kill -0 "$RUNNING" 2>/dev/null || break; sleep 1; done
    kill -9 "$RUNNING" 2>/dev/null
    for _ in $(seq 1 20); do
      ss -ltn 2>/dev/null | grep -q "$HOST:$PORT " || break
      sleep 1
    done
  fi
fi

if [ "$NEED_START" = "1" ]; then
  DSH_BIN=$(dsh_env_find_dsh) || {
    printf 'ERROR: cannot find the dsh executable (PATH, ~/.local/bin, ~/.local/share/dsh-node/bin).\n' >&2
    exit 1
  }
  : > "$TOKLOG" 2>/dev/null || true
  cd "$DSH_PROJECTS_DIR" 2>/dev/null || cd "$HOME" || exit 1
  setsid nohup "$DSH_BIN" web --no-open --trusted-host "$TSNAME" >> "$TOKLOG" 2>&1 < /dev/null &
  for _ in $(seq 1 60); do
    grep -q 'token=' "$TOKLOG" 2>/dev/null && ss -ltn 2>/dev/null | grep -q "$HOST:$PORT " && break
    sleep 1
  done
fi

TOK=$(grep -o 'token=[A-Za-z0-9_-]*' "$TOKLOG" 2>/dev/null | tail -1 | cut -d= -f2)
if [ -z "$TOK" ] && [ -n "$URLFILE" ] && [ -f "$URLFILE" ]; then
  TOK=$(grep -o 'token=[A-Za-z0-9_-]*' "$URLFILE" 2>/dev/null | tail -1 | cut -d= -f2)
fi

if [ -n "$TOK" ]; then
  echo "http://$TSNAME/?token=$TOK"
else
  echo "ERROR: DSH web did not report a launch token" >&2
  exit 1
fi
