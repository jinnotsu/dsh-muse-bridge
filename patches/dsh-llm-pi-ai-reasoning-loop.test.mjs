import assert from 'node:assert/strict'
import { detectReasoningLoop, REASONING_LOOP_CODE, reasoningWindow } from './src/reasoning-loop.ts'
import { bindThinkingToPrefix } from './src/prefix-binding.ts'
import { toStreamChunks } from './src/stream.ts'

const results = []
function pass(name, extra = '') { results.push(`PASS ${name}${extra ? ` (${extra})` : ''}`) }

// 1. A paragraph repeated at the tail is detected.
const paragraph = 'The adapter resolves the model, binds the thinking blocks to the request prefix, and then streams the response through the watchdog. '
const repeated = paragraph.repeat(10)
const hit = detectReasoningLoop(repeated)
assert.ok(hit, 'repeated paragraph must be detected')
assert.ok(hit.period >= 100 && hit.repeats >= 8, JSON.stringify(hit))
pass('detect repeated paragraph', `period=${hit.period} repeats=${hit.repeats} matched=${hit.matched}`)

// 2. A single paragraph is not a loop.
assert.equal(detectReasoningLoop(paragraph), undefined)
pass('single paragraph not flagged')

// 3. Varied prose is not a loop, even when long.
let prose = ''
for (let i = 0; i < 120; i += 1) prose += `Sentence number ${i} explains a different detail about request ${i * 7 + 3} and response ${i * 13 + 5}. `
assert.equal(detectReasoningLoop(prose), undefined)
pass('varied prose not flagged', `${prose.length} chars`)

// 4. A pure short cycle is a loop (period floor keeps 24-char units).
assert.ok(detectReasoningLoop('0123456789abcdefghijklmn'.repeat(80)))
pass('periodic cycle detected')

// 5. Window keeps the tail only.
assert.equal(reasoningWindow('x'.repeat(70000)).length, 65536)
pass('reasoning window capped')

// 6. Unsigned thinking is dropped from replay when the signature cannot be empty.
const assistant = {
  role: 'assistant',
  api: 'anthropic-messages',
  provider: 'opencode-go',
  model: 'opencode-go/deepseek-v4.1-flash',
  timestamp: 0,
  stopReason: 'stop',
  usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
  content: [
    { type: 'thinking', thinking: 'plan', thinkingSignature: '' },
    { type: 'text', text: 'answer' },
  ],
}
function bind(allowEmptySignature, message = assistant) {
  let omitted = 0
  const bound = bindThinkingToPrefix(
    { systemPrompt: 'sys', messages: [message] },
    'anthropic-messages',
    new Map(),
    false,
    allowEmptySignature,
    count => { omitted = count },
  )
  return { messages: bound.context.messages, omitted }
}
const dropped = bind(false)
assert.equal(dropped.messages[0].content.length, 1)
assert.equal(dropped.messages[0].content[0].type, 'text')
assert.equal(dropped.omitted, 1)
pass('unsigned thinking dropped without allowEmptySignature')

// 7. The same history is preserved when the model allows an empty signature.
const kept = bind(true)
assert.equal(kept.messages[0].content.length, 2)
assert.equal(kept.messages[0].content[0].type, 'thinking')
assert.equal(kept.omitted, 0)
pass('unsigned thinking kept with allowEmptySignature')

// 8. Signed thinking still loses its binding when the prefix changed.
const signedAssistant = { ...assistant, content: [{ type: 'thinking', thinking: 'plan', thinkingSignature: 'sig-abc' }, { type: 'text', text: 'answer' }] }
const stale = bind(true, signedAssistant)
assert.equal(stale.messages[0].content.length, 1)
pass('stale signed thinking dropped')

// 9. The stream guard stops a repeating reasoning stream with REASONING_LOOP.
async function runStream(deltas) {
  const events = (function* () {
    for (const delta of deltas) yield { type: 'thinking_delta', contentIndex: 0, delta }
  })()
  const out = []
  try {
    for await (const chunk of toStreamChunks(events, 1000000, new AbortController().signal, 'opencode-go/deepseek-v4.1-flash', undefined)) out.push(chunk)
    return { out, error: undefined }
  } catch (error) {
    return { out, error }
  }
}
const looped = await runStream(Array.from({ length: 40 }, () => paragraph))
assert.ok(looped.error, 'stream must fail on a repeating reasoning tail')
assert.equal(looped.error.code, REASONING_LOOP_CODE)
assert.match(looped.error.message, /repeated its reasoning without progress/)
assert.match(looped.error.message, /Retry the turn/)
pass('stream stopped with REASONING_LOOP', `${looped.out.length} deltas emitted`)

// 10. Long, varied reasoning still streams to completion without a false positive.
const benign = Array.from({ length: 100 }, (_, i) => `Step ${i}: consider alternative ${i * 31 + 7} with weight ${(i / 7).toFixed(3)} and reject it for reason ${i * 17 + 11}. `)
const completed = await runStream(benign)
// The synthetic event list has no terminal done event, so the stream ends closed;
// what matters is that it was not aborted as a reasoning loop.
assert.notEqual(completed.error?.code, REASONING_LOOP_CODE)
assert.equal(completed.out.length, benign.length)
pass('long varied reasoning not flagged', `${benign.join('').length} chars, ended ${completed.error?.code ?? 'cleanly'}`)

// 11. The shipped bundle exposes the same detector behaviour.
const lib = await import('/home/jin/.local/share/dsh-node/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/dsh-llm-pi-ai/lib/index.js')
assert.equal(typeof lib.detectReasoningLoop, 'function')
assert.equal(lib.REASONING_LOOP_CODE, 'REASONING_LOOP')
const libHit = lib.detectReasoningLoop(repeated)
assert.ok(libHit && libHit.period === hit.period && libHit.repeats === hit.repeats, JSON.stringify(libHit))
assert.equal(lib.detectReasoningLoop(prose), undefined)
pass('bundle detector matches source', `period=${libHit.period} repeats=${libHit.repeats}`)

console.log(results.join('\n'))
console.log(`\n${results.length} checks passed`)
