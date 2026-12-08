/**
 * Configuration tests for dsh-muse-notify.
 *
 * Three properties the portability contract requires:
 *
 *   1. with no `.env` file and no environment variables the resolved values are
 *      exactly the historical hardcoded ones (so nothing changes on the
 *      reference machine);
 *   2. a `.env` pointing at alternate directories is honored — including a real
 *      notification written into the alternate directory by the plugin;
 *   3. a real environment variable overrides the `.env` value.
 *
 * Every case injects an explicit `files`/`env`/`pluginDir`, so the suite never
 * reads the developer's own `.env` or writes into the live notification dir.
 */

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { homedir, tmpdir } from 'node:os'
import { join } from 'node:path'
import { apply } from '../index.js'
import { parseEnvText, resolveSettings, splitList } from '../env.js'

const HOME = homedir()
const BRIDGE_HOME = join(HOME, 'DSH', 'muse-bridge')

async function envFixture(text) {
  const dir = await mkdtemp(join(tmpdir(), 'notify-env-'))
  const file = join(dir, '.env')
  await writeFile(file, text, 'utf8')
  return file
}

/** Minimal Host harness: one session, no agents, capture the handlers. */
function fakeHost(sessions) {
  const handlers = new Map()
  const ctx = {
    logger: { warn() {}, info() {}, debug() {} },
    sessions: { get: (id) => sessions.get(id) },
    agents: { get: () => undefined },
    on(name, fn) {
      if (!handlers.has(name)) handlers.set(name, new Set())
      handlers.get(name).add(fn)
      return () => handlers.get(name)?.delete(fn)
    },
    effect(fn) {
      const dispose = fn()
      return typeof dispose === 'function' ? dispose : undefined
    },
  }
  return {
    ctx,
    emit(name, ...args) {
      for (const fn of handlers.get(name) ?? []) fn(...args)
    },
  }
}

const sampleSession = (id, cwd = '/tmp/scratch') => ({ id, header: { cwd } })

test('no .env and no env vars reproduces the historical defaults', () => {
  const settings = resolveSettings({ env: {}, files: [] })
  assert.equal(settings.notificationsDir, join(BRIDGE_HOME, 'notifications'))
  assert.equal(settings.registryFile, join(BRIDGE_HOME, 'session-registry.json'))
  assert.equal(settings.bridgeHome, BRIDGE_HOME)
  assert.equal(settings.runsDir, join(BRIDGE_HOME, 'runs'))
  assert.equal(settings.host, '127.0.0.1')
  assert.equal(settings.port, '3080')
})

test('a .env with an alternate notifications dir is honored', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'notify-alt-'))
  const file = await envFixture([
    '# alternate layout',
    `DSH_BRIDGE_HOME="${dir}"`,
    '',
  ].join('\n'))
  const settings = resolveSettings({ env: {}, files: [file] })
  assert.equal(settings.bridgeHome, dir)
  assert.equal(settings.notificationsDir, join(dir, 'notifications'))
  assert.equal(settings.registryFile, join(dir, 'session-registry.json'))
})

test('a real environment variable overrides the .env value', async () => {
  const file = await envFixture('DSH_BRIDGE_HOME=/tmp/from-dotenv')
  const settings = resolveSettings({ env: { DSH_BRIDGE_HOME: '/tmp/from-env' }, files: [file] })
  assert.equal(settings.bridgeHome, '/tmp/from-env')
  assert.equal(settings.notificationsDir, '/tmp/from-env/notifications')
})

test('explicit DSH_NOTIFICATIONS_DIR and DSH_REGISTRY_FILE win over the bridge home', async () => {
  const file = await envFixture([
    'DSH_BRIDGE_HOME=/tmp/bridge',
    'DSH_NOTIFICATIONS_DIR=/tmp/explicit-notifications',
    'DSH_REGISTRY_FILE=/tmp/explicit-registry.json',
  ].join('\n'))
  const settings = resolveSettings({ env: {}, files: [file] })
  assert.equal(settings.notificationsDir, '/tmp/explicit-notifications')
  assert.equal(settings.registryFile, '/tmp/explicit-registry.json')
})

test('the row config still works and sits below the env layers', () => {
  // Row-config only: the historical public contract.
  const rowOnly = resolveSettings({ env: {}, files: [], overrides: { notificationsDir: '/tmp/row-notifications' } })
  assert.equal(rowOnly.notificationsDir, '/tmp/row-notifications')
  // A real variable wins.
  const withEnv = resolveSettings({
    env: { DSH_NOTIFICATIONS_DIR: '/tmp/env-notifications' },
    files: [],
    overrides: { notificationsDir: '/tmp/row-notifications' },
  })
  assert.equal(withEnv.notificationsDir, '/tmp/env-notifications')
  // The legacy row key `registryPath` is still accepted.
  const registry = resolveSettings({ env: {}, files: [], overrides: { registryPath: '/tmp/row-registry.json' } })
  assert.equal(registry.registryFile, '/tmp/row-registry.json')
})

test('the plugin writes into the directory a .env selects', async () => {
  const root = await mkdtemp(join(tmpdir(), 'notify-write-'))
  const altDir = join(root, 'notifications')
  const file = await envFixture(`DSH_BRIDGE_HOME=${root}`)
  const previousEnvFile = process.env.DSH_ENV_FILE
  process.env.DSH_ENV_FILE = file
  try {
    const session = sampleSession('sess-env-test')
    const host = fakeHost(new Map([[session.id, session]]))
    // No row config: the plugin must pick up the alternate .env directory.
    apply(host.ctx, undefined)
    host.emit('session/event', session, {
      type: 'assistant/message',
      data: { message: { content: [{ type: 'text', text: 'ENV TEST DONE' }] } },
    })
    host.emit('session/event', session, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
    // Poll briefly: writeNotification is awaited inside the handler.
    let names = []
    for (let attempt = 0; attempt < 50; attempt += 1) {
      try {
        names = (await readdir(altDir)).filter((name) => name.endsWith('.json'))
      } catch {
        names = []
      }
      if (names.length > 0) break
      await new Promise((resolve) => setTimeout(resolve, 20))
    }
    assert.equal(names.length, 1, `expected one notification in ${altDir}, got ${names.length}`)
    const payload = JSON.parse(await readFile(join(altDir, names[0]), 'utf8'))
    assert.equal(payload.sessionId, 'sess-env-test')
    assert.equal(payload.reason, 'completed')
  } finally {
    if (previousEnvFile === undefined) delete process.env.DSH_ENV_FILE
    else process.env.DSH_ENV_FILE = previousEnvFile
    await rm(root, { recursive: true, force: true })
  }
})

test('the .env parser handles comments, blanks, quotes and ~ expansion', () => {
  const values = parseEnvText([
    '# a comment',
    '',
    'PLAIN=value',
    'SINGLE=\'quoted value\'',
    'DOUBLE="another value"',
    'HOME_REL=~/projects',
    'DOLLAR=$HOME/.dsh',
    'BRACED=${HOME}/.dsh',
    'BROKEN',
  ].join('\n'))
  assert.equal(values.PLAIN, 'value')
  assert.equal(values.SINGLE, 'quoted value')
  assert.equal(values.DOUBLE, 'another value')
  assert.equal(values.HOME_REL, join(HOME, 'projects'))
  assert.equal(values.DOLLAR, join(HOME, '.dsh'))
  assert.equal(values.BRACED, join(HOME, '.dsh'))
  assert.equal(values.BROKEN, undefined)
})

test('a colon-separated list splits, expands and drops empties', () => {
  assert.deepEqual(splitList(`~/a:${HOME}/b:/tmp/c`), [join(HOME, 'a'), join(HOME, 'b'), '/tmp/c'])
  assert.deepEqual(splitList('/tmp/a::/tmp/b'), ['/tmp/a', '/tmp/b'])
  assert.equal(splitList(''), undefined)
})

test('a missing .env never throws', () => {
  const settings = resolveSettings({ env: {}, files: ['/tmp/definitely-absent-.env'] })
  assert.equal(settings.notificationsDir, join(BRIDGE_HOME, 'notifications'))
})
