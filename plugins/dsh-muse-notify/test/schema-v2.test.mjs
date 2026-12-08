/**
 * Deterministic tests for the schema-v2 additions of @local/dsh-muse-notify:
 *
 *   - report path / closing line extraction from a final assistant message
 *   - atomic publication (no temp files left, no partial reads, no clobbering)
 *   - the launch registry supplying runId, and the session title
 *   - every earlier payload key keeping its exact position and value
 *
 * Run with: node test/schema-v2.test.mjs
 */
import assert from 'node:assert/strict'
import { mkdir, mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { devNull, homedir, tmpdir } from 'node:os'
import { join } from 'node:path'

import { apply, extractClosingLine, extractReportPath, publishExclusive } from '../index.js'

// Same isolation as abnormal-paths.test.mjs: on a machine that has run
// `setup.sh` the plugin would otherwise resolve a real `.env` (and write into
// the live notifications directory) instead of the temp dir each case passes.
process.env.DSH_ENV_FILE = devNull

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const settle = async () => {
  for (let i = 0; i < 20; i += 1) await wait(10)
}

function makeHarness() {
  const listeners = new Map()
  const disposers = []
  const sessions = new Map()
  const agents = new Map()
  const ctx = {
    logger: { warn() {}, info() {}, debug() {} },
    sessions: { get: (id) => sessions.get(id) },
    agents: { get: (id) => agents.get(id) },
    on(name, fn) {
      if (!listeners.has(name)) listeners.set(name, new Set())
      listeners.get(name).add(fn)
      return () => listeners.get(name)?.delete(fn)
    },
    effect(fn) {
      const dispose = fn()
      if (typeof dispose === 'function') disposers.push(dispose)
    },
  }
  return {
    ctx,
    sessions,
    agents,
    emit(name, ...args) {
      for (const fn of listeners.get(name) ?? []) fn(...args)
    },
    dispose() {
      for (const fn of disposers.splice(0)) fn()
      listeners.clear()
    },
  }
}

async function newDir() {
  return mkdtemp(join(tmpdir(), 'muse-notify-v2-'))
}

async function jsonFiles(dir) {
  const names = (await readdir(dir)).filter((name) => name.endsWith('.json')).sort()
  return Promise.all(names.map(async (name) => JSON.parse(await readFile(join(dir, name), 'utf8'))))
}

const session = (id, cwd = '/tmp/scratch') => ({ id, header: { cwd } })

const cases = []
const test = (name, fn) => cases.push({ name, fn })

/**
 * Report paths for the extraction cases. Derived from the current home under a
 * scratch run directory, so the fixtures carry no machine-specific path while
 * still exercising the same absolute-path shape as a real run.
 */
const TEST_RUNS = join(homedir(), 'DSH', 'muse-bridge', 'runs')

// --- extraction ------------------------------------------------------------

test('extracts the angle-bracketed report link a real final message carries', () => {
  // Same shape as the gw-022947 (approver) final assistant message, with the
  // run directory derived from the temporary home instead of a fixed path.
  const report = join(TEST_RUNS, 'approver-browserless-report.md')
  const text = `Done. Report at [approver-browserless-report.md](<${report}>), ending with the required closing line.\n\n**Phase 1**`
  assert.equal(extractReportPath(text), report)
  assert.equal(extractClosingLine(text), null)
})

test('extracts path and closing line from the SysMonitorBot final message', () => {
  // Same shape as the gw-034947 final assistant message.
  const report = join(TEST_RUNS, 'sysmonitorbot-fix-report.md')
  const text = `Report: [sysmonitorbot-fix-report.md](${report}) — ends with \`SYSMONITORBOT_FIX_CLOSED_OK\`, and notes the push is pending your approval.`
  assert.equal(extractReportPath(text), report)
  assert.equal(extractClosingLine(text), 'SYSMONITORBOT_FIX_CLOSED_OK')
})

test('last closing token wins and non-closing caps tokens are ignored', () => {
  assert.equal(extractClosingLine('Wrote NOTIFY_X_OK then finally NOTIFY_RELIABILITY_CLOSED_OK'), 'NOTIFY_RELIABILITY_CLOSED_OK')
  // Chained identifiers that do not end in a closing suffix are not closing lines.
  assert.equal(extractClosingLine('see request/context and assistant/message'), null)
  assert.equal(extractClosingLine('GOAL: Fix the vulnerability reported'), null)
  assert.equal(extractClosingLine('only ONE_WORD'), null)
  assert.equal(extractClosingLine(''), null)
  assert.equal(extractClosingLine(undefined), null)
})

test('report path prefers markdown links, expands ~, rejects relative names', () => {
  assert.equal(extractReportPath('Report: [r.md](~/runs/r.md)'), join(process.env.HOME ?? '', 'runs/r.md'))
  assert.equal(extractReportPath('final report at `/tmp/a/report.md` ok'), '/tmp/a/report.md')
  assert.equal(extractReportPath('written to /tmp/b/report.txt.'), '/tmp/b/report.txt')
  assert.equal(extractReportPath('see report.md for details'), null, 'relative names are ambiguous')
  assert.equal(extractReportPath('nothing here'), null)
  assert.equal(extractReportPath(undefined), null)
})

// --- atomic publication ----------------------------------------------------

test('publishExclusive claims the name once and leaves no temp file behind', async () => {
  const dir = await newDir()
  const path = join(dir, 'note.json')

  assert.equal(await publishExclusive(path, '{"a":1}\n'), true)
  assert.equal(await publishExclusive(path, '{"a":2}\n'), false, 'second claim must not overwrite')
  assert.equal(await readFile(path, 'utf8'), '{"a":1}\n')

  const names = await readdir(dir)
  assert.deepEqual(names, ['note.json'], 'only the final file remains')
  await rm(dir, { recursive: true, force: true })
})

test('concurrent publishers never expose a partial document', async () => {
  const dir = await newDir()
  const path = join(dir, 'racy.json')
  const body = `${JSON.stringify({ payload: 'x'.repeat(200_000) })}\n`

  // Start both publishers, then read the file repeatedly while they race.
  const publishers = Promise.all([publishExclusive(path, body), publishExclusive(path, body)])
  for (let i = 0; i < 50; i += 1) {
    try {
      const seen = await readFile(path, 'utf8')
      assert.equal(seen, body, 'a reader must only ever observe the complete document')
    } catch (error) {
      assert.equal(error?.code, 'ENOENT', 'before publication the file is simply absent')
    }
    await wait(1)
  }
  const results = await publishers
  assert.deepEqual(results.sort(), [false, true], 'exactly one publisher wins the name')
  assert.equal(await readFile(path, 'utf8'), body)
  assert.deepEqual(await readdir(dir), ['racy.json'])
  await rm(dir, { recursive: true, force: true })
})

// --- schema v2 payload -----------------------------------------------------

test('turn/end adds v2 fields after every earlier key, keeping values', async () => {
  const dir = await newDir()
  const registryDir = await newDir()
  const registryPath = join(registryDir, 'session-registry.json')
  await writeFile(
    registryPath,
    JSON.stringify({ version: 1, sessions: { 'sess-v2': { runId: 'gw-034947', cwd: '/tmp/scratch', launchedAt: 1 } } }),
  )

  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir, registryPath })
  const s = session('sess-v2')
  h.sessions.set(s.id, s)

  h.emit('session/event', s, { type: 'session/title', data: { title: 'GOAL: Fix the vulnerability reported' } })
  h.emit('session/event', s, {
    type: 'assistant/message',
    data: { message: { content: [{ type: 'text', text: 'Done. Report: [r.md](/tmp/runs/r.md) — ends with `DEMO_FIX_CLOSED_OK`.' }] } },
  })
  h.emit('session/event', s, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
  await settle()

  const [note] = await jsonFiles(dir)
  assert.deepEqual(
    Object.keys(note),
    [
      'sessionId', 'cwd', 'event', 'reason', 'unixTime', 'time', 'turn', 'lastAssistantMessage',
      'endKind', 'endedAt', 'reasonDetail', 'detail', 'trigger',
      'turnEndedAt', 'title', 'runId', 'reportPath', 'closingLine', 'schemaVersion',
    ],
  )
  assert.equal(note.sessionId, 'sess-v2')
  assert.equal(note.runId, 'gw-034947')
  assert.equal(note.title, 'GOAL: Fix the vulnerability reported')
  assert.equal(note.reportPath, '/tmp/runs/r.md')
  assert.equal(note.closingLine, 'DEMO_FIX_CLOSED_OK')
  assert.equal(note.schemaVersion, 2)
  assert.equal(note.turnEndedAt, Date.parse(note.endedAt))
  assert.equal(typeof note.turnEndedAt, 'number')
  // The display field keeps its historical 500-character cap.
  assert.ok(note.lastAssistantMessage.length <= 500)

  h.dispose()
  await rm(dir, { recursive: true, force: true })
  await rm(registryDir, { recursive: true, force: true })
})

test('a bridge-launched session gets runId; an unregistered one gets null', async () => {
  const dir = await newDir()
  const registryDir = await newDir()
  const registryPath = join(registryDir, 'session-registry.json')
  await writeFile(registryPath, JSON.stringify({ version: 1, sessions: { 'sess-known': { runId: 'gw-130818' } } }))

  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir, registryPath })

  const known = session('sess-known')
  h.sessions.set(known.id, known)
  h.emit('session/event', known, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
  await settle()

  const unknown = session('sess-unknown')
  h.sessions.set(unknown.id, unknown)
  h.emit('session/event', unknown, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
  await settle()

  const notes = await jsonFiles(dir)
  assert.equal(notes.length, 2)
  const byId = Object.fromEntries(notes.map((note) => [note.sessionId, note]))
  assert.equal(byId['sess-known'].runId, 'gw-130818')
  assert.equal(byId['sess-unknown'].runId, null)

  h.dispose()
  await rm(dir, { recursive: true, force: true })
  await rm(registryDir, { recursive: true, force: true })
})

test('registry is re-read when it changes on disk', async () => {
  const dir = await newDir()
  const registryDir = await newDir()
  const registryPath = join(registryDir, 'session-registry.json')
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir, registryPath })

  const s = session('sess-late')
  h.sessions.set(s.id, s)
  h.emit('session/event', s, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
  await settle()
  let [note] = await jsonFiles(dir)
  assert.equal(note.runId, null, 'no registry yet')

  await writeFile(registryPath, JSON.stringify({ version: 1, sessions: { 'sess-late': { runId: 'gw-000001' } } }))
  h.emit('session/event', s, { type: 'turn/end', data: { turn: 2, reason: { kind: 'completed' } } })
  await settle()
  const notes = await jsonFiles(dir)
  assert.equal(notes.length, 2)
  note = notes.find((item) => item.turn === 2)
  assert.equal(note.runId, 'gw-000001')

  h.dispose()
  await rm(dir, { recursive: true, force: true })
  await rm(registryDir, { recursive: true, force: true })
})

test('an unwritable registry path never blocks the notification', async () => {
  const dir = await newDir()
  const h = makeHarness()
  // A directory where a file is expected: reading it must fail soft.
  const bogus = join(dir, 'registry-dir')
  await mkdir(bogus)
  apply(h.ctx, { notificationsDir: join(dir, 'notes'), registryPath: bogus })

  const s = session('sess-soft')
  h.sessions.set(s.id, s)
  h.emit('session/event', s, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
  await settle()

  const notes = await jsonFiles(join(dir, 'notes'))
  assert.equal(notes.length, 1)
  assert.equal(notes[0].runId, null)

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('same-second endings get distinct files, none clobbered, no temp files left', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir })

  const a = session('sess-same')
  h.sessions.set(a.id, a)
  h.emit('session/event', a, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
  h.emit('session/event', a, { type: 'turn/end', data: { turn: 2, reason: { kind: 'completed' } } })
  await settle()

  const names = await readdir(dir)
  assert.equal(names.length, 2, 'one file per ending')
  assert.deepEqual(names.filter((name) => name.includes('.tmp-')), [], 'no temp file survives')
  const notes = await jsonFiles(dir)
  assert.deepEqual(notes.map((note) => note.turn).sort(), [1, 2])
  for (const note of notes) assert.equal(note.endKind, 'completed')

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('abnormal endings carry the v2 fields too', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir, idleGraceMs: 200, sweepIntervalMs: 40 })
  const s = session('sess-abnormal-v2')
  h.sessions.set(s.id, s)
  h.agents.set(s.id, { status: 'idle', cancel() {} })

  h.emit('session/event', s, { type: 'assistant/message', data: { message: { content: [{ type: 'text', text: 'Report: [x.md](/tmp/x.md) — DEMO_BLOCKED' }] } } })
  h.emit('session/event', s, { type: 'turn/start', data: { turn: 5 } })
  await wait(600)
  await settle()

  const [note] = await jsonFiles(dir)
  assert.equal(note.reason, 'agent-idle')
  assert.equal(note.reportPath, '/tmp/x.md')
  assert.equal(note.closingLine, 'DEMO_BLOCKED')
  assert.equal(note.schemaVersion, 2)
  assert.equal(typeof note.turnEndedAt, 'number')
  assert.equal(note.runId, null)

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

let failed = 0
for (const { name, fn } of cases) {
  try {
    await fn()
    console.log(`ok   ${name}`)
  } catch (error) {
    failed += 1
    console.log(`FAIL ${name}\n     ${error?.stack ?? error}`)
  }
}
console.log(failed === 0 ? `\nall ${cases.length} schema-v2 checks passed` : `\n${failed} failed`)
process.exitCode = failed === 0 ? 0 : 1
