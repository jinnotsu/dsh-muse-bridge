# @local/dsh-muse-approver

Answers DSH `approval/request` prompts by Muse's policy for Muse-delegated
sessions, and logs every decision so Muse can report to Jin what was asked
and what was decided.

- Scope gate: only sessions whose cwd is under a configured auto root
  (default `$HOME/projects/`, `/tmp/dsh-test`; override with `DSH_AUTO_ROOTS`)
  are answered at all.
  Any other session is passed to the human untouched and unlogged.
- Policy (policy.js, pure + unit-tested): reads/inspection approve;
  writes/edits inside the project tree (plus `~/DSH/muse-bridge` and `/tmp`)
  approve; bash with no red flags and no out-of-scope absolute paths approves.
  Everything else — outside writes, git push, credential paths, sudo,
  outbound uploads, `adb install`, unknown tools — delegates to the human.
- Decisions are written as JSON files to `$DSH_BRIDGE_HOME/approvals/`
  (`$HOME/DSH/muse-bridge/approvals` by default; config `approvalsDir`),
  one per answered request.
- Fail-safe: any internal error delegates to the human (`next()`).

Policy boundary approved by Jin on 2026-12-04.

## Configuration

Every path comes from the environment at load time, highest precedence first:

1. a real environment variable,
2. a `.env` file — `$DSH_ENV_FILE`, else `<plugin-dir>/.env`, else `<repo-root>/.env`,
3. an explicit `config:` block in `cordis.patch.yml`,
4. the built-in default.

| Variable | Default |
| --- | --- |
| `DSH_BRIDGE_HOME` | `$HOME/DSH/muse-bridge` |
| `DSH_APPROVALS_DIR` | `$DSH_BRIDGE_HOME/approvals` |
| `DSH_AUTO_ROOTS` | `$HOME/projects/:/tmp/dsh-test` (colon-separated) |

The defaults reproduce the reference layout exactly, so a standard install
needs no configuration. A `.env` line may use `KEY=VALUE`, `#` comments, blank
lines, optional surrounding quotes, and a leading `~/` or `$HOME`; nothing else
is expanded and the file is never executed.
