# bridge/

Muse → DSH Web-runtime gateway bridge, plus the ops helpers that keep a chain of
launches from stalling. All of these run on the DSH host against the **already
running** DSH web runtime (default `http://127.0.0.1:3080`); they never start a
second runtime.

## Files

| File | What it does |
| --- | --- |
| `gw.py` | The gateway client CLI. Talks to the runtime's Typert API Gateway over the same RPC the WebUI uses (`POST /api/<namespace>/<method>` with a `client-request` envelope), authenticating by exchanging the runtime's token URL for a cookie. Subcommands: `run` launches a task into a session (detached, writes `runs/<runId>.json`), `completions` lists finished turns as JSON lines, `approvals` / `approve` answer `approval/request` prompts, `questions` / `answer` list and answer pending `ask_user_question` prompts (same `$events` mux, event `user-questions/request`), `pending` lists every user-blocking pending (approvals and questions) in one call, `pending-watch` streams those blocks into `notifications/` as `kind: "pending"` documents, plus session/inspection helpers. Step 2 adds `status` (two-axis connection/execution snapshot) and `cancel turn` / `cancel queue` (separate operations, see **Status and cancel** below). Step 3 adds `tasks` (taskId → session lineage and follow-up budget), `--task-id` / `--follow-up` on `run`, and `--expect` / `--task` preflight on `approve` and `answer` (see **Task identity and preflight** below). |
| `chain_check.py` | Read-only queue checker. Reads `QUEUE.json`, looks at the predecessor run/report, makes a live `session/list` call, and prints **exactly one** JSON verdict: `LAUNCH_DUE` or `WAIT`. Never launches, never writes the queue or a run JSON. |
| `pending_watch.py` | Watchdog helper. Lists sessions via `session/list`, then calls `session/state` per session and prints a JSON array of sessions that have pending input. Used to notice tasks parked waiting on a human. Approval rows keep their original shape; live question frames are appended as extra rows carrying `"kind": "question"`, `questionId`, `questionTitle`, `options` and `count`. Now a cross-check rather than the primary detector: `gw.py pending` covers the same ground in one call and `gw.py pending-watch` pushes instead of polling. |
| `pending-supervisor.sh` | Single-instance supervisor for `gw.py pending-watch` (new 2026-12-05). Takes `runs/pending-watch.lock` with `flock -n`, records `runs/pending-watch.pid`, and restarts the watcher if it exits (runtime restart, token rotation, network blip); a second supervisor exits immediately. Logs one JSON line per event and restart to `runs/pending-watch.log`. `--status` / `--stop` included. Push surfacing is only useful while this runs. |
| `dsh_env.py` | The single configuration resolver: real environment variable > `.env` > built-in default, with defaults derived from `$HOME` and the script's own directory. Standard library only; see **Configuration** below. |
| `dsh_env.sh` | POSIX-sh twin of `dsh_env.py` for `pending-supervisor.sh` and `claude-side/dsh-gw-task.sh`, so shell and Python agree on `.env` discovery, quoting and expansion. Sourced, never executed on its own. |
| `slist_compact.py` | Tiny diagnostic: prints session count and, per session, `sessionId[:13]`, `running`, `cwd`. Imports `gw`. |
| `QUEUE.json` | The launch chain: an ordered array of entries (oldest first) whose `state` drives `chain_check.py`. Format below. |
| `claude-side/dsh-gw-task.sh` | Muse-side launcher. Runs on the Muse host, registers the run in the watchdog ledger **before** launching (so no launch is ever unwatched), base64-pipes the task text over SSH, and starts `gw.py run` detached. Prints `LAUNCHED <runId> result=<path>`. Usage: `dsh-gw-task.sh <workdir> <task> [session-id] [preset] [agent-teams]`. |

## Configuration (`.env`, optional)

Nothing needs to be configured on a standard layout: every path defaults to the
script's own directory (`DSH_BRIDGE_HOME`), the token logs default to
`$HOME/dsh-web-last.log` then `$HOME/dsh-web.log`, and the runtime defaults to
`http://127.0.0.1:3080`. To run the bridge elsewhere — another port, another data
directory, a different user — set variables in a `.env` file or the environment.

**Precedence:** real environment variable > `.env` file > built-in default. An
empty value counts as unset. **`.env` discovery:** `$DSH_ENV_FILE`, else `.env`
in `bridge/`, else `.env` one directory higher (the repo root);
`claude-side/` checks `claude-side/`, `bridge/`, and the repo root.
**Parser:** `KEY=VALUE` lines, `#` comments, blank lines, optional surrounding
single or double quotes, and expansion of a leading `~/` plus `$HOME` /
`${HOME}` only. The file is never sourced, evaluated, or executed.

| Variable | Default | Used by |
| --- | --- | --- |
| `DSH_HOST` | `127.0.0.1` | `gw.py` (HTTP base and the `$events` socket) |
| `DSH_PORT` | `3080` | `gw.py` |
| `DSH_BASE_URL` | `http://$DSH_HOST:$DSH_PORT` | `gw.py`; wins over `DSH_HOST`/`DSH_PORT` |
| `DSH_BRIDGE_HOME` | `bridge/` (the script's own directory) | `gw.py`, `chain_check.py`, `pending-supervisor.sh` |
| `DSH_LAST_URL_FILE` | `$DSH_BRIDGE_HOME/last-url.txt` | `gw.py` |
| `DSH_TOKEN_LOGS` | `$HOME/dsh-web-last.log:$HOME/dsh-web.log` | `gw.py` (colon-separated, in order) |
| `DSH_APPROVALS_DIR` | `$DSH_BRIDGE_HOME/approvals` | `gw.py` |
| `DSH_QUESTIONS_DIR` | `$DSH_BRIDGE_HOME/questions` | `gw.py` |
| `DSH_NOTIFICATIONS_DIR` | `$DSH_BRIDGE_HOME/notifications` | `gw.py`, `chain_check.py` |
| `DSH_RUNS_DIR` | `$DSH_BRIDGE_HOME/runs` | `gw.py`, `chain_check.py`, `pending-supervisor.sh` |
| `DSH_REGISTRY_FILE` | `$DSH_BRIDGE_HOME/session-registry.json` | `gw.py`, `chain_check.py` |
| `DSH_STATE_FILE` | `$DSH_BRIDGE_HOME/last-state.json` | `gw.py` (last-observed execution state, folded, 96 KiB cap) |
| `DSH_COORDINATION_FILE` | `$DSH_BRIDGE_HOME/coordination-ledger.json` | `gw.py` (pointer-only coordination ledger + cursor, 1000 records / 256 KiB, 30-day retention) |
| `DSH_SSH_CMD` | `$HOME/workspace/ssh-jin-pc.sh` | `claude-side/dsh-gw-task.sh` |
| `DSH_REMOTE_BRIDGE_HOME` | `~/DSH/muse-bridge` | `claude-side/dsh-gw-task.sh` (remote path) |
| `DSH_ENV_FILE` | — (discovery order above) | all of the above |

Inspect what a machine resolves to without contacting the runtime:

```bash
python3 bridge/dsh_env.py bridge      # JSON of every resolved value
```

Only `DSH_BRIDGE_HOME`, `DSH_RUNS_DIR`, `DSH_NOTIFICATIONS_DIR` and
`DSH_REGISTRY_FILE` overlap with the `plugins/` configuration; the plugins read
`.env` themselves with the same precedence, so one repo-root `.env` serves both.
Tests: `python3 -m unittest discover -s bridge/test -v`.

## Status and cancel (Step 2)

```bash
python3 "$DSH_BRIDGE_HOME/gw.py" status [--session <id>]... [--all] [--json]
python3 "$DSH_BRIDGE_HOME/gw.py" cancel turn  --session <id> [--cwd <path>] [--settle-ms 3000] [--json]
python3 "$DSH_BRIDGE_HOME/gw.py" cancel queue --session <id> [--item <messageId>]... [--json]
```

### Two axes, never one field

Every `status` row carries both, and they never borrow each other's words:

| `connection` | meaning |
| --- | --- |
| `connected` | the host answered, including a refusal about a session |
| `host_unreachable` | nothing answered (refused/socket/timeout), or no token was available |
| `auth_unavailable` | the host answered and **rejected** every token (401/403) |
| `session_not_found` | the host answered and does not have that session (row only) |

| `execution` | meaning |
| --- | --- |
| `running` | a turn is executing now |
| `awaiting_approval` / `awaiting_question` / `awaiting_input` | parked on a human; taken from `session/state.pendingInput`, so it costs no extra RPC |
| `turn_completed` | last turn ended `completed` or `max-tokens` |
| `interrupted` | last turn ended `aborted`/`interrupted`/`forked`, or the history has no closer |
| `blocked` | last turn ended `blocked` |
| `turn_failed` | last turn ended `error` (the only state that names a failure) |
| `no_turn_yet` | attached session, no turn recorded |
| `unknown` | not determined on this host (e.g. `session_not_found`) |

`pendingInput` outranks `running`, and approval outranks question: the next human
action is what the state names. A running turn with no pending input costs
**one** RPC (`session/state`); only a settled turn reads the `$events` tail
(`maxMessages: 1`) to name its outcome. An unreadable tail yields `unknown`
(evidence missing), never `no_turn_yet`.

In a bulk listing (`status` with no `--session`, or `--all`) a session the host
reports as having **no attached agent** is not re-attached just to be listed —
that costs 70 ms to 1.5 s per old session. Its row reuses the last observation
and says `[CACHED: no live agent on the host, ...]` with
`staleReason: "no-live-agent"`. That is a different claim from `STALE`
(`staleReason: "host-unreachable"`), which is the PC-down path. An explicitly
named `--session` is always read for real.

### PC down is not task failed

When the host is unreachable, `status` keeps the last observed execution state
from `$DSH_STATE_FILE`, sets `stale: true` / `staleReason: "host-unreachable"`,
keeps `observedAt`, and prints it as
`[STALE: last observed <time>, <age> ago]` with the note "this is not a task
failure". The cache is written only when an observation **changed** (execution /
connection / turn end / queue total), folded to the newest 200 sessions and
capped at 96 KiB; it is read by nothing on the hot path. Claim-ledger rows are
still attached while offline, so "the PC is down" cannot hide a held workspace.

### Cancel is two operations

- `cancel turn` sends `session/cancel` and stops **this turn only**. It keeps the
  session's pending inbox (queue survives) and says so explicitly:
  `backgroundJobsStopped: false` plus a note that background jobs started by the
  session are **not** stopped by the command. It reports `executionBefore` /
  `executionAfter`, the `turnEnd`, `queueRetained`, and the workspace claim.
- `cancel queue` removes queue items one by one via `session/updateQueue` and is
  **non-atomic**: it reports `breakdown.{requested,removed,alreadyClaimed,failed,
  contextSkipped,remaining}` and sets `complete` only when nothing requested is
  left. An item already consumed by the runtime counts as `alreadyClaimed`, not
  as removed; unknown ids are listed in `unknownIds`; `context` placement is
  skipped by default. A partial outcome gets `partial: true` and a warning.
  Exit code is 0 only when `complete`.
- Neither operation releases the Step 1 workspace claim
  (`claimReleased: false`): release stays the explicit
  `gw.py claim-release --cwd <path>` after verification. Cancel and approval
  denial never consult a claim, so safety-side actions always work.

## Task identity and preflight (Step 3)

```bash
python3 "$DSH_BRIDGE_HOME/gw.py" tasks [--task-id <id>] [--session <id>] [--refresh] [--json]
python3 "$DSH_BRIDGE_HOME/gw.py" run --cwd <path> --task <text> --out <json> --task-id <id> --follow-up
python3 "$DSH_BRIDGE_HOME/gw.py" approve <session-id> <approval-id> allowed-once --expect <pendingKey>
python3 "$DSH_BRIDGE_HOME/gw.py" answer  <session-id> <question-id> 1 --expect <pendingKey>
```

### One taskId, many sessions

A launch mints one immutable `task-…` id and records it on the session entry, so
`session-registry.json` answers "which task does this session belong to" without
the caller remembering anything. The id is **reserved before the session exists**
and committed after `session/create`, so a launch that dies mid-way never burns
a follow-up slot and two concurrent follow-ups can never both take the last one.

- `tasks` prints each task with its `sessions[]` (oldest first), its
  `continuationCount` as `N of 3 used (M left)`, its follow-up rows and the
  subagent descendants recorded for it.
- A follow-up is `run … --task-id <id> --follow-up`; it joins the existing task
  instead of minting a new one, and it is the only path that increments the
  count. `--follow-up` without `--task-id` is refused, because a follow-up is
  counted against the task it continues, never against a session or a run id.
- The fourth follow-up is refused with `continuation_limit` before any session,
  claim or prompt is created.
- Descendants come from the `session/list` fields the host already returns
  (`parentSessionId` + `origin: "subagent"`), walked to depth 3: no extra RPC
  and no new polling. `tasks --refresh` is the only thing that records them, and
  it does so from the single listing it already fetched.

The registry is v2 (`{"version": 2, "tasks": {...}, "sessions": {...}}`) and is
bounded by `fold_registry` on every write — 30-day retention, 200 tasks, 400
sessions, 256 KiB ceiling, with per-task rows folded to the newest 5 follow-ups
and 20 descendants. **The count is never folded**, only the rows that explain
it. `sessions[sessionId]` keeps its v1 shape (`runId`, `cwd`, `taskSummary`,
`launchedAt`, `outFile`) and only gains `taskId`, so `plugins/dsh-muse-notify`,
`chain_check.py` and the pending rows read it unchanged. A v1 file is upgraded
in memory and left on disk untouched until the next real launch.

### Preflight: one freshness read per write

`pending --json` now also carries `expect` (the item's `pendingKey`) and
`taskId`. Pass them back as `--expect` / `--task` and the write is refused
instead of executed when reality moved:

| refusal | meaning | sent? |
| --- | --- | --- |
| `stale_view` | the item's identity, its task, or its session is not what the caller assumed | nothing |
| `not_pending` | the item is gone: answered elsewhere, turn ended, or it never existed | nothing |
| `bad_response` | wrong kind (approving a question), ambiguous id, or an option that was never offered | nothing |
| `continuation_limit` | the task already used its 3 follow-ups | nothing |
| `not_confirmed` | the write was sent but the item is still pending afterwards | one attempt |
| `unknown_outcome` | the write raised (host unreachable, remote error) | one attempt, never retried |

The freshness read is the same one the command already needed: the `$events`
open for `approve` / `answer`, the `session/state` read for a follow-up, and the
locked registry read for the launch itself. Nothing here adds a second fetch, a
listener or a poll. The one read after the write is the confirmation that the
item left the stream — it replaces the old second stream open, so the RPC count
is unchanged.

`answer` validates before sending: the id must name a `user-questions/request`
frame (an approval id is `bad_response`, not "not pending"), the answer must be
one of the offered labels (or `--custom`), and the whole batch must name every
part of a multi-question prompt. A rejected answer leaves the pending item
pending, so a corrected `answer` can be retried; a race does not, because
retrying a race is how you double-answer.

### A follow-up prompt never answers anything

`run --follow-up` on a session whose `pendingInput` is non-empty is refused with
`blocked`: a queued prompt must not be usable to slip past an approval or a
question, and answering stays the job of `approve` / `answer`. The pending
fields (`pendingInput`) come from the `session/state` read the launch already
makes, so the separation costs no extra RPC.

### Exit codes and output

`approve`, `answer` and a refused `run` print one JSON object
`{"ok": false, "code": ..., "error": ...}` plus the detail of that refusal
(`expect`/`observed`, `approvalId`, `pendingInput`, `continuationCount`, …) and
exit `1`; `run` also writes `{"status": "refused", "code": …}` to its `--out`
file. Success is unchanged: the same JSON object as before, now with `taskId`,
and exit `0`. No response is ever retried automatically — a failed write reports
`unknown_outcome` and the operator decides.

## Pointers and cursor (Step 4)

```bash
python3 "$DSH_BRIDGE_HOME/gw.py" coordination [--since-cursor N] [--stream completion|pending|outcome] [--limit N] [--json]
python3 "$DSH_BRIDGE_HOME/gw.py" completions [--since EPOCH_MS] [--no-record]
python3 "$DSH_BRIDGE_HOME/gw.py" pending [--json] [--no-record]
python3 "$DSH_BRIDGE_HOME/gw.py" approve|answer ... [--coordination PATH]
```

`--coordination PATH` (all four writers) and `--no-record` (the two readers)
exist for tests and for a caller that wants a pure read.

### Pointers, not bodies

The bridge stores **pointers**: ids, cursors, timestamps and status codes. The
conversation itself stays in DSH history, which is the only body store.

- `runs/<runId>.json` no longer carries `final_texts`. It carries
  `final: {reportPath, closingLine, chars, messages, sha1}` plus
  `final_terminal`, so the two things readers actually extracted from the last
  assistant message are computed once, at launch, and stored as pointers. That
  removed the largest body copy in the bridge: `final_texts` was 1.79 MB across
  89 run files, the biggest single file 231 KB. Run files written before Step 4
  still carry `final_texts` and are still read (`collect_completions`,
  `chain_check.py`) — legacy files keep working, new files stop growing.
- `coordination-ledger.json` is pointers by construction: `_clean_coordination_entry`
  enforces an allow-list (`cursor`, `stream`, `kind`, `dedupe`, `at`,
  `sessionId`, `seq`, `turn`, `status`, `taskId`, `runId`, `reportPath`) on both
  read and write, so a prompt, a tool argument or an assistant message cannot be
  recorded even by accident. `seq`/`turn` name a position in DSH history; they
  never copy it.
- Notifications keep `lastAssistantMessage` (already capped at 500 chars by
  `plugins/dsh-muse-notify`), `reportPath`, `closingLine` and `title`, because
  the notify plugin schema and the Muse-side hook read them. The cap is the
  contract; that field is a headline, not a body copy.
- `session-registry.json` was already pointer-only (`taskSummary` is a 200-char
  first line).

### A repeated read is mechanically detectable

`completions` and `pending` are the low-frequency reads that already happen, so
they advance the cursor — no new process, no new poll. Each record is recorded
once, keyed by `(sessionId, seq)` for a completion and `(sessionId, pendingKey)`
for a pending item; a repeated read of the same item returns
`"ledger": {"recorded": false, "status": "already_processed", ...}` next to the
same record. `approve` / `answer` record the outcome the same way. That makes
double-launch and double-report checkable without trusting the prompt text.

- One lock/read/fold/write per command (`append_coordination_many`), reusing
  `_registry_lock`. A read that finds nothing new **writes nothing and does not
  create the file**, so `completions --no-record` and an always-clean first run
  stay pure reads.
- `--no-record` on `completions` / `pending` and `--coordination <path>` on all
  four commands are available for tests and for a caller that wants a pure read.

### Gaps are reported, never skipped

`gw.py coordination --since-cursor N` refuses a window it cannot replay, with a
typed code and exit `1` instead of an empty (and therefore "successful") list:

| code | meaning |
| --- | --- |
| `unrecoverable_gap` | records `N+1…` were folded away by the count/byte cap and cannot be reconstructed; `retainedFrom` says where the retained window starts |
| `cursor_expired` | the cursor is behind **retention** (30 days): re-read the stream itself |
| `cursor_ahead` | the cursor is beyond the high-water mark (ledger reset/recreated): re-read from 0 |

`cursor`, `count`, `streamCursor`, `foldedThroughCursor` and
`expiredThroughCursor` only ever move forward, so a folded record becomes a
reported gap rather than a silent disappearance.

### Caps

`coordination-ledger.json` is bounded by `fold_coordination` on every write:
1000 records and 256 KiB, oldest first, 30-day retention; the newest 512 folded
dedupe hashes are remembered so a folded event still dedupes as
`already_processed`. `cursor` and `count` are never folded — the count that
explains the history survives the history.

### Terminals, including the missing one

`completions` now carries `terminal`, computed by `terminal_of`: `completed`,
`failed`, `killed_by_loop_guard`, the turn's own `endKind` (`cancelled`, …), or
**`terminal_missing_final`** — a turn that closed with no assistant message at
all. That last one used to arrive as an empty success; it is now its own
terminal so a caller can retry or escalate instead of marking work done. A
waiter `timeout` does not outrank a real ending: the waiter gave up, the turn
still delivered, and `closingLine`/`endKind` decide.

## Consumer contract (from `runs/notify-reliability-report.md`)

### Pending surfacing: `gw.py pending` / `gw.py pending-watch`

```bash
python3 "$DSH_BRIDGE_HOME/gw.py" pending [--session <id>] [--json]
./pending-supervisor.sh [--status | --stop]
```

- `gw.py pending` is the one-call live check: one owner stream plus one session
  listing returns every user-blocking pending (approval and question) with
  `session`, `run`, `cwd`, `tool`, `call`, `summary`, `rule`, `reason` and
  `since`. `--json` for machines, `--session` to narrow. ~1 s wall clock, versus
  1 + N RPCs in `pending_watch.py` and its 60 s poll cadence.
- `gw.py pending-watch` holds one owner connection to `$events` and writes a
  notification for every frame whose event is `approval/request` or
  `user-questions/request` — i.e. exactly the items parked on a human. An
  approval the approver answers itself never reaches the forwarder and so never
  produces a frame: the "do not emit for self-answered approvals" requirement is
  structural, not a filter.
- Delivery is exactly-once per pending item. The file name is
  `<sessionId[:24]>-pending-<pendingKind>-<key>.json` with
  `key = sha1("<kind>:<sessionId>:<approvalId|questionId>")[:16]` — identity, not
  the clock — written via `link(2)` with `EEXIST` meaning "already published"
  (exclusive-create + `rename` fallback). Two watchers, a reconnect replay and a
  restart inside the same pending all resolve to the same name.
- A pending document is a v2 document with the existing 19 keys unchanged plus
  `kind: "pending"`, `pendingKind`, `pendingKey`, `pendingSince`,
  `pendingSinceMs`, `observedAt`, `replay`, and the kind-specific fields
  (`approvalId`/`callId`/`toolName`/`summary`/`rule`/`requestReason`, or
  `questionId`/`callId`/`eventId`/`questionTitle`/`question`/`options`/
  `questionCount`). Step 3 appends `expect` (the same value as `pendingKey`,
  named for what it is used for), `taskId` and `continuationCount`; existing
  fields keep their meaning. Turn/end documents remain 19 keys with **no**
  `kind`.
- **Consumer rule: switch on `kind`.** `gw.py completions` skips
  `kind: "pending"` (a block is not a completion) and `chain_check.py` skips it
  when reading a predecessor's report fields (a blocked turn is not an ending),
  so both signals stay correct without changes at the call site. `replay: true`
  means the frame came from the connect-time replay of a block that started
  before the watcher; `pendingSince` is still the original decision timestamp.
- The supervisor must be running for anything to be pushed; `--status` is the
  one-line check. After a runtime restart the loop reconnects 3 s later and the
  replay re-publishes anything still blocked.

### Primary signal: `gw.py completions`

```bash
python3 "$DSH_BRIDGE_HOME/gw.py" completions [--since <epoch-ms>] [--limit N]
```

- One JSON object per line, newest first, one line per finished turn; joined from
  the notifications directory, the runs directory and the launch registry.
- Launches and prompts nothing, and reads are safe while sessions run. It
  **does** advance the cursor (Step 4): the completion it just read is recorded
  once in `coordination-ledger.json`, and a repeated read reports
  `"ledger": {"status": "already_processed"}`. `--no-record` keeps it a pure
  read.
- Fields: `sessionId`, `runId`, `cwd`, `endedAt` (epoch ms), `reportPath`,
  `closingLine`, `turn`, `endKind`, `terminal`, `reason`, `title`, `taskId`,
  `runStatus`, `runFile`, `notification`, `ledger`.
- `terminal` is the one field to branch on for delivery: `completed`,
  `terminal_missing_final` (the turn closed with no assistant message),
  `failed`, `killed_by_loop_guard`, or the turn's own `endKind`.
- Poll every 30 s with `--since <largest endedAt already processed>`. Records with
  `endedAt >= since` are returned, so a 1 ms overlap is safe; dedupe on
  `(sessionId, turn)` — or, mechanically, pass `--since-cursor <cursor>` to
  `coordination` and let the ledger do it.
- **Branch on `closingLine`, never on `runStatus`.** A finished run may report
  `runStatus: "timeout"` and still have closed successfully; `closingLine == null`
  means "no verified artifact", not "finished". `reportPath` is directly openable
  and `closingLine` is the task's own verdict token.
- `endedAt` resolution: `turnEndedAt` → `unixTime`×1000 → parsed ISO
  `endedAt`/`time` → file mtime.

### Secondary signal: `chain_check.py`

```bash
python3 "$DSH_BRIDGE_HOME/chain_check.py" [--queue PATH] [--runs-dir PATH]
                                        [--registry PATH] [--json] [--no-live-check]
```

Prints exactly one JSON object:

```json
{"verdict": "LAUNCH_DUE" | "WAIT",
 "entry": "<oldest QUEUED id>" | null,
 "reasons": ["…"],
 "entryDetail": { … },
 "predecessor": { … },
 "checkedAt": <epoch ms>}
```

`LAUNCH_DUE` requires **both**:

1. the predecessor is finished — its run JSON status is `completed` **and** its
   report closing line is present when the run names a report; a
   `timeout`/`failed`/`killed_by_loop_guard` predecessor, a missing run JSON, or a
   report without its closing line all mean `WAIT`;
2. live `session/list` reports zero running sessions.

Every uncertainty resolves to `WAIT` — never `LAUNCH_DUE` on missing evidence.
`--no-live-check` skips arm 2 and says so in `reasons`. Exit codes: `0` = verdict
printed (either value), `2` = queue file malformed (a verdict is still printed).
The checker only reads; the caller reads the verdict and launches with
`gw.py run`, whose `--out` stem (`gw-HHMMSS`) is the `runId` registered in
`session-registry.json`.

### `QUEUE.json` format

Order in the array **is** chain order, oldest first. States: `QUEUED`,
`RUNNING`, `DONE`, `CANCELLED`, `SKIPPED`.

```json
{
  "version": 1,
  "entries": [
    {
      "id": "gw-SYSMONITORBOT",
      "workdir": "$HOME/projects/SysMonitorBot",
      "promptPath": "$DSH_BRIDGE_HOME/runs/sysmonitorbot-fix-prompt.txt",
      "taskText": null,
      "preset": "auto",
      "predecessorId": "notify-single-listing",
      "state": "QUEUED",
      "runId": null,
      "addedAt": "2026-12-05T12:43:47+09:00",
      "updatedAt": "2026-12-05T13:00:05+09:00",
      "note": "free text for humans"
    }
  ]
}
```

| Field | Required | Notes |
| --- | --- | --- |
| `id` | yes | also the name referenced by `predecessorId` |
| `workdir` | yes | `--cwd` for the launch |
| `taskText` **or** `promptPath` | yes | an entry with neither can never reach `LAUNCH_DUE` |
| `preset` | no | `--preset` for the launch |
| `predecessorId` | yes (may be `null`) | another entry's `id`; a raw run id is also accepted |
| `state` | yes | drives selection |
| `runId` | filled in on launch | links the entry to its run JSON |
| `addedAt`/`updatedAt`/`note` | no | bookkeeping |

## Notes on this snapshot

- `last-url.txt` (the live token URL) is deliberately **not** included here; `gw.py`
  falls back to the token URL recorded in `$HOME/dsh-web-last.log` / `$HOME/dsh-web.log`
  (`DSH_TOKEN_LOGS` overrides the list).
- `QUEUE.json` in this snapshot is the real one: both 2026-12-05 entries are `DONE`,
  so the honest live verdict is `WAIT / queue-empty`.
