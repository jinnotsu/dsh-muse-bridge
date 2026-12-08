# @local/dsh-reasoning-loop-fix

Keeps the **dsh-llm-pi-ai reasoning-loop fix** alive across DSH upgrades.

The fix for the infinite Thinking/Reasoning loop of
`opencode-go/deepseek-v4.1-flash` was applied by editing the installed
`@deepseek-ai/dsh-llm-pi-ai` package: unsigned Anthropic thinking is dropped
from replay unless the model allows an empty signature (`allowEmptySignature`),
and a stalled reasoning stream is stopped with `REASONING_LOOP`. Every DSH /
`dsh-llm-pi-ai` upgrade overwrites that package and silently removes the fix.

This bundle runs one guard pass per Host start:

```
inspect fix markers
  ├─ all present  → run the saved tests against a copy → status: already-present
  └─ missing      → copy the package to a sibling staging dir
                    → git apply --check   (any rejected hunk → status: failed, untouched)
                    → git apply in staging
                    → install src/reasoning-loop.ts (the patch does not create it)
                    → re-check markers + run the saved tests in staging
                    → swap by rename (backup: <pkg>.pre-reasoning-fix-<stamp>)
                    → status: applied
```

A failed check, apply, marker re-check, or test run **never** touches the
installed package: the staging copy is deleted and the status file records the
exact rejected hunk. The swap itself is two same-filesystem `rename`s, and a
failed second rename restores the original.

## Status file

`~/DSH/muse-bridge/reasoning-fix-plugin-status.json` is written on every run
(never in dry-run mode), so a failure is visible outside DSH:

| field | meaning |
| --- | --- |
| `state` | `applied` / `already-present` / `failed` (plus `dry-run` and `skipped`, see below) |
| `reason` | one-line human explanation |
| `timestamp` | ISO 8601 of the run |
| `restartRequired` | `true` when the fix only takes effect on the next process |
| `packageDir`, `patchPath`, `testPath` | the exact paths used |
| `markers` | per-artifact `present` / `missing` detail (9 groups) |
| `patch` | `applied`, `backupDir`, `assetsInstalled` |
| `tests` | `ran`, `ok`, `checks`, `output` tail |
| `failure` | `stage` + `rejectedHunks` / `stderr` / test output |

Markers are checked **per artifact**, so a package that upstream changed only
partly (for example `lib/` fixed, `src/` reverted) is reported `partial` and
then `failed` — never `already-present`. Two states exist beyond the three the
spec names: `dry-run` (only with `dryRun: true`, and it never writes the status
file) and `skipped` (another live run holds `statusPath.lock`; the previous
status file is left intact rather than overwritten with a non-result).

`restartRequired` is computed, not guessed: a run that applied a patch always
sets it, and an already-present package sets it when a marker file's mtime is
newer than this process's start time (that file was written after the process
loaded its modules, so the running process cannot have it).

## Why on-disk, and not an in-memory wrapper

Evidence: [docs/load-order-evidence.md](docs/load-order-evidence.md).

- Config order does not order imports. `boot()` mounts one root `Include`;
  `cordis-plugin-loader/src/config/group.ts:49-66` creates every sibling entry
  through `Promise.all`, and `entry.ts:225-237` imports before `apply`. A row
  listed first or last both see `dsh-llm-pi-ai` already imported.
- Node's ESM cache returns the already-linked module, so a same-process disk
  edit does not affect the module the process holds; only a future process (or
  an explicit `loadCache` eviction, which is what HMR does) re-imports it.
- **Considered and rejected:** an in-memory `PiAiAdapter.prototype` wrapper
  (mechanism (a)). It cannot install the `allowEmptySignature` /
  `REASONING_LOOP` logic into the adapter's captured references — it is only a
  partial net — and it adds runtime risk to a live profile.
- Registration needs no restart (`dsh-hmr` watches `profile/package.json`), but
  activation of the *fix* does. The status file says so instead of pretending.

## Configuration

`cordis.patch.yml` hardcodes no paths: every path is resolved at load time,
highest precedence first:

1. a real environment variable,
2. a `.env` file — `$DSH_ENV_FILE`, else `<plugin-dir>/.env`, else `<repo-root>/.env`,
3. an explicit `config:` block in `cordis.patch.yml`,
4. the built-in default.

```yaml
- insert:
    - id: dsh-reasoning-loop-fix
      name: "@local/dsh-reasoning-loop-fix"
      # config:                        # only for a non-standard layout
      #   packageDir: /path/to/dsh-llm-pi-ai
      #   patchPath: /path/to/fix.patch
```

Every default below reproduces the reference layout, so a standard install needs
no configuration. `packageDir` has no contract variable because it is the Node
install prefix, not a data directory; use the row config for a non-standard
prefix. A `.env` line may use `KEY=VALUE`, `#` comments, blank lines, optional
surrounding quotes, and a leading `~/` or `$HOME`; nothing else is expanded and
the file is never executed.

| key | default | meaning |
| --- | --- | --- |
| `packageDir` | `<node prefix>/…/dsh-llm-pi-ai` | package to guard; falls back to the runtime resolution table, then this path |
| `patchPath` | `$HOME/DSH/dsh-llm-pi-ai-reasoning-loop-fix.patch` | the saved fix patch |
| `statusPath` | `$DSH_BRIDGE_HOME/reasoning-fix-plugin-status.json` | fail-safe status file |
| `testPath` | `$HOME/DSH/dsh-llm-pi-ai-reasoning-loop.test.mjs` | saved regression test |
| `depsDir` | auto | `node_modules` that satisfies the package's imports |
| `verifyWhenPresent` | `true` | run the tests even when the markers are already present |
| `requireTests` | `true` | refuse to swap in a patched copy whose tests fail |
| `dryRun` | `false` | plan only; never write the status file or swap |

## Offline use

`runGuard` is exported for verification against scratch copies, without Cordis:

```js
import { runGuard, inspectPackage } from '@local/dsh-reasoning-loop-fix/guard'

await runGuard({
  packageDir: '/tmp/scratch/dsh-llm-pi-ai',
  statusPath: '/tmp/scratch/status.json',
  logger: { info() {}, warn() {}, error() {} },
})
```

`inspectPackage(dir)` returns the per-artifact marker report alone.

## Tests

`npm test` runs `node --test test/*.test.mjs`: marker detection (present /
missing / partial / invalid), option resolution, patch-plan rejection with the
exact rejected hunk, staging isolation, the `restartRequired` computation, the
status-file contract, and the shipped `src/reasoning-loop.ts` asset.

## Scope

No provider routing changes, no profile `cordis.patch.yml` changes, no runtime
restart, no changes to the saved patch. The installed package is only written
by a verified swap; during development it is read-only.
