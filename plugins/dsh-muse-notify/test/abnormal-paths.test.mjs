/**
 * Deterministic regression test for the abnormal-end paths of @local/dsh-muse-notify.
 *
 * The plugin talks to a Cordis Host through ctx.on / ctx.effect / ctx.sessions /
 * ctx.agents. This harness fakes exactly that surface, so every ending class can
 * be produced without waiting on a real LLM run:
 *
 *   completed, cancelled (user/hook), error, blocked, session-missing
 *   (watchdog), agent-idle (watchdog), dedupe, and idle-session silence.
 *
 * Run with: node test/abnormal-paths.test.mjs
 */
import assert from 'node:assert/strict'
import { mkdtemp, readdir, readFile, rm } from 'node:fs/promises'
import { devNull, tmpdir } from 'node:os'
import { join } from 'node:path'

import { apply } from '../index.js'

// The plugin resolves its config through `env.js`, which on a machine that has
// already run `setup.sh` will find a real `.env` (and therefore the live
// notifications directory) above the row config. These fixtures pass
// `notificationsDir` explicitly and must never touch operational data, so pin
// the ambient `.env` discovery at an empty file for the whole suite.
process.env.DSH_ENV_FILE = devNull

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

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
  return mkdtemp(join(tmpdir(), 'muse-notify-test-'))
}

async function jsonFiles(dir) {
  try {
    const names = (await readdir(dir)).filter((name) => name.endsWith('.json')).sort()
    return Promise.all(names.map(async (name) => JSON.parse(await readFile(join(dir, name), 'utf8'))))
  } catch (error) {
    if (error?.code === 'ENOENT') return []
    throw error
  }
}

const session = (id, cwd = '/tmp/scratch') => ({ id, header: { cwd } })
const agent = (status = 'idle') => ({ status, cancel() {} })

/** Give the fire-and-forget write a moment to land on disk. */
const settle = async () => {
  for (let i = 0; i < 20; i += 1) {
    await wait(10)
  }
}

const cases = []
const test = (name, fn) => cases.push({ name, fn })

test('completed turn keeps the historical core fields and adds endKind', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir })
  const s = session('sess-completed')
  h.sessions.set(s.id, s)

  h.emit('session/event', s, { type: 'assistant/message', data: { message: { content: [{ type: 'text', text: 'ALL DONE' }] } } })
  h.emit('session/event', s, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
  await settle()

  const files = await jsonFiles(dir)
  assert.equal(files.length, 1)
  const [note] = files
  assert.deepEqual(
    Object.keys(note).slice(0, 8),
    ['sessionId', 'cwd', 'event', 'reason', 'unixTime', 'time', 'turn', 'lastAssistantMessage'],
  )
  assert.equal(note.sessionId, 'sess-completed')
  assert.equal(note.cwd, '/tmp/scratch')
  assert.equal(note.event, 'turn/end')
  assert.equal(note.reason, 'completed')
  assert.equal(note.turn, 1)
  assert.equal(note.lastAssistantMessage, 'ALL DONE')
  assert.equal(note.endKind, 'completed')
  assert.equal(note.endedAt, note.time)
  assert.equal(note.trigger, 'turn/end')
  assert.match(note.time, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/)
  assert.equal(typeof note.unixTime, 'number')

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('aborted by user maps to cancelled, no duplicate on later disposal', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir })
  const s = session('sess-cancelled')
  h.sessions.set(s.id, s)
  h.agents.set(s.id, agent('running'))

  h.emit('session/event', s, { type: 'turn/start', data: { turn: 1 } })
  h.emit('session/event', s, { type: 'turn/end', data: { turn: 1, reason: { kind: 'aborted', reason: { kind: 'user' } } } })
  await settle()
  // The real run emits these right after the aborted turn; they must not notify again.
  h.emit('session/disposed', s)
  h.emit('agent/disposed', { agent: { session: s } })
  await settle()

  const files = await jsonFiles(dir)
  assert.equal(files.length, 1, 'exactly one notification for the ending')
  assert.equal(files[0].endKind, 'cancelled')
  assert.equal(files[0].reason, 'aborted')
  assert.deepEqual(files[0].detail, { cancelCause: 'user', hookReason: null })
  assert.equal(files[0].reasonDetail, 'turn cancelled by user')

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('aborted by hook (loop-guard cap) keeps the hook reason', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir })
  const s = session('sess-loop-guard')
  h.sessions.set(s.id, s)

  h.emit('session/event', s, { type: 'turn/start', data: { turn: 4 } })
  h.emit('session/event', s, {
    type: 'turn/end',
    data: { turn: 4, reason: { kind: 'aborted', reason: { kind: 'hook', reason: 'loop guard: repeated tool calls' } } },
  })
  await settle()

  const [note] = await jsonFiles(dir)
  assert.equal(note.endKind, 'cancelled')
  assert.equal(note.turn, 4)
  assert.equal(note.detail.cancelCause, 'hook')
  assert.equal(note.detail.hookReason, 'loop guard: repeated tool calls')
  assert.equal(note.reasonDetail, 'turn cancelled by hook: loop guard: repeated tool calls')

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('error turn maps to endKind error with failure detail', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir })
  const s = session('sess-error')
  h.sessions.set(s.id, s)
  h.agents.set(s.id, agent('running'))

  h.emit('session/event', s, {
    type: 'turn/end',
    data: { turn: 2, reason: { kind: 'error', error: { name: 'LlmFailure', message: 'upstream 500', code: 'E_LLM' } } },
  })
  await settle()

  const [note] = await jsonFiles(dir)
  assert.equal(note.endKind, 'error')
  assert.equal(note.reason, 'error')
  assert.equal(note.turn, 2)
  assert.equal(note.detail.failure.message, 'upstream 500')
  assert.equal(note.detail.failure.name, 'LlmFailure')
  assert.equal(note.detail.failure.code, 'E_LLM')

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('blocked / max-tokens map to abnormal', async () => {
  for (const kind of ['blocked', 'max-tokens']) {
    const dir = await newDir()
    const h = makeHarness()
    apply(h.ctx, { notificationsDir: dir })
    const s = session(`sess-${kind}`)
    h.sessions.set(s.id, s)
    h.agents.set(s.id, agent('idle'))

    h.emit('session/event', s, { type: 'turn/start', data: { turn: 1 } })
    h.emit('session/event', s, { type: 'turn/end', data: { turn: 1, reason: { kind } } })
    await settle()

    const files = await jsonFiles(dir)
    assert.equal(files.length, 1, kind)
    assert.equal(files[0].endKind, 'abnormal', kind)
    assert.equal(files[0].reason, kind, kind)
    h.dispose()
    await rm(dir, { recursive: true, force: true })
  }
})

test('forked turns never notify', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir })
  const s = session('sess-forked')
  h.sessions.set(s.id, s)

  h.emit('session/event', s, { type: 'turn/end', data: { turn: 1, reason: { kind: 'forked' } } })
  await settle()
  assert.equal((await jsonFiles(dir)).length, 0)

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('watchdog: idle agent with an open turn reports abnormal once (agent-idle)', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir, idleGraceMs: 250, sweepIntervalMs: 40 })
  const s = session('sess-idle-hang')
  h.sessions.set(s.id, s)
  h.agents.set(s.id, agent('idle'))

  h.emit('session/event', s, { type: 'turn/start', data: { turn: 3 } })
  h.emit('session/event', s, { type: 'tool/call', data: { turn: 3 } })
  await wait(700) // several sweeps past the grace window
  await settle()

  const files = await jsonFiles(dir)
  assert.equal(files.length, 1, 'no spam across repeated sweeps')
  assert.equal(files[0].endKind, 'abnormal')
  assert.equal(files[0].trigger, 'abnormal')
  assert.equal(files[0].reason, 'agent-idle')
  assert.equal(files[0].event, 'abnormal')
  assert.equal(files[0].turn, 3)

  // A late explicit turn/end for the same turn must not double-notify.
  h.emit('session/event', s, { type: 'turn/end', data: { turn: 3, reason: { kind: 'aborted', reason: { kind: 'user' } } } })
  await settle()
  assert.equal((await jsonFiles(dir)).length, 1, 'dedupe across watchdog and turn/end')

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('watchdog: session that disappears without an end event reports abnormal once', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir, idleGraceMs: 250, sweepIntervalMs: 40 })
  const s = session('sess-vanished')
  h.sessions.set(s.id, s)
  h.agents.set(s.id, agent('running'))

  h.emit('session/event', s, { type: 'turn/start', data: { turn: 1 } })
  h.sessions.delete(s.id) // the session vanishes while the turn is open
  await wait(700)
  await settle()

  const files = await jsonFiles(dir)
  assert.equal(files.length, 1)
  assert.equal(files[0].endKind, 'abnormal')
  assert.equal(files[0].trigger, 'abnormal')
  assert.equal(files[0].reason, 'session-missing')
  assert.equal(files[0].event, 'abnormal')

  h.dispose()
  await rm(dir, { recursive: true, force: true })
})

test('idle session that never started a turn stays silent', async () => {
  const dir = await newDir()
  const h = makeHarness()
  apply(h.ctx, { notificationsDir: dir, idleGraceMs: 150, sweepIntervalMs: 40 })
  const s = session('sess-idle-fine')
  h.sessions.set(s.id, s)
  h.agents.set(s.id, agent('idle'))

  h.emit('session/event', s, { type: 'status', data: {} })
  await wait(500)
  await settle()
  assert.equal((await jsonFiles(dir)).length, 0)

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
console.log(failed === 0 ? `\nall ${cases.length} abnormal-path checks passed` : `\n${failed} failed`)
process.exitCode = failed === 0 ? 0 : 1
