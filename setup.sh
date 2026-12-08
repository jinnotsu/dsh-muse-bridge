#!/bin/sh
# setup.sh — adapt this repository to the CURRENT machine (WSL side).
#
#   ./setup.sh --dry-run     (default) print the full plan and the .env it
#                            would write; touches nothing
#   ./setup.sh --apply       do it: install the bridge, the plugins and the
#                            ops scripts, back up every replaced file, and
#                            generate a machine-local .env
#
# Flags:
#   --target-home DIR   treat DIR as $HOME (sandbox/testing). Nothing outside
#                       DIR is written, including this checkout's own .env:
#                       targets outside it are skipped and reported.
#   --force             overwrite an existing .env without keeping a backup
#   --windows-home DIR  Windows user home as a WSL path (/mnt/c/Users/<you>);
#                       needed only when detection is ambiguous
#   --tailnet-host H    this machine's Tailscale DNS name; needed only when
#                       the tailscale CLI is unavailable
#   -h, --help          this text
#
# What it never does: start/stop/restart DSH, run the pending supervisor,
# overwrite operational data (runs/, notifications/, approvals/, questions/,
# claims/, last-url.txt, session-registry.json, QUEUE.json, node_modules),
# write a token value, or push to git.
#
# Design: detection, then a plan, then (only with --apply) execution. Every
# copy is compared before it happens, so re-running --apply changes nothing
# when the machine has not changed.

set -u

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1

# dsh_setup_contained: print yes when $1 lies under the sandbox home given by
# --target-home. Always "yes" without --target-home (a real run may write
# anywhere its detected layout points).
dsh_setup_contained() {
  [ -n "${TARGET_HOME:-}" ] || { printf 'yes\n'; return 0; }
  case $1 in
    "$TARGET_HOME"|"$TARGET_HOME"/*) printf 'yes\n' ;;
    *) printf 'no\n' ;;
  esac
}

usage() {
  sed -n '2,/^# Design:/p' "$0" | sed -e 's/^# \{0,1\}//' -e '$d'
  exit 0
}

MODE="dry-run"
TARGET_HOME=""
FORCE=0
OPT_WINDOWS_HOME=""
OPT_TAILNET_HOST=""

while [ $# -gt 0 ]; do
  case $1 in
    --dry-run) MODE="dry-run" ;;
    --apply) MODE="apply" ;;
    --force) FORCE=1 ;;
    --target-home)
      [ $# -ge 2 ] || { printf 'ERROR: --target-home needs a directory\n' >&2; exit 2; }
      TARGET_HOME=$2; shift ;;
    --windows-home)
      [ $# -ge 2 ] || { printf 'ERROR: --windows-home needs a directory\n' >&2; exit 2; }
      OPT_WINDOWS_HOME=$2; shift ;;
    --tailnet-host)
      [ $# -ge 2 ] || { printf 'ERROR: --tailnet-host needs a hostname\n' >&2; exit 2; }
      OPT_TAILNET_HOST=$2; shift ;;
    -h|--help) usage ;;
    *)
      printf 'ERROR: unknown argument: %s\n' "$1" >&2
      printf 'Try: %s --help\n' "$0" >&2
      exit 2 ;;
  esac
  shift
done

say() { printf '%s\n' "$*"; }
info() { printf '  %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# 0. Sanity: run from a checkout that has the expected layout.
# ---------------------------------------------------------------------------
[ -d "$REPO_DIR/bridge" ] || die "$REPO_DIR/bridge not found — run setup.sh from the repository root"
[ -d "$REPO_DIR/plugins" ] || die "$REPO_DIR/plugins not found — run setup.sh from the repository root"
[ -f "$REPO_DIR/.env.example" ] || die "$REPO_DIR/.env.example not found (it documents the contract variables)"

if [ -n "$TARGET_HOME" ]; then
  HOME_DIR=$TARGET_HOME
else
  HOME_DIR=${HOME:-}
fi
[ -n "$HOME_DIR" ] || die "HOME is not set; pass --target-home DIR"
[ -d "$HOME_DIR" ] || die "home directory does not exist: $HOME_DIR"
HOME_DIR=$(CDPATH= cd -- "$HOME_DIR" && pwd) || die "cannot resolve $HOME_DIR"

TS=$(date +%Y%m%d-%H%M%S)
TMP=$(mktemp -d "${TMPDIR:-/tmp}/dsh-setup.XXXXXX") || die "mktemp failed"
trap 'rm -rf "$TMP"' EXIT INT TERM
: > "$TMP/copies"
: > "$TMP/env_targets"
: > "$TMP/outside"
: > "$TMP/warnings"

# ---------------------------------------------------------------------------
# 1. Detection. Everything derives from HOME_DIR plus the machine itself.
# ---------------------------------------------------------------------------
BRIDGE_LIVE=$HOME_DIR/DSH/muse-bridge
PROJECTS_DIR=$HOME_DIR/projects
PROFILE_HOME=$HOME_DIR/.dsh
WEB_PROFILE_DIR=$PROFILE_HOME/profiles/web
DESKTOP_DIR=$HOME_DIR/Desktop

# The dsh executable: PATH, then the two standard install locations.
DSH_BIN=""
if command -v dsh >/dev/null 2>&1; then
  DSH_BIN=$(command -v dsh)
else
  for _c in "$HOME_DIR/.local/bin/dsh" "$HOME_DIR/.local/share/dsh-node/bin/dsh"; do
    if [ -x "$_c" ]; then DSH_BIN=$_c; break; fi
  done
fi

# Token logs: report which of the contract defaults exist yet. The contract
# list is kept as-is in .env: a log that is absent today appears after the
# first DSH start, and every consumer tolerates a missing file.
TOKEN_LOGS_PRESENT=""
TOKEN_LOGS_MISSING=""
for _l in "$HOME_DIR/dsh-web-last.log" "$HOME_DIR/dsh-web.log"; do
  if [ -f "$_l" ]; then
    TOKEN_LOGS_PRESENT="$TOKEN_LOGS_PRESENT $_l"
  else
    TOKEN_LOGS_MISSING="$TOKEN_LOGS_MISSING $_l"
  fi
done

# Windows home: flag > environment > single non-system profile under /mnt/c/Users.
WINDOWS_HOME=""
WINDOWS_HOME_SRC=""
if [ -n "$OPT_WINDOWS_HOME" ]; then
  WINDOWS_HOME=$OPT_WINDOWS_HOME
  WINDOWS_HOME_SRC="--windows-home"
elif [ -n "${DSH_WINDOWS_HOME:-}" ]; then
  WINDOWS_HOME=$DSH_WINDOWS_HOME
  WINDOWS_HOME_SRC="environment (DSH_WINDOWS_HOME)"
elif [ "${DSH_SETUP_NO_DETECT:-}" = 1 ]; then
  WINDOWS_HOME_SRC="detection disabled (DSH_SETUP_NO_DETECT=1)"
else
  if [ -d /mnt/c/Users ]; then
    _n=0; _found=""
    for _u in /mnt/c/Users/*; do
      [ -d "$_u" ] || continue
      case ${_u##*/} in
        'All Users'|'Default'|'Default User'|'Public') continue ;;
      esac
      _n=$((_n + 1)); _found=$_u
    done
    if [ "$_n" -eq 1 ]; then
      WINDOWS_HOME=$_found
      WINDOWS_HOME_SRC="detected (/mnt/c/Users, single non-system profile)"
    else
      WINDOWS_HOME_SRC="ambiguous ($_n non-system profiles under /mnt/c/Users)"
    fi
  else
    WINDOWS_HOME_SRC="not detected (/mnt/c/Users missing: not WSL, or C: not mounted)"
  fi
fi

# Last chance: an .env that a previous run generated.
if [ -z "$WINDOWS_HOME" ]; then
  _from_env=""
  for _f in "$REPO_DIR/.env" "$BRIDGE_LIVE/.env"; do
    [ -f "$_f" ] || continue
    _from_env=$(sed -n 's/^DSH_WINDOWS_HOME=//p' "$_f" | tail -1 | tr -d '"'"'")
    [ -n "$_from_env" ] && break
  done
  if [ -n "$_from_env" ]; then
    WINDOWS_HOME=$_from_env
    WINDOWS_HOME_SRC="existing .env"
  fi
fi

# Tailnet host: flag > environment > tailscale CLI > existing .env.
TAILNET_HOST=""
TAILNET_SRC=""
if [ -n "$OPT_TAILNET_HOST" ]; then
  TAILNET_HOST=$OPT_TAILNET_HOST
  TAILNET_SRC="--tailnet-host"
elif [ -n "${DSH_TAILNET_HOST:-}" ]; then
  TAILNET_HOST=$DSH_TAILNET_HOST
  TAILNET_SRC="environment (DSH_TAILNET_HOST)"
elif [ "${DSH_SETUP_NO_DETECT:-}" = 1 ]; then
  TAILNET_SRC="detection disabled (DSH_SETUP_NO_DETECT=1)"
else
  if command -v tailscale >/dev/null 2>&1 && tailscale status --json >"$TMP/ts.json" 2>/dev/null; then
    TAILNET_SRC="tailscale CLI"
  elif [ -x "/mnt/c/Program Files/Tailscale/tailscale.exe" ] \
       && "/mnt/c/Program Files/Tailscale/tailscale.exe" status --json >"$TMP/ts.json" 2>/dev/null; then
    TAILNET_SRC="Windows tailscale.exe"
  fi
  if [ -n "$TAILNET_SRC" ]; then
    TAILNET_HOST=$(python3 - "$TMP/ts.json" <<'PY' 2>/dev/null
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    data = json.load(fh)
name = (data.get("Self") or {}).get("DNSName") or ""
print(name.rstrip("."))
PY
)
    [ -n "$TAILNET_HOST" ] || TAILNET_SRC=""
  fi
  if [ -z "$TAILNET_HOST" ]; then
    for _f in "$REPO_DIR/.env" "$BRIDGE_LIVE/.env"; do
      [ -f "$_f" ] || continue
      _v=$(sed -n 's/^DSH_TAILNET_HOST=//p' "$_f" | tail -1 | tr -d '"'"'")
      case $_v in ''|YOUR-PC*) _v="" ;; esac
      if [ -n "$_v" ]; then TAILNET_HOST=$_v; TAILNET_SRC="existing .env"; break; fi
    done
  fi
fi

# Live plugin directories: web-profile link: targets first, then the
# conventional location. Matched to repo plugins by package.json `name`.
: > "$TMP/profile_links"
if [ -f "$WEB_PROFILE_DIR/package.json" ]; then
  python3 - "$WEB_PROFILE_DIR/package.json" "$TMP/profile_links" <<'PY' 2>/dev/null
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    data = json.load(fh)
with open(sys.argv[2], "w", encoding="utf-8") as out:
    for spec in (data.get("dependencies") or {}).values():
        if isinstance(spec, str) and spec.startswith("link:"):
            out.write(spec[len("link:"):] + "\n")
PY
fi
for _d in "$PROJECTS_DIR"/dsh-*plugin*; do
  [ -d "$_d" ] || continue
  printf '%s\n' "$_d"
done >> "$TMP/profile_links"

: > "$TMP/plugin_map"
for _src in "$REPO_DIR"/plugins/*; do
  [ -d "$_src" ] || continue
  _pkg=$(python3 - "$_src/package.json" <<'PY' 2>/dev/null
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        print(json.load(fh).get("name", ""))
except Exception:
    print("")
PY
)
  [ -n "$_pkg" ] || { warn "no package.json name in $_src; skipping"; continue; }
  _live=""
  while IFS= read -r _cand; do
    [ -n "$_cand" ] || continue
    [ -d "$_cand" ] || continue
    _cname=$(python3 - "$_cand/package.json" <<'PY' 2>/dev/null
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        print(json.load(fh).get("name", ""))
except Exception:
    print("")
PY
)
    if [ "$_cname" = "$_pkg" ]; then _live=$_cand; break; fi
  done < "$TMP/profile_links"
  printf '%s\t%s\t%s\n' "$_src" "$_pkg" "$_live" >> "$TMP/plugin_map"
done

# A plugin's cordis.patch.yml holds absolute paths by design (DSH passes them
# straight to the bundle). Flag any that point outside the target home so a
# different machine is told to edit them instead of silently loading a bundle
# configured for someone else's layout.
: > "$TMP/patch_warn"
while IFS='	' read -r _src _pkg _live; do
  [ -n "$_src" ] || continue
  for _yml in "$_src"/cordis.patch.yml; do
    [ -f "$_yml" ] || continue
    # Keys (  key: /path ) and list items (  - /path ) alike.
    while IFS= read -r _p; do
      [ -n "$_p" ] || continue
      case $_p in
        "$HOME_DIR"|"$HOME_DIR"/*|/tmp/dsh-test*) : ;;
        *) printf '%s\t%s\t%s\n' "$_pkg" "$_yml" "$_p" >> "$TMP/patch_warn" ;;
      esac
    done <<EOF
$(sed -n 's|^[[:space:]]*\([A-Za-z][A-Za-z0-9]*:[[:space:]]*\)\{0,1\}\(-[[:space:]]*\)\{0,1\}\(/[/A-Za-z0-9._@-][^[:space:]]*\).*|\3|p' "$_yml")
EOF
  done
done < "$TMP/plugin_map"
if [ -s "$TMP/patch_warn" ]; then
  sort -u "$TMP/patch_warn" -o "$TMP/patch_warn"
fi

# ---------------------------------------------------------------------------
# 2. Inventory (printed in both modes).
# ---------------------------------------------------------------------------
say "DSH bridge environment setup — $MODE"
say ""
say "Repository:  $REPO_DIR"
if [ -n "$TARGET_HOME" ]; then
  say "Home:        $HOME_DIR  (--target-home: sandbox, the real home is not used)"
else
  say "Home:        $HOME_DIR"
fi
say ""
say "Detected:"
info "bridge install dir      $BRIDGE_LIVE$([ -d "$BRIDGE_LIVE" ] && printf ' (exists)' || printf ' (absent: will be created)')"
info "projects dir            $PROJECTS_DIR$([ -d "$PROJECTS_DIR" ] && printf ' (exists)')"
info "DSH profile home        $PROFILE_HOME$([ -d "$PROFILE_HOME" ] && printf ' (exists)')"
info "web profile dir         $WEB_PROFILE_DIR$([ -d "$WEB_PROFILE_DIR" ] && printf ' (exists)')"
info "dsh executable          ${DSH_BIN:-not found (the runtime must be installed separately)}"
info "token logs present     ${TOKEN_LOGS_PRESENT:- none}"
if [ -n "$TOKEN_LOGS_MISSING" ]; then
  info "token logs missing     $TOKEN_LOGS_MISSING (fine until DSH first starts)"
fi
info "windows home            ${WINDOWS_HOME:-<undetermined>}  [$WINDOWS_HOME_SRC]"
info "tailnet host            ${TAILNET_HOST:-<undetermined>}  [$TAILNET_SRC]"
info "ops install dir         $HOME_DIR  (dsh-restart.sh, dsh-remote-start.sh, dsh-env.sh)"

# ---------------------------------------------------------------------------
# 3. Hard failures: values with no safe generic default.
# ---------------------------------------------------------------------------
_hard=0
if [ -z "$WINDOWS_HOME" ]; then
  _hard=1
  say ""
  say "ERROR: cannot determine the Windows user home ($WINDOWS_HOME_SRC)."
  say ""
  say "  The Windows launcher/quote files live under C:\\Users\\<user>, and the"
  say "  repository intentionally carries no username. Tell setup.sh which one:"
  say ""
  say "    ls /mnt/c/Users/"
  say "    ./setup.sh --$MODE --windows-home /mnt/c/Users/<user>"
  say ""
  say "  or put it in an .env:  DSH_WINDOWS_HOME=/mnt/c/Users/<user>"
fi
if [ -z "$TAILNET_HOST" ]; then
  _hard=1
  say ""
  say "ERROR: cannot determine this machine's Tailscale DNS name ($TAILNET_SRC)."
  say ""
  say "  DSH web is started with --trusted-host <host>.<tailnet>.ts.net and the"
  say "  printed URL uses that name, so it cannot be guessed. Options:"
  say ""
  say "    tailscale status --json | grep -m1 DNSName     # e.g. \"my-pc.tailnet.ts.net.\""
  say "    ./setup.sh --$MODE --tailnet-host <host>.<tailnet>.ts.net"
  say ""
  say "  or put it in an .env:  DSH_TAILNET_HOST=<host>.<tailnet>.ts.net"
fi
if [ "$_hard" = 1 ]; then
  say ""
  say "No files were changed."
  exit 1
fi
case $TAILNET_HOST in
  YOUR-PC*|*.YOUR-TAILNET.ts.net)
    die "DSH_TAILNET_HOST is still the repository placeholder ($TAILNET_HOST); set the real name" ;;
esac

# ---------------------------------------------------------------------------
# 4. Plan: copies, then .env targets.
# ---------------------------------------------------------------------------
# plan_copy SRC DST  — one line per file; excludes are applied by the caller.
plan_copy() {
  _s=$1; _d=$2
  [ -f "$_s" ] || return 0
  if [ "$(dsh_setup_contained "$_d")" = no ]; then
    printf '%s\n' "$_d" >> "$TMP/outside"
    return 0
  fi
  printf '%s\t%s\n' "$_s" "$_d" >> "$TMP/copies"
}

# Walk a source tree, skipping VCS/deps/caches and operational data.
plan_tree() {
  _root=$1; _dstroot=$2
  ( cd "$_root" && find . -type f -print ) | sed 's|^\./||' | while IFS= read -r _rel; do
    case $_rel in
      .git/*|*/node_modules/*|node_modules/*) continue ;;
      */__pycache__/*|__pycache__/*) continue ;;
      *.bak|*.bak-*|*.pyc|*.pyo) continue ;;
      .env|*/.env|.venv/*|*/.venv/*) continue ;;
      runs/*|notifications/*|approvals/*|questions/*|claims/*) continue ;;
      last-url.txt|session-registry.json|node_modules|QUEUE.json) continue ;;
    esac
    plan_copy "$_root/$_rel" "$_dstroot/$_rel"
  done
}

plan_tree "$REPO_DIR/bridge" "$BRIDGE_LIVE"
# QUEUE.json is a live chain file: install the snapshot only when absent.
if [ -f "$REPO_DIR/bridge/QUEUE.json" ] && [ ! -f "$BRIDGE_LIVE/QUEUE.json" ]; then
  plan_copy "$REPO_DIR/bridge/QUEUE.json" "$BRIDGE_LIVE/QUEUE.json"
fi

: > "$TMP/plugin_skip"
while IFS='	' read -r _src _pkg _live; do
  [ -n "$_src" ] || continue
  if [ -z "$_live" ]; then
    printf '%s\t%s\n' "$_pkg" "$_src" >> "$TMP/plugin_skip"
    continue
  fi
  plan_tree "$_src" "$_live"
done < "$TMP/plugin_map"

for _f in dsh-env.sh dsh-restart.sh dsh-remote-start.sh; do
  plan_copy "$REPO_DIR/ops/$_f" "$HOME_DIR/$_f"
done

# .env targets: repo root, live bridge home, each live plugin dir.
# plan_env mirrors plan_copy's containment rule.
plan_env() {
  if [ "$(dsh_setup_contained "$1")" = no ]; then
    printf '%s\n' "$1" >> "$TMP/outside"
    return 0
  fi
  printf '%s\n' "$1" >> "$TMP/env_targets"
}
plan_env "$REPO_DIR/.env"
plan_env "$BRIDGE_LIVE/.env"
while IFS='	' read -r _src _pkg _live; do
  [ -n "$_live" ] || continue
  plan_env "$_live/.env"
done < "$TMP/plugin_map"

# ---------------------------------------------------------------------------
# 5. Generated .env content (absolute detected values, never a secret).
# ---------------------------------------------------------------------------
ENV_FILE=$TMP/generated.env
{
  printf '# Machine-local configuration for dsh-muse-bridge.\n'
  printf '# Generated by ./setup.sh --apply (no timestamp: re-running it must not\n'
  printf '# change this file). Never commit it (.gitignore). See .env.example.\n'
  printf '#\n'
  printf '# Precedence: real environment variable > this file > built-in default.\n'
  printf '# No token values and no secrets belong in this file.\n'
  printf '\n'
  printf 'DSH_HOST=127.0.0.1\n'
  printf 'DSH_PORT=3080\n'
  printf 'DSH_BASE_URL=http://127.0.0.1:3080\n'
  printf 'DSH_BRIDGE_HOME=%s\n' "$BRIDGE_LIVE"
  printf 'DSH_PROJECTS_DIR=%s\n' "$PROJECTS_DIR"
  printf 'DSH_PROFILE_HOME=%s\n' "$PROFILE_HOME"
  printf 'DSH_WEB_PROFILE_DIR=%s\n' "$WEB_PROFILE_DIR"
  printf 'DSH_TOKEN_LOGS=%s:%s\n' "$HOME_DIR/dsh-web-last.log" "$HOME_DIR/dsh-web.log"
  printf 'DSH_APPROVALS_DIR=%s/approvals\n' "$BRIDGE_LIVE"
  printf 'DSH_QUESTIONS_DIR=%s/questions\n' "$BRIDGE_LIVE"
  printf 'DSH_NOTIFICATIONS_DIR=%s/notifications\n' "$BRIDGE_LIVE"
  printf 'DSH_RUNS_DIR=%s/runs\n' "$BRIDGE_LIVE"
  printf 'DSH_REGISTRY_FILE=%s/session-registry.json\n' "$BRIDGE_LIVE"
  printf 'DSH_CLAIMS_DIR=%s/claims\n' "$BRIDGE_LIVE"
  printf 'DSH_STATE_FILE=%s/last-state.json\n' "$BRIDGE_LIVE"
  printf 'DSH_AUTO_ROOTS=%s/:/tmp/dsh-test\n' "$PROJECTS_DIR"
  printf 'DSH_TAILNET_HOST=%s\n' "$TAILNET_HOST"
  printf 'DSH_WINDOWS_HOME=%s\n' "$WINDOWS_HOME"
  printf '# DSH_LAST_URL_FILE is left unset on purpose: each component keeps its\n'
  printf '# historical carrier file (gw.py: the bridge home, ops: ~/dsh-url.txt and\n'
  printf '# the Windows launcher file). Uncomment to force one shared file.\n'
  printf '#DSH_LAST_URL_FILE=%s/last-url.txt\n' "$BRIDGE_LIVE"
  printf '# DSH_SSH_CMD / DSH_REMOTE_BRIDGE_HOME belong to the Muse-side launcher\n'
  printf '# (bridge/claude-side/dsh-gw-task.sh), not to this machine.\n'
} > "$ENV_FILE"

# ---------------------------------------------------------------------------
# 6. Dry run: print the plan and the .env, change nothing.
# ---------------------------------------------------------------------------
print_plan() {
  say ""
  say "Plan:"
  if [ ! -s "$TMP/copies" ]; then
    info "no source files to install (nothing detected)"
  fi
  while IFS='	' read -r _s _d; do
    if [ ! -e "$_d" ]; then
      info "install  $_d  (new)"
    elif cmp -s "$_s" "$_d"; then
      info "keep     $_d  (identical)"
    else
      info "replace  $_d  (backup: $_d.bak-$TS)"
    fi
  done < "$TMP/copies"

  while IFS='	' read -r _pkg _src; do
    [ -n "$_pkg" ] || continue
    say ""
    warn "no live install directory for $_pkg — skipping it"
    info "  create/link the directory, then re-run setup.sh:"
    info "    $PROJECTS_DIR/<existing plugin dir for $_pkg>"
    info "  (a plugin only loads from the directory the web profile links)"
  done < "$TMP/plugin_skip"

  if [ -s "$TMP/outside" ]; then
    say ""
    warn "--target-home is set, so targets outside $TARGET_HOME are skipped:"
    sort -u "$TMP/outside" | while IFS= read -r _o; do
      [ -n "$_o" ] || continue
      info "  skipped  $_o"
    done
    info "  (the real checkout and the real \$HOME are never written in this mode)"
  fi

  if [ -s "$TMP/patch_warn" ]; then
    say ""
    warn "installed plugin bundle patches contain paths outside $HOME_DIR:"
    while IFS='	' read -r _pkg _yml _p; do
      [ -n "$_pkg" ] || continue
      info "  $_pkg: $_p"
    done < "$TMP/patch_warn"
    info "  These live in each plugin's cordis.patch.yml and are passed to DSH"
    info "  verbatim; edit them for this machine before restarting the runtime"
    info "  (or unset the affected entry, which makes the bundle use its default)."
  fi

  say ""
  say "Files to generate:"
  while IFS= read -r _e; do
    [ -n "$_e" ] || continue
    if [ ! -e "$_e" ]; then
      info "write    $_e  (new)"
    elif cmp -s "$ENV_FILE" "$_e"; then
      info "keep     $_e  (identical)"
    elif [ "$FORCE" = 1 ]; then
      info "write    $_e  (--force: no backup)"
    else
      info "write    $_e  (backup: $_e.bak-$TS)"
    fi
  done < "$TMP/env_targets"

  say ""
  say "Contents of the generated .env:"
  say "----------------------------------------------------------------------"
  sed 's/^/  /' "$ENV_FILE"
  say "----------------------------------------------------------------------"
  say ""
  say "Not done by this script (by design): restart DSH, start the pending"
  say "supervisor, install the Windows .ps1 launchers, or touch live data."
  say ""
  say "Dry run: no files were changed. Re-run with --apply to execute this plan."
}

# ---------------------------------------------------------------------------
# 7. Apply.
# ---------------------------------------------------------------------------
_backup() {
  _f=$1
  [ -e "$_f" ] || return 0
  if [ -e "$_f.bak-$TS" ]; then return 0; fi
  cp -p "$_f" "$_f.bak-$TS" || die "could not back up $_f"
}

_install_file() {
  _s=$1; _d=$2
  if [ -e "$_d" ] && cmp -s "$_s" "$_d"; then
    return 0
  fi
  _parent=$(dirname -- "$_d")
  mkdir -p "$_parent" || die "could not create $_parent"
  if [ -e "$_d" ]; then _backup "$_d"; fi
  cp -p "$_s" "$_d" || die "could not copy $_s -> $_d"
  case $_d in
    *.sh|*/gw.py|*/chain_check.py) chmod +x "$_d" 2>/dev/null || true ;;
  esac
  APPLIED=$((APPLIED + 1))
}

_write_env() {
  _d=$1
  if [ -e "$_d" ] && cmp -s "$ENV_FILE" "$_d"; then
    return 0
  fi
  mkdir -p "$(dirname -- "$_d")" || die "could not create $(dirname -- "$_d")"
  if [ -e "$_d" ]; then
    if [ "$FORCE" = 1 ]; then
      :
    else
      _backup "$_d"
    fi
  fi
  cp -p "$ENV_FILE" "$_d" || die "could not write $_d"
  chmod 600 "$_d" 2>/dev/null || true
  APPLIED=$((APPLIED + 1))
}

apply_plan() {
  APPLIED=0
  say ""
  say "Applying:"
  while IFS='	' read -r _s _d; do
    _before=$APPLIED
    _install_file "$_s" "$_d"
    if [ "$APPLIED" != "$_before" ]; then
      info "installed $_d"
    else
      info "unchanged $_d"
    fi
  done < "$TMP/copies"
  while IFS= read -r _e; do
    [ -n "$_e" ] || continue
    _before=$APPLIED
    _write_env "$_e"
    if [ "$APPLIED" != "$_before" ]; then
      info "wrote     $_e"
    else
      info "unchanged $_e"
    fi
  done < "$TMP/env_targets"

  # Executable bits for the installed ops scripts, idempotent.
  for _f in "$HOME_DIR/dsh-env.sh" "$HOME_DIR/dsh-restart.sh" "$HOME_DIR/dsh-remote-start.sh"; do
    [ -f "$_f" ] && chmod +x "$_f" 2>/dev/null
  done

  while IFS='	' read -r _pkg _src; do
    [ -n "$_pkg" ] || continue
    say ""
    warn "no live install directory for $_pkg — skipped"
  done < "$TMP/plugin_skip"

  say ""
  say "Done. $APPLIED file(s) written, everything else already in place."
  say ""
  say "Next steps (not performed here):"
  say "  1. Restart DSH so the new bridge/plugins are picked up:"
  say "       sh $HOME_DIR/dsh-restart.sh"
  say "     (or relaunch from the desktop shortcut). The printed URL contains a"
  say "     fresh token; it is also saved to the URL carrier file."
  say "  2. If the pending supervisor was running, restart it after DSH is up:"
  say "       (cd $BRIDGE_LIVE && nohup ./pending-supervisor.sh >/dev/null 2>&1 &)"
  say "  3. Windows launchers: copy ops/launch.ps1, ops/stop.ps1 and"
  say "     ops/install-shortcuts.ps1 to %LOCALAPPDATA%\\DeepSeekHarness\\, then run"
  say "     install-shortcuts.ps1 once. The launcher reads this machine's values"
  say "     from real environment variables or that directory's .env."
  say ""
}

say ""
print_plan
if [ "$MODE" = "apply" ]; then
  apply_plan
fi
exit 0
