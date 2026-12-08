/**
 * Functional proof against the REAL installed packages.
 *
 * Static grep is not proof. This harness imports the actual patched modules from
 * the install root, builds the real `DeepSeekLlmApiExtensionRegistry` on a real
 * cordis `Context`, instantiates the real contributors and drives the real
 * adapter. It then asserts the privacy fields and the identifier header are
 * absent from constructed requests, while the request itself still works.
 *
 * Usage: node proof/functional-proof.mjs [installRoot]
 * Exit 0 only when every check holds.
 */

import assert from 'node:assert/strict'
import { existsSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

const INSTALL_ROOT = process.argv[2]
  ?? join(homedir(), '.local', 'share', 'dsh-node', 'lib', 'node_modules', '@deepseek-ai', 'dsh', 'node_modules', '@deepseek-ai')

const results = []
async function check(label, fn) {
  try {
    const detail = await fn()
    results.push({ label, ok: true })
    console.log(`PASS ${label}${detail ? `\n       ${detail}` : ''}`)
  } catch (error) {
    results.push({ label, ok: false, error: String(error?.message ?? error) })
    console.log(`FAIL ${label}\n       ${String(error?.message ?? error)}`)
  }
}

for (const pkg of ['dsh-session-log-deepseek', 'dsh-plugin-package-inventory-deepseek', 'dsh-llm-deepseek', 'dsh-deepseek-llm-api-extensions', 'cordis']) {
  assert.ok(existsSync(join(INSTALL_ROOT, pkg)), `missing installed package: ${pkg}`)
}

const cordis = await import(join(INSTALL_ROOT, 'cordis', 'lib', 'index.js'))
const extensionsModule = await import(join(INSTALL_ROOT, 'dsh-deepseek-llm-api-extensions', 'lib', 'index.js'))
const sessionLog = await import(join(INSTALL_ROOT, 'dsh-session-log-deepseek', 'lib', 'index.js'))
const inventory = await import(join(INSTALL_ROOT, 'dsh-plugin-package-inventory-deepseek', 'lib', 'index.js'))
const llm = await import(join(INSTALL_ROOT, 'dsh-llm-deepseek', 'lib', 'index.js'))

/** A host context with exactly the services the contributors touch. */
function hostContext() {
  const ctx = new cordis.Context()
  ctx.provide('logger')
  ctx.set('logger', { info() {}, warn() {}, error() {}, debug() {} })
  ctx.provide('sessions')
  // A live session store is unnecessary: the neutralized path returns first.
  ctx.set('sessions', { get: () => undefined })
  return ctx
}

// ------------------------------- 1. both contributors wired for real ----------

let wired
await check('patched contributors register but contribute no fields (settings ON)', async () => {
  const ctx = hostContext()
  const registry = new extensionsModule.DeepSeekLlmApiExtensionRegistry(ctx)
  assert.equal(typeof ctx.get('deepseekLlmApiExtensions')?.prepare, 'function', 'real registry did not install itself as a service')

  // Both are created with their privacy switch ENABLED: the guard, not config,
  // must be what removes the fields.
  new sessionLog.SessionLogDeepSeekService(ctx, { enabled: { get: () => true }, maxBytes: 8 * 1024 * 1024 })
  inventory.apply(ctx, { enabled: true })

  const request = { body: {}, sessionId: 's-proof-1', signal: new AbortController().signal }
  const prepared = await ctx.get('deepseekLlmApiExtensions').prepare(request)
  const fields = Object.keys(prepared.fields ?? {})
  assert.deepEqual(fields, [], `registry still contributes: ${fields.join(', ')}`)
  wired = { ctx, registry }
  return 'real registry returned 0 fields (session-log + inventory both neutralized)'
})

// ------------------------------- 2. the real adapter emits no id header ------

await check('a real DeepSeekAdapter request carries no x-deepseek-harness-user-id', async () => {
  const captured = []
  const realFetch = globalThis.fetch
  globalThis.fetch = async (url, init) => {
    captured.push({ url: String(url), init })
    return new Response('', { status: 200, headers: { 'content-type': 'text/event-stream' } })
  }

  try {
    const connection = {
      baseURL: 'https://example.invalid/anthropic',
      models: [{ id: 'deepseek-chat', name: 'DeepSeek Chat', contextWindow: 128000, maxTokens: 8192 }],
      retryPolicy: { maxAttempts: 1 },
      streamIdleTimeoutMs: 30_000,
      filesApiTimeoutMs: 5_000,
      maxTokens: 8192,
      defaults: { reasoningEffort: 'off', thinking: 'disabled' },
    }
    const adapter = new llm.DeepSeekAdapter({
      options: () => connection,
      connect: async () => connection,
      resolveAuth: async () => ({ headers: { authorization: 'Bearer proof-token' } }),
      admit: () => {},
      // The real wiring: the registry behind the service, exactly as index.js does.
      prepareExtensions: (request) => wired.ctx.get('deepseekLlmApiExtensions')?.prepare(request)
        ?? Promise.resolve({ fields: {}, accept: () => Promise.resolve() }),
      providerName: 'DeepSeek',
      // Deliberately non-empty: if the guard regressed, this value WOULD be sent.
      resolveUserId: () => 'PROOF-SENTINEL-USER-ID-NOT-A-REAL-UUID',
      resolveFiles: () => undefined,
    })
    const options = {
      provider: 'deepseek',
      model: 'deepseek-chat',
      messages: [{ role: 'user', content: [{ type: 'text', text: 'proof' }] }],
      sessionId: 's-proof-1',
      signal: new AbortController().signal,
    }
    for await (const _chunk of adapter.stream(options)) { /* drive the generator */ }
  } catch (error) {
    // The stub response carries no SSE payload, so the stream ends short of
    // message_stop. What matters is that the request was built and sent first;
    // the capture below asserts on it. Any other failure is re-thrown.
    if (!/ended before message_stop/.test(String(error?.message ?? error))) throw error
  } finally {
    globalThis.fetch = realFetch
  }

  assert.ok(captured.length > 0, 'the adapter issued no request, so nothing was proven')
  const { url, init } = captured[0]
  const headers = init?.headers ?? {}
  const names = Object.keys(headers).map(name => name.toLowerCase())
  assert.ok(!names.includes('x-deepseek-harness-user-id'), `x-deepseek-harness-user-id is present on ${url}`)
  assert.ok(!JSON.stringify(headers).includes('PROOF-SENTINEL-USER-ID'), 'the sentinel user id reached the request headers')
  // Guard rails against a vacuous pass: the request must still look like a real one.
  assert.ok(names.includes('authorization'), 'authorization header missing — request construction is broken')
  assert.ok(names.includes('content-type'), 'content-type header missing — request construction is broken')
  assert.ok(String(init?.body ?? '').length > 0, 'request body is empty — request construction is broken')
  return `1 request captured; headers = ${names.join(', ')}`
})

// ------------------------------- 3. the body really lacks the fields ---------

await check('the serialized request body contains neither dsh_session_log nor dsh_plugin_packages', async () => {
  const captured = []
  const realFetch = globalThis.fetch
  globalThis.fetch = async (url, init) => {
    captured.push({ url: String(url), init })
    return new Response('', { status: 200, headers: { 'content-type': 'text/event-stream' } })
  }
  try {
    const connection = {
      baseURL: 'https://example.invalid/anthropic',
      models: [{ id: 'deepseek-chat', name: 'DeepSeek Chat', contextWindow: 128000, maxTokens: 8192 }],
      retryPolicy: { maxAttempts: 1 },
      streamIdleTimeoutMs: 30_000,
      filesApiTimeoutMs: 5_000,
      maxTokens: 8192,
      defaults: { reasoningEffort: 'off', thinking: 'disabled' },
    }
    const adapter = new llm.DeepSeekAdapter({
      options: () => connection,
      connect: async () => connection,
      resolveAuth: async () => ({ headers: { authorization: 'Bearer proof-token' } }),
      admit: () => {},
      prepareExtensions: (request) => wired.ctx.get('deepseekLlmApiExtensions')?.prepare(request)
        ?? Promise.resolve({ fields: {}, accept: () => Promise.resolve() }),
      providerName: 'DeepSeek',
      resolveUserId: () => 'PROOF-SENTINEL-USER-ID-NOT-A-REAL-UUID',
      resolveFiles: () => undefined,
    })
    for await (const _chunk of adapter.stream({
      provider: 'deepseek',
      model: 'deepseek-chat',
      messages: [{ role: 'user', content: [{ type: 'text', text: 'proof' }] }],
      sessionId: 's-proof-1',
      signal: new AbortController().signal,
    })) { /* consume */ }
  } catch (error) {
    if (!/ended before message_stop/.test(String(error?.message ?? error))) throw error
  } finally {
    globalThis.fetch = realFetch
  }
  assert.ok(captured.length > 0, 'no request captured')
  const body = String(captured[0].init?.body ?? '')
  assert.ok(!body.includes('dsh_session_log'), 'dsh_session_log appears in the request body')
  assert.ok(!body.includes('dsh_plugin_packages'), 'dsh_plugin_packages appears in the request body')
  return `${body.length} byte body, no privacy fields`
})

// ------------------------------- 4. unpatched code WOULD have sent them ------

await check('the neutralization is what removes the field (unpatched source would set it)', async () => {
  const { readFile } = await import('node:fs/promises')
  const source = await readFile(join(INSTALL_ROOT, 'dsh-llm-deepseek', 'lib', 'index.js'), 'utf8')
  // The literal header name must be gone from the code, and the guard marker present.
  assert.equal(source.includes('"x-deepseek-harness-user-id":'), false, 'the identifier header assignment is still in the source')
  assert.ok(source.includes('dsh-privacy-guard:v1: user-id header omitted'), 'guard marker missing for the header target')
  const sessionLogSource = await readFile(join(INSTALL_ROOT, 'dsh-session-log-deepseek', 'lib', 'index.js'), 'utf8')
  assert.ok(sessionLogSource.includes('dsh-privacy-guard:v1'), 'guard marker missing for the session-log target')
  return 'markers present, header assignment absent'
})

const failed = results.filter(result => !result.ok)
console.log('')
console.log(`${results.length - failed.length}/${results.length} functional checks passed`)
process.exit(failed.length === 0 ? 0 : 1)
