// Package usagestats provides types for usage statistics and reporting.
package usagestats

import (
	"fmt"
	"strings"
	"time"
)

const (
	ModelSourceRequested = "requested"
	ModelSourceUpstream  = "upstream"
	ModelSourceMapping   = "mapping"

	UpstreamUsageTrendRange24H = "24h"
	UpstreamUsageTrendRange7D  = "7d"
	UpstreamUsageTrendRange30D = "30d"
	UpstreamUsageTrendCurrency = "CNY"
)

type UpstreamUsageTrendQuery struct {
	UpstreamConfigID *int64
	GroupIDs         []int64
	Range            string
	Now              time.Time
}

type UpstreamUsageTrendRangeSpec struct {
	Range          string
	StartTime      time.Time
	EndTime        time.Time
	BucketUnit     string
	BucketInterval time.Duration
	PointCount     int
}

type UpstreamUsageTrendPoint struct {
	Bucket           string                 `json:"bucket"`
	Requests         int64                  `json:"requests"`
	UpstreamBaseCost float64                `json:"-"`
	UpstreamCost     float64                `json:"upstream_cost"`
	BilledCost       float64                `json:"billed_cost"`
	GrossProfit      float64                `json:"gross_profit"`
	UnconvertedCost  float64                `json:"unconverted_cost"`
	Costs            *UpstreamCostBreakdown `json:"costs,omitempty"`
}

// UpstreamCostBreakdown exposes known amounts and explicitly counts incomplete evidence.
type UpstreamCostBreakdown struct {
	ReportsEnabled           bool       `json:"reports_enabled"`
	BusinessRevenue          float64    `json:"business_revenue"`
	BusinessCost             float64    `json:"business_cost"`
	OperationalCost          float64    `json:"operational_cost"`
	KnownTotalCost           float64    `json:"known_total_cost"`
	OperationalAttempts      int64      `json:"operational_attempts"`
	BusinessUnpricedCount    int64      `json:"business_unpriced_count"`
	OperationalUnpricedCount int64      `json:"operational_unpriced_count"`
	UnpricedCount            int64      `json:"unpriced_count"`
	QuotaOnlyCount           int64      `json:"quota_only_count"`
	UnattributedCount        int64      `json:"unattributed_count"`
	BusinessRetryCost        float64    `json:"business_retry_cost"`
	BusinessRetryUnpriced    int64      `json:"business_retry_unpriced_count"`
	CoverageStartedAt        *time.Time `json:"coverage_started_at,omitempty"`
	ProfitAfterOperations    *float64   `json:"profit_after_operations"`
}

func (c *UpstreamCostBreakdown) Finalize(revenue float64) {
	c.BusinessRevenue = revenue
	c.KnownTotalCost = c.BusinessCost + c.OperationalCost
	c.UnpricedCount = c.BusinessUnpricedCount + c.OperationalUnpricedCount
	c.ProfitAfterOperations = nil
	if c.UnpricedCount == 0 {
		profit := revenue - c.KnownTotalCost
		c.ProfitAfterOperations = &profit
	}
}

type UpstreamUsageTrend struct {
	Range                    string                    `json:"range"`
	Currency                 string                    `json:"currency"`
	StartAt                  time.Time                 `json:"start_at"`
	EndAt                    time.Time                 `json:"end_at"`
	LegacyAttributedRequests int64                     `json:"legacy_attributed_requests"`
	Points                   []UpstreamUsageTrendPoint `json:"points"`
}

func ResolveUpstreamUsageTrendRange(rangeName string, now time.Time) (UpstreamUsageTrendRangeSpec, error) {
	rangeName = strings.ToLower(strings.TrimSpace(rangeName))
	if rangeName == "" {
		rangeName = UpstreamUsageTrendRange24H
	}
	now = now.UTC()

	var spec UpstreamUsageTrendRangeSpec
	switch rangeName {
	case UpstreamUsageTrendRange24H:
		spec = UpstreamUsageTrendRangeSpec{
			Range:          rangeName,
			BucketUnit:     "hour",
			BucketInterval: time.Hour,
			PointCount:     24,
		}
		spec.EndTime = now.Truncate(time.Hour).Add(time.Hour)
	case UpstreamUsageTrendRange7D:
		spec = UpstreamUsageTrendRangeSpec{
			Range:          rangeName,
			BucketUnit:     "day",
			BucketInterval: 24 * time.Hour,
			PointCount:     7,
		}
		spec.EndTime = startOfUTCDay(now).Add(24 * time.Hour)
	case UpstreamUsageTrendRange30D:
		spec = UpstreamUsageTrendRangeSpec{
			Range:          rangeName,
			BucketUnit:     "day",
			BucketInterval: 24 * time.Hour,
			PointCount:     30,
		}
		spec.EndTime = startOfUTCDay(now).Add(24 * time.Hour)
	default:
		return UpstreamUsageTrendRangeSpec{}, fmt.Errorf("unsupported upstream usage trend range %q", rangeName)
	}
	spec.StartTime = spec.EndTime.Add(-time.Duration(spec.PointCount) * spec.BucketInterval)
	return spec, nil
}

func startOfUTCDay(t time.Time) time.Time {
	t = t.UTC()
	return time.Date(t.Year(), t.Month(), t.Day(), 0, 0, 0, 0, time.UTC)
}

func IsValidModelSource(source string) bool {
	switch source {
	case ModelSourceRequested, ModelSourceUpstream, ModelSourceMapping:
		return true
	default:
		return false
	}
}

func NormalizeModelSource(source string) string {
	if IsValidModelSource(source) {
		return source
	}
	return ModelSourceRequested
}

// DashboardStats 仪表盘统计
type DashboardStats struct {
	// 用户统计
	TotalUsers    int64 `json:"total_users"`
	TodayNewUsers int64 `json:"today_new_users"` // 今日新增用户数
	ActiveUsers   int64 `json:"active_users"`    // 今日有请求的用户数
	// 小时活跃用户数（UTC 当前小时）
	HourlyActiveUsers int64 `json:"hourly_active_users"`

	// 预聚合新鲜度
	StatsUpdatedAt string `json:"stats_updated_at"`
	StatsStale     bool   `json:"stats_stale"`

	// API Key 统计
	TotalAPIKeys  int64 `json:"total_api_keys"`
	ActiveAPIKeys int64 `json:"active_api_keys"` // 状态为 active 的 API Key 数

	// 账户统计
	TotalAccounts     int64 `json:"total_accounts"`
	NormalAccounts    int64 `json:"normal_accounts"`    // 正常账户数 (schedulable=true, status=active)
	ErrorAccounts     int64 `json:"error_accounts"`     // 异常账户数 (status=error)
	RateLimitAccounts int64 `json:"ratelimit_accounts"` // 限流账户数
	OverloadAccounts  int64 `json:"overload_accounts"`  // 过载账户数

	// 累计 Token 使用统计
	TotalRequests            int64                  `json:"total_requests"`
	TotalInputTokens         int64                  `json:"total_input_tokens"`
	TotalOutputTokens        int64                  `json:"total_output_tokens"`
	TotalCacheCreationTokens int64                  `json:"total_cache_creation_tokens"`
	TotalCacheReadTokens     int64                  `json:"total_cache_read_tokens"`
	TotalTokens              int64                  `json:"total_tokens"`
	TotalCost                float64                `json:"total_cost"`                         // 累计标准计费
	TotalActualCost          float64                `json:"total_actual_cost"`                  // 累计实际扣除
	TotalAccountCost         float64                `json:"total_account_cost"`                 // 累计账号成本
	TotalUsageAccountCost    float64                `json:"total_usage_account_cost,omitempty"` // 用量产生的账号成本
	TotalExtraCost           float64                `json:"total_extra_cost,omitempty"`         // 人工额外成本
	TotalTotalAccountCost    float64                `json:"total_total_account_cost,omitempty"` // 用量成本与人工额外成本之和
	TotalUpstreamCosts       *UpstreamCostBreakdown `json:"total_upstream_costs,omitempty"`

	// 今日 Token 使用统计
	TodayRequests            int64                  `json:"today_requests"`
	TodayInputTokens         int64                  `json:"today_input_tokens"`
	TodayOutputTokens        int64                  `json:"today_output_tokens"`
	TodayCacheCreationTokens int64                  `json:"today_cache_creation_tokens"`
	TodayCacheReadTokens     int64                  `json:"today_cache_read_tokens"`
	TodayTokens              int64                  `json:"today_tokens"`
	TodayCost                float64                `json:"today_cost"`                         // 今日标准计费
	TodayActualCost          float64                `json:"today_actual_cost"`                  // 今日实际扣除
	TodayAccountCost         float64                `json:"today_account_cost"`                 // 今日账号成本
	TodayUsageAccountCost    float64                `json:"today_usage_account_cost,omitempty"` // 今日用量产生的账号成本
	TodayExtraCost           float64                `json:"today_extra_cost,omitempty"`         // 今日人工额外成本
	TodayTotalAccountCost    float64                `json:"today_total_account_cost,omitempty"` // 今日用量成本与人工额外成本之和
	TodayUpstreamCosts       *UpstreamCostBreakdown `json:"today_upstream_costs,omitempty"`

	// 系统运行统计
	AverageDurationMs float64 `json:"average_duration_ms"` // 平均响应时间

	// 性能指标
	Rpm int64 `json:"rpm"` // 近5分钟平均每分钟请求数
	Tpm int64 `json:"tpm"` // 近5分钟平均每分钟Token数
}

// TrendDataPoint represents a single point in trend data
type TrendDataPoint struct {
	Date                string                 `json:"date"`
	Requests            int64                  `json:"requests"`
	InputTokens         int64                  `json:"input_tokens"`
	OutputTokens        int64                  `json:"output_tokens"`
	CacheCreationTokens int64                  `json:"cache_creation_tokens"`
	CacheReadTokens     int64                  `json:"cache_read_tokens"`
	TotalTokens         int64                  `json:"total_tokens"`
	Cost                float64                `json:"cost"`                   // 标准计费
	ActualCost          float64                `json:"actual_cost"`            // 实际扣除
	AccountCost         float64                `json:"account_cost,omitempty"` // 账号成本（含人工额外成本时由汇总层补入）
	ExtraCost           float64                `json:"extra_cost,omitempty"`
	UpstreamCosts       *UpstreamCostBreakdown `json:"upstream_costs,omitempty"`
}

// ModelStat represents usage statistics for a single model
type ModelStat struct {
	Model               string  `json:"model"`
	Requests            int64   `json:"requests"`
	InputTokens         int64   `json:"input_tokens"`
	OutputTokens        int64   `json:"output_tokens"`
	CacheCreationTokens int64   `json:"cache_creation_tokens"`
	CacheReadTokens     int64   `json:"cache_read_tokens"`
	TotalTokens         int64   `json:"total_tokens"`
	Cost                float64 `json:"cost"`         // 标准计费
	ActualCost          float64 `json:"actual_cost"`  // 实际扣除
	AccountCost         float64 `json:"account_cost"` // 账号成本
}

// EndpointStat represents usage statistics for a single request endpoint.
type EndpointStat struct {
	Endpoint    string  `json:"endpoint"`
	Requests    int64   `json:"requests"`
	TotalTokens int64   `json:"total_tokens"`
	Cost        float64 `json:"cost"`                   // 标准计费
	ActualCost  float64 `json:"actual_cost"`            // 实际扣除
	AccountCost float64 `json:"account_cost,omitempty"` // 账号成本（仅管理员接口返回）
}

// GroupUsageSummary represents today's, yesterday's, and cumulative cost for a single group.
type GroupUsageSummary struct {
	GroupID       int64   `json:"group_id"`
	TodayCost     float64 `json:"today_cost"`
	YesterdayCost float64 `json:"yesterday_cost"`
	TotalCost     float64 `json:"total_cost"`
}

// GroupStat represents usage statistics for a single group
type GroupStat struct {
	GroupID     int64   `json:"group_id"`
	GroupName   string  `json:"group_name"`
	Requests    int64   `json:"requests"`
	TotalTokens int64   `json:"total_tokens"`
	Cost        float64 `json:"cost"`         // 标准计费
	ActualCost  float64 `json:"actual_cost"`  // 实际扣除
	AccountCost float64 `json:"account_cost"` // 账号成本
}

// UserUsageTrendPoint represents user usage trend data point
type UserUsageTrendPoint struct {
	Date        string  `json:"date"`
	UserID      int64   `json:"user_id"`
	Email       string  `json:"email"`
	Username    string  `json:"username"`
	Requests    int64   `json:"requests"`
	Tokens      int64   `json:"tokens"`
	Cost        float64 `json:"cost"`         // 标准计费
	ActualCost  float64 `json:"actual_cost"`  // 实际扣除
	AccountCost float64 `json:"account_cost"` // 账号成本
}

// UserSpendingRankingItem represents a user spending ranking row.
type UserSpendingRankingItem struct {
	UserID     int64   `json:"user_id"`
	Email      string  `json:"email"`
	Username   string  `json:"username"`
	ActualCost float64 `json:"actual_cost"` // 实际扣除
	Requests   int64   `json:"requests"`
	Tokens     int64   `json:"tokens"`
}

// UserSpendingRankingResponse represents ranking rows plus total spend for the time range.
type UserSpendingRankingResponse struct {
	Ranking         []UserSpendingRankingItem `json:"ranking"`
	TotalActualCost float64                   `json:"total_actual_cost"`
	TotalRequests   int64                     `json:"total_requests"`
	TotalTokens     int64                     `json:"total_tokens"`
}

// UserBreakdownItem represents per-user usage breakdown within a dimension (group, model, endpoint).
type UserBreakdownItem struct {
	UserID       int64   `json:"user_id"`
	Email        string  `json:"email"`
	Requests     int64   `json:"requests"`
	InputTokens  int64   `json:"input_tokens"`  // 输入 token 累计
	OutputTokens int64   `json:"output_tokens"` // 输出 token 累计
	CacheTokens  int64   `json:"cache_tokens"`  // 缓存创建 + 读取 token 累计
	TotalTokens  int64   `json:"total_tokens"`  // 输入+输出+缓存 token 累计
	Cost         float64 `json:"cost"`          // 标准计费
	ActualCost   float64 `json:"actual_cost"`   // 实际扣除
	AccountCost  float64 `json:"account_cost"`  // 账号成本
}

// UserBreakdownDimension specifies the dimension to filter for user breakdown.
type UserBreakdownDimension struct {
	GroupID      int64  // filter by group_id (>0 to enable)
	Model        string // filter by model name (non-empty to enable)
	ModelType    string // "requested", "upstream", or "mapping"
	Endpoint     string // filter by endpoint value (non-empty to enable)
	EndpointType string // "inbound", "upstream", or "path"
	// Additional filter conditions
	UserID             int64  // filter by user_id (>0 to enable)
	APIKeyID           int64  // filter by api_key_id (>0 to enable)
	AccountID          int64  // filter by account_id (>0 to enable)
	RequestType        *int16 // filter by request_type (non-nil to enable)
	Stream             *bool  // filter by stream flag (non-nil to enable)
	NativeCompactionV2 *bool  // filter by native compaction v2 flag (non-nil to enable)
	BillingType        *int8  // filter by billing_type (non-nil to enable)
	// SortBy 指定排序列(空 = 默认按 actual_cost)。合法值由 repo 层 allowlist 校验。
	SortBy string
}

// APIKeyUsageTrendPoint represents API key usage trend data point
type APIKeyUsageTrendPoint struct {
	Date     string `json:"date"`
	APIKeyID int64  `json:"api_key_id"`
	KeyName  string `json:"key_name"`
	Requests int64  `json:"requests"`
	Tokens   int64  `json:"tokens"`
}

// APIKeyDailyUsagePoint represents one day of usage for a single API key.
type APIKeyDailyUsagePoint struct {
	Date             string  `json:"date"`
	Requests         int64   `json:"requests"`
	InputTokens      int64   `json:"input_tokens"`
	OutputTokens     int64   `json:"output_tokens"`
	CacheReadTokens  int64   `json:"cache_read_tokens"`
	CacheWriteTokens int64   `json:"cache_write_tokens"`
	TotalTokens      int64   `json:"total_tokens"`
	Cost             float64 `json:"cost"`        // 标准计费
	ActualCost       float64 `json:"actual_cost"` // 实际扣除
}

// UserDashboardStats 用户仪表盘统计
type UserDashboardStats struct {
	// API Key 统计
	TotalAPIKeys  int64 `json:"total_api_keys"`
	ActiveAPIKeys int64 `json:"active_api_keys"`

	// 累计 Token 使用统计
	TotalRequests            int64   `json:"total_requests"`
	TotalInputTokens         int64   `json:"total_input_tokens"`
	TotalOutputTokens        int64   `json:"total_output_tokens"`
	TotalCacheCreationTokens int64   `json:"total_cache_creation_tokens"`
	TotalCacheReadTokens     int64   `json:"total_cache_read_tokens"`
	TotalTokens              int64   `json:"total_tokens"`
	TotalCost                float64 `json:"total_cost"`        // 累计标准计费
	TotalActualCost          float64 `json:"total_actual_cost"` // 累计实际扣除

	// 今日 Token 使用统计
	TodayRequests            int64   `json:"today_requests"`
	TodayInputTokens         int64   `json:"today_input_tokens"`
	TodayOutputTokens        int64   `json:"today_output_tokens"`
	TodayCacheCreationTokens int64   `json:"today_cache_creation_tokens"`
	TodayCacheReadTokens     int64   `json:"today_cache_read_tokens"`
	TodayTokens              int64   `json:"today_tokens"`
	TodayCost                float64 `json:"today_cost"`        // 今日标准计费
	TodayActualCost          float64 `json:"today_actual_cost"` // 今日实际扣除

	// 性能统计
	AverageDurationMs float64 `json:"average_duration_ms"`

	// 性能指标
	Rpm int64 `json:"rpm"` // 近5分钟平均每分钟请求数
	Tpm int64 `json:"tpm"` // 近5分钟平均每分钟Token数

	// 按"有效平台"维度拆分（与 ops 路径口径一致：group.platform 优先，否则 account.platform）
	ByPlatform []PlatformDashboardStats `json:"by_platform,omitempty"`
}

// PlatformDashboardStats 单个平台的用量明细。
type PlatformDashboardStats struct {
	Platform        string  `json:"platform"`
	TotalRequests   int64   `json:"total_requests"`
	TotalTokens     int64   `json:"total_tokens"`
	TotalActualCost float64 `json:"total_actual_cost"`
	TodayRequests   int64   `json:"today_requests"`
	TodayTokens     int64   `json:"today_tokens"`
	TodayActualCost float64 `json:"today_actual_cost"`
}

// UsageLogFilters represents filters for usage log queries
type UsageLogFilters struct {
	UserID           int64
	APIKeyID         int64
	AccountID        int64
	GroupID          int64
	UpstreamConfigID int64
	RequestID        string
	Model            string
	// ModelFilterSource controls how Model is matched. Empty preserves raw usage_logs.model semantics.
	ModelFilterSource     string
	RequestType           *int16
	Stream                *bool
	NativeCompactionV2    *bool
	BillingType           *int8
	BillingMode           string
	UpstreamModelMismatch *bool
	StartTime             *time.Time
	EndTime               *time.Time
	// ExactTotal requests exact COUNT(*) for pagination. Default false for fast large-table paging.
	ExactTotal bool
	// IncludeAccountCostBreakdown opts the admin usage summary into the cost ledger.
	IncludeAccountCostBreakdown bool
}

type AccountCostAmounts struct {
	BusinessCost    float64 `json:"business_cost"`
	OperationalCost float64 `json:"operational_cost"`
	ExtraCost       float64 `json:"extra_cost"`
}

type AccountCostBreakdown struct {
	USD           AccountCostAmounts `json:"usd"`
	UnpricedCount int64              `json:"unpriced_count"`
}

// UsageStats represents usage statistics
type UsageStats struct {
	TotalRequests            int64                 `json:"total_requests"`
	TotalInputTokens         int64                 `json:"total_input_tokens"`
	TotalOutputTokens        int64                 `json:"total_output_tokens"`
	TotalCacheTokens         int64                 `json:"total_cache_tokens"`
	TotalCacheCreationTokens int64                 `json:"total_cache_creation_tokens"`
	TotalCacheReadTokens     int64                 `json:"total_cache_read_tokens"`
	TotalTokens              int64                 `json:"total_tokens"`
	TotalCost                float64               `json:"total_cost"`
	TotalActualCost          float64               `json:"total_actual_cost"`
	TotalAccountCost         *float64              `json:"total_account_cost,omitempty"`
	TotalUsageAccountCost    *float64              `json:"total_usage_account_cost,omitempty"`
	TotalExtraCost           float64               `json:"total_extra_cost,omitempty"`
	TotalTotalAccountCost    *float64              `json:"total_total_account_cost,omitempty"`
	AccountCostBreakdown     *AccountCostBreakdown `json:"account_cost_breakdown,omitempty"`
	AverageDurationMs        float64               `json:"average_duration_ms"`
	Endpoints                []EndpointStat        `json:"endpoints,omitempty"`
	UpstreamEndpoints        []EndpointStat        `json:"upstream_endpoints,omitempty"`
	EndpointPaths            []EndpointStat        `json:"endpoint_paths,omitempty"`
}

// PlatformUsage 表示某用户/某 API key 在单个"有效平台"维度的用量明细。
// Platform 取值与 ops 路径口径一致：优先 groups.platform，否则 accounts.platform。
type PlatformUsage struct {
	Platform        string  `json:"platform"`
	TodayActualCost float64 `json:"today_actual_cost"`
	TotalActualCost float64 `json:"total_actual_cost"`
}

const (
	UserUsageAggregationAvailable   = "available"
	UserUsageAggregationBuilding    = "building"
	UserUsageAggregationPartial     = "partial"
	UserUsageAggregationUnavailable = "unavailable"
)

// UserUsageWindow contains the token, billed spend, and account-cost totals for
// one user-management reporting window.
type UserUsageWindow struct {
	InputTokens         int64   `json:"input_tokens"`
	OutputTokens        int64   `json:"output_tokens"`
	CacheCreationTokens int64   `json:"cache_creation_tokens"`
	CacheReadTokens     int64   `json:"cache_read_tokens"`
	TotalTokens         int64   `json:"total_tokens"`
	UserSpend           float64 `json:"user_spend"`
	AccountCost         float64 `json:"account_cost"`
}

func (w *UserUsageWindow) CalculateTotalTokens() {
	if w == nil {
		return
	}
	w.TotalTokens = w.InputTokens + w.OutputTokens + w.CacheCreationTokens + w.CacheReadTokens
}

// BatchUserUsageStats represents usage stats for a single user
type BatchUserUsageStats struct {
	UserID            int64           `json:"user_id"`
	Today             UserUsageWindow `json:"today"`
	Last30Days        UserUsageWindow `json:"last_30d"`
	Lifetime          UserUsageWindow `json:"lifetime"`
	LifetimeSince     *string         `json:"lifetime_since"`
	LifetimeComplete  bool            `json:"lifetime_complete"`
	AggregationStatus string          `json:"aggregation_status"`
	ObservedAt        *string         `json:"observed_at"`
	TodayActualCost   float64         `json:"today_actual_cost"`
	TotalActualCost   float64         `json:"total_actual_cost"`
	ByPlatform        []PlatformUsage `json:"by_platform,omitempty"`
}

// BatchAPIKeyUsageStats represents usage stats for a single API key
type BatchAPIKeyUsageStats struct {
	APIKeyID        int64   `json:"api_key_id"`
	TodayActualCost float64 `json:"today_actual_cost"`
	TotalActualCost float64 `json:"total_actual_cost"`
}

// AccountUsageHistory represents daily usage history for an account
type AccountUsageHistory struct {
	Date       string  `json:"date"`
	Label      string  `json:"label"`
	Requests   int64   `json:"requests"`
	Tokens     int64   `json:"tokens"`
	Cost       float64 `json:"cost"`        // 标准计费（total_cost）
	ActualCost float64 `json:"actual_cost"` // 账号口径费用（total_cost * account_rate_multiplier）
	UserCost   float64 `json:"user_cost"`   // 用户口径费用（actual_cost，受分组倍率影响）
	// UpstreamErrors 当日上游错误次数；运维监控关闭时为 nil。
	UpstreamErrors *int64 `json:"upstream_errors,omitempty"`
}

// AccountUsageSummary represents summary statistics for an account
type AccountUsageSummary struct {
	Days              int     `json:"days"`
	ActualDaysUsed    int     `json:"actual_days_used"`
	TotalCost         float64 `json:"total_cost"`      // 账号口径费用
	TotalUserCost     float64 `json:"total_user_cost"` // 用户口径费用
	TotalStandardCost float64 `json:"total_standard_cost"`
	TotalRequests     int64   `json:"total_requests"`
	TotalTokens       int64   `json:"total_tokens"`
	AvgDailyCost      float64 `json:"avg_daily_cost"` // 账号口径日均
	AvgDailyUserCost  float64 `json:"avg_daily_user_cost"`
	AvgDailyRequests  float64 `json:"avg_daily_requests"`
	AvgDailyTokens    float64 `json:"avg_daily_tokens"`
	AvgDurationMs     float64 `json:"avg_duration_ms"`
	// 上游错误次数；运维监控关闭时为 nil。
	TotalUpstreamErrors *int64 `json:"total_upstream_errors,omitempty"`
	TodayUpstreamErrors *int64 `json:"today_upstream_errors,omitempty"`
	Today               *struct {
		Date     string  `json:"date"`
		Cost     float64 `json:"cost"`
		UserCost float64 `json:"user_cost"`
		Requests int64   `json:"requests"`
		Tokens   int64   `json:"tokens"`
	} `json:"today"`
	HighestCostDay *struct {
		Date     string  `json:"date"`
		Label    string  `json:"label"`
		Cost     float64 `json:"cost"`
		UserCost float64 `json:"user_cost"`
		Requests int64   `json:"requests"`
	} `json:"highest_cost_day"`
	HighestRequestDay *struct {
		Date     string  `json:"date"`
		Label    string  `json:"label"`
		Requests int64   `json:"requests"`
		Cost     float64 `json:"cost"`
		UserCost float64 `json:"user_cost"`
	} `json:"highest_request_day"`
}

// AccountUsageStatsResponse represents the full usage statistics response for an account
type AccountUsageStatsResponse struct {
	History           []AccountUsageHistory `json:"history"`
	Summary           AccountUsageSummary   `json:"summary"`
	Models            []ModelStat           `json:"models"`
	Endpoints         []EndpointStat        `json:"endpoints"`
	UpstreamEndpoints []EndpointStat        `json:"upstream_endpoints"`
}
