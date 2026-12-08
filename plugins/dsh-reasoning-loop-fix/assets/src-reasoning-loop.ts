/**
 * Detection of a model that repeats its reasoning without progress.
 *
 * A stalled reasoning stream can keep emitting the same paragraph forever: the
 * provider never sends a terminal event, so the idle watchdog never fires and
 * the turn never ends. This module recognizes the shape of that failure — a
 * long, exactly periodic tail — without reacting to ordinary reasoning, which
 * repeats short connective phrases but not hundreds of characters verbatim.
 *
 * @module dsh-llm-pi-ai/reasoning-loop
 */

/** Failure code raised when a reasoning stream repeats itself without progress. */
export const REASONING_LOOP_CODE = 'REASONING_LOOP'

/** Shortest exactly repeated tail, in characters, that counts as a loop. */
const MIN_REPEATED_CHARS = 600

/** Shortest repetition unit considered, in characters. */
const MIN_PERIOD = 24

/** Longest repetition unit considered, in characters. */
const MAX_PERIOD = 8192

/** Longest suffix of reasoning retained for detection. */
const DETECTION_WINDOW = 65536

/** Consecutive copies required for a short unit. */
const SHORT_UNIT_REPEATS = 8

/** Consecutive copies required for a long unit. */
const LONG_UNIT_REPEATS = 3

/** Smallest unit length that uses {@link LONG_UNIT_REPEATS} instead of {@link SHORT_UNIT_REPEATS}. */
const LONG_UNIT_MIN_PERIOD = 256

/** One detected reasoning repetition. */
export interface ReasoningLoopHit {
  /** Length in characters of the repeated unit. */
  readonly period: number
  /** How many consecutive copies of the unit end the streamed reasoning. */
  readonly repeats: number
  /** Characters matched against the shifted copy of the text. */
  readonly matched: number
}

/**
 * Retain the detection-relevant suffix of accumulated reasoning.
 * @param text - accumulated reasoning for one content block.
 * @returns the text itself, or its last {@link DETECTION_WINDOW} characters.
 */
export function reasoningWindow(text: string): string {
  return text.length > DETECTION_WINDOW ? text.slice(-DETECTION_WINDOW) : text
}

/**
 * Detect an exactly periodic tail in streamed reasoning.
 *
 * The check reports only verbatim repetition: `repeats` counts consecutive
 * copies of the same `period`-character unit ending at the tail. Ordinary
 * prose repeats words and short phrases, so a hit needs either eight
 * consecutive copies of a unit at least 24 characters long, or three copies of
 * one at least 256 characters long, and at least 600 characters of exact
 * overlap in both cases.
 *
 * @param text - accumulated reasoning for one content block.
 * @returns the detected repetition, or undefined for text with no periodic tail.
 */
export function detectReasoningLoop(text: string): ReasoningLoopHit | undefined {
  const window = reasoningWindow(text)
  const length = window.length
  const maxPeriod = Math.min(MAX_PERIOD, Math.floor(length / 3))
  for (let period = MIN_PERIOD; period <= maxPeriod; period += 1) {
    // A repeated tail must end with the same character as the copy before it.
    if (window.charCodeAt(length - 1) !== window.charCodeAt(length - 1 - period)) continue
    let matched = 0
    for (
      let index = length - 1;
      index >= period && window.charCodeAt(index) === window.charCodeAt(index - period);
      index -= 1
    ) {
      matched += 1
    }
    if (matched < MIN_REPEATED_CHARS) continue
    const repeats = Math.floor(matched / period) + 1
    if (repeats >= SHORT_UNIT_REPEATS || (period >= LONG_UNIT_MIN_PERIOD && repeats >= LONG_UNIT_REPEATS)) {
      return { period, repeats, matched }
    }
  }
  return undefined
}
