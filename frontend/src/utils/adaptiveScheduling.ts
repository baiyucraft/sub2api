import { toRaw } from 'vue'
import type { AdaptiveSchedulingSnapshot } from '@/types'

// Opening a score dialog or remounting a virtualized row must not restart its cooldown.
const deadlines = new WeakMap<AdaptiveSchedulingSnapshot, number>()

export function adaptiveDeadline(snapshot?: AdaptiveSchedulingSnapshot | null): number {
  if (!snapshot || !(snapshot.retry_after_seconds > 0)) return 0
  const key = toRaw(snapshot)
  const deadline = deadlines.get(key) ?? Date.now() + snapshot.retry_after_seconds * 1000
  deadlines.set(key, deadline)
  return deadline
}

export interface AdaptiveConcurrency {
  enabled: boolean
  start: number
}

export function readAdaptiveConcurrency(extra?: Record<string, unknown> | null): AdaptiveConcurrency {
  const value = extra?.adaptive_concurrency
  if (!value || typeof value !== 'object') return { enabled: false, start: 0 }
  return {
    enabled: 'enabled' in value && value.enabled === true,
    start: 'start' in value && typeof value.start === 'number' ? value.start : 0
  }
}

export function validAdaptiveStart(start: number, limit: number) {
  return Number.isSafeInteger(start) && start >= 0 && start <= limit
}

export function adaptiveConcurrencyChange(
  extra: Record<string, unknown> | null | undefined,
  draft: AdaptiveConcurrency
): AdaptiveConcurrency | undefined {
  const previous = readAdaptiveConcurrency(extra)
  const start = draft.enabled ? draft.start : 0
  if (previous.enabled === draft.enabled && (!draft.enabled || previous.start === start)) return
  return { enabled: draft.enabled, start }
}
