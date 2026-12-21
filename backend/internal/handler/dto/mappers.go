// Package dto provides data transfer objects for HTTP handlers.
package dto

import (
	"maps"
	"strconv"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

func UserFromServiceShallow(u *service.User) *User {
	if u == nil {
		return nil
	}
	return &User{
		ID:                         u.ID,
		Email:                      u.Email,
		Username:                   u.Username,
		Role:                       u.Role,
		Balance:                    u.Balance,
		FrozenBalance:              u.FrozenBalance,
		Concurrency:                u.Concurrency,
		Status:                     u.Status,
		AllowedGroups:              u.AllowedGroups,
		LastActiveAt:               u.LastActiveAt,
		CreatedAt:                  u.CreatedAt,
		UpdatedAt:                  u.UpdatedAt,
		BalanceNotifyEnabled:       u.BalanceNotifyEnabled,
		BalanceNotifyThresholdType: u.BalanceNotifyThresholdType,
		BalanceNotifyThreshold:     u.BalanceNotifyThreshold,
		BalanceNotifyExtraEmails:   NotifyEmailEntriesFromService(u.BalanceNotifyExtraEmails),
		TotalRecharged:             u.TotalRecharged,
		RPMLimit:                   u.RPMLimit,
		DeletedAt:                  u.DeletedAt,
	}
}

func UserFromService(u *service.User) *User {
	if u == nil {
		return nil
	}
	out := UserFromServiceShallow(u)
	if len(u.APIKeys) > 0 {
		out.APIKeys = make([]APIKey, 0, len(u.APIKeys))
		for i := range u.APIKeys {
			k := u.APIKeys[i]
			out.APIKeys = append(out.APIKeys, *APIKeyFromService(&k))
		}
	}
	if len(u.Subscriptions) > 0 {
		out.Subscriptions = make([]UserSubscription, 0, len(u.Subscriptions))
		for i := range u.Subscriptions {
			s := u.Subscriptions[i]
			out.Subscriptions = append(out.Subscriptions, *UserSubscriptionFromService(&s))
		}
	}
	return out
}

// UserFromServiceAdmin converts a service User to DTO for admin users.
// It includes notes - user-facing endpoints must not use this.
func UserFromServiceAdmin(u *service.User) *AdminUser {
	if u == nil {
		return nil
	}
	base := UserFromService(u)
	if base == nil {
		return nil
	}
	return &AdminUser{
		User:                    *base,
		Notes:                   u.Notes,
		LastUsedAt:              u.LastUsedAt,
		GroupRates:              u.GroupRates,
		GroupRatePercents:       u.GroupRatePercents,
		DefaultGroupRatePercent: u.DefaultGroupRatePercent,
		RestrictPublicGroups:    u.RestrictPublicGroups,
	}
}

func APIKeyFromService(k *service.APIKey) *APIKey {
	if k == nil {
		return nil
	}
	out := &APIKey{
		ID:                 k.ID,
		UserID:             k.UserID,
		Key:                k.Key,
		Name:               k.Name,
		GroupID:            k.GroupID,
		Status:             k.Status,
		IPWhitelist:        k.IPWhitelist,
		IPBlacklist:        k.IPBlacklist,
		LastUsedAt:         k.LastUsedAt,
		LastUsedIP:         k.LastUsedIP,
		Quota:              k.Quota,
		QuotaUsed:          k.QuotaUsed,
		ExpiresAt:          k.ExpiresAt,
		CreatedAt:          k.CreatedAt,
		UpdatedAt:          k.UpdatedAt,
		CurrentConcurrency: k.CurrentConcurrency,
		RateLimit5h:        k.RateLimit5h,
		RateLimit1d:        k.RateLimit1d,
		RateLimit7d:        k.RateLimit7d,
		Usage5h:            k.EffectiveUsage5h(),
		Usage1d:            k.EffectiveUsage1d(),
		Usage7d:            k.EffectiveUsage7d(),
		Window5hStart:      k.Window5hStart,
		Window1dStart:      k.Window1dStart,
		Window7dStart:      k.Window7dStart,
		User:               UserFromServiceShallow(k.User),
		Group:              GroupFromServiceShallow(k.Group),
	}
	if k.Window5hStart != nil && !service.IsWindowExpired(k.Window5hStart, service.RateLimitWindow5h) {
		t := k.Window5hStart.Add(service.RateLimitWindow5h)
		out.Reset5hAt = &t
	}
	if k.Window1dStart != nil && !service.IsWindowExpired(k.Window1dStart, service.RateLimitWindow1d) {
		t := k.Window1dStart.Add(service.RateLimitWindow1d)
		out.Reset1dAt = &t
	}
	if k.Window7dStart != nil && !service.IsWindowExpired(k.Window7dStart, service.RateLimitWindow7d) {
		t := k.Window7dStart.Add(service.RateLimitWindow7d)
		out.Reset7dAt = &t
	}
	return out
}

func GroupFromServiceShallow(g *service.Group) *Group {
	if g == nil {
		return nil
	}
	out := groupFromServiceBase(g)
	return &out
}

func GroupFromService(g *service.Group) *Group {
	if g == nil {
		return nil
	}
	return GroupFromServiceShallow(g)
}

// GroupFromServiceAdmin converts a service Group to DTO for admin users.
// It includes internal fields like model_routing and account_count.
func GroupFromServiceAdmin(g *service.Group) *AdminGroup {
	if g == nil {
		return nil
	}
	out := &AdminGroup{
		Group:                       groupFromServiceBase(g),
		ForceOpenAIFast:             g.ForceOpenAIFast,
		ForceOpenAIUltrafast:        g.ForceOpenAIUltrafast,
		FreeOpenAIFast:              g.FreeOpenAIFast,
		ProfitControlEnabled:        g.ProfitControlEnabled,
		ProfitMinMargin:             g.ProfitMinMargin,
		ProfitSafetyBuffer:          g.ProfitSafetyBuffer,
		ModelPricing:                g.ModelPricing,
		ModelRouting:                g.ModelRouting,
		ModelRoutingEnabled:         g.ModelRoutingEnabled,
		MCPXMLInject:                g.MCPXMLInject,
		DefaultMappedModel:          g.DefaultMappedModel,
		MessagesDispatchModelConfig: g.MessagesDispatchModelConfig,
		ModelAllowlist:              g.ModelAllowlist,
		CodexModelsManifestConfig:   g.CodexModelsManifestConfig,
		SupportedModelScopes:        g.SupportedModelScopes,
		AccountCount:                g.AccountCount,
		ActiveAccountCount:          g.ActiveAccountCount,
		RateLimitedAccountCount:     g.RateLimitedAccountCount,
		PreferredAccountCount:       g.PreferredAccountCount,
		SortOrder:                   g.SortOrder,
	}
	if len(g.AccountGroups) > 0 {
		out.AccountGroups = make([]AccountGroup, 0, len(g.AccountGroups))
		for i := range g.AccountGroups {
			ag := g.AccountGroups[i]
			out.AccountGroups = append(out.AccountGroups, *AccountGroupFromService(&ag))
		}
	}
	return out
}

func groupFromServiceBase(g *service.Group) Group {
	return Group{
		ID:                              g.ID,
		Name:                            g.Name,
		Description:                     g.Description,
		I18n:                            g.I18n,
		Platform:                        g.Platform,
		RateMultiplier:                  g.RateMultiplier,
		IsExclusive:                     g.IsExclusive,
		Status:                          g.Status,
		SubscriptionType:                g.SubscriptionType,
		DailyLimitUSD:                   g.DailyLimitUSD,
		WeeklyLimitUSD:                  g.WeeklyLimitUSD,
		MonthlyLimitUSD:                 g.MonthlyLimitUSD,
		LongContextPricingEnabled:       g.LongContextPricingEnabled,
		AllowImageGeneration:            g.AllowImageGeneration,
		AllowBatchImageGeneration:       g.AllowBatchImageGeneration,
		StripOptionalImageTools:         g.StripOptionalImageTools,
		ImageCountBilling:               g.ImageCountBilling,
		ImageRateIndependent:            g.ImageRateIndependent,
		ImageRateMultiplier:             g.ImageRateMultiplier,
		BatchImageDiscountMultiplier:    g.BatchImageDiscountMultiplier,
		BatchImageHoldMultiplier:        g.BatchImageHoldMultiplier,
		VideoRateIndependent:            g.VideoRateIndependent,
		VideoRateMultiplier:             g.VideoRateMultiplier,
		PeakRateEnabled:                 g.PeakRateEnabled,
		PeakStart:                       g.PeakStart,
		PeakEnd:                         g.PeakEnd,
		PeakRateMultiplier:              g.PeakRateMultiplier,
		ImagePrice1K:                    g.ImagePrice1K,
		ImagePrice2K:                    g.ImagePrice2K,
		ImagePrice4K:                    g.ImagePrice4K,
		ImagePrice8K:                    g.ImagePrice8K,
		ImageCostRoutingEnabled:         g.ImageCostRoutingEnabled,
		ImageCostRoutingMode:            g.ImageCostRoutingMode,
		ImageCostTolerancePercent:       g.ImageCostTolerancePercent,
		ImageCostStaleAfterSeconds:      g.ImageCostStaleAfterSeconds,
		VideoPrice480P:                  g.VideoPrice480P,
		VideoPrice720P:                  g.VideoPrice720P,
		VideoPrice1080P:                 g.VideoPrice1080P,
		VideoModelPrices:                g.VideoModelPrices,
		WebSearchPricePerCall:           g.WebSearchPricePerCall,
		SearchPricePer1k:                g.SearchPricePer1k,
		AudioRealtimePricePerMin:        g.AudioRealtimePricePerMin,
		AudioTtsPricePerMillionChars:    g.AudioTTSPricePerMillionChars,
		AudioSttPricePerHour:            g.AudioSTTPricePerHour,
		ClaudeCodeOnly:                  g.ClaudeCodeOnly,
		FallbackGroupID:                 g.FallbackGroupID,
		FallbackGroupIDOnInvalidRequest: g.FallbackGroupIDOnInvalidRequest,
		AllowMessagesDispatch:           g.AllowMessagesDispatch,
		AllowLive:                       g.AllowLive,
		RequireOAuthOnly:                g.RequireOAuthOnly,
		RequirePrivacySet:               g.RequirePrivacySet,
		RPMLimit:                        g.RPMLimit,
		MaxReasoningEffort:              g.MaxReasoningEffort,
		MaxReasoningEffortOverLimit:     g.MaxReasoningEffortOverLimit,
		ReasoningEffortMappings:         g.ReasoningEffortMappings,
		CreatedAt:                       g.CreatedAt,
		UpdatedAt:                       g.UpdatedAt,
	}
}

func AccountFromServiceShallow(a *service.Account) *Account {
	if a == nil {
		return nil
	}
	redactedCreds, credsStatus := RedactCredentials(a.Credentials)
	extra := redactAccountManagedExtra(a.Extra)
	preferredGroupIDs := make([]int64, 0)
	for _, accountGroup := range a.AccountGroups {
		if accountGroup.SchedulerPreferred {
			preferredGroupIDs = append(preferredGroupIDs, accountGroup.GroupID)
		}
	}
	var ollamaCloudUsage *service.OllamaCloudUsageState
	// platform=ollama_cloud 一律下发 state：不合格账号（反代 base_url、oauth
	// 类型）也要把 EligibleReason 送到前端用量格做可解释提示。legacy 宿主
	// 平台（openai/anthropic/国产）无法与普通同平台账号区分，维持仅在
	// eligible 时下发，避免给正常 CN/OpenAI 账号挂上无意义的 ineligible 状态。
	if state := service.OllamaCloudUsageStateFromAccount(a); state.Eligible || a.Platform == service.PlatformOllamaCloud {
		ollamaCloudUsage = state
	}
	var openCodeGoUsage *service.OpenCodeGoUsageState
	if state := service.OpenCodeGoUsageStateFromAccount(a); state.Eligible {
		openCodeGoUsage = state
	}
	out := &Account{
		ID:                        a.ID,
		Name:                      a.Name,
		Notes:                     a.Notes,
		Platform:                  a.Platform,
		Type:                      a.Type,
		Credentials:               redactedCreds,
		CredentialsStatus:         credsStatus,
		Extra:                     extra,
		OllamaCloudUsage:          ollamaCloudUsage,
		OpenCodeGoUsage:           openCodeGoUsage,
		ProxyID:                   a.ProxyID,
		ProxyBindingType:          accountProxyBindingType(a),
		ProxyBinding:              accountProxyBindingSummary(a),
		ProxyIPGroup:              ProxyIPGroupFromService(a.ProxyIPGroup),
		ProxyFallbackOriginID:     a.ProxyFallbackOriginID,
		ProxyFallbackOriginName:   a.ProxyFallbackOriginName,
		UpstreamConfigID:          a.UpstreamConfigID,
		UpstreamKeyID:             a.UpstreamKeyID,
		UpstreamSiteURL:           a.UpstreamSiteURL,
		UpstreamConfigName:        a.UpstreamConfigName,
		UpstreamKeyName:           a.UpstreamKeyName,
		UpstreamKeyMasked:         a.UpstreamKeyMasked,
		UpstreamSchedulingEnabled: a.UpstreamSchedulingEnabled,
		Concurrency:               a.Concurrency,
		RPMLimit:                  a.RPMLimit,
		ProbeMinInputTokens:       a.ProbeMinInputTokens,
		LoadFactor:                a.LoadFactor,
		Priority:                  a.Priority,
		RateMultiplier:            a.BillingRateMultiplier(),
		Status:                    a.Status,
		ErrorMessage:              a.ErrorMessage,
		LastUsedAt:                a.LastUsedAt,
		ExpiresAt:                 timeToUnixSeconds(a.ExpiresAt),
		AutoPauseOnExpired:        a.AutoPauseOnExpired,
		CreatedAt:                 a.CreatedAt,
		UpdatedAt:                 a.UpdatedAt,
		Schedulable:               a.Schedulable,
		RateLimitedAt:             a.RateLimitedAt,
		RateLimitResetAt:          a.RateLimitResetAt,
		OverloadUntil:             a.OverloadUntil,
		TempUnschedulableUntil:    a.TempUnschedulableUntil,
		TempUnschedulableReason:   a.TempUnschedulableReason,
		SessionWindowStart:        a.SessionWindowStart,
		SessionWindowEnd:          a.SessionWindowEnd,
		SessionWindowStatus:       a.SessionWindowStatus,
		GroupIDs:                  a.GroupIDs,
		PreferredGroupIDs:         preferredGroupIDs,
		ParentAccountID:           a.ParentAccountID,
		QuotaDimension:            a.QuotaDimension,
	}
	if sync := upstreamModelSyncProjection(a); sync != nil {
		out.UpstreamModelSync = sync
	}
	if rules, present, err := service.UpstreamModelCustomRulesFromExtra(a.Extra); err == nil && present {
		out.UpstreamModelCustomRules = rules
	}
	if p := a.UpstreamImagePricing; p != nil {
		out.UpstreamImagePricing = &UpstreamImagePricing{
			Supported:               p.Supported,
			Status:                  p.Status,
			Stale:                   p.Stale,
			Currency:                p.Currency,
			RateIndependent:         p.RateIndependent,
			EffectiveRateMultiplier: p.EffectiveRateMultiplier,
			FinalCost1K:             p.FinalCost1K,
			FinalCost2K:             p.FinalCost2K,
			FinalCost4K:             p.FinalCost4K,
			FinalCost8K:             p.FinalCost8K,
			ObservedAt:              p.ObservedAt,
			PricingSource:           p.PricingSource,
			DefaultedTiers:          append([]string(nil), p.DefaultedTiers...),
		}
	}
	if p := a.UpstreamVideoPricing; p != nil {
		out.UpstreamVideoPricing = &UpstreamVideoPricing{
			Supported: p.Supported, Status: p.Status, Stale: p.Stale,
			RateIndependent: p.RateIndependent, EffectiveRateMultiplier: p.EffectiveRateMultiplier,
			FinalCost480p: p.FinalCost480p, FinalCost720p: p.FinalCost720p, FinalCost1080p: p.FinalCost1080p,
			ObservedAt: p.ObservedAt,
		}
	}
	if p := a.UpstreamLongContext; p != nil {
		out.UpstreamLongContext = &UpstreamLongContext{Enabled: p.Enabled, Status: p.Status, Stale: p.Stale, Source: p.Source, ObservedAt: p.ObservedAt}
	}

	// 提取 5h 窗口费用控制和会话数量控制配置（仅 Anthropic OAuth/SetupToken 账号有效）
	if a.IsAnthropicOAuthOrSetupToken() {
		if limit := a.GetWindowCostLimit(); limit > 0 {
			out.WindowCostLimit = &limit
		}
		if reserve := a.GetWindowCostStickyReserve(); reserve > 0 {
			out.WindowCostStickyReserve = &reserve
		}
		if maxSessions := a.GetMaxSessions(); maxSessions > 0 {
			out.MaxSessions = &maxSessions
		}
		if idleTimeout := a.GetSessionIdleTimeoutMinutes(); idleTimeout > 0 {
			out.SessionIdleTimeoutMin = &idleTimeout
		}
		if rpm := a.GetBaseRPM(); rpm > 0 {
			out.BaseRPM = &rpm
			strategy := a.GetRPMStrategy()
			out.RPMStrategy = &strategy
			buffer := a.GetRPMStickyBuffer()
			out.RPMStickyBuffer = &buffer
		}
		// 用户消息队列模式
		if mode := a.GetUserMsgQueueMode(); mode != "" {
			out.UserMsgQueueMode = &mode
		}
		// TLS指纹伪装开关
		if a.IsTLSFingerprintEnabled() {
			enabled := true
			out.EnableTLSFingerprint = &enabled
		}
		// TLS指纹模板ID
		if profileID := a.GetTLSFingerprintProfileID(); profileID > 0 {
			out.TLSFingerprintProfileID = &profileID
		}
		// 会话ID伪装开关
		if a.IsSessionIDMaskingEnabled() {
			enabled := true
			out.EnableSessionIDMasking = &enabled
		}
		// 缓存 TTL 强制替换
		if a.IsCacheTTLOverrideEnabled() {
			enabled := true
			out.CacheTTLOverrideEnabled = &enabled
			target := a.GetCacheTTLOverrideTarget()
			out.CacheTTLOverrideTarget = &target
		}
		// 自定义 Base URL 中继转发
		if a.IsCustomBaseURLEnabled() {
			enabled := true
			out.CustomBaseURLEnabled = &enabled
			if customURL := a.GetCustomBaseURL(); customURL != "" {
				out.CustomBaseURL = &customURL
			}
		}
	}

	// 提取账号配额限制（apikey / bedrock / service_account 类型有效）
	if a.SupportsAccountQuota() {
		if limit := a.GetQuotaLimit(); limit > 0 {
			out.QuotaLimit = &limit
			used := a.GetQuotaUsed()
			out.QuotaUsed = &used
		}
		if limit := a.GetQuotaDailyLimit(); limit > 0 {
			out.QuotaDailyLimit = &limit
			used := a.GetQuotaDailyUsed()
			if a.IsDailyQuotaPeriodExpired() {
				used = 0
			}
			out.QuotaDailyUsed = &used
		}
		if limit := a.GetQuotaWeeklyLimit(); limit > 0 {
			out.QuotaWeeklyLimit = &limit
			used := a.GetQuotaWeeklyUsed()
			if a.IsWeeklyQuotaPeriodExpired() {
				used = 0
			}
			out.QuotaWeeklyUsed = &used
		}
		// 固定时间重置配置
		if mode := a.GetQuotaDailyResetMode(); mode == "fixed" {
			out.QuotaDailyResetMode = &mode
			hour := a.GetQuotaDailyResetHour()
			out.QuotaDailyResetHour = &hour
		}
		if mode := a.GetQuotaWeeklyResetMode(); mode == "fixed" {
			out.QuotaWeeklyResetMode = &mode
			day := a.GetQuotaWeeklyResetDay()
			out.QuotaWeeklyResetDay = &day
			hour := a.GetQuotaWeeklyResetHour()
			out.QuotaWeeklyResetHour = &hour
		}
		if a.GetQuotaDailyResetMode() == "fixed" || a.GetQuotaWeeklyResetMode() == "fixed" {
			tz := a.GetQuotaResetTimezone()
			out.QuotaResetTimezone = &tz
		}
		if a.Extra != nil {
			if v, ok := a.Extra["quota_daily_reset_at"].(string); ok && v != "" {
				out.QuotaDailyResetAt = &v
			}
			if v, ok := a.Extra["quota_weekly_reset_at"].(string); ok && v != "" {
				out.QuotaWeeklyResetAt = &v
			}
		}

		// 配额通知配置
		if enabled := a.GetQuotaNotifyDailyEnabled(); enabled {
			out.QuotaNotifyDailyEnabled = &enabled
		}
		if threshold := a.GetQuotaNotifyDailyThreshold(); threshold > 0 {
			out.QuotaNotifyDailyThreshold = &threshold
		}
		if enabled := a.GetQuotaNotifyWeeklyEnabled(); enabled {
			out.QuotaNotifyWeeklyEnabled = &enabled
		}
		if threshold := a.GetQuotaNotifyWeeklyThreshold(); threshold > 0 {
			out.QuotaNotifyWeeklyThreshold = &threshold
		}
		if enabled := a.GetQuotaNotifyTotalEnabled(); enabled {
			out.QuotaNotifyTotalEnabled = &enabled
		}
		if threshold := a.GetQuotaNotifyTotalThreshold(); threshold > 0 {
			out.QuotaNotifyTotalThreshold = &threshold
		}
	}

	return out
}

func upstreamModelSyncProjection(a *service.Account) *UpstreamModelSync {
	if a == nil || a.UpstreamConfigID == nil || a.UpstreamKeyID == nil {
		return nil
	}
	mode := a.UpstreamLifecycleOwner
	if mode == "" {
		mode = service.AccountUpstreamLifecycleOwnerManual
	}
	if mode != service.AccountUpstreamLifecycleOwnerSyncManaged {
		return nil
	}
	projection := &UpstreamModelSync{Mode: mode, Status: service.UpstreamModelSyncStatusStale}

	raw, ok := a.Extra[service.AccountUpstreamModelSyncExtraKey]
	state, okState := raw.(map[string]any)
	if !ok || !okState {
		return projection
	}
	projection.Source, _ = state["source"].(string)
	projection.FailureKind, _ = state["failure_kind"].(string)
	projection.ErrorCode, _ = state["error_code"].(string)
	projection.Checksum, _ = state["checksum"].(string)
	if autoMapping, ok := state["auto_mapping"].(map[string]string); ok {
		projection.AutoMapping = maps.Clone(autoMapping)
	} else if autoMapping, ok := state["auto_mapping"].(map[string]any); ok {
		projection.AutoMapping = make(map[string]string, len(autoMapping))
		for source, rawTarget := range autoMapping {
			if target, ok := rawTarget.(string); ok && source != "" && target != "" {
				projection.AutoMapping[source] = target
			}
		}
		if len(projection.AutoMapping) == 0 {
			projection.AutoMapping = nil
		}
	}
	projection.ModelCount = intFromJSONNumber(state["model_count"])
	projection.LastAttemptAt = timeFromRFC3339(state["last_attempt_at"])
	projection.LastSuccessAt = timeFromRFC3339(state["last_success_at"])
	projection.FreshUntil = timeFromRFC3339(state["fresh_until"])
	projection.EnforceUntil = timeFromRFC3339(state["enforce_until"])
	status, _ := state["status"].(string)
	switch status {
	case service.UpstreamModelSyncStatusAvailable, service.UpstreamModelSyncStatusStale, service.UpstreamModelSyncStatusError, service.UpstreamModelSyncStatusUnsupported:
		projection.Status = status
	default:
		projection.Status = service.UpstreamModelSyncStatusStale
	}
	now := time.Now()
	if projection.Status == service.UpstreamModelSyncStatusAvailable {
		if projection.FreshUntil != nil && now.After(*projection.FreshUntil) {
			projection.Status = service.UpstreamModelSyncStatusStale
		} else if projection.FreshUntil == nil && projection.LastSuccessAt != nil && now.Sub(*projection.LastSuccessAt) > service.UpstreamModelSyncFreshDuration {
			projection.Status = service.UpstreamModelSyncStatusStale
		}
	}
	if projection.EnforceUntil != nil {
		projection.EnforcementExpired = now.After(*projection.EnforceUntil)
	} else if projection.LastSuccessAt == nil || time.Since(*projection.LastSuccessAt) > service.UpstreamModelSyncEnforceDuration {
		projection.EnforcementExpired = true
	}
	return projection
}

func timeFromRFC3339(value any) *time.Time {
	text, _ := value.(string)
	if text == "" {
		return nil
	}
	parsed, err := time.Parse(time.RFC3339, text)
	if err != nil {
		return nil
	}
	return &parsed
}

func intFromJSONNumber(value any) int {
	switch typed := value.(type) {
	case int:
		return typed
	case int64:
		return int(typed)
	case float64:
		return int(typed)
	default:
		return 0
	}
}

func redactAccountManagedExtra(extra map[string]any) map[string]any {
	if extra == nil {
		return nil
	}
	redacted := make(map[string]any, len(extra))
	for key, value := range extra {
		switch {
		case key == "adaptive_scheduling":
			continue
		case key == service.AdaptiveConcurrencyExtraKey:
			if _, _, valid := service.AdaptiveConcurrencyValues(extra); valid {
				redacted[key] = value
			}
		case key == "upstream_rate_multiplier",
			key == "upstream_source_rate_multiplier",
			key == "upstream_recharge_rate",
			key == "upstream_effective_cost_multiplier",
			key == "sub2api_upstream_rate_multiplier",
			key == service.OllamaCloudUsageSessionExtraKey,
			key == service.OllamaCloudUsageAutoRefreshExtraKey,
			key == service.OllamaCloudUsageSnapshotExtraKey,
			key == service.OpenCodeGoUsageAutoRefreshExtraKey,
			key == service.OpenCodeGoUsageSnapshotExtraKey:
			continue
		case service.IsOpenAICodexTicketPrivateExtraKey(key):
			continue
		default:
			redacted[key] = value
		}
	}
	return redacted
}

func AccountFromService(a *service.Account) *Account {
	if a == nil {
		return nil
	}
	out := AccountFromServiceShallow(a)
	out.Proxy = ProxyFromService(a.Proxy)
	if len(a.AccountGroups) > 0 {
		out.AccountGroups = make([]AccountGroup, 0, len(a.AccountGroups))
		for i := range a.AccountGroups {
			ag := a.AccountGroups[i]
			out.AccountGroups = append(out.AccountGroups, *AccountGroupFromService(&ag))
		}
	}
	if len(a.Groups) > 0 {
		out.Groups = make([]*Group, 0, len(a.Groups))
		for _, g := range a.Groups {
			out.Groups = append(out.Groups, GroupFromServiceShallow(g))
		}
	}
	return out
}

// AccountListItemFromAccount projects a full account response into the
// compact shape used by the paginated admin account list. Keeping this
// projection separate from Account preserves the existing detail API.
func AccountListItemFromAccount(a *Account) *AccountListItem {
	if a == nil {
		return nil
	}
	preferredGroupIDs := append([]int64(nil), a.PreferredGroupIDs...)
	if len(preferredGroupIDs) == 0 && len(a.AccountGroups) > 0 {
		for _, group := range a.AccountGroups {
			if group.SchedulerPreferred {
				preferredGroupIDs = append(preferredGroupIDs, group.GroupID)
			}
		}
	}
	return &AccountListItem{
		UpstreamConfigID:          a.UpstreamConfigID,
		UpstreamKeyID:             a.UpstreamKeyID,
		UpstreamSiteURL:           a.UpstreamSiteURL,
		UpstreamConfigName:        a.UpstreamConfigName,
		UpstreamKeyName:           a.UpstreamKeyName,
		UpstreamKeyMasked:         a.UpstreamKeyMasked,
		UpstreamImagePricing:      a.UpstreamImagePricing,
		UpstreamVideoPricing:      a.UpstreamVideoPricing,
		UpstreamLongContext:       a.UpstreamLongContext,
		UpstreamModelSync:         a.UpstreamModelSync,
		UpstreamSchedulingEnabled: a.UpstreamSchedulingEnabled,
		ID:                        a.ID, Name: a.Name, Notes: a.Notes, Platform: a.Platform, Type: a.Type,
		Credentials: a.Credentials, CredentialsStatus: a.CredentialsStatus, Extra: a.Extra,
		OllamaCloudUsage: a.OllamaCloudUsage, OpenCodeGoUsage: a.OpenCodeGoUsage,
		ProxyID: a.ProxyID, ProxyBindingType: a.ProxyBindingType, ProxyBinding: a.ProxyBinding, ProxyIPGroup: a.ProxyIPGroup,
		ProxyFallbackOriginID: a.ProxyFallbackOriginID, ProxyFallbackOriginName: a.ProxyFallbackOriginName,
		Concurrency: a.Concurrency, RPMLimit: a.RPMLimit, ProbeMinInputTokens: a.ProbeMinInputTokens, LoadFactor: a.LoadFactor, Priority: a.Priority, RateMultiplier: a.RateMultiplier,
		Status: a.Status, ErrorMessage: a.ErrorMessage, LastUsedAt: a.LastUsedAt, ExpiresAt: a.ExpiresAt,
		AutoPauseOnExpired: a.AutoPauseOnExpired, CreatedAt: a.CreatedAt, UpdatedAt: a.UpdatedAt,
		Schedulable: a.Schedulable, RateLimitedAt: a.RateLimitedAt, RateLimitResetAt: a.RateLimitResetAt,
		OverloadUntil: a.OverloadUntil, TempUnschedulableUntil: a.TempUnschedulableUntil,
		TempUnschedulableReason: a.TempUnschedulableReason, SessionWindowStart: a.SessionWindowStart,
		SessionWindowEnd: a.SessionWindowEnd, SessionWindowStatus: a.SessionWindowStatus,
		WindowCostLimit: a.WindowCostLimit, WindowCostStickyReserve: a.WindowCostStickyReserve,
		MaxSessions: a.MaxSessions, SessionIdleTimeoutMin: a.SessionIdleTimeoutMin, BaseRPM: a.BaseRPM,
		RPMStrategy: a.RPMStrategy, RPMStickyBuffer: a.RPMStickyBuffer, UserMsgQueueMode: a.UserMsgQueueMode,
		EnableTLSFingerprint: a.EnableTLSFingerprint, TLSFingerprintProfileID: a.TLSFingerprintProfileID,
		EnableSessionIDMasking: a.EnableSessionIDMasking, CacheTTLOverrideEnabled: a.CacheTTLOverrideEnabled,
		CacheTTLOverrideTarget: a.CacheTTLOverrideTarget, CustomBaseURLEnabled: a.CustomBaseURLEnabled,
		CustomBaseURL: a.CustomBaseURL, QuotaLimit: a.QuotaLimit, QuotaUsed: a.QuotaUsed,
		QuotaDailyLimit: a.QuotaDailyLimit, QuotaDailyUsed: a.QuotaDailyUsed, QuotaWeeklyLimit: a.QuotaWeeklyLimit,
		QuotaWeeklyUsed: a.QuotaWeeklyUsed, QuotaDailyResetMode: a.QuotaDailyResetMode,
		QuotaDailyResetHour: a.QuotaDailyResetHour, QuotaWeeklyResetMode: a.QuotaWeeklyResetMode,
		QuotaWeeklyResetDay: a.QuotaWeeklyResetDay, QuotaWeeklyResetHour: a.QuotaWeeklyResetHour,
		QuotaResetTimezone: a.QuotaResetTimezone, QuotaDailyResetAt: a.QuotaDailyResetAt,
		QuotaWeeklyResetAt: a.QuotaWeeklyResetAt, QuotaNotifyDailyEnabled: a.QuotaNotifyDailyEnabled,
		QuotaNotifyDailyThreshold: a.QuotaNotifyDailyThreshold, QuotaNotifyWeeklyEnabled: a.QuotaNotifyWeeklyEnabled,
		QuotaNotifyWeeklyThreshold: a.QuotaNotifyWeeklyThreshold, QuotaNotifyTotalEnabled: a.QuotaNotifyTotalEnabled,
		QuotaNotifyTotalThreshold: a.QuotaNotifyTotalThreshold, ParentAccountID: a.ParentAccountID,
		QuotaDimension: a.QuotaDimension, ParentEmail: a.ParentEmail, ParentPlanType: a.ParentPlanType,
		ParentPrivacyMode: a.ParentPrivacyMode, ParentSubscriptionExpiresAt: a.ParentSubscriptionExpiresAt,
		ParentChatGPTAccountID: a.ParentChatGPTAccountID, Proxy: a.Proxy, GroupIDs: a.GroupIDs,
		PreferredGroupIDs: preferredGroupIDs,
	}
}

func timeToUnixSeconds(value *time.Time) *int64 {
	if value == nil {
		return nil
	}
	ts := value.Unix()
	return &ts
}

func AccountGroupFromService(ag *service.AccountGroup) *AccountGroup {
	if ag == nil {
		return nil
	}
	return &AccountGroup{
		AccountID:          ag.AccountID,
		GroupID:            ag.GroupID,
		Priority:           ag.Priority,
		SchedulerPreferred: ag.SchedulerPreferred,
		CreatedAt:          ag.CreatedAt,
		Account:            AccountFromServiceShallow(ag.Account),
		Group:              GroupFromServiceShallow(ag.Group),
	}
}

func ProxyFromService(p *service.Proxy) *Proxy {
	if p == nil {
		return nil
	}
	return &Proxy{
		ID:                   p.ID,
		Name:                 p.Name,
		BindingType:          p.BindingType,
		ProxyID:              p.ProxyID,
		ProxyIPGroupID:       p.ProxyIPGroupID,
		Protocol:             p.Protocol,
		Host:                 p.Host,
		Port:                 p.Port,
		Username:             p.Username,
		Status:               p.Status,
		CreatedAt:            p.CreatedAt,
		UpdatedAt:            p.UpdatedAt,
		ExpiresAt:            p.ExpiresAt,
		FallbackMode:         p.FallbackMode,
		BackupProxyID:        p.BackupProxyID,
		ExpiryWarnDays:       p.ExpiryWarnDays,
		MemberCount:          p.MemberCount,
		AvailableMemberCount: p.AvailableMemberCount,
		PerIPConcurrency:     p.PerIPConcurrency,
	}
}

func ProxyIPGroupFromService(group *service.ProxyIPGroup) *ProxyIPGroup {
	if group == nil {
		return nil
	}
	return &ProxyIPGroup{
		ID:               group.ID,
		Name:             group.Name,
		PerIPConcurrency: group.PerIPConcurrency,
		ProxyIDs:         append([]int64(nil), group.ProxyIDs...),
	}
}

func accountProxyBindingType(account *service.Account) string {
	if account == nil {
		return ""
	}
	if account.ProxyIPGroup != nil || account.ProxyIPGroupID != nil {
		return "proxy_ip_group"
	}
	if account.ProxyID != nil {
		return "proxy"
	}
	return ""
}

func accountProxyBindingSummary(account *service.Account) *ProxyBindingSummary {
	switch accountProxyBindingType(account) {
	case "proxy_ip_group":
		if group := account.ProxyIPGroup; group != nil {
			id := group.ID
			return &ProxyBindingSummary{
				BindingType: "proxy_ip_group", Name: group.Name,
				ProxyIPGroupID: &id, MemberCount: len(group.ProxyIDs),
				PerIPConcurrency: group.PerIPConcurrency,
				ProxyIDs:         append([]int64(nil), group.ProxyIDs...),
			}
		}
		return &ProxyBindingSummary{BindingType: "proxy_ip_group", ProxyIPGroupID: account.ProxyIPGroupID}
	case "proxy":
		out := &ProxyBindingSummary{BindingType: "proxy"}
		if account.Proxy != nil {
			out.Name = account.Proxy.Name
		}
		return out
	default:
		return nil
	}
}

func ProxyWithAccountCountFromService(p *service.ProxyWithAccountCount) *ProxyWithAccountCount {
	if p == nil {
		return nil
	}
	return &ProxyWithAccountCount{
		Proxy:          *ProxyFromService(&p.Proxy),
		AccountCount:   p.AccountCount,
		LatencyMs:      p.LatencyMs,
		LatencyStatus:  p.LatencyStatus,
		LatencyMessage: p.LatencyMessage,
		IPAddress:      p.IPAddress,
		Country:        p.Country,
		CountryCode:    p.CountryCode,
		Region:         p.Region,
		City:           p.City,
		QualityStatus:  p.QualityStatus,
		QualityScore:   p.QualityScore,
		QualityGrade:   p.QualityGrade,
		QualitySummary: p.QualitySummary,
		QualityChecked: p.QualityChecked,
		LatencyChecked: p.LatencyChecked,
	}
}

// ProxyFromServiceAdmin converts a service Proxy to AdminProxy DTO for admin users.
// It includes the password field - user-facing endpoints must not use this.
func ProxyFromServiceAdmin(p *service.Proxy) *AdminProxy {
	if p == nil {
		return nil
	}
	base := ProxyFromService(p)
	if base == nil {
		return nil
	}
	return &AdminProxy{
		Proxy:    *base,
		Password: p.Password,
	}
}

// ProxyWithAccountCountFromServiceAdmin converts a service ProxyWithAccountCount to AdminProxyWithAccountCount DTO.
// It includes the password field - user-facing endpoints must not use this.
func ProxyWithAccountCountFromServiceAdmin(p *service.ProxyWithAccountCount) *AdminProxyWithAccountCount {
	if p == nil {
		return nil
	}
	admin := ProxyFromServiceAdmin(&p.Proxy)
	if admin == nil {
		return nil
	}
	return &AdminProxyWithAccountCount{
		AdminProxy:     *admin,
		AccountCount:   p.AccountCount,
		LatencyMs:      p.LatencyMs,
		LatencyStatus:  p.LatencyStatus,
		LatencyMessage: p.LatencyMessage,
		IPAddress:      p.IPAddress,
		Country:        p.Country,
		CountryCode:    p.CountryCode,
		Region:         p.Region,
		City:           p.City,
		QualityStatus:  p.QualityStatus,
		QualityScore:   p.QualityScore,
		QualityGrade:   p.QualityGrade,
		QualitySummary: p.QualitySummary,
		QualityChecked: p.QualityChecked,
		LatencyChecked: p.LatencyChecked,
	}
}

func ProxyAccountSummaryFromService(a *service.ProxyAccountSummary) *ProxyAccountSummary {
	if a == nil {
		return nil
	}
	return &ProxyAccountSummary{
		ID:       a.ID,
		Name:     a.Name,
		Platform: a.Platform,
		Type:     a.Type,
		Notes:    a.Notes,
	}
}

func RedeemCodeFromService(rc *service.RedeemCode) *RedeemCode {
	if rc == nil {
		return nil
	}
	out := redeemCodeFromServiceBase(rc)
	return &out
}

// RedeemCodeFromServiceAdmin converts a service RedeemCode to DTO for admin users.
// It includes notes - user-facing endpoints must not use this.
func RedeemCodeFromServiceAdmin(rc *service.RedeemCode) *AdminRedeemCode {
	if rc == nil {
		return nil
	}
	return &AdminRedeemCode{
		RedeemCode: redeemCodeFromServiceBase(rc),
		Notes:      rc.Notes,
	}
}

// UserBalanceHistoryFromServiceAdmin projects only the administrator-safe
// fields; a reward has no redeem code and keeps its authoritative reward ID.
func UserBalanceHistoryFromServiceAdmin(record *service.UserBalanceHistoryRecord) AdminUserBalanceHistoryRecord {
	base := AdminRedeemCode{
		RedeemCode: RedeemCode{
			ID: record.ID, Code: record.Code, Type: record.Type, Value: record.Value,
			Status: record.Status, UsedBy: record.UsedBy, UsedAt: record.UsedAt,
			CreatedAt: record.CreatedAt, ExpiresAt: record.ExpiresAt,
			GroupID: record.GroupID, ValidityDays: record.ValidityDays,
		},
		Notes: record.Notes,
	}
	if record.User != nil {
		base.User = UserFromServiceShallow(record.User)
	}
	if record.Group != nil {
		base.Group = GroupFromServiceShallow(record.Group)
	}
	return AdminUserBalanceHistoryRecord{AdminRedeemCode: base, RecordSource: record.RecordSource,
		SourceID: record.SourceID, ActivityType: record.ActivityType, PeriodDate: record.PeriodDate}
}

func redeemCodeFromServiceBase(rc *service.RedeemCode) RedeemCode {
	out := RedeemCode{
		ID:           rc.ID,
		Code:         rc.Code,
		Type:         rc.Type,
		Value:        rc.Value,
		Status:       rc.Status,
		UsedBy:       rc.UsedBy,
		UsedAt:       rc.UsedAt,
		CreatedAt:    rc.CreatedAt,
		ExpiresAt:    rc.ExpiresAt,
		GroupID:      rc.GroupID,
		ValidityDays: rc.ValidityDays,
		User:         UserFromServiceShallow(rc.User),
		Group:        GroupFromServiceShallow(rc.Group),
	}
	if rc.IsExpired() {
		out.Status = service.StatusExpired
	}

	// For admin_balance/admin_concurrency types, include notes so users can see
	// why they were charged or credited by admin
	if (rc.Type == "admin_balance" || rc.Type == "admin_concurrency") && rc.Notes != "" {
		out.Notes = &rc.Notes
	}

	return out
}

// AccountSummaryFromService returns a minimal AccountSummary for usage log display.
// Only includes ID and Name - no sensitive fields like Credentials, Proxy, etc.
func AccountSummaryFromService(a *service.Account) *AccountSummary {
	if a == nil {
		return nil
	}
	return &AccountSummary{
		ID:   a.ID,
		Name: a.Name,
	}
}

func usageLogFromServiceUser(l *service.UsageLog) UsageLog {
	// 普通用户 DTO：严禁包含管理员字段（例如 account_rate_multiplier、account、upstream_model）。
	requestType := l.EffectiveRequestType()
	stream, openAIWSMode := service.ApplyLegacyRequestFields(requestType, l.Stream, l.OpenAIWSMode)
	requestedModel := l.RequestedModel
	if requestedModel == "" {
		requestedModel = l.Model
	}
	return UsageLog{
		ID:                        l.ID,
		UserID:                    l.UserID,
		APIKeyID:                  l.APIKeyID,
		AccountID:                 l.AccountID,
		RequestID:                 l.RequestID,
		Model:                     requestedModel,
		ServiceTier:               l.ServiceTier,
		ReasoningEffort:           userFacingReasoningEffort(l),
		InboundEndpoint:           l.InboundEndpoint,
		GroupID:                   l.GroupID,
		SubscriptionID:            l.SubscriptionID,
		InputTokens:               l.InputTokens,
		OutputTokens:              l.OutputTokens,
		CacheCreationTokens:       l.CacheCreationTokens,
		CacheReadTokens:           l.CacheReadTokens,
		CacheCreation5mTokens:     l.CacheCreation5mTokens,
		CacheCreation1hTokens:     l.CacheCreation1hTokens,
		CacheCreation30mTokens:    l.CacheCreation30mTokens,
		CacheCreation12hTokens:    l.CacheCreation12hTokens,
		InputCost:                 l.InputCost,
		OutputCost:                l.OutputCost,
		CacheCreationCost:         l.CacheCreationCost,
		CacheReadCost:             l.CacheReadCost,
		TotalCost:                 l.TotalCost,
		ActualCost:                l.ActualCost,
		RateMultiplier:            l.RateMultiplier,
		LongContextBillingApplied: l.LongContextBillingApplied,
		BillingType:               l.BillingType,
		RequestType:               requestType.String(),
		Stream:                    stream,
		OpenAIWSMode:              openAIWSMode,
		NativeCompactionV2:        l.NativeCompactionV2,
		DurationMs:                l.DurationMs,
		FirstTokenMs:              l.FirstTokenMs,
		ImageCount:                l.ImageCount,
		ImageSize:                 l.ImageSize,
		ImageInputSize:            l.ImageInputSize,
		ImageOutputSize:           l.ImageOutputSize,
		ImageInputTokens:          l.ImageInputTokens,
		ImageInputCost:            l.ImageInputCost,
		ImageOutputTokens:         l.ImageOutputTokens,
		ImageOutputCost:           l.ImageOutputCost,
		ImageSizeSource:           l.ImageSizeSource,
		ImageSizeBreakdown:        l.ImageSizeBreakdown,
		MediaType:                 l.MediaType,
		UserAgent:                 l.UserAgent,
		IPAddress:                 l.IPAddress,
		SessionID:                 l.SessionID,
		CacheTTLOverridden:        l.CacheTTLOverridden,
		BillingMode:               l.BillingMode,
		CreatedAt:                 l.CreatedAt,
		User:                      UserFromServiceShallow(l.User),
		APIKey:                    APIKeyFromService(l.APIKey),
		Group:                     GroupFromServiceShallow(l.Group),
		Subscription:              UserSubscriptionFromService(l.Subscription),
	}
}

// UsageLogFromService converts a service UsageLog to DTO for regular users.
// It excludes admin-only account/upstream internals while keeping user billing and request metadata.
func UsageLogFromService(l *service.UsageLog) *UsageLog {
	if l == nil {
		return nil
	}
	u := usageLogFromServiceUser(l)
	return &u
}

// ApplyResponseModel fills ResponseModel with the final response model of l
// (upstream_response_model → upstream_model → model). It is left empty when the
// final model equals the client-facing requested model, so users only ever see
// "requested model" and "final response model", never the mapping chain.
func (u *UsageLog) ApplyResponseModel(l *service.UsageLog) {
	if u == nil || l == nil {
		return
	}
	final := strings.TrimSpace(derefString(l.UpstreamResponseModel))
	if final == "" {
		final = strings.TrimSpace(derefString(l.UpstreamModel))
	}
	if final == "" {
		final = strings.TrimSpace(l.Model)
	}
	if final == "" || final == u.Model {
		u.ResponseModel = nil
		return
	}
	u.ResponseModel = &final
}

// UsageLogFromServiceAdmin converts a service UsageLog to DTO for admin users.
// It includes minimal Account info (ID, Name only) and IP address.
func UsageLogFromServiceAdmin(l *service.UsageLog) *AdminUsageLog {
	if l == nil {
		return nil
	}
	usageLog := usageLogFromServiceUser(l)
	usageLog.UpstreamEndpoint = l.UpstreamEndpoint
	return &AdminUsageLog{
		UsageLog:                usageLog,
		UpstreamModel:           l.UpstreamModel,
		UpstreamReasoningEffort: adminUpstreamReasoningEffort(l),
		UpstreamResponseModel:   l.UpstreamResponseModel,
		UpstreamModelMismatch:   l.UpstreamModelMismatch,
		ChannelID:               l.ChannelID,
		ModelMappingChain:       l.ModelMappingChain,
		UpstreamRequestID:       l.UpstreamRequestID,
		BillingTier:             l.BillingTier,
		AccountRateMultiplier:   l.AccountRateMultiplier,
		AccountStatsCost:        l.AccountStatsCost,
		IPAddress:               l.IPAddress,
		Account:                 AccountSummaryFromService(l.Account),
	}
}

func userFacingReasoningEffort(l *service.UsageLog) *string {
	if l == nil {
		return nil
	}
	if requested := strings.TrimSpace(derefString(l.RequestedReasoningEffort)); requested != "" {
		return &requested
	}
	return l.ReasoningEffort
}

func adminUpstreamReasoningEffort(l *service.UsageLog) *string {
	if l == nil {
		return nil
	}
	forwarded := strings.TrimSpace(derefString(l.ReasoningEffort))
	if forwarded == "" {
		return nil
	}
	requested := userFacingReasoningEffort(l)
	if requested != nil && service.NormalizeMaxReasoningEffort(*requested) == service.NormalizeMaxReasoningEffort(forwarded) {
		return nil
	}
	return &forwarded
}

func derefString(value *string) string {
	if value == nil {
		return ""
	}
	return *value
}

func UsageCleanupTaskFromService(task *service.UsageCleanupTask) *UsageCleanupTask {
	if task == nil {
		return nil
	}
	return &UsageCleanupTask{
		ID:     task.ID,
		Status: task.Status,
		Filters: UsageCleanupFilters{
			StartTime:   task.Filters.StartTime,
			EndTime:     task.Filters.EndTime,
			UserID:      task.Filters.UserID,
			APIKeyID:    task.Filters.APIKeyID,
			AccountID:   task.Filters.AccountID,
			GroupID:     task.Filters.GroupID,
			Model:       task.Filters.Model,
			RequestType: requestTypeStringPtr(task.Filters.RequestType),
			Stream:      task.Filters.Stream,
			BillingType: task.Filters.BillingType,
		},
		CreatedBy:    task.CreatedBy,
		DeletedRows:  task.DeletedRows,
		ErrorMessage: task.ErrorMsg,
		CanceledBy:   task.CanceledBy,
		CanceledAt:   task.CanceledAt,
		StartedAt:    task.StartedAt,
		FinishedAt:   task.FinishedAt,
		CreatedAt:    task.CreatedAt,
		UpdatedAt:    task.UpdatedAt,
	}
}

func requestTypeStringPtr(requestType *int16) *string {
	if requestType == nil {
		return nil
	}
	value := service.RequestTypeFromInt16(*requestType).String()
	return &value
}

func SettingFromService(s *service.Setting) *Setting {
	if s == nil {
		return nil
	}
	return &Setting{
		ID:        s.ID,
		Key:       s.Key,
		Value:     s.Value,
		UpdatedAt: s.UpdatedAt,
	}
}

func UserSubscriptionFromService(sub *service.UserSubscription) *UserSubscription {
	if sub == nil {
		return nil
	}
	out := userSubscriptionFromServiceBase(sub)
	return &out
}

// UserSubscriptionFromServiceAdmin converts a service UserSubscription to DTO for admin users.
// It includes assignment metadata and notes.
func UserSubscriptionFromServiceAdmin(sub *service.UserSubscription) *AdminUserSubscription {
	if sub == nil {
		return nil
	}
	return &AdminUserSubscription{
		UserSubscription: userSubscriptionFromServiceBase(sub),
		AssignedBy:       sub.AssignedBy,
		AssignedAt:       sub.AssignedAt,
		Notes:            sub.Notes,
		AssignedByUser:   UserFromServiceShallow(sub.AssignedByUser),
	}
}

func userSubscriptionFromServiceBase(sub *service.UserSubscription) UserSubscription {
	return UserSubscription{
		ID:                 sub.ID,
		UserID:             sub.UserID,
		GroupID:            sub.GroupID,
		StartsAt:           sub.StartsAt,
		ExpiresAt:          sub.ExpiresAt,
		Status:             sub.Status,
		DailyWindowStart:   sub.DailyWindowStart,
		WeeklyWindowStart:  sub.WeeklyWindowStart,
		MonthlyWindowStart: sub.MonthlyWindowStart,
		DailyUsageUSD:      sub.DailyUsageUSD,
		WeeklyUsageUSD:     sub.WeeklyUsageUSD,
		MonthlyUsageUSD:    sub.MonthlyUsageUSD,
		CreatedAt:          sub.CreatedAt,
		UpdatedAt:          sub.UpdatedAt,
		RevokedAt:          sub.DeletedAt,
		User:               UserFromServiceShallow(sub.User),
		Group:              GroupFromServiceShallow(sub.Group),
	}
}

func BulkAssignResultFromService(r *service.BulkAssignResult) *BulkAssignResult {
	if r == nil {
		return nil
	}
	subs := make([]AdminUserSubscription, 0, len(r.Subscriptions))
	for i := range r.Subscriptions {
		subs = append(subs, *UserSubscriptionFromServiceAdmin(&r.Subscriptions[i]))
	}
	statuses := make(map[string]string, len(r.Statuses))
	for userID, status := range r.Statuses {
		statuses[strconv.FormatInt(userID, 10)] = status
	}
	return &BulkAssignResult{
		SuccessCount:  r.SuccessCount,
		CreatedCount:  r.CreatedCount,
		ReusedCount:   r.ReusedCount,
		FailedCount:   r.FailedCount,
		Subscriptions: subs,
		Errors:        r.Errors,
		Statuses:      statuses,
	}
}

func PromoCodeFromService(pc *service.PromoCode) *PromoCode {
	if pc == nil {
		return nil
	}
	return &PromoCode{
		ID:          pc.ID,
		Code:        pc.Code,
		BonusAmount: pc.BonusAmount,
		MaxUses:     pc.MaxUses,
		UsedCount:   pc.UsedCount,
		Status:      pc.Status,
		ExpiresAt:   pc.ExpiresAt,
		Notes:       pc.Notes,
		CreatedAt:   pc.CreatedAt,
		UpdatedAt:   pc.UpdatedAt,
	}
}

func PromoCodeUsageFromService(u *service.PromoCodeUsage) *PromoCodeUsage {
	if u == nil {
		return nil
	}
	return &PromoCodeUsage{
		ID:          u.ID,
		PromoCodeID: u.PromoCodeID,
		UserID:      u.UserID,
		BonusAmount: u.BonusAmount,
		UsedAt:      u.UsedAt,
		User:        UserFromServiceShallow(u.User),
	}
}
