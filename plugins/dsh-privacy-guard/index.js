/**
 * dsh-privacy-guard — keep the DSH 0.2.2-rc.5 privacy neutralization alive.
 *
 * The three mechanisms this bundle neutralizes live inside *installed*
 * `@deepseek-ai/*` packages, so every DSH upgrade restores the original code.
 * This entry runs the on-disk guard once per Host start:
 *
 *   inspect the three targets for the guard marker → if absent, stage the exact
 *   textual edit, re-validate uniqueness, rename it into place → write
 *   `~/DSH/muse-bridge/privacy-fix-plugin-status.json`
 *
 * A plugin cannot patch a module the current process already imported (sibling
 * imports run concurrently in one boot batch), so the on-disk fix takes effect
 * on the next start. The status file reports `restartRequired` instead of
 * pretending otherwise. The parts that can take effect immediately — disabling
 * the session-log row, the plugin inventory row and the OTel telemetry row in
 * the web profile overlay — are durable through configuration, and the guard
 * audits them read-only so drift is visible.
 *
 * The run is fail-safe: a missing or duplicated needle means upstream changed,
 * and the guard reports `failed` without writing anything. `runGuard()` is
 * exported for offline verification against scratch copies.
 */

import { join } from 'node:path'
import { providedKeys, resolveSettings } from './env.js'
import {
  DEFAULT_INSTALL_ROOT,
  DEFAULT_PROFILE_PATCH,
  DEFAULT_STATUS_PATH,
  PLUGIN_NAME,
  PLUGIN_VERSION,
  inspectInstall,
  inspectProfilePatch,
  runGuard,
} from './guard.js'

export { runGuard } from './guard.js'

/**
 * Self-contained: the guard only reads and writes files, so it needs no Host
 * service. No `inject` keeps it independent of the loader and of the packages it
 * audits, which is exactly what lets it run even when those packages are broken.
 */
export const name = 'privacy-guard'

function safeLogger(ctx) {
  return {
    info: (message) => {
      try { ctx.logger?.info?.(message) } catch { /* logging must never break boot */ }
    },
    warn: (message) => {
      try { ctx.logger?.warn?.(message) } catch { /* logging must never break boot */ }
    },
    error: (message) => {
      try { ctx.logger?.error?.(message) } catch { /* logging must never break boot */ }
    },
  }
}

/**
 * Normalize the configured paths.
 *
 * Precedence per path: a real environment variable > the selected `.env` > the
 * row config > the built-in default.
 *
 * Only two of the three paths have a contract variable: the status file follows
 * `DSH_BRIDGE_HOME` and the profile overlay follows `DSH_WEB_PROFILE_DIR`. When
 * either env layer sets those, it wins over the row config; otherwise the
 * explicit row config is honored, and with neither the resolved default (which
 * is today's path) applies. The install root has no contract variable — it is
 * the Node install prefix — so a non-standard layout uses the row config.
 */
export function optionsFor(config, options = {}) {
  const pick = (value) => (typeof value === 'string' && value.trim() !== '' ? value.trim() : undefined)
  const settings = resolveSettings(options)
  const provided = providedKeys(options)
  return {
    installRoot: pick(config?.installRoot) ?? DEFAULT_INSTALL_ROOT,
    profilePatch: provided.has('DSH_WEB_PROFILE_DIR') || provided.has('DSH_PROFILE_HOME')
      ? join(settings.webProfileDir, 'cordis.patch.yml')
      : pick(config?.profilePatch) ?? DEFAULT_PROFILE_PATCH,
    statusPath: provided.has('DSH_BRIDGE_HOME')
      ? join(settings.bridgeHome, 'privacy-fix-plugin-status.json')
      : pick(config?.statusPath) ?? DEFAULT_STATUS_PATH,
  }
}

/**
 * Run the guard once, after the Host reports a successful start.
 *
 * `appReady` keeps the file work off the boot-critical path and avoids racing
 * the module loader. When the service is absent (embedded or test host) the
 * guard runs immediately.
 */
export function apply(ctx, config) {
  const logger = safeLogger(ctx)
  const options = { ...optionsFor(config), logger }

  const run = async (trigger) => {
    try {
      logger.info(`dsh-privacy-guard ${PLUGIN_VERSION}: guard start (${trigger}) for ${options.installRoot}`)
      const status = await runGuard({ ...options, trigger })
      if (status.state === 'failed') {
        logger.error(`dsh-privacy-guard: guard failed — ${status.reason}; see ${status.statusPath ?? options.statusPath}`)
      } else if (status.restartRequired === true) {
        logger.warn(`dsh-privacy-guard: ${status.state}; a restart is required for the running process`)
      }
    } catch (error) {
      // runGuard records its own failures; this is the last resort.
      logger.error(`dsh-privacy-guard: guard crashed — ${String(error?.stack ?? error)}`)
    }
  }

  let ready
  try {
    ready = ctx.get('appReady')
  } catch {
    ready = undefined
  }
  if (ready !== undefined && typeof ready.onReady === 'function') {
    try {
      // Register as a fiber effect so unloading the bundle cancels a pending listener.
      ctx.effect(() => {
        const dispose = ready.onReady(() => { void run('appReady') })
        return typeof dispose === 'function' ? dispose : undefined
      })
      return
    } catch (error) {
      logger.warn(`dsh-privacy-guard: appReady.onReady unavailable (${String(error?.message ?? error)}); running immediately`)
    }
  }
  void run('apply')
}

/** Exposed for the plugin detail page and offline verification. */
export const metadata = {
  name: PLUGIN_NAME,
  version: PLUGIN_VERSION,
  defaultInstallRoot: DEFAULT_INSTALL_ROOT,
  defaultProfilePatch: DEFAULT_PROFILE_PATCH,
  defaultStatusPath: DEFAULT_STATUS_PATH,
  inspectInstall,
  inspectProfilePatch,
}
