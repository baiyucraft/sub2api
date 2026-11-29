package service

import (
	"time"

	"github.com/Wei-Shaw/sub2api/internal/domain"
)

// MonitorBodyOverrideMode 自定义请求体处理模式。
//
//   - off     使用 adapter 默认 body（忽略 BodyOverride）
//   - merge   adapter 默认 body 与 BodyOverride 浅合并（用户优先；
//     model/messages/contents 等关键字段在 checker 黑名单内会被静默丢弃）
//   - replace 完全用 BodyOverride 作为 body；跳过 challenge 校验，
//     改成 HTTP 2xx + 响应非空即视为可用（用户负责构造 body）
const (
	MonitorBodyOverrideModeOff     = "off"
	MonitorBodyOverrideModeMerge   = "merge"
	MonitorBodyOverrideModeReplace = "replace"
)

// MonitorAPIMode 描述监控探针使用的请求协议。
//
//   - chat_completions  OpenAI 兼容 Chat Completions: /v1/chat/completions + messages
//   - responses         OpenAI Responses API: /v1/responses + instructions/input
//   - zhipu_native      智谱原生 Chat Completions: /api/paas/v4/chat/completions
//
// 空值仍按 chat_completions 处理，保持历史数据兼容。
const (
	MonitorAPIModeChatCompletions = "chat_completions"
	MonitorAPIModeResponses       = "responses"
	MonitorAPIModeZhipuNative     = "zhipu_native"
)

// ChannelMonitor 渠道监控配置（service 层模型，不直接暴露 ent 类型）。
type ChannelMonitor struct {
	ID               int64
	Name             string
	Provider         string
	APIMode          string
	Endpoint         string
	APIKey           string // 解密后的明文 API Key（仅在 service 内部使用，handler 层不应直接序列化返回）
	PrimaryModel     string
	ExtraModels      []string
	GroupName        string
	GroupID          *int64
	ShowGroupRate    bool
	CredentialMode   string
	ManagedAPIKeyID  *int64
	Enabled          bool
	IntervalSeconds  int
	JitterSeconds    int // 每次调度 ± [0, jitter] 的随机偏移（秒），0 = 固定间隔
	MaxProbeAttempts int // 包含首次请求，范围 1~5
	LastCheckedAt    *time.Time
	CreatedBy        int64
	CreatedAt        time.Time
	UpdatedAt        time.Time

	// 配额模式（check_mode = quota / quota_probe）：
	// 关联已有账号复用账号侧用量服务，Endpoint/APIKey 可为空（quota 模式）。
	CheckMode string // probe（默认）/ quota / quota_probe；空串按 probe 处理
	AccountID *int64 // 关联账号 ID；账号删除后被 DB 置空（监控保留并报「账号未关联」）

	// 请求自定义快照（来自模板拷贝 or 用户手填，运行时直接读取）
	TemplateID       *int64            // 仅用于 UI 分组 + 一键应用，运行时不用
	ExtraHeaders     map[string]string // 与 adapter 默认 headers 合并，用户优先
	BodyOverrideMode string            // off / merge / replace
	BodyOverride     map[string]any    // 仅 mode != off 时使用

	// DuplicateOperationID is internal persistence metadata used to recover an
	// already committed duplicate after an ambiguous idempotency-store failure.
	// Repository implementations must keep it out of ExtraHeaders so it can
	// never be serialized to clients or forwarded to an upstream provider.
	DuplicateOperationID string

	// APIKeyDecryptFailed 表示 APIKey 字段无法解密（密钥不一致或损坏）。
	// 此时 APIKey 为空字符串，runner / RunCheck 必须跳过该监控并提示重填。
	APIKeyDecryptFailed bool
}

// ChannelMonitorListParams 列表查询过滤参数。
type ChannelMonitorListParams struct {
	Page     int
	PageSize int
	Provider string
	Enabled  *bool
	Search   string
}

// ChannelMonitorCreateParams 创建参数。
type ChannelMonitorCreateParams struct {
	Name             string
	Provider         string
	APIMode          string
	Endpoint         string
	APIKey           string
	PrimaryModel     string
	ExtraModels      []string
	GroupName        string
	GroupID          *int64
	ShowGroupRate    *bool
	CredentialMode   string
	Enabled          bool
	IntervalSeconds  int
	JitterSeconds    int
	MaxProbeAttempts int
	CreatedBy        int64
	TemplateID       *int64
	ExtraHeaders     map[string]string
	BodyOverrideMode string
	BodyOverride     map[string]any

	// 配额模式：CheckMode 空串默认 probe；quota/quota_probe 必须关联账号。
	CheckMode string
	AccountID *int64
}

// ChannelMonitorUpdateParams 更新参数（指针字段表示"未提供则不更新"）。
type ChannelMonitorUpdateParams struct {
	Name             *string
	Provider         *string
	APIMode          *string
	Endpoint         *string
	APIKey           *string // 空字符串表示不修改；非空字符串覆盖
	PrimaryModel     *string
	ExtraModels      *[]string
	GroupName        *string
	GroupID          *int64
	ClearGroup       bool
	ShowGroupRate    *bool
	Enabled          *bool
	IntervalSeconds  *int
	JitterSeconds    *int
	MaxProbeAttempts *int
	// 自定义快照字段：指针为 nil 表示不更新，非 nil 覆盖
	// TemplateID *(*int64)：用 ** 表达三态：nil=不更新；&nil=清空；&&id=设为 id。
	// 简化处理：用 ClearTemplate 显式标志 + TemplateID（普通指针）
	TemplateID       *int64
	ClearTemplate    bool // true 时无视 TemplateID，把监控的 template_id 置空
	ExtraHeaders     *map[string]string
	BodyOverrideMode *string
	BodyOverride     *map[string]any

	// 配额模式：CheckMode nil = 不更新；AccountID nil = 不更新，
	// 指向 0 = 清空关联（退回 probe 模式时由 CheckMode 分支兜底）。
	CheckMode *string
	AccountID *int64
}

// CheckResult 单个模型一次检测的结果。
type CheckResult struct {
	Model     string
	Status    string // operational / degraded / failed / error / unknown
	LatencyMs *int
	// TTFTMs is the elapsed time until the first non-empty text delta.
	// It is nil when the probe produced no text delta or predates streaming.
	TTFTMs        *int
	PingLatencyMs *int
	Message       string
	CheckedAt     time.Time
	// AccountSwitchCount is internal monitor metadata and is never returned
	// by the public monitor APIs.
	AccountSwitchCount int `json:"-"`
	// RetryCount is the number of extra requests in this probe round.
	RetryCount           int `json:"-"`
	monitorID            int64
	requestID            string
	failureStage         string
	httpStatus           int
	finishReason         string
	retryBudgetExhausted bool
	// Quota 配额模式附带快照（quota 模式唯一数据；quota_probe 挂在主模型行）。
	Quota *domain.MonitorQuotaSnapshot
}

// NormalizeChannelMonitorTTFT 将历史或外部返回中的非正 TTFT 视为未知。
func NormalizeChannelMonitorTTFT(value *int) *int {
	if value == nil || *value <= 0 {
		return nil
	}
	return value
}

// UserMonitorView 用户只读视图：监控概览（含主模型最近状态 + 7d 可用率 + 附加模型最近状态）。
type UserMonitorView struct {
	ID                   int64
	Name                 string
	Provider             string
	GroupName            string
	PrimaryModel         string
	PrimaryStatus        string
	PrimaryLatencyMs     *int
	PrimaryTTFTMs        *int
	PrimaryCacheRate     *float64 // nil when usage cannot be attributed or samples are insufficient
	PrimaryPingLatencyMs *int     // 主模型最近一次 ping 延迟
	Availability         float64  // 当前选择窗口，0-100
	Availability7d       float64  // 兼容字段，0-100
	ExtraModels          []ExtraModelStatus
	Timeline             []UserMonitorTimelinePoint // 主模型最近 N 个历史点（按 checked_at DESC，最新在前）
	ShowGroupRate        bool
	CurrentPublicRate    *float64
	AveragePublicRate    *float64
	RateObservedSince    *time.Time
	RateRangeStart       *time.Time
	RateRangeEnd         *time.Time
	RateTrend            []PublicRateTrendPoint
	// LatestQuota 主模型最近一次配额快照；channel_monitor_show_quota=false
	// 时由 handler 服务端剥离。
	LatestQuota *domain.MonitorQuotaSnapshot
}

// UserMonitorTimelinePoint 用户视图 timeline 单点数据（去除 message 以减小响应体）。
type UserMonitorTimelinePoint struct {
	Status        string    `json:"status"`
	LatencyMs     *int      `json:"latency_ms"`
	TTFTMs        *int      `json:"ttft_ms"`
	PingLatencyMs *int      `json:"ping_latency_ms"`
	CheckedAt     time.Time `json:"checked_at"`
}

// ExtraModelStatus 附加模型最近一次状态。
type ExtraModelStatus struct {
	Model     string
	Status    string
	LatencyMs *int
	TTFTMs    *int
}

// UserMonitorDetail 用户只读视图：监控详情（含全部模型 7d/15d/30d 可用率与平均延迟）。
type UserMonitorDetail struct {
	ID                int64
	Name              string
	Provider          string
	GroupName         string
	Models            []ModelDetail
	ShowGroupRate     bool
	CurrentPublicRate *float64
	AveragePublicRate *float64
	RateObservedSince *time.Time
	RateRangeStart    *time.Time
	RateRangeEnd      *time.Time
	RateTrend         []PublicRateTrendPoint
}

// ModelDetail 单个模型的可用率/延迟统计。
type ModelDetail struct {
	Model           string
	LatestStatus    string
	LatestLatencyMs *int
	Availability24h float64 // 0-100
	Availability7d  float64 // 0-100
	Availability15d float64
	Availability30d float64
	AvgLatency7dMs  *int
}

// ChannelMonitorHistoryRow 历史记录入库行（service 层向 repository 提交的数据）。
type ChannelMonitorHistoryRow struct {
	MonitorID     int64
	Model         string
	Status        string
	LatencyMs     *int
	TTFTMs        *int
	PingLatencyMs *int
	Message       string
	CheckedAt     time.Time
	Quota         *domain.MonitorQuotaSnapshot
}

// ChannelMonitorHistoryEntry 历史记录查询返回行（含 ent 主键 ID）。
type ChannelMonitorHistoryEntry struct {
	ID            int64
	Model         string
	Status        string
	LatencyMs     *int
	TTFTMs        *int
	PingLatencyMs *int
	Message       string
	CheckedAt     time.Time
	Quota         *domain.MonitorQuotaSnapshot
}

// ChannelMonitorLatest 最近一次检测的简明信息（用于 UserMonitorView 聚合）。
type ChannelMonitorLatest struct {
	Model         string
	Status        string
	LatencyMs     *int
	TTFTMs        *int
	PingLatencyMs *int
	CheckedAt     time.Time
	Quota         *domain.MonitorQuotaSnapshot
}

// ChannelMonitorAvailability 单个模型在某窗口内的可用率与平均延迟（用于 UserMonitorDetail 聚合）。
type ChannelMonitorAvailability struct {
	Model             string
	WindowDays        int
	TotalChecks       int
	OperationalChecks int // operational + degraded 视为可用
	AvailabilityPct   float64
	AvgLatencyMs      *int
}

// MonitorStatusSummary 监控状态聚合（admin list 用，单次 repo 查询消除前端 N+1）。
// PrimaryStatus / PrimaryLatencyMs 描述主模型最近状态；Availability7d 是主模型 7 天可用率；
// ExtraModels 描述附加模型最近状态（用于 hover 展示）。
type MonitorStatusSummary struct {
	PrimaryStatus    string // 空字符串表示无历史
	PrimaryLatencyMs *int
	PrimaryTTFTMs    *int
	Availability24h  *float64 // nil if no primary-model probe in the past 24 hours
	Availability7d   float64  // 0-100，无历史时为 0
	ExtraModels      []ExtraModelStatus
	LatestQuota      *domain.MonitorQuotaSnapshot // 主模型最近配额快照（配额模式）
}
