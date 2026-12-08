/**
 * Configuration tests for dsh-reasoning-loop-fix.
 *
 * Three properties the portability contract requires:
 *
 *   1. with no `.env` file and no environment variables the resolved values are
 *      exactly the historical hardcoded ones (so nothing changes on the
 *      reference machine);
 *   2. a `.env` pointing at alternate paths is honored;
 *   3. a real environment variable overrides the `.env` value.
 *
 * Every case injects an explicit `files`/`env`, so the suite never reads the
 * developer's own `.env` or writes into the live package.
 */

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { homedir, tmpdir } from 'node:os'
import { join } from 'node:path'

import {
  DEFAULT_PACKAGE_DIR,
  DEFAULT_PATCH_PATH,
  DEFAULT_STATUS_PATH,
  DEFAULT_TEST_PATH,
} from '../guard.js'
import { parseEnvText, providedKeys, resolveSettings, splitList } from '../env.js'

const HOME = homedir()
const BRIDGE_HOME = join(HOME, 'DSH', 'muse-bridge')

async function envFixture(text) {
  const dir = await mkdtemp(join(tmpdir(), 'reasoning-env-'))
  const file = join(dir, '.env')
  await writeFile(file, text, 'utf8')
  return file
}

test('no .env and no env vars reproduces the historical defaults', () => {
  const settings = resolveSettings({ env: {}, files: [] })
  assert.equal(settings.bridgeHome, BRIDGE_HOME)
  // The exported constants are resolved at module load from the real process
  // environment; with nothing set they are the historical literals.
  assert.equal(DEFAULT_STATUS_PATH, join(BRIDGE_HOME, 'reasoning-fix-plugin-status.json'))
  assert.equal(DEFAULT_PATCH_PATH, join(HOME, 'DSH', 'dsh-llm-pi-ai-reasoning-loop-fix.patch'))
  assert.equal(DEFAULT_TEST_PATH, join(HOME, 'DSH', 'dsh-llm-pi-ai-reasoning-loop.test.mjs'))
  assert.equal(DEFAULT_PACKAGE_DIR, join(
    HOME, '.local', 'share', 'dsh-node', 'lib', 'node_modules',
    '@deepseek-ai', 'dsh', 'node_modules', '@deepseek-ai', 'dsh-llm-pi-ai',
  ))
})

test('a .env with an alternate bridge home is honored', async () => {
  const root = await mkdtemp(join(tmpdir(), 'reasoning-alt-'))
  const file = await envFixture(`DSH_BRIDGE_HOME="${join(root, 'bridge')}"`)
  const settings = resolveSettings({ env: {}, files: [file] })
  assert.equal(settings.bridgeHome, join(root, 'bridge'))
  await rm(root, { recursive: true, force: true })
})

test('a real environment variable overrides the .env value', async () => {
  const file = await envFixture('DSH_BRIDGE_HOME=/tmp/from-dotenv')
  const settings = resolveSettings({ env: { DSH_BRIDGE_HOME: '/tmp/from-env' }, files: [file] })
  assert.equal(settings.bridgeHome, '/tmp/from-env')
})

test('providedKeys reports exactly the env-layer keys', async () => {
  const file = await envFixture('DSH_BRIDGE_HOME=/tmp/bridge-from-file')
  const provided = providedKeys({ env: { DSH_HOST: '10.1.1.1' }, files: [file] })
  assert.equal(provided.has('DSH_BRIDGE_HOME'), true)
  assert.equal(provided.has('DSH_HOST'), true)
  assert.equal(provided.has('DSH_PORT'), false)
})

test('the .env parser handles comments, blanks and quotes', () => {
  const values = parseEnvText([
    '# a comment',
    '',
    'PLAIN=value',
    'SINGLE=\'quoted value\'',
    'DOUBLE="another value"',
    'HOME_REL=~/projects',
    'BROKEN',
  ].join('\n'))
  assert.equal(values.PLAIN, 'value')
  assert.equal(values.SINGLE, 'quoted value')
  assert.equal(values.DOUBLE, 'another value')
  assert.equal(values.HOME_REL, join(HOME, 'projects'))
  assert.equal(values.BROKEN, undefined)
})

test('a colon-separated list splits, expands and drops empties', () => {
  assert.deepEqual(splitList(`~/a:${HOME}/b:/tmp/c`), [join(HOME, 'a'), join(HOME, 'b'), '/tmp/c'])
  assert.deepEqual(splitList('/tmp/a::/tmp/b'), ['/tmp/a', '/tmp/b'])
  assert.equal(splitList(''), undefined)
})

test('a missing .env never throws', () => {
  const settings = resolveSettings({ env: {}, files: ['/tmp/definitely-absent-.env'] })
  assert.equal(settings.bridgeHome, BRIDGE_HOME)
})

test('module-load constants follow a real environment variable', async () => {
  // DEFAULT_STATUS_PATH is resolved when guard.js is first imported, so the only
  // honest way to test it is a fresh process.
  const { execFile } = await import('node:child_process')
  const { promisify } = await import('node:util')
  const guardUrl = new URL('../guard.js', import.meta.url).href
  const script = `const m = await import(${JSON.stringify(guardUrl)});`
    + 'console.log(JSON.stringify([m.DEFAULT_STATUS_PATH]))'
  const { stdout } = await promisify(execFile)(process.execPath, ['--input-type=module', '-e', script], {
    env: { ...process.env, DSH_ENV_FILE: '', DSH_BRIDGE_HOME: '/tmp/env-load-bridge' },
  })
  assert.deepEqual(JSON.parse(stdout.trim()), [join('/tmp/env-load-bridge', 'reasoning-fix-plugin-status.json')])
})

test('statusPathFor: row config only, then env layers win over it', async () => {
  const { statusPathFor } = await import('../index.js')
  // Row config only.
  assert.equal(statusPathFor({ statusPath: '/tmp/row-status.json' }, { env: {}, files: [] }), '/tmp/row-status.json')
  // No config at all: undefined, so guard.js uses the resolved default.
  assert.equal(statusPathFor(undefined, { env: {}, files: [] }), undefined)
  // A .env with a bridge home wins over the row config.
  const file = await envFixture('DSH_BRIDGE_HOME=/tmp/from-dotenv')
  assert.equal(
    statusPathFor({ statusPath: '/tmp/row-status.json' }, { env: {}, files: [file] }),
    join('/tmp/from-dotenv', 'reasoning-fix-plugin-status.json'),
  )
  // A real variable wins over both.
  assert.equal(
    statusPathFor({ statusPath: '/tmp/row-status.json' }, { env: { DSH_BRIDGE_HOME: '/tmp/from-env' }, files: [file] }),
    join('/tmp/from-env', 'reasoning-fix-plugin-status.json'),
  )
})
