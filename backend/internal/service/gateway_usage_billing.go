package service

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	pkghttputil "github.com/Wei-Shaw/sub2api/internal/pkg/httputil"
	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
	"github.com/shopspring/decimal"
)

func (s *GatewayService) getUserGroupRateMultiplier(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) float64 {
	multiplier, _ := s.resolveUserGroupRateMultiplierWithExplicitZero(ctx, userID, groupID, groupDefaultMultiplier)
	return multiplier
}

func (s *GatewayService) resolveUserGroupRateMultiplierWithExplicitZero(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) (float64, bool) {
	r := s.ResolveUserGroupPricing(ctx, userID, groupID, groupDefaultMultiplier)
	return r.Multiplier, r.ExplicitZero
}

// ResolveUserGroupPricing returns the same decision used for usage billing.
func (s *GatewayService) ResolveUserGroupPricing(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) UserGroupRateResolution {
	if rate, ok := BillingRateSnapshotFromContext(ctx); ok && rate.Matches(userID, groupID) {
		return UserGroupRateResolution{Multiplier: rate.Multiplier, ExplicitZero: rate.ExplicitZero, Source: rate.RateSource, ActivityConfigVersion: rate.RateConfigVersion}
	}
	if s == nil {
		return UserGroupRateResolution{Multiplier: groupDefaultMultiplier, Source: UserGroupRateSourceGroupDefault}
	}
	resolver := s.userGroupRateResolver
	if resolver == nil {
		resolver = newUserGroupRateResolver(
			s.userGroupRateRepo,
			s.userGroupRateCache,
			resolveUserGroupRateCacheTTL(s.cfg),
			&s.userGroupRateSF,
			"service.gateway",
		)
	}
	return resolver.ResolveWithProvenance(ctx, userID, groupID, groupDefaultMultiplier)
}

// ResolveUserGroupRateMultiplier resolves the same cached multiplier used by usage billing.
func (s *GatewayService) ResolveUserGroupRateMultiplier(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) float64 {
	return s.getUserGroupRateMultiplier(ctx, userID, groupID, groupDefaultMultiplier)
}

// RecordUsageInput 记录使用量的输入参数。
// 异步 worker 只接收计费所需快照，不能持有 ParsedRequest/RequestBodyRef 这类大请求体引用。
type RecordUsageInput struct {
	// ForwardFailed preserves the forwarding outcome for partial-usage billing.
	ForwardFailed      bool
	Result             *ForwardResult
	APIKey             *APIKey
	User               *User
	Account            *Account
	Subscription       *UserSubscription  // 可选：订阅信息
	PricingAt          time.Time          // token 售价固定时刻；零值保持既有的记录时刻语义
	InboundEndpoint    string             // 入站端点（客户端请求路径）
	UpstreamEndpoint   string             // 上游端点（标准化后的上游路径）
	UserAgent          string             // 请求的 User-Agent
	IPAddress          string             // 请求的客户端 IP 地址
	SessionID          string             // 客户端显式会话标识（session_id / X-Session-Id 等请求头），仅用于用量行会话关联
	RequestPayloadHash string             // 请求体语义哈希，用于降低 request_id 误复用时的静默误去重风险
	ForceCacheBilling  bool               // 强制缓存计费：将 input_tokens 转为 cache_read 计费（用于粘性会话切换）
	CyberBlocked       bool               // 上游安全策略/Safeguard 命中：写入 request_type=cyber
	APIKeyService      APIKeyQuotaUpdater // 可选：用于更新API Key配额
	QuotaPlatform      string             // user×platform 配额计量平台：handler 在请求 ctx 内经 QuotaPlatform() 算定后传入（后扣运行在 worker 池 background ctx 上，取不到 ForcePlatform）

	ChannelUsageFields // 渠道映射信息（由 handler 在 Forward 前解析）
}

// GatewayCyberPolicyUsageInput carries fields for recording a cyber/safeguard
// usage row when GatewayService.Forward* exited with an error and nil result.
type GatewayCyberPolicyUsageInput struct {
	APIKey             *APIKey
	Account            *Account
	Subscription       *UserSubscription
	QuotaPlatform      string
	RequestID          string
	Model              string
	UpstreamModel      string
	PricingAt          time.Time
	Stream             bool
	InputTokens        int
	OutputTokens       int
	InboundEndpoint    string
	UpstreamEndpoint   string
	UserAgent          string
	IPAddress          string
	SessionID          string
	RequestPayloadHash string
	APIKeyService      APIKeyQuotaUpdater
	ChannelUsageFields
}

// RecordCyberPolicyUsageLog writes a request_type=cyber usage row on the
// Anthropic/generic billing pipeline when an upstream safeguard rejection
// terminated Forward before normal RecordUsage ran.
func (s *GatewayService) RecordCyberPolicyUsageLog(ctx context.Context, in GatewayCyberPolicyUsageInput) {
	if s == nil || in.APIKey == nil || in.APIKey.User == nil || in.Account == nil || strings.TrimSpace(in.Model) == "" {
		return
	}
	upstreamModel := strings.TrimSpace(in.UpstreamModel)
	if upstreamModel == "" {
		if mapped := strings.TrimSpace(in.ChannelMappedModel); mapped != "" {
			upstreamModel = in.Account.GetMappedModel(mapped)
		} else {
			upstreamModel = in.Account.GetMappedModel(in.Model)
		}
	}
	result := &ForwardResult{
		RequestID:     in.RequestID,
		Model:         in.Model,
		UpstreamModel: upstreamModel,
		Stream:        in.Stream,
		Usage: ClaudeUsage{
			InputTokens:  in.InputTokens,
			OutputTokens: in.OutputTokens,
		},
	}
	if err := s.RecordUsage(ctx, &RecordUsageInput{
		Result:             result,
		APIKey:             in.APIKey,
		User:               in.APIKey.User,
		Account:            in.Account,
		Subscription:       in.Subscription,
		PricingAt:          in.PricingAt,
		InboundEndpoint:    in.InboundEndpoint,
		UpstreamEndpoint:   in.UpstreamEndpoint,
		UserAgent:          in.UserAgent,
		IPAddress:          in.IPAddress,
		SessionID:          in.SessionID,
		RequestPayloadHash: in.RequestPayloadHash,
		CyberBlocked:       true,
		ForwardFailed:      true,
		APIKeyService:      in.APIKeyService,
		QuotaPlatform:      in.QuotaPlatform,
		ChannelUsageFields: in.ChannelUsageFields,
	}); err != nil {
		logger.LegacyPrintf("service.gateway", "cyber/safeguard usage record failed: request_id=%s err=%v", in.RequestID, err)
	}
}

// APIKeyQuotaUpdater defines the interface for updating API Key quota and rate limit usage
type APIKeyQuotaUpdater interface {
	UpdateQuotaUsed(ctx context.Context, apiKeyID int64, cost float64) error
	UpdateRateLimitUsage(ctx context.Context, apiKeyID int64, cost float64) error
}

type apiKeyAuthCacheInvalidator interface {
	InvalidateAuthCacheByKey(ctx context.Context, key string)
}

type usageLogBestEffortWriter interface {
	CreateBestEffort(ctx context.Context, log *UsageLog) error
}

// postUsageBillingParams 统一扣费所需的参数
type postUsageBillingParams struct {
	Cost                  *CostBreakdown
	User                  *User
	APIKey                *APIKey
	Account               *Account
	Subscription          *UserSubscription
	RequestPayloadHash    string
	IsSubscriptionBill    bool
	AccountRateMultiplier float64
	APIKeyService         APIKeyQuotaUpdater
	Platform              string // 来自 APIKey 关联 Group 的平台标识
	// SimpleModeKeyRateLimitOnly opts the request into the simple-mode billing
	// path that records only API-key 5h/1d/7d window usage. It must not trigger
	// balance, subscription, account, platform, or lifetime-key-quota effects.
	SimpleModeKeyRateLimitOnly bool
	// DeductionKey identifies the committed billing request for balance-low
	// notification dedup. It is set from the billing command so replays of the
	// same deduction keep one notification key, while a later deduction that
	// crosses the threshold again gets its own key.
	DeductionKey string
	quotaTracked bool
}

var ErrSimpleModeKeyRateLimitBillingUnavailable = errors.New("simple mode api key rate-limit billing unavailable")

func simpleModeKeyRateLimitBillingEnabled(cfg *config.Config, apiKey *APIKey) bool {
	return cfg != nil && cfg.RunMode == config.RunModeSimple && cfg.SimpleModeKeyRateLimitEnabled && apiKey != nil && apiKey.HasRateLimits()
}

// PlatformFromAPIKey 从 APIKey 关联的 Group 推导 platform 名称。
// apiKey 为 nil 或 Group 信息缺失时返回空串（调用方据此 short-circuit quota 累加）。
// 导出供 handler 层调用。
func PlatformFromAPIKey(apiKey *APIKey) string {
	if apiKey == nil || apiKey.Group == nil {
		return ""
	}
	return apiKey.Group.Platform
}

// QuotaPlatform 返回 user×platform 配额计量使用的平台标识。
// 强制平台路由（如 /antigravity）优先按 ctx 中的 ForcePlatform 计量，否则回退到
// APIKey 关联 Group 的平台。
//
// 注意：必须用带 ForcePlatform 的请求 context 调用（如 handler 的 c.Request.Context()）。
// 后扣运行在 worker 池的 background ctx 上没有 ForcePlatform，因此后扣平台由 handler
// 预先算定、经 RecordUsageInput.QuotaPlatform 传入，不要在后扣链路用 worker ctx 调用本函数。
func QuotaPlatform(ctx context.Context, apiKey *APIKey) string {
	if ctx != nil {
		if fp, ok := ctx.Value(ctxkey.ForcePlatform).(string); ok && fp != "" {
			return fp
		}
	}
	if platform, ok := ResolvedTargetPlatformFromContext(ctx); ok {
		return platform
	}
	platform := PlatformFromAPIKey(apiKey)
	if platform == PlatformComposite {
		return ""
	}
	return platform
}

func (p *postUsageBillingParams) shouldDeductAPIKeyQuota() bool {
	return p.quotaMeterCost() > 0 && p.APIKey.Quota > 0 && p.APIKeyService != nil
}

func (p *postUsageBillingParams) shouldUpdateRateLimits() bool {
	return p.quotaMeterCost() > 0 && p.APIKey.HasRateLimits() && p.APIKeyService != nil
}

func (p *postUsageBillingParams) quotaMeterCost() float64 {
	if p == nil || p.Cost == nil {
		return 0
	}
	if p.Cost.QuotaMeterCostSet {
		return p.Cost.QuotaMeterCost
	}
	// Backward compatibility for callers/tests constructing CostBreakdown directly.
	return p.Cost.ActualCost
}

func (p *postUsageBillingParams) shouldUpdateAccountQuota() bool {
	return p.Cost.TotalCost > 0 && p.Account.SupportsAccountQuota() && p.Account.HasAnyQuotaLimit()
}

// postUsageBilling is the legacy fallback billing path used when the unified
// billing repo is unavailable (nil). Production uses applyUsageBilling → repo.Apply
// for atomic billing. This path only runs in tests or degraded mode.
func postUsageBilling(ctx context.Context, p *postUsageBillingParams, deps *billingDeps) {
	billingCtx, cancel := detachedBillingContext(ctx)
	defer cancel()

	cost := p.Cost

	if p.IsSubscriptionBill {
		// Subscription usage tracked by ActualCost so group rate multiplier
		// consumes the quota at the expected speed.
		if cost.ActualCost > 0 {
			if err := deps.userSubRepo.IncrementUsage(billingCtx, p.Subscription.ID, cost.ActualCost); err != nil {
				slog.Error("increment subscription usage failed", "subscription_id", p.Subscription.ID, "error", err)
			}
		}
	} else {
		if cost.ActualCost > 0 {
			if err := deps.userRepo.DeductBalance(billingCtx, p.User.ID, cost.ActualCost); err != nil {
				slog.Error("deduct balance failed", "user_id", p.User.ID, "error", err)
			} else if deps.billingCacheService != nil {
				if err := deps.billingCacheService.InvalidateUserBalance(billingCtx, p.User.ID); err != nil {
					slog.Warn("invalidate balance cache after legacy deduction failed", "user_id", p.User.ID, "error", err)
				}
			}
		}
	}

	if p.shouldDeductAPIKeyQuota() {
		if err := p.APIKeyService.UpdateQuotaUsed(billingCtx, p.APIKey.ID, p.quotaMeterCost()); err != nil {
			slog.Error("update api key quota failed", "api_key_id", p.APIKey.ID, "error", err)
		}
	}

	if p.shouldUpdateRateLimits() {
		if err := p.APIKeyService.UpdateRateLimitUsage(billingCtx, p.APIKey.ID, p.quotaMeterCost()); err != nil {
			slog.Error("update api key rate limit usage failed", "api_key_id", p.APIKey.ID, "error", err)
		}
	}

	if p.shouldUpdateAccountQuota() {
		accountCost := cost.TotalCost * p.AccountRateMultiplier
		if err := deps.accountRepo.IncrementQuotaUsed(billingCtx, p.Account.ID, accountCost); err != nil {
			slog.Error("increment account quota used failed", "account_id", p.Account.ID, "cost", accountCost, "error", err)
		}
	}

	// Platform quota 累加（legacy 兜底路径）：仅对 standard（余额）模式生效；订阅模式豁免；仅对有 limit 的用户写
	//   - HasUserPlatformQuotaLimit 守卫:与正常路径对齐，无 limit 公司跳过
	//   - 新增 Redis 同步写:enforcement 走 Redis，legacy 路径也必须同步写，否则 preflight 看不到消费
	//   - flusher_enabled=false（降级）:保留原有同步直写 DB
	//   - flusher_enabled=true:跳过直写 DB，由 flusher 异步批量刷（markDirty 在 IncrementUserPlatformQuotaUsage 内部完成）
	//   - 失败仅记 ALERT log + counter，不阻断主扣费流程
	if !p.quotaTracked && !p.IsSubscriptionBill && p.Platform != "" && p.quotaMeterCost() > 0 && p.User != nil && deps.userPlatformQuotaRepo != nil {
		if deps.billingCacheService.HasUserPlatformQuotaLimit(billingCtx, p.User.ID, p.Platform) {
			deps.billingCacheService.IncrementUserPlatformQuotaUsage(p.User.ID, p.Platform, p.quotaMeterCost())
			if deps.cfg == nil || !deps.cfg.Database.UserPlatformQuotaFlusherEnabled {
				// 降级路径:flusher 未启用时保留原有同步直写 DB
				if err := deps.userPlatformQuotaRepo.IncrementUsageWithReset(billingCtx, p.User.ID, p.Platform, p.quotaMeterCost(), time.Now().UTC()); err != nil {
					userPlatformQuotaDBIncrLegacyErrorTotal.Add(1)
					logger.LegacyPrintf("service.gateway", "ALERT: legacy incr user platform quota DB failed user=%d platform=%s cost=%f: %v", p.User.ID, p.Platform, cost.ActualCost, err)
				}
			}
			// flusher_enabled=true:不直写 DB，flusher 异步批量刷
		}
	}

	// NOTE: finalizePostUsageBilling is NOT called here to avoid double-queuing
	// cache updates. The legacy path does DB writes directly; the finalize path
	// does cache queue + notifications. Notifications are dispatched separately
	// by the caller after recording the usage log.
}

func resolveUsageBillingRequestID(ctx context.Context, upstreamRequestID string) string {
	// Forced durable money-event IDs must win over client/local context IDs so
	// standalone web_search / async video cannot collapse under a reused client id.
	if requestID := strings.TrimSpace(upstreamRequestID); requestID != "" {
		if isForcedUsageBillingRequestID(requestID) {
			return requestID
		}
	}
	if ctx != nil {
		if clientRequestID, _ := ctx.Value(ctxkey.ClientRequestID).(string); strings.TrimSpace(clientRequestID) != "" {
			return "client:" + strings.TrimSpace(clientRequestID)
		}
		if requestID, _ := ctx.Value(ctxkey.RequestID).(string); strings.TrimSpace(requestID) != "" {
			return "local:" + strings.TrimSpace(requestID)
		}
	}
	if requestID := strings.TrimSpace(upstreamRequestID); requestID != "" {
		return requestID
	}
	return "generated:" + generateRequestID()
}

func isForcedUsageBillingRequestID(requestID string) bool {
	id := strings.TrimSpace(requestID)
	return strings.HasPrefix(id, "web_search:") ||
		strings.HasPrefix(id, "grok-video:") ||
		strings.HasPrefix(id, "grok_audio:") ||
		strings.HasPrefix(id, "grok_realtime:") ||
		strings.HasPrefix(id, GeminiCachedContentUsageRequestIDPrefix)
}

// StableGrokAudioBillingRequestID is the durable usage_logs / dedup key for one
// voice HTTP call (TTS/STT). Prefer an upstream request id when present.
func StableGrokAudioBillingRequestID(upstreamRequestID string) string {
	upstreamRequestID = strings.TrimSpace(upstreamRequestID)
	if strings.HasPrefix(upstreamRequestID, "grok_audio:") {
		return upstreamRequestID
	}
	if upstreamRequestID == "" {
		upstreamRequestID = generateRequestID()
	}
	return "grok_audio:" + upstreamRequestID
}

// StableGrokRealtimeBillingRequestID is the durable usage_logs / dedup key for
// one realtime WebSocket session.
func StableGrokRealtimeBillingRequestID(sessionID string) string {
	sessionID = strings.TrimSpace(sessionID)
	if strings.HasPrefix(sessionID, "grok_realtime:") {
		return sessionID
	}
	if sessionID == "" {
		sessionID = generateRequestID()
	}
	return "grok_realtime:" + sessionID
}

func resolveUsageBillingPayloadFingerprint(ctx context.Context, requestPayloadHash string) string {
	if payloadHash := strings.TrimSpace(requestPayloadHash); payloadHash != "" {
		return payloadHash
	}
	if ctx != nil {
		if clientRequestID, _ := ctx.Value(ctxkey.ClientRequestID).(string); strings.TrimSpace(clientRequestID) != "" {
			return "client:" + strings.TrimSpace(clientRequestID)
		}
		if requestID, _ := ctx.Value(ctxkey.RequestID).(string); strings.TrimSpace(requestID) != "" {
			return "local:" + strings.TrimSpace(requestID)
		}
	}
	return ""
}

func buildUsageBillingCommand(requestID string, usageLog *UsageLog, p *postUsageBillingParams) *UsageBillingCommand {
	if p == nil || p.Cost == nil || p.APIKey == nil || p.User == nil || p.Account == nil {
		return nil
	}

	cmd := &UsageBillingCommand{
		RequestID:          requestID,
		APIKeyID:           p.APIKey.ID,
		UserID:             p.User.ID,
		AccountID:          p.Account.ID,
		AccountType:        p.Account.Type,
		RequestPayloadHash: strings.TrimSpace(p.RequestPayloadHash),
	}
	if usageLog != nil {
		cmd.Model = usageLog.Model
		cmd.BillingType = usageLog.BillingType
		cmd.InputTokens = usageLog.InputTokens
		cmd.OutputTokens = usageLog.OutputTokens
		cmd.CacheCreationTokens = usageLog.CacheCreationTokens
		cmd.CacheReadTokens = usageLog.CacheReadTokens
		cmd.ImageCount = usageLog.ImageCount
		if usageLog.ServiceTier != nil {
			cmd.ServiceTier = *usageLog.ServiceTier
		}
		if usageLog.ReasoningEffort != nil {
			cmd.ReasoningEffort = *usageLog.ReasoningEffort
		}
		if usageLog.SubscriptionID != nil {
			cmd.SubscriptionID = usageLog.SubscriptionID
		}
	}

	if p.SimpleModeKeyRateLimitOnly {
		if p.Cost.ActualCost > 0 && p.APIKey.HasRateLimits() {
			cmd.APIKeyRateLimitCost = p.Cost.ActualCost
		}
		cmd.Normalize()
		return cmd
	}

	// Record subscription / balance cost using ActualCost so the group (and any
	// user-specific) rate multiplier consumes subscription quota at the expected
	// speed. TotalCost remains the raw (pre-multiplier) value; downstream guards
	// on "> 0" still correctly skip free subscriptions (RateMultiplier == 0).
	if p.IsSubscriptionBill && p.Subscription != nil && p.Cost.TotalCost > 0 {
		cmd.SubscriptionID = &p.Subscription.ID
		cmd.SubscriptionCost = p.Cost.ActualCost
	} else if p.Cost.ActualCost > 0 {
		cmd.BalanceCost = p.Cost.ActualCost
	}

	if p.shouldDeductAPIKeyQuota() {
		cmd.APIKeyQuotaCost = p.quotaMeterCost()
	}
	if p.shouldUpdateRateLimits() {
		cmd.APIKeyRateLimitCost = p.quotaMeterCost()
	}
	if p.shouldUpdateAccountQuota() {
		cmd.AccountQuotaCost = p.Cost.TotalCost * p.AccountRateMultiplier
		cmd.AccountQuotaHasDailyLimit = p.Account.GetQuotaDailyLimit() > 0
		cmd.AccountQuotaHasWeeklyLimit = p.Account.GetQuotaWeeklyLimit() > 0
	}

	cmd.Normalize()
	return cmd
}

func applyUsageBilling(ctx context.Context, requestID string, usageLog *UsageLog, p *postUsageBillingParams, deps *billingDeps, repo UsageBillingRepository) (bool, error) {
	if releaseLedger.Load() != nil {
		return settleReleaseUsage(ctx, buildUsageBillingCommand(requestID, usageLog, p), usageLog, p, deps, repo)
	}
	if p == nil || deps == nil {
		return false, nil
	}

	if billing := deps.billingCacheService; billing != nil && !p.SimpleModeKeyRateLimitOnly && !p.IsSubscriptionBill && p.Platform != "" && p.quotaMeterCost() > 0 {
		if journal := billing.ordinaryQuota.Load(); journal != nil {
			if p.User == nil || p.APIKey == nil || p.Account == nil || deps.userPlatformQuotaRepo == nil || repo == nil || strings.TrimSpace(requestID) == "" {
				journal.failed.Store(true)
				return false, ErrBillingServiceUnavailable
			}
			return journal.track(requestID, p.APIKey.ID, p.User.ID, p.Platform, p.quotaMeterCost(), func() (bool, error) {
				params := *p
				params.quotaTracked = true
				applied, err := applyOrdinaryUsageBilling(ctx, requestID, usageLog, &params, deps, repo)
				if err != nil || !applied {
					return applied, err
				}
				quotaCtx, cancel := detachedBillingContext(ctx)
				defer cancel()
				if billing.HasUserPlatformQuotaLimit(quotaCtx, p.User.ID, p.Platform) {
					return true, billing.incrementPlatformQuota(p.User.ID, p.Platform, p.quotaMeterCost())
				}
				return true, nil
			})
		}
	}
	return applyOrdinaryUsageBilling(ctx, requestID, usageLog, p, deps, repo)
}

func applyOrdinaryUsageBilling(ctx context.Context, requestID string, usageLog *UsageLog, p *postUsageBillingParams, deps *billingDeps, repo UsageBillingRepository) (bool, error) {
	cmd := buildUsageBillingCommand(requestID, usageLog, p)
	if cmd != nil {
		p.DeductionKey = balanceNotifyDeductionKey(cmd.APIKeyID, cmd.RequestID)
	}
	if cmd == nil || cmd.RequestID == "" || repo == nil {
		if p.SimpleModeKeyRateLimitOnly {
			return false, ErrSimpleModeKeyRateLimitBillingUnavailable
		}
		// The legacy path is only a fallback for standard billing. Simple mode
		// must retain request-id deduplication and never bill other balances.
		postUsageBilling(ctx, p, deps)
		return true, nil
	}

	applyCtx, cancelApply := detachedBillingContext(ctx)
	start := time.Now()
	result, err := repo.Apply(applyCtx, cmd)
	cancelApply()
	if err != nil {
		slog.Warn("billing.settlement_failed", "request_id", requestID, "elapsed_ms", time.Since(start).Milliseconds(), "error", err)
		return false, err
	}
	slog.Debug("billing.settlement_completed", "request_id", requestID, "elapsed_ms", time.Since(start).Milliseconds())

	if result == nil && p.quotaTracked {
		return false, errors.New("unknown ordinary billing outcome")
	}
	if result == nil || !result.Applied {
		deps.deferredService.ScheduleLastUsedUpdate(p.Account.ID)
		return false, nil
	}

	// Apply 可能在按用户合并的结算通道中排队，结算后的缓存同步使用独立的超时。
	billingCtx, cancel := detachedBillingContext(ctx)
	defer cancel()

	if result.APIKeyQuotaExhausted {
		if invalidator, ok := p.APIKeyService.(apiKeyAuthCacheInvalidator); ok && p.APIKey != nil && p.APIKey.Key != "" {
			invalidator.InvalidateAuthCacheByKey(billingCtx, p.APIKey.Key)
		}
	}

	finalizePostUsageBilling(billingCtx, p, deps, result)
	return true, nil
}

func finalizePostUsageBilling(ctx context.Context, p *postUsageBillingParams, deps *billingDeps, result *UsageBillingApplyResult) {
	if p == nil || p.Cost == nil || deps == nil {
		return
	}

	if p.SimpleModeKeyRateLimitOnly {
		// Simple-mode key windows are DB-authoritative during preflight. Clear
		// any Redis snapshot after the committed increment as a best-effort aid
		// when switching back to standard mode. Enforcement here never relies on
		// successful cache invalidation.
		if p.APIKey != nil && deps.billingCacheService != nil {
			if err := deps.billingCacheService.InvalidateAPIKeyRateLimit(ctx, p.APIKey.ID); err != nil {
				logger.LegacyPrintf("service.gateway", "Warning: invalidate simple-mode api key rate-limit cache failed for key %d: %v", p.APIKey.ID, err)
			}
		}
		deps.deferredService.ScheduleLastUsedUpdate(p.Account.ID)
		return
	}

	if p.IsSubscriptionBill {
		if p.Cost.ActualCost > 0 && p.User != nil && p.APIKey != nil && p.APIKey.GroupID != nil {
			deps.billingCacheService.QueueUpdateSubscriptionUsage(p.User.ID, *p.APIKey.GroupID, p.Cost.ActualCost)
		}
	} else if p.Cost.ActualCost > 0 && p.User != nil {
		syncBalanceCacheAfterDeduction(ctx, p, deps, result)
	}

	if p.quotaMeterCost() > 0 && p.APIKey != nil && p.APIKey.HasRateLimits() && deps.billingCacheService != nil {
		deps.billingCacheService.QueueUpdateAPIKeyRateLimitUsage(p.APIKey.ID, p.quotaMeterCost())
	}

	deps.deferredService.ScheduleLastUsedUpdate(p.Account.ID)

	// Platform quota 累加：仅在 standard（余额）模式生效；订阅模式豁免；仅对有 limit 的用户写
	// Redis 同步写 + flusher 异步批量刷（flag=true）；关闭 flusher 时在用量任务内有界持久化：
	//   - HasUserPlatformQuotaLimit 守卫:无 limit 的公司跳过,避免无效写入 + 浪费 Redis 容量
	//   - Redis 同步:确保下次 preflight 立即看到最新 usage,把 TOCTOU 超支窗口
	//     限制在并发 in-flight 请求数量内（旧实现的异步入队会让超支无限累积直到 worker 处理）
	//   - 关闭 flusher 时在当前 worker 或同步溢出调用内写 DB，不派生后台 goroutine
	//   - flusher_enabled=true:不直写 DB,由 flusher 异步批量刷（markDirty 已在 IncrementUserPlatformQuotaUsage 内部完成）
	if !p.quotaTracked && !p.IsSubscriptionBill && p.Platform != "" && p.quotaMeterCost() > 0 && p.User != nil && deps.userPlatformQuotaRepo != nil && deps.billingCacheService != nil {
		if deps.billingCacheService.HasUserPlatformQuotaLimit(ctx, p.User.ID, p.Platform) {
			deps.billingCacheService.IncrementUserPlatformQuotaUsage(p.User.ID, p.Platform, p.quotaMeterCost())
			if deps.cfg == nil || !deps.cfg.Database.UserPlatformQuotaFlusherEnabled {
				persistPostUsagePlatformQuota(ctx, deps.userPlatformQuotaRepo, p.User.ID, p.Platform, p.quotaMeterCost())
			}
		}
	}

	if deps.balanceNotifyService != nil {
		deps.balanceNotifyService.submitUsageNotifications(p, deps, result)
	}
}

// A committed charge must still attempt quota persistence if the request/worker
// context expired. Bound that independent attempt, and keep failures observable;
// this path has no durable retry queue.
func persistPostUsagePlatformQuota(ctx context.Context, repo UserPlatformQuotaRepository, userID int64, platform string, cost float64) (failure error) {
	base := context.Background()
	if ctx != nil {
		base = context.WithoutCancel(ctx)
	}
	dbCtx, cancel := context.WithTimeout(base, 5*time.Second)
	defer cancel()
	defer func() {
		if r := recover(); r != nil {
			userPlatformQuotaDBIncrErrorTotal.Add(1)
			failure = errors.New("platform quota persistence panic")
			logger.LegacyPrintf("service.gateway", "ALERT: panic persisting user platform quota user=%d platform=%s: %v", userID, platform, r)
		}
	}()
	if err := repo.IncrementUsageWithReset(dbCtx, userID, platform, cost, time.Now().UTC()); err != nil {
		userPlatformQuotaDBIncrErrorTotal.Add(1)
		logger.LegacyPrintf("service.gateway", "ALERT: incr user platform quota DB failed user=%d platform=%s cost=%f: %v", userID, platform, cost, err)
		return err
	}
	return nil
}

func syncBalanceCacheAfterDeduction(ctx context.Context, p *postUsageBillingParams, deps *billingDeps, result *UsageBillingApplyResult) {
	if p == nil || p.Cost == nil || p.User == nil || deps == nil || deps.billingCacheService == nil {
		return
	}
	if result != nil && result.NewBalance != nil && deps.billingCacheService.balanceBelowEligibilityThreshold(*result.NewBalance) {
		if err := deps.billingCacheService.InvalidateUserBalance(ctx, p.User.ID); err != nil {
			slog.Warn("invalidate balance cache after exhausted deduction failed",
				"user_id", p.User.ID,
				"new_balance", *result.NewBalance,
				"balance_overdrafted", result.BalanceOverdrafted,
				"error", err,
			)
		}
		return
	}
	if deps.billingCacheService.InflightReservationEnabled() {
		// 在途预留开启时同步扣减余额缓存：计费任务结束后才会释放预留，
		// 必须保证此时准入读取的缓存余额已反映本次扣费，否则释放与扣减之间
		// 仍存在「在途=0 且余额未扣」的窗口。本函数运行在计费 worker 中，不在请求热路径。
		err := deps.billingCacheService.DeductBalanceCache(ctx, p.User.ID, p.Cost.ActualCost)
		if err == nil {
			return
		}
		logger.LegacyPrintf("service.gateway", "Warning: sync deduct balance cache failed for user %d, falling back to queue: %v", p.User.ID, err)
	}
	deps.billingCacheService.QueueDeductBalance(p.User.ID, p.Cost.ActualCost)
}

// notifyBalanceLow sends balance low notification after deduction.
// When result.NewBalance is available (from DB transaction RETURNING), it is used directly
// to reconstruct oldBalance, avoiding stale Redis reads and concurrent-deduction races.
func notifyBalanceLow(ctx context.Context, p *postUsageBillingParams, deps *billingDeps, result *UsageBillingApplyResult) {
	defer func() {
		if r := recover(); r != nil {
			slog.Error("panic in notifyBalanceLow", "recover", r)
		}
	}()
	if p.IsSubscriptionBill || p.Cost.ActualCost <= 0 || p.User == nil || deps.balanceNotifyService == nil {
		slog.Debug("notifyBalanceLow: skipped",
			"is_subscription", p.IsSubscriptionBill,
			"actual_cost", p.Cost.ActualCost,
			"user_nil", p.User == nil,
			"service_nil", deps.balanceNotifyService == nil,
		)
		return
	}

	oldBalance, newBalance := resolveBalanceTransition(p, result)
	slog.Debug("notifyBalanceLow: calling CheckBalanceAfterDeduction",
		"user_id", p.User.ID,
		"old_balance", oldBalance,
		"new_balance", newBalance,
		"cost", p.Cost.ActualCost,
		"notify_enabled", p.User.BalanceNotifyEnabled,
		"threshold", p.User.BalanceNotifyThreshold,
		"result_has_new_balance", result != nil && result.NewBalance != nil,
	)
	deps.balanceNotifyService.checkBalanceTransitionWithKey(ctx, p.User, oldBalance, newBalance, p.DeductionKey)
}

// resolveBalanceTransition returns the balance before and after this deduction.
// With the DB transaction result, the new balance is the committed value and the
// old balance adds back the same 8-decimal quantized amount the transaction
// deducted (UsageBillingCommand.Normalize), in decimal, so old - new equals the
// real deduction. Re-deriving either side from the unquantized float cost can
// put a balance that actually crossed the threshold on the wrong side of it.
func resolveBalanceTransition(p *postUsageBillingParams, result *UsageBillingApplyResult) (oldBalance, newBalance float64) {
	if result != nil && result.NewBalance != nil {
		newBalance = *result.NewBalance
		deducted := decimal.NewFromFloat(QuantizeUsageBillingAmount(p.Cost.ActualCost))
		oldBalance, _ = decimal.NewFromFloat(newBalance).Add(deducted).Round(UsageBillingMonetaryScale).Float64()
		return oldBalance, newBalance
	}
	// Legacy fallback: snapshot balance from request context
	return p.User.Balance, p.User.Balance - p.Cost.ActualCost
}

// notifyAccountQuota sends account quota threshold notification after increment.
// When result.QuotaState is available (from DB transaction RETURNING), it is passed directly
// to avoid a separate DB read that may see stale or concurrently-modified data.
func notifyAccountQuota(ctx context.Context, p *postUsageBillingParams, deps *billingDeps, result *UsageBillingApplyResult) {
	defer func() {
		if r := recover(); r != nil {
			slog.Error("panic in notifyAccountQuota", "recover", r)
		}
	}()
	if p.Cost.TotalCost <= 0 || p.Account == nil || !p.Account.SupportsAccountQuota() || !p.Account.HasAnyQuotaLimit() || deps.balanceNotifyService == nil {
		slog.Debug("notifyAccountQuota: skipped",
			"total_cost", p.Cost.TotalCost,
			"account_nil", p.Account == nil,
			"supports_account_quota", p.Account != nil && p.Account.SupportsAccountQuota(),
			"has_quota_limit", p.Account != nil && p.Account.HasAnyQuotaLimit(),
			"service_nil", deps.balanceNotifyService == nil,
		)
		return
	}
	accountCost := p.Cost.TotalCost * p.AccountRateMultiplier
	var quotaState *AccountQuotaState
	if result != nil {
		quotaState = result.QuotaState
		// 本应累加却无递增后状态（账号已删除，计数被跳过）：没有新用量，不做阈值判定。
		if quotaState == nil && p.shouldUpdateAccountQuota() {
			return
		}
	}
	slog.Debug("notifyAccountQuota: calling CheckAccountQuotaAfterIncrement",
		"account_id", p.Account.ID,
		"account_cost", accountCost,
		"has_quota_state", quotaState != nil,
	)
	deps.balanceNotifyService.CheckAccountQuotaAfterIncrement(ctx, p.Account, accountCost, quotaState)
}

func detachedBillingContext(ctx context.Context) (context.Context, context.CancelFunc) {
	base := context.Background()
	if ctx != nil {
		base = context.WithoutCancel(ctx)
	}
	return context.WithTimeout(base, postUsageBillingTimeout)
}

func detachStreamUpstreamContext(ctx context.Context, stream bool) (context.Context, context.CancelFunc) {
	if ctx == nil {
		return context.Background(), func() {}
	}
	if !stream {
		// 非流式默认随客户端取消；入口显式开启后台等待时改为解绑，并用其专属上限。
		if drain := NonStreamDisconnectDrainFromContext(ctx); drain != nil {
			return pkghttputil.DetachUpstreamContext(ctx, drain.Timeout), func() {}
		}
		return ctx, func() {}
	}
	return pkghttputil.DetachUpstreamContext(ctx), func() {}
}

func detachUpstreamContext(ctx context.Context, drainTimeout ...time.Duration) (context.Context, context.CancelFunc) {
	if ctx == nil {
		return context.Background(), func() {}
	}
	return pkghttputil.DetachUpstreamContext(ctx, drainTimeout...), func() {}
}

// billingDeps 扣费逻辑依赖的服务（由各 gateway service 提供）
type billingDeps struct {
	usageLogRepo          UsageLogRepository
	accountRepo           AccountRepository
	userRepo              UserRepository
	userSubRepo           UserSubscriptionRepository
	billingCacheService   *BillingCacheService
	deferredService       *DeferredService
	balanceNotifyService  *BalanceNotifyService
	userPlatformQuotaRepo UserPlatformQuotaRepository
	cfg                   *config.Config
}

func (s *GatewayService) billingDeps() *billingDeps {
	return &billingDeps{
		usageLogRepo:          s.usageLogRepo,
		accountRepo:           s.accountRepo,
		userRepo:              s.userRepo,
		userSubRepo:           s.userSubRepo,
		billingCacheService:   s.billingCacheService,
		deferredService:       s.deferredService,
		balanceNotifyService:  s.balanceNotifyService,
		userPlatformQuotaRepo: s.userPlatformQuotaRepo,
		cfg:                   s.cfg,
	}
}

func writeUsageLogBestEffort(ctx context.Context, repo UsageLogRepository, usageLog *UsageLog, logKey string) {
	if releaseLedger.Load() != nil {
		if _, err := settleReleaseUsage(ctx, nil, usageLog, nil, &billingDeps{usageLogRepo: repo}, nil); err != nil {
			logger.LegacyPrintf(logKey, "Durable usage log pending: %v", err)
		}
		return
	}
	if repo == nil || usageLog == nil {
		return
	}
	usageCtx, cancel := detachedBillingContext(ctx)
	defer cancel()

	if writer, ok := repo.(usageLogBestEffortWriter); ok {
		if err := writer.CreateBestEffort(usageCtx, usageLog); err != nil {
			logger.LegacyPrintf(logKey, "Create usage log failed: %v", err)
			// 计费已在此前完成，日志必须落库：dropped（批处理队列超时）同样走同步兜底，
			// 否则会出现“已扣费但无 usage_log”的对账缺口（issue #3656）。
			// 重复写入由 usage_logs 的 ON CONFLICT (request_id, api_key_id) DO NOTHING 防护。
			fallbackCtx := usageCtx
			if usageCtx.Err() != nil {
				// usageCtx 已耗尽（best-effort 入队阻塞到期限）：换新的 detached 窗口，避免兜底必然失败。
				var fallbackCancel context.CancelFunc
				fallbackCtx, fallbackCancel = detachedBillingContext(context.Background())
				defer fallbackCancel()
			}
			if _, syncErr := repo.Create(fallbackCtx, usageLog); syncErr != nil {
				logger.LegacyPrintf(logKey, "Create usage log sync fallback failed: %v", syncErr)
			}
		}
		return
	}

	if _, err := repo.Create(usageCtx, usageLog); err != nil {
		logger.LegacyPrintf(logKey, "Create usage log failed: %v", err)
	}
}

// RecordUsage 记录使用量并扣费（或更新订阅用量）
func (s *GatewayService) RecordUsage(ctx context.Context, input *RecordUsageInput) error {
	if input == nil {
		return errors.New("gateway usage input is nil")
	}
	if input.Result != nil {
		input.ChannelUsageFields = CustomizedChannelUsageFields(ctx, input.ChannelUsageFields, input.Result.UpstreamModel)
	}
	billingAPIKey := ChannelCustomizationBillingAPIKey(ctx, input.APIKey)
	billingSubscription := ChannelCustomizationBillingSubscription(ctx, input.Subscription)
	return s.recordUsageCore(ctx, &recordUsageCoreInput{
		Result:             input.Result,
		ForwardFailed:      input.ForwardFailed,
		APIKey:             billingAPIKey,
		User:               input.User,
		Account:            input.Account,
		Subscription:       billingSubscription,
		PricingAt:          input.PricingAt,
		InboundEndpoint:    input.InboundEndpoint,
		UpstreamEndpoint:   input.UpstreamEndpoint,
		UserAgent:          input.UserAgent,
		IPAddress:          input.IPAddress,
		SessionID:          input.SessionID,
		RequestPayloadHash: input.RequestPayloadHash,
		ForceCacheBilling:  input.ForceCacheBilling,
		CyberBlocked:       input.CyberBlocked,
		APIKeyService:      input.APIKeyService,
		QuotaPlatform:      input.QuotaPlatform,
		ChannelUsageFields: input.ChannelUsageFields,
	})
}

// recordUsageCoreInput 是 recordUsageCore 的公共输入字段，从两种输入结构体中提取。
type recordUsageCoreInput struct {
	ForwardFailed      bool
	Result             *ForwardResult
	APIKey             *APIKey
	User               *User
	Account            *Account
	Subscription       *UserSubscription
	PricingAt          time.Time
	InboundEndpoint    string
	UpstreamEndpoint   string
	UserAgent          string
	IPAddress          string
	SessionID          string
	RequestPayloadHash string
	ForceCacheBilling  bool
	CyberBlocked       bool
	APIKeyService      APIKeyQuotaUpdater
	QuotaPlatform      string
	ChannelUsageFields
}

// responseModelBillingCostEpsilon 吸收两次成本计算之间的浮点末位误差，
// 避免同价模型因浮点误差被判成"更贵"而白白放弃采纳。
const responseModelBillingCostEpsilon = 1e-12

// responseModelBillingDeclaration 返回可用于计费的上游响应模型；返回空字符串表示
// 必须沿用基线计费模型。两条计费主干（Anthropic 系 / OpenAI 系）共用本准入判断。
//
// 渠道把 billing_model_source 设为 response_model，等于把"按哪个模型计价"的一部分
// 决定权交给上游，因此准入条件必须收紧：
//   - 只在渠道显式开启该模式时生效，其余模式一律不看响应模型；
//   - 一次请求内出现过互相冲突的模型声明时不采纳（无法确定上游究竟服务了哪个模型）；
//   - 图片 / 视频 / 网页搜索 / 语音 / 搜索附加费这类按次按量计费的请求不采纳：它们按张、
//     按秒、按次定价，与本模式的 token 定价准入检查不是同一套价格表，混用会让一个只验过
//     token 价的模型名去决定媒体单价。新增按次计费形态时必须同步扩这个入参。
//
// 调用方还必须额外满足两条：模型能被价格表确定性识别（见
// hasIdentifiedResponseModelPricing / hasIdentifiedOpenAIResponsePricing），以及通过
// responseModelBillingAdoptable 的成本准入。
func responseModelBillingDeclaration(source, responseModel string, conflict, mediaBilled bool) string {
	if source != BillingModelSourceResponse || conflict || mediaBilled {
		return ""
	}
	return strings.TrimSpace(responseModel)
}

// responseModelBillingAdoptable 判定按响应模型重算出的成本能否取代基线成本。
// 三条不变式，任一不满足都必须沿用基线（即开启本模式前的既有行为）：
//
//  1. 不得更贵——上游声明永远不能抬高用户费用；epsilon 吸收两次计算之间的浮点末位误差。
//  2. 不得把一笔本应计费的请求归零。价格表里存在把 token 价显式写成 0 的条目
//     （TokenPricingAbsent 只在 input/output 价**都缺失**时才为真，显式 0 算"有价"因而
//     能通过确定性识别那道门），放任归零等于让上游自报一个免费模型名就能白嫖。
//     基线本身就是 0 时不受影响，采纳与否都不改变金额。
//  3. 不得把计费从管理员显式配置的渠道定价切到全局价格表。渠道定价查表只做精确键与
//     前缀通配、**不剥日期后缀**，而全局价格表的确定性识别**会剥** 8 位日期后缀；上游
//     普遍自报带日期的模型 ID（如 claude-opus-4-5-20251101），若允许跨源比较，渠道加价
//     会被这类自报名字静默绕过。管理员若确实想让降级目标享受折扣，为它显式配一条渠道
//     定价即可——那是一次可审计的显式授权。
func responseModelBillingAdoptable(baseline, response *CostBreakdown, baselineChannelPriced, responseChannelPriced bool) bool {
	if baseline == nil || response == nil {
		return false
	}
	if response.TotalCost > baseline.TotalCost+responseModelBillingCostEpsilon {
		return false
	}
	if response.TotalCost <= 0 && baseline.TotalCost > 0 {
		return false
	}
	return !baselineChannelPriced || responseChannelPriced
}

// logResponseModelBillingApplied 记录一次实际生效的响应模型计费切换。
// 本模式下的少收由上游声明驱动，必须留下可审计痕迹；计费基准未变时不记录，避免刷屏。
func logResponseModelBillingApplied(component string, account *Account, requestID, baselineModel, responseModel string, baselineCost, responseCost *CostBreakdown) {
	baselineModel = strings.TrimSpace(baselineModel)
	responseModel = strings.TrimSpace(responseModel)
	if strings.EqualFold(baselineModel, responseModel) {
		return
	}
	attrs := []any{
		"component", component,
		"request_id", strings.TrimSpace(requestID),
		"baseline_model", baselineModel,
		"response_model", responseModel,
	}
	if baselineCost != nil && responseCost != nil {
		attrs = append(attrs, "baseline_cost", baselineCost.TotalCost, "billed_cost", responseCost.TotalCost)
	}
	if account != nil {
		attrs = append(attrs, "platform", account.Platform, "account_id", account.ID)
	}
	slog.Info("billing.response_model_applied", attrs...)
}

// recordUsageCore 是 RecordUsage 的核心实现。
// usagePricingContext 把组合分组的定价作用域限定到本次请求实际服务的平台。后扣运行在
// worker 池的 background ctx 上，取不到请求期的目标平台；handler 已在请求 ctx 内把它算定
// 为 QuotaPlatform（账号池请求为选中账号的平台）。各平台渠道定价严格独立，不能按组合
// 分组的回退顺序取到其他平台的价格。
func usagePricingContext(ctx context.Context, apiKey *APIKey, quotaPlatform string) context.Context {
	if ctx == nil || apiKey == nil || apiKey.Group == nil || apiKey.Group.Platform != PlatformComposite {
		return ctx
	}
	if _, ok := ResolvedTargetPlatformFromContext(ctx); ok {
		return ctx
	}
	if platform := strings.TrimSpace(quotaPlatform); isConcreteRequestPlatform(platform) {
		return WithResolvedTargetPlatform(ctx, platform)
	}
	return ctx
}

func effectiveUsageQuotaPlatform(platform string, apiKey *APIKey, account *Account) string {
	if platform == "" {
		platform = PlatformFromAPIKey(apiKey)
		if platform == PlatformComposite && account != nil {
			platform = account.Platform
		}
	}
	return platform
}

func (s *GatewayService) recordUsageCore(ctx context.Context, input *recordUsageCoreInput) error {
	result := input.Result
	apiKey := input.APIKey
	user := input.User
	account := input.Account
	subscription := input.Subscription
	quotaPlatform := effectiveUsageQuotaPlatform(input.QuotaPlatform, apiKey, account)
	ctx = usagePricingContext(ctx, apiKey, quotaPlatform)
	if err := s.billingCacheService.validateSettlementRate(ctx, user, apiKey, result.RequestID); err != nil {
		return err
	}
	if account != nil && result != nil {
		MaybeAutoDisableOpenAIOAuthModel(ctx, s.settingService, s.accountRepo, account, result.Model, upstreamSentModel(result.Model, result.UpstreamModel), result.UpstreamResponseModel, result.UpstreamResponseModelConflict)
	}
	if !input.ForwardFailed && result != nil && (!result.ClientDisconnect || result.UpstreamCompleted) && !result.UpstreamIncomplete {
		ReportUpstreamTrafficSuccess(ctx, account, http.StatusOK)
	}
	ApplyForwardImageBillingResolution(result)
	logServiceTierBillingDowngrade("service.gateway", account, result.RequestID, ApplyForwardServiceTierBillingResolution(result))

	// 强制缓存计费：将 input_tokens 转为 cache_read_input_tokens
	// 用于粘性会话切换时的特殊计费处理
	if input.ForceCacheBilling && result.Usage.InputTokens > 0 {
		logger.LegacyPrintf("service.gateway", "force_cache_billing: %d input_tokens → cache_read_input_tokens (account=%d)",
			result.Usage.InputTokens, account.ID)
		result.Usage.CacheReadInputTokens += result.Usage.InputTokens
		result.Usage.InputTokens = 0
	}

	// Cache TTL Override: 确保计费时 token 分类与账号设置一致。
	// 账号级设置优先；全局 1h 请求注入开启时，默认把 usage 计费归回 5m。
	cacheTTLOverridden := false
	if overrideTarget, ok := s.resolveCacheTTLUsageOverrideTarget(ctx, account); ok {
		applyCacheTTLOverride(&result.Usage, overrideTarget)
		cacheTTLOverridden = (result.Usage.CacheCreation5mTokens + result.Usage.CacheCreation1hTokens) > 0
	}

	multiplier, imageMultiplier, pricingAt, zeroRate := s.recordUsageMultipliers(ctx, apiKey, user, input.PricingAt)
	billingModel := s.recordUsageBillingModel(ctx, apiKey, account, result, input.ChannelUsageFields)
	cacheStorageCost := s.cacheStorageCost(ctx, result, billingModel)

	// 确定 RequestedModel（渠道映射前的原始模型）
	requestedModel := result.Model
	if input.OriginalModel != "" {
		requestedModel = input.OriginalModel
	}

	// 计算费用
	cost := s.calculateRecordUsageCost(ctx, result, apiKey, billingModel, multiplier, imageMultiplier, pricingAt)
	// response_model：按上游成功响应自报的模型计费（渠道显式开启才生效）。
	// 采纳条件见 responseModelBillingDeclaration + hasIdentifiedResponseModelPricing
	// + responseModelBillingAdoptable。任一条件不满足都静默回落基线，即开启本模式前的
	// 既有行为。响应模型与基线同名时直接跳过：重算必然同价，白跑一次定价解析。
	if responseModel := responseModelBillingDeclaration(
		input.BillingModelSource,
		result.UpstreamResponseModel,
		result.UpstreamResponseModelConflict,
		result.ImageCount > 0 || result.AudioUsage != nil || result.SearchCount > 0 || result.CacheStorageTokenHours > 0 ||
			(result.geminiGroundingQueryCount > 0 && configuredGeminiGroundingPrice(apiKey) != nil),
	); responseModel != "" && !strings.EqualFold(responseModel, strings.TrimSpace(billingModel)) {
		if identified, responseChannelPriced := s.hasIdentifiedResponseModelPricing(ctx, responseModel, apiKey); identified &&
			(!accountServesHostedModels(account) || !strings.Contains(strings.ToLower(responseModel), "claude") || responseChannelPriced) {
			responseCost := s.calculateRecordUsageCost(ctx, result, apiKey, responseModel, multiplier, imageMultiplier, pricingAt)
			baselineChannelPriced := s.resolveChannelPricing(ctx, billingModel, apiKey) != nil
			if responseModelBillingAdoptable(cost, responseCost, baselineChannelPriced, responseChannelPriced) {
				// billingModel 到此为止只是定价查表的入参，后续流程只消费 cost，
				// 因此这里不改写它，改由日志记录实际生效的计费基准。
				logResponseModelBillingApplied("service.gateway", account, result.RequestID, billingModel, responseModel, cost, responseCost)
				cost = responseCost
			}
		}
	}
	s.applyRecordUsageQuotaMeterCost(ctx, result, apiKey, billingModel, pricingAt, zeroRate, cost)

	// 判断计费方式：订阅模式 vs 余额模式
	isSubscriptionBilling := subscription != nil && apiKey.Group != nil && apiKey.Group.IsSubscriptionType()
	billingType := BillingTypeBalance
	if isSubscriptionBilling {
		billingType = BillingTypeSubscription
	}

	// 创建使用日志
	accountRateMultiplier := account.BillingRateMultiplier()
	usageLog := s.buildRecordUsageLog(ctx, input, result, apiKey, user, account, subscription,
		requestedModel, multiplier, imageMultiplier, accountRateMultiplier, billingType, cacheTTLOverridden, cost)

	// 计算账号统计定价费用（使用最终上游模型匹配自定义规则）。纯存储费不是一次模型请求，
	// 账号统计成本回落 total_cost（官方存储价）。
	if result.ExternalSearchRecorded {
		zero := 0.0
		usageLog.AccountStatsCost = &zero
	} else if apiKey.GroupID != nil && !isCacheStorageOnlyResult(result) {
		applyAccountStatsCost(ctx, usageLog, s.channelService, s.billingService,
			account.ID, *apiKey.GroupID, result.UpstreamModel, result.Model,
			// Anthropic's input_tokens excludes cache_read and cache_creation (billed separately);
			// OpenAI gateway uses actualInputTokens which also excludes cache_read for the same reason.
			result.Usage.billingUsageTokens(),
			cost.TotalCost-cacheStorageCost, pricingAt,
			accountStatsLongContextPricingEnabled(nil), result.upstreamPriceFactor(),
		)
		addCacheStorageToAccountStatsCost(usageLog, cacheStorageCost)
	}
	usageLog.UpstreamCostUnknown = cost.PricingUnavailable && usageLog.AccountStatsCost == nil

	simpleModeKeyRateLimitOnly := simpleModeKeyRateLimitBillingEnabled(s.cfg, apiKey)
	if s.cfg != nil && s.cfg.RunMode == config.RunModeSimple && !simpleModeKeyRateLimitOnly {
		writeUsageLogBestEffort(ctx, s.usageLogRepo, usageLog, "service.gateway")
		logger.LegacyPrintf("service.gateway", "[SIMPLE MODE] Usage recorded (not billed): user=%d, tokens=%d", usageLog.UserID, usageLog.TotalTokens())
		s.deferredService.ScheduleLastUsedUpdate(account.ID)
		return nil
	}

	requestID := usageLog.RequestID
	applied, billingErr := applyUsageBilling(ctx, requestID, usageLog, &postUsageBillingParams{
		Cost:                       cost,
		User:                       user,
		APIKey:                     apiKey,
		Account:                    account,
		Subscription:               subscription,
		RequestPayloadHash:         resolveUsageBillingPayloadFingerprint(ctx, input.RequestPayloadHash),
		IsSubscriptionBill:         isSubscriptionBilling && !simpleModeKeyRateLimitOnly,
		AccountRateMultiplier:      accountRateMultiplier,
		APIKeyService:              input.APIKeyService,
		Platform:                   quotaPlatform,
		SimpleModeKeyRateLimitOnly: simpleModeKeyRateLimitOnly,
	}, s.billingDeps(), s.usageBillingRepo)
	if releaseLedger.Load() != nil {
		return billingErr
	}

	if billingErr != nil && !applied {
		usageLog.ActualCost = 0
	}
	writeUsageLogBestEffort(ctx, s.usageLogRepo, usageLog, "service.gateway")

	return billingErr
}

// recordUsageMultipliers 返回 token / 图片售价倍率（用户专属 > 分组默认 > 系统默认，token 倍率叠加高峰因子）
// 与计价时刻、是否显式零倍率；pricingAt 为零值时取当前时刻。
func (s *GatewayService) recordUsageMultipliers(ctx context.Context, apiKey *APIKey, user *User, pricingAt time.Time) (float64, float64, time.Time, bool) {
	multiplier := 1.0
	zeroRate := false
	if s.cfg != nil {
		multiplier = s.cfg.Default.RateMultiplier
	}
	if apiKey.GroupID != nil && apiKey.Group != nil {
		multiplier = apiKey.Group.RateMultiplier
		if user != nil {
			multiplier, zeroRate = s.resolveUserGroupRateMultiplierWithExplicitZero(ctx, user.ID, *apiKey.GroupID, multiplier)
		}
	}
	if user != nil && apiKey.GroupID == nil {
		if rate, ok := BillingRateSnapshotFromContext(ctx); ok && rate.Matches(user.ID, 0) {
			multiplier = rate.Multiplier
		}
	}
	// 高峰因子按请求时刻现算，不并入 getUserGroupRateMultiplier，以免污染 user:group 倍率缓存。
	if pricingAt.IsZero() {
		pricingAt = timezone.Now()
	}
	multiplier, imageMultiplier := computePeakAwareMultipliersForUser(apiKey, multiplier, pricingAt, zeroRate)
	if zeroRate {
		multiplier, imageMultiplier = 0, 0
	}
	return multiplier, imageMultiplier, pricingAt, zeroRate
}

// applyRecordUsageQuotaMeterCost 让报价与落账共同保留显式零倍率用户的分组原价配额计量。
func (s *GatewayService) applyRecordUsageQuotaMeterCost(ctx context.Context, result *ForwardResult, apiKey *APIKey, billingModel string, pricingAt time.Time, zeroRate bool, cost *CostBreakdown) {
	if cost == nil {
		return
	}
	cost.QuotaMeterCost = cost.ActualCost
	cost.QuotaMeterCostSet = true
	if apiKey.Group != nil && apiKey.GroupID != nil && zeroRate {
		groupText, groupImage := computePeakAwareMultipliers(apiKey, apiKey.Group.RateMultiplier, pricingAt)
		if meter := s.calculateRecordUsageCost(ctx, result, apiKey, billingModel, groupText, groupImage, pricingAt); meter != nil {
			cost.QuotaMeterCost = meter.ActualCost
		}
	}
}

// recordUsageBillingModel 按计费模型来源、composite 规则与无价兜底确定计费模型。
// account 用于识别托管模型上游（CN 供应商 / OpenCode Go / Ollama Cloud，见
// accountServesHostedModels）：其请求名只是入站别名，计费须按实际转发的模型。
func (s *GatewayService) recordUsageBillingModel(ctx context.Context, apiKey *APIKey, account *Account, result *ForwardResult, fields ChannelUsageFields) string {
	isCompositeGroup := apiKey != nil && apiKey.Group != nil && apiKey.Group.Platform == PlatformComposite
	concreteBillingModel := forwardResultBillingModel(result.Model, result.UpstreamModel)
	hostedModels := accountServesHostedModels(account)
	if hostedModels {
		// 托管模型上游（composite 跨族池经 generic 链转发的 CN / Ollama Cloud 账号）
		// 按实际转发的模型计费，与 OpenAI 链 result.BillingModel 同口径。
		concreteBillingModel = forwardResultBillingModel(result.UpstreamModel, result.Model)
	} else if isCompositeGroup && strings.TrimSpace(result.UpstreamModel) != "" &&
		!strings.EqualFold(strings.TrimSpace(result.Model), strings.TrimSpace(result.UpstreamModel)) &&
		(s.billingService == nil || !s.billingService.HasIdentifiedPositiveTokenPricing(result.Model)) {
		// composite 账号池/账号映射不改写请求体 model：result.Model 仍是未识别公开别名
		//（如 haiku-pro）或 $0 占位条目（如 gemini-flash-experimental）时，实际转发模型
		// 在 UpstreamModel；真实已识别标准模型（如 claude-sonnet-4-5）保持按请求模型计费。
		concreteBillingModel = strings.TrimSpace(result.UpstreamModel)
	}
	billingModel := concreteBillingModel
	if fields.BillingModelSource == BillingModelSourceChannelMapped && fields.ChannelMappedModel != "" &&
		(!hostedModels || fields.ChannelMappedModel != fields.OriginalModel) {
		billingModel = fields.ChannelMappedModel
	}
	if fields.BillingModelSource == BillingModelSourceRequested && fields.OriginalModel != "" {
		billingModel = fields.OriginalModel
	}
	// composite 分组的公开别名（如 all/claude）会经 OriginalModel/ChannelMappedModel
	// 进入上面的来源覆盖：任意别名查无价会静默落 $0，含家族词的别名则被价格表的
	// 家族模糊匹配错计（如 Opus 流量按 Sonnet 兜底价）。除非管理员为别名显式配置了
	// 渠道定价（OpenRouter 式自定价），composite 请求一律按实际转发的具体模型计费。
	_, customizationMapped := ChannelCustomizationModelFromContext(ctx)
	if !customizationMapped && isCompositeGroup {
		billingModel = s.compositeBillableModel(ctx, apiKey, billingModel, concreteBillingModel)
	}
	// 通用兜底（与 OpenAI 路径的 usageBillingModelCandidates 语义对齐）：
	// 选定模型查不到任何价格时回退到实际转发的具体模型。已定价流量不受影响。
	if !customizationMapped {
		billingModel = s.billableModelWithFallback(ctx, apiKey, billingModel, result.UpstreamModel, result.Model)
	}
	if hostedModels && !customizationMapped {
		// 与 OpenAI 链 filterCNProviderBillingModelCandidates 一致：claude-* 名不会被
		// 托管上游真正服务，未显式配置分组/渠道单价（含带单价的 "*" 卡，排除纯倍率卡）时
		// 不得落入全局 Claude 价卡；候选全部落空则走零成本告警。
		billingModel = firstUsageBillingModel(dropUnpricedClaudeBillingCandidates(
			usageBillingModelCandidates(billingModel, concreteBillingModel),
			func(model string) bool {
				return hasExplicitChannelOrGroupRate(s.resolveChannelPricing(ctx, model, apiKey))
			},
		))
	}
	return billingModel
}

// cacheStoragePrice 返回计费模型的显式缓存存储单价；普通映射可回退到实际转发模型与请求模型，
// 自定义渠道保留原模型计费，不以目标模型价格替代。
func (s *GatewayService) cacheStoragePrice(ctx context.Context, result *ForwardResult, billingModel string) float64 {
	if s.billingService == nil {
		return 0
	}
	models := []string{billingModel, result.UpstreamModel, result.Model}
	if _, customized := ChannelCustomizationModelFromContext(ctx); customized {
		models = []string{billingModel}
	}
	for _, model := range models {
		if strings.TrimSpace(model) == "" {
			continue
		}
		if price := s.billingService.CacheStoragePricePerTokenHour(model); price > 0 {
			return price
		}
	}
	return 0
}

// cacheStorageCost 返回 result 的显式缓存存储费（USD，倍率前）。
func (s *GatewayService) cacheStorageCost(ctx context.Context, result *ForwardResult, billingModel string) float64 {
	if result.CacheStorageTokenHours <= 0 {
		return 0
	}
	return result.CacheStorageTokenHours * s.cacheStoragePrice(ctx, result, billingModel)
}

// isCacheStorageOnlyResult 判断 result 是否只有显式缓存存储费（延长有效期）：不含 token 用量，不算一次模型请求。
func isCacheStorageOnlyResult(result *ForwardResult) bool {
	u := result.Usage
	return result.CacheStorageTokenHours > 0 && u.InputTokens == 0 && u.OutputTokens == 0 &&
		u.CacheCreationInputTokens == 0 && u.CacheReadInputTokens == 0 && u.ImageOutputTokens == 0 &&
		result.ImageCount == 0 && result.AudioUsage == nil && result.SearchCount == 0
}

// CacheStoragePriced 判断 RecordUsage 对 input.Result 采用的计费模型（含回退候选）是否配置了显式缓存存储单价。
func (s *GatewayService) CacheStoragePriced(ctx context.Context, input *RecordUsageInput) bool {
	apiKey := ChannelCustomizationBillingAPIKey(ctx, input.APIKey)
	ctx = usagePricingContext(ctx, apiKey, effectiveUsageQuotaPlatform(input.QuotaPlatform, apiKey, input.Account))
	fields := CustomizedChannelUsageFields(ctx, input.ChannelUsageFields, input.Result.UpstreamModel)
	billingModel := s.recordUsageBillingModel(ctx, apiKey, input.Account, input.Result, fields)
	return s.cacheStoragePrice(ctx, input.Result, billingModel) > 0
}

// QuoteUsageCost 按与 RecordUsage 相同的倍率、计费模型与定价计算 input.Result 的应付金额（倍率后 USD），不记录也不扣费。
func (s *GatewayService) QuoteUsageCost(ctx context.Context, input *RecordUsageInput) float64 {
	if cost := s.QuoteUsageCosts(ctx, input); cost != nil {
		return cost.ActualCost
	}
	return 0
}

// QuoteUsageCosts 同时返回用户实付金额和 Key / 平台配额计量金额，不记录也不扣费。
func (s *GatewayService) QuoteUsageCosts(ctx context.Context, input *RecordUsageInput) *CostBreakdown {
	apiKey := ChannelCustomizationBillingAPIKey(ctx, input.APIKey)
	ctx = usagePricingContext(ctx, apiKey, effectiveUsageQuotaPlatform(input.QuotaPlatform, apiKey, input.Account))
	user := input.User
	if user == nil {
		user = apiKey.User
	}
	multiplier, imageMultiplier, pricingAt, zeroRate := s.recordUsageMultipliers(ctx, apiKey, user, input.PricingAt)
	fields := CustomizedChannelUsageFields(ctx, input.ChannelUsageFields, input.Result.UpstreamModel)
	billingModel := s.recordUsageBillingModel(ctx, apiKey, input.Account, input.Result, fields)
	cost := s.calculateRecordUsageCost(ctx, input.Result, apiKey, billingModel, multiplier, imageMultiplier, pricingAt)
	s.applyRecordUsageQuotaMeterCost(ctx, input.Result, apiKey, billingModel, pricingAt, zeroRate, cost)
	return cost
}

// addCacheStorageToAccountStatsCost 把显式缓存存储费按官方价叠加到账号统计成本。
// 账号统计定价只覆盖 token 部分；统计成本为空时成本统计回落 total_cost，其中已含存储费。
func addCacheStorageToAccountStatsCost(usageLog *UsageLog, storageCost float64) {
	if usageLog == nil || usageLog.AccountStatsCost == nil || storageCost <= 0 {
		return
	}
	cost := *usageLog.AccountStatsCost + storageCost
	usageLog.AccountStatsCost = &cost
}

// upstreamPriceFactorApplies 判断上游端点价格倍数是否作用于本次 token 费用：只作用于默认模型价（LiteLLM/fallback）。
// 管理员配置的分组价、渠道价视为最终价，不再叠加倍数，与账号统计成本只在默认价档位加价的口径一致。
func (s *GatewayService) upstreamPriceFactorApplies(ctx context.Context, result *ForwardResult, apiKey *APIKey, billingModel string) bool {
	if result.upstreamPriceFactor() == 1 {
		return false
	}
	return s.resolveChannelPricing(ctx, billingModel, apiKey) == nil
}

// applyUpstreamPriceFactor 把上游端点价格倍数作用于按 token 计费的费用，按次等其他计费模式不受影响。
func applyUpstreamPriceFactor(cost *CostBreakdown, result *ForwardResult) {
	if cost == nil || (cost.BillingMode != "" && cost.BillingMode != string(BillingModeToken)) {
		return
	}
	applyCostBreakdownMultiplier(cost, result.upstreamPriceFactor())
}

// calculateRecordUsageCost 根据请求类型计算费用。
func (s *GatewayService) calculateRecordUsageCost(
	ctx context.Context,
	result *ForwardResult,
	apiKey *APIKey,
	billingModel string,
	multiplier float64,
	imageMultiplier float64,
	pricingAt time.Time,
) *CostBreakdown {
	// 图片生成：渠道定价为 token 计费时走 token 路径，否则走图片计费。
	// 分组按张计费开关只对专用图片端点生效，混合请求仍按 token 计费。
	if result.ImageCount > 0 {
		if !imageCountBillingApplies(apiKey, result.ImageEndpoint) {
			if resolved := s.resolveChannelPricing(ctx, billingModel, apiKey); resolved != nil && resolved.Mode == BillingModeToken {
				// resolved 来自分组价或渠道价，是管理员配置的最终价，不叠加上游端点价格倍数。
				cost := s.calculateTokenCost(ctx, result, apiKey, billingModel, multiplier, pricingAt)
				applyIndependentImageTokenRate(apiKey, cost, multiplier, imageMultiplier)
				return cost
			}
		}
		return s.calculateImageCost(ctx, result, apiKey, billingModel, imageMultiplier)
	}

	// Voice audio (TTS / STT / realtime) when present on the forward result.
	if result.AudioUsage != nil {
		if resolved := s.resolveChannelPricing(ctx, billingModel, apiKey); resolved != nil &&
			resolved.Mode == BillingModePerRequest {
			gid := apiKey.Group.ID
			cost, err := s.billingService.CalculateCostUnified(CostInput{
				Ctx: ctx, Model: billingModel, GroupID: &gid, Group: apiKey.Group,
				UsageUnits: result.AudioUsage.DurationOrUnits, SizeTier: result.AudioUsage.Mode,
				RateMultiplier: multiplier, Resolver: s.resolver, Resolved: resolved,
				ReasoningEffort: optionalStringValue(result.ReasoningEffort),
			})
			if err == nil {
				return cost
			}
		}
		cfg := groupAudioPriceConfigFromAPIKey(apiKey)
		return s.billingService.CalculateAudioCost(result.AudioUsage.Mode, result.AudioUsage.DurationOrUnits, cfg, multiplier)
	}

	// Token 计费；SearchCount 为叠加 surcharge（不替代 token）。纯存储费不是一次模型请求，不计 token / 按次费用。
	var tokenCost *CostBreakdown
	if isCacheStorageOnlyResult(result) {
		tokenCost = &CostBreakdown{}
	} else {
		tokenCost = s.calculateTokenCost(ctx, result, apiKey, billingModel, multiplier, pricingAt)
		if s.upstreamPriceFactorApplies(ctx, result, apiKey, billingModel) {
			applyUpstreamPriceFactor(tokenCost, result)
		}
	}
	searchCount := result.SearchCount
	var price *float64
	if searchCount > 0 {
		price = groupSearchPricePer1kFromAPIKey(apiKey)
	} else if result.geminiGroundingQueryCount > 0 {
		price = configuredGeminiGroundingPrice(apiKey)
		if price != nil {
			searchCount = result.geminiGroundingQueryCount
		}
	}
	if searchCount > 0 {
		if price != nil && *price == 0 {
			logger.LegacyPrintf("service.gateway", "[Billing] search_price_per_1k explicit 0; search free group_model=%s count=%d", billingModel, searchCount)
		}
		searchCost := s.billingService.CalculateSearchCost(searchCount, price, multiplier)
		if searchCost != nil && (searchCost.TotalCost > 0 || searchCost.ActualCost > 0) {
			if tokenCost == nil {
				return searchCost
			}
			tokenCost.TotalCost += searchCost.TotalCost
			tokenCost.ActualCost += searchCost.ActualCost
		}
	}
	// 显式缓存存储费同为叠加 surcharge，与 token 费用使用同一计费模型与倍率。
	if storageCost := s.cacheStorageCost(ctx, result, billingModel); storageCost > 0 {
		if tokenCost == nil {
			tokenCost = &CostBreakdown{}
		}
		tokenCost.TotalCost += storageCost
		tokenCost.ActualCost += storageCost * multiplier
	}
	return tokenCost
}

// channelModelPricingHasExplicitRate 判断渠道/分组定价卡片是否显式配置了单价（而非仅配置倍率）。
func channelModelPricingHasExplicitRate(chPricing *ChannelModelPricing) bool {
	if chPricing == nil {
		return false
	}
	if channelModelPricingHasTopLevelTokenRate(chPricing) || chPricing.PerRequestPrice != nil {
		return true
	}
	for i := range chPricing.Intervals {
		if intervalHasConcreteTokenRate(&chPricing.Intervals[i]) || chPricing.Intervals[i].PerRequestPrice != nil {
			return true
		}
	}
	return false
}

// hasExplicitChannelOrGroupRate 判断解析到的定价是否来自显式填写了单价（含按次价与区间单价、
// 排除纯倍率卡）的分组或渠道定价卡。用于托管模型上游对 claude-* 的门禁：只要分组/渠道显式给了
// 单价（包括带单价的 "*" 统一计价卡），计费就走该卡而不会落入全局 Claude 目录价。
func hasExplicitChannelOrGroupRate(resolved *ResolvedPricing) bool {
	if resolved == nil || (resolved.Source != PricingSourceGroup && resolved.Source != PricingSourceChannel) {
		return false
	}
	return channelModelPricingHasExplicitRate(resolved.channelPricing)
}

// compositeAliasHasExplicitChannelPrice 判断公开别名是否具备针对该模型显式配置的渠道/分组定价
// （排除裸 "*" 全局通配卡片与无单价的纯倍率卡片，避免 "*" 卡片把别名误留作计费模型）。
// 与 lookupChannelPricingNormalized 对齐：同时支持字面名、Codex 归一化名与剥 ":tag" 名。
func compositeAliasHasExplicitChannelPrice(resolved *ResolvedPricing, model string) bool {
	if !hasExplicitChannelOrGroupRate(resolved) {
		return false
	}
	chPricing := resolved.channelPricing
	targets := make([]string, 0, 3)
	appendTarget := func(name string) {
		normalized := normalizeChannelPricingModelName(name)
		if normalized == "" {
			return
		}
		for _, existing := range targets {
			if existing == normalized {
				return
			}
		}
		targets = append(targets, normalized)
	}
	appendTarget(model)
	if codexNorm := normalizeKnownOpenAICodexModel(model); codexNorm != "" {
		appendTarget(codexNorm)
	}
	if stripped, ok := normalizePricingModelNameForLookup(model); ok {
		appendTarget(stripped)
	}
	for _, pattern := range chPricing.Models {
		p := normalizeChannelPricingModelName(pattern)
		if p == "" || p == "*" {
			continue
		}
		for _, target := range targets {
			if p == target {
				return true
			}
			if strings.HasSuffix(p, "*") && strings.HasPrefix(target, strings.TrimSuffix(p, "*")) {
				return true
			}
		}
	}
	return false
}

// compositeBillableModel 决定 composite 分组请求的计费模型：来源覆盖把计费模型
// 换成公开别名等非具体模型时，只有管理员为该名字显式配置了渠道定价才按其计费
// （OpenRouter 式自定价），否则回退到实际转发的具体模型，避免别名落入价格表的
// 家族模糊匹配（错价）或查无价（$0）。未发生来源覆盖时原样返回。
func (s *GatewayService) compositeBillableModel(ctx context.Context, apiKey *APIKey, billingModel, concreteBillingModel string) string {
	if concreteBillingModel == "" || billingModel == concreteBillingModel {
		return billingModel
	}
	if compositeAliasHasExplicitChannelPrice(s.resolveChannelPricing(ctx, billingModel, apiKey), billingModel) {
		return billingModel
	}
	logger.LegacyPrintf("service.gateway", "[Billing] composite billing model %q has no explicit channel pricing, billing by concrete model %q", billingModel, concreteBillingModel)
	return concreteBillingModel
}

// billableModelWithFallback 在选定计费模型（可能是 composite 公开别名或未定价的映射名）
// 查不到任何价格（渠道价与全局价均无）时，按序回退到实际转发的具体模型，避免静默 $0 计费。
// 所有候选都无价时保持原值，走既有的 warn + 零成本路径。
func (s *GatewayService) billableModelWithFallback(ctx context.Context, apiKey *APIKey, billingModel string, fallbacks ...string) string {
	if s.hasResolvableTokenPricing(ctx, billingModel, apiKey) {
		return billingModel
	}
	for _, fallback := range fallbacks {
		fallback = strings.TrimSpace(fallback)
		if fallback == "" || fallback == billingModel {
			continue
		}
		if s.hasResolvableTokenPricing(ctx, fallback, apiKey) {
			logger.LegacyPrintf("service.gateway", "[Billing] billing model %q has no pricing, falling back to concrete model %q", billingModel, fallback)
			return fallback
		}
	}
	return billingModel
}

// hasResolvableTokenPricing 判断模型是否能在渠道定价或全局价格表中解析出 token 价格。
func (s *GatewayService) hasResolvableTokenPricing(ctx context.Context, model string, apiKey *APIKey) bool {
	if strings.TrimSpace(model) == "" {
		return false
	}
	if s.resolveChannelPricing(ctx, model, apiKey) != nil {
		return true
	}
	if s.billingService == nil {
		return false
	}
	_, err := s.billingService.GetModelPricing(model)
	return err == nil
}

// HasCustomizationBillingPricing is the pre-forward guard for request-scoped
// model mapping: the public model, not its cheaper target, must be priced.
func (s *GatewayService) HasCustomizationBillingPricing(ctx context.Context, apiKey *APIKey, model string) bool {
	if s == nil || apiKey == nil || apiKey.Group == nil || strings.TrimSpace(model) == "" {
		return false
	}
	if s.resolveChannelPricing(ctx, model, apiKey) != nil {
		return true
	}
	return s.billingService != nil && s.billingService.HasIdentifiedTokenPricing(model)
}

// hasIdentifiedResponseModelPricing 判断上游自报的响应模型是否可以作为计费基准，
// 并回传它是否解析到了渠道级定价（供 responseModelBillingAdoptable 的跨定价源守卫使用，
// 避免为此再解析一次）。
// 与 hasResolvableTokenPricing 的区别是刻意更严：只接受管理员为该模型显式配置的
// 渠道定价，或价格表中能被确定性识别的条目；不接受按子串猜出来的系列兜底价。
// 详见 responseModelBillingDeclaration 的说明。
func (s *GatewayService) hasIdentifiedResponseModelPricing(ctx context.Context, model string, apiKey *APIKey) (identified bool, channelPriced bool) {
	if strings.TrimSpace(model) == "" {
		return false, false
	}
	if s.resolveChannelPricing(ctx, model, apiKey) != nil {
		return true, true
	}
	return s.billingService.HasIdentifiedTokenPricing(model), false
}

// resolveChannelPricing 检查指定模型是否存在渠道级别定价。
// 返回非 nil 的 ResolvedPricing 表示有渠道定价，nil 表示走默认定价路径。
func (s *GatewayService) resolveChannelPricing(ctx context.Context, billingModel string, apiKey *APIKey) *ResolvedPricing {
	if s.resolver == nil || apiKey.Group == nil {
		return nil
	}
	gid := apiKey.Group.ID
	resolved := s.resolver.Resolve(ctx, PricingInput{Model: billingModel, GroupID: &gid, Group: apiKey.Group})
	if resolved.Source == PricingSourceGroup || resolved.Source == PricingSourceChannel {
		return resolved
	}
	return nil
}

// calculateImageCost 计算图片生成费用：渠道级别定价优先，否则走按次计费。
func (s *GatewayService) calculateImageCost(
	ctx context.Context,
	result *ForwardResult,
	apiKey *APIKey,
	billingModel string,
	multiplier float64,
) *CostBreakdown {
	sizeTier := NormalizeImageBillingTierOrDefault(result.ImageSize)
	forcePerImage := imageCountBillingApplies(apiKey, result.ImageEndpoint)
	resolved := s.resolveChannelPricing(ctx, billingModel, apiKey)
	// 分组定价只有按次/图片模式才能按张结算。token 模式缺少 token 输入时会算出
	// $0，必须回落到分组图片价或默认图片价，避免开关开启后图片完全免费。
	if resolved != nil && resolved.Source == PricingSourceGroup &&
		(resolved.Mode == BillingModePerRequest || resolved.Mode == BillingModeImage) {
		gid := apiKey.Group.ID
		cost, err := s.billingService.CalculateCostUnified(CostInput{
			Ctx: ctx, Model: billingModel, GroupID: &gid, Group: apiKey.Group,
			RequestCount: result.ImageCount, SizeTier: sizeTier,
			RateMultiplier: multiplier, Resolver: s.resolver, Resolved: resolved,
			ReasoningEffort: optionalStringValue(result.ReasoningEffort),
		})
		if err == nil {
			return cost
		}
	}
	groupConfig := imagePriceConfigFromAPIKey(apiKey)
	if apiKeyHasConfiguredImagePrice(apiKey, sizeTier) {
		return s.billingService.CalculateImageCost(billingModel, sizeTier, result.ImageCount, groupConfig, multiplier)
	}
	if resolved != nil && resolved.Source == PricingSourceChannel {
		tokens := UsageTokens{
			InputTokens:       result.Usage.InputTokens,
			OutputTokens:      result.Usage.OutputTokens,
			ImageOutputTokens: result.Usage.ImageOutputTokens,
		}
		switch {
		case resolved.Mode == BillingModePerRequest || resolved.Mode == BillingModeImage:
			// 按次/图片模式按请求张数结算。Tokens 不参与计价，但尺寸档未命中时
			// calculatePerRequestCost 要用它匹配按上下文分档的单价，不能省略。
			gid := apiKey.Group.ID
			cost, err := s.billingService.CalculateCostUnified(CostInput{
				Ctx:             ctx,
				Model:           billingModel,
				GroupID:         &gid,
				Group:           apiKey.Group,
				Tokens:          tokens,
				RequestCount:    result.ImageCount,
				SizeTier:        sizeTier,
				ReasoningEffort: optionalStringValue(result.ReasoningEffort),
				RateMultiplier:  multiplier,
				Resolver:        s.resolver,
				Resolved:        resolved,
			})
			if err != nil {
				logger.LegacyPrintf("service.gateway", "Calculate image channel cost failed: %v", err)
				return &CostBreakdown{ActualCost: 0}
			}
			return cost
		case !forcePerImage:
			// token 模式且开关未强制按张：保持原 token 计费。
			gid := apiKey.Group.ID
			cost, err := s.billingService.CalculateCostUnified(CostInput{
				Ctx:             ctx,
				Model:           billingModel,
				GroupID:         &gid,
				Group:           apiKey.Group,
				Tokens:          tokens,
				RequestCount:    result.ImageCount,
				SizeTier:        sizeTier,
				ReasoningEffort: optionalStringValue(result.ReasoningEffort),
				RateMultiplier:  multiplier,
				Resolver:        s.resolver,
				Resolved:        resolved,
			})
			if err != nil {
				logger.LegacyPrintf("service.gateway", "Calculate image token cost failed: %v", err)
				return &CostBreakdown{ActualCost: 0}
			}
			return cost
		}
		// token 模式 + 开关强制按张：跳过 token 分支，落到下面的按张计费。
	}

	return s.billingService.CalculateImageCost(billingModel, sizeTier, result.ImageCount, groupConfig, multiplier)
}

func (usage ClaudeUsage) billingUsageTokens() UsageTokens {
	creationTokens := usage.CacheCreationInputTokens
	if creationTokens <= 0 {
		creationTokens = max(usage.CacheCreation5mTokens, 0) + max(usage.CacheCreation1hTokens, 0)
	}
	tokens := UsageTokens{
		InputTokens:           usage.InputTokens,
		OutputTokens:          usage.OutputTokens,
		CacheCreationTokens:   creationTokens,
		CacheReadTokens:       usage.CacheReadInputTokens,
		CacheCreation5mTokens: usage.CacheCreation5mTokens,
		CacheCreation1hTokens: usage.CacheCreation1hTokens,
		ImageOutputTokens:     usage.ImageOutputTokens,
	}
	return tokens
}

// calculateTokenCost 计算 Token 计费：路径选择（分组/渠道定价 → 内置定价）
// 统一交给 BillingService.CalculateTokenCostForRequest，与模型广场的阶梯表查询同源。
func (s *GatewayService) calculateTokenCost(
	ctx context.Context,
	result *ForwardResult,
	apiKey *APIKey,
	billingModel string,
	multiplier float64,
	pricingAt time.Time,
) *CostBreakdown {
	tokens := result.Usage.billingUsageTokens()

	var resolved *ResolvedPricing
	if s.resolver != nil && apiKey.Group != nil {
		gid := apiKey.Group.ID
		resolved = s.resolver.Resolve(ctx, PricingInput{Model: billingModel, GroupID: &gid, Group: apiKey.Group})
	}

	cost, err := s.billingService.CalculateTokenCostForRequest(TokenCostRequest{
		Ctx:             ctx,
		Model:           billingModel,
		Group:           apiKey.Group,
		Tokens:          tokens,
		RateMultiplier:  multiplier,
		PricingAt:       pricingAt,
		ServiceTier:     optionalStringValue(result.ServiceTier),
		ReasoningEffort: optionalStringValue(result.ReasoningEffort),
		Resolver:        s.resolver,
		Resolved:        resolved,
	})
	if err != nil {
		logger.LegacyPrintf("service.gateway", "Calculate cost failed: %v", err)
		return &CostBreakdown{PricingUnavailable: true}
	}
	return cost
}

// buildRecordUsageLog 构建使用日志并设置计费模式。
func (s *GatewayService) buildRecordUsageLog(
	ctx context.Context,
	input *recordUsageCoreInput,
	result *ForwardResult,
	apiKey *APIKey,
	user *User,
	account *Account,
	subscription *UserSubscription,
	requestedModel string,
	multiplier float64,
	imageMultiplier float64,
	accountRateMultiplier float64,
	billingType int8,
	cacheTTLOverridden bool,
	cost *CostBreakdown,
) *UsageLog {
	durationMs := int(result.Duration.Milliseconds())
	requestID := resolveUsageBillingRequestID(ctx, result.RequestID)
	sentModel := upstreamSentModel(result.Model, result.UpstreamModel)
	if result.geminiImageOutputObserved && result.ImageCount > 0 && result.Usage.ImageOutputTokens <= 0 &&
		cost != nil && cost.BillingMode == string(BillingModeToken) {
		slog.Warn("gemini_image_output_tokens_missing",
			"account_id", account.ID,
			"request_id", requestID,
			"sent_model", sentModel,
			"image_count", result.ImageCount,
			"output_tokens", result.Usage.OutputTokens,
		)
	}
	if result.UpstreamResponseModelConflict {
		slog.Warn("upstream_response_model_conflict",
			"platform", account.Platform,
			"account_id", account.ID,
			"request_id", requestID,
			"sent_model", sentModel,
			"selected_response_model", strings.TrimSpace(result.UpstreamResponseModel),
		)
	}
	usageLog := &UsageLog{
		UserID:                   user.ID,
		APIKeyID:                 apiKey.ID,
		AccountID:                account.ID,
		RequestID:                requestID,
		UpstreamRequestID:        usageUpstreamRequestIDPtr(account, result.UpstreamHeaders, false),
		Model:                    result.Model,
		RequestedModel:           requestedModel,
		UpstreamModel:            optionalTrimmedStringPtr(result.UpstreamModel),
		UpstreamResponseModel:    optionalTrimmedStringPtr(result.UpstreamResponseModel),
		UpstreamModelMismatch:    upstreamModelMismatch(sentModel, result.UpstreamResponseModel),
		ServiceTier:              result.ServiceTier,
		ReasoningEffort:          result.ReasoningEffort,
		RequestedReasoningEffort: coalesceRequestedReasoningEffort(result.RequestedReasoningEffort, result.ReasoningEffort),
		InboundEndpoint:          optionalTrimmedStringPtr(input.InboundEndpoint),
		UpstreamEndpoint:         optionalTrimmedStringPtr(input.UpstreamEndpoint),
		InputTokens:              result.Usage.InputTokens,
		OutputTokens:             result.Usage.OutputTokens,
		CacheCreationTokens:      result.Usage.CacheCreationInputTokens,
		CacheReadTokens:          result.Usage.CacheReadInputTokens,
		CacheCreation5mTokens:    result.Usage.CacheCreation5mTokens,
		CacheCreation1hTokens:    result.Usage.CacheCreation1hTokens,
		ImageOutputTokens:        result.Usage.ImageOutputTokens,
		RateMultiplier:           multiplier,
		AccountRateMultiplier:    &accountRateMultiplier,
		BillingType:              billingType,
		BillingMode:              resolveBillingMode(result, cost),
		Stream:                   result.Stream,
		DurationMs:               &durationMs,
		FirstTokenMs:             result.FirstTokenMs,
		ImageCount:               result.ImageCount,
		ImageSize:                optionalTrimmedStringPtr(result.ImageSize),
		ImageInputSize:           optionalTrimmedStringPtr(result.ImageInputSize),
		ImageOutputSize:          optionalTrimmedStringPtr(result.ImageOutputSize),
		ImageSizeSource:          optionalTrimmedStringPtr(result.ImageSizeSource),
		ImageSizeBreakdown:       result.ImageSizeBreakdown,
		CacheTTLOverridden:       cacheTTLOverridden,
		ChannelID:                optionalInt64Ptr(input.ChannelID),
		ModelMappingChain:        optionalTrimmedStringPtr(input.ModelMappingChain),
		UserAgent:                optionalTrimmedStringPtr(input.UserAgent),
		IPAddress:                optionalTrimmedStringPtr(input.IPAddress),
		SessionID:                optionalTrimmedStringPtr(input.SessionID),
		GroupID:                  apiKey.GroupID,
		SubscriptionID:           optionalSubscriptionID(subscription),
		CreatedAt:                time.Now(),
	}
	ApplyUpstreamUsageSnapshot(usageLog, account)
	applyOperationalMonitorUsageSnapshot(usageLog, apiKey)
	if result.ImageCount > 0 {
		usageLog.RateMultiplier = imageUsageRateMultiplier(apiKey, cost, multiplier, imageMultiplier)
	}
	if input.CyberBlocked {
		usageLog.RequestType = RequestTypeCyberBlocked
	}
	if cost != nil {
		usageLog.InputCost = cost.InputCost
		usageLog.OutputCost = cost.OutputCost
		usageLog.ImageOutputCost = cost.ImageOutputCost
		usageLog.CacheCreationCost = cost.CacheCreationCost
		usageLog.CacheReadCost = cost.CacheReadCost
		usageLog.TotalCost = cost.TotalCost
		usageLog.ActualCost = cost.ActualCost
		usageLog.LongContextBillingApplied = cost.LongContextBillingApplied
	}

	return usageLog
}

// resolveBillingMode 根据计费结果和请求类型确定计费模式。
func resolveBillingMode(result *ForwardResult, cost *CostBreakdown) *string {
	var mode string
	switch {
	case cost != nil && cost.BillingMode != "":
		mode = cost.BillingMode
	case result.ImageCount > 0:
		mode = string(BillingModeImage)
	default:
		mode = string(BillingModeToken)
	}
	return &mode
}

func optionalSubscriptionID(subscription *UserSubscription) *int64 {
	if subscription != nil {
		return &subscription.ID
	}
	return nil
}
