# dsh-muse-bridge

A bridge for operating DeepSeek Harness (DSH) from Muse over SSH.

> [!NOTE]
> This is a personal project. No support, no warranty — use at your own risk.

DSH's web runtime already exposes a gateway API (the same one the Web UI
uses). `bridge/gw.py` is a CLI client for it: launch a task into a
session, wait for the turn to end, read the report, answer approval
prompts and questions from a plain shell. The plugins under `plugins/`
cover the parts the API alone doesn't: noticing when a turn ends, whether it
completed, was cancelled, or errored, auto-approving routine tool calls
by policy, and a couple of fixes for the runtime itself.

## Environment

- Host: Windows PC; DSH runs in WSL2 (Ubuntu), web runtime on
  `127.0.0.1:3080` inside WSL
- Windows side: launcher shortcuts only (start DSH, open the browser)
- Muse runs elsewhere and reaches WSL over Tailscale + SSH
- `@deepseek-ai/dsh` 0.2.2-rc.5, web profile
- Node v22, Python 3.10 — `gw.py` is stdlib-only

## How a task runs

1. `gw.py run --cwd DIR --task "..."` claims DIR first. A second launch
   into the same directory (or a parent/child of it) is refused with
   `claim_blocked` before any session exists. The claim only ends with an
   explicit `gw.py claim-release --cwd DIR`, after the work is checked.
2. The session runs in the already-running runtime. `gw.py wait` blocks
   on the runtime's own wait/stream — there's no polling loop on this
   side.
3. If the turn parks on an approval or a question, `gw.py pending`
   shows it and `gw.py approve` / `gw.py answer` resolve it. Routine
   in-project calls are auto-approved by the approver plugin; things
   like `git push`, deletions, or credential paths wait for a human.
4. When the turn ends, the notify plugin writes a small JSON with the
   run id, report path, and closing line. `gw.py completions` reads
   those.

Host down and task failed are different states and reported as such
(`host_unreachable` vs. an execution result), which matters when the PC
is simply off.

## Layout

- `bridge/` — `gw.py` and helpers (config resolution, pending watcher,
  diagnostics). Command reference: [bridge/README.md](bridge/README.md)
- `plugins/` — four local DSH plugins, described below
- `patches/` — the reasoning-loop fix for `dsh-llm-pi-ai`, re-applied
  by its plugin after DSH upgrades
- `ops/` — start/restart/stop scripts for the Windows + WSL host

## Plugins

- `dsh-muse-approver` — answers approval prompts for delegated
  sessions by policy: reads and in-project writes go through, things
  like `git push`, deletions, and credential paths wait for a human.
  Every decision is logged as JSON.
- `dsh-muse-notify` — writes one JSON file per finished turn with the
  run id, report path, and closing line, so completion can be noticed
  without polling. Cancelled and error endings are included.
- `dsh-reasoning-loop-fix` — re-applies the patch in `patches/` after
  DSH upgrades overwrite it. The patch stops unsigned reasoning from
  being replayed as text, which caused loop degeneration with the
  model/provider combination used here.
- `dsh-privacy-guard` — turns off the session log, plugin-package
  reporting, and identity headers in the web profile, and keeps them
  off across restarts.

## Setup

```sh
git clone <this repo> dsh-muse-bridge && cd dsh-muse-bridge
./setup.sh --dry-run   # show what it would do
./setup.sh --apply     # install bridge, plugins, ops scripts; write .env
sh ~/dsh-restart.sh    # setup never restarts DSH itself
```

Configuration comes from the environment / `.env` (see
[`.env.example`](.env.example)); a standard layout needs none. The ops
scripts that start DSH web need `DSH_TAILNET_HOST` set to the machine's
Tailscale name — setup.sh detects it and writes it to `.env`.

## Notes

- No tokens, cookies, or session data in this repo. gw.py reads the
  runtime token at runtime from the DSH log / `last-url.txt`.
- The plugin `cordis.patch.yml` files contain absolute paths from my
  machine. Rewrite them before registering the plugins anywhere else.
- gw.py expects DSH to already be running at `127.0.0.1:3080`. It never
  starts a second runtime.
- Verified against `@deepseek-ai/dsh` 0.2.2-rc.5. Other versions may
  drift.
