import { apiClient } from '../client'
import type { AdaptiveSchedulingSnapshot, PaginatedResponse, UpstreamConfidenceSummary } from '@/types'

export type UpstreamProvider = 'sub2api' | 'kedaya' | 'newapi' | 'other'
export type UpstreamAuthMode = 'user_login' | 'manual_jwt' | 'cookie' | 'access_token'
export type UpstreamTrendRange = '1h' | '24h' | '7d' | '15d' | '30d'
export type UpstreamKeyPlatform =
  | 'openai'
  | 'anthropic'
  | 'gemini'
  | 'antigravity'
  | 'grok'
  | 'kimi'
  | 'zhipu'
  | 'deepseek'

export interface UpstreamCredentialsStatus {
  has_login_email?: boolean
  has_login_password?: boolean
  has_kedaya_password?: boolean
  has_access_token?: boolean
  has_refresh_token?: boolean
  has_newapi_login_username?: boolean
  has_newapi_login_password?: boolean
  has_newapi_cookie?: boolean
  has_newapi_access_token?: boolean
  has_newapi_user_id?: boolean
}

export interface UpstreamKeyStatus {
  has_key: boolean
  suffix?: string
}

export type UpstreamKeyImagePricingStatus = 'available' | 'partial' | 'disabled' | 'unavailable'

export interface UpstreamKeyImagePricing {
  supported: boolean
  status: UpstreamKeyImagePricingStatus
  stale: boolean
  currency: 'USD'
  final_cost_1k: number | null
  final_cost_2k: number | null
  final_cost_4k: number | null
  final_cost_8k?: number | null
  observed_at: string | null
}

export interface UpstreamPlatformEvidence {
  status?: string | null
  candidates?: string[] | null
  source?: string | null
  detected_platform?: string | null
  detected_at?: string | null
  reason?: string | null
  matched_pricing_records?: number | null
  matched_models?: string[] | null
  group_match_mode?: string | null
  group_raw_name?: string | null
  group_normalized_name?: string | null
  [key: string]: unknown
}

export type UpstreamKeyExtra = Record<string, unknown> & {
  newapi_platform_evidence?: UpstreamPlatformEvidence
  upstream_platform_evidence?: UpstreamPlatformEvidence
}

export interface UpstreamKey {
  id: number
  upstream_config_id: number
  name: string
  key_status?: UpstreamKeyStatus
  key_masked?: string
  credential_status?: 'bound' | 'missing' | 'rotation_required'
  remote_key_id?: number | null
  upstream_group_id?: number | null
  upstream_group_name?: string
  base_url?: string | null
  description?: string
  platform: UpstreamKeyPlatform | null
  detected_platform?: string | null
  platform_source?: string | null
  platform_detection_status?: string | null
  platform_detected_at?: string | null
  bound_account_count?: number
  rate_multiplier?: number | null
  image_pricing?: UpstreamKeyImagePricing
  status: string
  last_seen_at?: string | null
  missing_count?: number
  missing_since?: string | null
  extra?: UpstreamKeyExtra
  created_at: string
  updated_at: string
}

export interface UpstreamConfig {
  adaptive_scheduling?: AdaptiveSchedulingSnapshot | null
  id: number
  name: string
  provider: UpstreamProvider
  site_url: string
  api_url?: string | null
  auth_mode: UpstreamAuthMode
  credentials_status?: UpstreamCredentialsStatus
  extra?: Record<string, unknown>
  scheduler_concurrency?: {
    limit: number
    source: 'override' | 'provider' | 'unlimited' | 'default'
    uses_default: boolean
    unlimited: boolean
    override?: number | null
  }
  proxy_id?: number | null
  clear_proxy?: boolean
  recharge_rate: number
  balance_to_cny_rate?: number | null
  balance_cny?: number | null
  balance_available?: boolean
  balance_low?: boolean
  balance_threshold_cny?: number | null
  balance_unavailable_reason?: string | null
  clear_balance_to_cny_rate?: boolean
  scheduling_enabled: boolean
  status: string
  last_error?: string | null
  last_checked_at?: string | null
  last_success_at?: string | null
  created_at: string
  updated_at: string
  keys?: UpstreamKey[]
}

export interface UpstreamConfigDeletePayload {
  delete_sync_managed_accounts?: boolean
}

export interface UpdateUpstreamKeyBaseURLPayload {
  base_url?: string | null
  clear_base_url?: boolean
  expected_updated_at: string
}

export interface UpstreamConfigDeleteResult {
  message: string
  deleted_account_count: number
  deleted_key_count: number
}

export interface UpstreamConfigPayload {
  name: string
  provider: UpstreamProvider
  site_url: string
  api_url?: string | null
  clear_api_url?: boolean
  auth_mode: UpstreamAuthMode
  proxy_id?: number | null
  recharge_rate: number
  balance_to_cny_rate?: number | null
  status?: string
  credentials?: Record<string, string>
  kedaya_password?: string
  extra?: Record<string, unknown>
  scheduler_concurrency_override?: number | null
  clear_scheduler_concurrency_override?: boolean
}

export interface UpstreamSyncResult {
  run_id?: number
  config_id: number
  name: string
  success: boolean
  key_count: number
  updated_account_count: number
  archived_account_count?: number
  restored_account_count?: number
  model_sync_attempted?: number
  model_sync_succeeded?: number
  model_sync_failed?: number
  model_sync_skipped?: number
  error?: string
  provider?: string
  status?: string
  stage?: string
  error_code?: string
  http_status?: number | null
  retryable?: boolean
  fallback_key_count?: number
  unresolved_key_count?: number
  credential_missing_count?: number
  credential_rotated_count?: number
  billing_auth_failed_count?: number
  warnings?: string[]
  duration_ms?: number
}

export interface UpstreamSettings {
  balance_low_threshold_cny: number
  sub2api_not_in_cn_confirmed: boolean
  cost_included_group_ids?: number[]
}

export interface UpstreamSyncRecord {
  id: number
  run_id: number
  config_id: number
  config_name: string
  provider: string
  status: string
  stage?: string
  error_code?: string
  safe_message?: string
  retryable: boolean
  http_status?: number | null
  remote_key_count: number
  persisted_key_count: number
  fallback_key_count: number
  unresolved_key_count: number
  credential_missing_count?: number
  credential_rotated_count?: number
  billing_auth_failed_count?: number
  model_sync_failed?: number
  updated_account_count: number
  warnings?: string[]
  duration_ms: number
  started_at: string
  finished_at: string
}

export interface UpstreamSyncRun {
  id: number
  trigger: string
  status: string
  total_configs: number
  success_configs: number
  partial_configs: number
  failed_configs: number
  started_at: string
  finished_at?: string | null
  results?: UpstreamSyncRecord[]
}

export interface UpstreamEvent {
  id: number
  config_id: number
  key_id?: number | null
  account_id?: number | null
  run_id?: number | null
  type: string
  severity: string
  message: string
  payload?: Record<string, unknown>
  created_at: string
}

export interface UpstreamIncident {
  id: number
  config_id: number
  type: string
  status: string
  metric_value?: number | null
  threshold_value?: number | null
  metadata?: Record<string, unknown>
  opened_at: string
  last_observed_at: string
  resolved_at?: string | null
}

export interface UpstreamBalanceSnapshot {
  id: number
  config_id: number
  run_id?: number | null
  provider: string
  balance_cny?: number | null
  used_cny?: number | null
  total_recharged_cny?: number | null
  currency_source: string
  currency_to_cny_rate?: number | null
  currency_rate_source: string
  recharge_rate?: number | null
  balance_formula_version?: number
  metadata?: Record<string, unknown>
  observed_at: string
}

export interface UpstreamCostBreakdown {
  reports_enabled: boolean
  business_revenue: number
  business_cost: number
  business_retry_cost: number
  operational_cost: number
  total_cost: number
  operational_attempts: number
  quota_only_count: number
  unattributed_count: number
  coverage_started_at?: string
  profit_after_operations: number
}

export interface UpstreamUsageTrendPoint {
  bucket: string
  requests: number
  upstream_cost: number
  billed_cost: number
  gross_profit: number
  unconverted_cost: number
  costs?: UpstreamCostBreakdown
}

export interface UpstreamUsageTrend {
  range: UpstreamTrendRange
  currency: string
  start_at?: string
  end_at?: string
  legacy_attributed_requests: number
  points: UpstreamUsageTrendPoint[]
}

export type UpstreamDashboardWindow = '1h' | '24h' | 'today' | '7d' | '15d' | '30d'
export interface UpstreamDashboardProbeSummary {
  samples: number
  healthy_samples: number
  latest_state?: string
  latest_reason?: string
  latest_observed_at?: string | null
  average_ttft_ms?: number | null
  average_duration_ms?: number | null
  confidence_samples: number
  confidence_status?: string | null
  confidence_summary?: UpstreamConfidenceSummary | null
}
export interface UpstreamDashboardCard {
  id: number
  name: string
  provider: string
  site_url: string
  enabled: boolean
  config_status: string
  overall_status: 'disabled' | 'critical' | 'degraded' | 'operational' | 'data_insufficient'
  requests: number
  completed_requests: number
  failed_requests: number
  success_rate?: number | null
  error_429: number
  error_5xx: number
  timeouts: number
  auth_config_errors: number
  p50_ttft_ms?: number | null
  p95_ttft_ms?: number | null
  p50_latency_ms?: number | null
  p95_latency_ms?: number | null
  account_count: number
  schedulable_account_count: number
  temp_unschedulable_count: number
  revenue?: number | null
  upstream_cost?: number | null
  estimated_gross_profit?: number | null
  estimated_gross_profit_rate?: number | null
  balance_cny?: number | null
  /** Whether the latest channel balance is below the configured threshold. */
  balance_low?: boolean
  balance_threshold_cny?: number | null
  balance_observed_at?: string | null
  balance_available: boolean
  balance_unavailable_reason?: string | null
  open_incident_count: number
  last_rate_change_at?: string | null
  last_rate_change_old_multiplier?: number | null
  last_rate_change_new_multiplier?: number | null
  probe: UpstreamDashboardProbeSummary
  data_quality: 'sufficient' | 'insufficient'
  trend?: UpstreamDashboardTrendPoint[]
  costs?: UpstreamCostBreakdown
}
export interface UpstreamDashboardTrendPoint {
  bucket: string
  requests: number
  errors: number
  revenue: number
  upstream_cost: number
  costs?: UpstreamCostBreakdown
}
export interface UpstreamDashboardIncident {
  id: number
  config_id: number
  type: string
  severity: string
  status: string
  title: string
  metric_value?: number | null
  threshold_value?: number | null
  metadata?: Record<string, unknown>
  opened_at: string
  last_observed_at: string
  resolved_at?: string | null
  occurrence_count: number
}
export interface UpstreamDashboardDetail extends UpstreamDashboardCard {
  traffic: { models: Array<{ model: string; requests: number }> }
  recent_errors: Array<{ occurred_at: string; model: string; category: string; status_code: number }>
  recent_incidents?: UpstreamDashboardIncident[]
  recent_rate_changes?: UpstreamKeyRateChange[]
  profit_unavailable?: boolean
  profit_reason?: string
  recent_operational_costs?: UpstreamOperationalCostDetail[]
}
export interface UpstreamDashboardSections {
  traffic: Pick<UpstreamDashboardDetail, 'trend' | 'traffic'>
  operations: Pick<UpstreamDashboardDetail, 'recent_errors' | 'recent_incidents' | 'recent_rate_changes' | 'recent_operational_costs'>
}
export interface UpstreamOperationalCostDetail {
  attempt_id: string
  round_id: string
  occurred_at: string
  source: string
  account_id?: number
  upstream_config_id?: number
  upstream_key_id?: number
  monitor_id?: number
  group_id?: number
  provider?: string
  model: string
  protocol: string
  usage: {
    tokens: Record<string, number>
    reasoning_tokens?: number
    requests?: number
    units?: number
    unit?: string
    complete: boolean
    pricing?: { basis: string; unit_price?: Record<string, number> }
  }
  status: 'estimated' | 'billed' | 'no_charge' | 'quota_only'
  reason?: string
  cost_cny: number | null
  base_cost?: number
  account_rate_multiplier?: number
  currency?: string
  to_cny_rate?: number
  http_status?: number
  request_id?: string
}
export interface UpstreamDashboardResponse {
  window: UpstreamDashboardWindow
  start_at: string
  end_at: string
  items: UpstreamDashboardCard[]
  snapshot_generated_at?: string
  summary?: {
    total_configurations: number
    traffic_configurations: number
    attention_configurations: number
    schedulable_accounts: number
    open_incidents: number
    balance_low_configurations?: number
  }
}

export interface UpstreamKeyRateTrendPoint {
  bucket: string
  rate_multiplier: number
}

export interface UpstreamKeyRateChange {
  type: string
  old_rate?: number | null
  new_rate?: number | null
  occurred_at: string
}

export interface UpstreamKeyRateTrend {
  range: UpstreamTrendRange
  config_id: number
  key_id: number
  remote_key_id?: number | null
  key_name: string
  current_rate?: number | null
  previous_rate?: number | null
  first_observed_at?: string | null
  last_changed_at?: string | null
  points: UpstreamKeyRateTrendPoint[]
  changes: UpstreamKeyRateChange[]
}

export interface UpstreamKeyRateCatalogItem {
  key_id: number
  name: string
  remote_key_id?: number | null
  status: string
  deleted_at?: string | null
  current_rate?: number | null
  last_observed_at?: string | null
  last_changed_at?: string | null
}

export interface UpstreamOperationsList<T> {
  items: T[]
  total: number
}

export interface UpdateUpstreamKeyPlatformPayload {
  platform: UpstreamKeyPlatform
  expected_updated_at: string
  disable_bound_accounts?: boolean
}

export type UpstreamConfigSortBy =
  | 'id'
  | 'name'
  | 'provider'
  | 'balance_cny'
  | 'upstream_concurrency'
  | 'scheduling_enabled'
  | 'auth_mode'
  | 'last_success_at'

export type UpstreamConfigSortOrder = 'asc' | 'desc'

export interface UpstreamConfigListFilters {
  provider?: string
  status?: string
  search?: string
  sort_by?: UpstreamConfigSortBy
  sort_order?: UpstreamConfigSortOrder
}

export async function list(
  page = 1,
  pageSize = 20,
  filters?: UpstreamConfigListFilters
): Promise<PaginatedResponse<UpstreamConfig>> {
  const { data } = await apiClient.get<PaginatedResponse<UpstreamConfig>>('/admin/upstream-configs', {
    params: { page, page_size: pageSize, ...filters }
  })
  return data
}

export async function getById(id: number): Promise<UpstreamConfig> {
  const { data } = await apiClient.get<UpstreamConfig>(`/admin/upstream-configs/${id}`)
  return data
}

export async function create(payload: UpstreamConfigPayload): Promise<UpstreamConfig> {
  const { data } = await apiClient.post<UpstreamConfig>('/admin/upstream-configs', payload)
  return data
}

export async function update(id: number, payload: UpstreamConfigPayload): Promise<UpstreamConfig> {
  const { data } = await apiClient.put<UpstreamConfig>(`/admin/upstream-configs/${id}`, payload)
  return data
}

export async function updateScheduling(id: number, schedulingEnabled: boolean): Promise<UpstreamConfig> {
  const { data } = await apiClient.patch<UpstreamConfig>(`/admin/upstream-configs/${id}/scheduling`, {
    scheduling_enabled: schedulingEnabled
  })
  return data
}

export async function remove(id: number, payload?: UpstreamConfigDeletePayload): Promise<UpstreamConfigDeleteResult> {
  const { data } = await apiClient.delete<UpstreamConfigDeleteResult>(`/admin/upstream-configs/${id}`, payload ? { data: payload } : undefined)
  return data
}

export async function test(id: number): Promise<{ ok: boolean }> {
  const { data } = await apiClient.post<{ ok: boolean }>(`/admin/upstream-configs/${id}/test`)
  return data
}

export async function syncKeys(id: number): Promise<{ keys: UpstreamKey[]; key_count?: number; updated_account_count?: number; result: UpstreamSyncResult }> {
  const { data } = await apiClient.post<{ keys: UpstreamKey[]; key_count?: number; updated_account_count?: number; result: UpstreamSyncResult }>(`/admin/upstream-configs/${id}/sync-keys`)
  return data
}

export async function syncAllKeys(): Promise<{ run_id?: number; results: UpstreamSyncResult[] }> {
  const { data } = await apiClient.post<{ run_id?: number; results: UpstreamSyncResult[] }>('/admin/upstream-configs/sync-keys')
  return data
}

export async function getSettings(): Promise<UpstreamSettings> {
  const { data } = await apiClient.get<UpstreamSettings>('/admin/upstream-settings')
  return data
}

export async function updateSettings(payload: UpstreamSettings): Promise<UpstreamSettings> {
  const { data } = await apiClient.put<UpstreamSettings>('/admin/upstream-settings', payload)
  return data
}

export async function listSyncRuns(limit = 50, offset = 0): Promise<UpstreamOperationsList<UpstreamSyncRun>> {
  const { data } = await apiClient.get<UpstreamOperationsList<UpstreamSyncRun> | UpstreamSyncRun[]>('/admin/upstream-sync-runs', {
    params: paginationParams(limit, offset)
  })
  return normalizeOperationsList(data)
}

export async function getSyncRun(runId: number): Promise<UpstreamSyncRun> {
  const { data } = await apiClient.get<UpstreamSyncRun>(`/admin/upstream-sync-runs/${runId}`)
  return data
}

export async function listEvents(configId: number, limit = 50, offset = 0): Promise<UpstreamOperationsList<UpstreamEvent>> {
  const { data } = await apiClient.get<UpstreamOperationsList<UpstreamEvent> | UpstreamEvent[]>('/admin/upstream-events', {
    params: { config_id: configId, ...paginationParams(limit, offset) }
  })
  return normalizeOperationsList(data)
}

export async function listIncidents(
  configId: number,
  status = 'open',
  limit = 50,
  offset = 0
): Promise<UpstreamOperationsList<UpstreamIncident>> {
  const { data } = await apiClient.get<UpstreamOperationsList<UpstreamIncident> | UpstreamIncident[]>('/admin/upstream-incidents', {
    params: { config_id: configId, status, ...paginationParams(limit, offset) }
  })
  return normalizeOperationsList(data)
}

export async function getUsageTrend(configId: number, range: UpstreamTrendRange, groupIds?: number[]): Promise<UpstreamUsageTrend> {
  const { data } = await apiClient.get<UpstreamUsageTrend>('/admin/upstream-configs/usage-trend', {
    params: { config_id: configId, range, group_ids: groupIds ? groupIds.join(',') : undefined }
  })
  return data
}

type UpstreamDashboardRequestOptions = { signal?: AbortSignal; snapshotMode?: 'prefer' | 'refresh' }

export async function getDashboard(params?: { window?: UpstreamDashboardWindow; provider?: string; status?: string; search?: string }, options?: UpstreamDashboardRequestOptions): Promise<UpstreamDashboardResponse> {
  const { data, headers } = await apiClient.get<UpstreamDashboardResponse>('/admin/upstream-dashboard', {
    params: { ...params, snapshot_mode: options?.snapshotMode }, signal: options?.signal
  })
  return { ...data, snapshot_generated_at: headers['x-snapshot-generated-at'] }
}

export async function getDashboardDetail(id: number, window: UpstreamDashboardWindow = '24h'): Promise<UpstreamDashboardDetail> {
  const { data } = await apiClient.get<UpstreamDashboardDetail>(`/admin/upstream-dashboard/${id}`, { params: { window } })
  return data
}

export async function getDashboardDetailSection<S extends keyof UpstreamDashboardSections>(
  id: number, window: UpstreamDashboardWindow, section: S, windowEnd: string, options?: UpstreamDashboardRequestOptions
): Promise<UpstreamDashboardSections[S]> {
  const { data } = await apiClient.get<UpstreamDashboardSections[S]>(`/admin/upstream-dashboard/${id}`, {
    params: { window, section, window_end: windowEnd, snapshot_mode: options?.snapshotMode }, signal: options?.signal
  })
  return data
}

export async function getKeyRateTrend(configId: number, keyId: number, range: UpstreamTrendRange): Promise<UpstreamKeyRateTrend> {
  const { data } = await apiClient.get<UpstreamKeyRateTrend>(`/admin/upstream-configs/${configId}/keys/${keyId}/rate-trend`, {
    params: { range }
  })
  return data
}

export async function listKeyRateTrendKeys(configId: number): Promise<UpstreamKeyRateCatalogItem[]> {
  const { data } = await apiClient.get<UpstreamKeyRateCatalogItem[]>(`/admin/upstream-configs/${configId}/keys/rate-trend-keys`)
  return data
}

export async function listBalanceHistory(
  configId: number,
  limit = 50,
  offset = 0
): Promise<UpstreamOperationsList<UpstreamBalanceSnapshot>> {
  const { data } = await apiClient.get<UpstreamOperationsList<UpstreamBalanceSnapshot> | UpstreamBalanceSnapshot[]>(
    `/admin/upstream-configs/${configId}/balance-history`,
    { params: paginationParams(limit, offset) }
  )
  return normalizeOperationsList(data)
}

function normalizeOperationsList<T>(data: UpstreamOperationsList<T> | T[]): UpstreamOperationsList<T> {
  if (Array.isArray(data)) return { items: data, total: data.length }
  return { items: data?.items || [], total: data?.total || 0 }
}

function paginationParams(limit: number, offset: number) {
  const pageSize = Math.max(1, limit)
  return { page: Math.floor(Math.max(0, offset) / pageSize) + 1, page_size: pageSize }
}

export async function listKeys(id: number): Promise<UpstreamKey[]> {
  const { data } = await apiClient.get<UpstreamKey[]>(`/admin/upstream-configs/${id}/keys`)
  return data
}

export async function removeKey(id: number, keyId: number): Promise<{ message: string }> {
  const { data } = await apiClient.delete<{ message: string }>(`/admin/upstream-configs/${id}/keys/${keyId}`)
  return data
}

export async function updateKeyPlatform(
  id: number,
  keyId: number,
  payload: UpdateUpstreamKeyPlatformPayload
): Promise<UpstreamKey> {
  const { data } = await apiClient.put<UpstreamKey>(
    `/admin/upstream-configs/${id}/keys/${keyId}/platform`,
    payload
  )
  return data
}

export async function updateKeyBaseURL(id: number, keyId: number, payload: UpdateUpstreamKeyBaseURLPayload): Promise<UpstreamKey> {
  const { data } = await apiClient.put<UpstreamKey>(`/admin/upstream-configs/${id}/keys/${keyId}/base-url`, payload)
  return data
}

export async function bindKeyCredential(id: number, remoteKeyId: number, key: string, signal?: AbortSignal): Promise<UpstreamKey> {
  const { data } = await apiClient.put<UpstreamKey>(`/admin/upstream-configs/${id}/keys/credential`, {
    remote_key_id: remoteKeyId,
    key
  }, { signal })
  return data
}

export default {
  list,
  getById,
  create,
  update,
  updateScheduling,
  remove,
  test,
  syncKeys,
  syncAllKeys,
  getSettings,
  updateSettings,
  listSyncRuns,
  getSyncRun,
  listEvents,
  listIncidents,
  getUsageTrend,
  getDashboard,
  getDashboardDetail,
  getKeyRateTrend,
  listKeyRateTrendKeys,
  listBalanceHistory,
  listKeys,
  removeKey,
  updateKeyPlatform,
  updateKeyBaseURL,
  bindKeyCredential
}
