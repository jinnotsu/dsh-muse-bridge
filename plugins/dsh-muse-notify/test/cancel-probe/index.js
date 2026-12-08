/**
 * Test-only probe: cancels the first turn of a headless test session the same
 * way the Web Stop button / loop-guard do (`agent.cancel({kind:'user'})`), so
 * the dsh-muse-notify abnormal-end path can be exercised end to end.
 *
 * Armed only when NOTIFY_CANCEL_PROBE=1. Never install in the web profile.
 */
export const inject = ['sessions', 'agents']

export function apply(ctx) {
  if (process.env.NOTIFY_CANCEL_PROBE !== '1') return
  const parsed = Number.parseInt(process.env.NOTIFY_CANCEL_PROBE_MS ?? '', 10)
  const delayMs = Number.isFinite(parsed) && parsed >= 0 ? parsed : 2500

  ctx.effect(() => {
    let armed = false
    const dispose = ctx.on('session/event', (session, event) => {
      if (armed) return
      if (event?.type !== 'turn/start') return
      armed = true
      const sessionId = String(session?.id ?? '')
      const timer = setTimeout(() => {
        try {
          const agent = ctx.agents.get(sessionId)
          agent?.cancel?.({ kind: 'user' }, { keepInbox: true })
        } catch (error) {
          ctx.logger?.warn?.(`dsh-cancel-probe: ${String(error)}`)
        }
      }, delayMs)
      if (typeof timer.unref === 'function') timer.unref()
    })
    return () => dispose()
  })
}
