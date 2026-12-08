#!/bin/bash
# Launch a task on DSH via the WEB-runtime gateway bridge (gw.py on the DSH host).
# Usage: dsh-gw-task.sh <workdir> <task text> [session-id] [preset] [agent-teams]
# With the 5th arg "agent-teams", the task text is passed as the goal of
# the /agent-teams command (multi-agent team mode) instead of a plain prompt.
# The task runs INSIDE the web profile runtime, so it is visible live in
# the WebUI. This script only LAUNCHES (detached on the PC) and prints the
# run id and result path; it never sleep-waits. Check the result file with
# a short SSH cat, or let a cron checker watch it.
#
# Environment (see dsh_env.sh / dsh_env.py; real env > .env > default):
#   DSH_SSH_CMD            how to reach the DSH host
#                          (default $HOME/workspace/ssh-jin-pc.sh)
#   DSH_REMOTE_BRIDGE_HOME bridge directory ON the remote host
#                          (default ~/DSH/muse-bridge)
#   DSH_BRIDGE_HOME        used for the local ledger default only
# A `.env` next to this script, in bridge/, or at the repo root is read first.
set -euo pipefail
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=../dsh_env.sh
. "$HERE/../dsh_env.sh"
dsh_env_init "$HERE" 2

WORKDIR="$1"; TASK="$2"; SESSION="${3:-}"; PRESET="${4:-auto}"; MODE="${5:-}"
RUN_ID="gw-$(date +%H%M%S)"
TASK_B64=$(printf '%s' "$TASK" | base64 -w0)
SSH="${DSH_SSH_CMD:-$HOME/workspace/ssh-jin-pc.sh}"
REMOTE_BRIDGE="${DSH_REMOTE_BRIDGE_HOME:-~/DSH/muse-bridge}"

# Register in the watchdog ledger BEFORE launching, so no launched task is
# ever unwatched (Jin's rule, 2026-12-02: a stopped DSH task must never be
# left with nobody running its continuation).
LEDGER="$HOME/workspace/muse-bridge/ACTIVE_TASKS.md"
TASK_ONE_LINE=$(printf '%s' "$TASK" | tr '\n' ' ' | cut -c1-300)
mkdir -p "$(dirname "$LEDGER")"
printf -- '- [ ] %s | cwd: %s | launched: %s | continuations: 0 | task: %s\n' "$RUN_ID" "$WORKDIR" "$(date '+%Y-%m-%d %H:%M %Z')" "$TASK_ONE_LINE" >> "$LEDGER"

SESS_ARG=""
if [ -n "$SESSION" ]; then SESS_ARG="--session $SESSION"; fi
PRESET_ARG=""
if [ -n "$PRESET" ]; then PRESET_ARG="--preset $PRESET"; fi
TEAMS_ARG=""
if [ "$MODE" = "agent-teams" ]; then TEAMS_ARG="--agent-teams"; fi

# DSH_SSH_CMD may carry arguments ("ssh my-host"), so split it like a command line.
read -r -a SSH_CMD <<< "$SSH"
"${SSH_CMD[@]}" "echo $TASK_B64 | base64 -d > /tmp/muse-gwtask-$RUN_ID.txt && cd $REMOTE_BRIDGE && setsid nohup python3 gw.py run --cwd \"$WORKDIR\" $SESS_ARG $PRESET_ARG $TEAMS_ARG --task \"\$(cat /tmp/muse-gwtask-$RUN_ID.txt)\" --out $REMOTE_BRIDGE/runs/$RUN_ID.json > $REMOTE_BRIDGE/runs/$RUN_ID.log 2>&1 < /dev/null & echo LAUNCHED $RUN_ID result=$REMOTE_BRIDGE/runs/$RUN_ID.json" 2>/dev/null
