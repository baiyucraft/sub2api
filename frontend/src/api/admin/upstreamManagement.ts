import { apiClient } from '../client'
import type { Account, AccountQualityFilter, AccountQualityStats, PaginatedResponse, UpstreamConfidenceSummary, UpstreamHealthObservation } from '@/types'
import { SCHEDULING_PROTECTION_SETTINGS_UPDATED } from '@/utils/schedulingProtection'

export interface TTFTGuardSettings {
  enabled: boolean
  degradation_ttft_seconds: number
  min_samples: number
}

export interface UpstreamCacheGuardSettings {
  mode: 'disabled' | 'observe' | 'protect'
  group_ids: number[]
  threshold_percent: number
  window_minutes: number
  min_valid_requests: number
  recovery_threshold_percent: number
  cooldown_minutes: number
  trial_percent: number
  protection_evidence_expiry_minutes: number
  session_window_migration_threshold_percent: number | null
  recovery_min_sessions: number
}

export interface ProbeGuardSettings {
  enabled: boolean
  suspend_after_failures: number
  recovery_successes: number
  custom_error_codes_enabled: boolean
  custom_error_codes: number[]
}

export interface ProbeModels { models: Record<string, string> }

export interface ProbePlatformDescriptor {
  id: string
  label: string
  models: string[]
  probe_supported: boolean
  probe_reason?: string
}

export interface AdaptiveSchedulingSettings {
  enabled: boolean
  route_health: boolean
  account_breaker: boolean
  recent_overload: boolean
  low_rate_first: boolean
  adaptive_concurrency: boolean
  route_cooldown_seconds: number
  account_cooldown_seconds: number
  overload_seconds: number
}

export interface UpstreamManagementSettings {
  adaptive_scheduling?: AdaptiveSchedulingSettings | null
  scheduling_priority?: 'cache_first' | 'ttft_first'
  scheduling_protection_platforms?: string[]
  ttft_guard: TTFTGuardSettings
  cache_guard?: UpstreamCacheGuardSettings
  probe_guard: ProbeGuardSettings
  probe_models: Record<string, string>
  probe_interval_seconds: number
  probe_interval_seconds_by_platform?: Record<string, number>
  model_alias_rules?: Record<string, string>
  confidence_probe_timeout_seconds?: number
  /** Readable for legacy clients. The settings dialog uses account-level eligibility. */
  confidence_probe?: UpstreamConfidenceProbeSettings
  pool_mode_retry_status_codes?: number[]
}

export interface UpstreamConfidenceProbeSettings {
  model_selection_version?: number
  enabled: boolean
  reasoning_effort: 'low'
  long_context_enabled: boolean
  long_context_max_tokens: number
  /** Legacy compatibility field; distribution verdicts never degrade scheduling. */
  quality_degrade_threshold: number
  prompt_version: string
}

export interface ProbeModelCandidates {
  candidates: Record<string, string[]>
  platforms: ProbePlatformDescriptor[]
}

export interface UpstreamHealthSnapshot {
  key_id: number
  status: 'healthy' | 'degraded' | 'suspended' | 'observing' | 'recovering' | 'disabled'
  observation_enabled: boolean
  reason?: string
  last_probe_at?: string
  last_probe_status?: string
  last_evidence_at?: string
  last_traffic_status?: string
  consecutive_failures: number
  recovery_samples?: number
  recovery_samples_required?: number
  last_failure_source?: string
  last_failure_class?: string
  suspension_source?: string
  updated_at: string
  history?: UpstreamHealthObservation[]
  confidence_score_24h?: number
  confidence_score_7d?: number
  confidence_sample_count_24h?: number
  confidence_sample_count_7d?: number
  confidence_last_score?: number
  confidence_last_probe_at?: string
  confidence_status?: string
  confidence_requested_effort?: string
  confidence_reasoning_tokens?: number
  confidence_breakdown?: Record<string, number>
  confidence_prompt_version?: string
  confidence_evidence?: Record<string, unknown>
  confidence_summary?: UpstreamConfidenceSummary | null
  confidence_attempted_24h?: number
  confidence_attempted_7d?: number
  confidence_valid_completed_24h?: number
  confidence_valid_completed_7d?: number
  confidence_current_success_24h?: number
  confidence_current_success_7d?: number
  confidence_mixed_24h?: number
  confidence_mixed_7d?: number
  confidence_unsuccessful_24h?: number
  confidence_unsuccessful_7d?: number
  confidence_network_error_24h?: number
  confidence_network_error_7d?: number
  confidence_coverage_hard_anomaly_24h?: number
  confidence_coverage_hard_anomaly_7d?: number
  confidence_output_rewrite_24h?: number
  confidence_output_rewrite_7d?: number
}

export interface UpstreamKeyEvent {
  id: number
  config_id: number
  key_id?: number
  account_id?: number
  type: string
  severity: string
  message: string
  payload?: Record<string, unknown>
  created_at: string
}

export type UpstreamHealthTrendRange = '6h' | '24h' | '7d' | '30d'

export interface UpstreamHealthTrendPoint {
  bucket: string
  state: UpstreamHealthObservation['state']
  state_counts: Partial<Record<UpstreamHealthObservation['state'], number>>
  ttft_p50_ms?: number
  ttft_p95_ms?: number
  duration_avg_ms?: number
  sample_count: number
  ttft_sample_count: number
  primary_source?: string
  latest_reason?: string
  latest_result?: string
}

export interface UpstreamHealthTrend {
  key_id: number
  range: UpstreamHealthTrendRange
  start_at: string
  end_at: string
  bucket_seconds: number
  points: UpstreamHealthTrendPoint[]
}

export interface UpstreamAccountListParams extends Record<string, unknown> {
  page?: number
  page_size?: number
  platform?: string
  status?: string
  group?: string
  preferred?: string
  quality_filter?: AccountQualityFilter
  search?: string
  lite?: string
  include_scheduler_score?: string
  scheduler_model?: string
  include_quality?: string
  sort_by?: string
  sort_order?: 'asc' | 'desc'
  scope?: 'upstream'
}

export interface UpstreamAccountPage extends PaginatedResponse<Account> {
  quality_stats?: Record<string, AccountQualityStats>
  quality_stats_status?: 'ok' | 'unavailable'
  /** Transport metadata, excluded from the server's response ETag. */
  evaluatedAt?: string
  evaluationRequestedAt?: number
}

export async function listAccounts(params: UpstreamAccountListParams = {}, options?: { signal?: AbortSignal }): Promise<UpstreamAccountPage> {
  const evaluationRequestedAt = Date.now()
  const response = await apiClient.get<UpstreamAccountPage>('/admin/upstream-management/accounts', { params, signal: options?.signal })
  return { ...response.data, evaluatedAt: response.headers?.['x-account-evaluated-at'], evaluationRequestedAt }
}

export interface UpstreamAccountListWithEtagResult {
  notModified: boolean
  etag: string | null
  data: UpstreamAccountPage | null
  evaluatedAt?: string
  evaluationRequestedAt?: number
}

export async function listAccountsWithEtag(
  params: UpstreamAccountListParams = {},
  options?: { signal?: AbortSignal; etag?: string | null }
): Promise<UpstreamAccountListWithEtagResult> {
  const evaluationRequestedAt = Date.now()
  const headers: Record<string, string> = {}
  if (options?.etag) headers['If-None-Match'] = options.etag

  const response = await apiClient.get<UpstreamAccountPage>('/admin/upstream-management/accounts', {
    params,
    headers,
    signal: options?.signal,
    validateStatus: status => (status >= 200 && status < 300) || status === 304
  })
  const etag = typeof response.headers?.etag === 'string' ? response.headers.etag : null
  const evaluatedAt = response.headers?.['x-account-evaluated-at'] as string | undefined
  return response.status === 304
    ? { notModified: true, etag, data: null, evaluatedAt, evaluationRequestedAt }
    : { notModified: false, etag, data: response.data, evaluatedAt, evaluationRequestedAt }
}

export async function getTTFTGuard(): Promise<TTFTGuardSettings> {
  const { data } = await apiClient.get<TTFTGuardSettings>('/admin/upstream-management/ttft-guard')
  return data
}

export async function updateTTFTGuard(payload: TTFTGuardSettings): Promise<TTFTGuardSettings> {
  const { data } = await apiClient.put<TTFTGuardSettings>('/admin/upstream-management/ttft-guard', payload)
  return data
}

export async function getProbeModels(): Promise<ProbeModels> {
  const { data } = await apiClient.get<ProbeModels>('/admin/upstream-management/probe-models')
  return data
}

export async function updateProbeModels(models: Record<string, string>): Promise<ProbeModels> {
  const { data } = await apiClient.put<ProbeModels>('/admin/upstream-management/probe-models', { models })
  return data
}

export async function getSettings(): Promise<UpstreamManagementSettings> {
  const { data } = await apiClient.get<UpstreamManagementSettings>('/admin/upstream-management/settings')
  return data
}

export async function updateSettings(payload: UpstreamManagementSettings): Promise<UpstreamManagementSettings> {
  const { data } = await apiClient.put<UpstreamManagementSettings>('/admin/upstream-management/settings', payload)
  window.dispatchEvent(new Event(SCHEDULING_PROTECTION_SETTINGS_UPDATED))
  return data
}

export async function getProbeSettings(): Promise<UpstreamManagementSettings> {
  const { data } = await apiClient.get<UpstreamManagementSettings>('/admin/upstream-management/probe-settings')
  return data
}

export async function updateProbeSettings(payload: UpstreamManagementSettings): Promise<UpstreamManagementSettings> {
  const { data } = await apiClient.put<UpstreamManagementSettings>('/admin/upstream-management/probe-settings', payload)
  return data
}

export async function getProbeModelCandidates(): Promise<ProbeModelCandidates> {
  const { data } = await apiClient.get<ProbeModelCandidates>('/admin/upstream-management/probe-model-candidates')
  return data
}

export async function setKeyObservation(id: number, enabled: boolean): Promise<UpstreamHealthSnapshot> {
  const { data } = await apiClient.put<UpstreamHealthSnapshot>(`/admin/upstream-management/keys/${id}/observation`, { enabled })
  return data
}

export async function probeKey(id: number): Promise<UpstreamHealthSnapshot> {
  const { data } = await apiClient.post<UpstreamHealthSnapshot>(`/admin/upstream-management/keys/${id}/probe`, undefined, { timeout: 40_000 })
  return data
}

export async function getKeyEvents(id: number, options?: { signal?: AbortSignal }): Promise<{ items: UpstreamKeyEvent[]; total: number; health_history: UpstreamHealthObservation[] }> {
  const { data } = await apiClient.get<{ items: UpstreamKeyEvent[]; total: number; health_history: UpstreamHealthObservation[] }>(`/admin/upstream-management/keys/${id}/events`, { signal: options?.signal })
  return data
}

export async function getKeyHealthTrend(id: number, range: UpstreamHealthTrendRange, options?: { signal?: AbortSignal }): Promise<UpstreamHealthTrend> {
  const { data } = await apiClient.get<UpstreamHealthTrend>(`/admin/upstream-management/keys/${id}/health-trend`, {
    params: { range }, signal: options?.signal
  })
  return data
}

export default {
  listAccounts, listAccountsWithEtag, getTTFTGuard, updateTTFTGuard, getProbeModels, updateProbeModels,
  getSettings, updateSettings, getProbeSettings, updateProbeSettings, getProbeModelCandidates,
  setKeyObservation, probeKey, getKeyEvents, getKeyHealthTrend
}
