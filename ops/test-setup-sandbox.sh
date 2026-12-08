#!/bin/sh
# test-setup-sandbox.sh — prove setup.sh behaviour with no write outside a
# throwaway sandbox.
#
# The sandbox holds BOTH sides of the run:
#   - a fake $HOME that mimics a real install (bridge home with operational
#     data, a linked plugin dir, a web profile), and
#   - a private copy of the repository, because setup.sh always generates the
#     .env of the checkout it lives in. Running the copy means the real
#     checkout is never written to, not even its .env.
#
# Checked:
#   1. --dry-run changes nothing at all;
#   2. --apply installs the files and generates .env values that point at the
#      fake home;
#   3. pre-existing operational data survives untouched;
#   4. a second --apply is idempotent (no new backups, no file changes);
#   5. an existing .env is backed up, and --force does not create a backup;
#   6. a machine with no detectable identity fails loudly, naming the variable;
#   7. the real checkout and the real $HOME are byte-identical afterwards.
#
# Usage: sh ops/test-setup-sandbox.sh [--keep]
# Exit status 0 means every check passed.

set -u

REAL_REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd) || exit 1
KEEP=0
[ "${1:-}" = "--keep" ] && KEEP=1

FAILS=0
ok()   { printf 'PASS  %s\n' "$*"; }
bad()  { printf 'FAIL  %s\n' "$*"; FAILS=$((FAILS + 1)); }
check(){ if [ "$1" = 0 ]; then ok "$2"; else bad "$2"; fi; }

BASE=$(mktemp -d "${TMPDIR:-/tmp}/dsh-setup-test.XXXXXX") || exit 1
FAKE=$BASE/home
WINDOWS_HOME=$BASE/windows-user
REPO=$FAKE/repo

cleanup() {
  if [ "$KEEP" = 1 ]; then
    printf 'kept: %s\n' "$BASE"
  else
    rm -rf "$BASE"
  fi
}
trap cleanup EXIT INT TERM

# Refuse to continue unless BASE really is the temp dir we just made: every
# rm below goes through this guard.
case $BASE in
  "${TMPDIR:-/tmp}"/dsh-setup-test.*) : ;;
  *) printf 'ERROR: refusing to run: unexpected sandbox path %s\n' "$BASE" >&2; exit 1 ;;
esac
[ -d "$BASE" ] || { printf 'ERROR: sandbox %s is not a directory\n' "$BASE" >&2; exit 1; }

# --- private repository copy (the real checkout is never written) ----------
mkdir -p "$REPO"
( cd "$REAL_REPO" && find . -type f \
    ! -path './.git/*' ! -name '.env' ! -name '.env.bak-*' \
    ! -path '*/node_modules/*' ! -path '*/__pycache__/*' \
    ! -name '*.pyc' ! -name 'last-url.txt' ! -name 'session-registry.json' \
    -print ) | sed 's|^\./||' | while IFS= read -r _rel; do
  mkdir -p "$REPO/$(dirname -- "$_rel")"
  cp "$REAL_REPO/$_rel" "$REPO/$_rel" || exit 1
done
[ -d "$REPO/bridge" ] && [ -d "$REPO/plugins" ] && [ -f "$REPO/setup.sh" ]
check $? "sandbox repository copy is usable"

# --- fake home: a plausible pre-existing installation ----------------------
mkdir -p "$FAKE/DSH/muse-bridge/runs" "$FAKE/DSH/muse-bridge/notifications" \
         "$FAKE/DSH/muse-bridge/approvals" "$FAKE/DSH/muse-bridge/questions" \
         "$FAKE/DSH/muse-bridge/claims" \
         "$FAKE/projects/dsh-muse-approver-plugin/test" \
         "$FAKE/.dsh/profiles/web" "$WINDOWS_HOME/Desktop"

printf '{"data":"keep me"}\n'      > "$FAKE/DSH/muse-bridge/runs/run-1.json"
printf '{"kind":"pending"}\n'      > "$FAKE/DSH/muse-bridge/notifications/n.json"
printf '{"decision":"allow"}\n'    > "$FAKE/DSH/muse-bridge/approvals/a.json"
printf '{"q":"?"}\n'               > "$FAKE/DSH/muse-bridge/questions/q.json"
printf '{"cwd":"/tmp/live-workspace"}\n' > "$FAKE/DSH/muse-bridge/claims/c.json"
printf 'https://example/token=x\n' > "$FAKE/DSH/muse-bridge/last-url.txt"
printf '{"sessions":[]}\n'         > "$FAKE/DSH/muse-bridge/session-registry.json"
printf '{"chain":"live"}\n'        > "$FAKE/DSH/muse-bridge/QUEUE.json"
printf 'stale bridge copy\n'       > "$FAKE/DSH/muse-bridge/gw.py"
mkdir -p "$FAKE/DSH/muse-bridge/node_modules/x"
printf 'dep\n'                     > "$FAKE/DSH/muse-bridge/node_modules/x/index.js"

# A live plugin dir that the web profile links to, with local test data.
printf '{"name":"@local/dsh-muse-approver","version":"0.0.1"}\n' \
  > "$FAKE/projects/dsh-muse-approver-plugin/package.json"
printf 'local test\n' > "$FAKE/projects/dsh-muse-approver-plugin/test/local.txt"

cat > "$FAKE/.dsh/profiles/web/package.json" <<EOF
{
  "name": "fake-web-profile",
  "dependencies": {
    "@local/dsh-muse-approver": "link:$FAKE/projects/dsh-muse-approver-plugin",
    "@local/dsh-muse-notify": "link:$FAKE/projects/dsh-notify-plugin"
  }
}
EOF

# The test always passes --windows-home and --tailnet-host so detection does
# not depend on the real machine's identity.
TSHOST="test-host.example-tailnet.ts.net"

run_setup() {
  ( cd "$REPO" && sh ./setup.sh "$@" 2>&1 )
}

# --- 0. baseline of the things that must never change ---------------------
REAL_REPO_BEFORE=$(cd "$REAL_REPO" && find . -path ./.git -prune -o -type f -print \
  | LC_ALL=C sort | xargs -r cksum 2>/dev/null)
REAL_HOME_BEFORE=""
[ -d "${HOME:-/nonexistent}" ] && REAL_HOME_BEFORE=$(cd "$HOME" && ls -a 2>/dev/null)
REAL_ENV_BEFORE=""
[ -f "$REAL_REPO/.env" ] && REAL_ENV_BEFORE=$(cksum < "$REAL_REPO/.env")

# --- 1. dry run ------------------------------------------------------------
BEFORE=$(cd "$FAKE" && find . -type f | LC_ALL=C sort | xargs -r cksum 2>/dev/null)
DRY_OUT=$BASE/dry.out
run_setup --dry-run --target-home "$FAKE" --windows-home "$WINDOWS_HOME" --tailnet-host "$TSHOST" > "$DRY_OUT" 2>&1
check $? "dry-run exits 0"
AFTER=$(cd "$FAKE" && find . -type f | LC_ALL=C sort | xargs -r cksum 2>/dev/null)
[ "$BEFORE" = "$AFTER" ]; check $? "dry-run leaves the fake home byte-identical"
[ ! -e "$REPO/.env" ]; check $? "dry-run writes no .env in the checkout"
grep -q 'targets outside' "$DRY_OUT" && bad "no targets should be outside the sandbox"
grep -q 'targets outside' "$DRY_OUT" || ok "no target falls outside the sandbox"
grep -q "DSH_BRIDGE_HOME=$FAKE/DSH/muse-bridge" "$DRY_OUT"
check $? "dry-run prints the .env it would write (bridge home)"
grep -q "DSH_TAILNET_HOST=$TSHOST" "$DRY_OUT"
check $? "dry-run uses the supplied tailnet host"
grep -q 'Dry run: no files were changed' "$DRY_OUT"
check $? "dry-run says so explicitly"
grep -q 'replace  .*/DSH/muse-bridge/gw.py' "$DRY_OUT"
check $? "dry-run announces the replacement of the stale gw.py"
# Nothing but the banner may precede it: detection helpers must not leak onto
# stdout (a regression once printed raw link: targets above the header).
[ "$(head -1 "$DRY_OUT")" = "DSH bridge environment setup — dry-run" ]
check $? "dry-run output starts with the banner (no stray stdout)"

# --- 2. apply --------------------------------------------------------------
APPLY_OUT=$BASE/apply.out
run_setup --apply --target-home "$FAKE" --windows-home "$WINDOWS_HOME" --tailnet-host "$TSHOST" > "$APPLY_OUT" 2>&1
check $? "apply exits 0"

[ -f "$FAKE/DSH/muse-bridge/gw.py" ] && cmp -s "$REPO/bridge/gw.py" "$FAKE/DSH/muse-bridge/gw.py"
check $? "bridge/gw.py installed"
[ -f "$FAKE/DSH/muse-bridge/pending-supervisor.sh" ]
check $? "bridge/pending-supervisor.sh installed"
[ -x "$FAKE/DSH/muse-bridge/pending-supervisor.sh" ]
check $? "installed supervisor is executable"
[ -f "$FAKE/dsh-env.sh" ] && [ -x "$FAKE/dsh-env.sh" ]
check $? "ops/dsh-env.sh installed and executable"
[ -f "$FAKE/dsh-restart.sh" ] && [ -x "$FAKE/dsh-restart.sh" ]
check $? "ops/dsh-restart.sh installed and executable"
[ -f "$FAKE/dsh-remote-start.sh" ]
check $? "ops/dsh-remote-start.sh installed"

# The plugin only installs into its linked live dir.
[ -f "$FAKE/projects/dsh-muse-approver-plugin/policy.js" ]
check $? "plugin files installed into the linked live plugin dir"
[ -f "$FAKE/projects/dsh-muse-approver-plugin/test/local.txt" ]
check $? "plugin local test data preserved"
[ ! -e "$FAKE/projects/dsh-notify-plugin" ]
check $? "an unlinked plugin dir is not invented"

# Replacement got a backup holding the previous content.
set -- "$FAKE/DSH/muse-bridge/gw.py.bak-"*
[ -f "$1" ] && grep -q 'stale bridge copy' "$1"
check $? "replaced gw.py backed up with its old content"

# --- 3. operational data untouched ----------------------------------------
grep -q 'keep me' "$FAKE/DSH/muse-bridge/runs/run-1.json"
check $? "runs/ preserved"
grep -q 'kind' "$FAKE/DSH/muse-bridge/notifications/n.json"
check $? "notifications/ preserved"
grep -q 'allow' "$FAKE/DSH/muse-bridge/approvals/a.json"
check $? "approvals/ preserved"
grep -q '"q"' "$FAKE/DSH/muse-bridge/questions/q.json"
check $? "questions/ preserved"
grep -q 'live-workspace' "$FAKE/DSH/muse-bridge/claims/c.json"
check $? "claims/ preserved (live workspace claims are never copied over)"
grep -q 'token=x' "$FAKE/DSH/muse-bridge/last-url.txt"
check $? "last-url.txt preserved"
grep -q 'sessions' "$FAKE/DSH/muse-bridge/session-registry.json"
check $? "session-registry.json preserved"
grep -q 'live' "$FAKE/DSH/muse-bridge/QUEUE.json"
check $? "QUEUE.json preserved (snapshot only installed when absent)"
[ -f "$FAKE/DSH/muse-bridge/node_modules/x/index.js" ]
check $? "node_modules preserved"

# --- 4. generated .env ----------------------------------------------------
ENV=$BASE/repo.env
[ -f "$REPO/.env" ] || bad "apply did not write the checkout .env"
cp "$REPO/.env" "$ENV" 2>/dev/null
grep -q "^DSH_BRIDGE_HOME=$FAKE/DSH/muse-bridge$" "$ENV"
check $? "checkout .env has the absolute fake bridge home"
grep -q "^DSH_RUNS_DIR=$FAKE/DSH/muse-bridge/runs$" "$ENV"
check $? "checkout .env has the absolute runs dir"
grep -q "^DSH_CLAIMS_DIR=$FAKE/DSH/muse-bridge/claims$" "$ENV"
check $? "checkout .env has the absolute claims dir"
grep -q "^DSH_STATE_FILE=$FAKE/DSH/muse-bridge/last-state.json$" "$ENV"
check $? "checkout .env has the absolute state file"
[ -f "$FAKE/DSH/muse-bridge/.env" ] && cmp -s "$ENV" "$FAKE/DSH/muse-bridge/.env"
check $? "live bridge home got the same .env"
[ -f "$FAKE/projects/dsh-muse-approver-plugin/.env" ] && cmp -s "$ENV" "$FAKE/projects/dsh-muse-approver-plugin/.env"
check $? "live plugin dir got the same .env"
grep -q '^DSH_HOST=127.0.0.1$' "$ENV" && grep -q '^DSH_PORT=3080$' "$ENV"
check $? "endpoint defaults written explicitly"
if grep -Eq 'token=[A-Za-z0-9_-]{16,}' "$ENV"; then
  bad "no token value in .env"
else
  ok "no token value in .env"
fi
if grep -Eq '^(DSH_TOKEN|DSH_SECRET|DSH_PASSWORD|DSH_API_KEY)=' "$ENV"; then
  bad "no secret-bearing key in .env"
else
  ok "no secret-bearing key in .env"
fi
# The generated values must not leak this machine's real identity: every path
# in it has to sit under the sandbox home, not under the invoking $HOME.
LEAK=$(grep -E "^DSH_[A-Z_]+=/" "$ENV" | grep -Fv "$FAKE/" \
  | grep -Fv "$WINDOWS_HOME/" | grep -Fv "=$WINDOWS_HOME")
[ -z "$LEAK" ]
check $? ".env has no path outside the sandbox home and Windows home"
if [ -n "$LEAK" ]; then printf '      %s\n' "$LEAK"; fi
if grep -F "$WINDOWS_HOME" "$ENV" > /dev/null && \
   ! grep -Eq "^DSH_WINDOWS_HOME=$WINDOWS_HOME$" "$ENV"; then
  bad "DSH_WINDOWS_HOME is the sandbox one"
else
  ok "DSH_WINDOWS_HOME is the sandbox one"
fi

# --- 5. idempotence -------------------------------------------------------
MARK=$BASE/stamp
touch "$MARK"
BACKUPS_BEFORE=$(find "$FAKE" -name '*.bak-*' | wc -l)
SECOND_OUT=$BASE/apply2.out
run_setup --apply --target-home "$FAKE" --windows-home "$WINDOWS_HOME" --tailnet-host "$TSHOST" > "$SECOND_OUT" 2>&1
check $? "second apply exits 0"
BACKUPS_AFTER=$(find "$FAKE" -name '*.bak-*' | wc -l)
[ "$BACKUPS_BEFORE" = "$BACKUPS_AFTER" ]
check $? "second apply creates no new backups"
CHANGED=$(find "$FAKE" -newer "$MARK" -type f | wc -l)
[ "$CHANGED" = 0 ]
check $? "second apply modifies no file in the fake home"
if grep -q 'unchanged' "$SECOND_OUT"; then
  NEW=$(grep -c '^  \(installed\|wrote\) ' "$SECOND_OUT")
  [ "$NEW" = 0 ]; check $? "second apply reports no writes"
else
  bad "second apply printed no 'unchanged' lines"
fi

# --- 6. .env backup and --force -----------------------------------------
printf 'DSH_PORT=9999\n' > "$FAKE/DSH/muse-bridge/.env"
run_setup --apply --target-home "$FAKE" --windows-home "$WINDOWS_HOME" --tailnet-host "$TSHOST" > "$BASE/apply3.out" 2>&1
check $? "apply with an existing .env exits 0"
ENVB=$FAKE/DSH/muse-bridge/.env
set -- "$ENVB.bak-"*
[ -f "$1" ] && grep -q 'DSH_PORT=9999' "$1"
check $? "existing .env backed up"

printf 'DSH_PORT=9999\n' > "$FAKE/DSH/muse-bridge/.env"
rm -f "$ENVB.bak-"*
run_setup --apply --force --target-home "$FAKE" --windows-home "$WINDOWS_HOME" --tailnet-host "$TSHOST" > "$BASE/apply4.out" 2>&1
check $? "apply --force exits 0"
set -- "$ENVB.bak-"*
[ ! -f "$1" ]
check $? "--force overwrites without a backup"
grep -q '^DSH_PORT=3080$' "$ENVB"
check $? "--force still writes the generated content"

# --- 7. missing identity fails loudly ------------------------------------
# A pristine home with no .env anywhere, and machine detection switched off,
# is the "fresh clone on an unknown machine" case.
CLEAN=$BASE/clean-home
mkdir -p "$CLEAN"
rm -f "$REPO/.env"
OUT=$BASE/noident.out
( cd "$REPO" && \
    env -u DSH_TAILNET_HOST -u DSH_WINDOWS_HOME DSH_SETUP_NO_DETECT=1 \
    sh ./setup.sh --dry-run --target-home "$CLEAN" ) > "$OUT" 2>&1
RC=$?
[ "$RC" != 0 ]
check $? "missing tailnet/windows identity fails"
grep -q 'DSH_TAILNET_HOST' "$OUT" && grep -q -- '--tailnet-host' "$OUT"
check $? "the failure names DSH_TAILNET_HOST and the flag to fix it"
grep -q 'DSH_WINDOWS_HOME' "$OUT" && grep -q -- '--windows-home' "$OUT"
check $? "the failure names DSH_WINDOWS_HOME and the flag to fix it"
if [ -e "$CLEAN/DSH" ]; then bad "failed run created nothing"; else ok "failed run created nothing"; fi

# --- 7b. foreign machine: plugin patch paths are flagged, not silently used --
FOREIGN=$BASE/foreign-home
mkdir -p "$FOREIGN/.dsh/profiles/web" "$FOREIGN/projects/dsh-muse-approver-plugin"
printf '{"name":"fw","dependencies":{"@local/dsh-muse-approver":"link:%s/projects/dsh-muse-approver-plugin"}}\n' \
  "$FOREIGN" > "$FOREIGN/.dsh/profiles/web/package.json"
printf '{"name":"@local/dsh-muse-approver"}\n' \
  > "$FOREIGN/projects/dsh-muse-approver-plugin/package.json"
# The committed rows are portable and carry no absolute paths (the plugins
# resolve everything from the environment). To exercise the warning, give the
# sandbox copy an explicit foreign `config:` — the shape setup.sh still has to
# flag on a machine whose bundle was configured by hand for another layout.
cat >> "$REPO/plugins/dsh-muse-approver/cordis.patch.yml" <<'EOF'
      config:
        approvalsDir: /home/someone-else/DSH/muse-bridge/approvals
        autoRoots:
          - /home/someone-else/projects/
EOF
FOUT=$BASE/foreign.out
run_setup --dry-run --target-home "$FOREIGN" --windows-home "$WINDOWS_HOME" --tailnet-host "$TSHOST" > "$FOUT" 2>&1
check $? "foreign-home dry-run exits 0"
grep -q 'bundle patches contain paths outside' "$FOUT"
check $? "foreign-home dry-run warns about absolute bundle paths"
grep -q 'autoRoots\|/projects/' "$FOUT"
check $? "the warning includes list items, not only key: value paths"

# On a native layout those paths are inside $HOME and nothing is warned.
# Point the sandbox copy of the approver patch at the foreign home: its paths
# are then inside $HOME_DIR and it must drop out of the warning list.
sed -e "s|: /[^[:space:]]*|: $FOREIGN|g" \
    -e "s|^[[:space:]]*- /[^[:space:]]*|  - $FOREIGN|" \
  "$REAL_REPO/plugins/dsh-muse-approver/cordis.patch.yml" \
  > "$REPO/plugins/dsh-muse-approver/cordis.patch.yml"
NOUT=$BASE/native.out
run_setup --dry-run --target-home "$FOREIGN" --windows-home "$WINDOWS_HOME" --tailnet-host "$TSHOST" > "$NOUT" 2>&1
check $? "in-home dry-run exits 0"
if grep -q '@local/dsh-muse-approver:' "$NOUT"; then
  bad "in-home plugin paths are not flagged"
else
  ok "in-home plugin paths are not flagged (only foreign ones are)"
fi
if grep -q '@local/dsh-muse-approver: /tmp/dsh-test' "$NOUT"; then
  bad "/tmp/dsh-test is not treated as foreign"
else
  ok "/tmp/dsh-test is not treated as foreign"
fi

# --- 8. containment: the real checkout and real $HOME are untouched -------
REAL_REPO_AFTER=$(cd "$REAL_REPO" && find . -path ./.git -prune -o -type f -print \
  | LC_ALL=C sort | xargs -r cksum 2>/dev/null)
[ "$REAL_REPO_BEFORE" = "$REAL_REPO_AFTER" ]
check $? "the real checkout is byte-identical (no .env, no plugin edits)"
# An --apply with --target-home must never create or modify the real
# checkout's .env (compared with the state captured before the run).
REAL_ENV_AFTER=""
[ -f "$REAL_REPO/.env" ] && REAL_ENV_AFTER=$(cksum < "$REAL_REPO/.env")
[ "$REAL_ENV_BEFORE" = "$REAL_ENV_AFTER" ]
check $? "the real checkout's .env is untouched by --target-home"
REAL_HOME_AFTER=""
[ -d "${HOME:-/nonexistent}" ] && REAL_HOME_AFTER=$(cd "$HOME" && ls -a 2>/dev/null)
[ "$REAL_HOME_BEFORE" = "$REAL_HOME_AFTER" ]
check $? "the real \$HOME has no new top-level entries"

# --- report ---------------------------------------------------------------
printf '\n%s\n' "----------------------------------------"
if [ "$FAILS" = 0 ]; then
  printf 'ALL CHECKS PASSED\n'
  exit 0
fi
printf '%s CHECK(S) FAILED\n' "$FAILS"
exit 1
