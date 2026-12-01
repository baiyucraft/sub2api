/**
 * Admin Dashboard API endpoints
 * Provides system-wide statistics and metrics
 */

import type { AxiosResponse } from 'axios'
import { apiClient } from '../client'
import type { UpstreamCostBreakdown } from './upstreamConfigs'
import type {
  DashboardStats,
  TrendDataPoint,
  ModelStat,
  GroupStat,
  ApiKeyUsageTrendPoint,
  UserUsageTrendPoint,
  UserSpendingRankingResponse,
  UserBreakdownItem,
  UsageRequestType
} from '@/types'

export type ReportSnapshotMode = 'prefer' | 'refresh'

export interface ReportRequestOptions {
  signal?: AbortSignal
  snapshotMode?: ReportSnapshotMode
}

export interface ReportSnapshotMetadata {
  snapshot_generated_at?: string
}

function reportConfig(params: object | undefined, options?: ReportRequestOptions) {
  return {
    params: options?.snapshotMode ? { ...params, snapshot_mode: options.snapshotMode } : params,
    signal: options?.signal
  }
}

function reportData<T extends object>(response: AxiosResponse<T>): T & ReportSnapshotMetadata {
  const generatedAt = response.headers?.['x-snapshot-generated-at']
  return typeof generatedAt === 'string'
    ? { ...response.data, snapshot_generated_at: generatedAt }
    : response.data
}

/**
 * Get dashboard statistics
 * @returns Dashboard statistics including users, keys, accounts, and token usage
 */
export async function getStats(options?: ReportRequestOptions): Promise<DashboardStats & ReportSnapshotMetadata> {
  const response = await apiClient.get<DashboardStats>('/admin/dashboard/stats', reportConfig(undefined, options))
  return reportData(response)
}

/**
 * Get real-time metrics
 * @returns Real-time system metrics
 */
export async function getRealtimeMetrics(): Promise<{
  active_requests: number
  requests_per_minute: number
  average_response_time: number
  error_rate: number
}> {
  const { data } = await apiClient.get<{
    active_requests: number
    requests_per_minute: number
    average_response_time: number
    error_rate: number
  }>('/admin/dashboard/realtime')
  return data
}

export interface TrendParams {
  start_date?: string
  end_date?: string
  granularity?: 'day' | 'hour'
  user_id?: number
  api_key_id?: number
  model?: string
  account_id?: number
  group_id?: number
  request_type?: UsageRequestType
  stream?: boolean
  native_compaction_v2?: boolean | null
  billing_type?: number | null
	upstream_model_mismatch?: boolean
}

export interface TrendResponse {
  trend: TrendDataPoint[]
  start_date: string
  end_date: string
  granularity: string
}

/**
 * Get usage trend data
 * @param params - Query parameters for filtering
 * @returns Usage trend data
 */
export async function getUsageTrend(params?: TrendParams): Promise<TrendResponse> {
  const { data } = await apiClient.get<TrendResponse>('/admin/dashboard/trend', { params })
  return data
}

export interface ModelStatsParams {
  start_date?: string
  end_date?: string
  user_id?: number
  api_key_id?: number
  model?: string
  model_source?: 'requested' | 'upstream' | 'mapping'
  account_id?: number
  group_id?: number
  upstream_config_id?: number
  request_id?: string
  billing_mode?: string
  request_type?: UsageRequestType
  stream?: boolean
  native_compaction_v2?: boolean | null
  billing_type?: number | null
	upstream_model_mismatch?: boolean
}

export interface ModelStatsResponse {
  models: ModelStat[]
  start_date: string
  end_date: string
}

/**
 * Get model usage statistics
 * @param params - Query parameters for filtering
 * @returns Model usage statistics
 */
export async function getModelStats(params?: ModelStatsParams, options?: ReportRequestOptions): Promise<ModelStatsResponse & ReportSnapshotMetadata> {
  const response = await apiClient.get<ModelStatsResponse>('/admin/dashboard/models', reportConfig(params, options))
  return reportData(response)
}

export interface GroupStatsParams {
  start_date?: string
  end_date?: string
  user_id?: number
  api_key_id?: number
  account_id?: number
  group_id?: number
  request_type?: UsageRequestType
  stream?: boolean
  native_compaction_v2?: boolean | null
  billing_type?: number | null
	upstream_model_mismatch?: boolean
}

export interface GroupStatsResponse {
  groups: GroupStat[]
  start_date: string
  end_date: string
}

export interface DashboardSnapshotV2Params extends TrendParams {
  upstream_config_id?: number
  request_id?: string
  billing_mode?: string
  include_stats?: boolean
  include_trend?: boolean
  include_upstream_costs?: boolean
  include_upstream_cost_trend?: boolean
  include_model_stats?: boolean
  include_group_stats?: boolean
  include_users_trend?: boolean
  users_trend_limit?: number
}

export interface DashboardSnapshotV2Stats extends DashboardStats {
  uptime: number
}

export interface DashboardSnapshotV2Response {
  generated_at: string
  start_date: string
  end_date: string
  granularity: string
  stats?: DashboardSnapshotV2Stats
  upstream_costs?: UpstreamCostBreakdown
  trend?: TrendDataPoint[]
  models?: ModelStat[]
  groups?: GroupStat[]
  users_trend?: UserUsageTrendPoint[]
}

/**
 * Get group usage statistics
 * @param params - Query parameters for filtering
 * @returns Group usage statistics
 */
export async function getGroupStats(params?: GroupStatsParams): Promise<GroupStatsResponse> {
  const { data } = await apiClient.get<GroupStatsResponse>('/admin/dashboard/groups', { params })
  return data
}

export interface UserBreakdownParams {
  start_date?: string
  end_date?: string
  group_id?: number
  model?: string
  model_source?: 'requested' | 'upstream' | 'mapping'
  endpoint?: string
  endpoint_type?: 'inbound' | 'upstream' | 'path'
  limit?: number
  // Sort column for the ranking (allowlisted server-side; falls back to actual_cost)
  sort_by?: 'total_tokens' | 'input_tokens' | 'output_tokens' | 'cache_tokens' | 'requests' | 'cost' | 'actual_cost'
  // Additional filter conditions
  user_id?: number
  api_key_id?: number
  account_id?: number
  request_type?: UsageRequestType
  stream?: boolean
  native_compaction_v2?: boolean | null
  billing_type?: number | null
}

export interface UserBreakdownResponse {
  users: UserBreakdownItem[]
  start_date: string
  end_date: string
}

export async function getUserBreakdown(params: UserBreakdownParams): Promise<UserBreakdownResponse> {
  const { data } = await apiClient.get<UserBreakdownResponse>('/admin/dashboard/user-breakdown', {
    params
  })
  return data
}

/**
 * Get dashboard snapshot v2 (aggregated response for heavy admin pages).
 */
export async function getSnapshotV2(params?: DashboardSnapshotV2Params, options?: ReportRequestOptions): Promise<DashboardSnapshotV2Response & ReportSnapshotMetadata> {
  const response = await apiClient.get<DashboardSnapshotV2Response>('/admin/dashboard/snapshot-v2', reportConfig(params, options))
  return reportData(response)
}

export interface ApiKeyTrendParams extends TrendParams {
  limit?: number
}

export interface ApiKeyTrendResponse {
  trend: ApiKeyUsageTrendPoint[]
  start_date: string
  end_date: string
  granularity: string
}

/**
 * Get API key usage trend data
 * @param params - Query parameters for filtering
 * @returns API key usage trend data
 */
export async function getApiKeyUsageTrend(
  params?: ApiKeyTrendParams
): Promise<ApiKeyTrendResponse> {
  const { data } = await apiClient.get<ApiKeyTrendResponse>('/admin/dashboard/api-keys-trend', {
    params
  })
  return data
}

export interface UserTrendParams extends TrendParams {
  limit?: number
  metric?: 'tokens' | 'actual_cost'
}

export interface UserTrendResponse {
  trend: UserUsageTrendPoint[]
  start_date: string
  end_date: string
  granularity: string
}

export interface UserSpendingRankingParams
  extends Pick<TrendParams, 'start_date' | 'end_date'> {
  limit?: number
}

/**
 * Get user usage trend data
 * @param params - Query parameters for filtering
 * @returns User usage trend data
 */
export async function getUserUsageTrend(params?: UserTrendParams, options?: ReportRequestOptions): Promise<UserTrendResponse & ReportSnapshotMetadata> {
  const response = await apiClient.get<UserTrendResponse>('/admin/dashboard/users-trend', reportConfig(params, options))
  return reportData(response)
}

/**
 * Get user spending ranking data
 * @param params - Query parameters for filtering
 * @returns User spending ranking data
 */
export async function getUserSpendingRanking(
  params?: UserSpendingRankingParams,
  options?: ReportRequestOptions
): Promise<UserSpendingRankingResponse & ReportSnapshotMetadata> {
  const response = await apiClient.get<UserSpendingRankingResponse>('/admin/dashboard/users-ranking', reportConfig(params, options))
  return reportData(response)
}

export interface PlatformUsage {
  platform: string
  today_actual_cost: number
  total_actual_cost: number
}

export interface UserUsageWindow {
  input_tokens: number
  output_tokens: number
  cache_creation_tokens: number
  cache_read_tokens: number
  total_tokens: number
  user_spend: number
  account_cost: number
}

export type UserUsageAggregationStatus =
  | 'available'
  | 'building'
  | 'partial'
  | 'unavailable'

export interface BatchUserUsageStats {
  user_id: number
  today: UserUsageWindow
  last_30d: UserUsageWindow
  lifetime: UserUsageWindow
  lifetime_since: string | null
  lifetime_complete: boolean
  aggregation_status: UserUsageAggregationStatus
  observed_at: string | null
  // Legacy totals retained while platform usage cells still consume the old shape.
  today_actual_cost: number
  total_actual_cost: number
  by_platform?: PlatformUsage[]
}

export interface BatchUsersUsageResponse {
  stats: Record<string, BatchUserUsageStats>
}

export interface BatchUsersUsageResult {
  notModified: boolean
  etag: string | null
  data: BatchUsersUsageResponse | null
  generatedAt?: string
}

/**
 * Get batch usage stats for multiple users
 * @param userIds - Array of user IDs
 * @param options - Conditional request and cancellation options
 * @returns Usage stats map keyed by user ID
 */
export async function getBatchUsersUsage(
  userIds: number[],
  options?: ReportRequestOptions & { etag?: string | null }
): Promise<BatchUsersUsageResult> {
  const headers: Record<string, string> = {}
  if (options?.etag) headers['If-None-Match'] = options.etag

  const response = await apiClient.post<BatchUsersUsageResponse>(
    '/admin/dashboard/users-usage',
    { user_ids: userIds },
    {
      headers,
      ...reportConfig(undefined, options),
      validateStatus: (status) => (status >= 200 && status < 300) || status === 304
    }
  )
  const etag = typeof response.headers?.etag === 'string' ? response.headers.etag : null
  const generatedAt = response.headers?.['x-snapshot-generated-at']
  const metadata = typeof generatedAt === 'string' ? { generatedAt } : {}
  return response.status === 304
    ? { notModified: true, etag, data: null, ...metadata }
    : { notModified: false, etag, data: response.data, ...metadata }
}

export interface BatchApiKeyUsageStats {
  api_key_id: number
  today_actual_cost: number
  total_actual_cost: number
}

export interface BatchApiKeysUsageResponse {
  stats: Record<string, BatchApiKeyUsageStats>
}

/**
 * Get batch usage stats for multiple API keys
 * @param apiKeyIds - Array of API key IDs
 * @returns Usage stats map keyed by API key ID
 */
export async function getBatchApiKeysUsage(
  apiKeyIds: number[]
): Promise<BatchApiKeysUsageResponse> {
  const { data } = await apiClient.post<BatchApiKeysUsageResponse>(
    '/admin/dashboard/api-keys-usage',
    {
      api_key_ids: apiKeyIds
    }
  )
  return data
}

export const dashboardAPI = {
  getStats,
  getRealtimeMetrics,
  getUsageTrend,
  getModelStats,
  getGroupStats,
  getSnapshotV2,
  getApiKeyUsageTrend,
  getUserUsageTrend,
  getUserSpendingRanking,
  getBatchUsersUsage,
  getBatchApiKeysUsage
}

export default dashboardAPI
