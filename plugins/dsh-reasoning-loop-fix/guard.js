/**
 * dsh-reasoning-loop-fix — durable on-disk guard for the pi-ai reasoning-loop fix.
 *
 * The fix for the opencode-go/deepseek-v4.1-flash infinite Thinking loop lives in
 * the installed `@deepseek-ai/dsh-llm-pi-ai` package: unsigned Anthropic thinking
 * is dropped from replay unless the model allows an empty signature
 * (`allowEmptySignature`), and a stalled reasoning stream is stopped with
 * `REASONING_LOOP`. Any DSH / dsh-llm-pi-ai upgrade overwrites that package and
 * silently removes the fix, so this module re-applies it at plugin startup.
 *
 * Mechanism (evidence: docs/load-order-evidence.md §4):
 *  - load order does not help: sibling bundle imports run concurrently
 *    (cordis-plugin-loader/src/config/group.ts:49-66) and pi-ai is imported in
 *    the same boot batch, so a plugin can never patch the module the process
 *    already holds. On-disk patching is therefore the durable mechanism, and it
 *    takes effect for the next process.
 *  - the guard reports that limit honestly with `restartRequired` in the status
 *    file instead of pretending the running process is protected.
 *
 * Safety rules implemented here:
 *  - detection is marker based, per artifact, never a whole-file hash;
 *  - a patch is applied to a sibling staging copy first and swapped in with
 *    `rename` only after markers and tests pass, so a failed patch can never
 *    leave a half-patched package;
 *  - `git apply --check` runs first and any rejected hunk aborts the run;
 *  - every run writes `reasoning-fix-plugin-status.json` (applied /
 *    already-present / failed + reason + timestamp + marker detail + tests);
 *  - the live package is only read during development; the tests and the
 *    roundtrip harness operate on scratch copies.
 */

import { existsSync } from 'node:fs'
import { copyFile, cp, mkdir, mkdtemp, open, readFile, rename, rm, stat, symlink, unlink, writeFile } from 'node:fs/promises'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { homedir, tmpdir } from 'node:os'
import { basename, dirname, join, resolve } from 'node:path'
import { resolveSettings } from './env.js'

const execFileAsync = promisify(execFile)

/** Resolved configuration; the contract defaults reproduce the old literals. */
const SETTINGS = resolveSettings()

/** Bundle name, also used in log lines and the status file. */
export const PLUGIN_NAME = '@local/dsh-reasoning-loop-fix'
/** Keep in sync with package.json. */
export const PLUGIN_VERSION = '0.1.0'

/** The single installed copy of the package (evidence §5). */
export const DEFAULT_PACKAGE_DIR = join(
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
  'dsh-llm-pi-ai',
)
/** The saved fix patch (403 lines, 8 files). */
export const DEFAULT_PATCH_PATH = join(homedir(), 'DSH', 'dsh-llm-pi-ai-reasoning-loop-fix.patch')
/** Fail-safe status file, readable outside DSH ($DSH_BRIDGE_HOME). */
export const DEFAULT_STATUS_PATH = join(SETTINGS.bridgeHome, 'reasoning-fix-plugin-status.json')
/** The saved reasoning-loop regression test. */
export const DEFAULT_TEST_PATH = join(homedir(), 'DSH', 'dsh-llm-pi-ai-reasoning-loop.test.mjs')

/** A lock older than this is treated as abandoned by a crashed process. */
const LOCK_STALE_MS = 15 * 60_000
/** How long to wait for a concurrent guard run before skipping. */
const LOCK_WAIT_MS = 10_000
const LOCK_RETRY_MS = 250
const GIT_MAX_BUFFER = 8 * 1024 * 1024
const TEST_MAX_BUFFER = 16 * 1024 * 1024
const TEST_TIMEOUT_MS = 180_000
const OUTPUT_TAIL_CHARS = 6_000

/**
 * Per-artifact marker table. A group is present only when every marker is
 * found in its file; `state` is `present` only when every group is present.
 * The markers are code fragments from the patch, not hashes, so an upstream
 * file may change freely around them.
 */
export const MARKER_GROUPS = [
  {
    id: 'src-prefix-binding',
    file: 'src/prefix-binding.ts',
    markers: [
      'function unsignedThinking(',
      'function withoutReplayThinking(',
      'const dropUnsigned = !allowEmptySignature',
      'allowEmptySignature: boolean,',
    ],
  },
  {
    id: 'src-adapter',
    file: 'src/adapter.ts',
    markers: [
      "const allowEmptySignature = model.api === 'anthropic-messages'",
      'allowEmptySignature,',
    ],
  },
  {
    id: 'src-reasoning-loop',
    file: 'src/reasoning-loop.ts',
    markers: [
      "export const REASONING_LOOP_CODE = 'REASONING_LOOP'",
      'const MIN_REPEATED_CHARS = 600',
    ],
  },
  {
    id: 'src-stream',
    file: 'src/stream.ts',
    markers: [
      "from './reasoning-loop.ts'",
      'detectReasoningLoop(accumulated)',
    ],
  },
  {
    id: 'src-index',
    file: 'src/index.ts',
    markers: ["export { detectReasoningLoop, REASONING_LOOP_CODE } from './reasoning-loop.ts'"],
  },
  {
    id: 'lib-index',
    file: 'lib/index.js',
    markers: [
      'const REASONING_LOOP_CODE = "REASONING_LOOP";',
      'function detectReasoningLoop(text)',
      'const dropUnsigned = !allowEmptySignature;',
      'function withoutReplayThinking(message, removeSigned, removeUnsigned)',
      'function bindThinkingToPrefix(context, api, prefixDigests, manualThinking, allowEmptySignature, onOmitted)',
      'const allowEmptySignature = model.api === "anthropic-messages" && model.compat?.allowEmptySignature === true;',
      'REASONING_LOOP_CODE, apply, detectReasoningLoop',
    ],
  },
  {
    id: 'lib-types-index',
    file: 'lib/types/index.d.ts',
    markers: ["export { detectReasoningLoop, REASONING_LOOP_CODE } from './reasoning-loop.ts';"],
  },
  {
    id: 'lib-types-prefix-binding',
    file: 'lib/types/prefix-binding.d.ts',
    markers: ['manualThinking: boolean, allowEmptySignature: boolean,'],
  },
  {
    id: 'lib-types-reasoning-loop',
    file: 'lib/types/reasoning-loop.d.ts',
    markers: ['export declare function detectReasoningLoop(text: string)'],
  },
]

/**
 * Files the saved patch needs but does not create.
 *
 * The patch creates `lib/types/reasoning-loop.d.ts` (via `/dev/null`) and adds
 * the detector to `lib/index.js`, but the original manual fix also added
 * `src/reasoning-loop.ts` and that new file is not in the patch. Without it the
 * patched `src/stream.ts` imports a missing module and the saved tests cannot
 * run, so the guard installs an exact copy from `assets/`.
 */
export const PATCH_ASSETS = [
  {
    id: 'src-reasoning-loop',
    from: 'src-reasoning-loop.ts',
    to: 'src/reasoning-loop.ts',
    markers: ['export const REASONING_LOOP_CODE', 'const MIN_REPEATED_CHARS = 600'],
  },
]

function defaultLogger() {
  return {
    info: (message) => console.log(message),
    warn: (message) => console.warn(message),
    error: (message) => console.error(message),
  }
}

function pickString(value) {
  return typeof value === 'string' && value.trim() !== '' ? resolve(value.trim()) : undefined
}

/**
 * Resolve the effective options. Explicit options win over the row config; the
 * defaults are the live install paths from the load-order evidence.
 * @param {object} input - row config or explicit run options.
 * @returns {object} normalized options.
 */
export function normalizeOptions(input) {
  const source = input ?? {}
  return {
    packageDir: pickString(source.packageDir) ?? DEFAULT_PACKAGE_DIR,
    patchPath: pickString(source.patchPath) ?? DEFAULT_PATCH_PATH,
    statusPath: pickString(source.statusPath) ?? DEFAULT_STATUS_PATH,
    testPath: pickString(source.testPath) ?? DEFAULT_TEST_PATH,
    depsDir: pickString(source.depsDir),
    verifyWhenPresent: source.verifyWhenPresent !== false,
    requireTests: source.requireTests !== false,
    dryRun: source.dryRun === true,
  }
}

/**
 * Find the package directory from the runtime resolution table when the row
 * config does not name it (evidence §5: `ctx.get('pluginPackages').resolution`).
 * @param resolution - the runtime resolution table, if the service exists.
 * @returns the pi-ai package directory, or undefined.
 */
export function resolvePackageDirFromResolution(resolution) {
  const entries = resolution?.entries
  if (!Array.isArray(entries)) return undefined
  const entry = entries.find((candidate) => candidate?.name === '@deepseek-ai/dsh-llm-pi-ai'
    && typeof candidate?.packageDir === 'string' && candidate.packageDir !== '')
  return entry?.packageDir
}

/**
 * Inspect the package's fix markers, per artifact.
 * @param packageDir - package root to inspect.
 * @returns {{state: 'present'|'missing'|'partial'|'invalid', packageDir: string, groups: object[], present: number, total: number, version?: string, reason?: string}}
 */
export async function inspectPackage(packageDir) {
  const total = MARKER_GROUPS.length
  let isDirectory = false
  try {
    isDirectory = (await stat(packageDir)).isDirectory()
  } catch {
    isDirectory = false
  }
  if (!isDirectory) {
    return {
      state: 'invalid',
      packageDir,
      groups: [],
      present: 0,
      total,
      reason: `package directory not found: ${packageDir}`,
    }
  }

  let version
  try {
    version = JSON.parse(await readFile(join(packageDir, 'package.json'), 'utf8')).version
  } catch {
    version = undefined
  }

  const groups = []
  for (const group of MARKER_GROUPS) {
    let text
    try {
      text = await readFile(join(packageDir, group.file), 'utf8')
    } catch {
      groups.push({ id: group.id, file: group.file, filePresent: false, present: false, missing: [...group.markers] })
      continue
    }
    const missing = group.markers.filter((marker) => !text.includes(marker))
    groups.push({ id: group.id, file: group.file, filePresent: true, present: missing.length === 0, missing })
  }

  const present = groups.filter((group) => group.present).length
  const state = present === total ? 'present' : present === 0 ? 'missing' : 'partial'
  return { state, packageDir, groups, present, total, version }
}

/** Compact, JSON-safe marker detail for the status file. */
export function summarizeMarkers(markers) {
  if (markers === undefined) return null
  return {
    state: markers.state,
    present: markers.present,
    total: markers.total,
    version: markers.version ?? null,
    groups: (markers.groups ?? []).map((group) => ({
      id: group.id,
      file: group.file,
      filePresent: group.filePresent,
      present: group.present,
      missing: group.missing,
    })),
  }
}

/** Newest mtime among the files that carry a marker. */
async function newestMarkerMtime(markers) {
  let newest = 0
  for (const group of markers.groups ?? []) {
    if (group.filePresent !== true) continue
    try {
      const info = await stat(join(markers.packageDir, group.file))
      if (info.mtimeMs > newest) newest = info.mtimeMs
    } catch {
      // A vanished file only means there is nothing to compare.
    }
  }
  return newest
}

/**
 * Decide whether the running process predates the on-disk fix.
 *
 * A patch applied by this run always needs a restart. When the markers were
 * already present, the newest marker mtime is compared with this process's
 * start time: a file written after the process started was not loaded by it.
 * @param markers - result of {@link inspectPackage}.
 * @param appliedNow - whether this run swapped a patched copy in.
 * @returns {Promise<boolean>} whether a restart is required to activate the fix.
 */
export async function computeRestartRequired(markers, appliedNow = false) {
  if (appliedNow) return true
  const newest = await newestMarkerMtime(markers)
  if (newest === 0) return false
  const processStartedAt = Date.now() - process.uptime() * 1000
  return newest > processStartedAt + 1_000
}

/** Whether the `git` binary needed by `git apply` is available. */
async function gitAvailable() {
  try {
    await execFileAsync('git', ['--version'], { encoding: 'utf8', timeout: 10_000 })
    return true
  } catch {
    return false
  }
}

function parseRejectedHunks(stderr) {
  const rejected = []
  for (const line of String(stderr).split('\n')) {
    const text = line.trim()
    if (text === '') continue
    if (text.startsWith('error: patch failed:')
      || text.startsWith('error: ') && (text.includes('patch does not apply')
        || text.includes('already exists in working directory')
        || text.includes('No such file or directory'))) {
      if (!rejected.includes(text)) rejected.push(text)
    }
  }
  return rejected
}

async function gitApplyCheck(cwd, patchPath) {
  try {
    const { stderr } = await execFileAsync('git', ['apply', '--check', '--whitespace=nowarn', patchPath], {
      cwd,
      encoding: 'utf8',
      maxBuffer: GIT_MAX_BUFFER,
    })
    return { ok: true, stderr }
  } catch (error) {
    const stderr = String(error?.stderr ?? error?.message ?? error)
    return { ok: false, stderr, rejected: parseRejectedHunks(stderr) }
  }
}

async function gitApply(cwd, patchPath) {
  try {
    const { stderr } = await execFileAsync('git', ['apply', '--whitespace=nowarn', patchPath], {
      cwd,
      encoding: 'utf8',
      maxBuffer: GIT_MAX_BUFFER,
    })
    return { ok: true, stderr }
  } catch (error) {
    const stderr = String(error?.stderr ?? error?.message ?? error)
    return { ok: false, stderr, rejected: parseRejectedHunks(stderr) }
  }
}

function stamp() {
  const date = new Date()
  const pad = (value) => String(value).padStart(2, '0')
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}`
    + `T${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`
}

/** Sibling path next to the package, so the swap stays on one filesystem. */
function siblingPath(packageDir, label) {
  return join(dirname(packageDir), `${basename(packageDir)}.${label}-${process.pid}-${Date.now()}`)
}

/**
 * Copy the package to a sibling staging directory and dry-run the patch there.
 * The target package is only read. Any rejected hunk makes the plan fail.
 * @param {{packageDir: string, patchPath: string, stagingDir?: string}} options
 * @returns {Promise<{ok: boolean, stagingDir: string, error?: string, rejected: string[], stderr?: string}>}
 */
export async function planPatch({ packageDir, patchPath, stagingDir }) {
  const rejected = []
  if (!existsSync(packageDir)) {
    return { ok: false, stagingDir: '', rejected, error: `package directory not found: ${packageDir}` }
  }
  if (!existsSync(patchPath)) {
    return { ok: false, stagingDir: '', rejected, error: `patch file not found: ${patchPath}` }
  }
  if (!(await gitAvailable())) {
    return { ok: false, stagingDir: '', rejected, error: 'git is not available on PATH; the saved patch cannot be applied safely' }
  }

  const staging = stagingDir ?? siblingPath(packageDir, 'reasoning-fix-staging')
  try {
    await cp(packageDir, staging, { recursive: true, verbatimSymlinks: true, preserveTimestamps: true })
    const check = await gitApplyCheck(staging, patchPath)
    if (!check.ok) {
      return { ok: false, stagingDir: staging, rejected: check.rejected, stderr: check.stderr, error: 'git apply --check rejected the patch' }
    }
    return { ok: true, stagingDir: staging, rejected: [] }
  } catch (error) {
    return { ok: false, stagingDir: staging, rejected, error: `staging copy failed: ${String(error?.message ?? error)}` }
  }
}

/** Remove a staging directory (never the package). */
export async function discardPlan(plan) {
  if (plan?.stagingDir) await rm(plan.stagingDir, { recursive: true, force: true }).catch(() => {})
}

/**
 * Install the companion files the saved patch does not create. A file that is
 * present but is not the guard's copy is a conflict, not something to clobber.
 */
async function installAssets(stagingDir) {
  const installed = []
  for (const asset of PATCH_ASSETS) {
    const target = join(stagingDir, asset.to)
    let current
    try {
      current = await readFile(target, 'utf8')
    } catch {
      current = undefined
    }
    if (current !== undefined) {
      const missing = asset.markers.filter((marker) => !current.includes(marker))
      if (missing.length > 0) {
        throw new Error(`asset conflict: ${asset.to} exists but is not the guard's copy (missing: ${missing.join(', ')})`)
      }
      continue
    }
    await mkdir(dirname(target), { recursive: true })
    await copyFile(new URL(`./assets/${asset.from}`, import.meta.url), target)
    installed.push(asset.to)
  }
  return installed
}

/**
 * Apply the patch inside an existing plan's staging directory and verify the
 * staging markers. Nothing outside the staging directory is touched.
 * @param {{ok: boolean, stagingDir: string}} plan - result of {@link planPatch}.
 * @param {{patchPath: string}} options
 * @returns {Promise<{assetsInstalled: string[], markers: object}>}
 */
export async function applyPlan(plan, { patchPath }) {
  if (!plan?.ok) throw new Error('cannot apply a failed plan')
  const applied = await gitApply(plan.stagingDir, patchPath)
  if (!applied.ok) {
    const error = new Error(`git apply failed in staging: ${applied.rejected.join('; ') || applied.stderr}`)
    error.rejected = applied.rejected
    error.stderr = applied.stderr
    throw error
  }
  const assetsInstalled = await installAssets(plan.stagingDir)
  const markers = await inspectPackage(plan.stagingDir)
  return { assetsInstalled, markers }
}

/**
 * Locate a `node_modules` directory that can satisfy the package's imports.
 * The live install is `.../@deepseek-ai/dsh/node_modules/@deepseek-ai/dsh-llm-pi-ai`,
 * so the hoisted dependencies live two levels up; a scratch copy has no such
 * ancestor, hence the fallback to the live install's node_modules.
 */
export function resolveDepsDir(targetDir, explicit) {
  if (typeof explicit === 'string' && existsSync(join(explicit, '@deepseek-ai', 'cordis'))) return explicit
  for (const base of [targetDir, DEFAULT_PACKAGE_DIR]) {
    let dir = resolve(base)
    for (let depth = 0; depth < 10; depth += 1) {
      const parent = dirname(dir)
      if (parent === dir) break
      dir = parent
      if (existsSync(join(dir, '@deepseek-ai', 'cordis'))) return dir
    }
  }
  return undefined
}

/**
 * Rewrite the saved test's absolute import of the live bundle so the test
 * exercises the target tree instead. Only the quoted module path changes.
 */
export function rewriteTestImports(source) {
  let rewrites = 0
  const pattern = /(['"])([^'"\n]*\/dsh-llm-pi-ai\/lib\/index\.js)\1/g
  const text = source.replace(pattern, () => {
    rewrites += 1
    return "'./lib/index.js'"
  })
  return { text, rewrites }
}

function tail(text, limit = OUTPUT_TAIL_CHARS) {
  const value = String(text ?? '')
  return value.length > limit ? `…${value.slice(-limit)}` : value
}

/**
 * Run the saved reasoning-loop tests against a copy of the target tree.
 *
 * The tests import TypeScript sources, which Node only type-strips outside
 * `node_modules`, so the target's `src/` and `lib/` are copied to a temporary
 * package root with a `node_modules` symlink to the resolved dependency
 * directory. The saved test's absolute import of the installed bundle is
 * rewritten to `./lib/index.js`, so the target's bundle is what gets checked.
 * @param {{targetDir: string, testPath: string, depsDir?: string, timeoutMs?: number}} options
 * @returns {Promise<object>} `{ran, ok, checks, exitCode, output, reason?}`
 */
export async function runReasoningTests({ targetDir, testPath, depsDir, timeoutMs = TEST_TIMEOUT_MS }) {
  if (!existsSync(testPath)) {
    return { ran: false, ok: false, reason: `test file not found: ${testPath}` }
  }
  if (!existsSync(join(targetDir, 'src'))) {
    return { ran: false, ok: false, reason: `target has no src directory: ${targetDir}` }
  }
  const resolvedDeps = resolveDepsDir(targetDir, depsDir)
  if (resolvedDeps === undefined) {
    return { ran: false, ok: false, reason: 'no node_modules directory with @deepseek-ai/cordis found for the target' }
  }

  const root = await mkdtemp(join(tmpdir(), 'dsh-reasoning-fix-test-'))
  try {
    const packageRoot = join(root, 'package')
    for (const entry of ['src', 'lib', 'package.json']) {
      const from = join(targetDir, entry)
      if (!existsSync(from)) continue
      await cp(from, join(packageRoot, entry), { recursive: true, verbatimSymlinks: true, preserveTimestamps: true })
    }
    await symlink(resolvedDeps, join(packageRoot, 'node_modules'), 'dir')
    const source = await readFile(testPath, 'utf8')
    const rewritten = rewriteTestImports(source)
    await writeFile(join(packageRoot, 'test-guard.mjs'), rewritten.text, 'utf8')

    try {
      const { stdout, stderr } = await execFileAsync(process.execPath, ['test-guard.mjs'], {
        cwd: packageRoot,
        encoding: 'utf8',
        timeout: timeoutMs,
        maxBuffer: TEST_MAX_BUFFER,
        env: { ...process.env, NODE_NO_WARNINGS: '1' },
      })
      const output = `${stdout}${stderr}`
      const checksMatch = /(\d+) checks passed/.exec(stdout)
      return {
        ran: true,
        ok: true,
        checks: checksMatch ? Number(checksMatch[1]) : undefined,
        passLines: stdout.split('\n').filter((line) => line.startsWith('PASS ')).length,
        exitCode: 0,
        depsDir: resolvedDeps,
        libImportRewritten: rewritten.rewrites > 0,
        output: tail(output),
      }
    } catch (error) {
      const output = `${error?.stdout ?? ''}${error?.stderr ?? ''}`
      return {
        ran: true,
        ok: false,
        exitCode: typeof error?.code === 'number' ? error.code : null,
        timedOut: error?.killed === true,
        depsDir: resolvedDeps,
        libImportRewritten: rewritten.rewrites > 0,
        reason: error?.killed === true ? `tests timed out after ${timeoutMs} ms` : `tests exited ${String(error?.code ?? 'with an error')}`,
        output: tail(output || String(error?.message ?? error)),
      }
    }
  } finally {
    await rm(root, { recursive: true, force: true }).catch(() => {})
  }
}

/** Whether the process that wrote a lock file is still alive. */
function ownerAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return true
  } catch (error) {
    // EPERM means the process exists but belongs to someone else.
    return error?.code === 'EPERM'
  }
}

/**
 * Take the run lock. A lock whose owner process is gone is abandoned (a crashed
 * run must not block the next start), and so is one older than {@link LOCK_STALE_MS}.
 * @param {string} lockPath - lock file next to the status file.
 * @returns {Promise<{release: Function}|undefined>} the lock, or undefined when
 *   another live run holds it past the wait window.
 */
async function acquireLock(lockPath) {
  const deadline = Date.now() + LOCK_WAIT_MS
  for (;;) {
    try {
      const handle = await open(lockPath, 'wx')
      await handle.writeFile(JSON.stringify({ pid: process.pid, at: new Date().toISOString() }))
      return {
        release: async () => {
          await handle.close().catch(() => {})
          await unlink(lockPath).catch(() => {})
        },
      }
    } catch (error) {
      if (error?.code !== 'EEXIST') throw error
      const info = await stat(lockPath).catch(() => undefined)
      if (info === undefined) continue
      let owner
      try {
        owner = JSON.parse(await readFile(lockPath, 'utf8')).pid
      } catch {
        owner = undefined
      }
      if (owner === process.pid || !ownerAlive(owner) || Date.now() - info.mtimeMs > LOCK_STALE_MS) {
        await unlink(lockPath).catch(() => {})
        continue
      }
      if (Date.now() >= deadline) return undefined
      await new Promise((done) => setTimeout(done, LOCK_RETRY_MS))
    }
  }
}

async function writeStatusFile(statusPath, payload) {
  await mkdir(dirname(statusPath), { recursive: true })
  const temporary = `${statusPath}.tmp-${process.pid}`
  await writeFile(temporary, `${JSON.stringify(payload, null, 2)}\n`, 'utf8')
  await rename(temporary, statusPath)
}

/**
 * Swap the verified staging copy in, keeping a `.pre-reasoning-fix-<stamp>`
 * backup. Both renames are on the same filesystem; a failed second rename
 * restores the original package.
 */
async function swapIn(stagingDir, packageDir) {
  const backupDir = siblingPath(packageDir, `pre-reasoning-fix-${stamp()}`)
  await rename(packageDir, backupDir)
  try {
    await rename(stagingDir, packageDir)
  } catch (error) {
    await rename(backupDir, packageDir).catch(() => {})
    throw error
  }
  return backupDir
}

function describeMarkers(markers) {
  if (markers === undefined) return 'no marker detail'
  const missing = (markers.groups ?? []).filter((group) => !group.present).map((group) => group.id)
  return `${markers.present}/${markers.total} artifacts present${missing.length > 0 ? `; missing: ${missing.join(', ')}` : ''}`
}

/**
 * Run the guard once: inspect, plan, apply atomically, verify, and always write
 * the status file (except in dry-run mode).
 *
 * @param {object} options - see {@link normalizeOptions}; `logger` is optional.
 * @param {{info: Function, warn: Function, error: Function}} [options.logger]
 * @returns {Promise<object>} the status payload (also written unless dryRun).
 */
export async function runGuard(options = {}) {
  const startedAt = Date.now()
  const logger = options.logger ?? defaultLogger()
  const opts = normalizeOptions(options)
  const statusBase = {
    schemaVersion: 1,
    plugin: { name: PLUGIN_NAME, version: PLUGIN_VERSION },
    packageDir: opts.packageDir,
    patchPath: opts.patchPath,
    statusPath: opts.statusPath,
    testPath: opts.testPath,
    dryRun: opts.dryRun,
    pid: process.pid,
  }

  let stagingDir
  let lock
  const finish = async (state, reason, extra = {}) => {
    const status = {
      ...statusBase,
      state,
      reason,
      timestamp: new Date().toISOString(),
      restartRequired: extra.restartRequired ?? (state === 'applied'),
      markers: summarizeMarkers(extra.markers),
      patch: {
        applied: state === 'applied',
        backupDir: extra.backupDir ?? null,
        assetsInstalled: extra.assetsInstalled ?? [],
      },
      tests: extra.tests ?? { ran: false, ok: false },
      failure: extra.failure ?? null,
      durationMs: Date.now() - startedAt,
    }
    if (opts.dryRun) {
      logger.info(`dsh-reasoning-loop-fix: dry-run ${state} — ${reason}`)
      return status
    }
    try {
      await writeStatusFile(opts.statusPath, status)
    } catch (error) {
      logger.error(`dsh-reasoning-loop-fix: could not write status file ${opts.statusPath}: ${String(error?.message ?? error)}`)
    }
    if (state === 'failed') {
      logger.error(`dsh-reasoning-loop-fix: FAILED — ${reason} (status file: ${opts.statusPath})`)
    } else {
      logger.info(`dsh-reasoning-loop-fix: ${state} — ${reason} (status file: ${opts.statusPath})`)
    }
    return status
  }

  if (!opts.dryRun) {
    try {
      lock = await acquireLock(`${opts.statusPath}.lock`)
    } catch (error) {
      logger.warn(`dsh-reasoning-loop-fix: lock unavailable (${String(error?.message ?? error)}); continuing without it`)
      lock = undefined
    }
    if (lock === undefined) {
      logger.warn(`dsh-reasoning-loop-fix: another run holds ${opts.statusPath}.lock; skipping this activation`)
      return { ...statusBase, state: 'skipped', reason: 'another guard run holds the lock', timestamp: new Date().toISOString(), restartRequired: false }
    }
  }

  try {
    const markers = await inspectPackage(opts.packageDir)
    if (markers.state === 'invalid') {
      return await finish('failed', `package directory is missing: ${opts.packageDir}`, {
        markers,
        failure: { stage: 'inspect', message: markers.reason ?? 'not a directory' },
      })
    }

    if (markers.state === 'present') {
      let tests = { ran: false, ok: false }
      if (opts.verifyWhenPresent) {
        tests = await runReasoningTests({ targetDir: opts.packageDir, testPath: opts.testPath, depsDir: opts.depsDir })
      }
      const restartRequired = await computeRestartRequired(markers, false)
      if (tests.ran && !tests.ok) {
        return await finish('failed', `fix markers are present but verification tests failed: ${tests.reason ?? 'see tests.output'}`, {
          markers,
          tests,
          restartRequired,
          failure: { stage: 'verify', message: tests.reason ?? 'tests failed', output: tests.output ?? null },
        })
      }
      const note = tests.ran
        ? `fix already present; ${tests.checks ?? tests.passLines ?? 0} checks passed on a copy of the installed package`
        : `fix already present; ${tests.reason ?? 'verification skipped'}`
      return await finish('already-present', note, { markers, tests, restartRequired })
    }

    // Missing or partial: try to repair from the saved patch, atomically.
    const plan = await planPatch({ packageDir: opts.packageDir, patchPath: opts.patchPath })
    stagingDir = plan.stagingDir || undefined
    if (!plan.ok) {
      return await finish('failed', `patch does not apply cleanly; package left untouched (${plan.rejected.length} rejected hunk error(s))`, {
        markers,
        failure: { stage: 'plan', message: plan.error ?? 'patch rejected', rejectedHunks: plan.rejected, stderr: tail(plan.stderr) },
      })
    }
    if (opts.dryRun) {
      await discardPlan(plan)
      stagingDir = undefined
      return await finish('dry-run', `patch applies cleanly; would patch ${opts.packageDir}`, {
        markers,
        restartRequired: true,
      })
    }

    let applied
    try {
      applied = await applyPlan(plan, { patchPath: opts.patchPath })
    } catch (error) {
      return await finish('failed', `patch failed inside the staging copy; package left untouched: ${String(error?.message ?? error)}`, {
        markers,
        failure: { stage: 'apply', message: String(error?.message ?? error), rejectedHunks: error?.rejected ?? [], stderr: tail(error?.stderr) },
      })
    }
    if (applied.markers.state !== 'present') {
      return await finish('failed', `patched staging copy still has incomplete markers (${describeMarkers(applied.markers)}); package left untouched`, {
        markers: applied.markers,
        failure: { stage: 'verify', message: 'marker re-check failed on staging' },
      })
    }

    const tests = await runReasoningTests({ targetDir: plan.stagingDir, testPath: opts.testPath, depsDir: opts.depsDir })
    if (tests.ran && !tests.ok && opts.requireTests) {
      return await finish('failed', `verification tests failed on the patched staging copy; package left untouched: ${tests.reason ?? 'see tests.output'}`, {
        markers: applied.markers,
        tests,
        failure: { stage: 'tests', message: tests.reason ?? 'tests failed', output: tests.output ?? null },
      })
    }
    if (tests.ran && !tests.ok) {
      logger.warn(`dsh-reasoning-loop-fix: tests could not be verified (${tests.reason ?? 'failed'}); installing because requireTests is false`)
    }

    const backupDir = await swapIn(plan.stagingDir, opts.packageDir)
    stagingDir = undefined
    const after = await inspectPackage(opts.packageDir)
    if (after.state !== 'present') {
      logger.error(`dsh-reasoning-loop-fix: swapped copy failed the marker re-check (${describeMarkers(after)}); backup kept at ${backupDir}`)
      return await finish('failed', `post-swap marker re-check failed (${describeMarkers(after)}); backup kept at ${backupDir}`, {
        markers: after,
        tests,
        restartRequired: true,
        backupDir,
        failure: { stage: 'post-swap', message: 'markers incomplete after swap' },
      })
    }

    return await finish('applied', 'fix applied atomically; the running process keeps its old module and the next start uses the fix', {
      markers: after,
      tests,
      restartRequired: true,
      backupDir,
      assetsInstalled: applied.assetsInstalled,
    })
  } catch (error) {
    return await finish('failed', `unexpected failure: ${String(error?.message ?? error)}`, {
      failure: { stage: 'unexpected', message: String(error?.stack ?? error) },
    })
  } finally {
    if (stagingDir !== undefined) await rm(stagingDir, { recursive: true, force: true }).catch(() => {})
    if (lock !== undefined) await lock.release()
  }
}
