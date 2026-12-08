#!/bin/sh
# dsh-env.sh — shared .env loader + environment-contract defaults for the
# dsh-muse-bridge ops scripts. POSIX sh: SOURCE this file, do not execute it.
#
# .env resolution (first existing file wins):
#   1. $DSH_ENV_FILE                    explicit override (warn if it is missing)
#   2. <ops script dir>/.env            e.g. <repo>/ops/.env
#   3. <ops script dir>/../.env         e.g. <repo>/.env — the repo root
#   4. $HOME/DSH/muse-bridge/.env       the installed bridge home
#
# Value precedence: real environment variable > .env file > built-in default.
#
# The parser is deliberately dumb and NEVER executes the file:
#   KEY=VALUE lines, '#' comments, blank lines, optional matching single or
#   double quotes, and expansion of a leading ~/ or a whole $HOME / ${HOME}
#   term only. No other expansion, no command substitution.
#
# The sourcing script must point DSH_OPS_DIR at its own directory first:
#   SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
#   DSH_OPS_DIR=$SCRIPT_DIR
#   . "$SCRIPT_DIR/dsh-env.sh"
#
# Contract variables (see <repo>/.env.example for the full documentation):
#   DSH_HOST, DSH_PORT, DSH_BASE_URL, DSH_BRIDGE_HOME, DSH_LAST_URL_FILE,
#   DSH_TOKEN_LOGS, DSH_APPROVALS_DIR, DSH_QUESTIONS_DIR,
#   DSH_NOTIFICATIONS_DIR, DSH_RUNS_DIR, DSH_REGISTRY_FILE, DSH_CLAIMS_DIR,
#   DSH_STATE_FILE, DSH_AUTO_ROOTS,
#   DSH_PROFILE_HOME, DSH_WEB_PROFILE_DIR, DSH_PROJECTS_DIR,
#   DSH_TAILNET_HOST, DSH_WINDOWS_HOME, DSH_SSH_CMD,
#   DSH_REMOTE_BRIDGE_HOME, DSH_ENV_FILE.

dsh_env_die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

dsh_env_warn() {
  printf 'WARNING: %s\n' "$*" >&2
}

_dsh_env_trim() {
  _dsh_tab=$(printf '\t')
  _dsh_v=$1
  while :; do
    case $_dsh_v in
      ' '*|"$_dsh_tab"*) _dsh_v=${_dsh_v#?} ;;
      *) break ;;
    esac
  done
  while :; do
    case $_dsh_v in
      *' '|*"$_dsh_tab") _dsh_v=${_dsh_v%?} ;;
      *) break ;;
    esac
  done
  printf '%s' "$_dsh_v"
}

# Strip one pair of matching surrounding quotes, if present.
_dsh_env_unquote() {
  _dsh_v=$1
  case $_dsh_v in
    \"*\") _dsh_v=${_dsh_v#\"}; _dsh_v=${_dsh_v%\"} ;;
    \'*\') _dsh_v=${_dsh_v#\'}; _dsh_v=${_dsh_v%\'} ;;
  esac
  printf '%s' "$_dsh_v"
}

# Expand only: a leading ~/ (or bare ~), and a whole $HOME / ${HOME} prefix.
_dsh_env_expand() {
  _dsh_v=$1
  case $_dsh_v in
    '~') _dsh_v=$HOME ;;
    '~/'*) _dsh_v=$HOME/${_dsh_v#'~/'} ;;
    '$HOME') _dsh_v=$HOME ;;
    '$HOME/'*) _dsh_v=$HOME/${_dsh_v#'$HOME/'} ;;
    '${HOME}') _dsh_v=$HOME ;;
    '${HOME}/'*) _dsh_v=$HOME/${_dsh_v#'${HOME}/'} ;;
  esac
  printf '%s' "$_dsh_v"
}

dsh_env_resolve() {
  if [ -n "${DSH_ENV_FILE:-}" ]; then
    if [ -f "$DSH_ENV_FILE" ]; then
      printf '%s\n' "$DSH_ENV_FILE"
      return 0
    fi
    dsh_env_warn "DSH_ENV_FILE=$DSH_ENV_FILE does not exist; using the default lookup"
  fi
  if [ -n "${DSH_OPS_DIR:-}" ]; then
    for _dsh_c in "$DSH_OPS_DIR/.env" "$DSH_OPS_DIR/../.env"; do
      if [ -f "$_dsh_c" ]; then
        printf '%s\n' "$_dsh_c"
        return 0
      fi
    done
  fi
  if [ -f "$HOME/DSH/muse-bridge/.env" ]; then
    printf '%s\n' "$HOME/DSH/muse-bridge/.env"
    return 0
  fi
  return 1
}

# Parse one .env file into exported variables. Existing non-empty environment
# variables win over the file (precedence), so the caller may export overrides
# before calling this.
dsh_env_load_file() {
  _dsh_file=$1
  [ -f "$_dsh_file" ] || return 0
  _dsh_lineno=0
  while IFS= read -r _dsh_line || [ -n "$_dsh_line" ]; do
    _dsh_lineno=$((_dsh_lineno + 1))
    # Strip a CR so a file edited on Windows still parses.
    _dsh_line=$(printf '%s' "$_dsh_line" | tr -d '\r')
    _dsh_line=$(_dsh_env_trim "$_dsh_line")
    case $_dsh_line in
      ''|\#*) continue ;;
    esac
    case $_dsh_line in
      *=*) : ;;
      *)
        dsh_env_warn "ignoring malformed line $_dsh_lineno in $_dsh_file"
        continue
        ;;
    esac
    _dsh_key=$(_dsh_env_trim "${_dsh_line%%=*}")
    _dsh_val=${_dsh_line#*=}
    _dsh_val=$(_dsh_env_trim "$_dsh_val")
    _dsh_val=$(_dsh_env_unquote "$_dsh_val")
    _dsh_val=$(_dsh_env_expand "$_dsh_val")
    case $_dsh_key in
      ''|[0-9]*|*[!A-Za-z0-9_]*)
        dsh_env_warn "ignoring invalid key on line $_dsh_lineno in $_dsh_file"
        continue
        ;;
    esac
    # A real (non-empty) environment variable always wins.
    eval "_dsh_cur=\${$_dsh_key-}"
    if [ -n "$_dsh_cur" ]; then
      continue
    fi
    export "$_dsh_key=$_dsh_val"
  done < "$_dsh_file"
}

# Load the resolved .env (if any). Sets DSH_OPS_ENV_FILE for diagnostics.
dsh_env_load() {
  if _dsh_resolved=$(dsh_env_resolve); then
    DSH_OPS_ENV_FILE=$_dsh_resolved
    dsh_env_load_file "$_dsh_resolved"
  else
    DSH_OPS_ENV_FILE=""
  fi
}

# Built-in defaults, all derived from $HOME and the contract. Empty values are
# treated as unset so an empty .env entry cannot silently blank a default.
dsh_env_defaults() {
  : "${DSH_HOST:=127.0.0.1}"
  : "${DSH_PORT:=3080}"
  if [ -z "${DSH_BASE_URL:-}" ]; then
    DSH_BASE_URL="http://$DSH_HOST:$DSH_PORT"
  fi
  : "${DSH_BRIDGE_HOME:=$HOME/DSH/muse-bridge}"
  : "${DSH_LAST_URL_FILE:=$DSH_BRIDGE_HOME/last-url.txt}"
  : "${DSH_TOKEN_LOGS:=$HOME/dsh-web-last.log:$HOME/dsh-web.log}"
  : "${DSH_APPROVALS_DIR:=$DSH_BRIDGE_HOME/approvals}"
  : "${DSH_QUESTIONS_DIR:=$DSH_BRIDGE_HOME/questions}"
  : "${DSH_NOTIFICATIONS_DIR:=$DSH_BRIDGE_HOME/notifications}"
  : "${DSH_RUNS_DIR:=$DSH_BRIDGE_HOME/runs}"
  : "${DSH_REGISTRY_FILE:=$DSH_BRIDGE_HOME/session-registry.json}"
  : "${DSH_CLAIMS_DIR:=$DSH_BRIDGE_HOME/claims}"
  : "${DSH_STATE_FILE:=$DSH_BRIDGE_HOME/last-state.json}"
  : "${DSH_AUTO_ROOTS:=$HOME/projects/:/tmp/dsh-test}"
  : "${DSH_PROFILE_HOME:=$HOME/.dsh}"
  : "${DSH_WEB_PROFILE_DIR:=$DSH_PROFILE_HOME/profiles/web}"
  : "${DSH_PROJECTS_DIR:=$HOME/projects}"
  export DSH_HOST DSH_PORT DSH_BASE_URL DSH_BRIDGE_HOME DSH_LAST_URL_FILE
  export DSH_TOKEN_LOGS DSH_APPROVALS_DIR DSH_QUESTIONS_DIR
  export DSH_NOTIFICATIONS_DIR DSH_RUNS_DIR DSH_REGISTRY_FILE DSH_CLAIMS_DIR
  export DSH_STATE_FILE
  export DSH_AUTO_ROOTS
  export DSH_PROFILE_HOME DSH_WEB_PROFILE_DIR DSH_PROJECTS_DIR
  if [ -n "${DSH_TAILNET_HOST:-}" ]; then export DSH_TAILNET_HOST; fi
  if [ -n "${DSH_WINDOWS_HOME:-}" ]; then export DSH_WINDOWS_HOME; fi
  if [ -n "${DSH_SSH_CMD:-}" ]; then export DSH_SSH_CMD; fi
  if [ -n "${DSH_REMOTE_BRIDGE_HOME:-}" ]; then export DSH_REMOTE_BRIDGE_HOME; fi
}

# Fail loudly (naming the variable and how to set it) when a value has no safe
# generic default. The repo ships a placeholder, never a real hostname.
dsh_env_require_tailnet() {
  _dsh_t=${DSH_TAILNET_HOST:-}
  case $_dsh_t in
    ''|YOUR-PC.YOUR-TAILNET.ts.net|YOUR-PC*)
      printf 'ERROR: DSH_TAILNET_HOST is not set.\n' >&2
      printf '\n' >&2
      printf 'DSH web has to be started with --trusted-host <host>.<tailnet>.ts.net, and\n' >&2
      printf 'the printed URL uses that name. This value is machine-specific, so the\n' >&2
      printf 'repository only ships a placeholder.\n' >&2
      printf '\n' >&2
      printf '  1. Find this PC name:  tailscale status --json | grep -m1 DNSName\n' >&2
      printf '  2. Put it in the .env that this script loads:\n' >&2
      printf '       DSH_TAILNET_HOST=<host>.<tailnet>.ts.net\n' >&2
      printf '     (the loader tries $DSH_ENV_FILE, <script dir>/.env, <repo>/.env,\n' >&2
      printf '      then $HOME/DSH/muse-bridge/.env in that order)\n' >&2
      printf '     ./setup.sh --dry-run prints the file it would write.\n' >&2
      printf '  3. Or export DSH_TAILNET_HOST in the environment (wins over .env).\n' >&2
      exit 1
      ;;
  esac
}

# Print the Windows user home as a WSL path (/mnt/c/Users/<user>). Honours
# DSH_WINDOWS_HOME; otherwise detects a single non-system profile. Returns 1
# (silently) when it cannot be determined unambiguously, so callers can decide
# whether to degrade or fail.
dsh_env_windows_home() {
  if [ -n "${DSH_WINDOWS_HOME:-}" ]; then
    printf '%s\n' "$DSH_WINDOWS_HOME"
    return 0
  fi
  [ -d /mnt/c/Users ] || return 1
  _dsh_n=0
  _dsh_found=""
  for _dsh_u in /mnt/c/Users/*; do
    [ -d "$_dsh_u" ] || continue
    case ${_dsh_u##*/} in
      'All Users'|'Default'|'Default User'|'Public'|desktop.ini) continue ;;
    esac
    _dsh_n=$((_dsh_n + 1))
    _dsh_found=$_dsh_u
  done
  [ "$_dsh_n" -eq 1 ] || return 1
  printf '%s\n' "$_dsh_found"
}

# Print the path of the dsh executable: PATH first, then the two standard
# install locations under $HOME. Never hardcode a username.
dsh_env_find_dsh() {
  _dsh_b=$(command -v dsh 2>/dev/null || true)
  if [ -z "$_dsh_b" ]; then
    for _dsh_c in "$HOME/.local/bin/dsh" "$HOME/.local/share/dsh-node/bin/dsh"; do
      if [ -x "$_dsh_c" ]; then
        _dsh_b=$_dsh_c
        break
      fi
    done
  fi
  [ -n "$_dsh_b" ] || return 1
  printf '%s\n' "$_dsh_b"
}

# Extract the port / host from DSH_BASE_URL (falling back to DSH_PORT /
# DSH_HOST). Used by the restart scripts, which must poll the right port.
dsh_env_url_port() {
  _u=${DSH_BASE_URL:-}
  case $_u in
    *://*) _u=${_u#*://} ;;
  esac
  _u=${_u%%/*}
  case $_u in
    *:*)
      _p=${_u##*:}
      case $_p in
        ''|*[!0-9]*) printf '%s\n' "${DSH_PORT:-3080}" ;;
        *) printf '%s\n' "$_p" ;;
      esac
      ;;
    *) printf '%s\n' "${DSH_PORT:-3080}" ;;
  esac
}

dsh_env_url_host() {
  _u=${DSH_BASE_URL:-}
  case $_u in
    *://*) _u=${_u#*://} ;;
  esac
  _u=${_u%%/*}
  case $_u in
    *:*) printf '%s\n' "${_u%%:*}" ;;
    *) printf '%s\n' "${DSH_HOST:-127.0.0.1}" ;;
  esac
}

# The token-URL file the Windows launcher writes (and the desktop shortcut
# copies). Historical: %LOCALAPPDATA%\DeepSeekHarness\last-url.txt, seen from
# WSL. Empty when the Windows home cannot be determined.
dsh_env_windows_url_file() {
  _w=$(dsh_env_windows_home) || return 1
  printf '%s/AppData/Local/DeepSeekHarness/last-url.txt\n' "$_w"
}
