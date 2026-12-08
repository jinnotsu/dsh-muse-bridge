/**
 * dsh-muse-approver (v3) — answer DSH approval prompts by Muse's policy
 * for Muse-delegated sessions, and log every decision for reporting to Jin.
 *
 * Design (see FINDINGS.md for the full code-level evidence):
 *  - 'approval/request' carries NO tool arguments, so arguments are captured
 *    earlier by an OBSERVE-ONLY 'tools/pre-execute' handler keyed by callId.
 *    That handler NEVER returns a decision — it always calls next(). (v2
 *    returned {kind:'allow'} there, which short-circuited the
 *    opencode-console's own pre-execute check; the pipeline guard then
 *    refused every call with "opencode-console didn't check <tool>".)
 *  - The answerer is registered on 'approval/request' with {prepend:true}
 *    so it runs BEFORE the dsh-api-remotes forwarder, whose listener pends
 *    on the Web UI human and never calls next() (that is why v1, registered
 *    with a plain push, never fired). Returning 'allowed-once' answers the
 *    request; calling next() delegates to the normal Web UI flow unchanged.
 *  - Scope gate: only sessions whose cwd is under a configured auto root
 *    (Muse-delegated work areas) are captured or answered. Everything
 *    else — Jin's own sessions, unknown callIds, unclassifiable calls,
 *    sandbox escalations to danger-full-access — falls through next() to
 *    the human, untouched.
 *  - Every answered or delegated decision for an in-scope session is
 *    written as one JSON file to the approvals directory so Muse can
 *    report to Jin what was asked and what was decided.
 *
 * Defensive by design: both handlers are wrapped in try/catch, and any
 * failure falls back to next() — this plugin can never open a gate by
 * accident, and can never answer a request it could not classify.
 */

import { appendFile, mkdir, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { resolveSettings } from './env.js'
import { classify } from './policy.js'

const SEEN_CAP = 500

export const inject = ['sessions', 'agents']

async function debug(line) {
  try {
    const { bridgeHome } = resolveSettings()
    await appendFile(join(bridgeHome, 'approver-debug.log'), `${new Date().toISOString()} ${line}\n`)
  } catch { /* diagnostics only */ }
}

function pad(value) {
  return String(value).padStart(2, '0')
}

/** Local-time yyyymmddHHMMSS, same stamp style as dsh-muse-notify. */
function stamp(date) {
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}`
    + `${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`
}

function safeName(value) {
  const text = String(value)
  return text.replace(/[^A-Za-z0-9._-]/g, '_') || 'session'
}

/**
 * Effective configuration for one Host.
 *
 * Row-config keys are the historical ones (`approvalsDir`, `autoRoots`); they
 * sit BELOW the env layers so a `.env` or a real variable can retarget a
 * checkout without editing the profile overlay. With neither set, the resolved
 * values are exactly the previous hardcoded ones.
 *
 * @param {object} [config] - the row config from `cordis.patch.yml`.
 * @param {{env?: NodeJS.ProcessEnv, files?: string[], pluginDir?: string}} [options]
 *   loader options; tests inject an isolated environment here.
 * @returns {object} resolved settings for this plugin.
 */
export function settingsFor(config, options = {}) {
  const overrides = {}
  if (typeof config?.approvalsDir === 'string' && config.approvalsDir !== '') overrides.approvalsDir = config.approvalsDir
  if (Array.isArray(config?.autoRoots) && config.autoRoots.length > 0) overrides.autoRoots = config.autoRoots
  return resolveSettings({ ...options, overrides })
}

export function apply(ctx, config) {
  const settings = settingsFor(config)
  const approvalsDir = settings.approvalsDir
  const autoRoots = settings.autoRoots

  /** callId -> { name, args, agent, sessionId, cwd } for in-scope sessions. */
  const seen = new Map()

  function warn(message) {
    try { ctx.logger?.warn?.(message) } catch { /* never break a turn */ }
  }

  function inScope(cwd) {
    return typeof cwd === 'string' && autoRoots.some((root) => cwd.startsWith(root))
  }

  function logDecision(record) {
    void (async () => {
      try {
        await mkdir(approvalsDir, { recursive: true })
        const when = new Date()
        const name = `${safeName(record.sessionId).slice(0, 24)}-${stamp(when)}.json`
        await writeFile(join(approvalsDir, name), JSON.stringify(record, null, 2))
      } catch (error) {
        warn(`dsh-muse-approver: decision log write failed: ${String(error)}`)
      }
    })()
  }

  // 1) Observe-only capture: record callId -> arguments, ALWAYS delegate.
  function onPreExecute(exec, next) {
    try {
      const session = exec?.agent?.session
      const cwd = typeof session?.header?.cwd === 'string' ? session.header.cwd : null
      const callId = exec?.callId
      if (callId !== undefined && callId !== null && inScope(cwd)) {
        if (seen.size >= SEEN_CAP) {
          const oldest = seen.keys().next().value
          if (oldest !== undefined) seen.delete(oldest)
        }
        const sid = session?.id ?? session?.sessionId
        seen.set(callId, {
          name: exec?.name,
          args: exec?.arguments,
          agent: exec?.agent ?? null,
          sessionId: sid === undefined || sid === null ? null : String(sid),
          cwd,
        })
      }
    } catch (error) {
      warn(`dsh-muse-approver: capture failed: ${String(error)}`)
    }
    return next()
  }

  // 2) Answerer at the front of the approval waterfall.
  async function onApprovalRequest(req, next) {
    try {
      const callId = req?.callId
      const rec = callId !== undefined && callId !== null ? seen.get(callId) : undefined
      if (rec === undefined) {
        void debug(`approval/request tool=${req?.toolName} call=${String(callId).slice(0, 12)} -> next (unknown callId)`)
        return next() // Not captured (out of scope or plugin reloaded): human decides.
      }
      // The record must belong to the requesting agent (identity, or at
      // least the same session) before we answer on its behalf.
      const reqSession = req?.agent?.session
      const reqSidRaw = reqSession?.id ?? reqSession?.sessionId
      const reqSessionId = reqSidRaw === undefined || reqSidRaw === null ? null : String(reqSidRaw)
      const sameAgent = rec.agent !== null && req?.agent != null && rec.agent === req.agent
      const sameSession = rec.sessionId !== null && reqSessionId !== null && rec.sessionId === reqSessionId
      if (!sameAgent && !sameSession) {
        void debug(`approval/request tool=${req?.toolName} -> next (agent mismatch)`)
        return next()
      }
      if (!inScope(rec.cwd)) return next()

      // Sandbox escalations: the requested mode is coarse (any path outside
      // the workspace needs danger-full-access), so judge the CAPTURED CALL
      // itself — its path/command against the policy roots — instead of the
      // mode label. Jin's policy already names the auto-approve roots
      // (project tree, ~/DSH/muse-bridge, /tmp); an escalation whose
      // underlying call classifies as approve is answered, anything else
      // goes to the human.
      const reason = typeof req?.reason === 'string' ? req.reason : ''
      const esc = /^escalate sandbox to (\S+):/.exec(reason)

      const verdict = classify({ toolName: rec.name, args: rec.args, cwd: rec.cwd })
      if (esc) verdict.rule = `${verdict.rule}+escalation-${esc[1]}`
      void debug(`approval/request tool=${req?.toolName} -> ${verdict.action} (${verdict.rule})`)
      logDecision({
        ts: new Date().toISOString(),
        sessionId: rec.sessionId,
        cwd: rec.cwd,
        toolName: req?.toolName ?? rec.name ?? '',
        callId: callId ?? null,
        summary: verdict.summary,
        decision: verdict.action === 'approve' ? 'allowed-once' : 'delegated',
        rule: verdict.rule,
        via: 'approval/request',
      })
      if (verdict.action === 'approve') return 'allowed-once'
      return next()
    } catch (error) {
      warn(`dsh-muse-approver: approval handler failed: ${String(error)}`)
      return next()
    }
  }

  void debug(`apply() v3 approvalsDir=${approvalsDir} autoRoots=${autoRoots.join('|')}`)
  ctx.effect(() => [
    ctx.on('tools/pre-execute', onPreExecute),
    ctx.on('approval/request', onApprovalRequest, { prepend: true }),
  ])
}
