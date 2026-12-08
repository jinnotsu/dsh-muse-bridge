# dsh-muse-notify

Host-only DSH bundle that notifies an external watcher whenever a session or turn
ends — including the endings that used to be silent (cancellation, model/runtime
error, and turns that vanish without any end event).

## Behavior

The plugin subscribes to the Host `session/event`, `session/disposed`,
`agent/status`, and `agent/disposed` hooks and writes **one** JSON file per
session ending:

```
~/DSH/muse-bridge/notifications/<sessionId>-<yyyymmddHHMMSS>.json
```

Every payload keeps the original completion fields first, so a watcher that
understood the old format keeps working unchanged:

| field | meaning |
| --- | --- |
| `sessionId` | the session id |
| `cwd` | the session working directory, or `null` when unknown |
| `event` | `turn/end`, `session/disposed`, `agent/disposed`, or `abnormal` |
| `reason` | the raw turn-end reason, or the detector reason (`session-missing`, `agent-idle`, …) |
| `unixTime` | seconds since the Unix epoch |
| `time` | the same instant as ISO 8601 |
| `turn` | the turn number, or `null` |
| `lastAssistantMessage` | last assistant text of the turn, at most 500 chars, or `null` |
| `endKind` | `completed` / `cancelled` / `error` / `abnormal` |
| `endedAt` | ISO timestamp of the notification |
| `reasonDetail` | human-readable one-liner, or `null` |
| `detail` | structured cause (cancel cause, failure, open-turn age, detector) |
| `trigger` | which producer fired: `turn/end`, `session/disposed`, `agent/disposed`, `abnormal` |
| `turnEndedAt` | the same instant as epoch milliseconds (v2) |
| `title` | the session title, or `null` when it has none yet (v2) |
| `runId` | the bridge run id (`gw-XXXXXX`) when the session was launched through `gw.py`, else `null` (v2) |
| `reportPath` | absolute path of the report the final assistant message names, else `null` (v2) |
| `closingLine` | the `*_CLOSED_OK`-style token the final message ends on, else `null` (v2) |
| `schemaVersion` | `2` for every payload written by this revision (v2) |

Schema v2 only **appends** keys: the eight historical completion fields keep
their exact names, positions, and values, so a consumer that indexes by
position or reads a fixed subset is unaffected.

## What is notified

| session ending | endKind | source |
| --- | --- | --- |
| `turn/end` reason `completed` | `completed` | turn/end |
| `turn/end` reason `aborted` (`user`, `parent`, `hook`, `disposed`, `legacy`) | `cancelled` | turn/end |
| `turn/end` reason `error` | `error` | turn/end |
| `turn/end` reason `blocked` / `max-tokens` / `interrupted` / unknown | `abnormal` | turn/end |
| `session/disposed` while a turn is open | `abnormal` | session/disposed |
| `agent/disposed` while a turn is open | `abnormal` | agent/disposed |
| tracked session vanishes from the store | `abnormal` (`session-missing`) | watchdog |
| tracked session loses its agent | `abnormal` (`agent-missing`) | watchdog |
| agent goes `idle` with an open turn | `abnormal` (`agent-idle`) | watchdog |
| running agent produces no event past the stall window | `abnormal` (`stalled`) | watchdog |
| `turn/end` reason `forked` | *nothing* | fork-seed construction, not a real ending |

Sessions that are merely idle — no turn open — never notify.

## Dedupe

The plugin keeps one state entry per session: the open turns and a set of
`turn:<n>` keys already notified. Every producer (turn/end, disposal hooks, and
the watchdog) goes through the same `emit()` guard, and a detected ending clears
the open turn, so:

- a turn/end plus a later session/agent disposal produces exactly one file;
- the watchdog cannot re-fire for a turn it already reported;
- a late turn/end after a watchdog verdict is suppressed for that turn.

The notified set is pruned to 200 keys so long sessions do not grow unbounded.

## Watchdog

While the plugin is loaded it sweeps every `sweepIntervalMs` (default 10 s) and
reports tracked sessions that still have an open turn but stopped producing end
events:

- session missing from `ctx.sessions.get()` for `idleGraceMs` (default 45 s) →
  `session-missing`;
- agent missing from `ctx.agents.get()` for `idleGraceMs` → `agent-missing`;
- agent `idle` and no event for `idleGraceMs` → `agent-idle`;
- agent `running` but silent for `stallGraceMs` (default 30 min) and the last
  event was not a `tool/call` → `stalled`.

The watchdog runs inside the Host process. If the Host itself is killed with
SIGKILL, nothing in-process can report it; that case still needs an external
liveness check on the notifications directory.

## Configuration

`cordis.patch.yml` inserts the row with:

```yaml
- insert:
    - id: dsh-muse-notify
      name: '@local/dsh-muse-notify'
```

No paths are hardcoded in the row. Every path comes from the environment at
load time, highest precedence first:

1. a real environment variable,
2. a `.env` file — `$DSH_ENV_FILE`, else `<plugin-dir>/.env`, else `<repo-root>/.env`,
3. an explicit `config:` block in `cordis.patch.yml`,
4. the built-in default.

| Variable | Default |
| --- | --- |
| `DSH_BRIDGE_HOME` | `$HOME/DSH/muse-bridge` |
| `DSH_NOTIFICATIONS_DIR` | `$DSH_BRIDGE_HOME/notifications` |
| `DSH_REGISTRY_FILE` | `$DSH_BRIDGE_HOME/session-registry.json` |

The defaults reproduce the reference layout, so a standard install needs no
configuration. A `.env` line may use `KEY=VALUE`, `#` comments, blank lines,
optional surrounding quotes, and a leading `~/` or `$HOME`; nothing else is
expanded and the file is never executed.

Optional row-config knobs (below the env layers): `notificationsDir`,
`registryPath`, `idleGraceMs` = `45000`, `sweepIntervalMs` = `10000`,
`stallGraceMs` = `1800000`.

## Launch registry (runId carrier)

DSH never tells a plugin how a session was started, so the bridge publishes
that fact itself. `gw.py run` writes one registry file immediately after
`session/create` succeeds:

```json
{
  "version": 1,
  "sessions": {
    "session-6ded94ea-d79c-4503-ae45-5a721bb4084f": {
      "runId": "gw-034947",
      "cwd": "$HOME/projects/SysMonitorBot",
      "taskSummary": "GOAL: Fix the vulnerability reported in GitHub issue #1 …",
      "launchedAt": 1796442591188,
      "outFile": "$HOME/DSH/muse-bridge/runs/gw-034947.json"
    }
  }
}
```

Contract:

- the writer path is `~/DSH/muse-bridge/session-registry.json` (override with
  the `registryPath` config knob or `--registry` on `gw.py run`);
- writes are atomic (temp file + `os.replace`) and merge into the existing
  document, so concurrent launches never lose an entry;
- an entry appears **before** the task prompt is queued, so the turn/end that
  closes that session always finds it;
- `runId` is the run id, i.e. the basename of the run JSON without `.json`;
- the file is append-only in practice; `gw.py` prunes entries older than 30
  days on write, and a missing or unreadable registry simply yields
  `runId: null` (the notification is still written).

This plugin reads the registry lazily, caches it by `mtime`+size, and re-reads
on change, so a long-lived Host picks up new launches without a restart.

## Atomic publication

Each notification body is fully written to a private sibling temp file
(`<name>.tmp-<pid>-<n>`), then hard-linked to its final name, which claims the
name exclusively. Consequences a consumer can rely on:

- a file listed in the directory is always a complete JSON document — no
  partially written notification and no zero-byte placeholder;
- no `.tmp-` file is ever left behind (the temp file is unlinked in a `finally`);
- two endings in the same second cannot clobber each other: the second claims a
  `-t<turn>` suffixed name instead;
- on a filesystem without hard links the temp file is renamed over an
  exclusively claimed empty placeholder, which keeps the same guarantees.

## Install

From the DSH Web UI use **Plugins > Add plugin**, or from a Shell:

```
dsh plugin --profile web add ~/projects/dsh-notify-plugin
```

The profile is `web` on this machine; the Host loads plugin code at boot, so a
restart of the web runtime is required for source changes to take effect.

## Tests

```
npm test
```

`test/abnormal-paths.test.mjs` drives the plugin through a fake Cordis Host and
covers the whole ending matrix, dedupe, both watchdog paths, and idle silence.

`test/schema-v2.test.mjs` covers the v2 additions: report path and closing line
extraction against verbatim final messages from real runs, atomic publication
(no temp leftovers, no partial reads under concurrent publishers, exactly one
winner), the full key order and values of a v2 payload, registry-driven
`runId`, registry change detection, and a soft failure when the registry is
unreadable.
`test/cancel-probe/` is a test-only helper bundle that cancels a headless run
mid-turn (never installed by this bundle).
