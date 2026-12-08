/**
 * dsh-reasoning-loop-fix — keep the pi-ai reasoning-loop fix across upgrades.
 *
 * The fix for the infinite Thinking/Reasoning loop of
 * `opencode-go/deepseek-v4.1-flash` lives in the installed
 * `@deepseek-ai/dsh-llm-pi-ai` package, so any DSH upgrade overwrites it. This
 * bundle runs the on-disk guard once per Host start:
 *
 *   inspect the fix markers → if absent, stage + `git apply --check` + apply +
 *   verify markers + run the saved tests → swap the verified copy in → write
 *   `~/DSH/muse-bridge/reasoning-fix-plugin-status.json`
 *
 * Mechanism evidence: docs/load-order-evidence.md. The short version is that a
 * plugin cannot patch the module the current process already imported (sibling
 * imports run concurrently in one boot batch), so the durable fix is on disk
 * and takes effect on the next start. The status file says `restartRequired`
 * instead of pretending otherwise.
 *
 * The run is fail-safe: any problem leaves the package untouched and writes a
 * `failed` status with the exact reason, so the failure is visible outside DSH.
 * `runGuard()` is exported for offline verification against scratch copies.
 */

import { existsSync } from 'node:fs'
import { join } from 'node:path'
import { providedKeys, resolveSettings } from './env.js'
import { DEFAULT_PACKAGE_DIR, PLUGIN_NAME, PLUGIN_VERSION, inspectPackage, resolvePackageDirFromResolution, runGuard } from './guard.js'

export { runGuard } from './guard.js'

/**
 * The plugin is self-contained: it reads and writes files, so it needs no Host
 * service. Declaring no `inject` keeps it independent of `pluginPackages`,
 * which is only used opportunistically to find the package directory.
 */
export const name = 'reasoning-loop-fix'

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
 * Resolve the package directory. Precedence:
 *   1. the configured path, when it exists;
 *   2. the runtime resolution table entry (evidence §5), when it exists;
 *   3. the configured path again, so a missing target is reported loudly
 *      instead of silently guarding a different package;
 *   4. the documented install path.
 * The existence tests keep a stale row config from turning a real upgrade into
 * a permanent failure, while never redirecting an explicit scratch path.
 */
export function packageDirFor(ctx, config) {
  const configured = typeof config?.packageDir === 'string' ? config.packageDir.trim() : ''
  let resolved
  try {
    resolved = resolvePackageDirFromResolution(ctx.get('pluginPackages')?.resolution)
  } catch {
    resolved = undefined
  }
  if (configured !== '' && existsSync(configured)) return configured
  if (typeof resolved === 'string' && resolved !== '' && existsSync(resolved)) return resolved
  if (configured !== '') return configured
  return DEFAULT_PACKAGE_DIR
}

/**
 * Effective status-file path for one Host.
 *
 * The status file follows `DSH_BRIDGE_HOME`: when an environment layer (a real
 * variable or the selected `.env`) sets it, that wins over the row config;
 * otherwise the row config is honored, and with neither the resolved default
 * (today's path) applies.
 *
 * @param {object} [config] - the row config from `cordis.patch.yml`.
 * @param {{env?: NodeJS.ProcessEnv, files?: string[], pluginDir?: string}} [options]
 *   loader options; tests inject an isolated environment here.
 * @returns {string|undefined} the status file path, or undefined for the default.
 */
export function statusPathFor(config, options = {}) {
  const configured = typeof config?.statusPath === 'string' && config.statusPath.trim() !== ''
    ? config.statusPath.trim()
    : undefined
  if (providedKeys(options).has('DSH_BRIDGE_HOME')) {
    return join(resolveSettings(options).bridgeHome, 'reasoning-fix-plugin-status.json')
  }
  return configured
}

/**
 * Run the guard once, after the Host reports a successful start.
 *
 * Running at `apply` time would be equally effective for the on-disk patch (the
 * fix only ever applies to the next process), but `appReady` keeps the file
 * work off the boot-critical path and avoids racing the module loader. When the
 * service is absent (an embedded or test host) the guard runs immediately.
 */
export function apply(ctx, config) {
  const logger = safeLogger(ctx)
  const packageDir = packageDirFor(ctx, config)
  const statusPath = statusPathFor(config)
  const options = {
    packageDir,
    patchPath: config?.patchPath,
    statusPath,
    testPath: config?.testPath,
    depsDir: config?.depsDir,
    verifyWhenPresent: config?.verifyWhenPresent,
    requireTests: config?.requireTests,
    logger,
  }

  const run = async (trigger) => {
    try {
      logger.info(`dsh-reasoning-loop-fix ${PLUGIN_VERSION}: guard start (${trigger}) for ${packageDir}`)
      const status = await runGuard(options)
      if (status.state === 'failed') {
        logger.error(`dsh-reasoning-loop-fix: guard failed — ${status.reason}; see ${status.statusPath ?? config?.statusPath}`)
      } else if (status.restartRequired === true) {
        logger.warn(`dsh-reasoning-loop-fix: ${status.state}; a restart is required for the running process to load the fix`)
      }
    } catch (error) {
      // runGuard already records its own failures; this is the last resort.
      logger.error(`dsh-reasoning-loop-fix: guard crashed — ${String(error?.stack ?? error)}`)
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
      // Register the guard as a fiber effect so unloading the bundle also
      // cancels a still-pending appReady listener.
      ctx.effect(() => {
        const dispose = ready.onReady(() => { void run('appReady') })
        return typeof dispose === 'function' ? dispose : undefined
      })
      return
    } catch (error) {
      logger.warn(`dsh-reasoning-loop-fix: appReady.onReady unavailable (${String(error?.message ?? error)}); running immediately`)
    }
  }
  void run('apply')
}

/** Exposed for the plugin detail page and tests. */
export const metadata = {
  name: PLUGIN_NAME,
  version: PLUGIN_VERSION,
  defaultPackageDir: DEFAULT_PACKAGE_DIR,
  inspectPackage,
}
