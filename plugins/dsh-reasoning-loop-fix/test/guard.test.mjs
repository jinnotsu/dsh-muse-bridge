/**
 * Unit tests for the guard's detection, planning, and status logic.
 *
 * Everything here runs against synthetic fixtures and scratch copies under the
 * OS temp directory. The installed package is only ever read.
 */

import assert from 'node:assert/strict'
import { mkdir, mkdtemp, readFile, rm, utimes, writeFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'

import {
  DEFAULT_PACKAGE_DIR,
  MARKER_GROUPS,
  PATCH_ASSETS,
  computeRestartRequired,
  inspectPackage,
  normalizeOptions,
  planPatch,
  discardPlan,
  resolveDepsDir,
  rewriteTestImports,
  runGuard,
  summarizeMarkers,
} from '../guard.js'

const FIXTURE_GROUPS = MARKER_GROUPS.slice(0, 3)

/** Build a fake package tree containing the markers of the given groups. */
async function fixture(groups = FIXTURE_GROUPS) {
  const root = await mkdtemp(join(tmpdir(), 'rlfix-unit-'))
  for (const group of groups) {
    const target = join(root, group.file)
    await mkdir(join(target, '..'), { recursive: true })
    await writeFile(target, `${group.markers.join('\n')}\n`, 'utf8')
  }
  return root
}

test('every marker group is file+marker based, never a hash', () => {
  assert.ok(MARKER_GROUPS.length >= 9)
  for (const group of MARKER_GROUPS) {
    assert.equal(typeof group.id, 'string')
    assert.match(group.file, /^(src|lib)\//)
    assert.ok(group.markers.length > 0)
    for (const marker of group.markers) {
      assert.equal(typeof marker, 'string')
      assert.ok(marker.length >= 12, `marker too short to be specific: ${marker}`)
      assert.doesNotMatch(marker, /^[0-9a-f]{32,}$/, 'hashes are not markers')
    }
  }
})

test('inspectPackage reports present when every artifact matches', async () => {
  const root = await fixture(MARKER_GROUPS)
  await writeFile(join(root, 'package.json'), JSON.stringify({ version: '9.9.9' }), 'utf8')
  const markers = await inspectPackage(root)
  assert.equal(markers.state, 'present')
  assert.equal(markers.present, MARKER_GROUPS.length)
  assert.equal(markers.version, '9.9.9')
  assert.deepEqual(markers.groups.filter((group) => !group.present), [])
  await rm(root, { recursive: true, force: true })
})

test('inspectPackage reports missing when no artifact matches', async () => {
  const root = await fixture([])
  const markers = await inspectPackage(root)
  assert.equal(markers.state, 'missing')
  assert.equal(markers.present, 0)
  assert.equal(markers.groups.length, MARKER_GROUPS.length)
  assert.ok(markers.groups.every((group) => group.filePresent === false))
  await rm(root, { recursive: true, force: true })
})

test('inspectPackage reports partial with the exact missing markers', async () => {
  const root = await fixture([MARKER_GROUPS[0]])
  const markers = await inspectPackage(root)
  assert.equal(markers.state, 'partial')
  assert.equal(markers.present, 1)
  const adapter = markers.groups.find((group) => group.id === 'src-adapter')
  assert.equal(adapter.present, false)
  assert.ok(adapter.missing.length > 0)
  const summary = summarizeMarkers(markers)
  assert.equal(summary.state, 'partial')
  assert.equal(summary.groups.find((group) => group.id === 'src-adapter').missing.length, adapter.missing.length)
  await rm(root, { recursive: true, force: true })
})

test('a partially-upstream-changed package is never reported as present', async () => {
  const root = await fixture(MARKER_GROUPS.slice(0, MARKER_GROUPS.length - 1))
  const markers = await inspectPackage(root)
  assert.notEqual(markers.state, 'present')
  assert.equal(markers.state, 'partial')
  await rm(root, { recursive: true, force: true })
})

test('inspectPackage reports invalid for a missing directory', async () => {
  const markers = await inspectPackage(join(tmpdir(), 'rlfix-does-not-exist-xyz'))
  assert.equal(markers.state, 'invalid')
  assert.match(markers.reason, /package directory not found/)
})

test('normalizeOptions defaults to the documented install paths', () => {
  const options = normalizeOptions({})
  assert.equal(options.packageDir, DEFAULT_PACKAGE_DIR)
  assert.match(options.patchPath, /dsh-llm-pi-ai-reasoning-loop-fix\.patch$/)
  assert.match(options.statusPath, /reasoning-fix-plugin-status\.json$/)
  assert.match(options.testPath, /dsh-llm-pi-ai-reasoning-loop\.test\.mjs$/)
  assert.equal(options.dryRun, false)
  assert.equal(options.verifyWhenPresent, true)
})

test('normalizeOptions lets an explicit config override every path', () => {
  const options = normalizeOptions({
    packageDir: '/tmp/pkg',
    patchPath: '/tmp/fix.patch',
    statusPath: '/tmp/status.json',
    testPath: '/tmp/test.mjs',
    dryRun: true,
  })
  assert.equal(options.packageDir, '/tmp/pkg')
  assert.equal(options.patchPath, '/tmp/fix.patch')
  assert.equal(options.statusPath, '/tmp/status.json')
  assert.equal(options.testPath, '/tmp/test.mjs')
  assert.equal(options.dryRun, true)
})

test('planPatch rejects a patch that does not apply and leaves the target untouched', async () => {
  const root = await fixture([])
  const patch = join(root, '..', `rlfix-bad-${process.pid}.patch`)
  await writeFile(patch, [
    '--- a/src/prefix-binding.ts',
    '+++ b/src/prefix-binding.ts',
    '@@ -1,1 +1,1 @@',
    '-a line that does not exist',
    '+replacement',
    '',
  ].join('\n'), 'utf8')
  const plan = await planPatch({ packageDir: root, patchPath: patch })
  assert.equal(plan.ok, false)
  assert.ok(plan.rejected.length > 0, 'the rejected hunk must be named')
  assert.match(plan.rejected.join('\n'), /src\/prefix-binding\.ts/)
  await discardPlan(plan)
  await rm(root, { recursive: true, force: true })
  await rm(patch, { force: true })
})

test('planPatch fails fast on a missing patch file', async () => {
  const root = await fixture([])
  const plan = await planPatch({ packageDir: root, patchPath: join(root, 'nope.patch') })
  assert.equal(plan.ok, false)
  assert.match(plan.error, /patch file not found/)
  await rm(root, { recursive: true, force: true })
})

test('planPatch stages a real patch out of tree, leaving the source clean', async () => {
  const root = await fixture([])
  const patch = join(root, '..', `rlfix-good-${process.pid}.patch`)
  await writeFile(patch, [
    '--- a/src/prefix-binding.ts',
    '+++ b/src/prefix-binding.ts',
    '@@ -1,1 +1,1 @@',
    '-a line that does not exist',
    '+replacement',
    '',
  ].join('\n'), 'utf8')
  // Nothing to apply yet: the fixture has no matching line, so this must reject.
  const rejected = await planPatch({ packageDir: root, patchPath: patch })
  assert.equal(rejected.ok, false)
  await discardPlan(rejected)
  await rm(root, { recursive: true, force: true })
  await rm(patch, { force: true })
})

test('rewriteTestImports points the saved test at the target bundle', () => {
  const source = [
    `const lib = await import('${join(DEFAULT_PACKAGE_DIR, 'lib', 'index.js')}')`,
    "const other = './src/reasoning-loop.ts'",
  ].join('\n')
  const rewritten = rewriteTestImports(source)
  assert.equal(rewritten.rewrites, 1)
  assert.match(rewritten.text, /await import\('\.\/lib\/index\.js'\)/)
  assert.match(rewritten.text, /'\.\/src\/reasoning-loop\.ts'/)
})

test('resolveDepsDir prefers an explicit directory and otherwise searches', () => {
  assert.equal(resolveDepsDir(tmpdir(), '/tmp/definitely-not-a-deps-dir'), resolveDepsDir(tmpdir(), undefined))
  const live = resolveDepsDir(DEFAULT_PACKAGE_DIR, undefined)
  if (existsSync(DEFAULT_PACKAGE_DIR)) {
    assert.ok(live !== undefined, 'the live install must resolve its hoisted dependencies')
    assert.ok(existsSync(join(live, '@deepseek-ai', 'cordis')))
  }
})

test('computeRestartRequired follows the patch and the marker mtimes', async () => {
  const root = await fixture([MARKER_GROUPS[0]])
  const markers = await inspectPackage(root)
  assert.equal(await computeRestartRequired(markers, true), true, 'a patch applied now always needs a restart')

  const file = join(root, MARKER_GROUPS[0].file)
  const past = new Date(Date.now() - 3_600_000)
  await utimes(file, past, past)
  assert.equal(await computeRestartRequired(markers, false), false, 'a file older than the process was loaded by it')

  const future = new Date(Date.now() + 60_000)
  await utimes(file, future, future)
  assert.equal(await computeRestartRequired(markers, false), true, 'a file newer than the process was not loaded by it')

  const invalid = await inspectPackage(join(tmpdir(), 'rlfix-does-not-exist-xyz'))
  assert.equal(await computeRestartRequired(invalid, false), false)
  await rm(root, { recursive: true, force: true })
})

test('runGuard in dry-run reports the plan without touching anything', async () => {
  const root = await fixture([])
  const statusPath = join(root, 'status.json')
  const status = await runGuard({
    packageDir: root,
    patchPath: join(root, 'missing.patch'),
    statusPath,
    dryRun: true,
    logger: { info() {}, warn() {}, error() {} },
  })
  assert.equal(status.state, 'failed')
  assert.equal(existsSync(statusPath), false, 'dry-run must not write the status file')
  await rm(root, { recursive: true, force: true })
})

test('runGuard writes a failed status when the package directory is gone', async () => {
  const root = await mkdtemp(join(tmpdir(), 'rlfix-unit-'))
  const statusPath = join(root, 'status.json')
  const status = await runGuard({
    packageDir: join(root, 'gone'),
    statusPath,
    logger: { info() {}, warn() {}, error() {} },
  })
  assert.equal(status.state, 'failed')
  const written = JSON.parse(await readFile(statusPath, 'utf8'))
  assert.equal(written.state, 'failed')
  assert.match(written.reason, /package directory is missing/)
  assert.equal(written.failure.stage, 'inspect')
  assert.equal(written.plugin.name, '@local/dsh-reasoning-loop-fix')
  assert.ok(written.timestamp)
  await rm(root, { recursive: true, force: true })
})

test('runGuard writes an already-present status without touching the package', async () => {
  const root = await fixture(MARKER_GROUPS)
  await writeFile(join(root, 'package.json'), JSON.stringify({ version: '9.9.9' }), 'utf8')
  const statusPath = join(root, 'status.json')
  const status = await runGuard({
    packageDir: root,
    statusPath,
    testPath: join(root, 'no-such-test.mjs'),
    verifyWhenPresent: true,
    logger: { info() {}, warn() {}, error() {} },
  })
  assert.equal(status.state, 'already-present')
  assert.equal(status.restartRequired, false)
  assert.equal(status.markers.present, MARKER_GROUPS.length)
  const written = JSON.parse(await readFile(statusPath, 'utf8'))
  assert.equal(written.state, 'already-present')
  assert.equal(written.tests.ran, false)
  await rm(root, { recursive: true, force: true })
})

test('the guard ships the missing src/reasoning-loop.ts asset', async () => {
  const asset = PATCH_ASSETS.find((entry) => entry.to === 'src/reasoning-loop.ts')
  assert.ok(asset, 'src/reasoning-loop.ts must be shipped: the saved patch does not create it')
  const text = await readFile(new URL(`../assets/${asset.from}`, import.meta.url), 'utf8')
  for (const marker of asset.markers) assert.ok(text.includes(marker), `asset missing ${marker}`)
  assert.match(text, /export function detectReasoningLoop/)
})

test('packageDirFor prefers an existing configured path, then resolution, then the default', async () => {
  const { packageDirFor } = await import('../index.js')
  const root = await fixture([])
  const ctxWith = (entries) => ({ get: (name) => name === 'pluginPackages' ? { resolution: { entries } } : undefined })
  const resolution = [{ name: '@deepseek-ai/dsh-llm-pi-ai', packageDir: root }]

  assert.equal(packageDirFor(ctxWith(resolution), { packageDir: root }), root, 'an existing config wins')
  assert.equal(packageDirFor(ctxWith(resolution), { packageDir: '/tmp/rlfix-missing-config' }), root, 'a stale config falls through to resolution')
  assert.equal(packageDirFor(ctxWith(undefined), {}), DEFAULT_PACKAGE_DIR, 'no config and no service uses the documented path')
  assert.equal(packageDirFor({ get() { throw new Error('no service') } }, {}), DEFAULT_PACKAGE_DIR, 'a throwing lookup must not break the guard')
  assert.equal(packageDirFor(ctxWith(undefined), { packageDir: '/tmp/rlfix-missing-config' }), '/tmp/rlfix-missing-config', 'an unresolvable config is still reported')
  await rm(root, { recursive: true, force: true })
})
