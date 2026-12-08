/**
 * env.js — portable, dependency-free configuration for this DSH plugin.
 *
 * Implements the fixed Jin/Muse config contract:
 *
 *   precedence:  real environment variable  >  .env file  >  built-in default
 *
 * `.env` location, first existing file wins:
 *   1. $DSH_ENV_FILE (explicit override; `~/` and $HOME are expanded there too)
 *   2. `.env` in this plugin's own directory        (standalone deployment)
 *   3. `.env` at the repository root               (only for a checkout that
 *      really is this repo, i.e. a directory holding both `bridge/` and
 *      `plugins/`)
 *
 * The parser accepts `KEY=VALUE` lines, blank lines, full-line `#` comments and
 * optional surrounding single/double quotes, and expands a leading `~/` plus
 * `$HOME` / `${HOME}`. Nothing else is expanded, and the file is never executed
 * or eval()'d. Inline comments after a value are not stripped, so a value is
 * always taken literally after the quote/tilde/home handling above.
 *
 * Defaults are derived from $HOME only, so a standard layout needs no config
 * and Jin's current PC behaves exactly as before.
 *
 * This file is intentionally duplicated inside every plugin bundle: each plugin
 * is also deployed on its own (under ~/projects/dsh-*-plugin), where a shared
 * module outside the bundle would not exist.
 */

import { existsSync, readFileSync, statSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** This plugin's own directory. */
export const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url))

/**
 * Expand `~`, `~/…`, `$HOME` and `${HOME}` in a value. No other expansion.
 *
 * @param {string} value - raw configured value.
 * @returns {string} the expanded value.
 */
export function expandHome(value) {
  if (typeof value !== 'string' || value === '') return value
  const home = homedir()
  let text = value
  if (text === '~') return home
  // join() also normalizes the `~//x` form a hand-written .env may contain.
  if (text.startsWith('~/')) text = join(home, text.slice(2))
  return text
    .replace(/\$\{HOME\}/g, home)
    .replace(/\$HOME(?![A-Za-z0-9_])/g, home)
}

/**
 * Parse one `.env` body into plain key/value pairs. Never evaluates the file.
 *
 * @param {string} text - file contents.
 * @returns {Record<string, string>} parsed values.
 */
export function parseEnvText(text) {
  const values = Object.create(null)
  for (const raw of String(text ?? '').split(/\r?\n/)) {
    const line = raw.trim()
    if (line === '' || line.startsWith('#')) continue
    const eq = line.indexOf('=')
    if (eq <= 0) continue
    const key = line.slice(0, eq).trim()
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue
    let value = line.slice(eq + 1).trim()
    const quoted = value.length >= 2
      && ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'")))
    if (quoted) value = value.slice(1, -1)
    values[key] = expandHome(value)
  }
  return values
}

/** Read one `.env` file; a missing or unreadable file yields no values. */
export function readEnvFile(path) {
  try {
    return parseEnvText(readFileSync(path, 'utf8'))
  } catch {
    return Object.create(null)
  }
}

/** A directory that really is this repository's root (not a random parent). */
function isRepoRoot(directory) {
  try {
    return statSync(join(directory, 'bridge')).isDirectory()
      && statSync(join(directory, 'plugins')).isDirectory()
  } catch {
    return false
  }
}

/**
 * Candidate `.env` paths, most specific first.
 *
 * @param {NodeJS.ProcessEnv} [env] - environment to read $DSH_ENV_FILE from.
 * @param {string} [pluginDir] - plugin directory (injectable for tests).
 * @returns {string[]} candidate paths, de-duplicated.
 */
export function envFileCandidates(env = process.env, pluginDir = PLUGIN_DIR) {
  const files = []
  const explicit = typeof env?.DSH_ENV_FILE === 'string' ? env.DSH_ENV_FILE.trim() : ''
  if (explicit !== '') files.push(expandHome(explicit))
  files.push(join(pluginDir, '.env'))
  for (const root of [dirname(pluginDir), dirname(dirname(pluginDir))]) {
    if (isRepoRoot(root)) files.push(join(root, '.env'))
  }
  return [...new Set(files)]
}

/** The first existing `.env` candidate, or undefined. */
export function findEnvFile(env = process.env, pluginDir = PLUGIN_DIR) {
  for (const file of envFileCandidates(env, pluginDir)) {
    if (existsSync(file)) return file
  }
  return undefined
}

/**
 * Effective raw values: the one selected `.env` file, then the real environment
 * on top (so a real variable always wins over the file).
 *
 * @param {{env?: NodeJS.ProcessEnv, files?: string[], pluginDir?: string}} [options]
 * @returns {Record<string, string>} effective raw values (no built-in defaults).
 */
export function loadValues({ env = process.env, files, pluginDir = PLUGIN_DIR } = {}) {
  const values = Object.create(null)
  const candidates = Array.isArray(files)
    ? files
    : [findEnvFile(env, pluginDir)].filter(Boolean)
  for (const file of candidates) Object.assign(values, readEnvFile(file))
  for (const [key, value] of Object.entries(env ?? {})) {
    if (typeof value === 'string' && value !== '') values[key] = expandHome(value)
  }
  return values
}

/**
 * Split a colon-separated list value, expanding `~`/`$HOME` per element.
 *
 * @param {string|undefined} value - raw list value.
 * @returns {string[]|undefined} the elements, or undefined when unset/empty.
 */
export function splitList(value) {
  if (typeof value !== 'string') return undefined
  const parts = value
    .split(':')
    .map(part => expandHome(part.trim()))
    .filter(part => part !== '')
  return parts.length > 0 ? parts : undefined
}

/**
 * Built-in contract defaults for this plugin, derived from $HOME only.
 *
 * @returns {object} every default the plugins consume.
 */
export function defaults() {
  const home = homedir()
  const bridgeHome = join(home, 'DSH', 'muse-bridge')
  const profileHome = join(home, '.dsh')
  return {
    home,
    host: '127.0.0.1',
    port: '3080',
    bridgeHome,
    lastUrlFile: join(bridgeHome, 'last-url.txt'),
    tokenLogs: [join(home, 'dsh-web-last.log'), join(home, 'dsh-web.log')],
    approvalsDir: join(bridgeHome, 'approvals'),
    questionsDir: join(bridgeHome, 'questions'),
    notificationsDir: join(bridgeHome, 'notifications'),
    runsDir: join(bridgeHome, 'runs'),
    registryFile: join(bridgeHome, 'session-registry.json'),
    autoRoots: [`${join(home, 'projects')}/`, '/tmp/dsh-test'],
    profileHome,
    webProfileDir: join(profileHome, 'profiles', 'web'),
    projectsDir: join(home, 'projects'),
  }
}

/**
 * Names of the contract variables that the environment layers (a real variable
 * or the selected `.env`) actually provide a non-empty value for. Callers that
 * also accept a per-row config need this to let the env layers win over it.
 *
 * @param {{env?: NodeJS.ProcessEnv, files?: string[], pluginDir?: string}} [options]
 * @returns {Set<string>} provided variable names.
 */
export function providedKeys(options = {}) {
  const values = loadValues(options)
  return new Set(
    Object.keys(values).filter((key) => typeof values[key] === 'string' && values[key] !== ''),
  )
}

/**
 * Resolve the effective settings.
 *
 * Precedence, highest first:
 *   1. a real environment variable
 *   2. a value from the selected `.env` file
 *   3. an explicit per-row override (`overrides`, the plugin's row config)
 *   4. the built-in contract default
 *
 * @param {{env?: NodeJS.ProcessEnv, files?: string[], pluginDir?: string, overrides?: object}} [options]
 * @returns {object} resolved settings; array fields are arrays.
 */
export function resolveSettings(options = {}) {
  const base = defaults()
  const env = options.env ?? process.env
  const values = loadValues({ ...options, env })
  const overrides = options.overrides ?? {}
  const pick = (name) => (typeof values[name] === 'string' && values[name] !== '' ? values[name] : undefined)
  /** Row config: an explicit, validated override below the env layers. */
  const row = (key, valid) => {
    const value = overrides?.[key]
    return valid(value) ? value : undefined
  }
  const rowString = (key) => {
    // Trim like the pre-.env row handling did, so a hand-edited YAML value with
    // stray whitespace still names the same path.
    const value = row(key, (candidate) => typeof candidate === 'string' && candidate.trim() !== '')
    return typeof value === 'string' ? value.trim() : undefined
  }
  const rowList = (key) => row(key, (value) => Array.isArray(value) && value.length > 0)
  const bridgeHome = pick('DSH_BRIDGE_HOME') ?? rowString('bridgeHome') ?? base.bridgeHome
  const profileHome = pick('DSH_PROFILE_HOME') ?? rowString('profileHome') ?? base.profileHome
  const host = pick('DSH_HOST') ?? rowString('host') ?? base.host
  const port = pick('DSH_PORT') ?? rowString('port') ?? base.port
  return {
    envFile: findEnvFile(env, options.pluginDir ?? PLUGIN_DIR),
    home: base.home,
    host,
    port,
    baseUrl: pick('DSH_BASE_URL') ?? rowString('baseUrl') ?? `http://${host}:${port}`,
    bridgeHome,
    lastUrlFile: pick('DSH_LAST_URL_FILE') ?? rowString('lastUrlFile') ?? join(bridgeHome, 'last-url.txt'),
    tokenLogs: splitList(pick('DSH_TOKEN_LOGS')) ?? rowList('tokenLogs') ?? base.tokenLogs,
    approvalsDir: pick('DSH_APPROVALS_DIR') ?? rowString('approvalsDir') ?? join(bridgeHome, 'approvals'),
    questionsDir: pick('DSH_QUESTIONS_DIR') ?? rowString('questionsDir') ?? join(bridgeHome, 'questions'),
    notificationsDir: pick('DSH_NOTIFICATIONS_DIR') ?? rowString('notificationsDir') ?? join(bridgeHome, 'notifications'),
    runsDir: pick('DSH_RUNS_DIR') ?? rowString('runsDir') ?? join(bridgeHome, 'runs'),
    registryFile: pick('DSH_REGISTRY_FILE') ?? rowString('registryFile') ?? rowString('registryPath') ?? join(bridgeHome, 'session-registry.json'),
    autoRoots: splitList(pick('DSH_AUTO_ROOTS')) ?? rowList('autoRoots') ?? base.autoRoots,
    profileHome,
    webProfileDir: pick('DSH_WEB_PROFILE_DIR') ?? rowString('webProfileDir') ?? join(profileHome, 'profiles', 'web'),
    projectsDir: pick('DSH_PROJECTS_DIR') ?? rowString('projectsDir') ?? base.projectsDir,
    // Pass-through values owned by the bridge/ops side; unused by the plugins.
    tailnetHost: pick('DSH_TAILNET_HOST'),
    windowsHome: pick('DSH_WINDOWS_HOME'),
    sshCmd: pick('DSH_SSH_CMD'),
    remoteBridgeHome: pick('DSH_REMOTE_BRIDGE_HOME') ?? '~/DSH/muse-bridge',
  }
}
