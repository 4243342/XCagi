import type { NativeContextCapacity } from '@/api/agentRuns'

function positiveCount(value: number | null) {
  return value !== null && Number.isSafeInteger(value) && value > 0 ? value : null
}

// Task history can outlive the API version that wrote it. A missing measurement
// must not turn into zero or prevent the rest of the task from rendering.
export function nativeContextObservation(raw?: NativeContextCapacity) {
  if (raw?.scope !== 'last_execution_request' || raw.unit !== 'tokens'
    || typeof raw.request_id !== 'string' || !raw.request_id.trim()) return null

  const bound = typeof raw.route_identity === 'string' && /^[0-9a-f]{64}$/.test(raw.route_identity)
  const window = bound ? positiveCount(raw.window_capacity) : null
  const compact = positiveCount(raw.auto_compact_at)
  const time = raw.observed_at
  const input = raw.recent_input
  const measured = bound && raw.status === 'observed' && raw.usage_basis === 'responses.usage.input_tokens'
    && typeof time === 'number' && time > 0 && time < 253402300800
    && input !== null && Number.isSafeInteger(input) && input >= 0

  // The host rounds to six decimals and withholds this field for mixed input.
  // Never derive a missing ratio from counts or infer remaining thread capacity.
  const ratio = raw.recent_input_ratio
  const comparable = measured && window !== null && input <= window
    && typeof ratio === 'number' && ratio >= 0 && ratio <= 1
    && Math.abs(ratio - input / window) <= 0.0000005 + Number.EPSILON

  return {
    requestId: raw.request_id,
    attempt: positiveCount(raw.attempt),
    observedAt: measured ? new Date(time * 1000).toISOString() : null,
    window,
    compact: window && compact && compact < window ? compact : null,
    input: measured ? input : null,
    percent: comparable ? (ratio * 100).toFixed(1) : null,
  }
}
