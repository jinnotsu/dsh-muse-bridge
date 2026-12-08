#!/bin/sh
# Portable environment / `.env` helpers for the bridge shell entrypoints.
#
# Same contract as `bridge/dsh_env.py`, in POSIX sh, so the Python CLI, the
# supervisor and the Muse-side launcher all agree on what a variable means:
#
#   precedence: real environment variable > .env file > built-in default
#   discovery:  $DSH_ENV_FILE, else .env next to the script, else .env one
#               directory higher (or two, for claude-side/ inside bridge/)
#   parser:     KEY=VALUE, # comments, blank lines, optional single/double
#               quotes, ~/ and $HOME / ${HOME} expansion only. Never sourced
#               or executed, so a .env can never run a command.
#
# Usage:
#   HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
#   . "$HERE/dsh_env.sh"
#   dsh_env_init "$HERE" 1        # 1 = also check the parent directory
#   RUNS=$(dsh_env_runs_dir "$HERE")
#
# This file only defines functions; sourcing it changes nothing by itself.

# Expand a leading ~/ and $HOME / ${HOME}; nothing else is expanded.
dsh_env_expand_home() {
  _value=$1
  _home=${HOME:-}
  case $_value in
    '~') _value=$_home ;;
    '~/'*) _value=$_home${_value#\~} ;;
  esac
  _value=$(printf '%s' "$_value" | sed "s|\${HOME}|$_home|g; s|\$HOME|$_home|g")
  printf '%s' "$_value"
}

# Strip one pair of matching surrounding quotes.
dsh_env_unquote() {
  _value=$1
  case $_value in
    \"*\") _value=${_value#\"}; _value=${_value%\"} ;;
    \'*\') _value=${_value#\'}; _value=${_value%\'} ;;
  esac
  printf '%s' "$_value"
}

# Print the .env path that applies to component directory $1.
# $2 = how many parent directories to check as well (default 1).
dsh_env_find_file() {
  _dir=$1
  _levels=${2:-1}
  if [ -n "${DSH_ENV_FILE:-}" ]; then
    dsh_env_expand_home "$DSH_ENV_FILE"
    return 0
  fi
  if [ -f "$_dir/.env" ]; then
    printf '%s' "$_dir/.env"
    return 0
  fi
  _candidate=$_dir
  _i=0
  while [ "$_i" -lt "$_levels" ]; do
    _candidate=$(dirname -- "$_candidate")
    if [ -f "$_candidate/.env" ]; then
      printf '%s' "$_candidate/.env"
      return 0
    fi
    _i=$((_i + 1))
  done
  return 0
}

# Read the .env file applying to directory $1 into the environment, without
# overriding variables that are already set. $2 as in dsh_env_find_file.
dsh_env_init() {
  _dir=$1
  _levels=${2:-1}
  _file=$(dsh_env_find_file "$_dir" "$_levels")
  if [ -z "$_file" ] || [ ! -f "$_file" ]; then
    return 0
  fi
  while IFS= read -r _line || [ -n "$_line" ]; do
    _line=$(printf '%s' "$_line" | sed 's/\r$//')
    case $_line in
      ''|'#'*) continue ;;
      *=*) : ;;
      *) continue ;;
    esac
    _key=${_line%%=*}
    _key=$(printf '%s' "$_key" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    case $_key in
      ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;;
    esac
    _val=${_line#*=}
    _val=$(printf '%s' "$_val" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    _val=$(dsh_env_unquote "$_val")
    _val=$(dsh_env_expand_home "$_val")
    # A real environment variable always wins over the file.
    if eval "[ -n \"\${$_key+set}\" ]"; then
      continue
    fi
    _escaped=$(printf '%s' "$_val" | sed "s/'/'\\\\''/g")
    eval "export $_key='$_escaped'"
  done < "$_file"
  return 0
}

# Print a variable's effective value (empty when unset).
dsh_env_get() {
  eval "printf '%s' \"\${$1:-}\""
}

# Bridge home: $DSH_BRIDGE_HOME, else the component's own directory.
dsh_env_bridge_home() {
  _fallback=$1
  _value=$(dsh_env_get DSH_BRIDGE_HOME)
  if [ -n "$_value" ]; then
    printf '%s' "$_value"
  else
    printf '%s' "$_fallback"
  fi
}

# A path setting: $NAME, else "$DSH_BRIDGE_HOME/<leaf>".
dsh_env_bridge_path() {
  _name=$1
  _leaf=$2
  _dir=$3
  _value=$(dsh_env_get "$_name")
  if [ -n "$_value" ]; then
    printf '%s' "$_value"
  else
    printf '%s' "$(dsh_env_bridge_home "$_dir")/$_leaf"
  fi
}
