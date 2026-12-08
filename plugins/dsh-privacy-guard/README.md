/**
 * dsh-privacy-guard
 *
 * A durable, fail-loud guard for the DSH 0.2.2-rc.5 privacy mechanisms on this
 * machine. It is a bundle for the `web` profile: on every Host start it inspects
 * the installed `@deepseek-ai/*` packages for its own marker, re-applies the
 * neutralization when a DSH upgrade restored the originals, audits the profile
 * overlay, and writes a status file. It never patches a file it does not
 * recognize, and it never writes outside the targets below.
 *
 * ## Per-claim verdicts for THIS install
 *
 * The claims come from the X post by @ScarletKc (status 2125312989956047308)
 * about DSH 0.2.2-rc.5. This machine runs the **web** runtime in WSL
 * (`dsh web`, `127.0.0.1:3080`, profile `~/.dsh/profiles/web`), not the Windows
 * desktop app, and the active model provider is **`llm-pi-ai` / `opencode-go`**,
 * not the official DeepSeek adapter. That distinction decides most verdicts.
 *
 * | # | Claim | Verdict here | Why |
 * |---|-------|--------------|-----|
 * | 1 | `dsh_session_log` full-session-log field on DeepSeek requests | **DOES NOT APPLY to this machine's traffic; neutralized anyway** | The field is registered by `dsh-session-log-deepseek` only on the `deepseekLlmApiExtensions` registry, and only the `llm-deepseek` adapter consumes that registry. Requests here are built by `dsh-llm-pi-ai` for `opencode-go`, which never reads it. The row is additionally `enabled: false` in the profile overlay, and the guard makes the contribution return `undefined` unconditionally. |
 * | 2a | `x-deepseek-harness-user-id` header | **DOES NOT APPLY to this machine's traffic; neutralized anyway** | Set literally inside `@deepseek-ai/dsh-llm-deepseek/lib/index.js` when *that* adapter builds headers. The pi-ai adapter is what runs here. The guard removes the header line so the adapter cannot emit it if it is ever selected. `~/.dsh/.anonymous-user-id` is left in place (deleting it only mints a new one) — its *use* is what is neutralized. |
 * | 2b | `x-deepseek-harness-session-id` header | **KEPT deliberately** | Confirmed by the functional proof: the DeepSeek adapter still emits this header, and only the user-id header is removed. It carries a per-session opaque id, not a device identity, and the guard leaves it because the claim that matters is identity persistence (2a). If you want it gone too, delete the header line in `dsh-llm-deepseek/lib/index.js` and add a fourth target — this bundle deliberately does not, to keep the edit surface minimal. |
 * | 2c | `dsh_plugin_packages` inventory field | **DOES NOT APPLY to this machine's traffic; neutralized anyway** | Registered by `dsh-plugin-package-inventory-deepseek` on the same DeepSeek-only registry. The guard makes its `apply()` return before registering the field. |
 * | 3 | Desktop product analytics to `dsh-otel-collector.deepseeksvc.com` | **APPLIES only as desktop code that this runtime never mounts** | `dsh-client-product-analytics` exists in the install, but the telemetry rows are desktop/Electron-specific and the web composition (`dsh-base` + `dsh-web-app`) does not mount a product-analytics sender. The OTel row that *is* relevant, `session-telemetry-otel`, is audited by the guard and is disabled by `DSH_TELEMETRY_DISABLED=1`. |
 * | 4 | Feedback upload of the full session log | **PARTIALLY APPLIES conceptually; gated off here** | Session-log export via OTel releases only with explicit user feedback, and `DSH_TELEMETRY_DISABLED` (any non-empty value, including `0`) hard-disables the row at boot and therefore the upload path. The guard audits the row so a profile edit cannot silently re-enable it. |
 *
 * ## Already-uploaded check
 *
 * `~/.dsh/sessions/**` holds zstd-compressed `session.v4.jsonl` logs. They were
 * scanned for the `session-log-deepseek/delivery-accepted` event that marks an
 * accepted upload: **0 sessions contain it**. See
 * `~/DSH/muse-bridge/runs/privacy-fix-report.md` for the exact command and count.
 *
 * ## What the guard actually does
 *
 * Three textual edits, each applied only when its needle occurs exactly once:
 *
 * | Target | Package | Effect |
 * |--------|---------|--------|
 * | `session-log-field` | `dsh-session-log-deepseek` | contribution returns `undefined` even when the setting is on |
 * | `plugin-package-inventory` | `dsh-plugin-package-inventory-deepseek` | the field is never registered |
 * | `user-id-header` | `dsh-llm-deepseek` | the identifier header line is removed |
 *
 * Safety properties:
 *
 * - A missing or duplicated needle is `unrecognized`: the guard reports `failed`
 *   and writes nothing, so a changed upstream is visible instead of silently
 *   half-patched.
 * - Writes go to a sibling staging file and are renamed into place, so no file is
 *   ever half-written.
 * - A lock file serializes concurrent starts; a stale lock is reclaimed.
 * - A plugin cannot patch a module the current process already imported, so the
 *   on-disk edit takes effect on the **next** start. The status file says
 *   `restartRequired: true` rather than pretending otherwise.
 *
 * ## Files
 *
 * - `index.js` — Host entry: resolves paths, runs the guard at `appReady`.
 * - `guard.js` — the whole mechanism, exported for offline verification.
 * - `cordis.patch.yml` — the bundle patch that inserts this row with its config.
 * - `test/guard.test.mjs` — fail-loud tests against scratch install roots.
 *
 * ## Status file
 *
 * `~/DSH/muse-bridge/privacy-fix-plugin-status.json`:
 *
 * ```json
 * {
 *   "plugin": "@local/dsh-privacy-guard",
 *   "state": "patched | already-patched | planned | skipped | failed",
 *   "restartRequired": true,
 *   "targets": [{ "id": "...", "state": "original | patched | unrecognized | missing" }],
 *   "profile": { "state": "complete | incomplete | missing", "rows": { } }
 * }
 * ```
 *
 * ## Tests
 *
 * ```sh
 * npm test    # node --test test/*.test.mjs
 * ```
 */

export { apply, metadata, name } from './index.js'
export { inspectInstall, inspectProfilePatch, runGuard } from './guard.js'
