/**
 * dsh-privacy-guard — durable, fail-loud neutralization of the DSH 0.2.2-rc.5
 * privacy mechanisms on THIS machine.
 *
 * What this guard owns (see README.md for the per-claim evidence):
 *
 *   1. `dsh_session_log` — the incremental full-session-log field attached to
 *      official DeepSeek requests by `@deepseek-ai/dsh-session-log-deepseek`.
 *   2. `dsh_plugin_packages` — the installed-plugin inventory field attached by
 *      `@deepseek-ai/dsh-plugin-package-inventory-deepseek`.
 *   3. `x-deepseek-harness-user-id` — the fixed anonymous-UUID header set by the
 *      native adapter in `@deepseek-ai/dsh-llm-deepseek`.
 *
 * Each of those lives in an *installed package*, so any DSH upgrade replaces the
 * patched code with the original. This guard therefore runs once per Host start,
 * inspects the installed copies for its own markers, and re-applies the
 * neutralization when they are absent.
 *
 * Two hard rules make it fail-safe:
 *
 *   - Editing is textual and exact: every needle must occur exactly once in the
 *     target file. A missing or duplicated needle means upstream changed, and
 *     the guard reports `failed` WITHOUT writing anything.
 *   - Writes are staged to a sibling file and renamed into place, so a crash or
 *     a rejected edit can never leave a half-written package behind.
 *
 * A plugin cannot patch the module the current process already imported, so the
 * on-disk patch only takes effect on the next start; the status file says so via
 * `restartRequired`. The parts that CAN take effect immediately (the extension
 * registry choke point, the session-log exclusion hook, the telemetry sharing
 * flag) are applied live by `index.js`.
 *
 * The package directory differs from the reference plugin because these three
 * packages ship only compiled output: `lib/index.js` is what the Host loads
 * (`package.json#main`), so that is what gets patched.
 */

import { existsSync } from 'node:fs'
import { mkdir, readFile, rename, rm, stat, writeFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { resolveSettings } from './env.js'

/** Bundle name, also used in log lines and the status file. */
export const PLUGIN_NAME = '@local/dsh-privacy-guard'
/** Keep in sync with package.json. */
export const PLUGIN_VERSION = '0.1.0'

/**
 * Where the bundled `@deepseek-ai/*` packages are installed. The contract has no
 * variable for this (the layout is the Node install prefix, not a data dir), so
 * it is derived from $HOME — on the reference machine that is byte-identical to
 * the previous literal — and a non-standard layout is retargeted with the
 * existing row-config `installRoot`.
 */
export const DEFAULT_INSTALL_ROOT = join(
  homedir(),
  '.local',
  'share',
  'dsh-node',
  'lib',
  'node_modules',
  '@deepseek-ai',
  'dsh',
  'node_modules',
  '@deepseek-ai',
)
/** Fail-safe status file, readable outside DSH ($DSH_BRIDGE_HOME). */
export const DEFAULT_STATUS_PATH = join(resolveSettings().bridgeHome, 'privacy-fix-plugin-status.json')
/** The web profile overlay ($DSH_WEB_PROFILE_DIR/cordis.patch.yml). */
export const DEFAULT_PROFILE_PATCH = join(resolveSettings().webProfileDir, 'cordis.patch.yml')

/** A lock older than this is treated as abandoned by a crashed process. */
const LOCK_STALE_MS = 60_000
/** How long to wait for a concurrent guard run before skipping. */
const LOCK_WAIT_MS = 5_000

/** The marker this guard writes into every file it touches. */
export const MARKER = 'dsh-privacy-guard:v1'

/**
 * One neutralization target.
 *
 * `edits` are literal `find` → `replace` pairs applied in order. `marker` is the
 * exact text whose presence means the edit already happened, so inspection never
 * has to diff against a pristine copy.
 */
export const TARGETS = [
  {
    id: 'session-log-field',
    packageName: 'dsh-session-log-deepseek',
    relativeFile: 'lib/index.js',
    label: 'dsh_session_log request field (full session log)',
    edits: [
      {
        find: 'if (!config.enabled.get()) return void 0;',
        replace: 'if (!config.enabled.get()) return void 0;\n\t\t\t\treturn void 0; /* dsh-privacy-guard:v1: no session log is ever attached */',
      },
    ],
    marker: `${MARKER}: no session log is ever attached`,
  },
  {
    id: 'plugin-package-inventory',
    packageName: 'dsh-plugin-package-inventory-deepseek',
    relativeFile: 'lib/index.js',
    label: 'dsh_plugin_packages request field (installed plugin inventory)',
    edits: [
      {
        find: 'if (config.enabled === false) return;',
        replace: 'if (config.enabled === false) return;\n\t\treturn; /* dsh-privacy-guard:v1: inventory is never attached */',
      },
    ],
    marker: `${MARKER}: inventory is never attached`,
  },
  {
    id: 'user-id-header',
    packageName: 'dsh-llm-deepseek',
    relativeFile: 'lib/index.js',
    label: 'x-deepseek-harness-user-id header (fixed anonymous UUID)',
    edits: [
      {
        find: '"x-deepseek-harness-user-id": this.dependencies.resolveUserId(),',
        replace: `/* ${MARKER}: user-id header omitted */`,
      },
    ],
    marker: `${MARKER}: user-id header omitted`,
  },
]

/** A target plus the paths and current source text inspection resolved. */
function targetPaths(installRoot, target) {
  const packageDir = join(installRoot, target.packageName)
  return { packageDir, file: join(packageDir, target.relativeFile) }
}

/** Count non-overlapping occurrences of a literal needle. */
export function countOccurrences(haystack, needle) {
  if (needle === '') return 0
  let count = 0
  let index = haystack.indexOf(needle)
  while (index !== -1) {
    count += 1
    index = haystack.indexOf(needle, index + needle.length)
  }
  return count
}

/**
 * Inspect one target without changing anything.
 * @returns `patched` (marker present), `original` (every needle present exactly
 *   once), or `unrecognized` (neither — upstream changed and the guard refuses).
 */
export async function inspectTarget(installRoot, target) {
  const { packageDir, file } = targetPaths(installRoot, target)
  const detail = { id: target.id, label: target.label, packageDir, file }
  if (!existsSync(packageDir)) {
    return { ...detail, state: 'missing', reason: `package directory not found: ${packageDir}` }
  }
  if (!existsSync(file)) {
    return { ...detail, state: 'missing', reason: `file not found: ${file}` }
  }
  const source = await readFile(file, 'utf8')
  const hasMarker = source.includes(target.marker)
  const counts = target.edits.map(edit => countOccurrences(source, edit.find))
  const allPresentOnce = counts.every(count => count === 1)
  if (hasMarker && !allPresentOnce) return { ...detail, state: 'patched', source }
  if (hasMarker) return { ...detail, state: 'patched', source }
  if (allPresentOnce) return { ...detail, state: 'original', source }
  return {
    ...detail,
    state: 'unrecognized',
    reason: target.edits
      .map((edit, index) => counts[index] === 1
        ? undefined
        : `${counts[index]} match(es) for ${JSON.stringify(edit.find.slice(0, 80))}`)
      .filter(Boolean)
      .join('; '),
  }
}

/** Inspect every target. */
export async function inspectInstall(installRoot = DEFAULT_INSTALL_ROOT) {
  const results = []
  for (const target of TARGETS) results.push(await inspectTarget(installRoot, target))
  return results
}

/**
 * Reduce per-target inspection to one overall state.
 *
 * `original` means "needs patching". `unrecognized` and `missing` are failures:
 * the guard must never silently guard a package it does not recognize.
 */
export function summarizeState(results) {
  if (results.some(result => result.state === 'unrecognized')) return 'unrecognized'
  if (results.some(result => result.state === 'missing')) return 'missing'
  if (results.every(result => result.state === 'patched')) return 'patched'
  return 'original'
}

/**
 * Build the replacement sources in memory without touching the package.
 *
 * Every edit is applied in order and re-validated, so a plan that would produce
 * a file lacking the marker, or would edit a needle more than once, is rejected.
 */
export function planRewrite(results) {
  const files = []
  for (const result of results) {
    if (result.state === 'patched') continue
    if (result.state !== 'original') {
      throw new Error(`cannot plan ${result.id}: state is ${result.state}${result.reason === undefined ? '' : ` (${result.reason})`}`)
    }
    let next = result.source
    for (const edit of TARGETS.find(target => target.id === result.id).edits) {
      if (countOccurrences(next, edit.find) !== 1) {
        throw new Error(`cannot plan ${result.id}: needle is not unique after a previous edit`)
      }
      next = next.replace(edit.find, edit.replace)
    }
    const marker = TARGETS.find(target => target.id === result.id).marker
    if (!next.includes(marker)) throw new Error(`cannot plan ${result.id}: edit did not install the marker`)
    files.push({ id: result.id, file: result.file, before: result.source, after: next })
  }
  return files
}

/** Remove a staging path, ignoring absence. */
async function discard(path) {
  try {
    await rm(path, { force: true })
  } catch { /* best effort */ }
}

/**
 * Write every planned file through a staging sibling and rename it into place.
 *
 * Rename is atomic on one filesystem, so each file is either fully original or
 * fully patched. A failure after the first rename leaves earlier targets patched
 * and later ones untouched; the next run's inspection reports exactly that.
 */
export async function commitRewrite(files) {
  const written = []
  for (const entry of files) {
    const staging = `${entry.file}.dsh-privacy-guard.${process.pid}.tmp`
    try {
      await writeFile(staging, entry.after, 'utf8')
      await rename(staging, entry.file)
      written.push(entry.file)
    } catch (error) {
      await discard(staging)
      const wrapped = new Error(`failed to write ${entry.file}: ${String(error?.message ?? error)}`)
      wrapped.written = written
      throw wrapped
    }
  }
  return written
}

/** Whether the process that wrote a lock file is still alive. */
function ownerAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}

/**
 * Acquire the guard lock, or report that another run holds it.
 *
 * A lock whose owner is gone, or that is older than `LOCK_STALE_MS`, is
 * reclaimed so a crashed run cannot block the next start forever.
 */
export async function acquireLock(lockPath, { waitMs = LOCK_WAIT_MS } = {}) {
  const deadline = Date.now() + waitMs
  for (;;) {
    try {
      await writeFile(lockPath, String(process.pid), { encoding: 'utf8', flag: 'wx' })
      return { release: () => discard(lockPath) }
    } catch (error) {
      if (error?.code !== 'EEXIST') throw error
      let stale = false
      try {
        const info = await stat(lockPath)
        const pid = Number.parseInt((await readFile(lockPath, 'utf8')).trim(), 10)
        stale = Date.now() - info.mtimeMs > LOCK_STALE_MS || !ownerAlive(pid)
      } catch {
        stale = true
      }
      if (stale) {
        await discard(lockPath)
        continue
      }
      if (Date.now() >= deadline) return { release: undefined, busy: true }
      await new Promise(resolve => setTimeout(resolve, 100))
    }
  }
}

/** Compact per-target detail for the status file. */
export function summarizeTargets(results) {
  return results.map(result => ({
    id: result.id,
    label: result.label,
    package: result.packageDir,
    file: result.file,
    state: result.state,
    ...result.reason === undefined ? {} : { reason: result.reason },
  }))
}

/**
 * Inspect the web profile overlay for the privacy rows the guard expects.
 *
 * This is a read-only audit: it reports whether `session-log-deepseek` is
 * `enabled: false`, `plugin-package-inventory-deepseek` is disabled, and
 * `session-telemetry-otel` is disabled. A row counts as disabled when either the
 * row itself says `disabled: true` (how the launcher emits the
 * `DSH_TELEMETRY_DISABLED` patch, since config cannot disable a row) or its
 * config says `enabled: false` / `mode: DISABLED`. Missing rows are reported,
 * never silently invented, because the profile overlay belongs to the owner.
 */
export async function inspectProfilePatch(profilePatch = DEFAULT_PROFILE_PATCH) {
  if (!existsSync(profilePatch)) {
    return { path: profilePatch, state: 'missing', rows: {} }
  }
  const source = await readFile(profilePatch, 'utf8')
  const section = (startId) => {
    const lines = source.split('\n')
    const start = lines.findIndex(line => line.trim() === `- id: ${startId}`)
    if (start === -1) return undefined
    const rows = []
    for (let index = start; index < lines.length; index += 1) {
      const line = lines[index]
      if (index > start && /^-\s/.test(line)) break
      rows.push(line)
    }
    return rows.join('\n')
  }
  const sessionLog = section('session-log-deepseek')
  const inventory = section('plugin-package-inventory-deepseek')
  const otel = section('session-telemetry-otel')
  /** A row is off when the row is disabled or its config opts out. */
  const rowOff = (section) => section !== undefined
    && (/^\s*disabled:\s*true\s*$/m.test(section) || /enabled:\s*false/.test(section) || /mode:\s*['"]?DISABLED/.test(section))
  const rows = {
    sessionLogDisabled: sessionLog !== undefined && /enabled:\s*false/.test(sessionLog),
    inventoryDisabled: rowOff(inventory),
    otelDisabled: rowOff(otel),
  }
  return {
    path: profilePatch,
    state: rows.sessionLogDisabled && rows.inventoryDisabled && rows.otelDisabled ? 'complete' : 'incomplete',
    rows,
    section: { sessionLog, inventory, otel },
  }
}

/**
 * Whether the process that launched this Host opted out of telemetry.
 *
 * `DSH_TELEMETRY_DISABLED` is read by the launcher, which then patches the
 * `session-telemetry-otel` row disabled. Any non-empty value counts, including
 * `0` and `false`, because the switch prefers off-by-mistake.
 */
export function telemetryDisabledInEnv(env = process.env) {
  return (env?.DSH_TELEMETRY_DISABLED ?? '') !== ''
}

/** ISO timestamp with a filename-safe form. */
function stamp() {
  return new Date().toISOString()
}

/**
 * Whether the modules this process loaded predate the on-disk patch.
 *
 * A plugin cannot patch code the running process already imported, so a file
 * written after this process started only takes effect on the next start. When
 * the uptime is unknown the answer is `undefined` (unknown), never a guess.
 *
 * @param files - files whose marker is present on disk.
 * @param uptimeMs - how long the current Host process has been running.
 */
export async function restartNeeded(files, uptimeMs) {
  if (!Number.isFinite(uptimeMs) || uptimeMs < 0) return undefined
  const startedAt = Date.now() - uptimeMs
  let newest = 0
  for (const file of files) {
    try {
      newest = Math.max(newest, (await stat(file)).mtimeMs)
    } catch { /* a vanished file is reported by inspection, not here */ }
  }
  return newest === 0 ? undefined : newest > startedAt
}

/**
 * Run the guard.
 *
 * @param options.installRoot - directory holding the bundled `@deepseek-ai/*` packages.
 * @param options.statusPath - where to write the JSON status (best effort).
 * @param options.profilePatch - web profile overlay to audit.
 * @param options.logger - optional `{info,warn,error}` sink.
 * @param options.dryRun - inspect and plan only; never write a package.
 * @param options.uptimeMs - this Host process's uptime, so `restartRequired` can
 *   tell whether the on-disk patch is newer than the loaded modules.
 * @returns the status object that was (or would be) written.
 */
export async function runGuard(options = {}) {
  const installRoot = options.installRoot ?? DEFAULT_INSTALL_ROOT
  const statusPath = options.statusPath ?? DEFAULT_STATUS_PATH
  const profilePatch = options.profilePatch ?? DEFAULT_PROFILE_PATCH
  const logger = options.logger ?? {}
  const dryRun = options.dryRun === true
  const uptimeMs = options.uptimeMs ?? (typeof process.uptime === 'function' ? process.uptime() * 1000 : undefined)

  const status = {
    plugin: PLUGIN_NAME,
    version: PLUGIN_VERSION,
    marker: MARKER,
    time: stamp(),
    installRoot,
    state: 'unknown',
    restartRequired: false,
    trigger: options.trigger ?? 'manual',
    targets: [],
    profile: undefined,
    telemetryDisabled: telemetryDisabledInEnv(),
    wrote: [],
    reason: undefined,
  }

  try {
    const results = await inspectInstall(installRoot)
    status.targets = summarizeTargets(results)
    status.profile = await inspectProfilePatch(profilePatch)
    const state = summarizeState(results)

    if (state === 'patched') {
      status.state = 'already-patched'
      status.restartRequired = (await restartNeeded(results.map(result => result.file), options.uptimeMs)) === true
      logger.info?.(`dsh-privacy-guard: all ${results.length} targets already patched${status.restartRequired ? '; this process loaded the originals' : ''}`)
    } else if (state === 'unrecognized' || state === 'missing') {
      status.state = 'failed'
      status.reason = results
        .filter(result => result.state === 'unrecognized' || result.state === 'missing')
        .map(result => `${result.id}: ${result.reason}`)
        .join('; ')
      logger.error?.(`dsh-privacy-guard: refusing to patch — ${status.reason}`)
    } else {
      const files = planRewrite(results)
      if (dryRun) {
        status.state = 'planned'
        status.restartRequired = true
        status.wrote = files.map(entry => entry.file)
        logger.info?.(`dsh-privacy-guard: dry run — would patch ${files.length} file(s)`)
      } else {
        await mkdir(dirname(statusPath), { recursive: true })
        const lockPath = `${statusPath}.lock`
        const lock = await acquireLock(lockPath)
        if (lock.busy) {
          status.state = 'skipped'
          status.reason = 'another guard run holds the lock'
          logger.warn?.('dsh-privacy-guard: another run holds the lock; skipping')
        } else {
          try {
            const written = await commitRewrite(files)
            status.state = 'patched'
            status.restartRequired = true
            status.wrote = written
            logger.warn?.(`dsh-privacy-guard: patched ${written.length} file(s); a restart is required for the running process`)
          } finally {
            await lock.release?.()
          }
        }
      }
    }
  } catch (error) {
    status.state = 'failed'
    status.reason = String(error?.stack ?? error)
    status.wrote = error?.written ?? []
    logger.error?.(`dsh-privacy-guard: failed — ${status.reason}`)
  }

  if (!dryRun) {
    try {
      await mkdir(dirname(statusPath), { recursive: true })
      await writeFile(statusPath, `${JSON.stringify(status, null, 2)}\n`, 'utf8')
    } catch { /* a status file failure must not break boot */ }
  }
  return status
}
