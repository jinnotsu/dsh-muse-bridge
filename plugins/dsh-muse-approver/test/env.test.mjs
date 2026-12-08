/**
 * Configuration tests for dsh-muse-approver.
 *
 * Three properties the portability contract requires:
 *
 *   1. with no `.env` file and no environment variables the resolved values are
 *      exactly the historical hardcoded ones (so nothing changes on the
 *      reference machine);
 *   2. a `.env` pointing at alternate directories/roots is honored;
 *   3. a real environment variable overrides the `.env` value.
 *
 * Every case injects an explicit `files`/`env`/`pluginDir`, so the suite never
 * reads the developer's own `.env` or environment.
 */

import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { homedir, tmpdir } from 'node:os'
import { join } from 'node:path'
import { settingsFor } from '../index.js'
import { parseEnvText, resolveSettings, splitList } from '../env.js'

const HOME = homedir()
const BRIDGE_HOME = join(HOME, 'DSH', 'muse-bridge')

async function envFixture(text) {
  const dir = await mkdtemp(join(tmpdir(), 'approver-env-'))
  const file = join(dir, '.env')
  await writeFile(file, text, 'utf8')
  return file
}

test('no .env and no env vars reproduces the historical defaults', () => {
  const settings = resolveSettings({ env: {}, files: [] })
  assert.equal(settings.approvalsDir, join(BRIDGE_HOME, 'approvals'))
  assert.deepEqual(settings.autoRoots, [`${join(HOME, 'projects')}/`, '/tmp/dsh-test'])
  assert.equal(settings.bridgeHome, BRIDGE_HOME)
  assert.equal(settings.notificationsDir, join(BRIDGE_HOME, 'notifications'))
  assert.equal(settings.runsDir, join(BRIDGE_HOME, 'runs'))
  assert.equal(settings.registryFile, join(BRIDGE_HOME, 'session-registry.json'))
  assert.equal(settings.lastUrlFile, join(BRIDGE_HOME, 'last-url.txt'))
  assert.deepEqual(settings.tokenLogs, [join(HOME, 'dsh-web-last.log'), join(HOME, 'dsh-web.log')])
  assert.equal(settings.profileHome, join(HOME, '.dsh'))
  assert.equal(settings.webProfileDir, join(HOME, '.dsh', 'profiles', 'web'))
  assert.equal(settings.projectsDir, join(HOME, 'projects'))
  assert.equal(settings.host, '127.0.0.1')
  assert.equal(settings.port, '3080')
  assert.equal(settings.baseUrl, 'http://127.0.0.1:3080')
})

test('a .env with alternate dirs and roots is honored', async () => {
  const file = await envFixture([
    '# alternate layout',
    'DSH_BRIDGE_HOME="/tmp/alt-bridge"',
    'DSH_AUTO_ROOTS=/tmp/alt-projects/:/tmp/alt-test',
    'DSH_HOST=0.0.0.0',
    'DSH_PORT=9999',
    '',
  ].join('\n'))
  const settings = resolveSettings({ env: {}, files: [file] })
  assert.equal(settings.bridgeHome, '/tmp/alt-bridge')
  assert.equal(settings.approvalsDir, '/tmp/alt-bridge/approvals')
  assert.deepEqual(settings.autoRoots, ['/tmp/alt-projects/', '/tmp/alt-test'])
  assert.equal(settings.host, '0.0.0.0')
  assert.equal(settings.port, '9999')
  assert.equal(settings.baseUrl, 'http://0.0.0.0:9999')

  // The plugin's own settings see the same values.
  const plugin = settingsFor(undefined, { env: {}, files: [file] })
  assert.equal(plugin.approvalsDir, '/tmp/alt-bridge/approvals')
  assert.deepEqual(plugin.autoRoots, ['/tmp/alt-projects/', '/tmp/alt-test'])
})

test('explicit dirs in the .env override the bridge-home-derived ones', async () => {
  const file = await envFixture([
    'DSH_BRIDGE_HOME=/tmp/alt-bridge',
    'DSH_APPROVALS_DIR=/tmp/explicit-approvals',
    'DSH_AUTO_ROOTS=/tmp/one:/tmp/two',
  ].join('\n'))
  const settings = settingsFor(undefined, { env: {}, files: [file] })
  assert.equal(settings.approvalsDir, '/tmp/explicit-approvals')
  assert.deepEqual(settings.autoRoots, ['/tmp/one', '/tmp/two'])
})

test('a real environment variable overrides the .env value', async () => {
  const file = await envFixture([
    'DSH_BRIDGE_HOME=/tmp/from-dotenv',
    'DSH_AUTO_ROOTS=/tmp/dotenv-root',
    'DSH_PORT=1111',
  ].join('\n'))
  const settings = resolveSettings({
    env: { DSH_BRIDGE_HOME: '/tmp/from-env', DSH_AUTO_ROOTS: '/tmp/env-root', DSH_PORT: '2222' },
    files: [file],
  })
  assert.equal(settings.bridgeHome, '/tmp/from-env')
  assert.equal(settings.approvalsDir, '/tmp/from-env/approvals')
  assert.deepEqual(settings.autoRoots, ['/tmp/env-root'])
  assert.equal(settings.port, '2222')
})

test('DSH_BASE_URL wins over DSH_HOST/DSH_PORT', async () => {
  const settings = resolveSettings({
    env: { DSH_HOST: '10.0.0.1', DSH_PORT: '9000', DSH_BASE_URL: 'https://example.invalid:4443' },
    files: [],
  })
  assert.equal(settings.baseUrl, 'https://example.invalid:4443')
})

test('the row config sits below the env layers and above the default', async () => {
  const file = await envFixture('DSH_AUTO_ROOTS=/tmp/dotenv-root')
  const rowOnly = settingsFor({ approvalsDir: '/tmp/row-approvals', autoRoots: ['/tmp/row-root'] }, { env: {}, files: [] })
  assert.equal(rowOnly.approvalsDir, '/tmp/row-approvals')
  assert.deepEqual(rowOnly.autoRoots, ['/tmp/row-root'])

  // A .env value wins over the row config.
  const withDotenv = settingsFor({ approvalsDir: '/tmp/row-approvals', autoRoots: ['/tmp/row-root'] }, { env: {}, files: [file] })
  assert.deepEqual(withDotenv.autoRoots, ['/tmp/dotenv-root'])
  assert.equal(withDotenv.approvalsDir, '/tmp/row-approvals')

  // A real variable wins over both.
  const withEnv = settingsFor(
    { approvalsDir: '/tmp/row-approvals', autoRoots: ['/tmp/row-root'] },
    { env: { DSH_AUTO_ROOTS: '/tmp/env-root' }, files: [file] },
  )
  assert.deepEqual(withEnv.autoRoots, ['/tmp/env-root'])
})

test('the .env parser handles comments, blanks, quotes and ~ expansion', () => {
  const values = parseEnvText([
    '# a comment',
    '',
    'PLAIN=value',
    'SINGLE=\'quoted value\'',
    'DOUBLE="another value"',
    'SPACED =  trimmed  ',
    'HOME_REL=~/projects',
    'DOLLAR=$HOME/.dsh',
    'BRACED=${HOME}/.dsh',
    'NOT_A_COMMENT=value # kept literally',
    'BROKEN',
    '=nokey',
  ].join('\n'))
  assert.equal(values.PLAIN, 'value')
  assert.equal(values.SINGLE, 'quoted value')
  assert.equal(values.DOUBLE, 'another value')
  assert.equal(values.SPACED, 'trimmed')
  assert.equal(values.HOME_REL, join(HOME, 'projects'))
  assert.equal(values.DOLLAR, join(HOME, '.dsh'))
  assert.equal(values.BRACED, join(HOME, '.dsh'))
  assert.equal(values.NOT_A_COMMENT, 'value # kept literally')
  assert.equal(values.BROKEN, undefined)
  assert.equal(values[''], undefined)
})

test('a colon-separated list splits, expands and drops empties', () => {
  assert.deepEqual(splitList(`~/a:${HOME}/b:/tmp/c`), [join(HOME, 'a'), join(HOME, 'b'), '/tmp/c'])
  assert.deepEqual(splitList('/tmp/a::/tmp/b'), ['/tmp/a', '/tmp/b'])
  assert.equal(splitList(''), undefined)
  assert.equal(splitList(undefined), undefined)
})

test('DSH_ENV_FILE selects an explicit file', async () => {
  const file = await envFixture('DSH_AUTO_ROOTS=/tmp/explicit-file-root')
  const settings = resolveSettings({ env: { DSH_ENV_FILE: file }, files: [file] })
  assert.deepEqual(settings.autoRoots, ['/tmp/explicit-file-root'])
  assert.equal(settings.envFile, file)
})

test('a missing or malformed .env never throws', async () => {
  const settings = resolveSettings({ env: {}, files: ['/tmp/definitely-absent-.env'] })
  assert.equal(settings.bridgeHome, BRIDGE_HOME)
  const dir = await mkdtemp(join(tmpdir(), 'approver-bad-'))
  const file = join(dir, '.env')
  await writeFile(file, '\u0000\u0001binary garbage\n', 'utf8')
  const tolerant = resolveSettings({ env: {}, files: [file] })
  assert.equal(tolerant.bridgeHome, BRIDGE_HOME)
})

test('a .env selects the approvals dir and the debug log location', async () => {
  const root = await mkdtemp(join(tmpdir(), 'approver-bridge-'))
  const file = await envFixture(`DSH_BRIDGE_HOME=${root}`)
  const settings = settingsFor(undefined, { env: {}, files: [file] })
  assert.equal(settings.approvalsDir, join(root, 'approvals'))
  assert.equal(settings.bridgeHome, root)
  await rm(root, { recursive: true, force: true })
})

test('DSH_APPROVALS_DIR wins over the bridge-home-derived approvals dir', async () => {
  const file = await envFixture([
    'DSH_BRIDGE_HOME=/tmp/bridge-home',
    'DSH_APPROVALS_DIR=/tmp/explicit-approvals',
  ].join('\n'))
  const settings = settingsFor(undefined, { env: {}, files: [file] })
  assert.equal(settings.approvalsDir, '/tmp/explicit-approvals')
})
