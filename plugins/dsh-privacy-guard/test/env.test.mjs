/**
 * Configuration tests for dsh-privacy-guard.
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
 * developer's own `.env` or writes into the live profile.
 */

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'

import {
  DEFAULT_INSTALL_ROOT,
  DEFAULT_PROFILE_PATCH,
  DEFAULT_STATUS_PATH,
} from '../guard.js'
import { optionsFor } from '../index.js'
import { parseEnvText, providedKeys, resolveSettings, splitList } from '../env.js'

const HOME = homedir()
const BRIDGE_HOME = join(HOME, 'DSH', 'muse-bridge')

async function envFixture(text) {
  const dir = await mkdtemp(join(tmpdir(), 'privacy-env-'))
  const file = join(dir, '.env')
  await writeFile(file, text, 'utf8')
  return file
}

test('no .env and no env vars reproduces the historical defaults', () => {
  const settings = resolveSettings({ env: {}, files: [] })
  assert.equal(settings.bridgeHome, BRIDGE_HOME)
  assert.equal(settings.webProfileDir, join(HOME, '.dsh', 'profiles', 'web'))
  // The exported constants are resolved at module load from the real process
  // environment; with nothing set they are the historical literals.
  assert.equal(DEFAULT_STATUS_PATH, join(BRIDGE_HOME, 'privacy-fix-plugin-status.json'))
  assert.equal(DEFAULT_PROFILE_PATCH, join(HOME, '.dsh', 'profiles', 'web', 'cordis.patch.yml'))
  assert.equal(DEFAULT_INSTALL_ROOT, join(
    HOME, '.local', 'share', 'dsh-node', 'lib', 'node_modules',
    '@deepseek-ai', 'dsh', 'node_modules', '@deepseek-ai',
  ))
})

test('a .env with alternate paths is honored by the resolver', async () => {
  const root = await mkdtemp(join(tmpdir(), 'privacy-alt-'))
  const file = await envFixture([
    '# alternate layout',
    `DSH_BRIDGE_HOME="${root}/bridge"`,
    `DSH_PROFILE_HOME="${root}/profile"`,
    '',
  ].join('\n'))
  const settings = resolveSettings({ env: {}, files: [file] })
  assert.equal(settings.bridgeHome, join(root, 'bridge'))
  assert.equal(settings.webProfileDir, join(root, 'profile', 'profiles', 'web'))
  await rm(root, { recursive: true, force: true })
})

test('a real environment variable overrides the .env value', async () => {
  const file = await envFixture(`DSH_BRIDGE_HOME=${join('/tmp', 'from-dotenv')}`)
  const settings = resolveSettings({ env: { DSH_BRIDGE_HOME: '/tmp/from-env' }, files: [file] })
  assert.equal(settings.bridgeHome, '/tmp/from-env')
  assert.equal(settings.webProfileDir, join(HOME, '.dsh', 'profiles', 'web'))
})

test('explicit DSH_WEB_PROFILE_DIR and DSH_PROFILE_HOME are respected', async () => {
  const file = await envFixture([
    'DSH_PROFILE_HOME=/tmp/alt-profile',
    'DSH_WEB_PROFILE_DIR=/tmp/explicit-web',
  ].join('\n'))
  const settings = resolveSettings({ env: {}, files: [file] })
  assert.equal(settings.profileHome, '/tmp/alt-profile')
  assert.equal(settings.webProfileDir, '/tmp/explicit-web')
})

test('providedKeys reports exactly the env-layer keys', async () => {
  const file = await envFixture('DSH_BRIDGE_HOME=/tmp/bridge-from-file')
  const provided = providedKeys({ env: { DSH_HOST: '10.1.1.1' }, files: [file] })
  assert.equal(provided.has('DSH_BRIDGE_HOME'), true)
  assert.equal(provided.has('DSH_HOST'), true)
  assert.equal(provided.has('DSH_PORT'), false)
  assert.equal(provided.has('DSH_PROFILE_HOME'), false)
})

test('the row config is honored below the env layers', () => {
  const isolated = { env: {}, files: [] }
  const rowOnly = optionsFor(
    { installRoot: '/tmp/row-install', profilePatch: '/tmp/row.yml', statusPath: '/tmp/row.json' },
    isolated,
  )
  assert.equal(rowOnly.installRoot, '/tmp/row-install')
  assert.equal(rowOnly.profilePatch, '/tmp/row.yml')
  assert.equal(rowOnly.statusPath, '/tmp/row.json')

  // A real variable wins over the row config for the two paths that have one.
  const withEnv = optionsFor(
    { installRoot: '/tmp/row-install', profilePatch: '/tmp/row.yml', statusPath: '/tmp/row.json' },
    { env: { DSH_BRIDGE_HOME: '/tmp/env-bridge', DSH_WEB_PROFILE_DIR: '/tmp/env-web' }, files: [] },
  )
  assert.equal(withEnv.installRoot, '/tmp/row-install')
  assert.equal(withEnv.statusPath, join('/tmp/env-bridge', 'privacy-fix-plugin-status.json'))
  assert.equal(withEnv.profilePatch, join('/tmp/env-web', 'cordis.patch.yml'))
})

test('optionsFor falls back to the historical defaults with no configuration', () => {
  const options = optionsFor(undefined, { env: {}, files: [] })
  assert.equal(options.statusPath, join(BRIDGE_HOME, 'privacy-fix-plugin-status.json'))
  assert.equal(options.profilePatch, join(HOME, '.dsh', 'profiles', 'web', 'cordis.patch.yml'))
})

test('a .env file retargets optionsFor', async () => {
  const root = await mkdtemp(join(tmpdir(), 'privacy-row-'))
  const file = await envFixture([
    `DSH_BRIDGE_HOME=${join(root, 'bridge')}`,
    `DSH_WEB_PROFILE_DIR=${join(root, 'web')}`,
  ].join('\n'))
  const options = optionsFor(undefined, { env: {}, files: [file] })
  assert.equal(options.statusPath, join(root, 'bridge', 'privacy-fix-plugin-status.json'))
  assert.equal(options.profilePatch, join(root, 'web', 'cordis.patch.yml'))
  await rm(root, { recursive: true, force: true })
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
  // DEFAULT_STATUS_PATH / DEFAULT_PROFILE_PATCH are resolved when the module is
  // first imported, so the only honest way to test them is a fresh process.
  const { execFile } = await import('node:child_process')
  const { promisify } = await import('node:util')
  const guardUrl = new URL('../guard.js', import.meta.url).href
  const script = `const m = await import(${JSON.stringify(guardUrl)});`
    + 'console.log(JSON.stringify([m.DEFAULT_STATUS_PATH, m.DEFAULT_PROFILE_PATCH]))'
  const { stdout } = await promisify(execFile)(process.execPath, ['--input-type=module', '-e', script], {
    env: { ...process.env, DSH_ENV_FILE: '', DSH_BRIDGE_HOME: '/tmp/env-load-bridge', DSH_WEB_PROFILE_DIR: '/tmp/env-load-web' },
  })
  assert.deepEqual(JSON.parse(stdout.trim()), [
    join('/tmp/env-load-bridge', 'privacy-fix-plugin-status.json'),
    join('/tmp/env-load-web', 'cordis.patch.yml'),
  ])
})
