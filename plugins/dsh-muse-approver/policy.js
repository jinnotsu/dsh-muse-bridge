/**
 * policy.js — pure approval classifier for @local/dsh-muse-approver.
 *
 * Decides whether one tool call from a Muse-delegated DSH session may be
 * auto-approved ('approve' -> the plugin answers 'allowed-once') or must be
 * delegated to the human ('delegate' -> the plugin calls next()).
 * Policy boundary (approved by Jin, 2026-12-04):
 *   approve  — reads/inspection anywhere; writes/edits inside the session
 *              project tree (plus the muse-bridge runs dir and /tmp);
 *              bash that stays inside those areas with no red flags.
 *   delegate — everything else: outside writes, git push, credential paths,
 *              sudo, outbound uploads, adb install, anything unclassifiable.
 * Fail-safe: any doubt delegates.
 */
import { basename, join, resolve, sep } from 'node:path'
import { homedir } from 'node:os'

const READ_TOOLS = new Set([
  'read', 'read_image', 'ops_inspect_local_file', 'grep', 'glob', 'list',
  'ls', 'search', 'find', 'view', 'inspect', 'stat', 'head', 'tail', 'cat',
])

const WRITE_TOOLS = new Set(['write', 'edit', 'create', 'append', 'mkdir', 'touch'])

function parseArgs(args) {
  if (args === null || args === undefined) return {}
  if (typeof args === 'string') {
    try {
      const parsed = JSON.parse(args)
      return parsed && typeof parsed === 'object' ? parsed : {}
    } catch {
      return {}
    }
  }
  return typeof args === 'object' ? args : {}
}

function writeRoots(cwd) {
  return [cwd, join(homedir(), 'DSH', 'muse-bridge'), '/tmp']
}

function insideRoots(path, roots) {
  const resolved = resolve(path)
  return roots.some((root) => resolved === root || resolved.startsWith(root + sep))
}

function pathOf(args) {
  for (const key of ['file_path', 'path', 'filePath', 'target', 'filename']) {
    if (typeof args[key] === 'string' && args[key] !== '') return args[key]
  }
  return null
}

const BASH_RED_FLAGS = [
  [/\bsudo\b/, 'redflag-sudo'],
  [/git\s+push\b/, 'redflag-git-push'],
  [/git\s+reset\s+--hard\b/, 'redflag-git-reset-hard'],
  [/git\s+clean\s+-[a-z]*f/, 'redflag-git-clean'],
  [/\badb\b[^|;&]*\binstall\b/, 'redflag-adb-install'],
  [/(curl|wget)\b[^|;&]*(-d\b|--data|-F\b|--form|-T\b|--upload-file|-X\s*POST)/, 'redflag-http-upload'],
  [/\b(scp|rsync)\b[^|;&]*\S+:/, 'redflag-remote-copy'],
  [/(\/|\s)(\.ssh|\.gnupg|\.aws)(\/|\s|$)/, 'redflag-credential-path'],
  [/\bid_(rsa|ed25519)\b/, 'redflag-credential-path'],
  [/\bssh\b/, 'redflag-ssh'],
  [/\|\s*(sudo\s+)?(sh|bash|zsh)\b/, 'redflag-pipe-shell'],
  [/\b(mkfs|fdisk)\b/, 'redflag-disk'],
  [/dd\b[^|;&]*\bof=\/dev\//, 'redflag-disk'],
  [/\b(shutdown|reboot|poweroff)\b/, 'redflag-power'],
  [/\brm\b[^|;&]*(\s~|\s\$HOME|\s~\/)/, 'redflag-rm-home'],
  [/rm\s+[^|;&]*-[a-z]*r[a-z]*f[a-z]*\s+\/(\s|$|;)/, 'redflag-rm-root'],
]

const BASH_PATH_ALLOW = [
  '/tmp', '/usr', '/bin', '/sbin', '/lib', '/lib64', '/etc', '/proc',
  '/dev/null', '/mnt/c/platform-tools',
]

function bashAllowRoots(cwd) {
  const home = homedir()
  return [...writeRoots(cwd), join(home, '.gradle'), join(home, '.cargo'),
    join(home, '.local'), ...BASH_PATH_ALLOW]
}

function classifyBash(args, cwd) {
  const command = typeof args.command === 'string' ? args.command : ''
  const summary = 'bash: ' + command.replace(/\s+/g, ' ').slice(0, 140)
  if (command === '') return { action: 'delegate', rule: 'bash-no-command', summary }
  for (const [pattern, rule] of BASH_RED_FLAGS) {
    if (pattern.test(command)) return { action: 'delegate', rule, summary }
  }
  const roots = bashAllowRoots(cwd)
  for (const match of command.matchAll(/>{1,2}\s*(\/[^\s;|&]+)/g)) {
    if (!insideRoots(match[1], writeRoots(cwd))) {
      return { action: 'delegate', rule: 'redirect-out-of-scope', summary }
    }
  }
  for (const match of command.matchAll(/(^|[\s"'(=])(\/[^\s"'|;&]+)/g)) {
    if (!insideRoots(match[2], roots)) {
      return { action: 'delegate', rule: 'bash-path-out-of-scope', summary }
    }
  }
  return { action: 'approve', rule: 'bash-in-scope', summary }
}

export function classify({ toolName, args: rawArgs, cwd }) {
  const name = String(toolName ?? '').toLowerCase()
  // DSH exposes many tools under an ops_ prefix (ops_glob, ops_write_file,
  // ops_inspect_local_file, ...); classify by the stripped base name.
  const base = name.startsWith('ops_') ? name.slice(4) : name
  const args = parseArgs(rawArgs)
  if (name === 'compress') {
    return { action: 'approve', rule: 'internal-housekeeping', summary: 'compress (context housekeeping)' }
  }
  if (READ_TOOLS.has(base) || base.startsWith('read') || base.startsWith('inspect') || base.startsWith('discover')) {
    const p = pathOf(args)
    return { action: 'approve', rule: 'read-only-tool', summary: p ? `${name} ${basename(p)}` : name }
  }
  if (WRITE_TOOLS.has(base) || base.includes('write') || base.includes('edit')) {
    const p = pathOf(args)
    if (p === null) return { action: 'delegate', rule: 'write-no-path', summary: name }
    const resolved = p.startsWith('/') ? p : join(cwd, p)
    if (insideRoots(resolved, writeRoots(cwd))) {
      return { action: 'approve', rule: 'write-in-scope', summary: `${name} ${basename(p)}` }
    }
    return { action: 'delegate', rule: 'write-out-of-scope', summary: `${name} ${p}` }
  }
  if (name === 'bash' || name === 'shell' || name === 'exec') {
    return classifyBash(args, cwd)
  }
  return { action: 'delegate', rule: 'unknown-tool', summary: name || '(no tool name)' }
}
