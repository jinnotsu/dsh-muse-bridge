#!/bin/bash
# Supervise `gw.py pending-watch`: exactly one instance, restarted on exit.
#
# WHY THIS EXISTS: the pending emitter is only useful if something is running it
# when the block happens. A bare `nohup` dies with the shell, a manual start is
# forgotten, and two copies waste an owner stream each (they are harmless — the
# notification name is claimed exclusively — but pointless). flock gives one
# owner of the role; the loop restarts the watcher if it exits (runtime restart,
# token rotation, network blip).
#
# Usage:
#   ./pending-supervisor.sh            # foreground (systemd/setsid friendly)
#   ./pending-supervisor.sh --stop     # stop the running supervisor
#   ./pending-supervisor.sh --status   # is it running?
#
# Logs: $DSH_RUNS_DIR/pending-watch.log (one JSON line per event, plus restarts).
# Paths come from the same variables as gw.py (DSH_BRIDGE_HOME, DSH_RUNS_DIR,
# ...); a `.env` next to this script (or one directory up) is read first. With
# none of them set, the bridge directory is this script's own directory.
set -uo pipefail
BRIDGE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$BRIDGE/dsh_env.sh"
dsh_env_init "$BRIDGE" 1
RUNS_DIR="$(dsh_env_bridge_path DSH_RUNS_DIR runs "$BRIDGE")"
LOCK="$RUNS_DIR/pending-watch.lock"
PIDFILE="$RUNS_DIR/pending-watch.pid"
LOG="$RUNS_DIR/pending-watch.log"
mkdir -p "$RUNS_DIR"

case "${1:-}" in
  --stop)
    if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      kill "$(cat "$PIDFILE")" 2>/dev/null
      echo "stopped supervisor $(cat "$PIDFILE")"
    else
      echo "not running"
    fi
    exit 0
    ;;
  --status)
    if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      echo "running pid=$(cat "$PIDFILE")"
      exit 0
    fi
    echo "not running"
    exit 1
    ;;
esac

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "another pending supervisor holds $LOCK; exiting" >&2
  exit 0
fi
echo $$ > "$PIDFILE"
trap 'rm -f "$PIDFILE"' EXIT

while true; do
  printf '{"ts":"%s","supervisor":"start"}\n' "$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)" >> "$LOG"
  python3 "$BRIDGE/gw.py" pending-watch >> "$LOG" 2>&1
  printf '{"ts":"%s","supervisor":"restart","exit":%s}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%S.%3NZ)" "$?" >> "$LOG"
  sleep 3
done
