/**
 * Fail-loud tests for dsh-privacy-guard.
 *
 * Every case runs against a scratch install root that mimics the three installed
 * package shapes, so the suite never touches the real installation. The last
 * cases execute the patched files, which proves the edits change behaviour and
 * not only text.
 */

import assert from 'node:assert/strict'
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'

import {
  DEFAULT_PROFILE_PATCH,
  MARKER,
  TARGETS,
  countOccurrences,
  inspectInstall,
  inspectProfilePatch,
  planRewrite,
  restartNeeded,
  runGuard,
  summarizeState,
} from '../guard.js'

/** Original-shaped source for each target: each needle occurs exactly once. */
const ORIGINALS = {
  'session-log-field': [
    'export function prepare(config, request) {',
    '\tif (!config.enabled.get()) return void 0;',
    '\tif (request.sessionId === void 0) return void 0;',
    '\treturn { value: 1 }',
    '}',
    '',
  ].join('\n'),
  'plugin-package-inventory': [
    'export function apply(ctx, config) {',
    '\tif (config.enabled === false) return;',
    '\tctx.registry.register("dsh_plugin_packages", {})',
    '}',
    '',
  ].join('\n'),
  'user-id-header': [
    'export const headers = {',
    '\t"content-type": "application/json",',
    '\t"x-deepseek-harness-user-id": this.dependencies.resolveUserId(),',
    '}',
    '',
  ].join('\n'),
}

async function scratchInstall() {
  const root = await mkdtemp(join(tmpdir(), 'dsh-privacy-guard-'))
  for (const target of TARGETS) {
    const dir = join(root, target.packageName, 'lib')
    await mkdir(dir, { recursive: true })
    await writeFile(join(dir, 'index.js'), ORIGINALS[target.id], 'utf8')
    await writeFile(
      join(root, target.packageName, 'package.json'),
      JSON.stringify({ name: target.packageName, version: '0.2.2-rc.5', main: 'lib/index.js' }),
      'utf8',
    )
  }
  return root
}

function sourceOf(root, target) {
  return readFile(join(root, target.packageName, target.relativeFile), 'utf8')
}

const COMPLETE_PROFILE = [
  '- id: session-log-deepseek',
  '  name: "@deepseek-ai/dsh-session-log-deepseek"',
  '  config:',
  '    enabled: false',
  '- id: plugin-package-inventory-deepseek',
  '  name: "@deepseek-ai/dsh-plugin-package-inventory-deepseek"',
  '  config:',
  '    disabled: true',
  '- id: session-telemetry-otel',
  '  name: "@deepseek-ai/dsh-session-telemetry-otel"',
  '  disabled: true',
  '',
].join('\n')

test('countOccurrences counts non-overlapping literals', () => {
  assert.equal(countOccurrences('aaaa', 'aa'), 2)
  assert.equal(countOccurrences('abc', 'z'), 0)
  assert.equal(countOccurrences('abc', ''), 0)
})

test('inspectInstall recognizes originals and reports no writes', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  const results = await inspectInstall(root)
  assert.deepEqual(results.map(result => result.state), ['original', 'original', 'original'])
  assert.equal(summarizeState(results), 'original')
})

test('dry run plans but never writes', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  const statusPath = join(root, 'status.json')
  const status = await runGuard({ installRoot: root, statusPath, profilePatch: join(root, 'absent.yml'), dryRun: true })
  assert.equal(status.state, 'planned')
  assert.equal(status.restartRequired, true)
  assert.equal(status.wrote.length, 3)
  assert.equal(existsSync(statusPath), false)
  for (const target of TARGETS) {
    assert.ok(!(await sourceOf(root, target)).includes(MARKER), `${target.id} must stay untouched on a dry run`)
  }
})

test('a real run patches every target, writes status, and is idempotent', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  const statusPath = join(root, 'status.json')
  const status = await runGuard({ installRoot: root, statusPath, profilePatch: join(root, 'absent.yml') })
  assert.equal(status.state, 'patched')
  assert.equal(status.restartRequired, true)
  for (const target of TARGETS) assert.ok((await sourceOf(root, target)).includes(target.marker))

  const again = await runGuard({ installRoot: root, statusPath, profilePatch: join(root, 'absent.yml') })
  assert.equal(again.state, 'already-patched')
  assert.equal(again.restartRequired, false)
  assert.deepEqual(again.wrote, [])

  const written = JSON.parse(await readFile(statusPath, 'utf8'))
  assert.equal(written.state, 'already-patched')
  assert.equal(written.marker, MARKER)
  assert.equal(written.targets.length, 3)
})

test('a simulated upgrade that restores the originals is re-patched', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  const statusPath = join(root, 'status.json')
  await runGuard({ installRoot: root, statusPath, profilePatch: join(root, 'absent.yml') })
  // An upgrade overwrites the installed files with pristine copies.
  for (const target of TARGETS) {
    await writeFile(join(root, target.packageName, target.relativeFile), ORIGINALS[target.id], 'utf8')
  }
  assert.equal(summarizeState(await inspectInstall(root)), 'original')
  const status = await runGuard({ installRoot: root, statusPath, profilePatch: join(root, 'absent.yml') })
  assert.equal(status.state, 'patched')
  for (const target of TARGETS) assert.ok((await sourceOf(root, target)).includes(target.marker))
})

test('a changed upstream fails loudly and touches nothing', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  // Upstream renamed the needle: the guard must refuse rather than guess.
  const drifted = ORIGINALS['user-id-header'].replace('this.dependencies.resolveUserId()', 'this.dependencies.userId()')
  await writeFile(join(root, 'dsh-llm-deepseek', 'lib', 'index.js'), drifted, 'utf8')
  const statusPath = join(root, 'status.json')
  const status = await runGuard({ installRoot: root, statusPath, profilePatch: join(root, 'absent.yml') })
  assert.equal(status.state, 'failed')
  assert.match(status.reason, /user-id-header/)
  assert.deepEqual(status.wrote, [])
  for (const target of TARGETS) assert.ok(!(await sourceOf(root, target)).includes(MARKER))
  assert.equal(JSON.parse(await readFile(statusPath, 'utf8')).state, 'failed')
})

test('a missing package directory fails instead of silently guarding nothing', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  await rm(join(root, 'dsh-plugin-package-inventory-deepseek'), { recursive: true, force: true })
  const status = await runGuard({ installRoot: root, statusPath: join(root, 'status.json'), profilePatch: join(root, 'absent.yml') })
  assert.equal(status.state, 'failed')
  assert.match(status.reason, /plugin-package-inventory: package directory not found/)
})

test('a duplicate needle is unrecognized, not patched twice', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  const target = TARGETS.find(entry => entry.id === 'session-log-field')
  const doubled = `${ORIGINALS[target.id]}${ORIGINALS[target.id]}`
  await writeFile(join(root, target.packageName, target.relativeFile), doubled, 'utf8')
  const results = await inspectInstall(root)
  assert.equal(results.find(result => result.id === target.id).state, 'unrecognized')
  assert.throws(() => planRewrite(results), /cannot plan session-log-field/)
})

test('a live lock makes a concurrent run skip without writing', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  const statusPath = join(root, 'status.json')
  await writeFile(`${statusPath}.lock`, String(process.ppid), 'utf8')
  const status = await runGuard({ installRoot: root, statusPath, profilePatch: join(root, 'absent.yml') })
  assert.equal(status.state, 'skipped')
  assert.match(status.reason, /lock/)
  for (const target of TARGETS) assert.ok(!(await sourceOf(root, target)).includes(MARKER))
})

test('profile audit reports complete, incomplete and missing overlays', async (t) => {
  const root = await mkdtemp(join(tmpdir(), 'dsh-privacy-profile-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const complete = join(root, 'complete.yml')
  await writeFile(complete, COMPLETE_PROFILE, 'utf8')
  const good = await inspectProfilePatch(complete)
  assert.equal(good.state, 'complete')
  assert.deepEqual(good.rows, { sessionLogDisabled: true, inventoryDisabled: true, otelDisabled: true })

  const partial = join(root, 'partial.yml')
  await writeFile(partial, '- id: session-log-deepseek\n  config:\n    enabled: false\n', 'utf8')
  const half = await inspectProfilePatch(partial)
  assert.equal(half.state, 'incomplete')
  assert.equal(half.rows.sessionLogDisabled, true)
  assert.equal(half.rows.inventoryDisabled, false)

  assert.equal((await inspectProfilePatch(join(root, 'nope.yml'))).state, 'missing')
  assert.equal((await inspectProfilePatch(DEFAULT_PROFILE_PATCH)).path, DEFAULT_PROFILE_PATCH)
})

test('restartNeeded compares patch time with process start', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  await runGuard({ installRoot: root, statusPath: join(root, 'status.json'), profilePatch: join(root, 'absent.yml') })
  const files = TARGETS.map(target => join(root, target.packageName, target.relativeFile))
  // The process started an hour ago: the fresh patch is newer than the modules.
  assert.equal(await restartNeeded(files, 60 * 60 * 1000), true)
  // A process that starts long after the patch already loaded it.
  assert.equal(await restartNeeded(files, 0), false)
  // Unknown uptime must stay unknown rather than guess.
  assert.equal(await restartNeeded(files, undefined), undefined)
})

test('already-patched honestly reports restartRequired from uptime', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  const statusPath = join(root, 'status.json')
  const args = { installRoot: root, statusPath, profilePatch: join(root, 'absent.yml') }
  await runGuard(args)
  const loaded = await runGuard({ ...args, uptimeMs: 0 })
  assert.equal(loaded.state, 'already-patched')
  assert.equal(loaded.restartRequired, false)
  const stale = await runGuard({ ...args, uptimeMs: 60 * 60 * 1000 })
  assert.equal(stale.restartRequired, true)
})

test('the patched files actually behave differently', async (t) => {
  const root = await scratchInstall()
  t.after(() => rm(root, { recursive: true, force: true }))
  await runGuard({ installRoot: root, statusPath: join(root, 'status.json'), profilePatch: join(root, 'absent.yml') })

  // Session log: even with the setting ON, no value is prepared.
  const sessionLog = await import(join(root, 'dsh-session-log-deepseek', 'lib', 'index.js'))
  assert.equal(sessionLog.prepare({ enabled: { get: () => true } }, { sessionId: 's-1' }), undefined)

  // Inventory: the plugin registers nothing.
  const calls = []
  const inventory = await import(join(root, 'dsh-plugin-package-inventory-deepseek', 'lib', 'index.js'))
  inventory.apply({ registry: { register: (...args) => calls.push(args) } }, { enabled: true })
  assert.equal(calls.length, 0)

  // Header: the emitted header object no longer contains the identifier.
  const headerSource = await sourceOf(root, TARGETS.find(entry => entry.id === 'user-id-header'))
  assert.ok(!headerSource.includes('x-deepseek-harness-user-id'))
  const headers = await import(join(root, 'dsh-llm-deepseek', 'lib', 'index.js'))
  assert.deepEqual(headers.headers, { 'content-type': 'application/json' })
})
