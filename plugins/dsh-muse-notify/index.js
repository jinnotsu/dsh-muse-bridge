/**
 * dsh-muse-notify — write one JSON notification per finished session turn.
 *
 * Subscribes to the session event feed in the running Host. Every turn that
 * closes is written as a single self-contained file to the notifications
 * directory configured in `cordis.patch.yml`:
 *
 *   <sessionId>-<yyyymmddHHMMSS>.json
 *
 * `endKind` classifies the ending:
 *
 *   completed  — `turn/end` reason `completed`
 *   cancelled  — `turn/end` reason `aborted` (user Stop, loop-guard hook, parent,
 *                or session disposal)
 *   error      — `turn/end` reason `error` (model / request failure)
 *   abnormal   — any other turn end (`blocked`, `max-tokens`, `interrupted`),
 *                plus endings seen without a `turn/end` event at all: a session
 *                or agent disposed mid-turn, or a live session whose agent went
 *                idle and left a turn unanswered past the grace window.
 *
 * The stable core of a completed notification is unchanged; `endKind`,
 * `endedAt`, `reasonDetail`, `detail`, and `trigger` are additive fields.
 * Schema v2 (this revision) appends `turnEndedAt`, `title`, `runId`,
 * `reportPath`, `closingLine`, and `schemaVersion` without touching any
 * earlier key, so an existing consumer keeps working untouched.
 *
 * `runId` (the bridge's `gw-HHMMSS` run id) comes from the launch registry the
 * bridge writes at launch — `~/DSH/muse-bridge/session-registry.json`, see
 * `DSH_REGISTRY_FILE`, and README.md for the contract. A session that
 * was not launched through the bridge simply gets `runId: null`.
 *
 * `reportPath` / `closingLine` are extracted from the last assistant message of
 * the turn (a report file path it names, and a `*_CLOSED_OK`-style token it
 * ends on) so a consumer never has to parse the message itself.
 *
 * Exactly one notification is written per session+turn: the explicit
 * `turn/end` handler and the abnormal detectors share one dedupe key per
 * session+turn, so a late turn/end cannot double-fire a watchdog ending (and
 * vice versa). Merely idle sessions (no open turn) never notify.
 *
 * Every file is published atomically: the body is written to a private temp
 * file in the same directory and then linked/renamed into place, so a reader
 * polling the directory only ever sees a complete JSON document. The final
 * name is claimed exclusively, so a same-second second ending falls back to a
 * turn-suffixed name instead of clobbering the first.
 *
 * The plugin is deliberately defensive: every handler body is wrapped in
 * try/catch, and write failures are swallowed after being reported to the Host
 * logger, so a notification problem can never break a session turn.
 */

import { link, mkdir, readFile, rename, stat, unlink, writeFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { resolveSettings } from './env.js'

/** Maximum characters of the last assistant message kept in the payload. */
const MAX_ASSISTANT_CHARS = 500

/**
 * Characters of the last assistant message kept for extraction only. Report
 * paths and closing lines live at the very end of long final messages, so the
 * 500-character display cap is far too small for them.
 */
const MAX_EXTRACT_CHARS = 8000

/** Current notification schema. Additive over the original eight-field core. */
const SCHEMA_VERSION = 2

/**
 * How long a tracked session may show no progress before an open turn with an
 * idle (or vanished) agent is reported as an abnormal ending.
 */
const DEFAULT_IDLE_GRACE_MS = 45_000

/** Internal watchdog cadence. Nothing external schedules this. */
const DEFAULT_SWEEP_INTERVAL_MS = 10_000

/**
 * A turn that is still `running` with no session event for this long is
 * reported as stalled — unless the last event was a `tool/call` still awaiting
 * its result (a long-running tool is progress, not a hang).
 */
const DEFAULT_STALL_GRACE_MS = 30 * 60_000

/** The Host services this plugin observes. */
export const inject = ['sessions', 'agents']

function pad(value) {
  return String(value).padStart(2, '0')
}

/** Local-time `yyyymmddHHMMSS`, the filename stamp required by the bridge. */
function stamp(date) {
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}`
    + `${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`
}

/** Keep a session id safe as one filename component. */
function safeName(value) {
  const text = String(value)
  return text.replace(/[^A-Za-z0-9._-]/g, '_') || 'session'
}

/** Extract visible assistant text from a message's model-facing blocks. */
function assistantText(message) {
  const blocks = Array.isArray(message?.content) ? message.content : []
  return blocks
    .filter((block) => block !== null && typeof block === 'object' && block.type === 'text' && typeof block.text === 'string')
    .map((block) => block.text)
    .join('\n')
    .trim()
}

function sessionIdOf(session) {
  const id = session?.id ?? session?.sessionId
  return id === undefined || id === null ? undefined : String(id)
}

function sessionCwd(session) {
  const cwd = session?.header?.cwd
  return typeof cwd === 'string' && cwd !== '' ? cwd : null
}

function positive(value, fallback) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : fallback
}

/** Turn-keyed dedupe key shared by the explicit and detected ending paths. */
function turnKey(turn) {
  return Number.isInteger(turn) ? `turn:${turn}` : 'turn:unknown'
}

/** Structured, JSON-safe failure detail for `turn/end` reason `error`. */
function failureDetail(error) {
  if (error === undefined || error === null) return null
  if (typeof error !== 'object') return { message: String(error) }
  const detail = {}
  if (typeof error.name === 'string') detail.name = error.name
  if (typeof error.message === 'string') detail.message = error.message
  if (typeof error.code === 'string' || typeof error.code === 'number') detail.code = error.code
  if (detail.message === undefined) {
    try {
      detail.message = String(error)
    } catch {
      detail.message = 'unknown error'
    }
  }
  return detail
}

// ---------------------------------------------------------------------------
// Report path / closing line extraction (exported for the unit tests).
// ---------------------------------------------------------------------------

/** File extensions treated as a named report artifact. */
const REPORT_EXT = '(?:md|markdown|txt)'

/**
 * Strip trailing sentence punctuation a path may have picked up from prose
 * ("see /tmp/report.md.") and expand a leading `~/` against the home dir.
 * Returns null for anything that is not an absolute path — the consumer needs
 * a path it can open directly, and relative names are ambiguous.
 */
function normalizeReportPath(raw) {
  if (typeof raw !== 'string') return null
  let value = raw.trim().replace(/[.,;:!?\])}]+$/, '')
  if (value === '') return null
  if (value.startsWith('~/')) value = join(homedir(), value.slice(2))
  // Markdown links are written as `(</abs/path>)` in some reports, which
  // normalizes to a doubled leading slash; keep exactly one.
  if (value.startsWith('/')) value = value.replace(/^\/+/, '/')
  if (!value.startsWith('/')) return null
  if (value.includes('\n') || value.includes('\t')) return null
  return value
}

/**
 * Extract the report file path a final assistant message names.
 *
 * Only absolute paths (`/…`, or `~/…` which is expanded) are accepted. When
 * several are present the last one of the strongest form wins: a markdown link
 * (the usual "Report: [name](</path>)" shape) beats a backticked path, which
 * beats a bare path in running text.
 *
 * @param text - the assistant's visible message text.
 * @returns the absolute report path, or null when the message names none.
 */
export function extractReportPath(text) {
  if (typeof text !== 'string' || text === '') return null

  /** Collect the final acceptable match of one scan pattern. */
  const lastMatch = (pattern, group = 1) => {
    let found = null
    for (const match of text.matchAll(pattern)) {
      const value = normalizeReportPath(match[group])
      if (value !== null) found = value
    }
    return found
  }

  // 1. Markdown link with an angle-bracketed target: [label](</abs/path.md>).
  const linked = lastMatch(new RegExp(`\\]\\(\\s*<([^>]+)>`, 'g'))
  if (linked !== null) return linked

  // 2. Markdown link with a plain target: [label](/abs/path.md).
  const plainLink = lastMatch(new RegExp(`\\]\\(\\s*([^)\\s<>]+)`, 'g'))
  if (plainLink !== null) return plainLink

  // 3. Backticked absolute path: `grep`-style citations in prose.
  const cited = lastMatch(new RegExp(`\`((?:~|/)[^\`\\n]*?\\.${REPORT_EXT})\``, 'g'))
  if (cited !== null) return cited

  // 4. Bare absolute path in running text.
  const bare = lastMatch(
    new RegExp(`(?:^|[\\s(\\[])((?:~|/)[^\\s)\\]"'\`,<>]*?\\.${REPORT_EXT})(?=$|[\\s)\\]"',.;:])`, 'gm'),
  )
  if (bare !== null) return bare

  return null
}

/**
 * Suffixes that make an ALL-CAPS token a closing line. `_CLOSED_OK` is the
 * documented form; `_OK`/`_DONE`/`_BLOCKED` variants are accepted because
 * reports use them interchangeably in practice.
 */
const CLOSING_SUFFIXES = new Set(['OK', 'CLOSED_OK', 'CLOSED_BLOCKED', 'BLOCKED', 'DONE'])

const CLOSING_TOKEN = /\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b/g

/**
 * Extract the closing line a final assistant message ends on, e.g.
 * `NOTIFY_RELIABILITY_CLOSED_OK`. The last token in the message wins — that is
 * the one the message literally closes with.
 *
 * @param text - the assistant's visible message text.
 * @returns the closing-line token, or null when the message carries none.
 */
export function extractClosingLine(text) {
  if (typeof text !== 'string' || text === '') return null
  let found = null
  for (const match of text.matchAll(CLOSING_TOKEN)) {
    const segments = match[0].split('_')
    if (segments.length < 2) continue
    if (!CLOSING_SUFFIXES.has(segments[segments.length - 1])) continue
    found = match[0]
  }
  return found
}

// ---------------------------------------------------------------------------
// Atomic, exclusive file publication.
// ---------------------------------------------------------------------------

let tempSequence = 0

/** A private sibling temp name (same directory, so link/rename stay atomic). */
function tempName(path) {
  tempSequence += 1
  return `${path}.tmp-${process.pid}-${tempSequence}`
}

/** Error codes that mean "this filesystem has no hard links". */
const NO_LINK_CODES = new Set(['EPERM', 'ENOSYS', 'EXDEV', 'EOPNOTSUPP', 'ENOTSUP', 'EMLINK'])

/**
 * Publish `body` at `path` atomically, claiming the name exclusively.
 *
 * The body is fully written to a private temp file first, so no reader can
 * observe a partially written notification; the temp file is then hard-linked
 * to the final name, which fails with EEXIST when another ending already owns
 * it. Filesystems without hard links fall back to an exclusive create of the
 * final name followed by an atomic rename of the temp file over it.
 *
 * @returns true when this call created `path`, false when it already existed.
 */
export async function publishExclusive(path, body) {
  const temp = tempName(path)
  await writeFile(temp, body, { encoding: 'utf8', flag: 'wx' })
  try {
    await link(temp, path)
    return true
  } catch (error) {
    if (error?.code === 'EEXIST') return false
    if (!NO_LINK_CODES.has(error?.code)) throw error
    // No hard links here: claim the name exclusively, then move the complete
    // body over the claim so readers still see the whole document at once.
    try {
      await writeFile(path, '', { encoding: 'utf8', flag: 'wx' })
    } catch (inner) {
      if (inner?.code === 'EEXIST') return false
      throw inner
    }
    await rename(temp, path)
    return true
  } finally {
    await unlink(temp).catch(() => {})
  }
}

/**
 * Write the notification, choosing a name that cannot clobber another ending.
 * The required `<sessionId>-<stamp>.json` name is used first; only a same-second
 * collision falls back to a turn-suffixed name so each ending still gets
 * exactly one file.
 */
async function writeNotification(directory, sessionId, payload, turn, when, logger) {
  await mkdir(directory, { recursive: true })
  const body = `${JSON.stringify(payload, null, 2)}\n`
  const base = `${safeName(sessionId)}-${stamp(when)}`
  const primary = join(directory, `${base}.json`)
  try {
    if (await publishExclusive(primary, body)) return primary
  } catch (error) {
    logger?.warn?.(`dsh-muse-notify: write failed for ${primary}: ${String(error)}`)
    return undefined
  }
  const suffix = Number.isInteger(turn) ? `-t${turn}` : `-${Math.random().toString(36).slice(2, 8)}`
  const fallback = join(directory, `${base}${suffix}.json`)
  try {
    if (await publishExclusive(fallback, body)) return fallback
    logger?.warn?.(`dsh-muse-notify: notification already exists for ${fallback}`)
  } catch (error) {
    logger?.warn?.(`dsh-muse-notify: write failed for ${fallback}: ${String(error)}`)
  }
  return undefined
}

/**
 * Build one payload. The first eight keys are the historical completed-turn
 * contract and keep their exact values; the rest are additive, and schema v2
 * appends after them so no earlier consumer index shifts.
 */
function buildPayload({ sessionId, cwd, endKind, event, reason, reasonDetail, detail, when, turn, lastAssistantMessage, trigger, title, runId, reportPath, closingLine, rawText }) {
  const iso = when.toISOString()
  return {
    sessionId,
    cwd,
    event,
    reason,
    unixTime: Math.floor(when.getTime() / 1000),
    time: iso,
    turn: Number.isInteger(turn) ? turn : null,
    lastAssistantMessage: typeof lastAssistantMessage === 'string' && lastAssistantMessage !== '' ? lastAssistantMessage : null,
    endKind,
    endedAt: iso,
    reasonDetail: typeof reasonDetail === 'string' && reasonDetail !== '' ? reasonDetail : null,
    detail: detail ?? null,
    trigger,
    turnEndedAt: Math.floor(when.getTime()),
    title: typeof title === 'string' && title !== '' ? title : null,
    runId: typeof runId === 'string' && runId !== '' ? runId : null,
    reportPath: extractReportPath(rawText) ?? (typeof reportPath === 'string' && reportPath !== '' ? reportPath : null),
    closingLine: extractClosingLine(rawText) ?? (typeof closingLine === 'string' && closingLine !== '' ? closingLine : null),
    schemaVersion: SCHEMA_VERSION,
  }
}

export function apply(ctx, config) {
  let settings
  try {
    settings = resolveSettings({ overrides: config })
  } catch {
    settings = resolveSettings({})
  }
  const directory = settings.notificationsDir
  const registryPath = settings.registryFile

  let idleGraceMs = DEFAULT_IDLE_GRACE_MS
  let sweepIntervalMs = DEFAULT_SWEEP_INTERVAL_MS
  let stallGraceMs = DEFAULT_STALL_GRACE_MS
  try {
    idleGraceMs = positive(config?.idleGraceMs, DEFAULT_IDLE_GRACE_MS)
    sweepIntervalMs = positive(config?.sweepIntervalMs, DEFAULT_SWEEP_INTERVAL_MS)
    stallGraceMs = positive(config?.stallGraceMs, DEFAULT_STALL_GRACE_MS)
  } catch {
    // Keep the defaults.
  }

  const warn = (message) => {
    try {
      ctx.logger?.warn?.(message)
    } catch {
      // Logging must never break a turn.
    }
  }

  const report = {
    warn: (message) => warn(message),
  }

  /** sessionId -> tracked lifecycle state */
  const tracked = new Map()

  /** Cached launch registry read (mtime+size keyed) so a turn costs one stat. */
  const registryCache = { data: null, mtimeMs: -1, size: -1 }

  /**
   * Read the bridge's launch registry, honouring the cache. The registry is
   * written by `gw.py run` right after `session/create`, so a missing file just
   * means no bridge-launched session has run yet.
   */
  async function readRegistry() {
    try {
      const info = await stat(registryPath)
      if (registryCache.data !== null && registryCache.mtimeMs === info.mtimeMs && registryCache.size === info.size) {
        return registryCache.data
      }
      const parsed = JSON.parse(await readFile(registryPath, 'utf8'))
      registryCache.data = parsed
      registryCache.mtimeMs = info.mtimeMs
      registryCache.size = info.size
      return parsed
    } catch {
      return null
    }
  }

  /** The `gw-XXXXXX` run id registered for one session, or null. */
  function runIdOf(registry, sessionId) {
    try {
      const entry = registry?.sessions?.[sessionId]
      const runId = entry?.runId
      return typeof runId === 'string' && runId !== '' ? runId : null
    } catch {
      return null
    }
  }

  /** Best-effort session title: the tracked event, else the title service. */
  function titleOf(state, session) {
    if (typeof state.title === 'string' && state.title !== '') return state.title
    try {
      const snapshot = ctx.sessionTitle?.get?.(session)
      const title = snapshot?.title
      return typeof title === 'string' && title !== '' ? title : null
    } catch {
      return null
    }
  }

  function track(session, at) {
    const sessionId = sessionIdOf(session)
    if (sessionId === undefined) return undefined
    let state = tracked.get(sessionId)
    if (state === undefined) {
      state = {
        sessionId,
        session,
        cwd: sessionCwd(session),
        firstSeenAt: at,
        lastEventAt: at,
        lastEventType: 'unknown',
        lastTurn: null,
        lastAssistantText: null,
        title: null,
        openTurns: new Map(),
        notified: new Set(),
        lastAgentStatus: null,
      }
      tracked.set(sessionId, state)
    } else {
      state.session = session
      if (state.cwd === null) state.cwd = sessionCwd(session)
    }
    return state
  }

  /**
   * Claim one session+turn key. Synchronous, so the explicit and detected
   * ending paths can never both publish for the same turn. The dedupe set is
   * bounded so a long-lived session cannot grow it without limit.
   */
  function claim(state, key) {
    if (state === undefined || key === undefined) return false
    if (state.notified.has(key)) return false
    state.notified.add(key)
    if (state.notified.size > 400) {
      const keep = [...state.notified].slice(-200)
      state.notified.clear()
      for (const value of keep) state.notified.add(value)
    }
    return true
  }

  /**
   * Resolve the async-only extras (registry run id, title fallback) and write
   * the payload. Everything that must stay stable across the async gap was
   * captured into `draft` synchronously by the caller.
   */
  async function writeDraft(state, draft) {
    const registry = await readRegistry()
    const payload = buildPayload({
      ...draft,
      runId: draft.runId ?? runIdOf(registry, state.sessionId),
      title: draft.title ?? titleOf(state, state.session),
    })
    await writeNotification(directory, state.sessionId, payload, payload.turn, new Date(payload.time), report)
  }

  /** Publish at most one notification per session+turn key, off the hot path. */
  function emit(state, key, draft) {
    if (state === undefined || key === undefined) return false
    if (!claim(state, key)) return false
    void writeDraft(state, draft)
      .catch((error) => warn(`dsh-muse-notify: unexpected write error: ${String(error)}`))
    return true
  }

  function notifyTurnEnd(state, data, when) {
    const reason = data?.reason
    const kind = typeof reason?.kind === 'string' ? reason.kind : 'unknown'
    const turn = Number.isInteger(data?.turn) ? data.turn : null
    // A fork seed copies the parent turn into the child; it is not an ending
    // of the child session and must not produce a notification.
    if (kind === 'forked') return
    const rawText = state.lastAssistantText
    state.lastAssistantText = null

    let endKind = 'abnormal'
    let reasonDetail = null
    let detail = null

    if (kind === 'completed') {
      endKind = 'completed'
    } else if (kind === 'aborted') {
      endKind = 'cancelled'
      const cause = reason?.reason
      const causeKind = typeof cause?.kind === 'string' ? cause.kind : null
      detail = {
        cancelCause: causeKind,
        hookReason: typeof cause?.reason === 'string' ? cause.reason : null,
      }
      if (causeKind === 'user') reasonDetail = 'turn cancelled by user'
      else if (causeKind === 'hook') reasonDetail = `turn cancelled by hook${typeof cause?.reason === 'string' && cause.reason !== '' ? `: ${cause.reason}` : ''}`
      else if (causeKind === 'parent') reasonDetail = 'turn cancelled by parent session'
      else if (causeKind === 'disposed') reasonDetail = 'turn cancelled by session disposal'
      else if (causeKind === 'legacy') reasonDetail = 'turn cancelled (legacy cause)'
      else reasonDetail = 'turn cancelled'
    } else if (kind === 'error') {
      endKind = 'error'
      detail = { failure: failureDetail(reason?.error) }
      reasonDetail = detail.failure?.message !== undefined ? `turn failed: ${detail.failure.message}` : 'turn failed'
    } else if (kind === 'blocked') {
      reasonDetail = 'turn blocked before completing'
    } else if (kind === 'max-tokens') {
      reasonDetail = 'turn ended at the model output token limit'
    } else if (kind === 'interrupted') {
      reasonDetail = 'turn interrupted (orphaned turn closed after the fact)'
    } else {
      reasonDetail = `unknown turn end reason: ${kind}`
    }

    emit(state, turnKey(turn), {
      sessionId: state.sessionId,
      cwd: state.cwd,
      endKind,
      event: 'turn/end',
      reason: kind,
      reasonDetail,
      detail,
      when,
      turn,
      lastAssistantMessage: typeof rawText === 'string' ? rawText.slice(0, MAX_ASSISTANT_CHARS) : null,
      trigger: 'turn/end',
      title: state.title,
      rawText: typeof rawText === 'string' ? rawText : null,
    })
  }

  /** Abnormal ending for an open turn whose end event never arrived. */
  function notifyDetectedEnd(state, turn, open, trigger, reason, reasonDetail, extraDetail, when) {
    const detail = {
      openTurn: Number.isInteger(turn) ? turn : null,
      openForMs: Math.max(0, when.getTime() - open.startedAt),
      lastEventType: state.lastEventType,
      lastEventAt: new Date(state.lastEventAt).toISOString(),
      agentStatus: state.lastAgentStatus,
      ...extraDetail,
    }
    const rawText = state.lastAssistantText
    emit(state, turnKey(turn), {
      sessionId: state.sessionId,
      cwd: state.cwd,
      endKind: 'abnormal',
      event: trigger,
      reason,
      reasonDetail,
      detail,
      when,
      turn,
      lastAssistantMessage: typeof rawText === 'string' ? rawText.slice(0, MAX_ASSISTANT_CHARS) : null,
      trigger,
      title: state.title,
      rawText: typeof rawText === 'string' ? rawText : null,
    })
  }

  function onSessionEvent(session, event) {
    try {
      const now = Date.now()
      const state = track(session, now)
      if (state === undefined) return
      const type = typeof event?.type === 'string' ? event.type : 'unknown'
      const data = event?.data ?? {}
      state.lastEventAt = now
      state.lastEventType = type

      if (type === 'assistant/message') {
        const text = assistantText(event?.data?.message)
        if (text !== '') state.lastAssistantText = text.slice(0, MAX_EXTRACT_CHARS)
      } else if (type === 'session/title') {
        const title = event?.data?.title
        if (typeof title === 'string' && title !== '') state.title = title
      }

      const turn = Number.isInteger(data?.turn) ? data.turn : null
      if (turn === null) return

      if (type === 'turn/end') {
        state.openTurns.delete(turn)
        state.lastTurn = state.lastTurn === null ? turn : Math.max(state.lastTurn, turn)
        notifyTurnEnd(state, data, new Date(now))
        return
      }

      // Any other turn-scoped event means the turn is alive. Creating the
      // entry on first sight also covers a plugin loaded mid-turn.
      const open = state.openTurns.get(turn)
      if (open === undefined) {
        state.openTurns.set(turn, { startedAt: now, lastActivityAt: now })
        state.lastTurn = state.lastTurn === null ? turn : Math.max(state.lastTurn, turn)
      } else {
        open.lastActivityAt = now
      }
    } catch (error) {
      warn(`dsh-muse-notify: session event handler failed: ${String(error)}`)
    }
  }

  function onSessionDisposed(session) {
    try {
      const sessionId = sessionIdOf(session)
      if (sessionId === undefined) return
      const state = tracked.get(sessionId)
      if (state === undefined) return
      const when = new Date()
      for (const [turn, open] of state.openTurns) {
        notifyDetectedEnd(state, turn, open, 'session/disposed', 'session-disposed',
          'session disposed while a turn was still open (no turn/end event)', { disposed: true }, when)
      }
      state.openTurns.clear()
      // A session that only ever ended normally has nothing left to report.
      tracked.delete(sessionId)
    } catch (error) {
      warn(`dsh-muse-notify: session disposed handler failed: ${String(error)}`)
    }
  }

  function agentSessionId(agent) {
    const fromSession = sessionIdOf(agent?.session)
    if (fromSession !== undefined) return fromSession
    if (agent?.id !== undefined && agent?.id !== null) return String(agent.id)
    return undefined
  }

  function onAgentStatus(payload) {
    try {
      const sessionId = agentSessionId(payload?.agent)
      if (sessionId === undefined) return
      const state = tracked.get(sessionId)
      if (state === undefined) return
      state.lastAgentStatus = typeof payload?.status === 'string' ? payload.status : null
      // A running agent is progress even when it emits no session event yet.
      if (payload?.status === 'running') state.lastEventAt = Date.now()
    } catch (error) {
      warn(`dsh-muse-notify: agent status handler failed: ${String(error)}`)
    }
  }

  function onAgentDisposed(payload) {
    try {
      const sessionId = agentSessionId(payload?.agent)
      if (sessionId === undefined) return
      const state = tracked.get(sessionId)
      if (state === undefined) return
      state.lastAgentStatus = 'disposed'
      const when = new Date()
      for (const [turn, open] of state.openTurns) {
        notifyDetectedEnd(state, turn, open, 'agent/disposed', 'agent-disposed',
          'agent disposed while a turn was still open (no turn/end event)', { disposed: true }, when)
      }
      state.openTurns.clear()
    } catch (error) {
      warn(`dsh-muse-notify: agent disposed handler failed: ${String(error)}`)
    }
  }

  /**
   * Internal watchdog: report tracked sessions that stopped or disappeared with
   * an open turn and no turn/end event. Runs only while this plugin is loaded.
   */
  function sweep() {
    const now = Date.now()
    for (const [sessionId, state] of tracked) {
      if (state.openTurns.size === 0) continue
      try {
        let session
        try {
          session = ctx.sessions?.get?.(sessionId)
        } catch {
          session = undefined
        }
        if (session === undefined) {
          if (now - state.lastEventAt < idleGraceMs) continue
          const when = new Date(now)
          for (const [turn, open] of state.openTurns) {
            notifyDetectedEnd(state, turn, open, 'abnormal', 'session-missing',
              'tracked session disappeared from the store with an open turn (no turn/end event)', {}, when)
          }
          state.openTurns.clear()
          continue
        }
        state.session = session

        let agent
        try {
          agent = ctx.agents?.get?.(sessionId)
        } catch {
          agent = undefined
        }
        if (agent === undefined) {
          if (now - state.lastEventAt < idleGraceMs) continue
          const when = new Date(now)
          for (const [turn, open] of state.openTurns) {
            notifyDetectedEnd(state, turn, open, 'abnormal', 'agent-missing',
              'tracked session lost its agent with an open turn (no turn/end event)', {}, when)
          }
          state.openTurns.clear()
          continue
        }

        const status = typeof agent?.status === 'string' ? agent.status : null
        state.lastAgentStatus = status
        const when = new Date(now)
        for (const [turn, open] of state.openTurns) {
          const silentMs = now - Math.max(open.lastActivityAt, state.lastEventAt)
          if (status === 'idle' && now - state.lastEventAt >= idleGraceMs && silentMs >= idleGraceMs) {
            notifyDetectedEnd(state, turn, open, 'abnormal', 'agent-idle',
              'agent went idle with an open turn and emitted no turn/end event', { idleGraceMs }, when)
            state.openTurns.delete(turn)
          } else if (status === 'running' && now - state.lastEventAt >= stallGraceMs && state.lastEventType !== 'tool/call') {
            notifyDetectedEnd(state, turn, open, 'abnormal', 'stalled',
              'turn produced no events for the stall grace window (no turn/end event)', { stallGraceMs }, when)
            state.openTurns.delete(turn)
          }
        }
      } catch (error) {
        warn(`dsh-muse-notify: watchdog failed for ${sessionId}: ${String(error)}`)
      }
    }
  }

  ctx.effect(() => {
    const disposers = [
      ctx.on('session/event', onSessionEvent),
      ctx.on('session/disposed', onSessionDisposed),
      ctx.on('agent/status', onAgentStatus),
      ctx.on('agent/disposed', onAgentDisposed),
    ]
    const timer = setInterval(sweep, sweepIntervalMs)
    if (typeof timer.unref === 'function') timer.unref()
    return () => {
      clearInterval(timer)
      for (const dispose of disposers) {
        try {
          dispose()
        } catch {
          // Ignore teardown races.
        }
      }
    }
  })

  // Best-effort directory creation so the first turn does not race an absent dir.
  void mkdir(directory, { recursive: true }).catch(() => {})
}
